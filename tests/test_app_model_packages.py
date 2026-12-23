"""Offline dual-package transport tests. Only synthetic byte strings are used."""
import asyncio
import base64
from dataclasses import replace
import json
import re
from threading import Event

import pytest

from test_app_service import (AppError, Binding, Host, REF, SCOPES, TOKEN, VIN, app_queries as queries,
                              denied, now_ms)

FIRST = {"delivery": "chunks-v1"}
METHOD = "media/packages"
OTHER = "different-device-token"
MIB = 1024 * 1024


@pytest.fixture
def model(tmp_path):
    host = Host(tmp_path)
    host.client.cloud["media"] = {
        "vin": VIN, "modelType": 3, "h5Key": "private-h5", "srcKey": "private-src",
        "modelParam": {"carType": "C10", "year": 2025, "token": "unused-secret",
                       "alias": "https://test.invalid/private", "private": "never"},
    }
    host.authorizations[OTHER] = [Binding(REF, "two", SCOPES, host)]
    host.blobs = {"private-h5": b"PK" + b"a" * (queries.CHUNK_BYTES + 7),
                  "private-src": b"PK" + b"b" * (queries.CHUNK_BYTES + 37)}
    host.downloads = []

    def fetch(vin, key, *, max_bytes):
        assert vin == VIN and key in host.blobs
        host.downloads.append((key, max_bytes))
        return host.blobs[key][:max_bytes]

    host.client.fetch_asset_zip = fetch
    return host


def next_page(part):
    return {**FIRST, "transfer_id": part["transfer_id"],
            "offset": part["offset"] + len(base64.b64decode(part["chunk"], validate=True))}


def test_manifest_and_legacy_reply_are_backward_compatible(model):
    manifest = model.call("media/manifest", {"purpose": "model"})
    assert manifest["data"]["packageDelivery"] == "chunks-v1"
    legacy = model.call(METHOD)
    assert set(legacy) == {"h5", "src", "modelParam"}
    for field in ("h5", "src"):
        assert base64.b64decode(legacy[field], validate=True) == model.blobs["private-" + field]
    assert legacy["modelParam"] == {"carType": "C10", "year": 2025}
    assert model.service._packages is None
    for kind, code in ((2, "picture_only"), (1, "no_model")):
        model.client.cloud["media"]["modelType"] = kind
        assert "packageDelivery" not in model.call("media/manifest")["data"]
        with denied(code):
            model.call(METHOD, FIRST)
    model.client.cloud["media"]["modelType"] = 3
    model.client.cloud["media"].pop("srcKey")
    assert "packageDelivery" not in model.call("media/manifest")["data"]
    with denied("unavailable"):
        model.call(METHOD, FIRST)
    assert not model.service._packages._entries


@pytest.mark.parametrize("car_type, expected", [(123, "123"), (123.0, "123"), ("00123", "00123")])
def test_model_id_is_text_in_manifest_legacy_and_all_chunks(model, car_type, expected):
    model.client.cloud["media"]["modelParam"]["carType"] = car_type
    manifest = model.call("media/manifest")
    assert manifest["picture"]["carType"] == expected
    params = {"carType": expected, "year": 2025}
    assert manifest["data"]["modelParam"] == model.call(METHOD)["modelParam"] == params
    request = FIRST
    while True:
        part = model.call(METHOD, request)
        assert part["modelParam"] == params
        request = next_page(part)
        if request["offset"] == part["h5_size"] + part["src_size"]:
            break


@pytest.mark.parametrize("car_type", [False, 0, -1, 1.2, 2**53, "  "])
def test_invalid_model_id_cannot_enable_package_delivery(model, car_type):
    model.client.cloud["media"]["modelParam"]["carType"] = car_type
    assert "packageDelivery" not in model.call("media/manifest")["data"]
    with denied("unavailable"):
        model.call(METHOD, FIRST)
    assert not model.downloads


