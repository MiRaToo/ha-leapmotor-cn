"""Compact archive membership storage retains all revisions and old cursors."""
from contextlib import contextmanager
import sqlite3

import pytest

from test_sync_archive import SyncArchive


@contextmanager
def opened(path, *, compact=True, ha=False):
    archive = SyncArchive(path, ha_compat=True) if ha else SyncArchive(path, compact_memberships=compact)
    archive.open()
    try:
        yield archive
        assert not archive._c().execute("PRAGMA foreign_key_check").fetchall()
    finally:
        archive.close()
        archive.shutdown()


def sample(a, vid, i):
    return a.ingest(vid, "signal_map", {"1319": i % 80}, {"sts": 1000 + i}, 1000 + i)


def append(a, vid, i, kind="trip", rid="same"):
    oid = sample(a, vid, i)
    assert a.associate_observation(vid, kind, rid, oid, "recording", 1000)
    return oid


def read(a, vid, revision, *, kind="trip", rid="same", limit=200):
    token = None
    seen = set()
    ids = []
    snapshot = None
    while True:
        page = a.membership_page(vid, kind, rid, revision, token, limit)
        assert page["membership_revision"] == revision
        assert 0 <= len(page["observation_ids"]) <= limit
        assert page["snapshot_id"] == (snapshot or page["snapshot_id"])
        snapshot = page["snapshot_id"]
        ids.extend(page["observation_ids"])
        if not page["has_more"]:
            assert page["next_page_token"] is None and page["observation_count"] == len(ids)
            return ids
        token = page["next_page_token"]
        assert token and token not in seen
        seen.add(token)


@pytest.mark.parametrize("ha", [False, True])
def test_live_recording_is_linear_without_changing_a_single_historical_revision(tmp_path, ha):
    with opened(tmp_path / "recording.sqlite", ha=ha) as a:
        vid = a.ensure_vehicle("A")
        ids = [append(a, vid, i) for i in range(600)]
        assert not a.associate_observation(vid, "trip", "same", ids[-1], "recording", 1000)
        assert a.associate_observation(vid, "trip", "same", ids[-1], "completed", 1000, 1600)
        db = a._c()
        assert db.execute(f"SELECT count(*) FROM {a._baseline_table}").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM record_membership_appends").fetchone()[0] == 600
        assert db.execute("SELECT count(DISTINCT snapshot_id) FROM record_memberships").fetchone()[0] == 600
        for revision in range(1, 601):
            assert read(a, vid, revision) == ids[:revision]
        latest = a.membership_page(vid, "trip", "same")
        assert latest["membership_revision"] == 600 and latest["coverage"] == "partial"
        assert a.records_page(vid)["records"][0]["phase"] == "completed"
        if ha:
            a._has_appends = False
            for revision in (1, 300, 600):
                assert read(a, vid, revision) == ids[:revision]


