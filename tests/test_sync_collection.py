"""Raw parser, live grouping and fail-open collection contracts without HA/network."""
import ast
import logging
import time
from datetime import timedelta
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest
import api_client as api

from test_t03_compat import client, coordinator_runtime
from test_sync_ws_contract import archive_module, run
from test_trips import FakeStore, TripRecorder

ROOT = Path(__file__).resolve().parents[1]


def bind_group_helpers(coordinator):
    path = ROOT / "custom_components/leapmotor/coordinator.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "LeapmotorCoordinator")
    nodes = [n for n in cls.body if getattr(n, "name", "") in
             ("_sync_group_marker", "_sync_associate_live_record", "_async_expire_trip", "async_end_trip",
              "async_commit_trip_end")]
    namespace = {"log": logging.getLogger(__name__), "time": time}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), namespace)
    for node in nodes:
        setattr(coordinator, node.name, MethodType(namespace[node.name], coordinator))


@pytest.fixture
def collector(tmp_path):
    archive = archive_module.SyncArchive(tmp_path / "collector.sqlite")
    archive.run("open")
    vehicle = archive.run("ensure_vehicle", "LFZT03TEST0000001")
    coordinator = coordinator_runtime(client("C10", lambda *_: {
        "code": 0, "data": {"vin": "LFZT03TEST0000001", "collectTime": 100,
                             "signalMap": {"1204": 62, "2": "120.123456789", "sts": 101}}}))
    coordinator.sync_archive = archive
    coordinator.sync_vehicle_id = vehicle
    coordinator._auth_revision = 0
    coordinator.update_interval = timedelta(seconds=6)
    coordinator.async_update_listeners = lambda: None
    bind_group_helpers(coordinator)
    yield coordinator, archive, vehicle
    archive.run("close")
    archive.shutdown()


def test_native_parser_keeps_types_both_times_and_excludes_credentials():
    state = api.parse_car_state({"code": 0, "data": {"vin": "VIN", "collectTime": 111,
        "token": "secret", "signalMap": {"sts": "222", "1204": 0,
        "1258": False, "2": "120.123456789", "1178": "-2.50", "token": "secret"}}})
    assert state.native_raw == {"sts": "222", "1204": 0, "1258": False,
                                "2": "120.123456789", "1178": "-2.50"}
    assert state.source_timestamps == {"collectTime": 111, "signalMap.sts": "222"}
    assert state.coordinate_system == "gcj02"


@pytest.mark.parametrize("shape,layout", [("signal", "named_signal"), ("data", "named_data")])
def test_t03_keeps_native_names_and_times_before_normalization(shape, layout):
    native = {"soc": "62.5", "speed": "0", "bcmKeyPositionOn3": False,
              "batteryCurrent": "-2.50", "sts": "2026-10-22T12:00:00Z", "token": "secret"}
    data = {"vin": "VIN", "collectTimeMs": "1792670400000"}
    data.update(native) if shape == "data" else data.update({shape: native})
    state = api.parse_t03_car_state({"code": 0, "data": data}, "VIN")
    assert state.raw_layout == layout
    assert state.native_raw["bcmKeyPositionOn3"] is False
    assert state.native_raw["soc"] == "62.5"
    assert "token" not in state.native_raw
    assert state.source_timestamps["data.collectTimeMs"] == "1792670400000"
    assert state.source_timestamps["source.sts"] == native["sts"]


def test_successful_collection_archives_original_frame(collector):
    coordinator, archive, vehicle = collector
    run(coordinator._refresh_car_data())
    point = archive.run("observations", vehicle)["points"][0]
    assert point["signals_raw"]["1204"] == 62
    assert point["signals_raw"]["2"] == "120.123456789"
    assert point["source_timestamps"] == {"collectTime": 100, "signalMap.sts": 101}
    assert coordinator.state.soc == 62
    events = archive.run("bootstrap", vehicle)["items"]
    event = next(item["data"] for item in events if item["entity_type"] == "capture_event")
    assert event["sampling_interval_seconds"] == 6