def test_large_pair_is_exact_at_package_boundary_without_full_base64_or_per_chunk_cloud(model, monkeypatch):
    h5 = model.blobs["private-h5"] = b"PK" + bytes(range(256)) * (13 * MIB // 256) + b"end-h5"
    src = model.blobs["private-src"] = b"PK" + b"b" * (13 * MIB + 37)
    total = len(h5) + len(src)
    normal_encode = base64.b64encode

    def bounded(raw):
        assert len(raw) <= 512 * 1024
        return normal_encode(raw)

    monkeypatch.setattr(queries.base64, "b64encode", bounded)
    request, offset, key = FIRST, 0, None
    while offset < total:
        part = model.call(METHOD, request)
        key = key or part["transfer_id"]
        assert re.fullmatch("[0-9a-f]{32}", key)
        assert set(part) == {"transfer_id", "offset", "h5_size", "src_size", "chunk", "modelParam"}
        assert part["h5_size"] == len(h5) and part["src_size"] == len(src)
        assert part["offset"] == offset and part["transfer_id"] == key
        assert part["modelParam"] == {"carType": "C10", "year": 2025}
        assert len(json.dumps(part)) < 710 * 1024
        end = min(total, offset + 512 * 1024)
        expected = h5[offset:end] + src[max(0, offset - len(h5)):max(0, end - len(h5))]
        assert base64.b64decode(part["chunk"], validate=True) == expected
        offset = end
        request = {**FIRST, "transfer_id": key, "offset": offset}
    assert model.client.calls.count("grants") == 2
    assert model.downloads == [("private-h5", 32 * MIB + 1), ("private-src", 32 * MIB + 1)]
    assert not model.service._packages._entries
    with denied("expired"):
        model.call(METHOD, request)


@pytest.mark.parametrize("params", [
    {"delivery": "inline"}, {"delivery": None}, {"url": "https://test.invalid"},
    {**FIRST, "key": "fake"}, {**FIRST, "purpose": "model"}, {**FIRST, "offset": 0},
    {**FIRST, "transfer_id": "a" * 32}, {**FIRST, "transfer_id": "A" * 32, "offset": 1},
    *({**FIRST, "transfer_id": "a" * 32, "offset": offset} for offset in (True, -1, 0, 1.0, "1", 64 * MIB)),
])
def test_invalid_chunk_request_never_fetches_cloud_data(model, params):
    with denied("invalid_format"):
        model.call(METHOD, params)
    assert not model.client.calls and not model.downloads


def test_binds_each_stream_to_device_token_vehicle_and_expected_offset(model, tmp_path):
    clone = "replacement-token-same-device-uuid"
    model.authorizations[clone] = list(model.authorizations[TOKEN])
    other_car = Host(tmp_path)
    other_car.vin = other_car.vehicle.vin = "OTHER-VIN"
    model.authorizations[TOKEN].append(Binding("other-car", "one", SCOPES, other_car))
    first = next_page(model.call(METHOD, FIRST))
    second = next_page(model.call(METHOD, FIRST, token=OTHER))
    assert first["transfer_id"] != second["transfer_id"]
    for token in (OTHER, clone):
        with denied("forbidden"):
            model.call(METHOD, first, token=token)
    with denied("forbidden"):
        model.call(METHOD, {**first, "vehicle_ref": "other-car"})
    with denied("conflict"):
        model.call(METHOD, {**first, "offset": first["offset"] + 1})
    part = model.call(METHOD, first)
    with denied("conflict"):
        model.call(METHOD, first)
    assert model.call(METHOD, second, token=OTHER)["chunk"] == part["chunk"]
    assert len(model.service._packages._entries) == 2
    model.call(METHOD, next_page(part))
    assert list(model.service._packages._entries) == [second["transfer_id"]]


def test_offset_consumption_is_atomic_for_concurrent_callers(model):
    async def run():
        async def send(params):
            return await model.service.handle(METHOD, {"vehicle_ref": REF, **params}, TOKEN)

        resume = next_page(await send(FIRST))
        replies = await asyncio.gather(send(resume), send(resume), return_exceptions=True)
        assert [r.code for r in replies if isinstance(r, AppError)] == ["conflict"]
        part = next(r for r in replies if isinstance(r, dict))
        await send(next_page(part))
        assert not model.service._packages._entries
    asyncio.run(run())


@pytest.mark.parametrize("change,error", [
    ("revoked", "unauthorized"), ("no_media", "forbidden"), ("history", "forbidden"),
    ("source", "forbidden"), ("session", "forbidden"), ("vin", "forbidden"),
    ("identity", "forbidden"), ("rights", "forbidden"), ("unloading", "forbidden"),
    ("coordinator", "expired"), ("repaired", "expired"),
])
def test_discard_after_revocation_or_context_change(model, tmp_path, change, error):
    resume = next_page(model.call(METHOD, FIRST))
    if change == "revoked":
        model.authorizations.clear()
    elif change == "no_media":
        model.allow("state", "mileage")
    elif change == "history":
        model.authorizations[TOKEN] = [Binding(REF, "one", SCOPES, model, history_only=True)]
    elif change == "source":
        model.app_auth_source = object()
    elif change == "session":
        model.client.session.account_id = "replacement"
    elif change == "vin":
        model.vin = "OTHER"
    elif change == "identity":
        model.vehicle.car_id = "replacement"
    elif change == "rights":
        model.vehicle.raw["moduleRights"] = "200"
    elif change == "unloading":
        model.app_unloading = True
    elif change == "coordinator":
        model.authorizations[TOKEN] = [Binding(REF, "one", SCOPES, Host(tmp_path))]
    elif change == "repaired":
        model.authorizations[TOKEN] = [Binding(REF, "replacement", SCOPES, model)]
    with denied(error):
        model.call(METHOD, resume)
    assert not model.service._packages._entries and len(model.downloads) == 2


def test_short_grant_expires_and_new_cloud_answer_can_stop_download(model, monkeypatch):
    clock = [0]
    monkeypatch.setattr(queries, "monotonic", lambda: clock[0])
    resume = next_page(model.call(METHOD, FIRST))
    assert model.client.calls.count("grants") == 2
    clock[0] = queries.GRANT_LIFETIME - 1
    resume = next_page(model.call(METHOD, resume))
    assert model.client.calls.count("grants") == 2
    # Replace the provider response while the host still holds the old vehicle.
    model.client.cars[0] = replace(model.vehicle, raw={**model.vehicle.raw, "moduleRights": "200"})
    clock[0] += 2
    with denied("forbidden"):
        model.call(METHOD, resume)
    assert not model.service._packages._entries and model.client.calls.count("grants") == 3


def test_other_phone_observes_revocation_while_transfer_is_idle(model):
    resume = next_page(model.call(METHOD, FIRST))
    model.client.cars.clear()
    with denied("vehicle_unavailable"):
        model.call("vehicles", token=OTHER)
    model.client.cars.append(model.vehicle)
    with denied("expired"):
        model.call(METHOD, resume)
    assert not model.service._packages._entries


def test_share_deadline_beats_local_snapshot(model, monkeypatch):
    expiry = now_ms() + 10_000
    model.vehicle.raw["expireTime"] = expiry
    resume = next_page(model.call(METHOD, FIRST))
    monkeypatch.setattr(queries, "now_ms", lambda: expiry + 1)
    with denied("forbidden"):
        model.call(METHOD, resume)
    assert model.client.calls.count("grants") == 2 and not model.service._packages._entries


@pytest.mark.parametrize("active", [False, True])
def test_idle_and_absolute_lifetime_even_during_progress(model, monkeypatch, active):
    clock = [100]
    monkeypatch.setattr(queries, "monotonic", lambda: clock[0])
    monkeypatch.setattr(queries, "CHUNK_BYTES", 24)
    resume = next_page(model.call(METHOD, FIRST))
    if active:
        for _ in range(5):
            clock[0] += 55
            resume = next_page(model.call(METHOD, resume))
        clock[0] = 100 + queries.TRANSFER_LIFETIME
    else:
        clock[0] += queries.TRANSFER_IDLE
    with denied("expired"):
        model.call(METHOD, resume)
    assert not model.service._packages._entries


def test_abandoned_transfer_frees_memory_without_a_followup_request(model, monkeypatch):
    async def run():
        monkeypatch.setattr(queries, "TRANSFER_IDLE", 0.01)
        response = await model.service.handle(METHOD, {"vehicle_ref": REF, **FIRST}, TOKEN)
        store = model.service._packages
        entry = store._entries[response["transfer_id"]]
        assert entry.payload and entry.timer
        await asyncio.sleep(0.04)
        assert not store._entries and entry.payload is entry.timer is None
    asyncio.run(run())


def test_aggregate_memory_limit_applies_to_the_transport_before_reading(model, monkeypatch):
    used = sum(len(raw) for raw in model.blobs.values())
    monkeypatch.setattr(queries, "CACHE_BYTES", used + 123)
    first = next_page(model.call(METHOD, FIRST))
    with denied("unavailable"):
        model.call(METHOD, FIRST, token=OTHER)
    assert model.downloads[-1] == ("private-h5", 124)
    assert list(model.service._packages._entries) == [first["transfer_id"]]
    model.call(METHOD, next_page(model.call(METHOD, first)))
    assert not model.service._packages._entries
    assert model.call(METHOD, FIRST, token=OTHER)["offset"] == 0


def test_entry_limit_and_same_phone_restart_do_not_evict_other_devices(model, monkeypatch):
    monkeypatch.setattr(queries, "TRANSFER_LIMIT", 2)
    model.authorizations["third"] = [Binding(REF, "three", SCOPES, model)]
    first = next_page(model.call(METHOD, FIRST))
    other = next_page(model.call(METHOD, FIRST, token=OTHER))
    with denied("unavailable"):
        model.call(METHOD, FIRST, token="third")
    assert len(model.downloads) == 4
    newer = next_page(model.call(METHOD, FIRST))
    assert newer["transfer_id"] != first["transfer_id"]
    with denied("expired"):
        model.call(METHOD, first)
    assert model.call(METHOD, other, token=OTHER)["offset"] == queries.CHUNK_BYTES


@pytest.mark.parametrize("payload", [b"not an archive", b"", b"PK" + b"x" * 255])
def test_package_limits_and_validation_leave_no_partial_stream(model, monkeypatch, payload):
    monkeypatch.setattr(queries, "PACKAGE_LIMIT", 256)
    model.blobs.update({"private-h5": b"PK-okay", "private-src": payload})
    with denied("unavailable"):
        model.call(METHOD, FIRST)
    assert model.downloads[-1] == ("private-src", 257)
    assert not model.service._packages._entries


def test_single_block_is_exact_and_released_immediately(model):
    model.blobs.update({"private-h5": b"PK-h5", "private-src": b"\x1f\x8b-example"})
    reply = model.call(METHOD, FIRST)
    assert base64.b64decode(reply["chunk"]) == b"PK-h5\x1f\x8b-example"
    assert not model.service._packages._entries
    with denied("expired"):
        model.call(METHOD, next_page(reply))


def test_device_revocation_after_manifest_stops_first_blob(model):
    request = model.client.car_call

    def revoke(*args):
        value = request(*args)
        model.allow("state")
        return value

    model.client.car_call = revoke
    with denied("forbidden"):
        model.call(METHOD, FIRST)
    assert not model.downloads and not model.service._packages._entries


@pytest.mark.parametrize("delivery", [FIRST, {}])
def test_final_approval_catches_revocation_while_downloading(model, delivery):
    fetch = model.client.fetch_asset_zip

    def change(vin, key, **kwargs):
        blob = fetch(vin, key, **kwargs)
        if key == "private-src":
            model.client.cars.clear()
        return blob

    model.client.fetch_asset_zip = change
    with denied("vehicle_unavailable"):
        model.call(METHOD, delivery)
    assert len(model.downloads) == 2
    assert not model.service._packages or not model.service._packages._entries


def test_cancellation_waits_for_inflight_worker_before_granting_memory_to_another_phone(model):
    started, release = Event(), Event()
    fetch = model.client.fetch_asset_zip

    def gated(vin, key, **kwargs):
        if not started.is_set():
            started.set()
            assert release.wait(timeout=5)
        return fetch(vin, key, **kwargs)

    model.client.fetch_asset_zip = gated

    async def run():
        async def send(token):
            return await model.service.handle(METHOD, {"vehicle_ref": REF, **FIRST}, token)

        first = asyncio.create_task(send(TOKEN))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            first.cancel()
            second = asyncio.create_task(send(OTHER))
            await asyncio.sleep(0)
            assert model.service._packages._download.locked() and not model.downloads
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        reply = await second
        assert list(model.service._packages._entries) == [reply["transfer_id"]]
        assert len(model.downloads) == 3
    asyncio.run(run())