@pytest.mark.parametrize("ha", [False, True])
def test_old_snapshot_and_prefix_page_tokens_survive_mixed_writers_and_restart(tmp_path, ha):
    path = tmp_path / "mixed.sqlite"
    with opened(path, compact=False) as a:
        vid = a.ensure_vehicle("A")
        ids = [append(a, vid, i) for i in range(5)]
        original = a.membership_page(vid, "trip", "same", 5, None, 2)
        original_info = a.info()
        cursor = a.bootstrap(vid)["cursor"]
        roots = [r[0] for r in a._c().execute(
            "SELECT rootpage FROM sqlite_master WHERE tbl_name='record_membership_items' ORDER BY rootpage")]
        assert not a._c().execute("SELECT name FROM sqlite_master WHERE name='record_membership_appends'").fetchall()
        assert a._c().execute("SELECT count(*) FROM record_membership_items").fetchone()[0] == 15
    with opened(path, ha=ha) as a:
        assert a.info() == original_info
        assert a.compact_memberships and not a.pull(vid, cursor)["changes"]
        assert a.membership_page(vid, "trip", "same", None, original["next_page_token"])["observation_ids"] == ids[2:]
        ids += [append(a, vid, i) for i in range(5, 12)]
        assert a.pull(vid, cursor)["changes"]
        assert read(a, vid, 12, limit=3) == ids
        assert read(a, vid, 5, limit=1) == ids[:5]
        mid = a.membership_page(vid, "trip", "same", 12, None, 4)
        table = "record_membership_baselines" if ha else "record_membership_items"
        assert a._c().execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 15
        assert [r[0] for r in a._c().execute(
            "SELECT rootpage FROM sqlite_master WHERE tbl_name=? ORDER BY rootpage", (table,))] == roots
        assert a._c().execute("SELECT count(*) FROM record_membership_appends").fetchone()[0] == 7
    with opened(path, compact=False) as a:
        if ha:
            # Use the original reader's SELECT, without any awareness of appends.
            a._has_appends = False
        assert a.membership_page(vid, "trip", "same", None, mid["next_page_token"])["observation_ids"] == ids[4:]
        ids.append(append(a, vid, 12))
        assert read(a, vid, 13, limit=3) == ids
    with opened(path, ha=ha) as a:
        ids.append(append(a, vid, 13))
        queries = []
        a._c().set_trace_callback(queries.append)
        assert a.membership_page(vid, "trip", "same", 5, None, 2) == original
        for revision in range(1, len(ids) + 1):
            assert read(a, vid, revision, limit=2) == ids[:revision]
        a._c().set_trace_callback(None)
        if ha:
            assert all("record_membership_items" not in statement for statement in queries)
            assert any("record_membership_baselines" in statement for statement in queries)
            assert any("record_membership_appends" in statement for statement in queries)
            a._has_appends = False
            for revision in range(1, len(ids) + 1):
                assert read(a, vid, revision, limit=2) == ids[:revision]


def test_ha_upgrade_interrupted_after_rename_preserves_original_table_and_writes(tmp_path):
    path = tmp_path / "interrupted.sqlite"
    with opened(path, compact=False) as a:
        vid = a.ensure_vehicle("A")
        first = append(a, vid, 1)
        cursor = a.bootstrap(vid)["cursor"]
        # Cause the final CREATE TRIGGER to fail, after ALTER TABLE and CREATE VIEW.
        a._c().execute("""CREATE TRIGGER insert_legacy_membership AFTER INSERT ON metadata
                           BEGIN SELECT 1; END""")
    with opened(path, ha=True) as a:
        db = a._c()
        assert not a.compact_memberships and not a._has_appends
        assert db.execute("SELECT type FROM sqlite_master WHERE name='record_membership_items'").fetchone()[0] == "table"
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='record_membership_baselines'").fetchone()
        assert not a.pull(vid, cursor)["changes"]
        second = append(a, vid, 2)
        assert read(a, vid, 2) == [first, second]
        db.execute("DROP TRIGGER insert_legacy_membership")
    with opened(path, ha=True) as a:
        assert a.compact_memberships and read(a, vid, 2) == [first, second]