def test_ha_recording_status_only_advances_after_successful_new_observation(collector, monkeypatch):
    from test_app_service import ArchiveSampleClock, now_ms, recording_status
    coordinator, archive, _ = collector
    coordinator.app_sample_clock = ArchiveSampleClock()
    first = now_ms() - 10_000

    def capture(at):
        coordinator.client.get_car_state = lambda vin: api.parse_car_state({"code": 0, "data": {
            "vin": vin, "collectTime": now_ms(), "signalMap": {"1204": 63, "sts": at}}})
        run(coordinator._refresh_car_data())
        return recording_status(coordinator)

    assert capture(first)["lastSampleAt"] is None
    assert capture(first)["lastSampleAt"] is None
    sample_at = capture(first + 1000)["lastSampleAt"]
    assert sample_at == coordinator.app_received_at and sample_at > first
    assert capture(first + 1000)["lastSampleAt"] == sample_at
    def failed_ingest(*_):
        raise OSError("storage unavailable")

    monkeypatch.setattr(archive, "ingest", failed_ingest)
    failed = capture(first + 2000)
    assert failed["problem"] == "archive_unavailable"
    assert failed["lastSampleAt"] == sample_at and failed["collecting"] is False
    assert coordinator.state.raw["sts"] == first + 2000


def test_storage_failure_preserves_existing_ha_state_collection(collector, monkeypatch):
    coordinator, archive, vehicle = collector

    def failed(*args):
        raise OSError("storage unavailable")

    monkeypatch.setattr(archive, "ingest", failed)
    run(coordinator._refresh_car_data())
    assert coordinator.state.soc == 62
    assert coordinator.car_state_problem == ""
    assert not archive.ready
    assert archive.error == "OSError"


def test_vehicle_conflict_does_not_enter_either_vehicle_archive(collector):
    coordinator, archive, vehicle = collector
    coordinator.client.get_car_state = lambda *_: api.parse_car_state({"code": 0,
        "data": {"vin": "ANOTHER", "signalMap": {"1204": 99}}})
    previous = coordinator.state
    run(coordinator._refresh_car_data())
    assert coordinator.state is previous
    assert archive.run("observations", vehicle)["points"] == []
    assert archive.ready
    assert coordinator._sync_last_observation_id == ""


def test_wrong_archive_identity_cannot_receive_a_live_sample(collector):
    coordinator, archive, vehicle = collector
    other = archive.run("ensure_vehicle", "OTHER")
    coordinator.sync_vehicle_id = other
    run(coordinator._refresh_car_data())
    assert coordinator.state.soc == 62 and archive.ready
    assert not coordinator._sync_last_observation_id and not coordinator.sync_vehicle_id
    assert not archive.run("observations", other)["points"]
    assert not archive.run("observations", vehicle)["points"]


@pytest.mark.parametrize("envelope,nested", [("LFZT03TEST0000001","ANOTHER"), ("ANOTHER","LFZT03TEST0000001"), ("","ANOTHER")])
def test_conflicting_nested_vin_is_also_rejected(collector,envelope,nested):
    coordinator,archive,vehicle = collector
    frame={"code":0,"data":{"vin":envelope,"signalMap":{"vin":nested,"1204":90}}}
    coordinator.client.get_car_state=lambda *_:api.parse_car_state(frame)
    previous=coordinator.state
    run(coordinator._refresh_car_data())
    assert coordinator.state is previous
    assert archive.run("observations",vehicle)["points"]==[]
    assert not api.parse_t03_car_state(frame,"LFZT03TEST0000001").raw


