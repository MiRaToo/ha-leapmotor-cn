"""Synthetic device enrollment through HA's normal and encrypted LAN pairing paths."""
import asyncio
import base64
from types import SimpleNamespace
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
import pytest

from test_app_lan import claim_params, enroll, fixture, issue, restart, rpc
from test_app_service import ADMIN, TLS, Host, denied, ha, home_assistant, now_ms
from _leapmore_service.app_models import pairing_phone_key


def public_key(curve=ec.SECP256R1()):
    key = ec.generate_private_key(curve).public_key()
    return base64.b64encode(key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).decode()


def test_strict_der_phone_key():
    key = public_key()
    assert pairing_phone_key({}) == ""
    assert pairing_phone_key({"phone_key": key}) == key
    # Identical bytes with nonzero unused padding bits are not canonical Base64.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    altered = key[:-3] + alphabet[alphabet.index(key[-3]) + 1] + "=="
    assert base64.b64decode(altered) == base64.b64decode(key)
    for value in ("", None, True, [], key.rstrip("="), key + "\n", altered, key[:-1] + "!",
                  public_key(ec.SECP384R1()), base64.b64encode(b"x" * 91).decode(),
                  base64.b64encode(base64.b64decode(key)[:-65] + bytes(65)).decode()):
        with denied("invalid_format"):
            pairing_phone_key({"phone_key": value})


@pytest.mark.parametrize("scopes", [[], ["bluetooth"], ["control"]])
def test_ha_invitation_rejects_incomplete_key_permissions(tmp_path, scopes):
    host = Host(tmp_path)
    manager = home_assistant(host)
    options = {**host.entry.options, ha.SCOPES_KEY: [*scopes, "bluetooth_key"]}
    with denied("bluetooth_key_requirements"):
        asyncio.run(manager.configure(host.entry, options, code="TESTCODE"))
    assert not manager.pending


def test_ha_per_vehicle_choice_preview_and_repair(tmp_path):
    primary, other = Host(tmp_path), Host(tmp_path)
    manager = home_assistant(primary)
    entry = primary.entry
    entry.options[ha.SCOPES_KEY] = ["control", "bluetooth", "mileage"]
    other.vin = other.vehicle.vin = "FAKE-SECOND"
    other.client.session.account_id = entry.data["account_id"]
    other.entry = SimpleNamespace(entry_id="other", data={**entry.data, "vin": other.vin},
                                  options={**entry.options, ha.REF: "second"})
    manager.hass.config_entries.async_entries = lambda _: [entry, other.entry]
    manager.hass.data["leapmotor"]["other"] = other
    key = public_key()

    async def pair(**extra):
        params = claim_params(code="TESTPAIR", **extra)
        await manager.configure(entry, entry.options, code=params["code"], extra=["other"])
        result = await manager.handle("pair", params, "", ADMIN, TLS)
        assert set(result) == {"instance_id", "token", "device_id", "protocol_version"}
        return ha._hash(ADMIN.id, result["token"])

    async def run():
        old = await pair(phone_key=key)
        assert "phone_key" not in manager.store.saved["devices"][old]
        preview = manager.pairing_grants(entry, entry.options, ["other"])
        other.entry.options[ha.SCOPES_KEY] = [*entry.options[ha.SCOPES_KEY], "bluetooth_key"]
        with denied("forbidden"):
            await manager.configure(entry, entry.options, code="CHANGED", extra=["other"], preview_grants=preview)
        assert not manager.pending
        assert all("bluetooth_key" not in b.scopes and not b.phone_key for b in await manager.resolve(old))
        legacy = await pair()
        assert all(not b.phone_key for b in await manager.resolve(legacy))
        record = await pair(phone_key=key, purpose="history")
        assert "phone_key" not in manager.store.saved["devices"][record]
        assert all(b.history_only and "bluetooth_key" not in b.scopes for b in await manager.resolve(record))
        fresh = await pair(phone_key=key)
        first, second = await restart(manager).resolve(fresh)
        assert not first.phone_key and second.phone_key == key
        assert key not in repr(second) and key not in str(manager.devices("other"))
        await manager.configure(other.entry, {**other.entry.options, ha.SCOPES_KEY: ["bluetooth", "control"]})
        await manager.configure(other.entry, other.entry.options)
        assert "phone_key" not in manager.store.saved["devices"][fresh]
        assert all(not b.phone_key and "bluetooth_key" not in b.scopes for b in await manager.resolve(fresh))

    asyncio.run(run())


