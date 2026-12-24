"""One account owner per installation. No upstream credential is part of a phone response."""
from __future__ import annotations

import asyncio
import base64
from copy import copy, deepcopy
from dataclasses import asdict
from http.client import HTTPException
import json
import re
from socket import gaierror, herror
import time
from urllib.error import HTTPError, URLError

from .leap import api
from .leap.app_models import AppError, check_vehicle_list_transport, require
from .simulation import FakeClient
from .storage import Database, digest


def _expires(token):
    """Scheduling hint only. Only a successful cloud reply can establish authorization."""
    try:
        segment = token.split(".")[1]
        return int(json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))["exp"])
    except (ValueError, KeyError, IndexError, TypeError):
        return 0


def _valid_list(items):
    seen = set()
    for vehicle in items:
        require(isinstance(vehicle.vin, str) and vehicle.source in ("owner", "shared"), "unavailable")
        vin = vehicle.vin.strip().upper()
        require(re.fullmatch(r"[A-Z0-9]{6,32}", vin) and vin not in seen, "vehicle_unavailable")
        seen.add(vin)
        vehicle.vin = vin
    return items


def _safe_session(client):
    return {**asdict(client.session), "operate_pwd": "", "car_vin": "", "car_type": ""}


class Account:
    def __init__(self, db: Database, client_factory=api.LeapmotorClient):
        self.db = db
        self.simulation = db.config.simulation
        self._factory = client_factory
        self._pending = None
        self._lock = asyncio.Lock()
        self._blocked_until = db.read("cooldown", 0)
        self.signal_waf_until = db.read("signal_waf_until", 0)
        self.list_waf_until = db.read("list_waf_until", 0)
        self._last_sms = db.read("last_sms", 0)
        self._last_renew = 0
        saved = db.read("account")
        self.problem = ""
        started = None
        if self.simulation and db.config.scenario == "commute":
            started = db.read("scenario_start")
            if started is None:
                started = time.time()
                db.write({"scenario_start": started})
        self.client = (FakeClient(started=started) if self.simulation else
                       self._factory(api.Session(**saved)) if saved else None)

    def _check(self, response, *, sms=False, vehicle_list=False):
        require(isinstance(response, dict), "unavailable")
        if vehicle_list:
            if api.is_waf_blocked(response):
                self.block_waf(vehicle_list=True)
            check_vehicle_list_transport(response)
        if api.is_rate_limited(response) or response.get("_status") == 429:
            self.rate_limited()
        if api.is_auth_error(response) or response.get("_status") == 401:
            raise AppError("upstream_auth")
        if vehicle_list and (response.get("_status") == 403 or response.get("code", response.get("result")) in (40, 403)):
            raise AppError("forbidden")
        require(type(response.get("code")) is int, "unavailable")
        require(api.explicit_success(response, (200,) if sms else (0, 200)),
                "upstream_auth" if sms else "unavailable")

    @property
    def blocked(self):
        return self._blocked_until > time.time()

    @property
    def waf_stage(self):
        now = time.time()
        if self.list_waf_until > now:
            return "vehicle_list"
        return "signal" if self.signal_waf_until > now else ""

    def block_waf(self, *, vehicle_list=False):
        # A signal-only rejection must not block the independent permissions
        # endpoint. Never extend a cooldown merely because a phone refreshed.
        until = time.time() + 15 * 60
        if vehicle_list:
            self.list_waf_until = self._blocked_until = until
            self.db.write({"cooldown": until, "list_waf_until": until})
        else:
            self.signal_waf_until = until
            self.db.write({"signal_waf_until": until})
        raise AppError("waf_blocked")

    def rate_limited(self):
        self._blocked_until = time.time() + 15 * 60
        self.db.write({"cooldown": self._blocked_until})
        raise AppError("rate_limited")

    def _available(self):
        require(not self.blocked, "waf_blocked" if self.waf_stage == "vehicle_list" else "rate_limited")

    async def sms(self, phone):
        require(not self.simulation, "unsupported")
        require(isinstance(phone, str) and re.fullmatch(r"1[0-9]{10}", phone))
        async with self._lock:
            self._available()
            require(time.time() >= self._last_sms + 60, "rate_limited")
            require(self.db.read("phone_scope", digest(phone)) == digest(phone), "conflict")
            self._last_sms = time.time()
            self.db.write({"last_sms": self._last_sms})
            self._pending = None
            candidate = self._factory(api.Session(phone=phone))
            response = await asyncio.to_thread(candidate.request_sms_code, phone)
            self._check(response, sms=True)
            self._pending = (candidate, time.monotonic() + 5 * 60)
            return {"sent": True}

    async def login(self, code):
        require(not self.simulation, "unsupported")
        require(isinstance(code, str) and re.fullmatch("[0-9]{4,8}", code))
        async with self._lock:
            self._available()
            require(self._pending and time.monotonic() < self._pending[1], "expired")
            candidate, _ = self._pending
            phone = candidate.session.phone
            self._check(await asyncio.to_thread(candidate.login, phone, code), sms=True)
            self._pending = None
            require(candidate.session.token and candidate.session.account_id, "upstream_auth")
            scope = digest(str(candidate.session.account_id))
            require(self.db.read("account_scope", scope) == scope, "conflict")
            exchange = await asyncio.to_thread(candidate.car_login)
            self._check(exchange)
            require(api.car_exchange_succeeded(exchange, candidate.session), "unavailable")
            require(digest(str(candidate.session.account_id)) == scope, "upstream_auth")
            items = await self._list(candidate)
            require(items, "vehicle_unavailable")
            self.db.write({"account": _safe_session(candidate), "account_scope": scope,
                           "phone_scope": digest(phone), "reauth": None})
            self.client, self.problem = candidate, ""
            return items

    async def logout(self):
        async with self._lock:
            self._pending = None
            self.client = None
            self.db.revoke_all()
            # Keep the account/phone fingerprints so another account cannot inherit the archive.
            self.db.write({"account": None, "reauth": None})
            self.problem = ""

    async def _renew(self, *, rejected=None):
        if self.simulation:
            return
        client = self.client
        session = client.session
        if rejected is not None and rejected != session.car_token:
            return  # A sibling poll already renewed this generation.
        now = time.time()
        exp = _expires(session.car_token)
        account_exp = session.account_token_expires_at
        near_account = bool(account_exp and account_exp < now + 600)
        if rejected is None and not near_account and not (exp and exp < now + 300):
            return
        if now - self._last_renew < 60:
            require(rejected is None, "upstream_auth")
            return
        self._last_renew = now
        candidate = self._factory(deepcopy(session))
        if session.refresh_token and (near_account or rejected is not None):
            response = await asyncio.to_thread(candidate.refresh_account_token)
            self._check(response)
            require(api.account_refresh_succeeded(response, candidate.session), "unavailable")
            require(candidate.session.account_id == session.account_id, "upstream_auth")
            # The server may rotate the refresh token even if vehicle exchange later fails.
            self.db.write({"account": _safe_session(candidate)})
            self.client = candidate
            candidate = self._factory(deepcopy(candidate.session))
        response = await asyncio.to_thread(candidate.car_login)
        self._check(response)
        require(api.car_exchange_succeeded(response, candidate.session), "unavailable")
        require(candidate.session.account_id == session.account_id, "upstream_auth")
        self.db.write({"account": _safe_session(candidate)})
        self.client = candidate

    async def _list(self, client):
        # Restrict transport classification to the actual vehicle-list read.
        # Login, credential renewal and malformed data keep their own errors.
        try:
            if self.simulation:
                response = client.get_vehicle_list()
            else:
                response = await asyncio.to_thread(client.global_call, api.EP_VEHICLE_LIST)
        except HTTPError as error:
            response = {"_status": error.code}
            error.close()
        except (TimeoutError, ConnectionError, gaierror, herror, URLError, HTTPException):
            raise AppError("upstream_unavailable") from None
        if self.simulation and isinstance(response, list):
            return _valid_list(response)
        self._check(response, vehicle_list=True)
        data = response.get("data")
        require(isinstance(data, dict) and any(isinstance(data.get(key), list)
                                               for key in ("bindcars", "sharedcars")), "unavailable")
        for name in ("bindcars", "sharedcars"):
            if data.get(name) is not None:
                require(isinstance(data[name], list) and all(isinstance(row, dict) for row in data[name]), "unavailable")
                for row in data[name]:
                    raw_id = row.get("carId") or row.get("id")
                    require(raw_id is None or type(raw_id) in (str, int) and str(raw_id).strip(), "unavailable")
        # Do not let untyped aliases shadow (or duplicate) an explicitly owned/shared vehicle.
        selected = {key: data.get(key) for key in ("bindcars", "sharedcars")}
        return _valid_list(api._extract_vehicles({"data": selected}, unique=False))

    async def vehicles(self, rejected=None):
        async with self._lock:
            self._available()
            require(self.client and not self.db.read("reauth"), "upstream_auth")
            try:
                await self._renew(rejected=rejected)
                try:
                    items = await self._list(self.client)
                except AppError as err:
                    if err.code != "upstream_auth" or rejected is not None:
                        raise
                    await self._renew(rejected=self.client.session.car_token)
                    items = await self._list(self.client)
                self.problem = ""
                return items
            except AppError as error:
                if error.code == "upstream_auth":
                    self.problem = error.code
                    self.db.write({"reauth": True})
                raise

    def for_vehicle(self, vehicle):
        require(self.client is not None, "upstream_auth")
        scoped = copy(self.client)
        scoped.session = copy(self.client.session)
        scoped.session.car_vin = vehicle.vin
        scoped.session.car_type = vehicle.car_type
        scoped.session.operate_pwd = ""
        return scoped
