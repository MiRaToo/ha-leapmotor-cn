"""Check a dedicated private ModelScope demo space with a read-only gateway token.

Only the two built-in demo cars are accepted. Issuing an invitation supersedes
any unused pairing code. The demo finishes locked, windows shut and HVAC off.
Never use this on a space with a real account. No endpoint, credential, object
identifier or untrusted error text is included in the report.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import stat
import sys
import time
from uuid import uuid4

import aiohttp


_ORIGIN = re.compile(r"https://studio-[a-z0-9](?:[a-z0-9-]{0,54}[a-z0-9])?\.api-inference\.modelscope\.net")
_HEADER = "X-LeapMore-Authorization"
_VINS = ("TEST0000000000001", "TEST0000000000002")
_DEMO_PIN = "246810"
_CASES = (
    (110, {"kind": "lock", "locked": False}, {"locked": False}),
    (110, {"kind": "lock", "locked": True}, {"locked": True}),
    (230, {"kind": "window", "position": "vent"}, {"windowOpen": True, "windowPercent": [20] * 4}),
    (230, {"kind": "window", "position": "closed"}, {"windowOpen": False, "windowPercent": [0] * 4}),
    (170, {"kind": "climate", "mode": "heat", "on": True, "temp": 23.5, "fan": 3, "checkMode": True},
     {"climateOn": True, "climateMode": "heat", "climateTempC": 23.5, "climateFan": 3}),
    (170, {"kind": "climate", "mode": "cool", "on": False, "temp": 23, "fan": 2}, {"climateOn": False}),
)


def _check(condition):
    # Must still fail closed under python -O.
    if not condition:
        raise ValueError


def _private_file(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        meta = os.fstat(stream.fileno())
        _check(stat.S_ISREG(meta.st_mode) and stat.S_IMODE(meta.st_mode) == 0o600
               and meta.st_uid == os.getuid() and meta.st_nlink == 1)
        raw = stream.read(8193)
    _check(0 < len(raw) <= 8192)
    return raw.decode("ascii").splitlines()


class _Demo:
    def __init__(self, session, origin, admin, gateway):
        _check(_ORIGIN.fullmatch(origin))
        self.session, self.origin = session, origin
        self.admin, self.gateway = admin, gateway
        self.devices = {}
        self.refs = ()
        self.stage = "gateway"

    async def _request(self, path, token=None, data=None, *, error=None, anonymous=False):
        headers = {} if anonymous else {"Authorization": "Bearer " + self.gateway}
        if token:
            headers[_HEADER] = "Bearer " + token
        health = path == "/healthz"
        async with self.session.request(
            "GET" if health else "POST", self.origin + path, headers=headers,
            json=None if health else data or {}, allow_redirects=False,
        ) as response:
            if anonymous:
                _check(response.status in (401, 403))
                return response.status
            _check(response.status == (error[0] if error else 200))
            _check(response.content_type == "application/json")
            raw = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                raw.extend(chunk)
                _check(len(raw) <= 512 * 1024)
            result = json.loads(raw)
        if error:
            _check(result["error"]["code"] == error[1])
            return
        return result if health else result["result"]

    async def _status(self):
        status = await self._request("/admin/v1/status", self.admin)
        _check(status["simulated"] is True and status["scenario"] == "demo"
               and status["signed_in"] is True and status["archive_ready"] is True)
        cars = sorted(status["vehicles"], key=lambda car: car["suffix"])
        _check(len(cars) == 2)
        for i, car in enumerate(cars, 1):
            _check(car["suffix"] == _VINS[i - 1][-4:] and car["name"] == f"模拟车 {i}"
                   and car["model"] == "C10 纯电" and car["shared"] is True
                   and re.fullmatch("[0-9a-f]{32}", car["vehicle_ref"]))
        refs = tuple(car["vehicle_ref"] for car in cars)
        _check(len(set(refs)) == 2 and (not self.refs or self.refs == refs))
        self.refs = refs
        registered = {row["device_id"] for row in status["devices"]}
        _check(self.devices.keys() <= registered)
        return registered

    async def _pair(self, history):
        existing = await self._status()
        first, second = self.refs
        grants = {first: ["state", "mileage"]} if history else {
            first: ["state", "mileage", "control"], second: ["state"]}
        invite = await self._request("/admin/v1/invite", self.admin, {
            "grants": grants, "purpose": "history" if history else "full"})
        device = str(uuid4())
        _check(device not in existing and device not in self.devices)
        # Even if the reply is lost after successful pairing we can still revoke.
        self.devices[device] = None
        paired = await self._request("/api/v1/pair", data={
            "code": invite["code"], "device_id": device, "label": "Studio demo check",
            **({"purpose": "history"} if history else {})})
        token = paired["token"]
        _check(re.fullmatch("[a-zA-Z0-9_-]{43}", token) and token not in (self.admin, self.gateway)
               and token not in self.devices.values())
        self.devices[device] = token
        _check(paired["device_id"] == device and paired["protocol_version"] == 1
               and paired["auth_header"] == _HEADER)
        cars = await self._request("/api/v1/vehicles", token)
        expected = _VINS[:1] if history else _VINS
        _check(len(cars) == len(expected))
        for i, car in enumerate(sorted(cars, key=lambda row: row["vin"])):
            _check(car["id"] == self.refs[i] and car["vin"] == expected[i] and car["carType"] == "C10"
                   and car["shared"] is True and car["nickname"] == f"模拟车 {i + 1}"
                   and car["backendAccess"]["historyOnly"] is history
                   and car["grants"]["control"] is (not history and i == 0))
        return token

    async def _control(self, token, *, command=None, pin=_DEMO_PIN, error=None):
        # Recheck the fixed space before every PIN check and every submission.
        # Never copy a server-provided VIN to a command, even after validation.
        await self._status()
        target = {"vehicle_ref": self.refs[0], "vin": _VINS[0], "pin": pin}
        if command is None:
            return await self._request("/api/v1/control/verify", token, target, error=error)
        request = str(uuid4())
        result = await self._request("/api/v1/control/submit", token, {
            **target, "command": command, "request_id": request,
            "expires_at": int(time.time() * 1000) + 50_000}, error=error)
        if not error:
            _check(result["msgId"] == request and result["vehicleId"] == self.refs[0]
                   and result["vin"] == _VINS[0] and result["carType"] == "C10")
        return result

    async def _cleanup(self):
        failed = False
        for device, token in self.devices.items():
            try:
                # Admin revocation is idempotent. Never retry pairing or controls.
                for attempt in range(2):
                    try:
                        result = await self._request("/admin/v1/revoke", self.admin, {"device_id": device})
                        break
                    except (TimeoutError, aiohttp.ClientConnectionError):
                        if attempt:
                            raise
                _check(result["revoked"] is True)
                if token:
                    await self._request("/api/v1/vehicles", token, error=(401, "unauthorized"))
            except Exception:
                failed = True  # Always attempt the other device too.
        _check(not failed)

    async def run(self):
        denied = await self._request("/healthz", anonymous=True)
        health = await self._request("/healthz")
        _check(health["ready"] is True and health["auth_header"] == _HEADER)
        await self._request("/admin/v1/status", error=(401, "unauthorized"))
        await self._request("/api/v1/vehicles", error=(401, "unauthorized"))
        try:
            self.stage = "demo pairing"
            full = await self._pair(False)
            history = await self._pair(True)
            target = {"vehicle_ref": self.refs[0]}
            self.stage = "record-only access"
            info = await self._request("/api/v1/history/v1/info", history, target)
            _check(info["ready"] is True)
            forbidden = (403, "forbidden")
            await self._request("/api/v1/state", history, target, error=forbidden)
            await self._control(history, error=forbidden)
            await self._control(history, command={"kind": "lock", "locked": True}, error=forbidden)
            self.stage = "PIN validation"
            await self._control(full, pin="000000", error=(400, "pin_rejected"))
            _check((await self._control(full))["verified"] is True)
            for code, command, expected in _CASES:
                self.stage = command["kind"] + " simulation"
                receipt = await self._control(full, command=command)
                _check(receipt["commandId"] == code)
                state = await self._request("/api/v1/control/status", full, {
                    **target, "request_id": receipt["msgId"]})
                _check(state == "confirmed")
                frame = await self._request("/api/v1/state", full, {**target, "refresh": True})
                _check(frame["vehicleId"] == self.refs[0] and frame["freshness"] == "fresh"
                       and frame["reportedAt"] >= receipt["sentAt"]
                       and all(frame[key] == value for key, value in expected.items()))
        finally:
            previous, self.stage = self.stage, "device revocation (check demo registrations)"
            cleanup = asyncio.create_task(self._cleanup())
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
            self.stage = previous
        return denied


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments. Use --help.\n")


async def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--origin", required=True, help="Exact HTTPS API origin without a trailing slash")
    parser.add_argument("--admin-file", required=True, help="0600 env file with LEAPMORE_ADMIN_TOKEN")
    parser.add_argument("--token-file", required=True, help="0600 file with only the read-only platform token")
    parser.add_argument("--simulate-only", required=True, action="store_true")
    args = parser.parse_args(argv)
    demo = None
    try:
        _check(args.simulate_only and _ORIGIN.fullmatch(args.origin))
        [admin] = [line.removeprefix("LEAPMORE_ADMIN_TOKEN=") for line in _private_file(args.admin_file)
                   if line.startswith("LEAPMORE_ADMIN_TOKEN=")]
        [gateway] = _private_file(args.token_file)
        _check(re.fullmatch("[a-zA-Z0-9_.~-]{32,128}", admin) and admin != gateway
               and re.fullmatch(r"[a-zA-Z0-9_.~+/-]{16,4096}={0,2}", gateway))
        async with aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                                         timeout=aiohttp.ClientTimeout(total=20)) as session:
            demo = _Demo(session, args.origin, admin, gateway)
            denied = await demo.run()
    except Exception:
        print("FAIL:", demo.stage if demo else "arguments or private files", file=sys.stderr)
        return 1
    print(f"PASS: gateway {denied}, app 401, history read and control denial 403, PIN checked, "
          "6 simulated C10 lock/window/HVAC receipts and readbacks, 2 devices revoked (401).")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit("Interrupted. Check demo registrations.")
