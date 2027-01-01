"""Vehicle account operations for a paired mobile installation.

The host owns the only cloud login. Use its normal vehicle route, account
client and identity. No phone-supplied URL, account, device override, PIN,
stored certificate import, challenge relay or background enrollment.
"""
from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from copy import copy
from dataclasses import dataclass
from hashlib import sha256
import json
import re
import secrets
import ssl
import time
from urllib.parse import urlencode, urlsplit

from . import api
from .app_models import AppError, require


@dataclass(frozen=True, repr=False)
class Prepared:
    address: str | None
    origin: str
    identity: tuple
    phone_public_key: bytes
    protocol_minor: int | None = None
    calibration: str | None = None

    @property
    def installation(self):
        return sha256(self.phone_public_key).hexdigest()[:32]


def _client(coordinator, vehicle):
    source = coordinator.client
    session = copy(source.session)
    require(session.token and session.usable and session.account_id and session.device_id
            and not coordinator.session_problem, "upstream_auth")
    require(coordinator.vin == vehicle["vin"] and type(vehicle["carType"]) is str, "vehicle_unavailable")
    # Use the fresh server-side projection for this VIN, never the host's last selected car.
    session.car_vin, session.car_type, session.operate_pwd = vehicle["vin"], vehicle["carType"], ""
    # A request must not mutate the recorder's shared session or routing cache.
    return api.LeapmotorClient(session, timeout=7)


def _identity(client):
    s = client.session
    return s.account_id, s.device_id, s.car_vin


_AUTH_CODES = frozenset(map(str, api.AUTH_ERROR_CODES))
_SIGNATURE_CODES = frozenset(map(str, api.SIGNATURE_ERROR_CODES))


def _success(response, *, submitted=False):
    failure = "delivery_unknown" if submitted else "unavailable"
    require(isinstance(response, dict), failure)
    status = response.get("_status", 200)
    require(type(status) is int, failure)
    http_errors = {429: "rate_limited", 401: "upstream_auth", 403: "forbidden"}
    if status in http_errors:
        raise AppError(http_errors[status])
    require(200 <= status < 300 and "_raw" not in response, failure)

    # Some services put their business outcome in result under a successful
    # HTTP envelope. Never let an ambiguous reply roll back a submitted grant.
    codes = {k: response[k] for k in ("code", "status", "result") if k in response}
    errors = {}
    for field, value in codes.items():
        require(type(value) in (int, str), failure)
        code = str(value)
        require(re.fullmatch(r"[0-9]{1,10}", code), failure)
        if code in ("0", "200"):
            continue
        if code in ("429", "1023"):
            errors[field] = "rate_limited"
        elif code in ("403", "40"):
            errors[field] = "forbidden"
        elif code in _AUTH_CODES:
            errors[field] = "upstream_auth"
        elif code in _SIGNATURE_CODES:
            errors[field] = "bluetooth_signature"
        else:
            errors[field] = failure
    if errors:
        require(len(set(errors.values())) == 1, failure)
        kind = next(iter(errors.values()))
        if kind == "bluetooth_signature":
            raise AppError(failure, signature_field=next(iter(errors)))
        raise AppError(kind)
    if api.is_auth_error(response):
        raise AppError("upstream_auth")
    require(codes and response.get("success", True) is True, failure)
    return response.get("data", response)


def _protocol_minor(version):
    # Only explicit Bluetooth versions identify the two supported wire formats.
    if not isinstance(version, str) or not re.fullmatch(r"(?:1\.[89]|2\.[0-9]{1,3})(?:\.[0-9]{1,3})?", version):
        return None
    return 8 if version.startswith("1.8") else 9


def _calibration(text):
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]{1,3};[0-9]{1,3}\.[0-9]{2};[0-9]{1,3};[0-9]{1,3}", text):
        return None
    distance, coefficient, unlock, lock = map(int, text.replace(".", "").split(";"))
    if 1 <= distance <= 255 and 1 <= coefficient <= 65535 and 1 <= unlock <= lock - 4 and lock <= 255:
        return text
    return None


