"""Archive compatibility and interleavings, independent of HA."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import random
import sqlite3
from threading import Event
import time

import pytest

from test_sync_archive import SyncArchive


@contextmanager
def opened(path):
    a = SyncArchive(path, compact_memberships=True)
    a.run("open")
    try:
        yield a
    finally:
        a.run("close")
        a.shutdown()


def test_expected_vin_guards_raw_and_group_writes_before_any_change(tmp_path):
    with opened(tmp_path / "history.sqlite") as a:
        one, two = [a.run("ensure_vehicle", vin) for vin in ("ONE", "TWO")]
        oid = a.run("ingest", two, "signal_map", {"1204": 2}, {"sts": 2}, 2, "gcj02", 6, " two ")
        a.run("associate_observation", two, "trip", "t", oid, "recording", 2, None, "TWO")
        cursor = a.run("bootstrap", two)["cursor"]
        for expected in ("ONE", ""):
            with pytest.raises(ValueError, match="vehicle_unavailable"):
                a.run("ingest", two, "signal_map", {"1204": 1}, {"sts": 1}, 1, "gcj02", 6, expected)
            with pytest.raises(ValueError, match="vehicle_unavailable"):
                a.run("associate_observation", two, "trip", "t", oid, "completed", 2, 3, expected)
            with pytest.raises(ValueError, match="vehicle_unavailable"):
                a.run("discard_trip_groups", two, ["t"], expected)
        assert not a.run("pull", two, cursor)["changes"]
        assert a.run("records_page", two)["records"][0]["phase"] == "recording"
        assert a.run("ingest", one, "signal_map", {"1204": 1}, {"sts": 1}, 1)


@pytest.mark.parametrize("kind", ["trip", "charge"])
def test_legacy_migration_checks_the_vin_on_each_worker_turn(tmp_path, kind):
    with opened(tmp_path / "history.sqlite") as a:
        one, two = [a.run("ensure_vehicle", vin) for vin in ("ONE", "TWO")]
        cursor = a.run("bootstrap", two)["cursor"]
        for expected in ("ONE", ""):
            with pytest.raises(ValueError, match="vehicle_unavailable"):
                a.run("legacy_pending", two, kind, ["same"], expected)
            with pytest.raises(ValueError, match="vehicle_unavailable"):
                a.run("import_legacy", two, kind, "same", [], {}, expected)
            with pytest.raises(ValueError, match="vehicle_unavailable"):
                a.run("set_migration_status", two, "complete", expected)
        assert a.run("app_scope", two, "TWO")["vehicle"]["migration_status"] == "pending"
        assert not a.run("pull", two, cursor)["changes"]
        assert not a.run("records_page", two)["records"]
        # Both the original API and its VIN-aware form continue to work.
        for vid, suffix in ((one, ()), (two, (" two ",))):
            assert a.run("legacy_pending", vid, kind, ["same"], *suffix) == ["same"]
            a.run("import_legacy", vid, kind, "same", [], {}, *suffix)
            assert a.run("legacy_pending", vid, kind, ["same"], *suffix) == []
            a.run("set_migration_status", vid, "complete", *suffix)
        assert a.run("info")["migration"]["status"] == "complete"


def test_upgrade_keeps_inflight_materialized_and_seek_snapshots(tmp_path):
    path = tmp_path / "history.sqlite"
    with opened(path) as a:
        vid = a.run("ensure_vehicle", "VIN")
        ids = [a.run("ingest", vid, "signal_map", {"1319": n}, {"sts": n}, n) for n in range(1, 4)]

        def old_snapshot():
            with a._c() as c:
                c.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)", ("old", vid, 6, int(time.time()) + 1800, "[]"))
                c.executemany("INSERT INTO snapshot_items VALUES(?,?,?)", [("old", n, n + 1) for n in range(6)])
            return a._token({"source_id": a._meta("source_id"), "dataset_id": a._meta("dataset_id"),
                             "vehicle_id": vid, "view": "bootstrap", "snapshot_id": "old", "offset": 1})

        legacy = a._executor.submit(old_snapshot).result()
        page = a.run("bootstrap", vid, None, 1)
        seek = page["next_page_token"]
        assert a._executor.submit(lambda: a._c().execute(
            "SELECT COUNT(*) FROM snapshot_items").fetchone()[0]).result() == 6
        a.run("delete_entity", vid, "observation", ids[-1])

    with opened(path) as a:
        for token in (legacy, seek):
            rows = []
            while token:
                page = a.run("bootstrap", vid, token, 2)
                rows.extend(page["items"])
                token = page["next_page_token"]
            assert len(rows) == 5
            assert [r["data"]["observation_id"] for r in rows if r["entity_type"] == "observation"] == ids[1:]
            assert a.run("pull", vid, page["cursor"])["changes"][0]["entity_id"] == ids[-1]


def test_stalled_read_keeps_snapshot_but_does_not_block_other_vin_or_writes(tmp_path, monkeypatch):
    with opened(tmp_path / "history.sqlite") as a:
        one, two = [a.run("ensure_vehicle", vin) for vin in ("ONE", "TWO")]
        first = a.run("ingest", one, "signal_map", {"1204": 1}, {"sts": 1}, 1)
        started, resume = Event(), Event()
        bootstrap = a.bootstrap

        def hold(*args):
            assert a._c().execute("PRAGMA query_only").fetchone()[0] == 1
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                a._c().execute("DELETE FROM snapshots")
            started.set()
            assert resume.wait(8)
            return bootstrap(*args)

        monkeypatch.setattr(a, "bootstrap", hold)
        with ThreadPoolExecutor(max_workers=2) as pool:
            page = pool.submit(a.run, "bootstrap", one)
            try:
                assert started.wait(4)
                other = pool.submit(a.run, "ingest", two, "signal_map", {"1204": 2}, {"sts": 2}, 2)
                assert other.result(timeout=4)
                pool.submit(a.run, "delete_entity", one, "observation", first).result(timeout=4)
                assert not page.done()
            finally:
                resume.set()
            old = page.result(timeout=4)
        assert old["items"][0]["data"]["observation_id"] == first
        assert a.run("pull", one, old["cursor"])["changes"][0]["op"] == "observation.delete"
        assert a.run("observations", one)["points"] == []
        assert len(a.run("observations", two)["points"]) == 1
        a.run("recover")
        assert a.run("pull", one, old["cursor"])["changes"][-1]["data"]["event"] == "archive_recovered"


def test_many_revisions_deletes_scopes_and_byte_limited_pages_match_reference(tmp_path):
    with opened(tmp_path / "history.sqlite") as a:
        one, two = [a.run("ensure_vehicle", vin) for vin in ("ONE", "TWO")]
        rng = random.Random(1003)
        obs = []
        for n in range(260):
            if n % 4 == 0:
                obs.append(a.run("ingest", one, "signal_map", {"1204": "值" * 15000}, {"sts": n + 1}, n))
            if n % 20 == 0:
                a.run("delete_entity", one, "observation", obs[-1])
            vid, kind = rng.choice((one, one, two)), rng.choice(("trip", "charge"))
            name = str(rng.randrange(13))
            a.run("put_record", vid, kind, name, {"revision": n})
            if n % 5 == 0:
                a.run("delete_entity", vid, "record", name, kind)
        # Exercise arbitrary record identifiers that happen to equal a raw sample ID.
        a.run("put_record", one, "trip", obs[2], {"revision": 1})
        a.run("delete_entity", one, "record", obs[2], "trip")

        def reference():
            latest = {}
            for seq, op, kind, rid, data in a._c().execute(
                    "SELECT seq,op,kind,entity_id,data FROM changes WHERE vehicle_id=? ORDER BY seq", (one,)):
                typ, _, verb = op.partition(".")
                key = (typ, kind, rid)
                if verb == "delete":
                    latest.pop(key, None)
                else:
                    latest[key] = (seq, {"entity_type": typ, "data": json.loads(data)})
            return [item for _, item in sorted(latest.values())]

        expected = a._executor.submit(reference).result()
        seen, token = [], None
        while True:
            page = a.run("bootstrap", one, token, 200)
            assert page["items"] and len(json.dumps(page, ensure_ascii=False).encode()) < 512 * 1024
            seen.extend(page["items"])
            token = page["next_page_token"]
            if not token:
                break
        assert seen == expected
        assert not a.run("pull", one, page["cursor"])["changes"]


def test_legacy_batch_skips_tombstones_and_never_resurrects_on_sample_removal(tmp_path):
    with opened(tmp_path / "history.sqlite") as a:
        one, two = [a.run("ensure_vehicle", vin) for vin in ("ONE", "TWO")]
        ids = [str(i) for i in range(1500)]
        sample = a.run("ingest", one, "signal_map", {"1204": 7}, {"sts": 4}, 4)
        a.run("associate_observation", one, "trip", "1201", sample, "completed", 0, 4)
        a.run("delete_entity", one, "record", "1201", "trip", True)
        cursor = a.run("bootstrap", one)["cursor"]
        a.run("delete_entity", one, "record", "1201", "trip", True)
        assert a.run("pull", one, cursor)["changes"] == []
        a.run("delete_entity", one, "observation", sample)
        assert [r["op"] for r in a.run("pull", one, cursor)["changes"]] == ["observation.delete"]
        a.run("import_legacy", one, "trip", "1", [], {})
        a.run("put_record", one, "trip", "401", {"phase":"recording"})
        assert a.run("legacy_pending", one, "trip", ids) == [n for n in ids if n not in ("1", "401", "1201")]
        assert a.run("legacy_pending", one, "charge", ids) == ids
        assert a.run("legacy_pending", two, "trip", ids) == ids
        assert a.run("legacy_pending", one, "trip", []) == []
        assert [r["record_id"] for r in a.run("records_page", one)["records"]] == ["1", "401"]
        with pytest.raises(ValueError, match="not_found"):
            a.run("delete_entity", one, "record", "1201", "trip")


@pytest.mark.parametrize("missing_column", [True, False])
def test_pre_kind_and_interrupted_upgrade_preserve_old_group_domains(tmp_path, missing_column):
    path = tmp_path / "upgrade.sqlite"
    with opened(path) as a:
        vids = [a.run("ensure_vehicle", name) for name in ("ONE", "TWO")]
        for vid in vids:
            for n in range(310):
                a.run("put_record", vid, "trip", "same", {"revision": n})
            a.run("put_record", vid, "charge", "same", {"revision": 10})
            a.run("delete_entity", vid, "record", "same", "charge")
            a.run("ingest", vid, "signal_map", {"1319": 12}, {"sts": 1}, 4)
    with sqlite3.connect(path) as c:
        c.execute("DROP INDEX changes_revisions")
        if missing_column:
            c.execute("ALTER TABLE changes DROP COLUMN kind")
        else:
            c.execute("UPDATE changes SET kind='' WHERE seq>1")
        # A malformed late legacy entry must roll back all prior batches and DDL.
        row = c.execute("SELECT rowid,data FROM changes WHERE op='record.delete' ORDER BY vehicle_id DESC").fetchone()
        c.execute("UPDATE changes SET data='invalid' WHERE rowid=?", (row[0],))
    c.close()
    a = SyncArchive(path)
    try:
        with pytest.raises(ValueError):
            a.run("open")
        assert not a.ready
    finally:
        a.shutdown()
    with sqlite3.connect(path) as c:
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='changes_revisions'").fetchone()
        assert ("kind" not in [col[1] for col in c.execute("PRAGMA table_info(changes)")]) == missing_column
        if not missing_column:
            assert c.execute("SELECT COUNT(*) FROM changes WHERE kind!=''").fetchone()[0] == 2
        c.execute("UPDATE changes SET data=? WHERE rowid=?", (row[1], row[0]))
    c.close()
    with opened(path) as a:
        for vid in vids:
            page = a.run("bootstrap", vid)
            rows = [item["data"] for item in page["items"] if item["entity_type"] == "record"]
            assert len(rows) == 1 and rows[0]["kind"] == "trip" and rows[0]["revision"] == 309
            assert len(page["items"]) == 3


@pytest.mark.parametrize("phase", ["completed", "partial"])
def test_late_delivery_never_reopens_a_closed_group(tmp_path, phase):
    with opened(tmp_path / "history.sqlite") as a:
        vid = a.run("ensure_vehicle", "ONE")
        first, other = [a.run("ingest", vid, "signal_map", {"1319": 7}, {"sts": n}, n) for n in (4, 5)]
        group = (vid, "trip", "one")
        assert a.run("associate_observation", *group, first, "recording", 4)
        assert a.run("associate_observation", *group, None, phase, 4, 8)
        cursor = a.run("bootstrap", vid)["cursor"]
        assert not a.run("associate_observation", *group, first, "recording", 4)
        assert not a.run("pull", vid, cursor)["changes"]
        assert a.run("associate_observation", *group, other, "recording", 4)
        row, = a.run("records_page", vid)["records"]
        assert row["phase"] == phase and row["boundary_hint"]["ended_at_ms"] == 8
        assert a.run("membership_page", *group)["observation_ids"] == [first, other]
