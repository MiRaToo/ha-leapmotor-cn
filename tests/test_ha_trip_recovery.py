"""Recovery across the real HA recorder, phone, card and file-backed SQLite archive."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from test_app_history import NOW, drive, history, ingest, new_recorder, request
from test_charge_history_ws import Connection, extract
from test_sync_collection import bind_group_helpers


@pytest.fixture
def ha(history):
    async def executor(fn, *args):
        return await asyncio.to_thread(fn, *args)

    bind_group_helpers(history)
    history.hass = SimpleNamespace(async_add_executor_job=executor)
    history.entry = SimpleNamespace(entry_id="entry")
    history.async_update_listeners = lambda: None
    history._poll = new_recorder(history).transition_lock
    return history


def _drive(host, offset=0, *, native=True):
    before = host._sync_group_marker("trip")
    drive(host, offset, odo=2000 + offset // 30)
    host._sync_last_observation_id = ingest(host, offset) if native else ""
    asyncio.run(host._sync_associate_live_record("trip", NOW + offset, before))
    return host.trips.active.id


def _retry(host):
    # Same path as the timeout watcher, even without another cloud poll.
    async def watch():
        async with host.trips.transition_lock:
            await host._async_expire_trip(NOW + 90)

    asyncio.run(watch())


def _card(host, method, **params):
    ws = extract({method, "_recorder"}, {"_coordinator": lambda *_: host, "log": logging})
    connection = Connection()
    asyncio.run(ws[method](host.hass, connection, {"id": 1, **params}))
    return connection


def _records(host):
    return host.sync_archive.run("records_page", host.sync_vehicle_id)["records"]


def _complete(host, offset=0):
    tid = _drive(host, offset)
    assert asyncio.run(host.async_end_trip(tid))
    assert not host.trips.has_pending_sync
    return tid


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("outage", ["offline", "lost_ack"])
def test_delete_survives_unavailability_and_lost_ack_without_touching_samples_or_other_groups(
        ha, restart, outage, monkeypatch):
    archive, vid = ha.sync_archive, ha.sync_vehicle_id
    tid = _complete(ha)
    month = ha.trips._trip_month(ha.trips.get(tid))
    archive.run("import_legacy", ha.other, "trip", tid, [], {})
    archive.run("import_legacy", vid, "charge", tid, [], {})
    cursor = archive.run("bootstrap", vid)["cursor"]
    original = archive.delete_entity

    def commit_then_fail(*args):
        original(*args)
        raise OSError("lost acknowledgement")

    if outage == "offline":
        archive.ready = False
    else:
        monkeypatch.setattr(archive, "delete_entity", commit_then_fail)
    answer = _card(ha, "ws_delete", trip_id=tid).results[0][1]
    assert answer["deleted"] and answer["sync_pending"]
    assert tid in ha.trip_index.saved["pending_trip_deletes"]
    assert ha.trip_index.saved["trips"] == []
    assert tid not in ha.shards[month].saved["tracks"]
    assert _card(ha, "ws_list", limit=10).results[0][1]["pending_deletes"] == 1
    if restart:
        new_recorder(ha)
    archive.ready = True
    monkeypatch.setattr(archive, "delete_entity", original)
    _retry(ha)
    assert not ha.trips.has_pending_sync
    assert _card(ha, "ws_list", limit=10).results[0][1]["pending_deletes"] == 0
    assert not _card(ha, "ws_delete", trip_id=tid).results[0][1]["deleted"]
    # Simulate a crash before the delayed acknowledgement made it to disk.
    new_recorder(ha)
    _retry(ha)
    assert [c["op"] for c in archive.run("pull", vid, cursor)["changes"]] == ["record.delete"]
    assert [(r["kind"], r["record_id"]) for r in _records(ha)] == [("charge", tid)]
    assert archive.run("records_page", ha.other)["records"][0]["record_id"] == tid
    assert len(archive.run("observations", vid)["points"]) == 1
    assert not archive.run("import_legacy", vid, "trip", tid, [[31, 121]], {})


def test_failed_index_delete_rolls_back_before_shard_or_archive_changes(ha, monkeypatch):
    tid = _complete(ha)

    async def fail(_):
        raise OSError("ledger offline")

    monkeypatch.setattr(ha.trip_index, "async_save", fail)
    answer = _card(ha, "ws_delete", trip_id=tid)
    assert answer.errors[0][1] == "storage_unavailable" and not answer.results
    assert ha.trips.get(tid) and not ha.trips.pending_deletes
    assert _records(ha)[0]["record_id"] == tid
    assert asyncio.run(new_recorder(ha).track(tid))


def test_shard_failure_retries_only_requested_track_even_after_archive_commit(ha, monkeypatch):
    first = _complete(ha)
    second = _complete(ha, 15)
    month = ha.trips._trip_month(ha.trips.get(first))
    shard = ha.shards[month]

    async def fail(_):
        raise OSError("track unavailable")

    with monkeypatch.context() as context:
        context.setattr(shard, "async_save", fail)
        assert _card(ha, "ws_delete", trip_id=first).results[0][1]["sync_pending"]
        assert set(shard.saved["tracks"]) == {first, second}
        assert [r["record_id"] for r in _records(ha)] == [second]
    new_recorder(ha)
    _retry(ha)
    assert not ha.trips.pending_deletes
    assert set(shard.saved["tracks"]) == {second}
    assert asyncio.run(ha.trips.track(second))


def test_wrong_archive_vehicle_cannot_consume_a_delete(ha):
    tid = _complete(ha)
    archive, vid = ha.sync_archive, ha.sync_vehicle_id
    archive.run("import_legacy", ha.other, "trip", tid, [], {})
    ha.sync_vehicle_id = ha.other
    assert _card(ha, "ws_delete", trip_id=tid).results[0][1]["sync_pending"]
    assert _records(ha)[0]["record_id"] == tid
    archive.ready, ha.sync_vehicle_id = True, vid
    _retry(ha)
    assert not _records(ha)
    assert archive.run("records_page", ha.other)["records"][0]["record_id"] == tid


def test_concurrent_delete_is_serialized_with_the_ledger_commit(ha):
    tid = _complete(ha)
    archive, vid = ha.sync_archive, ha.sync_vehicle_id
    cursor = archive.run("bootstrap", vid)["cursor"]

    async def concurrent():
        return await asyncio.gather(*(ha.trips.delete(tid, archive=archive, vehicle_id=vid, hass=ha.hass)
                                      for _ in range(2)))

    assert sorted(asyncio.run(concurrent())) == [False, True]
    assert [c["op"] for c in archive.run("pull", vid, cursor)["changes"]] == ["record.delete"]


@pytest.mark.parametrize("end,phase", [("phone", "completed"), ("card", "completed"), ("timeout", "partial")])
def test_termination_after_archive_outage_replays_boundary_with_only_accepted_samples(ha, end, phase):
    tid = _drive(ha)
    _drive(ha, 60)
    assert ha.trip_index.saved is None  # no forced full-ledger write on a normal tick
    vid, archive = ha.sync_vehicle_id, ha.sync_archive
    assert _records(ha)[0]["phase"] == "recording"
    ha._sync_last_observation_id = ingest(ha, 120)  # unrelated sample must never be reassigned
    archive.ready = False
    if end == "phone":
        assert request(ha, "trips/end", trip_id=tid)["ended"]
    elif end == "card":
        assert asyncio.run(ha.async_end_trip(tid))
    else:
        asyncio.run(ha._async_expire_trip(NOW + 665))
    assert ha.trip_index.saved["active"] is None
    assert ha.trip_index.saved["pending_trip_links"][0][:3] == (tid, None, phase)
    assert asyncio.run(new_recorder(ha).track(tid))
    archive.ready = True
    _retry(ha)
    assert not ha.trips.has_pending_sync
    stored, = _records(ha)
    assert stored["phase"] == phase and stored["observation_count"] == 2
    assert stored["boundary_hint"]["ended_at_ms"] == (NOW + 60) * 1000
    assert len(archive.run("observations", vid)["points"]) == 3


def test_whole_drive_archive_outage_replays_only_actually_retained_legacy_points(ha):
    archive = ha.sync_archive
    archive.ready = False
    tid = _drive(ha, native=False)
    _drive(ha, 60, native=False)
    assert asyncio.run(ha.async_end_trip(tid))
    new_recorder(ha)
    archive.ready = True
    _retry(ha)
    expected = asyncio.run(ha.trips.track(tid))
    points = archive.run("observations", ha.sync_vehicle_id, None, 100, tid, "trip")["points"]
    assert len(points) == len(expected) > 0
    assert all(p["origin"] == "legacy_ha_trip" and p["fidelity"] == "legacy_processed" for p in points)
    assert _records(ha)[0]["phase"] == "completed"


@pytest.mark.parametrize("target", ["shard", "index"])
def test_no_terminal_publication_until_track_and_index_have_both_committed(ha, target, monkeypatch):
    tid = _drive(ha)
    month = ha.trips._trip_month(ha.trips.active)
    store = ha.trip_index if target == "index" else ha.trips._shard_store(month)

    async def fail(_):
        raise OSError("storage unavailable")

    with monkeypatch.context() as context:
        context.setattr(store, "async_save", fail)
        answer = _card(ha, "ws_end_trip", trip_id=tid)
        assert not answer.results and answer.errors[0][1] == "storage_unavailable"
        assert _records(ha)[0]["phase"] == "recording"
        assert ha.trips.has_pending_sync
    _retry(ha)
    assert _records(ha)[0]["phase"] == "completed"
    assert asyncio.run(new_recorder(ha).track(tid))


@pytest.mark.parametrize("cancel", [True, False])
def test_failed_live_association_keeps_original_id_after_interrupt_and_restart(ha, monkeypatch, cancel):
    archive = ha.sync_archive

    async def interrupted(*args):
        raise asyncio.CancelledError if cancel else OSError("temporarily unavailable")

    with monkeypatch.context() as context:
        context.setattr(ha.hass, "async_add_executor_job", interrupted)
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                _drive(ha)
        else:
            _drive(ha)
        oid = ha._sync_last_observation_id
        assert ha.trip_index.saved["pending_trip_links"][0][1] == oid
    tid = new_recorder(ha).active.id
    archive.ready = True
    ha._sync_last_observation_id = ingest(ha, 120)
    _retry(ha)
    assert not ha.trips.has_pending_sync
    assert request(ha, "v2/membership", record_id=tid, kind="trip")["observation_ids"] == [oid]


def test_replay_does_not_restore_a_removed_observation_or_use_the_next_sample(ha):
    archive, vid = ha.sync_archive, ha.sync_vehicle_id
    drive(ha)
    tid = ha.trips.active.id
    old = ingest(ha, 1)
    ha._sync_last_observation_id = old
    archive.ready = False
    asyncio.run(ha._sync_associate_live_record("trip", NOW, (None, None)))
    archive.ready = True
    archive.run("delete_entity", vid, "observation", old)
    different = ha._sync_last_observation_id = ingest(ha, 10)
    _retry(ha)
    assert not ha.trips.has_pending_sync
    assert _records(ha)[0]["observation_count"] == 0
    assert not archive.run("observations", vid, None, 100, tid, "trip")["points"]
    assert [p["observation_id"] for p in archive.run("observations", vid)["points"]] == [different]


def test_delayed_index_preserves_uncommitted_track_across_a_shard_outage_and_restart(ha, monkeypatch):
    sibling = _complete(ha)
    tid = _drive(ha, 15)
    month = ha.trips._trip_month(ha.trips.active)
    shard = ha.shards[month]
    expected = list(ha.trips._points)

    async def fail(_):
        raise OSError("month offline")

    with monkeypatch.context() as context:
        context.setattr(shard, "async_save", fail)
        with pytest.raises(OSError):
            asyncio.run(ha.async_end_trip(tid))
        assert ha.trips.pending_ledger_commit
        assert tid not in shard.saved["tracks"]
        # Simulate HA final-write ordering and loss of all pending callbacks.
        asyncio.run(ha.trip_index.async_save(ha.trip_index.pending()))
        shard.pending = None
        assert ha.trip_index.saved["pending_trip_tracks"] == {tid: expected}
        new_recorder(ha)
        with pytest.raises(OSError):
            _retry(ha)
        assert next(r for r in _records(ha) if r["record_id"] == tid)["phase"] == "recording"
    _retry(ha)
    assert not ha.trips.has_pending_sync and "pending_trip_tracks" not in ha.trip_index.saved
    assert set(shard.saved["tracks"]) == {sibling, tid}
    assert asyncio.run(new_recorder(ha).track(tid)) == expected
    assert all(r["phase"] == "completed" for r in _records(ha))


def test_cancelled_delete_drains_a_committed_write_before_releasing_the_vehicle_lock(ha, monkeypatch):
    tid = _complete(ha)
    save = ha.trip_index.async_save

    async def cancel_after_disk_commit():
        entered, release = asyncio.Event(), asyncio.Event()

        async def commit_and_wait(value):
            await save(value)
            entered.set()
            await release.wait()

        monkeypatch.setattr(ha.trip_index, "async_save", commit_and_wait)
        delete = asyncio.create_task(ha.trips.delete(tid, archive=ha.sync_archive,
                                                     vehicle_id=ha.sync_vehicle_id, hass=ha.hass))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            for _ in range(2):
                delete.cancel()
                await asyncio.sleep(0)
                assert ha.trips.transition_lock.locked() and not delete.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await delete
        assert not ha.trips.transition_lock.locked()

    asyncio.run(cancel_after_disk_commit())
    assert ha.trips.get(tid) is None and tid in ha.trips.pending_deletes
    ha.trips._save_soon()
    asyncio.run(save(ha.trip_index.pending()))
    assert new_recorder(ha).get(tid) is None
    _retry(ha)
    assert not _records(ha) and not ha.trips.has_pending_sync


def test_live_link_with_other_vehicle_identity_is_rejected_before_publication(ha):
    correct = ha.sync_vehicle_id
    ha.sync_vehicle_id = ha.other
    tid = _drive(ha)
    assert not _records(ha) and ha.trips.has_pending_sync and ha.sync_archive.ready
    ha.sync_vehicle_id = correct
    _retry(ha)
    assert not ha.trips.has_pending_sync
    record, = _records(ha)
    assert record["record_id"] == tid and record["observation_count"] == 0
    assert not ha.sync_archive.run("records_page", ha.other)["records"]
