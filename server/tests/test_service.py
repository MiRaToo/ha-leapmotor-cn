"""Local HTTP contract and lifecycle tests. No cloud traffic or real accounts."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import secrets
import time
from uuid import uuid4

from aiohttp.test_utils import TestClient, TestServer
import pytest

from server.http import create_app, _RUNTIME
from server.simulation import FakeClient
from server.storage import Config, ProcessLock, Database
from server.leap.app_models import AppError


def settings(root):
    return Config(root / "simulation", secrets.token_bytes(32), secrets.token_urlsafe(32), True)


async def perform(client, op, params=None, token="", status=200, *, admin=False):
    prefix = "/admin/v1/" if admin else "/api/v1/"
    headers = {"Authorization": "Bearer " + token} if token else {}
    response = await client.post(prefix + op, json={} if params is None else params, headers=headers)
    assert response.status == status, (op, response.status, await response.text())
    assert response.headers["Cache-Control"] == "private, no-store"
    assert "Access-Control-Allow-Origin" not in response.headers
    return (await response.json())["result" if status == 200 else "error"]


def scenario(test):
    def run(tmp_path):
        config = settings(tmp_path)

        async def case():
            async with TestClient(TestServer(create_app(config, polling=False))) as client:
                rt = client.app[_RUNTIME]
                assert rt.config.simulation and not rt.problem
                await test(client, rt, config)
        asyncio.run(case())
    run.__name__ = test.__name__
    return run


async def pair(client, rt, scopes, *, ref=None, purpose=None):
    ref = ref or next(iter(rt.vehicles))
    invitation = await perform(client, "invite", {"grants": {ref: scopes}}, rt.config.admin, admin=True)
    body = {"code": invitation["code"], "device_id": str(uuid4()), "label": "fixture"}
    if purpose:
        body["purpose"] = purpose
    result = await perform(client, "pair", body)
    assert result["device_id"] == body["device_id"] and result["instance_id"] == rt.db.instance
    await perform(client, "pair", body, status=401)
    return result


@scenario
async def test_admin_and_device_are_separate(client, rt, config):
    response = await client.get("/healthz")
    assert await response.json() == {"ready": True}
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    for path in ("/", "/admin.js", "/admin.css"):
        text = await (await client.get(path)).text()
        assert config.admin not in text and config.key.hex() not in text
    assert (await client.get("/service.sqlite")).status == 404
    await perform(client, "status", admin=True, status=401)
    await perform(client, "vehicles", token=config.admin, status=401)
    await perform(client, "sms", {"phone": "10000000000"}, config.admin, 404, admin=True)
    await perform(client, "login", {"code": "123456"}, config.admin, 404, admin=True)
    device = await pair(client, rt, ["state"])
    await perform(client, "status", token=device["token"], status=401, admin=True)
    view = await perform(client, "status", token=config.admin, admin=True)
    assert len(view["vehicles"]) == 2 and view["devices"][0]["label"] == "fixture"
    assert view["storage"]["used_bytes"] > 0 and view["storage"]["last_ledger_at"]
    assert view["storage"]["last_backup_at"] is None and "backup_missing" in view["storage"]["warnings"]
    for op in ("info", "vehicles"):
        mobile = json.dumps(await perform(client, op, token=device["token"]))
        assert "storage" not in mobile and not any(field in mobile for field in view["storage"])
    assert not {device["token"], config.admin}.intersection(json.dumps(view).split('"'))
    assert all(c.vin not in json.dumps(view) for c in rt.vehicles.values())
    with pytest.raises(RuntimeError):
        ProcessLock(config.directory)


@pytest.mark.parametrize("studio", [False, True])
def test_app_auth_header_and_gateway_isolation(tmp_path, monkeypatch, studio):
    """A gateway credential must never authenticate an app request."""
    monkeypatch.setenv("LEAPMORE_STUDIO_PROXY", "1" if studio else "0")
    custom = "X-LeapMore-Authorization"
    origin = "http://127.0.0.1:3289"
    cfg = replace(settings(tmp_path), test_origin=origin)
    gateway = [("Authorization", "Bearer synthetic-gateway-value")] if studio else []
    admin = (custom, "Bearer " + cfg.admin)
    hint = {"auth_header": custom} if studio else {}

    async def run():
        async with TestClient(TestServer(create_app(cfg, polling=False))) as client:
            async def post(path, headers, params=None, expected=200):
                reply = await client.post(path, json=params or {}, headers=headers)
                assert reply.status == expected
                data = await reply.json()
                if expected == 401:
                    assert data == {"error": {"code": "unauthorized"}}
                    return
                return data["result"]

            assert await (await client.get("/healthz")).json() == {"ready": True, **hint}
            document = await client.get("/")
            assert ('data-studio="1"' in await document.text()) is studio
            frame = "https://www.modelscope.cn https://modelscope.cn" if studio else "'none'"
            assert f"frame-ancestors {frame};" in document.headers["Content-Security-Policy"]
            assert document.headers.get("X-Frame-Options") == (None if studio else "DENY")
            for path in ("/admin.js", "/healthz"):
                assert (await client.get(path)).headers["X-Frame-Options"] == "DENY"
            preflight = await client.options("/api/v1/vehicles", headers={"Origin": origin,
                "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": custom})
            assert preflight.status == 204 and preflight.headers["Access-Control-Allow-Origin"] == origin
            assert custom in preflight.headers["Access-Control-Allow-Headers"].split(", ")
            for path, caller in [("/admin/v1/status", origin), ("/api/v1/vehicles", "https://example.invalid")]:
                blocked = await client.options(path, headers={"Origin": caller})
                assert "Access-Control-Allow-Origin" not in blocked.headers

            status = "/admin/v1/status"
            view = await post(status, gateway + [admin])
            ref = view["vehicles"][0]["vehicle_ref"]
            assert await post(status, [(custom.lower(), admin[1])])
            standard = ("Authorization", admin[1])
            await post(status, [standard], expected=401 if studio else 200)
            await post(status, [standard, admin])
            await post(status, [standard, (custom, "invalid")], expected=401)
            await post(status, [admin, admin], expected=401)
            await post(status, [standard, standard, admin], expected=401)
            if not studio:
                await post(status, [admin, ("Authorization", "Bearer other")], expected=401)

            invitation = await post("/admin/v1/invite", gateway + [admin],
                                    {"grants": {ref: ["state", "mileage"]}})
            body = {"code": invitation["code"], "device_id": str(uuid4()), "label": "fixture"}
            for invalid in (gateway + [admin], [(custom, "")], [standard, standard]):
                await post("/api/v1/pair", invalid, body, 401)
            if not studio:
                await post("/api/v1/pair", [standard], body, 401)
            device = await post("/api/v1/pair", gateway, body)
            assert {k: device[k] for k in ("auth_header",) if k in device} == hint
            credential = "Bearer " + device["token"]
            headers = gateway + [(custom, credential)]
            await post(status, headers, expected=401)
            await post("/api/v1/vehicles", gateway + [admin], expected=401)
            await post("/api/v1/vehicles", [("Authorization", credential)], expected=401 if studio else 200)
            await post("/api/v1/vehicles", headers + [(custom, credential)], expected=401)
            if not studio:
                await post("/api/v1/vehicles", [standard, (custom, credential)], expected=401)
            cars = await post("/api/v1/vehicles", headers)
            assert len(cars) == 1 and cars[0]["id"] == ref
            await post("/api/v1/devices/revoke", headers, {"device_id": device["device_id"]})
            await post("/api/v1/vehicles", headers, expected=401)
    asyncio.run(run())


def test_reject_unknown_studio_proxy_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAPMORE_STUDIO_PROXY", "true")
    with pytest.raises(ValueError, match="LEAPMORE_STUDIO_PROXY"):
        create_app(settings(tmp_path))


@scenario
async def test_malformed_and_oversized_requests_never_echo_input(client, rt, config):
    for raw in ('[]', '{"x":NaN}', '{"x":1,"x":2}', '"hello"', '{"x":1} trailing', 'a' * 100_000):
        reply = await client.post("/admin/v1/status", data=raw, headers={"Authorization": "Bearer " + config.admin,
                                  "Content-Type": "application/json"})
        assert reply.status == 400 and (await reply.json()) == {"error": {"code": "invalid_format"}}
    response = await client.post("/api/v1/vehicles", json={}, headers=[
        ("Authorization", "Bearer " + config.admin), ("Authorization", "Bearer " + config.admin)])
    assert response.status == 401
    await perform(client, "pair?test=1", {"code": "unused"}, status=400)
    response = await client.options("/api/v1/pair", headers={"Origin": "https://example.invalid"})
    assert "Access-Control-Allow-Origin" not in response.headers
    await perform(client, "invite", {"grants": {next(iter(rt.vehicles)): ["state", "admin"]}},
                  config.admin, 400, admin=True)


@scenario
async def test_history_only_is_enforced_by_service(client, rt, config):
    ref, other = list(rt.vehicles)
    granted = await pair(client, rt, ["state", "location", "media", "control", "mileage"], purpose="history")
    token = granted["token"]
    assert (await perform(client, "info", token=token))["instance_id"] == rt.db.instance
    cars = await perform(client, "vehicles", token=token)
    assert [car["id"] for car in cars] == [ref] and cars[0]["grants"]["control"] is False
    car = {"vehicle_ref": ref, "vin": cars[0]["vin"]}
    for op in ("devices/access", "state", "control/submit", "control/verify", "media/packages", "history/trips/end"):
        await perform(client, op, {"vehicle_ref": ref}, token, 403)
    result = await perform(client, "history/trips/list", car, token)
    assert result["trips"] and result["can_end_trip"] is False
    assert round(result["trips"][0]["distance_km"], 1) == 3.6
    await perform(client, "history/trips/list", {**car, "vehicle_ref": other}, token, 409)
    await perform(client, "history/trips/list", {**car, "vin": rt.vehicles[other].vin}, token, 409)
    route = {**car, "trip_id": result["trips"][0]["id"]}
    assert (await perform(client, "history/trips/track", route, token))["points"]
    await perform(client, "history/trips/track", {**route, "omit_location": True}, token, 403)
    assert not rt.account.client.sent
    await perform(client, "devices/revoke", {"device_id": granted["device_id"]}, token)
    await perform(client, "vehicles", token=token, status=401)


@scenario
async def test_record_invitation_cannot_be_upgraded_or_consumed_by_wrong_mode(client, rt, config):
    ref = next(iter(rt.vehicles))
    for scopes in (["state"], ["state", "mileage", "control"], ["state", "mileage", "media"]):
        await perform(client, "invite", {"purpose": "history", "grants": {ref: scopes}},
                      config.admin, 403, admin=True)
    ticket = await perform(client, "invite", {"purpose": "history", "grants": {ref: ["state", "mileage"]}},
                           config.admin, admin=True)
    claim = {"device_id": str(uuid4()), "code": ticket["code"]}
    assert await perform(client, "pair", claim, status=403) == {"code": "history_only"}
    assert not rt.db.devices()
    device = await perform(client, "pair", {**claim, "purpose": "history"})
    assert rt.db.devices()[0]["history_only"]
    vehicle = (await perform(client, "vehicles", token=device["token"]))[0]
    assert vehicle["backendAccess"]["historyOnly"] and not vehicle["grants"]["location"]
    await perform(client, "state", {"vehicle_ref": ref}, token=device["token"], status=403)
    await perform(client, "pair", {**claim, "purpose": "history"}, status=401)


@scenario
async def test_full_invitation_can_sync_without_inheriting_location(client, rt, config):
    ref = next(iter(rt.vehicles))
    full = ["state", "mileage", "location", "media", "control", "bluetooth", "bluetooth_key"]
    for purpose, with_location in (("full", False), ("history", True)):
        scopes = full if purpose == "full" else ["state", "mileage", "location"]
        ticket = await perform(client, "invite", {"purpose": purpose, "grants": {ref: scopes}},
                               config.admin, admin=True)
        params = {"code": ticket["code"], "device_id": str(uuid4()), "purpose": "history"}
        await perform(client, "pair", {**params, "location": True}, status=400)
        device = await perform(client, "pair", params)
        token = device["token"]
        vehicle, = await perform(client, "vehicles", token=token)
        assert vehicle["grants"] == {"control": False, "location": with_location, "mileage": True}
        assert vehicle["backendAccess"] == {"historyOnly": True, "media": False, "bluetoothStatus": False}
        car = {"vehicle_ref": ref, "vin": rt.vehicles[ref].vin}
        trip = (await perform(client, "history/trips/list", car, token))["trips"][0]
        await perform(client, "history/trips/track", {**car, "trip_id": trip["id"]}, token,
                      200 if with_location else 403)
        for scope in ("location", "media"):
            target = {"device_id": device["device_id"], "vehicle_ref": ref, "enabled": True}
            assert await perform(client, scope, target, config.admin, 403, admin=True) == {"code": "history_only"}
    assert not rt.account.client.sent


@scenario
async def test_device_access_is_local_and_is_not_a_vehicle_grant(client, rt, config):
    ref, other = list(rt.vehicles)
    first = await pair(client, rt, ["state", "control"], ref=ref)
    second = await pair(client, rt, ["state"], ref=ref)
    args, token = {"vehicle_ref": ref}, first["token"]
    attempts = []

    def unavailable():
        attempts.append("list")
        return {"code": 0, "_status": 503, "data": {"bindcars": []}, "_raw": "private error"}

    rt.account.client.get_vehicle_list = unavailable
    assert await perform(client, "devices/access", args, token) == {"vehicleId": ref, "control": True}
    assert await perform(client, "devices/access", args, second["token"]) == {"vehicleId": ref, "control": False}
    await perform(client, "devices/access", {"vehicle_ref": other}, token, 409)
    await perform(client, "devices/access", {**args, "device_id": second["device_id"]}, token, 400)
    await perform(client, "devices/access", {**args, "enabled": True}, second["token"], 400)
    await perform(client, "devices/access", args, config.admin, 401)
    await perform(client, "devices/access", args, status=401)
    assert not attempts
    submit = {**args, "vin": rt.vehicles[ref].vin, "command": {"kind": "find"}, "pin": "246810",
              "request_id": str(uuid4()), "expires_at": int(time.time() * 1000) + 40_000}
    for op, params in (("vehicles", {}), ("state", args), ("control/submit", submit)):
        assert await perform(client, op, params, token, 503) == {"code": "upstream_unavailable"}
    assert len(attempts) == 3 and not rt.account.client.sent and len(rt.db.devices()) == 2
    rt.account._blocked_until = time.time() + 60
    assert await perform(client, "vehicles", token=token, status=429) == {"code": "rate_limited"}
    assert await perform(client, "devices/access", args, token) == {"vehicleId": ref, "control": True}
    assert len(attempts) == 3


def test_offline_restart_allows_local_access_and_withdrawal_but_no_vehicle_calls(tmp_path, monkeypatch):
    async def run():
        cfg = settings(tmp_path)
        async with TestClient(TestServer(create_app(cfg, polling=False))) as client:
            rt = client.app[_RUNTIME]
            ref, other = list(rt.vehicles)
            grants = {ref: ["state", "control", "media", "location"], other: ["state"]}
            ticket = await perform(client, "invite", {"grants": grants}, cfg.admin, admin=True)
            device = await perform(client, "pair", {"code": ticket["code"], "device_id": str(uuid4())})
            history = await pair(client, rt, ["state", "mileage"], ref=ref, purpose="history")
        attempts = []

        def timeout(_self):
            attempts.append("startup")
            raise TimeoutError("private timeout")

        monkeypatch.setattr(FakeClient, "get_vehicle_list", timeout)
        async with TestClient(TestServer(create_app(cfg, polling=False))) as client:
            rt = client.app[_RUNTIME]
            args, token = {"vehicle_ref": ref}, device["token"]
            assert rt.problem == "upstream_unavailable" and not rt.vehicles
            assert await perform(client, "devices/access", args, token) == {"vehicleId": ref, "control": True}
            assert await perform(client, "devices/access", {"vehicle_ref": other}, token) == {
                "vehicleId": other, "control": False}
            await perform(client, "devices/access", args, history["token"], 403)
            for op in ("vehicles", "state", "control/submit"):
                assert await perform(client, op, {} if op == "vehicles" else args, token, 503) == {
                    "code": "upstream_unavailable"}
            target = {**args, "device_id": device["device_id"]}
            for scope in ("location", "media", "control"):
                view = await perform(client, scope, {**target, "enabled": False}, cfg.admin, admin=True)
                device_view = next(d for d in view["devices"] if d["device_id"] == device["device_id"])
                assert scope not in device_view["grants"][ref]
            assert await perform(client, "devices/access", args, token) == {"vehicleId": ref, "control": False}
            assert len(attempts) == 1
            await perform(client, "control", {**target, "enabled": True}, cfg.admin, 503, admin=True)
            assert await perform(client, "devices/access", args, token) == {"vehicleId": ref, "control": False}
            await perform(client, "devices/revoke", {"device_id": device["device_id"]}, token)
            await perform(client, "devices/access", args, token, 401)
            await perform(client, "vehicles", token=token, status=401)
            assert len(attempts) == 2 and not rt.vehicles and not rt.account.client.sent
    asyncio.run(run())


@scenario
async def test_only_admin_may_adjust_existing_per_vehicle_control(client, rt, config):
    ref, other = list(rt.vehicles)
    phone = await pair(client, rt, ["state"], ref=ref)
    token = phone["token"]
    request = {"vehicle_ref": ref, "device_id": phone["device_id"], "enabled": True}
    await perform(client, "control", request, token, 401, admin=True)
    await perform(client, "control", request, token, 404)
    await perform(client, "control", {**request, "vehicle_ref": other}, config.admin, 409, admin=True)
    await perform(client, "control", {**request, "scopes": ["control"]}, config.admin, 400, admin=True)
    view = await perform(client, "control", request, config.admin, admin=True)
    assert view["devices"][0]["grants"] == {ref: ["state", "control"]}
    car, = await perform(client, "vehicles", token=token)
    assert car["backendAccess"]["control"] and car["grants"]["control"]
    assert not car["grants"]["mileage"] and not car["grants"]["location"]
    await perform(client, "control", {**request, "enabled": False}, config.admin, admin=True)
    car, = await perform(client, "vehicles", token=token)
    assert not car["backendAccess"]["control"] and not car["grants"]["control"]
    history = await pair(client, rt, ["state", "mileage", "control"], purpose="history", ref=ref)
    denied = await perform(client, "control", {**request, "device_id": history["device_id"]},
                           config.admin, 403, admin=True)
    assert denied == {"code": "history_only"}
    car, = await perform(client, "vehicles", token=history["token"])
    assert "control" not in car["backendAccess"] and not car["grants"]["control"]


@scenario
async def test_admin_data_permissions_gate_current_reads_and_do_not_grant_control(client, rt, config):
    ref, other = list(rt.vehicles)
    device = await pair(client, rt, ["state", "mileage"], ref=ref)
    token = device["token"]
    args = {"vehicle_ref": ref}
    target = {**args, "device_id": device["device_id"], "enabled": True}
    for scope in ("location", "media"):
        await perform(client, scope, target, token, 401, admin=True)
        await perform(client, scope, target, token, 404)
        await perform(client, scope, {**target, "vehicle_ref": other}, config.admin, 409, admin=True)
        await perform(client, scope, {**target, "enabled": 1}, config.admin, 400, admin=True)
        await perform(client, scope, {**target, "scope": "control"}, config.admin, 400, admin=True)
    await perform(client, "bluetooth", target, config.admin, 404, admin=True)
    assert rt.db.devices()[0]["grants"] == {ref: ["state", "mileage"]}
    route = {**args, "vin": rt.vehicles[ref].vin}
    trip = (await perform(client, "history/trips/list", route, token))["trips"][0]
    for scope, location, media in (("location", True, False), ("media", True, True),
                                   ("location", False, True), ("media", False, False)):
        view = await perform(client, scope, {**target, "enabled": location if scope == "location" else media},
                             config.admin, admin=True)
        assert token not in str(view)
        car, = await perform(client, "vehicles", token=token)
        assert car["grants"] == {"control": False, "location": location, "mileage": True}
        assert car["backendAccess"]["media"] is media and not car["backendAccess"]["bluetoothStatus"]
        state = await perform(client, "state", args, token)
        assert (state["latitude"] is not None) is location and (state["longitude"] is not None) is location
        await perform(client, "history/trips/track", {**route, "trip_id": trip["id"]}, token, 200 if location else 403)
        await perform(client, "media/manifest", args, token, 200 if media else 403)
        await perform(client, "media/parking", args, token, 200 if location and media else 403)
    assert rt.db.devices()[0]["grants"] == {ref: ["state", "mileage"]} and not rt.account.client.sent


@scenario
async def test_invitation_scope_checks_only_requested_vehicles(client, rt, config):
    ref, other = list(rt.vehicles)
    api = rt.account.client
    a, b = api.vehicles
    api.vehicles[0] = replace(a, raw={**a.raw, "moduleRights": "400"})
    for scope in ("location", "control"):
        await perform(client, "invite", {"grants": {ref: ["state", scope], other: ["state", scope]}},
                      config.admin, 403, admin=True)
    granted = await pair(client, rt, ["state", "mileage"], ref=ref)
    api.vehicles[0] = replace(a, raw={**a.raw, "expireTime": 1_655_000_000_000})
    # A separate expired share must not block a new invitation for the other vehicle.
    second = await pair(client, rt, ["state", "control", "location"], ref=other)
    assert (await perform(client, "vehicles", token=second["token"]))[0]["vin"] == b.vin
    api.vehicles[0] = a
    car = (await perform(client, "vehicles", token=granted["token"]))[0]
    assert car["grants"] == {"mileage": True, "location": False, "control": False}


@scenario
async def test_partial_vehicle_identity_does_not_unpair_existing_phone(client, rt, config):
    ticket = await pair(client, rt, ["state", "mileage"])
    api = rt.account.client
    car = api.vehicles[0]
    api.vehicles[0] = replace(car, car_id="")
    await perform(client, "vehicles", token=ticket["token"], status=503)
    assert len(rt.db.devices()) == 1
    api.vehicles[0] = car
    assert (await perform(client, "vehicles", token=ticket["token"]))[0]["vin"] == car.vin


@scenario
async def test_pair_code_and_installation_are_single_use(client, rt, config):
    grants = {next(iter(rt.vehicles)): ["state", "mileage"]}
    first = rt.db.invite(grants, rt.vehicles)["code"]
    second = rt.db.invite(grants, rt.vehicles)["code"]
    await perform(client, "pair", {"device_id": str(uuid4()), "code": first}, status=401)
    ticket = {"device_id": str(uuid4()), "code": second}
    responses = await asyncio.gather(*(client.post("/api/v1/pair", json=ticket) for _ in range(4)))
    assert sorted(r.status for r in responses) == [200, 401, 401, 401]
    for r in responses:
        await r.read()
    rt.db.revoke({"device_id": ticket["device_id"]})
    code = rt.db.invite(grants, rt.vehicles)["code"]
    await perform(client, "pair", {**ticket, "code": code}, status=409)
    # Failed transactions cannot spend the code for the legitimate fresh installation.
    await perform(client, "pair", {"device_id": str(uuid4()), "code": code})
    expired = rt.db.invite(grants, rt.vehicles)["code"]
    with rt.db.connection as db:
        db.execute("UPDATE invitations SET expires_ms=1")
    await perform(client, "pair", {"device_id": str(uuid4()), "code": expired}, status=401)


@scenario
async def test_removed_vehicle_never_reappears_in_grant(client, rt, config):
    ref, other = list(rt.vehicles)
    grants = {ref: ["state"], other: ["state", "mileage"]}
    token = rt.db.pair({"code": rt.db.invite(grants, rt.vehicles)["code"], "device_id": str(uuid4())})["token"]
    ticket = rt.db.invite(grants, rt.vehicles)["code"]
    original = rt.account.client.vehicles.pop(0)
    await rt.admin("refresh", {})
    assert list(rt.vehicles) == [other]
    assert list(rt.db.devices()[0]["grants"]) == [other]
    await perform(client, "devices/access", {"vehicle_ref": ref}, token, 409)
    assert await perform(client, "devices/access", {"vehicle_ref": other}, token) == {
        "vehicleId": other, "control": False}
    await perform(client, "pair", {"code": ticket, "device_id": str(uuid4())}, status=401)
    rt.account.client.vehicles.insert(0, original)
    await rt.admin("refresh", {})
    assert not rt.vehicles[ref].options["record"]
    assert [v["id"] for v in await perform(client, "vehicles", token=token)] == [other]
    await perform(client, "devices/access", {"vehicle_ref": ref}, token, 409)
    rt.account.client.vehicles.clear()
    await rt.admin("refresh", {})
    await perform(client, "devices/access", {"vehicle_ref": other}, token, 401)


@scenario
async def test_authorized_backup_and_fresh_restore(client, rt, config):
    device = await pair(client, rt, ["state", "mileage"])
    ref = next(iter(rt.vehicles))
    unused = rt.db.invite({ref: ["state"]}, rt.vehicles)["code"]
    marker = "fake-long-lived-upstream-credential"
    rt.db.write({"account": {"token": marker}})
    await perform(client, "backup", {"confirm": "export"}, device["token"], 401, admin=True)
    assert rt.status()["storage"]["last_backup_at"] is None
    headers = {"Authorization": "Bearer " + config.admin}
    snapshot = await client.post("/admin/v1/backup", json={"confirm": "export"}, headers=headers)
    assert snapshot.status == 200
    data = await snapshot.read()
    assert rt.status()["storage"]["last_backup_at"] is not None
    for word in (device["token"], config.admin, config.key.hex(), unused, marker, rt.vehicles[ref].vin):
        assert word.encode() not in data
    headers["Content-Type"] = "application/octet-stream"
    for broken in (b"not a backup", data[:-24], data[:150] + bytes([data[150] ^ 1]) + data[151:]):
        assert (await client.post("/admin/v1/restore", data=broken, headers=headers)).status == 400
    result = await (await client.post("/admin/v1/restore", data=data, headers=headers)).json()
    ref_id = result["result"]["restore_id"]
    restored = Database(replace(config, directory=config.base / ("import-" + ref_id) / "simulation"))
    try:
        assert restored.instance != rt.db.instance and not restored.devices() and not restored.read("account")
        assert not restored.read("last_backup_at") and not restored.read("running:" + ref)
        assert not any(row["record"] for row in restored.read("vehicles").values())
        with pytest.raises(AppError):
            restored.pair({"code": unused, "device_id": str(uuid4())})
        assert restored.read("ledger:" + ref + ":trips")["trips"]
    finally:
        restored.close()
    assert rt.db.read("account")["token"] == marker and len(await rt.resolve(device["token"])) == 1
    assert not list(config.directory.glob(".transfer-*"))


@scenario
async def test_read_only_location_and_command_idempotence(client, rt, config):
    ref = next(iter(rt.vehicles))
    token = (await pair(client, rt, ["state", "control", "mileage"]))["token"]
    car = {"vehicle_ref": ref, "vin": rt.vehicles[ref].vin}
    state = await perform(client, "state", {"vehicle_ref": ref}, token)
    assert state.get("longitude") is None and state["locationAllowed"] is False
    rid = str(uuid4())
    submit = {**car, "command": {"kind": "find"}, "pin": "246810", "request_id": rid,
              "expires_at": int(time.time() * 1000) + 40_000}
    assert (await perform(client, "control/submit", submit, token))["msgId"] == rid
    await perform(client, "control/submit", submit, token)
    assert len(rt.account.client.sent) == 1
    await perform(client, "control/submit", {**submit, "command": {"kind": "lock", "locked": True}}, token, 409)
    assert len(rt.account.client.sent) == 1
    for database in config.directory.glob("*.sqlite*"):
        content = database.read_bytes()
        assert not content.startswith(b"SQLite format 3")
        assert all(value.encode() not in content for value in (token, config.admin, car["vin"], "246810"))


@scenario
async def test_phone_completion_http_keeps_the_original_code_and_only_a_known_reason(client, rt, config):
    from unittest.mock import patch

    ref = next(iter(rt.vehicles))
    token = (await pair(client, rt, ["state", "bluetooth", "control"], ref=ref))["token"]
    for code, field, status, expected in [
        ("delivery_unknown", "result", 502, {"code": "delivery_unknown", "reason": "bluetooth_signature"}),
        ("bluetooth_not_sent", None, 503, {"code": "bluetooth_not_sent"}),
        ("delivery_unknown", "private-upstream-detail", 502, {"code": "delivery_unknown"}),
        ("conflict", "result", 409, {"code": "conflict"}),
    ]:
        with patch.object(rt.service, "handle", side_effect=AppError(code, signature_field=field)) as handle:
            error = await perform(client, "bluetooth/complete", {"vehicle_ref": ref}, token, status=status)
            assert error == expected
            handle.assert_awaited_once()


@scenario
async def test_standalone_bluetooth_query_is_not_phone_enrollment(client, rt, config):
    ref = next(iter(rt.vehicles))
    device = await pair(client, rt, ["state", "bluetooth", "control"], ref=ref)
    token = device["token"]
    args = {"vehicle_ref": ref}
    info = await perform(client, "info", token=token)
    assert info["bluetooth_enrollment"] == "unsupported"
    status = await perform(client, "bluetooth/status", args, token)
    assert status == {"enrollment": "unsupported", "continuation": "unsupported",
                      "reason": "pairing_scope_required", "door_access": "allowed"}
    for purpose in ("enroll", "continue"):
        error = await perform(client, "bluetooth/authorize",
                              {**args, "purpose": purpose, "request_id": str(uuid4()), "grant_id": str(uuid4())},
                              token, status=404)
        assert error == {"code": "unsupported"}


def test_powertrain_changes_only_paired_vehicle_and_survives_restart(tmp_path):
    async def run():
        cfg = settings(tmp_path)
        async with TestClient(TestServer(create_app(cfg, polling=False))) as client:
            rt = client.app[_RUNTIME]
            ref = next(iter(rt.vehicles))
            car = rt.vehicles[ref]
            before = rt.db.read("vehicles", {})
            token = (await pair(client, rt, ["state", "control", "mileage"], ref=ref))["token"]
            args = {"vehicle_ref": ref, "expected": "auto", "preference": "bev"}
            vehicle, = await perform(client, "vehicles", token=token)
            assert vehicle["powertrainWritable"] and vehicle["powertrainPreference"] == "auto"
            history = {"vehicle_ref": ref, "vin": car.vin}
            original = (await perform(client, "history/trips/list", history, token))["trips"]
            assert original
            result = await perform(client, "settings/powertrain", args, token)
            assert result == {"preference": "bev"} and not car.reev
            before[car.vin]["powertrain"] = "bev"
            assert rt.db.read("vehicles", {}) == before
            assert not rt.account.client.sent
        async with TestClient(TestServer(create_app(cfg, polling=False))) as client:
            vehicle, = await perform(client, "vehicles", token=token)
            assert vehicle["powertrainPreference"] == vehicle["declaredPowertrain"] == "bev"
            assert (await perform(client, "history/trips/list", history, token))["trips"] == original
            for value, expected in (("reev", "bev"), ("auto", "reev")):
                result = await perform(client, "settings/powertrain",
                                       {**args, "expected": expected, "preference": value}, token)
                assert result["preference"] == value
    asyncio.run(run())