def test_lan_validates_before_claim_and_scrubs_key_on_revoke(fixture):
    async def run():
        manager, entry = fixture.manager, fixture.entry
        entry.options[ha.SCOPES_KEY] = ["control", "bluetooth", "bluetooth_key"]
        key = public_key()
        invitation = await issue(fixture)
        params = claim_params()
        await rpc(manager, invitation, "pair", dict(params, phone_key=""), error="invalid_format")
        assert manager.pending and not manager.devices(entry.entry_id)
        device = await rpc(manager, invitation, "pair", dict(params, phone_key=key))
        digest, = manager.data["devices"]
        binding, = await restart(manager).resolve(digest)
        assert binding.phone_key == key and key not in str(device)
        vehicle, = await rpc(manager, device["token"], "vehicles")
        assert vehicle["backendAccess"] == {"media": False, "bluetoothStatus": True,
                                            "control": True, "historyOnly": False, "keyDiscovery": "corebluetooth-v1",
                                            "keyRecovery": "manual-v1", "keyValidity": "vehicle-v1"}
        assert key not in str(vehicle)
        from _leapmore_service.app_journal import fingerprint
        assert await manager._phone_registered(fingerprint([key]))
        await rpc(manager, device["token"], "devices/revoke", {"device_id": device["device_id"]})
        assert key not in str(manager.store.saved)
        assert not await manager._phone_registered(fingerprint([key]))
        entry.options[ha.SCOPES_KEY] = ["bluetooth"]
        await enroll(fixture, phone_key=key)
        assert key not in str(manager.store.saved)

    asyncio.run(run())


def control_selection(admin, before, selected):
    return ha.DeviceEdit(admin, before, {"control": selected})


def test_same_registration_control_is_per_device_and_history_never_upgrades(fixture):
    async def run():
        manager, entry = fixture.manager, fixture.entry
        entry.options[ha.SCOPES_KEY] = ["mileage", "bluetooth"]
        phone, other = await enroll(fixture), await enroll(fixture)
        reader = await enroll(fixture, purpose="history")
        selected = frozenset({phone["device_id"]})
        before = manager.editable_devices(entry)
        assert set(before) == {phone["device_id"], other["device_id"]}
        options = {**entry.options, ha.SCOPES_KEY: ["mileage", "bluetooth", "control", "media", "location"]}
        with denied("forbidden"):
            await manager.configure(entry, options, device_edit=control_selection(
                ADMIN.id, before, frozenset({reader["device_id"]})))
        edit = control_selection(ADMIN.id, before, selected)
        with denied("forbidden"):
            await manager.configure(entry, entry.options, device_edit=edit)
        await manager.configure(entry, options, device_edit=edit)
        entry.options = options
        manager = restart(manager)
        v, = await rpc(manager, phone["token"], "vehicles")
        assert v["grants"]["control"] and v["backendAccess"]["control"]
        assert not v["grants"]["location"] and not v["backendAccess"]["media"]
        assert v["backendAccess"]["bluetoothStatus"] and v["grants"]["mileage"]
        for device in (other, reader):
            r, = await rpc(manager, device["token"], "vehicles")
            assert not r["grants"]["control"] and not r["backendAccess"].get("control")
            assert r["backendAccess"]["historyOnly"] == (device == reader)
        # A stale tab must not apply an old selection over a more recent edit.
        with denied("forbidden"):
            await manager.configure(entry, options, device_edit=edit)
        # The car owner can still deny all commands independently of the device switch.
        fixture.host.vehicle.raw["rightList"] = ""
        v, = await rpc(manager, phone["token"], "vehicles")
        assert v["backendAccess"]["control"] and not v["grants"]["control"] and not v["commandRights"]
        await manager.configure(entry, options, device_edit=control_selection(
            ADMIN.id, manager.editable_devices(entry), frozenset()))
        v, = await rpc(restart(manager), phone["token"], "vehicles")
        assert not v["backendAccess"]["control"] and v["grants"]["mileage"]
        assert "pin" not in fixture.host.client.calls
    asyncio.run(run())