@pytest.mark.parametrize("ha", [False, True])
def test_reordering_deletion_and_coverages_create_stable_new_baselines(tmp_path, ha):
    with opened(tmp_path / "edits.sqlite", ha=ha) as a:
        vid = a.ensure_vehicle("A")
        a.put_record(vid, "trip", "same", {"phase": "recording", "revision": 1})
        ids = [append(a, vid, i) for i in range(4)]
        assert read(a, vid, 1) == [] and read(a, vid, 5) == ids
        changed = [ids[3], ids[0], ids[2]]
        a.replace_record_membership(vid, "trip", "same", changed, "complete")
        expected = {5: ids, 6: changed, 7: changed + [append(a, vid, 5)]}
        a.delete_entity(vid, "observation", ids[0])
        expected[8] = [oid for oid in expected[7] if oid != ids[0]]
        expected[9] = expected[8] + [append(a, vid, 6)]
        a.replace_record_membership(vid, "trip", "same", [], "unavailable")
        expected[10] = []
        expected[11] = [append(a, vid, 7)]
        for version, values in expected.items():
            assert read(a, vid, version, limit=1) == values
        assert a.membership_page(vid, "trip", "same", 6)["coverage"] == "complete"
        assert a.membership_page(vid, "trip", "same", 10)["coverage"] == "unavailable"
        for version in (7, 8, 9, 11):
            assert a.membership_page(vid, "trip", "same", version)["coverage"] == "partial"
        if ha:
            a._has_appends = False
            for version, values in expected.items():
                assert read(a, vid, version, limit=1) == values


@pytest.mark.parametrize("ha", [False, True])
def test_vehicle_kind_and_record_scopes_do_not_share_member_rows(tmp_path, ha):
    with opened(tmp_path / "scopes.sqlite", ha=ha) as a:
        first, second = a.ensure_vehicle("A"), a.ensure_vehicle("B")
        trip = [append(a, first, i) for i in range(4)]
        charge = [append(a, first, i + 10, "charge") for i in range(4)]
        peer = [append(a, second, i) for i in range(4)]
        token = a.membership_page(first, "trip", "same", 4, None, 2)["next_page_token"]
        for vid, kind in ((second, "trip"), (first, "charge")):
            with pytest.raises(ValueError, match="invalid_cursor"):
                a.membership_page(vid, kind, "same", 4, token)
        with pytest.raises(ValueError, match="not_found"):
            a.associate_observation(first, "trip", "same", peer[-1], "recording", 1000)
        pages = a.membership_pages(first, [("charge", "same", 4), ("trip", "same", 3)], 20)
        assert [page["observation_ids"] for page in pages] == [charge, trip[:3]]
        if ha:
            a._has_appends = False
            assert read(a, first, 4) == trip
        a.discard_trip_groups(first, ["same"])
        with pytest.raises(ValueError, match="not_found"):
            a.membership_page(first, "trip", "same")
        assert read(a, second, 4) == peer
        assert read(a, first, 4, kind="charge") == charge


def test_legacy_import_keeps_actual_point_order_for_appended_members(tmp_path):
    with opened(tmp_path / "legacy.sqlite") as a:
        vid = a.ensure_vehicle("A")
        assert a.import_legacy(vid, "trip", "same", [[31, 119, 15, 1], [], [32, 120, 20, 3]], {}) == 2
        older = read(a, vid, 1)
        assert len(older) == 2
        fresh = append(a, vid, 4)
        assert read(a, vid, 2, limit=2) == [*older, fresh]
        assert read(a, vid, 1) == older


def test_abort_during_append_does_not_advance_the_revision_or_cursor(tmp_path):
    with opened(tmp_path / "rollback.sqlite") as a:
        vid = a.ensure_vehicle("A")
        first, second = append(a, vid, 1), sample(a, vid, 2)
        cursor = a.bootstrap(vid)["cursor"]
        db = a._c()
        db.execute("""CREATE TRIGGER fail_append BEFORE INSERT ON record_membership_appends
                      BEGIN SELECT RAISE(ABORT, 'storage failed'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="storage failed"):
            a.associate_observation(vid, "trip", "same", second, "recording", 1000)
        assert read(a, vid, 1) == [first]
        assert db.execute("SELECT count(*) FROM record_observations").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM record_memberships").fetchone()[0] == 1
        assert not a.pull(vid, cursor)["changes"]
        db.execute("DROP TRIGGER fail_append")
        assert a.associate_observation(vid, "trip", "same", second, "recording", 1000)
        assert read(a, vid, 2) == [first, second]
        assert len(a.pull(vid, cursor)["changes"]) == 1