@pytest.mark.parametrize("kind", ["trip", "charge"])
def test_parked_samples_are_not_appended_to_recent_completed_group(collector, kind):
    coordinator, archive, vehicle = collector
    if kind == "trip":
        item = SimpleNamespace(id="group", started_at=10, ended_at=0, frozen=False, approx_time=False)
        recorder = SimpleNamespace(_active=item, trips=[])
        coordinator.trips = recorder
    else:
        item = {"id": "group", "started_at": 10}
        recorder = SimpleNamespace(active=item, sessions=[])
        coordinator.charges = recorder
    coordinator._sync_last_observation_id = archive.run("ingest", vehicle, "signal_map", {"1204": 50}, {"sts": 1}, 1)
    run(coordinator._sync_associate_live_record(kind, 10, (None, None)))
    before = coordinator._sync_group_marker(kind)
    if kind == "trip":
        item.ended_at = 11
        recorder._active = None
        recorder.trips.append(item)
    else:
        item["ended_at"] = 11
        recorder.active = None
        recorder.sessions.append(item)
    coordinator._sync_last_observation_id = archive.run("ingest", vehicle, "signal_map", {"1204": 50}, {"sts": 2}, 2)
    run(coordinator._sync_associate_live_record(kind, 11, before))
    before = coordinator._sync_group_marker(kind)
    coordinator._sync_last_observation_id = archive.run("ingest", vehicle, "signal_map", {"1204": 50}, {"sts": 3}, 3)
    run(coordinator._sync_associate_live_record(kind, 12, before))
    page = archive.run("observations", vehicle, None, 100, "group", kind)
    assert len(page["points"]) == 2
    assert archive.run("records_page", vehicle)["records"][0]["phase"] == "completed"


def test_failed_poll_does_not_reuse_previous_observation(collector):
    coordinator, archive, vehicle = collector
    run(coordinator._refresh_car_data())
    previous = coordinator.state
    coordinator.client.get_car_state = lambda *_: api.CarState(resp_code=123456)
    run(coordinator._refresh_car_data())
    assert coordinator.state is previous
    assert coordinator._sync_last_observation_id == ""
    assert len(archive.run("observations", vehicle)["points"]) == 1


@pytest.mark.parametrize("conflict", [False, True])
def test_failed_poll_rejects_stale_archive_ids_without_disabling_collection(collector, conflict):
    coordinator, archive, vehicle = collector
    other = archive.run("ensure_vehicle", "ANOTHER")
    coordinator.sync_vehicle_id = other
    coordinator.client.get_car_state = lambda *_: (api.parse_car_state(
        {"code": 0, "data": {"vin": "ANOTHER", "signalMap": {"1204": 99}}})
        if conflict else api.CarState(resp_code=123456))
    previous = coordinator.state
    run(coordinator._refresh_car_data())
    assert coordinator.state is previous and archive.ready
    assert not archive.run("bootstrap", other)["items"]
    assert not archive.run("bootstrap", vehicle)["items"]
    coordinator.sync_vehicle_id = vehicle
    run(coordinator._refresh_car_data())
    events = archive.run("bootstrap", vehicle)["items"]
    assert events and all(item["data"]["event"] == "poll_failed" for item in events)
    assert not archive.run("bootstrap", other)["items"]


def test_coordinator_records_range_only_from_received_frame_using_vehicle_power_type(collector):
    coordinator, archive, vehicle = collector
    coordinator.reev = True
    coordinator._trips_usage_at = 0
    coordinator.trips = TripRecorder(None, coordinator.vin, store=FakeStore())
    moving = api.parse_car_state({"code": 0, "data": {"vin": coordinator.vin, "signalMap": {
        "sts": 1_790_000_000_000, "1010": 1, "1318": 1000, "2188": 164, "3261": 286.5}}})
    coordinator.state = moving
    coordinator.client.get_car_state = lambda *_: api.CarState(resp_code=123456)
    run(coordinator._refresh_car_data())
    assert coordinator.trips.active is None

    coordinator.trips = TripRecorder(None, coordinator.vin, store=FakeStore())
    coordinator.client.get_car_state = lambda *_: moving
    run(coordinator._refresh_car_data())
    active = coordinator.trips.active
    assert (active.start_range_km, active.start_range_basis) == (286.5, "WLTC:total")
    point, = archive.run("observations", vehicle)["points"]
    assert "2188" not in point["signals_raw"] and "3261" not in point["signals_raw"]


