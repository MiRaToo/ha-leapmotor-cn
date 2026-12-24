"""Standalone device grants, using only synthetic cars and temporary SQLCipher files."""
import asyncio
import base64
from contextlib import closing
from dataclasses import replace
import json
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
import pytest

from server.backup import restore, snapshot
from server.leap.app_models import AppError, SCOPES, now_ms
from server.runtime import Runtime
from server.storage import Database, digest, open_database
from server.tests.test_recording import config, instance
from server.tests.test_simulation_controls import Phone

FULL = ["state", "mileage", "control", "bluetooth", "bluetooth_key"]


def public_key():
    key = ec.generate_private_key(ec.SECP256R1()).public_key()
    return base64.b64encode(key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).decode()


def key_count(db):
    return db.connection.execute("SELECT COUNT(*) FROM device_phone_keys").fetchone()[0]


def test_admin_scope_validation_and_legacy_clients(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            other = next(ref for ref in rt.vehicles if ref != car.ref)
            for missing in ("control", "bluetooth"):
                bad = [name for name in FULL if name != missing]
                with pytest.raises(AppError, match="^forbidden$"):
                    await rt.admin("invite", {"grants": {car.ref: FULL, other: bad}})
            with pytest.raises(AppError, match="^forbidden$"):
                await rt.admin("invite", {"grants": {car.ref: FULL}, "purpose": "history"})
            for scopes, extra in (
                (FULL, {}), (FULL, {"phone_key": public_key(), "purpose": "history"}),
                (FULL[:-1], {"phone_key": public_key()}), (["state", "bluetooth"], {"phone_key": public_key()}),
            ):
                invitation = await rt.admin("invite", {"grants": {car.ref: scopes}})
                claims = {"device_id": str(uuid4()), "code": invitation["code"]}
                with pytest.raises(AppError, match="^invalid_format$"):
                    rt.db.pair({**claims, "phone_key": ""})
                receipt = rt.db.pair({**claims, **extra})
                assert set(receipt) == {"device_id", "instance_id", "token", "protocol_version"}
                binding, = await rt.resolve(receipt["token"])
                assert not binding.phone_key and key_count(rt.db) == 0
                assert "bluetooth_key" not in binding.scopes
                saved = next(d for d in rt.db.devices() if d["device_id"] == receipt["device_id"])
                assert "bluetooth_key" not in saved["grants"][car.ref]

    asyncio.run(run())


def test_phone_key_persists_only_on_authorized_vehicle_and_not_in_backup(tmp_path):
    cfg, key = config(tmp_path), public_key()

    async def run():
        async with instance(cfg) as (rt, car):
            other = next(ref for ref in rt.vehicles if ref != car.ref)
            invitation = await rt.admin("invite", {"grants": {car.ref: FULL, other: ["state", "bluetooth"]}})
            device = rt.db.pair({"device_id": str(uuid4()), "code": invitation["code"], "phone_key": key})
            token = device["token"]
            assert key_count(rt.db) == 1
            assert key not in str(device) and key not in str(rt.status())
            vehicles = await rt.service.handle("vehicles", {}, token)
            assert key not in str(vehicles)
            access = {v["id"]: v["backendAccess"] for v in vehicles}
            basic = {"media", "bluetoothStatus", "historyOnly", "control"}
            assert set(access[car.ref]) == basic | {"keyDiscovery", "keyRecovery", "keyValidity"}
            from server.leap.app_journal import fingerprint
            assert access[car.ref]["keyRecovery"] == "manual-v1"
            assert access[car.ref]["keyValidity"] == "vehicle-v1"
            assert await rt._phone_registered(fingerprint([key]))
            assert access[car.ref]["keyDiscovery"] == "corebluetooth-v1"
            assert set(access[other]) == basic
            assert {v["id"]: v["backendAccess"]["control"] for v in vehicles} == {car.ref: True, other: False}

        path = tmp_path / "temporary.leapmore-backup"
        snapshot(cfg, path)
        restored = restore(cfg, path)
        with closing(Database(replace(cfg, directory=cfg.base / ("import-" + restored) / "simulation"))) as copy:
            assert not copy.devices() and key_count(copy) == 0
        async with instance(cfg) as (rt, _):
            bindings = {b.vehicle_ref: b for b in await rt.resolve(token)}
            assert bindings[car.ref].phone_key == key and key not in repr(bindings[car.ref])
            assert not bindings[other].phone_key
            rt.db.forget_vehicle(car.ref)
            remaining, = await rt.resolve(token)
            assert not remaining.phone_key and key_count(rt.db) == 0
            assert not await rt._phone_registered(fingerprint([key]))
            for cleanup in ("device", "admin", "all"):
                ticket = await rt.admin("invite", {"grants": {other: FULL}})
                phone = rt.db.pair({"device_id": str(uuid4()), "code": ticket["code"], "phone_key": key})
                assert key_count(rt.db) == 1
                if cleanup == "all":
                    rt.db.revoke_all()
                else:
                    rt.db.revoke({"device_id": phone["device_id"]}, phone["token"] if cleanup == "device" else None)
                assert key_count(rt.db) == 0

    asyncio.run(run())


def test_existing_device_before_key_schema_stays_unprivileged(tmp_path):
    cfg = config(tmp_path)
    cfg.directory.mkdir()
    token = str(uuid4())
    with closing(open_database(cfg.directory / "service.sqlite", cfg.key)) as conn, conn:
        conn.execute("""CREATE TABLE devices (
            id TEXT PRIMARY KEY, digest TEXT UNIQUE NOT NULL, label TEXT NOT NULL, issued_ms INTEGER NOT NULL,
            grants TEXT NOT NULL, history_only INTEGER NOT NULL DEFAULT 0)""")
        conn.execute("INSERT INTO devices VALUES(?,?,?,?,?,0)",
                     (str(uuid4()), digest(token), "legacy", 1, json.dumps({"car": FULL[:-1]})))
    with closing(Database(cfg)) as db:
        binding, = db.resolve(token, {"car": object()})
        assert binding.scopes == frozenset(FULL[:-1]) and not binding.phone_key and not key_count(db)


@pytest.mark.parametrize("restricted", [True, False])
def test_pending_legacy_code_retains_only_explicit_history_location(tmp_path, restricted):
    cfg = config(tmp_path)
    cfg.directory.mkdir()
    code = str(uuid4())
    grants = {"first": ["state", "mileage", "location"], "second": ["state", "mileage"]}
    with closing(open_database(cfg.directory / "service.sqlite", cfg.key)) as conn, conn:
        conn.execute("""CREATE TABLE invitations (
            digest TEXT PRIMARY KEY, expires_ms INTEGER NOT NULL, grants TEXT NOT NULL,
            history_only INTEGER NOT NULL DEFAULT 0)""")
        conn.execute("INSERT INTO invitations VALUES(?,?,?,?)",
                     (digest(code), now_ms() + 60_000, json.dumps(grants), int(restricted)))
    with closing(Database(cfg)) as db:
        claim = {"code": code, "device_id": str(uuid4())}
        if restricted:
            with pytest.raises(AppError, match="^history_only$"):
                db.pair(claim)
        device = db.pair({**claim, "purpose": "history"})
    with closing(Database(cfg)) as db:
        first, second = db.resolve(device["token"], {"first": object(), "second": object()})
        assert first.history_only and first.scopes == set(grants["first"])
        assert second.history_only and second.scopes == set(grants["second"])
        with pytest.raises(AppError, match="^unauthorized$"):
            db.pair({**claim, "purpose": "history"})


async def pair_device(rt, grants, *, restricted=False, **options):
    invitation = await rt.admin("invite", {"grants": grants, **({"purpose": "history"} if restricted else {})})
    return rt.db.pair({"code": invitation["code"], "device_id": str(uuid4()), **options})


def permission(device, ref, enabled=True):
    return {"device_id": device["device_id"], "vehicle_ref": ref, "enabled": enabled}


def test_key_request_requires_door_rights_on_each_selected_vehicle_regardless_of_model(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, _):
            ref, other = list(rt.vehicles)
            cars = rt.account.client.vehicles
            original = cars[1]
            for family in ("C11", "T03", "B10", "C16"):
                cars[1] = replace(original, car_type=family)
                current = (await rt.admin("refresh", {}))["vehicles"]
                assert set(current[1]["pairing_scopes"]) == SCOPES
                phone = await pair_device(rt, {ref: FULL, other: FULL}, phone_key=public_key())
                first, second = await rt.resolve(phone["token"])
                assert first.phone_key and first.phone_key == second.phone_key
                report = await rt.service.handle("diagnostics/summary", {"vehicle_ref": other}, phone["token"])
                assert report["bluetooth"]["installationRegistered"] and report["bluetooth"]["doorAllowed"]
                assert "recording" in report and "polling" in report and "TEST000" not in json.dumps(report)
            for change in (replace(original, raw={**original.raw, "rightList": "120"}),
                           replace(original, car_type="T03", raw={**original.raw, "rightList": "120"})):
                cars[1] = change
                current = (await rt.admin("refresh", {}))["vehicles"]
                assert set(current[0]["pairing_scopes"]) == SCOPES
                assert set(current[1]["pairing_scopes"]) == SCOPES - {"bluetooth_key"}
                with pytest.raises(AppError, match="^forbidden$"):
                    await rt.admin("invite", {"purpose": "full", "grants": {ref: FULL, other: FULL}})
                phone = await pair_device(rt, {ref: FULL, other: FULL[:-1]}, phone_key=public_key())
                first, second = await rt.resolve(phone["token"])
                assert first.phone_key and not second.phone_key
                assert second.scopes == set(FULL[:-1])
            assert not rt.account.client.sent and not rt.service._phones.receipts
    asyncio.run(run())


def test_editing_location_and_media_preserves_sibling_devices_cars_and_phone_key(tmp_path):
    async def run():
        cfg = config(tmp_path)
        async with instance(cfg) as (rt, _):
            ref, other = list(rt.vehicles)
            key = public_key()
            grants = {ref: FULL, other: ["state", "location"]}
            device = await pair_device(rt, grants, phone_key=key)
            sibling = await pair_device(rt, grants, phone_key=public_key())
            before = {d["device_id"]: d for d in rt.db.devices()}
            await asyncio.gather(*(rt.admin(name, permission(device, ref)) for name in ("media", "location")))
            after = {d["device_id"]: d for d in rt.db.devices()}
            assert before[sibling["device_id"]] == after[sibling["device_id"]]
            updated = after[device["device_id"]]["grants"]
            assert set(updated[ref]) == SCOPES and updated[other] == grants[other]
            for scope in ("location", "media"):
                await rt.admin(scope, permission(device, ref))
            assert {d["device_id"]: d for d in rt.db.devices()} == after
        async with instance(cfg) as (rt, _):
            first, second = await rt.resolve(device["token"])
            assert first.scopes == SCOPES and first.phone_key == key
            assert second.scopes == {"state", "location"} and not second.phone_key
            rt.db.write({"reauth": True})
            for name in ("media", "location"):
                await rt.admin(name, permission(device, ref, False))
                with pytest.raises(AppError, match="^upstream_auth$"):
                    await rt.admin(name, permission(device, ref))
            assert {d["device_id"]: d for d in rt.db.devices()} == before
            assert (await rt.resolve(device["token"]))[0].phone_key == key
            assert not rt.account.client.sent and not rt.service._phones.receipts
    asyncio.run(run())


def test_new_data_grants_recheck_sharing_and_never_grant_control(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            device = await pair_device(rt, {car.ref: ["state"]})
            cars = rt.account.client.vehicles
            original = cars[0]
            cars[0] = replace(original, raw={**original.raw, "moduleRights": "400"})
            with pytest.raises(AppError, match="^forbidden$"):
                await rt.admin("location", permission(device, car.ref))
            cars[0] = replace(original, raw={**original.raw, "expireTime": 1_655_000_000_000})
            for name in ("media", "location"):
                with pytest.raises(AppError, match="^forbidden$"):
                    await rt.admin(name, permission(device, car.ref))
            assert rt.db.devices()[0]["grants"][car.ref] == ["state"]
            cars[0] = original
            for name in ("media", "location"):
                await rt.admin(name, permission(device, car.ref))
            binding, = await rt.resolve(device["token"])
            assert binding.scopes == {"state", "media", "location"} and not binding.phone_key
            await Phone(rt, car, device["token"]).denied({"kind": "find"}, "forbidden")
    asyncio.run(run())


def test_control_changes_only_one_device_and_car_and_survives_restart(tmp_path):
    async def run():
        cfg = config(tmp_path)
        async with instance(cfg) as (rt, car):
            ref, other = list(rt.vehicles)
            grants = {ref: ["state"], other: ["state", "mileage", "media", "bluetooth"]}
            device = await pair_device(rt, grants)
            sibling = await pair_device(rt, grants)
            token = device["token"]
            before = {d["device_id"]: d for d in rt.db.devices()}
            await Phone(rt, car, token).denied({"kind": "find"}, "forbidden")

        async with instance(cfg) as (rt, car):
            assert {d["device_id"]: d for d in rt.db.devices()} == before
            status = await rt.admin("control", permission(device, ref))
            after = {d["device_id"]: d for d in status["devices"]}
            assert after[sibling["device_id"]] == before[sibling["device_id"]]
            expected = {**grants, ref: ["state", "control"]}
            assert after[device["device_id"]] == {**before[device["device_id"]], "grants": expected}
            assert token not in str(status) and not key_count(rt.db)
            await Phone(rt, car, token).accepted({"kind": "find"}, 120)
            await Phone(rt, car, sibling["token"]).denied({"kind": "find"}, "forbidden")
            await Phone(rt, rt.vehicles[other], token).denied({"kind": "find"}, "forbidden")
            cars = {c["id"]: c for c in await rt.service.handle("vehicles", {}, token)}
            assert cars[ref]["grants"] == {"control": True, "location": False, "mileage": False}
            assert not cars[other]["backendAccess"]["control"]

        async with instance(cfg) as (rt, car):
            assert "control" in (await rt.resolve(token))[0].scopes
            await rt.admin("control", permission(device, ref, False))
            await Phone(rt, car, token).denied({"kind": "find"}, "forbidden")
            assert {d["device_id"]: d for d in rt.db.devices()} == before
            assert len(await rt.service.handle("vehicles", {}, token)) == 2
    asyncio.run(run())


@pytest.mark.parametrize("scope", ["control", "location", "media"])
def test_edit_cannot_change_pairing_purpose_or_add_a_vehicle(tmp_path, monkeypatch, scope):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            ref, other = list(rt.vehicles)
            device = await pair_device(rt, {ref: ["state"]})
            phases = [await pair_device(rt, {ref: FULL}, purpose="history"),
                      await pair_device(rt, {ref: ["state", "mileage"]}, restricted=True, purpose="history")]
            for history in phases:
                item, = await rt.service.handle("vehicles", {}, history["token"])
                assert item["backendAccess"] == {"media": False, "bluetoothStatus": False, "historyOnly": True}
                assert not item["grants"]["control"]
            before = rt.db.devices()
            monkeypatch.setattr(rt, "current_grants", lambda: pytest.fail("unexpected upstream call"))
            for history in phases:
                for enabled in (True, False):
                    with pytest.raises(AppError, match="^history_only$"):
                        await rt.admin(scope, permission(history, ref, enabled))
            for enabled in (True, False):
                with pytest.raises(AppError, match="^vehicle_unavailable$"):
                    await rt.admin(scope, permission(device, other, enabled))
            for patch in ({"enabled": 1}, {"enabled": "false"}, {"enabled": None}, {"vehicle_ref": []},
                          {"scopes": ["control", "location"]}, {"history_only": False}, {"device_id": "bad"}):
                with pytest.raises(AppError, match="^invalid_format$"):
                    await rt.admin(scope, {**permission(device, ref), **patch})
            assert rt.db.devices() == before
    asyncio.run(run())


def test_control_withdrawal_is_offline_and_never_restores_dependent_keys(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            ref, other = list(rt.vehicles)
            key = public_key()
            device = await pair_device(rt, {ref: FULL, other: FULL}, phone_key=key)
            token = device["token"]
            rt.db.write({"reauth": True})
            await rt.admin("control", permission(device, ref, False))
            first, second = await rt.resolve(token)
            assert first.scopes == {"state", "mileage", "bluetooth"} and not first.phone_key
            assert second.scopes == set(FULL) and second.phone_key == key and key_count(rt.db) == 1
            with pytest.raises(AppError, match="^upstream_auth$"):
                await rt.admin("control", permission(device, ref))
            rt.db.write({"reauth": None})
            await rt.admin("control", permission(device, ref))
            first, second = await rt.resolve(token)
            assert first.scopes == set(FULL[:-1]) and not first.phone_key
            assert second.phone_key == key
            await rt.admin("control", permission(device, other, False))
            assert key_count(rt.db) == 0
            assert all("bluetooth_key" not in b.scopes and not b.phone_key for b in await rt.resolve(token))
    asyncio.run(run())


def test_control_does_not_activate_an_incomplete_legacy_key_grant(tmp_path):
    async def run():
        async with instance(config(tmp_path)) as (rt, car):
            ref, other = list(rt.vehicles)
            key = public_key()
            device = await pair_device(rt, {ref: FULL, other: FULL}, phone_key=key)
            legacy = {ref: ["state", "bluetooth", "bluetooth_key"], other: FULL}
            with rt.db.connection as database:
                database.execute("UPDATE devices SET grants=? WHERE id=?",
                                 (json.dumps(legacy), device["device_id"]))
            await rt.admin("control", permission(device, ref))
            await rt.admin("control", permission(device, ref))
            first, second = await rt.resolve(device["token"])
            assert first.scopes == {"state", "bluetooth", "control"} and not first.phone_key
            assert second.phone_key == key
            assert rt.db.devices()[0]["grants"] == {ref: ["state", "bluetooth", "control"], other: FULL}
    asyncio.run(run())


@pytest.mark.parametrize("source", ["owner", "shared"])
def test_grant_requires_current_upstream_authority_for_the_exact_device_scopes(tmp_path, source):
    async def run():
        rt = Runtime(config(tmp_path))
        try:
            cars = rt.account.client.vehicles
            original = cars[0] = replace(cars[0], source=source)
            await rt.start(polling=False)
            ref = next(iter(rt.vehicles))
            device = await pair_device(rt, {ref: ["state"]})
            rejected = [{"rightList": ""}, {"rightList": "180"}]
            if source == "shared":
                rejected += [{"moduleRights": "300,400"}, {"rightList": "400"}, {"expireTime": 1_655_000_000_000}]
            for change in rejected:
                cars[0] = replace(original, raw={**original.raw, **change})
                with pytest.raises(AppError, match="^forbidden$"):
                    await rt.admin("control", permission(device, ref))
                assert rt.db.devices()[0]["grants"][ref] == ["state"]
                if change.get("rightList") == "180":
                    assert rt.status()["vehicles"][0]["control_requires_location"]
            cars[0] = replace(original, raw={**original.raw, "rightList": "110"})
            await rt.admin("control", permission(device, ref))
            result, = await rt.service.handle("vehicles", {}, device["token"])
            assert result["commandRights"] == ["110"] and result["grants"]["control"]
            cars[0] = replace(original, raw={**original.raw, "rightList": ""})
            result, = await rt.service.handle("vehicles", {}, device["token"])
            assert result["backendAccess"]["control"] and not result["grants"]["control"]
            assert await rt.service.handle("devices/access", {"vehicle_ref": ref}, device["token"]) == {
                "vehicleId": ref, "control": True}
            await Phone(rt, rt.vehicles[ref], device["token"]).denied({"kind": "find"}, "forbidden")
            await rt.admin("control", permission(device, ref, False))
            assert await rt.service.handle("devices/access", {"vehicle_ref": ref}, device["token"]) == {
                "vehicleId": ref, "control": False}
            assert rt.db.devices()[0]["grants"][ref] == ["state"]
        finally:
            await rt.close()
    asyncio.run(run())