def test_existing_lan_registration_can_receive_views_without_key_or_other_devices(fixture):
    async def run():
        manager, entry = fixture.manager, fixture.entry
        entry.options[ha.SCOPES_KEY] = ["control", "bluetooth", "mileage"]
        phone, other = await enroll(fixture), await enroll(fixture)
        reader = await enroll(fixture, purpose="history")
        options = {**entry.options, ha.SCOPES_KEY: [*entry.options[ha.SCOPES_KEY],
                                                   "location", "media", "bluetooth_key"]}
        before = manager.editable_devices(entry)
        selected = frozenset({phone["device_id"]})
        for forbidden in ({"bluetooth_key": selected}, {"media": {reader["device_id"]}},
                          {"location": {reader["device_id"]}}):
            with denied("forbidden"):
                await manager.configure(entry, options, device_edit=ha.DeviceEdit(ADMIN.id, before, forbidden))
        change = ha.DeviceEdit(ADMIN.id, before, {"media": selected, "location": selected})
        await manager.configure(entry, options, device_edit=change)
        entry.options = options
        manager = restart(manager)
        v, = await rpc(manager, phone["token"], "vehicles")
        assert v["grants"]["location"] and v["backendAccess"]["media"]
        assert v["grants"]["control"] and v["backendAccess"]["bluetoothStatus"]
        assert manager.editable_devices(entry)[phone["device_id"]][2] == before[phone["device_id"]][2]
        for d in manager.data["devices"].values():
            assert "bluetooth_key" not in d["grants"][entry.entry_id]["scopes"] and not d.get("phone_key")
        for device in (other, reader):
            v, = await rpc(manager, device["token"], "vehicles")
            assert not v["grants"]["location"] and not v["backendAccess"]["media"]
            assert v["backendAccess"]["historyOnly"] == (device == reader)
        with denied("forbidden"):
            await manager.configure(entry, options, device_edit=change)
        revoke = ha.DeviceEdit(ADMIN.id, manager.editable_devices(entry), {"location": frozenset()})
        await manager.configure(entry, options, device_edit=revoke)
        v, = await rpc(restart(manager), phone["token"], "vehicles")
        assert not v["grants"]["location"] and v["backendAccess"]["media"] and v["grants"]["control"]
        assert "pin" not in fixture.host.client.calls
    asyncio.run(run())


def test_control_edit_checks_admin_identity_legacy_records_and_failed_store(fixture):
    async def run():
        manager, entry = fixture.manager, fixture.entry
        entry.options[ha.SCOPES_KEY] = ["mileage"]
        phone = await enroll(fixture)
        options = {**entry.options, ha.SCOPES_KEY: ["control", "mileage"]}
        selected = frozenset({phone["device_id"]})
        before = manager.editable_devices(entry)
        edit = control_selection(ADMIN.id, before, selected)
        with denied("forbidden"):
            await manager.configure(entry, options, device_edit=control_selection("other", before, selected))
        fixture.host.client.session.account_id = "wrong"
        with denied("vehicle_unavailable"):
            await manager.configure(entry, options, device_edit=edit)
        fixture.host.client.session.account_id = entry.data["account_id"]
        dev, = manager.data["devices"].values()
        previous = dict(dev)
        dev.update(version=1, label="仅记录 · old phone")
        dev.pop("history_only")
        assert not manager.editable_devices(entry)
        with denied("forbidden"):
            await manager.configure(entry, options, device_edit=edit)
        dev.update(previous)
        manager.store.writable = False
        with denied("unavailable"):
            await manager.configure(entry, options, device_edit=edit)
        manager.store.writable = True
        await manager.configure(entry, options)
        entry.options = options
        v, = await rpc(restart(manager), phone["token"], "vehicles")
        assert not v["grants"]["control"] and not v["backendAccess"]["control"]
    asyncio.run(run())


def test_repeated_old_report_is_stale_even_when_collected_now(tmp_path):
    host = Host(tmp_path)
    prior = now_ms() - 47 * 60_000
    host.state.raw["sts"] = prior
    state = host.call("state")
    assert state["reportedAt"] == prior and state["updatedAt"] > prior
    assert state["freshness"] == "stale"
    host.state.raw.pop("sts")
    host.state.source_timestamps["signalMap.sts"] = prior
    assert host.call("state")["freshness"] == "stale"