def test_manual_trip_end_finalizes_archive_without_polling_or_reassigning_observations(collector):
    coordinator, archive, vehicle = collector
    coordinator.reev = False
    coordinator._trips_usage_at = 0
    coordinator.trips = TripRecorder(None, coordinator.vin, store=FakeStore())
    moving = api.parse_car_state({"code": 0, "data": {"vin": coordinator.vin, "signalMap": {
        "sts": 1_790_000_000_000, "1010": 1, "1318": 1000}}})
    coordinator.client.get_car_state = lambda *_: moving
    run(coordinator._refresh_car_data())
    active = coordinator.trips.active
    assert active is not None

    def unexpected_poll(*_):
        pytest.fail("Ending a trip must not poll the vehicle")

    coordinator.client.get_car_state = unexpected_poll
    assert not run(coordinator.async_end_trip("another-trip"))
    moving.source_vin = "OTHER"
    assert not run(coordinator.async_end_trip(active.id))
    moving.source_vin = coordinator.vin
    # A subsequent, unrelated archive event must not become the final trip sample.
    coordinator._sync_last_observation_id = archive.run(
        "ingest", vehicle, "signal_map", {"1204": 80}, {"sts": 123}, 123)
    assert run(coordinator.async_end_trip(active.id))
    assert coordinator.trips.active is None
    groups = [item["data"] for item in archive.run("bootstrap", vehicle)["items"] if item["entity_type"] == "record"]
    assert len(groups) == 1
    assert groups[0]["record_id"] == active.id and groups[0]["phase"] == "completed"
    assert groups[0]["observation_count"] == 1


def test_out_of_order_motion_is_archived_without_reassigning_trip_membership(collector):
    coordinator, archive, vehicle = collector
    coordinator.reev = False
    coordinator._trips_usage_at = 0
    coordinator.trips = TripRecorder(None, coordinator.vin, store=FakeStore())
    for dt in (0, 60, 30):
        moving = api.parse_car_state({"code": 0, "data": {"vin": coordinator.vin, "signalMap": {
            "sts": 1_790_000_000_000 + dt * 1000, "1010": 1, "1318": 1000 + dt / 30}}})
        coordinator.client.get_car_state = lambda *_: moving
        run(coordinator._refresh_car_data())
    assert len(archive.run("observations", vehicle)["points"]) == 3
    trip = coordinator.trips.active
    assert len(archive.run("observations", vehicle, None, 100, trip.id, "trip")["points"]) == 2
    assert not run(coordinator.async_end_trip(trip.id))
    run(coordinator._async_expire_trip(coordinator.trips._last_trip_signal_wall + 600))
    archived, = archive.run("records_page", vehicle)["records"]
    assert archived["phase"] == "partial"
    assert archived["boundary_hint"]["ended_at_ms"] == 1_790_000_060_000
    assert archived["observation_count"] == 2


def test_a_failed_transition_write_does_not_drop_the_next_driving_frame(collector, monkeypatch):
    coordinator, archive, vehicle = collector
    coordinator.reev, coordinator._trips_usage_at = False, 0
    store = FakeStore()
    rec = coordinator.trips = TripRecorder(None, coordinator.vin, store=store)

    def poll(seconds):
        moving = api.parse_car_state({"code": 0, "data": {"vin": coordinator.vin, "signalMap": {
            "sts": 1_790_000_000_000 + seconds * 1000, "1010": 1, "1318": 1000}}})
        coordinator.client.get_car_state = lambda *_: moving
        run(coordinator._refresh_car_data())

    async def fail(_):
        raise OSError("ledger unavailable")

    poll(0)
    previous = rec.active.id
    with monkeypatch.context() as context:
        context.setattr(store, "async_save", fail)
        with pytest.raises(OSError):
            run(coordinator.async_end_trip(previous))
        poll(30)
        assert rec.active and rec.active.id != previous
        assert rec.has_pending_sync
    run(coordinator._async_expire_trip(rec._last_trip_signal_wall + 15))
    assert not rec.has_pending_sync
    groups = archive.run("records_page", vehicle)["records"]
    assert {g["record_id"]: g["phase"] for g in groups} == {previous: "completed", rec.active.id: "recording"}
    assert all(g["observation_count"] == 1 for g in groups)


