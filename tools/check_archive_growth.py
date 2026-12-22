"""Measure append-only membership storage in a temporary offline SQLite archive.

    python3.12 -B tools/check_archive_growth.py --frames 600

All generated observations are synthetic. This does not open any installed archive.
"""
from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

PATH = Path(__file__).resolve().parents[1] / "custom_components" / "leapmotor" / "sync_archive.py"
SPEC = importlib.util.spec_from_file_location("offline_archive", PATH)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


def measure(path, frames, *, compact, protected=False):
    if protected:
        sys.path.insert(0, str(PATH.parents[2]))
        from server.storage import ProtectedArchive
        archive = ProtectedArchive(path, secrets.token_bytes(32))
        archive.compact_memberships = compact
    else:
        archive = module.SyncArchive(path, ha_compat=compact)
    archive.open()
    try:
        vid = archive.ensure_vehicle("SYNTHETIC")
        started = 1_790_000_000_000
        ids = []
        begin = perf_counter()
        for i in range(frames):
            stamp = started + i * 6000
            oid = archive.ingest(vid, "signal_map",
                                 {"1318": 9000 + i / 10, "1319": 60, "100003": 80, "1182": 20},
                                 {"collectTimeMs": stamp}, stamp)
            ids.append(oid)
            archive.associate_observation(vid, "trip", "sample", oid, "recording", started)
        archive.associate_observation(vid, "trip", "sample", ids[-1], "completed", started, stamp)
        elapsed = perf_counter() - begin
        for revision in (1, max(1, frames // 2), frames):
            actual, token = [], None
            while True:
                page = archive.membership_page(vid, "trip", "sample", revision, token, 200)
                actual.extend(page["observation_ids"])
                if not page["has_more"]:
                    break
                token = page["next_page_token"]
            assert actual == ids[:revision]
        db = archive._c()
        # Count the physical rows, not the compatibility view for old HA readers.
        rows = db.execute(f"SELECT count(*) FROM {archive._baseline_table}").fetchone()[0]
        if compact:
            rows += db.execute("SELECT count(*) FROM record_membership_appends").fetchone()[0]
        assert rows == (frames if compact else frames * (frames + 1) // 2)
        versions = db.execute("SELECT count(*) FROM record_memberships").fetchone()[0]
        assert versions == frames
    finally:
        archive.close()
        archive.shutdown()
    print(f"{'SQLCipher' if protected else 'SQLite'} {'compact' if compact else 'original'} "
          f"frames={frames} versions={versions} "
          f"membership_items={rows} sqlite_bytes={path.stat().st_size} seconds={elapsed:.3f}", flush=True)
    return rows, path.stat().st_size


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frames", type=int, default=600)
    parser.add_argument("--protected", action="store_true",
                        help="Use the standalone service's installed SQLCipher backend with a temporary key")
    parser.add_argument("--mode", choices=["both", "original", "compact"], default="both")
    options = parser.parse_args()
    maximum = 30_000 if options.mode == "compact" else 900
    if not 1 <= options.frames <= maximum:
        parser.error(f"frames must be between 1 and {maximum} for this mode")
    with TemporaryDirectory(prefix="archive-growth-") as temp:
        for compact in (False, True):
            if options.mode == "both" or compact == (options.mode == "compact"):
                measure(Path(temp) / f"{compact}.sqlite", options.frames, compact=compact,
                        protected=options.protected)
