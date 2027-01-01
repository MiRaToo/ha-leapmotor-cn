"""Optional HA transport and device enrollment for LeapMore v1."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
from ipaddress import ip_address
import json
import secrets
import time
from uuid import uuid4

from .account_runtime import account_key
from .app_history import HISTORY_OPERATIONS
from .app_lan import LanTransport, MAX_BODY, PATH as LAN_PATH, device_key, invitation as lan_invitation
from .app_models import (AppError, Binding, HISTORY_SCOPES, SCOPES, fields, now_ms, paired_scopes,
                         pairing_phone_key, require, uuid, valid_bluetooth_key_scopes)
from .app_service import AppService, OPERATIONS
from .app_phone_cloud import CloudPhoneProvider
from .const import DOMAIN

MANAGER = "leapmotor.app_v1"
PREFIX = "leapmotor/app/v1/"
HTTP_OPERATIONS = {"vehicles", "state", "control/submit", "control/status", "bluetooth/complete", "bluetooth/status", "bluetooth/authorize"}
ENABLED = "leapmore_enabled"
SCOPES_KEY = "leapmore_scopes"
CONTROL_DEVICES = "leapmore_control_devices"
LOCATION_DEVICES = "leapmore_location_devices"
MEDIA_DEVICES = "leapmore_media_devices"
DEVICE_FIELDS = {"control": CONTROL_DEVICES, "location": LOCATION_DEVICES, "media": MEDIA_DEVICES}
PAIR = "leapmore_pair"
PAIR_LAN = "leapmore_lan_pair"
PAIR_HISTORY_ONLY = "leapmore_history_only"
PAIR_HISTORY_LOCATION = "leapmore_history_location"
EXTRA = "leapmore_extra_vehicles"
REVOKE = "leapmore_revoke"
REF = "leapmore_vehicle_ref"
_HISTORY_LABEL = "仅记录 · "
_OPERATIONS = OPERATIONS | {"pair", "devices/revoke"} | {"history/" + op for op in HISTORY_OPERATIONS}


@dataclass(frozen=True, slots=True)
class DeviceEdit:
    """An authenticated admin's explicit selections for this vehicle only."""

    admin: str
    # The registration digest stays in this flow, never in the browser or options.
    before: dict[str, tuple[str, frozenset[str], str]] = field(repr=False)
    selected: dict[str, frozenset[str]]


async def _active_admin(hass, user_id):
    require(isinstance(user_id, str) and user_id, "forbidden")
    user = await hass.auth.async_get_user(user_id)
    require(user and user.id == user_id and user.is_active and user.is_admin, "forbidden")
    return user_id


async def current_lan_admin(hass):
    """Use only the authenticated HA user attached to the actual options request."""
    from homeassistant.components.http import KEY_HASS_USER, current_request

    request = current_request.get()
    user = request.get(KEY_HASS_USER) if request is not None else None
    require(user and user.is_active and user.is_admin, "forbidden")
    return await _active_admin(hass, user.id)


