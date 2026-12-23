"""Validated, VIN-scoped controls. A receipt is distinct from a vehicle observation."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from copy import copy
import http.client
import json
import re
from threading import Event
import time
from urllib.parse import urlencode

from .api import LeapmotorClient
from .app_actions import action_code, can, encode, preparation, _seat_allowed
from .app_journal import Journal, fingerprint
from .app_models import (AppError, SEATS, cloud_data, coalesce, fields, now_ms, project_state,
                         require, uuid)
from .app_plans import (appointments, charge_config, charge_edit, charge_payload, charge_values,
                        confirms_charge, edit_preheat, edit_preparation, preparation_view, preheat_view)


def capabilities(binding, vehicle):
    try:
        state = project_state(binding, vehicle)
    except AppError:
        state = {"seatLevels": {}, "tirePressureKpa": []}
    result = []
    for name, label, code in (
        ("lock", "车门锁", 110), ("windows", "车窗", 230), ("trunk", "后备箱", 130), ("shade", "遮阳帘", 240),
        ("find", "寻车", 120), ("climate", "空调", 170), ("seat_heat", "座椅加热", 301),
        ("seat_vent", "座椅通风", 370), ("steeringHeat", "方向盘加热", 320), ("mirrorHeat", "后视镜加热", 440),
        ("charge", "充电计划", 190), ("healthCharging", "健康充电", 480), ("stopCharge", "停止充电", 193),
        ("unlockChargeConnector", "解锁充电枪", 192), ("preheat", "电池预热", 161),
        ("prepare", "立即备车", 360), ("prepareSchedule", "预约备车", 361),
        ("navigation", "发送目的地", 180), ("sentry", "哨兵模式", 400),
    ):
        allowed = can(vehicle, code)
        if code in (301, 370):
            allowed = any(_seat_allowed(vehicle, pos, code == 301, state) for pos in SEATS)
        if allowed:
            result.append({"key": name, "label": label, "status": "available"})
        else:
            result.append({"key": name, "label": label, "status": "unavailable",
                           "reason": "forbidden" if str(code) not in vehicle["commandRights"] else "unsupported"})
    result.append({"key": "tpms", "label": "胎压",
                   "status": "available" if any(v is not None for v in state["tirePressureKpa"]) else "signal_missing"})
    result.append({"key": "bluetooth", "label": "蓝牙钥匙", "status": "unavailable",
                   "reason": "device_binding_unverified" if "bluetooth" in binding.scopes else "forbidden"})
    return result


def scoped_client(coord, pin=""):
    # A separate session prevents the HA automation PIN and concurrent renewals being mixed in.
    client = copy(coord.client)
    client.session = copy(coord.client.session)
    client.session.car_vin = coord.vin
    client.session.operate_pwd = pin
    client.session.operate_pwd_mode = "aes_jwt"
    return client


def _receipt(response):
    for block in (response.get("data"), response):
        if not isinstance(block, dict):
            continue
        for key in ("msgID", "msgId", "eventId"):
            value = block.get(key)
            if type(value) in (str, int) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", str(value)):
                return str(value), key == "eventId"
    value = response.get("data")
    if type(value) in (str, int) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", str(value)):
        return str(value), False
    return None, False


def _delivery_hint(response):
    for block in (response.get("data"), response):
        if isinstance(block, dict):
            value = block.get("sendType", block.get("sendtype"))
            if type(value) in (str, int) and re.fullmatch("[0-9]{1,3}", str(value)):
                return {"sendType": str(value)}
    return {}


def _query_status(response, vin):
    data = cloud_data(response, vin)
    obj = data if isinstance(data, dict) else {}
    status = str(obj.get("status", obj.get("result", ""))).strip().lower()
    if status in ("failed", "fail", "false"):
        return "failed"
    value = obj.get("state", data)
    if status == "pending" or str(value) == "0":
        return "pending"
    if status in ("success", "true") or str(value) == "1":
        return "confirmed"
    return None


def _regional_status(coord, client, vin, receipt):
    """Read the same regional result as direct mode. Never send a control here."""
    session = client.session
    identity = (session.account_id, session.user_id, session.device_id, vin)
    cached = getattr(coord, "_app_receipt_region", None)
    if cached and cached[0] == identity and cached[1] > time.monotonic():
        host = cached[2]
    else:
        route = cloud_data(client.global_call("v1/vehicle/getCarRoute", {"vin": vin}), vin)
        origin = route.get("appRegion") if isinstance(route, dict) else None
        # Only a vehicle-assigned HTTPS origin, without userinfo, paths or redirects.
        match = re.fullmatch(r"https://((?:[A-Za-z0-9-]+\.)+leapmotor\.(?:cn|com))(?::443)?/?",
                             origin if isinstance(origin, str) else "")
        if not match:
            return None
        host = match[1]
        coord._app_receipt_region = (identity, time.monotonic() + 300, host)
    params = client._legacy_params({"msgID": receipt})
    headers = {**client._account_headers(), **client.build_headers(params),
               "XFX-CDN-CROSS-NODE": session.token}
    connection = http.client.HTTPSConnection(host, timeout=client.timeout)
    try:
        connection.request("GET", "/app/app-control-service/v3/api/appremotectl/query?" + urlencode(params),
                           headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            if response.status in (401, 403, 429):
                cloud_data({"_status": response.status}, vin)
            return None
        raw = response.read(65537)
        if len(raw) > 65536:
            return None
        return _query_status(json.loads(raw), vin)
    finally:
        connection.close()


def _read_status(coord, client, receipt, regional):
    vin = coord.vin
    if isinstance(client, LeapmotorClient):
        client.timeout = min(client.timeout, 2.5)
        if regional and client.session.token and client.session.device_id:
            try:
                status = _regional_status(coord, client, vin, receipt)
                if status is not None:
                    return status
            except AppError as error:
                # Never work around an authorization, identity or rate-limit error.
                if error.code != "unavailable":
                    raise
            except (OSError, ValueError, http.client.HTTPException):
                pass
    return _query_status(client.query_command(receipt, vin), vin) or "pending"


async def _appointments(client, vehicle, preheat):
    vin = vehicle["vin"]
    require(can(vehicle, 161 if preheat else 361), "forbidden")
    fn = client.get_preheat_schedule if preheat else client.get_preparation_schedule
    response = await asyncio.to_thread(fn, vin)
    data = cloud_data(response, vin)
    require("data" in response, "unavailable")
    return appointments(data, preheat=preheat, location=vehicle["grants"]["location"])


async def _charge_plan(client, vin):
    data = cloud_data(await asyncio.to_thread(client.get_car_config, vin), vin)
    require(isinstance(data, dict) and isinstance(data.get("config"), dict), "unavailable")
    plan = data["config"].get("3")
    require(isinstance(plan, dict) and plan, "unavailable")
    return plan


class ControlService:
    def __init__(self, path, *, journal=None):
        self.journal = journal if journal is not None else Journal(path)
        self._receipts = OrderedDict()
        self._reading_receipts = {}

    async def request(self, operation, body, b, vehicle, check, refresh):
        coord = b.coordinator
        vin = vehicle["vin"]
        if operation.startswith("plans/"):
            fields(body)
            client = scoped_client(coord)
            if operation == "plans/charge":
                require(can(vehicle, 190), "forbidden")
                return charge_config(await _charge_plan(client, vin))
            preheat = operation == "plans/preheat"
            view = preheat_view if preheat else preparation_view
            return [view(row) for row in await _appointments(client, vehicle, preheat)]
        if operation == "control/charge-plan":
            fields(body, ("before", "patch"))
            require(can(vehicle, 190), "forbidden")
            return confirms_charge(body["before"], body["patch"], await _charge_plan(scoped_client(coord), vin))
        if operation == "control/status":
            fields(body, ("request_id",))
            return await self._status(b, uuid(body["request_id"]), check)
        submit = operation == "control/submit"
        fields(body, ("vin", "pin", "request_id", "expires_at", "command") if submit else ("vin", "pin"))
        require(vin == body["vin"], "vehicle_unavailable")
        require(isinstance(body["pin"], str) and re.fullmatch("[0-9]{4,6}", body["pin"]))
        if not hasattr(coord, "app_lock"):
            coord.app_lock = asyncio.Lock()
        waited = coord.app_lock.locked()
        async with coord.app_lock:
            await check(upstream=waited)
            if not submit:
                client = scoped_client(coord, body["pin"])
                try:
                    response = await asyncio.to_thread(client.verify_operate_pwd, vin)
                finally:
                    client.session.operate_pwd = ""
                cloud_data(response, vin, verify=True)
                return {"verified": True}
            return await self._submit(b, vehicle, body, check, refresh)

    async def _status(self, b, request_id, check):
        row = await asyncio.to_thread(self.journal.find, b, request_id)
        if row is None or row["stage"] in ("checking", "submitted", "delivery_unknown"):
            return "pending"
        if row["stage"] != "accepted":
            return "confirmed" if row["stage"] == "confirmed" else "failed"
        if not row["receipt"]:
            return "pending"
        await check()
        # Each caller passes its own binding and grant checks. Share only the
        # outstanding read, never a previous answer or a delivery operation.
        key = (id(b.coordinator), b.device_id, b.vehicle_ref, request_id, row["receipt"])
        return await coalesce(self._reading_receipts, key, lambda: self._query_receipt(b, request_id, row))

    async def _query_receipt(self, b, request_id, row):
        hint = self._receipts.get(request_id, {}).get("result", {})
        regional = row["kind"] in ("lock", "window") or hint.get("regionalResult") or "sendType" in hint
        status = await asyncio.to_thread(_read_status, b.coordinator, scoped_client(b.coordinator),
                                         row["receipt"], regional)
        if status == "pending":
            return status
        return await asyncio.to_thread(self.journal.finish_receipt, b, request_id, row["receipt"], status)

    async def _submit(self, binding, vehicle, body, check, refresh):
        coord = binding.coordinator
        request_id = uuid(body["request_id"])
        command = body["command"]
        code = action_code(command)
        require(can(vehicle, code), "forbidden")
        digest = fingerprint(command)
        previous = await asyncio.to_thread(self.journal.find, binding, request_id, digest)
        # The original frame may contain a location. Only keep it for a short
        # replay window, and never persist it to the command journal.
        cutoff = time.monotonic() - 300
        while self._receipts and next(iter(self._receipts.values()))["stored"] < cutoff:
            self._receipts.popitem(last=False)
        if previous is not None:
            stage = previous["stage"]
            if stage in ("accepted", "confirmed") and request_id in self._receipts:
                receipt = self._receipts[request_id]
                require(receipt["grants"] == vehicle["grants"], "forbidden")
                return receipt["result"]
            if stage in ("forbidden", "expired", "pin_rejected", "pin_locked", "pin_unset",
                         "rate_limited", "stale_state",
                         "upstream_auth", "upstream_unavailable", "unavailable", "unauthorized"):
                raise AppError(stage)
            # Never reconstruct a missing receipt from a later frame or resend after a crash.
            raise AppError("delivery_unknown")
        expires = body["expires_at"]
        require(type(expires) is int and now_ms() < expires <= now_ms() + 90_000, "expired")
        # The phone's cached state never establishes that a cloud read took
        # place. HA and standalone collectors publish a new frame on success,
        # even when a parked vehicle has not advanced its original timestamp.
        previous_frame = coord.state
        requested_at = now_ms()
        await refresh()
        vin = vehicle["vin"]
        state = project_state(binding, vehicle)
        received = state.get("receivedAt")
        polled_at = (received if coord.state is not previous_frame
                     and getattr(coord, "last_update_success", False) is True
                     and type(received) is int and received >= requested_at else None)
        payload = encode(command, vehicle, state, polled_at=polled_at)
        client = scoped_client(coord, body["pin"])
        plan = {}
        details = {}
        changes = {}
        if code == 190:
            plan = await _charge_plan(client, vin)
            # Preserve accepted changes not yet echoed by commonConfig, including HA edits.
            pending = getattr(coord, "_charge_plan_hold", {})
            plan = charge_values({**plan, **{k: value for k, (value, until) in pending.items() if until > time.time()}})
            intended = charge_edit(plan, command["plan"])
            changes = {k: v for k, v in intended.items() if v != plan[k]}
            payload = charge_payload(intended)
        elif code == 161:
            rows = await _appointments(client, vehicle, True)
            payload, target = edit_preheat(rows, command["edit"], vin)
            details["preheatTarget"] = target
        elif code == 361:
            rows = await _appointments(client, vehicle, False)
            payload, target = edit_preparation(
                rows, command["edit"], vin, lambda content: preparation(vehicle, state, content, scheduled=True))
            details["preparationTarget"] = target
        await check()
        require(now_ms() < expires, "expired")
        await asyncio.to_thread(self.journal.reserve, binding, request_id, digest, command["kind"])
        sent = 0
        loop = asyncio.get_running_loop()
        cancelled = Event()

        async def recheck():
            await check(upstream=True)
            require(now_ms() < expires, "expired")
            encode(command, vehicle, project_state(binding, vehicle), polled_at=polled_at)

        def before_send(verification):
            nonlocal sent
            cloud_data(verification, vin, verify=True)
            require(not cancelled.is_set() and now_ms() < expires, "expired")
            guard = asyncio.run_coroutine_threadsafe(recheck(), loop)
            try:
                guard.result(timeout=min(15, max(0, (expires - now_ms()) / 1000)))
            finally:
                guard.cancel()
            self.journal.update(request_id, "submitted")
            instant = now_ms()
            require(not cancelled.is_set() and instant < expires, "expired")
            sent = instant

        def submit():
            if code == 480:
                return client.healthy_charging(vin, payload, before_send=before_send)
            return client.remote_control(vin, code, payload, before_send=before_send)

        try:
            # Keep the per-car lock until the blocking request has actually stopped.
            pending = asyncio.create_task(asyncio.to_thread(submit))
            try:
                response = await asyncio.shield(pending)
            except asyncio.CancelledError:
                cancelled.set()
                try:
                    await pending
                except Exception:
                    pass
                await asyncio.to_thread(self.journal.update, request_id, "delivery_unknown" if sent else "expired")
                raise
            require(sent, "delivery_unknown")
            cloud_data(response, vin, control=True)
        except AppError as err:
            await asyncio.to_thread(self.journal.update, request_id, err.code)
            raise
        except Exception:
            code_name = "delivery_unknown" if sent else "unavailable"
            await asyncio.to_thread(self.journal.update, request_id, code_name)
            raise AppError(code_name) from None
        finally:
            client.session.operate_pwd = ""
        try:
            message, regional = _receipt(response)
            await asyncio.to_thread(self.journal.update, request_id, "accepted", message)
        except AppError:
            raise AppError("delivery_unknown") from None

        if changes:
            if hasattr(coord, "set_charge_plan_cache"):
                for k, value in changes.items():
                    coord.set_charge_plan_cache(k, value)
                coord._schedule_charge_plan_confirmation()
            else:
                if not hasattr(coord, "_charge_plan_hold"):
                    coord._charge_plan_hold = {}
                coord._charge_plan_hold.update({k: (v, time.time() + 90) for k, v in changes.items()})
        result = {"vehicleId": binding.vehicle_ref, "vin": vin, "carType": vehicle["carType"],
                  "before": state, "sentAt": sent, "planPatch": command.get("plan"), "plan": plan,
                  "commandId": None if code == 480 else code,
                  "msgId": request_id, "regionalResult": regional, **_delivery_hint(response), **details}
        self._receipts[request_id] = {"grants": vehicle["grants"], "result": result,
                                      "stored": time.monotonic()}
        while len(self._receipts) > 128:
            self._receipts.popitem(last=False)
        return result
