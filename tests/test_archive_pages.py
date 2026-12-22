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