def test_account_vehicle_lookup_ignores_archive_and_runtime_markers():
    path = ROOT / "custom_components/leapmotor/config_flow.py"
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    method = next(n for cls in tree.body if isinstance(cls, ast.ClassDef)
                  for n in cls.body if getattr(n, "name", "") == "_saved_account_vehicles")
    # Strip annotations only; execute the actual flow method against mixed domain data.
    method.returns = None
    for arg in method.args.args:
        arg.annotation = None
    ns = {"DOMAIN": "leapmotor", "context_key": lambda data, _: data["account"],
          "log": logging.getLogger(__name__)}
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"), ns)
    entry = SimpleNamespace(entry_id="one", data={"account": "account-a"})
    session = api.Session()
    client = SimpleNamespace(get_vehicle_list=lambda: ["vehicle-a", "vehicle-b"])
    runtime = SimpleNamespace(entry=entry, session=session, client=client)

    async def executor(fn, *args):
        return fn(*args)

    flow = SimpleNamespace(hass=SimpleNamespace(data={"leapmotor": {
        "_frontend_registered": True, "_sync_archive_v1": object(), "one": runtime}},
        async_add_executor_job=executor))
    result = run(ns["_saved_account_vehicles"](flow, entry, api.Session(), None))
    assert result == (session, client, ["vehicle-a", "vehicle-b"])


@pytest.mark.parametrize("stale", [False, True])
def test_unloading_one_vehicle_keeps_shared_archive_available(collector, monkeypatch, stale):
    import sys
    import types
    coordinator, archive, vehicle = collector
    other = archive.run("ensure_vehicle", "ANOTHER")
    if stale:
        coordinator.sync_vehicle_id = other
    path = ROOT / "custom_components/leapmotor/__init__.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    method = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_unload_entry")
    method.returns = None
    for arg in method.args.args:
        arg.annotation = None
    detached = []
    module = types.ModuleType("_sync_unload_test.account_runtime")
    module.detach = lambda item: detached.append(item)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    ns = {"DOMAIN":"leapmotor", "PLATFORMS":[], "__package__":"_sync_unload_test",
          "_time":api.time, "log":logging.getLogger(__name__)}
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"), ns)

    async def unload(*args):
        return True

    coordinator.hass.config_entries = SimpleNamespace(async_unload_platforms=unload)
    coordinator.hass.data = {"leapmotor":{"one":coordinator,"two":object(),"_sync_archive_v1":archive}}
    assert run(ns["async_unload_entry"](coordinator.hass, SimpleNamespace(entry_id="one")))
    assert detached == [coordinator]
    assert archive.ready
    events = archive.run("bootstrap", vehicle)["items"]
    assert [item["data"]["event"] for item in events] == ([] if stale else ["collector_stopped"])
    assert not archive.run("bootstrap", other)["items"]
    archive.run("ingest", other, "signal_map", {"1204":99}, {"sts":1}, 1)
    assert archive.run("observations", other)["points"][0]["signals_raw"]["1204"] == 99


def test_ha_shutdown_records_only_verified_live_bindings(tmp_path):
    source = ROOT / "custom_components/leapmotor/__init__.py"
    method = next(node for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "_close_sync_archive")
    method.args.args[0].annotation = None
    path = tmp_path / "shutdown.sqlite"
    archive = archive_module.SyncArchive(path, ha_compat=True)
    archive.run("open")
    one = archive.run("ensure_vehicle", "ONE")
    two = archive.run("ensure_vehicle", "TWO")

    async def execute(fn, *args):
        return fn(*args)

    data = {
        "valid": SimpleNamespace(sync_archive=archive, sync_vehicle_id=one, vin="ONE"),
        "obsolete": SimpleNamespace(sync_archive=archive, sync_vehicle_id=two, vin="ONE"),
        "missing": SimpleNamespace(sync_archive=archive, sync_vehicle_id=two),
        "unrelated": object(),
    }
    ns = {"hass": SimpleNamespace(async_add_executor_job=execute), "archive": archive,
          "data": data, "log": logging.getLogger(__name__)}
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"), ns)
    run(ns["_close_sync_archive"](None))
    assert not archive.ready
    reopened = archive_module.SyncArchive(path, ha_compat=True)
    reopened.run("open")
    try:
        items = reopened.run("bootstrap", one)["items"]
        assert [i["data"]["event"] for i in items] == ["collector_stopped"]
        assert not reopened.run("bootstrap", two)["items"]
    finally:
        reopened.run("close")
        reopened.shutdown()