def _profile(*rows, version, prepared=None):
    """Keep only unambiguous hints from existing VIN-scoped reads."""
    versions = {_protocol_minor(version)}
    calibrations = set()
    if prepared:
        versions.add(prepared.protocol_minor)
        calibrations.add(prepared.calibration)
    for row in rows:
        info = row.get("bluetoothInfo")
        if isinstance(info, str) and len(info) <= 256 and info.isprintable():
            versions.add(_protocol_minor(info.rsplit(",", 1)[-1].strip()))
        calibrations.add(_calibration(row.get("anchorPointParams")))
    versions.discard(None)
    calibrations.discard(None)
    return (versions.pop() if len(versions) == 1 else None,
            calibrations.pop() if len(calibrations) == 1 else None)


def _prepare(client, vin, phone_key, discovery=False):
    # Both direct clients use this configuration to look up a Bluetooth address.
    response = client.car_call(api.EP_VEHICLE_CONFIG, {
        "appVersion": client.session.version, "osType": "Android", "vin": vin,
    })
    data = _success(response)
    require(isinstance(data, dict) and data.get("vin", vin) == vin, "vehicle_unavailable")
    config = data.get("config")
    section = config.get("4") if isinstance(config, dict) else None
    bluetooth = section if isinstance(section, dict) else {}
    require(all(row.get("vin", vin) == vin for row in (response, config, bluetooth) if isinstance(row, dict)),
            "vehicle_unavailable")
    raw = bluetooth.get("mac")
    # CoreBluetooth does not expose a peripheral MAC. Only an explicitly negotiated
    # iOS first enrollment may use a VIN-confirmed, successful config without a hint.
    # Mismatched VINs, invalid addresses and failed requests always stop here.
    if (discovery is True and data.get("vin") == vin and isinstance(config, dict)
            and ("4" not in config or isinstance(section, dict)) and raw in (None, "")):
        address = None
    else:
        require(type(raw) is str and re.fullmatch(r"(?:[a-fA-F0-9]{12}|(?:[a-fA-F0-9]{2}:){5}[a-fA-F0-9]{2})", raw.strip()),
                "bluetooth_address")
        mac = raw.strip().replace(":", "").upper()
        require(mac not in ("000000000000", "FFFFFFFFFFFF"), "bluetooth_address")
        address = ":".join(mac[i:i+2] for i in range(0, 12, 2))
    origin = client._legacy_vehicle_base(vin)
    parsed = urlsplit(origin)
    require(parsed.scheme == "https" and not (parsed.path or parsed.username or parsed.password
            or parsed.fragment or parsed.query) and parsed.port in (None, 443)
            and re.fullmatch(r"(?:[a-zA-Z0-9-]+\.)+leapmotor\.(?:com|cn)", parsed.hostname or ""), "unavailable")
    recipient = base64.b64decode(phone_key, validate=True)
    require(len(recipient) == 91, "forbidden")
    minor, calibration = _profile(response, data, bluetooth, version=bluetooth.get("version"))
    return Prepared(address, origin, _identity(client), recipient, minor, calibration)


def _connect(host):
    conn = api._IPv4FirstHTTPSConnection(host, timeout=9, context=ssl.create_default_context())
    try:
        conn.connect()
        conn.auto_open = 0
        return conn
    except BaseException:
        conn.close()
        raise