def _hash(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _lan_digest(credential):
    # The HTTPS lookup always has exactly two fields (HA user, bearer token).
    return _hash("lan-device", credential.public_id, credential.key.hex())


def _vin(entry):
    return str(entry.data.get("vin") or entry.data.get("car_vin") or "").strip().upper()


def _identity(entry):
    """A replacement login or VIN may not silently inherit this grant."""
    data = entry.data
    vin = _vin(entry)
    account = str(data.get("account_id") or "").strip()
    if not account and (phone := account_key(data.get("phone"))):
        # The vehicle session's user_id may identify the owner of a shared
        # car. Only the actual login can authorize a phone across renewals.
        account = "phone:" + phone
    require(vin and account, "vehicle_unavailable")
    return _hash(entry.entry_id, vin, account, data.get("vehicle_source", ""))


def _same_login(entry, coordinator):
    session = getattr(getattr(coordinator, "client", None), "session", None)
    account = str(entry.data.get("account_id") or "").strip()
    if account:
        return str(getattr(session, "account_id", "") or "").strip() == account
    phone = account_key(entry.data.get("phone"))
    return bool(phone) and account_key(getattr(session, "phone", None)) == phone


def _scopes(options):
    if options.get(ENABLED) is not True:
        return frozenset()
    return (frozenset(options.get(SCOPES_KEY, [])) & SCOPES) | {"state"}


def _device_grant(dev):
    """Upgrade the original paired-device shape conservatively, independently of HA sync."""
    version = dev.get("version")
    require(type(version) is int and version in (1, 2), "unauthorized")
    if version == 2:
        require(type(dev.get("history_only")) is bool, "unauthorized")
        return dev
    # Version 1 attached this fixed prefix to every record-only enrollment.
    # A name collision can only narrow access. Preserve the narrowed scopes
    # and store a dedicated flag so later checks never rely on a display name.
    label = dev.get("label")
    require(isinstance(label, str) and label.strip(), "unauthorized")
    require(type(dev.get("history_only", False)) is bool, "unauthorized")
    history_only = dev.get("history_only", False) or label.startswith(_HISTORY_LABEL.rstrip())
    return {**dev, "version": 2, "history_only": history_only}


def _secure(request):
    if request is None:
        return False
    if request.secure:
        return True
    try:
        # A reverse proxy can connect from loopback even when the original
        # request is remote. The local development exception is direct only.
        if any(k.lower() == "forwarded" or k.lower().startswith("x-forwarded-")
               for k in request.headers):
            return False
        host = request.url.host
        return ip_address(request.remote).is_loopback and (
            host == "localhost" or ip_address(host).is_loopback)
    except (AttributeError, TypeError, ValueError):
        return False


class Manager:
    """One private HA store. Never persist raw invitations or device bearer tokens."""

    def __init__(self, hass, store, data):
        self.hass = hass
        self.store = store
        self.data = data or {"instance_id": str(uuid4()), "devices": {}}
        self.pending = {}
        self.attempts = {}
        self._unsaved = False
        self.lock = asyncio.Lock()
        self.service = AppService(self.data["instance_id"],
                                  hass.config.path(".storage", "leapmotor_app_commands.sqlite"), self.resolve,
                                  phone_provider=CloudPhoneProvider(), phone_registered=self._phone_registered)
        self.lan = LanTransport(self, hass.config.path(".storage", "leapmotor_app_lan_nonces.sqlite"))

    async def _phone_registered(self, target):
        from .app_journal import fingerprint
        async with self.lock:
            require(not self._unsaved, "unavailable")
            return any(fingerprint([device["phone_key"]]) == target
                       for device in self.data["devices"].values() if device.get("phone_key"))

    def devices(self, entry_id):
        return {dev["device_id"]: dev["label"] for dev in self.data["devices"].values()
                if entry_id in dev["grants"]}

    def editable_devices(self, entry):
        """Eligible registrations for this login and car. Exclude all history pairings."""
        rows = {}
        if not _scopes(entry.options):
            return rows
        for digest, stored in self.data["devices"].items():
            grant = stored["grants"].get(entry.entry_id)
            if not grant or grant["ref"] != entry.options.get(REF) or "state" not in grant["scopes"]:
                continue
            try:
                dev = _device_grant(stored)
                if dev["history_only"] or grant["identity"] != _identity(entry):
                    continue
            except AppError:
                continue
            active = _scopes(entry.options).intersection(grant["scopes"], DEVICE_FIELDS)
            rows[dev["device_id"]] = (dev["label"], active, digest)
        return rows

    def _entries(self):
        return {e.entry_id: e for e in self.hass.config_entries.async_entries(DOMAIN)}

    def _valid_grants(self, grants, *, history_only=False):
        entries = self._entries()
        loaded = self.hass.data.get(DOMAIN, {})
        for entry_id, grant in grants.items():
            entry, coord = entries.get(entry_id), loaded.get(entry_id)
            if not entry or coord is None or getattr(coord, "app_unloading", False):
                continue
            options = entry.options
            scopes = paired_scopes(_scopes(options) & frozenset(grant["scopes"]), history_only=history_only)
            if ("state" not in scopes or options.get(REF) != grant["ref"]
                    or not _same_login(entry, coord) or _identity(entry) != grant["identity"]):
                continue
            vin = _vin(entry)
            if str(coord.vin).strip().upper() != vin or coord.entry.entry_id != entry_id:
                continue
            if sum(_vin(e) == vin for e in entries.values()) != 1:
                continue
            yield Binding(grant["ref"], "", scopes, coord)

    async def resolve(self, digest):
        # Wait for an ongoing scope reduction or revocation to reach storage.
        async with self.lock:
            require(not self._unsaved, "unavailable")
            devices = self.data["devices"]
            stored = devices.get(digest)
            if not stored:
                return []
            dev = _device_grant(stored)
            await _active_admin(self.hass, dev["approved_by"])
            now = now_ms()
            if dev is not stored or now - dev.get("last_used_at", 0) >= 15 * 60_000:
                await self._save({**devices, digest: {**dev, "last_used_at": now}})
            bindings = [
                Binding(b.vehicle_ref, dev["device_id"], b.scopes, b.coordinator,
                        history_only=dev["history_only"],
                        phone_key=dev.get("phone_key", "") if "bluetooth_key" in b.scopes else "")
                for b in self._valid_grants(dev["grants"], history_only=dev["history_only"])
            ]
            if not bindings:
                # OptionsFlowWithReload briefly removes the coordinator. This
                # cannot authorize any request, but the phone is still paired.
                entries = self._entries()
                for eid, grant in dev["grants"].items():
                    entry = entries.get(eid)
                    coord = self.hass.data.get(DOMAIN, {}).get(eid)
                    if (entry and (coord is None or getattr(coord, "app_unloading", False))
                            and _scopes(entry.options) and entry.options.get(REF) == grant["ref"]
                            and not getattr(entry, "disabled_by", None) and _identity(entry) == grant["identity"]):
                        raise AppError("unavailable")
            return bindings

    async def _save(self, devices, *, lan=None):
        data = {**self.data, "devices": devices}
        if lan is not None:
            data["lan"] = lan
        try:
            await self.store.async_save(data)
            # HA Store may log a write error and return normally. Verify the
            # persisted grants before acknowledging pairing or revocation.
            require(await self.store.async_load() == data, "unavailable")
        except (Exception, asyncio.CancelledError):
            # Retain only withdrawals, never a failed new enrollment. The
            # administrator can re-save the options after fixing storage.
            self._unsaved = True
            safe = {}
            for key, dev in devices.items():
                old = self.data["devices"].get(key)
                if old is None:
                    continue
                grants = {eid: {**g, "scopes": sorted(set(g["scopes"]) & set(old["grants"][eid]["scopes"]))}
                          for eid, g in dev["grants"].items() if eid in old["grants"]}
                if grants:
                    safe[key] = {**dev, "grants": grants}
            self.data = {**self.data, "devices": safe}
            raise
        self.data = data
        self._unsaved = False

    def pairing_grants(self, entry, options, extra=(), *, history_only=False, history_location=False):
        """Validate all selected vehicles before preview and again on activation."""
        require(type(history_only) is bool)
        grants = {}
        entries = self._entries()
        for key in (entry.entry_id, *extra):
            target = entries.get(key)
            require(target is not None, "vehicle_unavailable")
            opts = options if key == entry.entry_id else target.options
            scopes = _scopes(opts)
            require(scopes and opts.get(REF), "forbidden")
            require(valid_bluetooth_key_scopes(scopes), "bluetooth_key_requirements")
            if history_only:
                require("mileage" in scopes, "mileage_required")
                scopes &= HISTORY_SCOPES
                if not history_location:
                    scopes -= {"location"}
            grants[key] = {"ref": opts[REF], "identity": _identity(target), "scopes": sorted(scopes)}
        return grants

    async def configure(self, entry, options, *, code="", extra=(), revoke=(), history_only=False,
                        history_location=False, lan_admin=None, preview_grants=None,
                        device_edit: DeviceEdit | None = None):
        """Apply revocations before returning from the options flow."""
        async with self.lock:
            require(type(history_only) is bool and (not history_only or code))
            require(type(history_location) is bool and (not history_location or history_only))
            credential = None
            if lan_admin is not None:
                require(await current_lan_admin(self.hass) == lan_admin, "forbidden")
                credential = lan_invitation(code)
            else:
                require(len(code) <= 40)
            invitation = self.pairing_grants(entry, options, extra, history_only=history_only,
                                             history_location=history_location) if code else None
            if preview_grants is not None:
                # Another admin may have edited an extra car or changed its login
                # while the approval form was open. Require a new preview then.
                require(preview_grants == invitation, "forbidden")
            entry_id = entry.entry_id
            enabled = _scopes(options)
            require(valid_bluetooth_key_scopes(enabled), "bluetooth_key_requirements")
            if device_edit is not None:
                require(await current_lan_admin(self.hass) == device_edit.admin, "forbidden")
                before = device_edit.before
                # Recheck the entire selection under lock, including registration identity.
                require(self.editable_devices(entry) == before, "forbidden")
                require(device_edit.selected.keys() <= DEVICE_FIELDS.keys(), "forbidden")
                gaining = set()
                for scope, selected in device_edit.selected.items():
                    require(selected <= before.keys(), "forbidden")
                    additions = {did for did in selected if scope not in before[did][1] and did not in revoke}
                    if additions:
                        require(scope in enabled and options.get(REF) == entry.options.get(REF), "forbidden")
                        gaining.update(additions)
                for did in gaining:
                    dev = self.data["devices"][before[did][2]]
                    await _active_admin(self.hass, dev["approved_by"])
                    require(list(self._valid_grants({entry_id: dev["grants"][entry_id]})),
                            "vehicle_unavailable")
            self.pending = {key: row for key, row in self.pending.items()
                            if row["until"] > time.monotonic() and entry_id not in row["grants"]}
            devices = {}
            for key, dev in self.data["devices"].items():
                grants = dict(dev["grants"])
                if entry_id in grants:
                    if dev["device_id"] in revoke:
                        continue
                    if not enabled:
                        grants.pop(entry_id)
                    else:
                        old = grants[entry_id]
                        kept = set(old["scopes"]) & enabled
                        did = dev["device_id"]
                        if device_edit is not None and did in device_edit.before:
                            for scope, selected in device_edit.selected.items():
                                if did not in selected:
                                    kept.discard(scope)
                                elif scope in enabled:
                                    kept.add(scope)
                        kept = paired_scopes(kept, history_only=dev.get("history_only", False))
                        grants[entry_id] = {**old, "scopes": sorted(kept)}
                if grants:
                    devices[key] = {**dev, "grants": grants}
                    if not any("bluetooth_key" in grant["scopes"] for grant in grants.values()):
                        devices[key].pop("phone_key", None)
            if self._unsaved or devices != self.data["devices"]:
                await self._save(devices)
            if invitation is not None:
                row = {"until": time.monotonic() + 300, "grants": invitation, "history_only": history_only,
                       "history_location": history_location}
                if credential:
                    row.update(credential=credential, approved_by=lan_admin)
                    self.pending[_hash("lan-invite", credential.public_id)] = row
                else:
                    self.pending[_hash(code)] = row

    def lan_credential(self, ident):
        """Look up no user data and do no disk I/O before authenticated decryption."""
        config = self.data.get("lan")
        epoch = config["epoch"] if config else None
        if config is not None:
            require(isinstance(epoch, str) and len(epoch) == 32, "unavailable")
        row = self.pending.get(_hash("lan-invite", ident))
        if row and row["until"] > time.monotonic():
            return row["credential"], epoch
        # Previously authorized phones still need an authenticated revocation
        # response. Key derivation grants no operations without a live device.
        require(config, "unauthorized")
        return device_key(config["master"], ident), epoch

    async def _pair(self, user_id, params, *, credential=None, epoch=None):
        fields(params, ("device_id", "label") if credential else ("code", "device_id", "label"),
               ("purpose", "phone_key"))
        phone_key = pairing_phone_key(params)
        require("purpose" not in params or params["purpose"] == "history")
        label = params["label"]
        require(isinstance(label, str) and 1 <= len(label.strip()) <= 64 and label.isprintable())
        device_id = uuid(params["device_id"])
        if credential:
            pending_key = _hash("lan-invite", credential.public_id)
        else:
            code = params["code"]
            require(isinstance(code, str) and len(code) <= 40)
            pending_key = _hash(code.strip().upper())
        async with self.lock:
            require(not self._unsaved, "unavailable")
            row = self.pending.get(pending_key)
            if credential:
                require(row and row.get("credential") is credential and credential.invitation, "unauthorized")
                user_id = await _active_admin(self.hass, row["approved_by"])
            now = time.monotonic()
            attempts = [t for t in self.attempts.get(user_id, []) if now - t < 60]
            require(len(attempts) < 10, "rate_limited")
            self.attempts[user_id] = attempts + [now]
            require(row and row["until"] > now, "unauthorized")
            history_only = params.get("purpose") == "history"
            # Reject the wrong pairing screen without spending a one-time code.
            require(not row["history_only"] or history_only, "history_only")
            current = {b.vehicle_ref: b.scopes for b in self._valid_grants(row["grants"])}
            require(len(current) == len(row["grants"]), "vehicle_unavailable")
            if row["history_only"]:
                require(all("mileage" in scopes for scopes in current.values()), "forbidden")
            grants = {key: {**grant, "scopes": sorted(current[grant["ref"]])}
                      for key, grant in row["grants"].items()}
            if not phone_key:
                for grant in grants.values():
                    grant["scopes"] = sorted(set(grant["scopes"]) - {"bluetooth_key"})
            if history_only:
                label = _HISTORY_LABEL + label.strip()[:50]
                allowed = HISTORY_SCOPES if row["history_location"] else HISTORY_SCOPES - {"location"}
                grants = {key: {**grant, "scopes": sorted(set(grant["scopes"]) & allowed)}
                          for key, grant in grants.items() if "mileage" in grant["scopes"]}
                require(grants, "forbidden")
            devices = self.data["devices"]
            require(not any(dev["device_id"] == device_id for dev in devices.values()), "conflict")
            lan = None
            if credential:
                lan = self.data.get("lan") or {"master": secrets.token_hex(32), "epoch": epoch}
                require(epoch and lan["epoch"] == epoch, "unavailable")
                device = device_key(lan["master"], secrets.token_hex(16))
                digest, token = _lan_digest(device), device.token
            else:
                token = secrets.token_urlsafe(32)
                digest = _hash(user_id, token)
            created = now_ms()
            dev = {"device_id": device_id, "label": label.strip(), "approved_by": user_id,
                   "grants": grants, "created_at": created, "last_used_at": created, "version": 2,
                   "history_only": history_only}
            if phone_key and any("bluetooth_key" in grant["scopes"] for grant in grants.values()):
                dev["phone_key"] = phone_key
            if credential:
                dev["transport"] = "lan-v1"
            self.pending.pop(pending_key)
            await self._save({**devices, digest: dev}, lan=lan)
            self.attempts.pop(user_id, None)
            return {"token": token, "device_id": device_id, "protocol_version": 1,
                    "instance_id": self.data["instance_id"]}

    async def _revoke(self, digest, params):
        fields(params, ("device_id",))
        async with self.lock:
            dev = self.data["devices"].get(digest)
            require(dev and dev["device_id"] == params["device_id"], "unauthorized")
            await self._save({key: d for key, d in self.data["devices"].items() if key != digest})
        return {"revoked": True}

    async def handle_lan(self, credential, epoch, operation, params):
        if credential.invitation:
            require(operation == "pair", "unauthorized")
            return await self._pair(None, params, credential=credential, epoch=epoch)
        digest = _lan_digest(credential)
        require(not self._unsaved and self.data.get("lan", {}).get("epoch") == epoch, "unavailable")
        dev = self.data["devices"].get(digest)
        require(dev and dev.get("transport") == "lan-v1", "unauthorized")
        await _active_admin(self.hass, dev["approved_by"])
        require(operation in _OPERATIONS and operation != "pair", "unsupported")
        if operation == "devices/revoke":
            return await self._revoke(digest, params)
        if operation == "media/packages":
            require(params.get("delivery") == "chunks-v1", "unsupported")
        return await self.service.handle(operation, params, digest)

    async def handle(self, operation, params, token, user, request):
        require(user and user.is_admin and user.is_active and user.id, "forbidden")
        require(_secure(request), "forbidden")
        require(isinstance(params, dict) and isinstance(token, str) and len(token) <= 128)
        if operation == "pair":
            require(not token)
            return await self._pair(user.id, params)
        digest = _hash(user.id, token)
        if operation == "devices/revoke":
            return await self._revoke(digest, params)
        return await self.service.handle(operation, params, digest)


async def async_register(hass):
    """Register only fixed command names and the small, authenticated native subset."""
    if MANAGER in hass.data:
        return
    from aiohttp import web
    import voluptuous as vol
    from homeassistant.components import websocket_api
    from homeassistant.components.http import KEY_HASS_USER, HomeAssistantView, current_request
    from homeassistant.helpers.storage import Store

    store = Store(hass, 1, "leapmotor_app_devices", private=True, atomic_writes=True)
    manager = Manager(hass, store, await store.async_load())
    hass.data[MANAGER] = manager

    def ws_handler(operation):
        @websocket_api.websocket_command({
            vol.Required("type"): PREFIX + operation,
            vol.Required("device_token"): str,
            vol.Required("params"): dict,
        })
        @websocket_api.require_admin
        @websocket_api.async_response
        async def command(hass, connection, msg):
            try:
                result = await manager.handle(operation, msg["params"], msg["device_token"],
                                              connection.user, current_request.get())
                connection.send_result(msg["id"], result)
            except AppError as err:
                connection.send_error(msg["id"], err.code, err.code)
            except Exception:
                connection.send_error(msg["id"], "unavailable", "unavailable")
        return command

    class NativeView(HomeAssistantView):
        url = "/api/leapmotor/app/v1/{operation:.*}"
        name = "api:leapmotor:app:v1"
        requires_auth = True

        async def post(self, request, operation):
            headers = {"Cache-Control": "no-store"}
            try:
                require(operation in HTTP_OPERATIONS, "unsupported")
                require(request.content_type == "application/json")
                require(not request.content_length or request.content_length <= 64 * 1024)
                raw = bytearray()
                async for part in request.content.iter_chunked(16 * 1024):
                    require(len(raw) + len(part) <= 64 * 1024)
                    raw.extend(part)
                body = json.loads(raw.decode("utf-8"))
                fields(body, ("device_token", "params"))
                result = await manager.handle(operation, body["params"], body["device_token"],
                                              request.get(KEY_HASS_USER), request)
                return web.json_response({"result": result}, headers=headers)
            except AppError as err:
                error = err.public_error()
            except (ValueError, TypeError):
                error = {"code": "invalid_format"}
            except Exception:
                error = {"code": "unavailable"}
            status = {"unauthorized": 401, "forbidden": 403, "unsupported": 404, "conflict": 409,
                      "rate_limited": 429, "unavailable": 503, "upstream_unavailable": 503,
                      "bluetooth_not_sent": 503, "delivery_unknown": 502}.get(error["code"], 400)
            return web.json_response({"error": error}, headers=headers, status=status)

    class LanView(HomeAssistantView):
        url = LAN_PATH
        name = "api:leapmotor:lan:v1"
        # This isolated view authenticates a scoped device inside the envelope.
        # The HA session and its HTTP/WS views remain entirely separate.
        requires_auth = False
        max_body_size = MAX_BODY

        async def post(self, request):
            headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
            try:
                if request.get(KEY_HASS_USER) is None:
                    result = await manager.lan.handle(request)
                    if result is not None:
                        return web.json_response(result, headers=headers)
            except Exception:
                pass
            return web.json_response({}, status=400, headers=headers)

    for operation in sorted(_OPERATIONS - {"bluetooth/complete"}):
        websocket_api.async_register_command(hass, ws_handler(operation))
    hass.http.register_view(NativeView())
    hass.http.register_view(LanView())
