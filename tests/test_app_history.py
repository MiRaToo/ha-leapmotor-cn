"""Scoped phone history against real SQLite archives and in-memory HA stores."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from threading import Event
import time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from test_app_service import AppError, Binding, Host, REF, SCOPES, TOKEN, VIN, api
from _leapmore_service.charge_history import ChargeHistoryIndex
from _leapmore_service.charging import ChargeRecorder
from _leapmore_service.sync_archive import SyncArchive
from _leapmore_service.trips import TripRecorder

NOW = 1_803_000_000
BASE = NOW * 1000
GPS = 31.987654
LON = 119.876543


@pytest.fixture
def history(tmp_path):
    host = Host(tmp_path)
    archive = host.sync_archive = SyncArchive(tmp_path / "raw.sqlite")
    archive.run("open")
    try:
        host.sync_vehicle_id = archive.run("ensure_vehicle", VIN, "Current", "entry", "device")
        host.other = archive.run("ensure_vehicle", "OTHER", "Private")
        yield host
    finally:
        archive.run("close")
        archive.shutdown()


def ingest(host, i=0, raw=None, vid=None, times=None):
    return host.sync_archive.run("ingest", vid or host.sync_vehicle_id, "signal_map",
                                 raw or {"1204": 64, "2": LON, "3": GPS},
                                 times or {"collectTime": BASE + i}, BASE + i, "gcj02")


def request(host, operation, **params):
    if operation not in ("v1/info", "v1/vehicles"):
        if operation.startswith(("v1/", "v2/")):
            params.setdefault("vehicle_id", host.sync_vehicle_id)
        else:
            params.setdefault("vin", VIN)
    return host.call("history/" + operation, params)


def test_scoped_info_and_vehicle_identity_require_both_permissions(history):
    history.allow("state", "mileage")
    archive = history.sync_archive
    info = request(history, "v1/info", omit_location=True)
    assert info["archive_page_limit"] == 1000 and info["membership_batch_size"] == 32
    assert info["supports_omit_location"] is True
    original = archive.run("info")
    assert not {"archive_page_limit", "membership_batch_size", "supports_omit_location"} & original.keys()
    assert info["source_id"] == original["source_id"] and info["dataset_id"] == original["dataset_id"]
    assert request(history, "v1/vehicles")["vehicles"] == [
        {"vehicle_id": history.sync_vehicle_id, "vin": VIN, "name": "Current", "migration_status": "pending"}]
    with pytest.raises(AppError, match="vehicle_unavailable"):
        request(history, "v1/bootstrap", vehicle_id=history.other)
    with pytest.raises(AppError, match="vehicle_unavailable"):
        request(history, "v1/info", vehicle_ref="different")
    history.sync_vehicle_id = history.other
    with pytest.raises(AppError, match="vehicle_unavailable"):
        request(history, "v1/info")
    history.allow("state")
    with pytest.raises(AppError, match="forbidden"):
        request(history, "v1/info")


def test_merged_pages_preserve_snapshot_and_use_one_grant_check_per_request(history):
    archive, vid = history.sync_archive, history.sync_vehicle_id
    before = archive.run("bootstrap", vid)["cursor"]
    ids = [ingest(history, i) for i in range(530)]
    assert len(archive.run("bootstrap", vid, None, 1000)["items"]) == 200
    assert len(archive.run("pull", vid, before, 1000)["changes"]) == 200
    first = request(history, "v1/bootstrap", limit=1000)
    assert history.client.calls == ["grants"]
    assert len(first["items"]) == 1000 and first["has_more"] and first["cursor"] is None
    extra = ingest(history, 530)
    second = request(history, "v1/bootstrap", limit=1000, page_token=first["next_page_token"])
    assert history.client.calls == ["grants"] * 2
    assert not second["has_more"] and second["next_page_token"] is None
    all_items = first["items"] + second["items"]
    assert [x["data"]["observation_id"] for x in all_items if x["entity_type"] == "observation"] == ids
    assert len({x["data"]["event_id"] for x in all_items if x["entity_type"] == "capture_event"}) == 530
    tail = request(history, "v1/pull", cursor=second["cursor"], limit=1000)
    assert [row["data"]["observation_id"] for row in tail["changes"]] == [extra, extra]
    first = request(history, "v1/pull", cursor=before, limit=1000)
    assert len(first["changes"]) == 1000 and first["has_more"]
    second = request(history, "v1/pull", cursor=first["next_cursor"], limit=1000)
    assert not second["has_more"]
    assert [row["seq"] for row in first["changes"] + second["changes"]] == list(range(1, 1063))
    assert history.client.calls == ["grants"] * 5


def test_merged_pages_bound_bytes_without_dropping_oversized_rows(history):
    cursor = request(history, "v1/bootstrap")["cursor"]
    ids = [ingest(history, i, {"1204": "1" * 8_000}) for i in range(161)]
    for method, payload, key, token, next_key in (
        ("v1/bootstrap", {}, "items", "page_token", "next_page_token"),
        ("v1/pull", {"cursor": cursor}, "changes", "cursor", "next_cursor"),
    ):
        read, pages = [], 0
        while True:
            page = request(history, method, limit=1000, **payload)
            assert len(json.dumps(page).encode()) < 1024 * 1024
            read.extend(row["data"]["observation_id"] for row in page[key] if "signals_raw" in row["data"])
            pages += 1
            if not page["has_more"]:
                break
            payload[token] = page[next_key]
            assert pages < 10
        assert pages > 1 and read == ids
    latest = page["next_cursor"]
    ingest(history, 200, {"1204": "1" * 550_000})
    with pytest.raises(AppError, match="invalid_format"):
        request(history, "v1/pull", cursor=latest, limit=1000)


def test_membership_batch_preserves_kind_revision_and_request_order(history):
    a, vid = history.sync_archive, history.sync_vehicle_id
    ids = [ingest(history, i) for i in range(360)]
    keys = []
    for i in range(32):
        kind = "charge" if i % 2 else "trip"
        rid = str(i // 2)
        a.run("put_record", vid, kind, rid, {"revision": 1})
        a.run("replace_record_membership", vid, kind, rid, ids if i == 0 else [ids[i]], "complete")
        keys.append({"record_id": rid, "kind": kind, "membership_revision": 2})
    history.allow("state", "mileage")
    result = request(history, "v2/memberships", records=keys[::-1], limit=100)
    assert history.client.calls == ["grants"]
    assert result["protocol_version"] == 2 and len(result["pages"]) == 32
    for i, page in enumerate(reversed(result["pages"])):
        for key in ("source_id", "dataset_id", "protocol_version", "vehicle_id"):
            assert page[key] == result[key]
        assert all(page[k] == v for k, v in keys[i].items())
        assert page["observation_ids"] == (ids[:100] if i == 0 else [ids[i]])
    first = result["pages"][-1]
    assert first["has_more"] and first["observation_count"] == 360
    a.run("replace_record_membership", vid, "trip", "0", ids[:1], "partial")
    second = request(history, "v2/membership", **keys[0], page_token=first["next_page_token"], limit=1000)
    assert second["snapshot_id"] == first["snapshot_id"] and second["membership_revision"] == 2
    assert second["observation_ids"] == ids[100:] and not second["has_more"]
    latest = request(history, "v2/membership", record_id="0", kind="trip")
    assert latest["membership_revision"] == 3 and latest["observation_ids"] == ids[:1]
    for other_key in (keys[1], {**keys[0], "membership_revision": 3}):
        with pytest.raises(AppError, match="invalid_cursor"):
            request(history, "v2/membership", **other_key, page_token=first["next_page_token"])
    with pytest.raises(AppError, match="not_found"):
        request(history, "v2/memberships", records=[keys[0], {**keys[1], "membership_revision": 99}])


@pytest.mark.parametrize("method,p", [
    ("v1/info", {"omit_location": 1}),
    ("v1/info", {"omit_location": None}),
    ("v1/info", {"omit_location": "false"}),
    ("v1/bootstrap", {"limit": 1001}),
    ("v1/bootstrap", {"limit": False}),
    ("v1/bootstrap", {"page_token": ""}),
    ("v1/pull", {"cursor": "x", "source_id": "other"}),
    ("v2/membership", {"record_id": "t", "kind": "trip", "membership_revision": False}),
    ("v2/memberships", {"records": []}),
    ("v2/memberships", {"records": [{"record_id": "t", "kind": "trip"}]}),
    ("v2/memberships", {"records": [{"record_id": "t", "kind": "trip", "membership_revision": 1}] * 2}),
    ("v2/memberships", {"records": [{"record_id": "t", "kind": "trip", "membership_revision": 0}]}),
    ("v2/memberships", {"records": [{"record_id": str(i), "kind": "charge", "membership_revision": 1}
                                    for i in range(33)]}),
    ("v2/memberships", {"limit": 201, "records": [{}]}),
])
def test_input_validation(history, method, p):
    with pytest.raises(AppError, match="invalid_format"):
        request(history, method, **p)


def test_cross_vehicle_page_tokens_and_after_revocation(history):
    a = history.sync_archive
    ingest(history, vid=history.other)
    other_cursor = a.run("bootstrap", history.other)["cursor"]
    other_token = a.run("bootstrap", history.other, None, 1)["next_page_token"]
    with pytest.raises(AppError, match="invalid_cursor"):
        request(history, "v1/pull", cursor=other_cursor)
    with pytest.raises(AppError, match="invalid_cursor"):
        request(history, "v1/bootstrap", page_token=other_token)
    ingest(history)
    page = request(history, "v1/bootstrap", limit=1)
    history.vehicle.raw["moduleRights"] = "200,300"
    with pytest.raises(AppError, match="forbidden"):
        request(history, "v1/bootstrap", page_token=page["next_page_token"])
    history.vehicle.raw["moduleRights"] = "200,300,400"
    history.authorizations.clear()
    with pytest.raises(AppError, match="unauthorized"):
        request(history, "v1/bootstrap", page_token=page["next_page_token"])


@pytest.mark.parametrize("cause", ["device", "cloud", "request"])
def test_redaction_covers_legacy_nested_fields_raw_backups_and_events(history, cause):
    archive, vid = history.sync_archive, history.sync_vehicle_id
    cursor = request(history, "v1/bootstrap")["cursor"]
    location = {"latitude": GPS, "longitude": LON}
    gps = {**location, "2": LON, "3": GPS, "3724": LON, "3725": GPS, "2190": GPS, "2191": LON}
    ingest(history, raw={**gps, "soc": "60", "speed": location, "1197": "street address",
                         "1182": -8, "1318": 1234, "gearStatus": "D"},
           times={"collectTime": BASE, "source.sts": location, "position": gps})
    archive.run("import_legacy", vid, "trip", "old", [[GPS, LON, 25, NOW, 80]],
                {"coordinate_version": location, "started_at": NOW})
    archive.run("put_record", vid, "charge", "session", {"boundary_hint": {**location, "started_at_ms": BASE},
                                                          "legacy_source": gps, "algorithm_version": gps})
    archive.run("add_capture_event", vid, {"event": "poll_failed", "occurred_at_ms": BASE,
                                          "request_result": location, "hint": gps})
    granted = json.dumps(request(history, "v1/pull", cursor=cursor))
    assert str(GPS) in granted and str(LON) in granted
    assert "street address" not in granted and "request_result" not in granted
    assert "legacy_latitude_wgs84" in granted and "coordinate_version" not in granted
    if cause == "device":
        history.allow("state", "mileage")
    elif cause == "cloud":
        history.vehicle.raw["moduleRights"] = "200,400"
    for method, args, key in (("v1/bootstrap", {}, "items"), ("v1/pull", {"cursor": cursor}, "changes")):
        page = request(history, method, omit_location=cause == "request", **args)
        serialized = json.dumps(page)
        for forbidden in (str(GPS), str(LON), "latitude", "longitude", "legacy_record", "street address"):
            assert forbidden not in serialized
        signals = [row["data"]["signals_raw"] for row in page[key] if "signals_raw" in row["data"]]
        assert signals == [{"soc": "60", "1182": -8, "1318": 1234, "gearStatus": "D"},
                           {"legacy_speed_kmh": 25, "legacy_soc_percent": 80}]
    assert str(GPS) in json.dumps(archive.run("bootstrap", vid))


def test_device_downgrade_during_archive_read_discards_result(history, monkeypatch):
    ingest(history)
    original = history.sync_archive.bootstrap

    def downgraded(*args):
        page = original(*args)
        history.allow("state", "mileage")
        return page

    monkeypatch.setattr(history.sync_archive, "bootstrap", downgraded)
    with pytest.raises(AppError, match="forbidden"):
        request(history, "v1/bootstrap")
    assert str(GPS) not in json.dumps(request(history, "v1/bootstrap"))


@pytest.mark.parametrize("scope", ["_auth_context", "app_auth_source"])
def test_multiple_cars_share_a_single_account_lookup_and_keep_scopes(history, tmp_path, scope):
    peer = Host(tmp_path)
    peer.vin = peer.vehicle.vin = "OTHER"
    cars = [history.vehicle, peer.vehicle]
    history.client.cars = peer.client.cars = cars
    common = object()
    setattr(peer, scope, common)
    setattr(history, scope, common)
    history.authorizations[TOKEN].append(Binding("other", "one", frozenset({"state"}), peer))
    vehicles = history.call("vehicles")
    assert [car["vin"] for car in vehicles] == [VIN, "OTHER"]
    assert all(vehicles[0]["grants"].values()) and not any(vehicles[1]["grants"].values())
    assert history.client.calls + peer.client.calls == ["grants"]
    history.client.cars = peer.client.cars = [peer.vehicle]
    assert [car["vin"] for car in history.call("vehicles")] == ["OTHER"]
    assert history.client.calls + peer.client.calls == ["grants", "grants"]


@pytest.mark.parametrize("change", ["location", "mileage", "unbound", "unreadable"])
def test_later_cloud_check_invalidates_a_pending_read_even_for_a_different_phone(
        history, monkeypatch, change):
    ingest(history)
    reading, release = Event(), Event()
    original = history.sync_archive.bootstrap

    def delayed(*args):
        page = original(*args)
        reading.set()
        assert release.wait(5)
        return page

    monkeypatch.setattr(history.sync_archive, "bootstrap", delayed)
    history.authorizations["peer"] = [Binding(REF, "two", SCOPES, history)]

    async def run():
        pending = asyncio.create_task(history.service.handle("history/v1/bootstrap", {
            "vehicle_ref": REF, "vehicle_id": history.sync_vehicle_id}, TOKEN))
        try:
            assert await asyncio.to_thread(reading.wait, 3)
            later = deepcopy(history.vehicle)
            later.raw["moduleRights"] = "200,400" if change == "location" else "200,300"
            history.client.cars = [] if change == "unbound" else [later]
            if change == "unreadable":
                def failing():
                    raise TimeoutError()

                monkeypatch.setattr(history.client, "get_vehicle_list", failing)
            if change in ("unbound", "unreadable"):
                with pytest.raises(AppError):
                    await history.service.handle("vehicles", {}, "peer")
            else:
                cars = await history.service.handle("vehicles", {}, "peer")
                assert not cars[0]["grants"][change]
        finally:
            release.set()
        with pytest.raises(AppError, match="forbidden"):
            await pending
        assert not history.service._history_readers

    asyncio.run(run())


def test_temperature_uses_observation_receipt_time_and_scoped_vehicle(history):
    history.allow("state", "mileage")
    ingest(history, 5, {"1182": 98}, history.other)
    for i, values in enumerate(({"1182": -60}, {"minBatteryTemp": "21.5"}, {"minSingleTemp": 100},
                                {"1182": "-61"}, {"1182": True}, {"1182": "NaN"}, {"1182": 101})):
        ingest(history, i, {**values, "2": LON}, times={"collectTime": BASE - 30000})
    response = request(history, "temperature", from_ms=BASE, to_ms=BASE + 6)
    assert response == {"vin": VIN, "points": [[BASE, -60], [BASE + 1, 21.5], [BASE + 2, 100]]}
    assert request(history, "temperature", from_ms=0, to_ms=1)["points"] == []
    for args in ({"from_ms": 0, "to_ms": 7 * 86400_000 + 1}, {"from_ms": 99, "to_ms": 98}):
        with pytest.raises(AppError, match="invalid_format"):
            request(history, "temperature", **args)


class MemoryStore:
    """Hold scheduled callbacks separately so explicit writes can be verified."""

    def __init__(self):
        self.pending = self.saved = None

    async def async_load(self):
        return deepcopy(self.saved)

    def async_delay_save(self, callback, delay):
        self.pending = callback

    async def async_save(self, value):
        self.saved = deepcopy(value)
        self.pending = None

    async def async_remove(self):
        self.pending = self.saved = None


def new_recorder(host):
    if not hasattr(host, "trip_index"):
        host.trip_index, host.shards = MemoryStore(), {}
    host.trips = TripRecorder(None, VIN, store=host.trip_index,
                              shard_store_factory=lambda month: host.shards.setdefault(month, MemoryStore()))
    asyncio.run(host.trips.async_load())
    return host.trips


def drive(host, offset=0, speed=42, soc=70, odo=2000, position=True, received=True, vin=VIN):
    data = {"sts": BASE + offset * 1000, "1318": odo, "1319": speed, "100003": soc,
            "1010": 1 if speed else 0, "1149": 0}
    if position:
        data.update({"2": LON, "3": GPS})
    host.state = api.parse_car_state({"code": 0, "data": {"vin": vin, "signalMap": data}})
    host.trips.process(host.state, NOW + offset + 5, frame_received=received)
    return host.state


def test_active_trip_uses_real_samples_without_stale_gps_or_duplicates(history):
    rec = new_recorder(history)
    first = drive(history)
    drive(history, 10, speed=21, soc=69)
    drive(history, 10, speed=21, soc=69)
    drive(history, 15, speed=20, soc=65, odo=2001, position=False)
    drive(history, 20, speed=25, soc=64, odo=2001, position=False, received=False)
    result = request(history, "trips/list")
    tid = rec.active.id
    assert result["active"]["id"] == tid and result["can_end_trip"]
    points = result["active"]["points"]
    assert len(points) == 3 and result["active"]["point_count"] == 2
    assert points[:2] == [[first.latitude_wgs, first.longitude_wgs, 42, NOW, 70, 2000],
                          [first.latitude_wgs, first.longitude_wgs, 21, NOW + 10, 69, 2000]]
    assert points[-1] == [None, None, 20, NOW + 15, 65, 2001]
    assert request(history, "trips/track", trip_id=tid, max_points=1)["points"] == points[-1:]
    assert request(history, "trips/track", trip_id=tid, max_points=2)["points"] == [points[0], points[-1]]
    asyncio.run(history.trip_index.async_save(rec._dump()))
    restored = new_recorder(history)
    assert restored.active.id == tid and request(history, "trips/list")["active"]["points"] == points
    omitted = request(history, "trips/list", omit_location=True)["active"]
    assert "start_lat" not in omitted and omitted["point_count"] == 0
    assert omitted["points"] == [[None, None, *point[2:]] for point in points]
    with pytest.raises(AppError, match="forbidden"):
        request(history, "trips/track", trip_id=tid, omit_location=True)
    history.allow("state", "mileage")
    assert request(history, "trips/list")["active"] == omitted
    with pytest.raises(AppError, match="forbidden"):
        request(history, "trips/track", trip_id=tid)
    history.allow("state", "mileage", "location")
    history.vehicle.raw["moduleRights"] = "200,400"
    assert request(history, "trips/list")["active"] == omitted
    with pytest.raises(AppError, match="forbidden"):
        request(history, "trips/track", trip_id=tid)


def test_manual_end_checks_identity_orders_persistence_and_does_not_reopen(history):
    rec = new_recorder(history)
    drive(history)
    drive(history, 30, soc=69)
    tid = rec.active.id
    with pytest.raises(AppError, match="conflict"):
        request(history, "trips/end", trip_id="different")
    with pytest.raises(AppError, match="vehicle_unavailable"):
        request(history, "trips/end", trip_id=tid, vin="OTHER")
    state = history.state
    history.state = None
    assert not request(history, "trips/list")["can_end_trip"]
    with pytest.raises(AppError, match="conflict"):
        request(history, "trips/end", trip_id=tid)
    state.source_vin = "OTHER"
    history.state = state
    assert not request(history, "trips/list")["can_end_trip"]
    with pytest.raises(AppError, match="conflict"):
        request(history, "trips/end", trip_id=tid)
    state.source_vin = VIN
    history.allow("state")
    with pytest.raises(AppError, match="forbidden"):
        request(history, "trips/end", trip_id=tid)
    assert rec.active.id == tid
    history.allow("state", "mileage")
    observed = ingest(history)
    vid, archive = history.sync_vehicle_id, history.sync_archive
    archive.run("associate_observation", vid, "trip", tid, observed, "recording", BASE, None)
    transitions = []

    async def associate(kind, now, before):
        assert before == (tid, None) and rec.active is None
        transitions.append(kind)
        await asyncio.to_thread(archive.run, "associate_observation", vid, kind, tid, observed,
                                "completed", BASE, int(rec.trips[-1].ended_at * 1000))

    history._sync_associate_live_record = associate

    async def concurrent():
        params = {"vehicle_ref": REF, "trip_id": tid, "vin": VIN}
        return await asyncio.gather(*(history.service.handle("history/trips/end", params, TOKEN)
                                      for _ in range(2)), return_exceptions=True)

    results = asyncio.run(concurrent())
    assert transitions == ["trip"]
    assert [item for item in results if type(item) is dict] == [{"vin": VIN, "ended": True}]
    assert [item.code for item in results if isinstance(item, AppError)] == ["conflict"]
    assert rec.active is None and not rec.active_samples()
    completed = request(history, "trips/list")["trips"]
    assert len(completed) == 1 and completed[0]["manually_ended"]
    assert completed[0]["ended_at"] == NOW + 30 and "end_lat" not in completed[0]
    assert request(history, "v2/membership", record_id=tid, kind="trip")["observation_ids"] == [observed]
    assert history.trip_index.saved["active"] is None
    assert any(s.saved and tid in s.saved.get("tracks", {}) for s in history.shards.values())
    history.allow("state", "mileage", "location")
    resumed = new_recorder(history)
    assert len(request(history, "trips/track", trip_id=tid)["points"]) == 1
    drive(history, 30)
    drive(history, 15)
    drive(history, 35, received=False)
    assert resumed.active is None and len(resumed.trips) == 1
    drive(history, 40)
    assert resumed.active is not None and resumed.active.id != tid
    assert [p[3] for p in resumed.active_samples()] == [NOW + 40]
    with pytest.raises(AppError, match="conflict"):
        request(history, "trips/end", trip_id=tid)
    assert resumed.active is not None


def test_legacy_active_store_and_sparse_track_are_sanitized(history):
    rec = new_recorder(history)
    drive(history)
    legacy = rec._dump()
    legacy.pop("active_samples")
    legacy["active"]["points"] = [[GPS, LON, 50, NOW, 70], [GPS, LON, 30, NOW + 4, 68, 15, GPS],
                                  [GPS, LON, {"latitude": GPS}, NOW + 8, 65]]
    asyncio.run(history.trip_index.async_save(legacy))
    new_recorder(history)
    history.allow("state", "mileage")
    result = request(history, "trips/list")["active"]
    assert result["points"] == [[None, None, 50, NOW, 70], [None, None, 30, NOW + 4, 68, 15],
                                [None, None, None, NOW + 8, 65]]
    assert str(GPS) not in json.dumps(result) and str(LON) not in json.dumps(result)


def test_phone_trip_energy_provenance_survives_reload_without_rewriting_stored_trips(history):
    rec = new_recorder(history)
    drive(history, soc=80)
    drive(history, 60, soc=70, odo=2002)
    assert "energy_source" not in request(history, "trips/list")["active"]
    request(history, "trips/end", trip_id=rec.active.id)
    saved = deepcopy(history.trip_index.saved)
    history.allow("state", "mileage")
    before = request(history, "trips/list")["trips"]
    assert before[0]["energy_source"] == "soc"
    assert (before[0]["start_soc"], before[0]["end_soc"]) == (80, 70)
    assert before[0]["energy_kwh"] == pytest.approx(6.7)
    assert "start_lat" not in before[0] and "energy_source" not in rec.list_trips()[0]
    restored = new_recorder(history)
    restored.set_capacity(28.4)
    assert request(history, "trips/list")["trips"] == before
    assert history.trip_index.saved == saved and "energy_source" not in saved["trips"][0]

    # A different ledger may have a measured total even if the endpoints happen
    # to match an SOC estimate. Neither that coincidence nor arbitrary text is evidence.
    history.trips = SimpleNamespace(vin=VIN, active=None, can_finish_current=lambda state: False,
        list_trips=lambda limit, **kw: [{**before[0], "energy_source": "hiddenvalue"}])
    unknown = request(history, "trips/list")["trips"][0]
    assert "energy_source" not in unknown and unknown["energy_kwh"] == before[0]["energy_kwh"]


def charge_frames(host, powers, *, finish=True):
    rec = host.charges = ChargeRecorder(None, VIN, 67, store=MemoryStore(),
                                       timezone=ZoneInfo("Asia/Shanghai"), account_scope="owned")
    host.charge_history_index = ChargeHistoryIndex(None, VIN, MemoryStore())
    rec.attach_history(host.charge_history_index, official_available=True)
    start = int(time.time()) - 600
    for offset, (soc, power) in enumerate(zip((10, 11, 13, 14), powers)):
        signals = {"soc": soc, "charge_connection": 1, "gear": 0, "speed": 0}
        if power:
            signals.update(charging_voltage=600, charging_current=-10)
        at = start + offset * 60
        rec.process(api.CarState(collect_time=at * 1000, signals=signals), now=at)
    if finish:
        stopped = start + 300
        rec.process(api.CarState(collect_time=stopped * 1000, signals={
            "soc": 14, "charge_connection": 0, "gear": 0, "speed": 0}), now=stopped)
    return rec, {"from_ms": start * 1000, "to_ms": (start + 600) * 1000}


def _charge_views(host, bounds, **params):
    return (request(host, "charging/history", **params)["sessions"][0],
            request(host, "charging/records/v1", **bounds, **params)["rows"][0])


def test_private_charge_fix_survives_restart_and_respects_both_grants(history):
    history.allow("state", "mileage", "location")
    rec, bounds = charge_frames(history, [True], finish=False)
    start = bounds["from_ms"]
    for i, lat in enumerate([0, GPS, GPS + 1], 1):
        at = start + i * 60000
        state = api.parse_car_state({"data": {"collectTime": at, "signalMap": {
            "3": lat, "2": LON if lat else 0, "1010": 0, "1149": 1, "1319": 0, "1204": 20}}})
        rec.process(state, now=at / 1000)
    expected = {"lat": GPS, "lon": LON, "at_ms": start + 120000, "coordinate_system": "gcj02"}
    assert request(history, "charging/history")["sessions"][0]["position"] == expected
    rec.pause_capture()
    assert "position" not in rec.view()["sessions"][0]
    assert "position" not in history.charge_history_index.rows[rec.sessions[0]["id"]]
    rec._store.saved = deepcopy(rec._store.pending())
    history.charges = ChargeRecorder(None, VIN, 67, store=rec._store, timezone=rec.timezone)
    asyncio.run(history.charges.async_load())
    for row in _charge_views(history, bounds):
        assert row["position"] == expected
    for row in _charge_views(history, bounds, omit_location=True):
        assert "position" not in row
    history.allow("state", "mileage")
    for row in _charge_views(history, bounds):
        assert "position" not in row


@pytest.mark.parametrize("named", [False, True])
def test_charge_fix_from_native_members_only_does_not_rewrite_history(history, named):
    history.allow("state", "mileage", "location")
    recorder, bounds = charge_frames(history, [True] * 4)
    snapshot = deepcopy(recorder._dump())
    archive, vid = history.sync_archive, history.sync_vehicle_id
    rid, start = recorder.sessions[0]["id"], bounds["from_ms"]
    signals = {"latitude": GPS, "longitude": LON, "gearStatus": 0, "speed": 0, "chargeState": 1} if named else {
        "3": GPS, "2": LON, "1010": 0, "1319": 0, "1149": 1}
    def link(at, changes=None, other=False, lag=0):
        raw = {**signals, **(changes or {})}
        oid = archive.run("ingest", vid, "named_data" if named else "signal_map", raw,
                          {"data.collectTime" if named else "collectTime": at}, at + lag, "gcj02")
        archive.run("associate_observation", vid, "charge", "other" if other else rid,
                    oid, "completed", start, start + 180000, VIN)

    link(start, other=True)
    link(start, {"speed" if named else "1319": 27})
    link(start + 60000, {"chargeState" if named else "1149": 2})
    link(start + 120000, lag=1_200_000)
    link(start + 240000)
    for row in _charge_views(history, bounds):
        assert "position" not in row
    # The last accepted charge frame can also be its recorded end time.
    link(start + 180000)
    for row in _charge_views(history, bounds):
        assert row["position"] == {"lat": GPS, "lon": LON, "at_ms": start + 180000,
                                   "coordinate_system": "gcj02"}
    assert recorder._dump() == snapshot
    assert "position" in _charge_views(history, bounds)[0]
    for row in _charge_views(history, bounds, omit_location=True):
        assert "position" not in row
    history.sync_vehicle_id = history.other
    assert "position" not in request(history, "charging/history")["sessions"][0]


@pytest.mark.parametrize("source,powers,kwh", [
    ("soc", (False, False, False), 2.01),
    ("power", (True, True, True), 0.2),
    ("mixed", (True, True, False), 1.44),
    ("official", (True, True, False), 2.8),
])
def test_charge_energy_source_in_recent_view_and_historical_index(history, source, powers, kwh):
    history.allow("state", "mileage")
    rec, bounds = charge_frames(history, powers)
    if source == "official":
        rec.apply_official({rec.sessions[0]["id"]: {"energy_kwh": 2.8, "zone": "hiddenvalue"}})
    saved, index = deepcopy(rec._dump()), deepcopy(history.charge_history_index.rows)
    recent = request(history, "charging/history")["sessions"][0]
    past = request(history, "charging/records/v1", **bounds)["rows"][0]
    assert recent["energy_source"] == past["energy_source"] == source
    assert recent["soc_start"] == past["soc_start"] == 10
    assert recent["soc_end"] == past["soc_end"] == 13
    assert recent["kwh"] == past["energy"]["kwh"] == kwh
    assert recent["energy_basis"] == ("official" if source == "official" else "estimated")
    assert "hiddenvalue" not in json.dumps([recent, past])
    assert "intervals" not in recent and "sources" not in recent
    assert "power_kwh" not in past and "soc_delta_pct" not in past
    if source == "mixed":
        assert recent["power_kwh"] == pytest.approx(.1)
        assert recent["soc_delta_pct"] == 2  # Excludes the first 1% covered by the integral.
        assert recent["power_kwh"] + recent["soc_delta_pct"] * 28.4 / 100 == pytest.approx(.668)
    else:
        assert "power_kwh" not in recent and "soc_delta_pct" not in recent
    assert rec._dump() == saved and history.charge_history_index.rows == index
    assert "energy_source" not in rec.view()["sessions"][0]


@pytest.mark.parametrize("condition", ["partial", "missing", "reversed", "compressed", "disjoint"])
def test_mixed_estimates_do_not_infer_missing_soc_or_reuse_power_intervals(history, condition):
    rec, _ = charge_frames(history, (True, True, False, True))
    session = rec.sessions[0]
    if condition == "partial":
        session["partial"] = True
    elif condition == "missing":
        session["soc_samples"][1] = None
    elif condition == "reversed":
        session["soc_samples"][1] = 20
    elif condition == "compressed":
        session["intervals"][1][3] = "mixed"
    else:
        session["intervals"][1][0] += 1
    row = request(history, "charging/history")["sessions"][0]
    assert row["energy_source"] == "mixed"
    assert "power_kwh" not in row and "soc_delta_pct" not in row


def test_active_and_partial_soc_keep_evidence_and_incomplete_status(history):
    rec, bounds = charge_frames(history, (False, False), finish=False)
    active = request(history, "charging/history")["sessions"][0]
    assert active["energy_source"] == "soc" and active["active"]
    rec.expire(rec.active["last_at"] + 901)
    recent = request(history, "charging/history")["sessions"][0]
    past = request(history, "charging/records/v1", **bounds)["rows"][0]
    assert recent["energy_source"] == past["energy_source"] == "soc"
    assert recent["partial"] and past["phase"] == past["energy"]["coverage"] == "partial"


def test_unknown_charge_evidence_never_becomes_pure_soc_after_projection(history):
    rec, bounds = charge_frames(history, (False, False))
    original = rec.view()["sessions"][0]
    source = ["soc", "hiddenvalue", {"station": GPS}]
    recent = {**original, "energy_source": "soc", "energy_basis": "hiddenvalue",
              "sources": source, "official_energy_kwh": "hiddenvalue", "soc_start": -1}
    rec.view = lambda days: {"sessions": [recent, {**original, "sources": source},
                                         {**original, "sources": []}]}
    stored = history.charge_history_index.rows[original["id"]]["energy"]
    stored.update(sources=source, coverage="hiddenvalue")
    rows = request(history, "charging/history")["sessions"]
    past = request(history, "charging/records/v1", **bounds)["rows"][0]
    assert rows[0]["soc_start"] is None and rows[0]["official_energy_kwh"] is None
    assert all("energy_source" not in row for row in [*rows, past])
    assert past["energy"]["sources"] == []
    assert "hiddenvalue" not in json.dumps([rows, past]) and str(GPS) not in json.dumps([rows, past])


def test_history_charges_and_daily_energy_expose_only_known_metrics(history):
    history.allow("state", "mileage")
    loc = {"latitude": GPS, "longitude": LON}
    row = {"id": "c1", "started_at": NOW, "ended_at": NOW + 50, "kwh": 20, "sources": ["power"],
           "station": loc, "power_samples": [[NOW, 1, loc], [NOW + 50, loc]], "soc_samples": [20, loc]}
    history.charges = SimpleNamespace(vin=VIN, view=lambda days: {"sessions": [row]})
    sessions = request(history, "charging/history")["sessions"]
    assert sessions[0]["power_samples"] == [[NOW, 1], [NOW + 50, None]]
    assert sessions[0]["soc_samples"] == [20, None] and str(GPS) not in json.dumps(sessions)
    index = history.charge_history_index = ChargeHistoryIndex(None, VIN, MemoryStore())
    index.reconcile_sessions([row, {**row, "id": "c2"}])
    index.rows["c1"].update(station=loc)
    index.rows["c1"]["energy"].update(station=loc, sources=["power", loc])
    args = {"from_ms": BASE, "to_ms": BASE + 90_000}
    page = request(history, "charging/records/v1", **args, limit=1)
    assert page["rows"][0]["record_id"] == "c1" and str(GPS) not in json.dumps(page)
    assert page["rows"][0]["energy"]["sources"] == ["power"]
    args["page_token"] = page["next_page_token"]
    second = request(history, "charging/records/v1", **args)
    assert second["rows"][0]["record_id"] == "c2" and not second["has_more"]
    with pytest.raises(AppError, match="invalid_cursor"):
        request(history, "charging/records/v1", **{**args, "from_ms": BASE + 1})
    index.vin = history.charges.vin = "OTHER"
    with pytest.raises(AppError, match="not_found"):
        request(history, "charging/records/v1", **args)
    with pytest.raises(AppError, match="not_found"):
        request(history, "charging/history")

    async def daily(days):
        return {"days": [{"day": "2026-11-11", "km": 12, "kwh": 3.5, "start": loc, "drv": loc}],
                "time_zone": "Asia/Shanghai", "pending": 1, "destination": loc}

    async def weekly(force):
        return {"begin": 1, "end": 2, "driver": 12, "ac": 7, "other": loc, "private": loc}

    history.ensure_energy_days = daily
    history.ensure_lastweek_ec = weekly
    daily_result = request(history, "energy/daily")
    assert daily_result["days"] == [{"day": "2026-11-11", "km": 12, "kwh": 3.5}]
    assert daily_result["time_zone"] == "Asia/Shanghai" and daily_result["pending"] == 1
    assert request(history, "energy/lastweek")["breakdown"] == {"driver": 12, "ac": 7, "other": None}


def test_record_only_device_is_read_only_even_if_resolver_returns_all_scopes(history):
    new_recorder(history)
    drive(history)
    tid = history.trips.active.id
    history.authorizations[TOKEN] = [Binding(REF, "one", SCOPES, history, history_only=True)]
    assert history.call("info")["archive_ready"]
    assert history.call("vehicles")[0]["grants"] == {"location": True, "mileage": True, "control": False}
    assert request(history, "v1/info")["supports_omit_location"]
    assert request(history, "trips/list")["can_end_trip"] is False
    assert len(request(history, "trips/track", trip_id=tid)["points"]) == 1
    calls = list(history.client.calls)
    for op in ("state", "diagnostics/read_identity", "capabilities", "statistics/energy", "media/pictures",
               "plans/charge", "bluetooth/status", "control/verify", "control/submit", "control/status",
               "history/trips/end", "history/future-mutation"):
        with pytest.raises(AppError, match="forbidden"):
            history.call(op, {"vin": VIN, "trip_id": tid})
    assert history.client.calls == calls and history.trips.active.id == tid
    history.authorizations[TOKEN] = [Binding(REF, "one", frozenset({"state"}), history, history_only=True)]
    with pytest.raises(AppError, match="forbidden"):
        history.call("vehicles")


@pytest.mark.parametrize("withdraw", ["none", "device", "cloud", "purpose"])
def test_manual_end_holds_poll_lock_and_rechecks_after_wait(history, withdraw):
    rec = new_recorder(history)
    drive(history)
    tid = rec.active.id

    async def run():
        poll = history._poll = asyncio.Lock()
        transition = []

        async def observe(kind, now, previous):
            assert poll.locked() and rec.active is None and previous[0] == tid
            transition.append(kind)

        async def persist():
            assert poll.locked()
            transition.append("persisted")

        history._sync_associate_live_record = observe
        history.flush_records = persist
        async with poll:
            task = asyncio.create_task(history.service.handle("history/trips/end", {
                "vehicle_ref": REF, "vin": VIN, "trip_id": tid}, TOKEN))
            async with asyncio.timeout(5):
                while not history.service._history_readers:
                    await asyncio.sleep(0)
            assert rec.active.id == tid
            if withdraw == "device":
                history.authorizations.clear()
            elif withdraw == "cloud":
                car = deepcopy(history.vehicle)
                car.raw["moduleRights"] = "200,300"
                history.client.cars = [car]
            elif withdraw == "purpose":
                history.authorizations[TOKEN] = [Binding(REF, "one", SCOPES, history, True)]
        if withdraw == "none":
            assert (await task)["ended"] and transition == ["trip", "persisted"]
        else:
            with pytest.raises(AppError, match="unauthorized|forbidden"):
                await task
            assert rec.active.id == tid and not transition
        assert not poll.locked() and not history.service._history_readers

    asyncio.run(run())