def _request(client, prepared, gateway):
    require(_identity(client) == prepared.identity, "upstream_auth")
    require(re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", client.session.account_id), "upstream_auth")
    vin = client.session.car_vin
    form = client._legacy_params({"vin": vin}, enrollment_public_key=prepared.phone_public_key)
    require(form["deviceID"] == prepared.installation, "forbidden")
    headers = {**client._account_headers(), "Content-Type": "application/x-www-form-urlencoded",
               "XFX-CDN-VRS": "v4", "XFX-CDN-CROSS-NODE": client.session.token}
    if gateway:
        headers.update(client.build_headers(form))
        headers.update(nonce=str(1_000_000 + secrets.randbelow(9_000_000)), digest="")
    return urlencode(form).encode(), headers


def _synchronize(conn, body, headers):
    path = api.API_PREFIX + "v3/api/bluetoothkey/combine/syncBluetoothKeys"
    try:
        conn.request("POST", path, body=body, headers=headers)
        response = conn.getresponse()
        require(200 <= response.status < 300 or response.status in (401, 403, 429), "delivery_unknown")
        if response.status in (401, 403, 429):
            return _success({"_status": response.status}, submitted=True)
        raw = response.read(65537)
        require(len(raw) <= 65536, "delivery_unknown")
        return json.loads(raw)
    finally:
        conn.close()


def _activation(reply, prepared):
    """Validate before sealing, and never forward unrelated upstream fields."""
    data = _success(reply, submitted=True)
    require(isinstance(data, dict), "delivery_unknown")
    grant = data.get("bluetoothKey", reply.get("bluetoothKey", data))
    account, _, vin = prepared.identity
    target = prepared.installation
    require(isinstance(grant, dict) and grant.get("vin") == vin, "delivery_unknown")
    # Refuse conflicts and device-restricted responses. Do not rebind a
    # certificate or substitute a handset identifier for the host's login.
    for row in (reply, data, grant):
        require(row.get("vin", vin) == vin and str(row.get("accountId", account)) == str(account)
                and row.get("deviceID", target) == target and row.get("deviceId", target) == target
                and not any(field in row for field in ("targetDevice", "targetDeviceId", "targetPhone",
                                                       "boundDeviceId", "hardwareId"))
                and not row.get("revoked") and not row.get("expired") and not row.get("deviceBound"),
                "delivery_unknown")
    material = {}
    for field in ("ecdhPublicKey", "passwordCard", "plainText", "signResult"):
        value = grant.get(field)
        require(type(value) is str and 0 < len(value) <= 4096 and value.isascii() and value.isprintable(),
                "delivery_unknown")
        material[field] = value
    kind = grant.get("keyType", 0)
    require(type(kind) in (str, int) and str(kind) in ("0", "1"), "delivery_unknown")
    # These two non-secret identifiers are consumed by the original native
    # protocol. They are only present in the sealed reply to that phone.
    hint = {"address": prepared.address} if prepared.address else {"discovery": "corebluetooth-v1"}
    minor, calibration = _profile(reply, data, grant, version=grant.get("protocolVersion"), prepared=prepared)
    if minor is not None:
        hint["protocolMinor"] = minor
    if calibration is not None:
        hint["calibration"] = calibration
    return {**material, "keyType": int(kind), **hint,
            "account": account, "installation": target}


class CloudPhoneProvider:
    corebluetooth = True

    def __init__(self):
        # A hint for one explicitly approved recovery, never an automatic retry.
        self._gateway_hints = OrderedDict()

    @staticmethod
    def ready(c):
        client = c.client
        if not isinstance(client, api.LeapmotorClient) or c.session_problem:
            return False
        s = client.session
        return bool(s.account_id and s.device_id and s.usable and s.token)

    async def prepare(self, c, vehicle, phone_key, *, discovery=False):
        try:
            return await asyncio.to_thread(_prepare, _client(c, vehicle), vehicle["vin"], phone_key, discovery)
        except AppError:
            raise
        except Exception:
            raise AppError("unavailable") from None

    async def enroll(self, c, vehicle, prepared, *, before_send, recovery):
        center = urlsplit(prepared.origin).hostname
        gateway = urlsplit(api.BASE_URL).hostname
        use_gateway = center == gateway or self._gateway_hints.get(recovery, 0) > time.monotonic()
        opening = asyncio.create_task(asyncio.to_thread(_connect, gateway if use_gateway else center))
        try:
            conn = await asyncio.shield(opening)
        except asyncio.CancelledError:
            def close_late(task):
                if not task.cancelled() and task.exception() is None:
                    task.result().close()
            opening.add_done_callback(close_late)
            raise
        except Exception:
            raise AppError("bluetooth_not_sent") from None
        try:
            # Refresh the session snapshot and timestamp after DNS/TLS, before journaling.
            body, headers = _request(_client(c, vehicle), prepared, use_gateway)
            revision = await before_send("gateway" if use_gateway else "center")
        except BaseException:
            conn.close()
            raise
        self._gateway_hints.pop(recovery, None)
        reply = None
        try:
            reply = await asyncio.to_thread(_synchronize, conn, body, headers)
            return _activation(reply, prepared)
        except AppError as exc:
            if (exc.signature_field and not use_gateway and isinstance(reply, dict)
                    and set(reply) <= {"code", "status", "result", "message", "description", "msg", "data", "success"}
                    and reply.get("data") in (None, {}, "") and reply.get("success", False) is False):
                self._gateway_hints[revision] = time.monotonic() + 900
                if len(self._gateway_hints) > 128:
                    self._gateway_hints.popitem(last=False)
            raise
        except Exception:
            raise AppError("delivery_unknown") from None
