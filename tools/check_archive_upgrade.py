"""Exercise a temporary HA archive through the GitHub baseline, this tree and rollback.

Requires the baseline object in this repository. Never opens an installed HA directory.
"""
from __future__ import annotations

from contextlib import contextmanager
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "custom_components/leapmotor/sync_archive.py"
BASE = "1c50a2b615329dc73a9959ac99858b3dfa34168f"


def implementation(path):
    spec = spec_from_file_location("temporary_sync_archive", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SyncArchive


@contextmanager
def opened(archive, path, *, ha=False):
    recorder = archive(path, ha_compat=True) if ha else archive(path)
    try:
        recorder.open()
        assert recorder.info()["protocol_version"] == 1
        yield recorder
    finally:
        recorder.close()
        recorder.shutdown()


def read_page(archive, ref, first=None):
    page = first or archive.bootstrap(ref, limit=83)
    items = [*page["items"]]
    while page["has_more"]:
        page = archive.bootstrap(ref, page["next_page_token"], 83)
        items.extend(page["items"])
    return items, page["cursor"]


def check(root):
    source = subprocess.check_output(["git", "show", f"{BASE}:{SOURCE}"], cwd=ROOT)
    prior = root / "prior.py"
    prior.write_bytes(source)
    old, new = implementation(prior), implementation(ROOT / SOURCE)
    file = root / "leapmotor_sync_v1.sqlite"
    vin, other = "TEST0000000000001", "TEST0000000000002"
    record = "stable-trip"

    def sample(a, vehicle, n):
        t = 1_797_681_600_000 + n * 6000
        return a.ingest(vehicle, "signal_map", {"1204": 84, "1318": 1200 + n / 10},
                        {"sts": t}, t + 100, "gcj02")

    with opened(old, file) as a:
        va, vb = a.ensure_vehicle(vin), a.ensure_vehicle(other)
        identity = {key: a.info()[key] for key in ("source_id", "dataset_id")}
        ids = [sample(a, va, n) for n in range(225)]
        second = sample(a, vb, 0)
        a.put_record(va, "trip", record, {"phase": "recording", "revision": 1})
        revision = a.replace_record_membership(va, "trip", record, ids, "partial")["membership_revision"]
        initial, cursor = read_page(a, va)
        assert len(initial) == 451  # Each observation also has a successful poll event.
        assert [item["data"]["observation_id"] for item in initial if item["entity_type"] == "observation"] == ids
        pending = a.bootstrap(va, limit=9)
        members = a.membership_page(va, "trip", record, revision, None, 100)
        assert pending["has_more"] and members["has_more"]

    with opened(new, file, ha=True) as a:
        assert all(a.info()[key] == value for key, value in identity.items())
        assert (a.ensure_vehicle(vin), a.ensure_vehicle(other)) == (va, vb)
        assert not a.pull(va, cursor)["changes"]
        assert ids[-1] == sample(a, va, 224)
        added = sample(a, va, 225)
        assert added not in ids
        assert a.associate_observation(va, "trip", record, added, "recording", 1_797_681_600_000)
        assert read_page(a, va, pending)[0] == initial
        tail = a.membership_page(va, "trip", record, None, members["next_page_token"], 200)
        assert members["observation_ids"] + tail["observation_ids"] == ids
        delta = a.pull(va, cursor)
        assert len(delta["changes"]) == 4 and not delta["has_more"]
        assert second not in json.dumps(delta)
        current, _ = read_page(a, va)
        saved = a.bootstrap(va, limit=8)
        current_revision = a.membership_page(va, "trip", record, None, None, 200)
        assert current_revision["coverage"] == "partial"
        assert current_revision["observation_count"] == 226
        assert a._c().execute("SELECT count(*) FROM record_membership_baselines").fetchone()[0] == 225
        assert a._c().execute("SELECT count(*) FROM record_membership_appends").fetchone()[0] == 1

    with opened(old, file) as a:
        assert all(a.info()[key] == value for key, value in identity.items())
        assert a.ensure_vehicle(vin) == va and a.ensure_vehicle(other) == vb
        assert read_page(a, va, saved)[0] == current
        assert not a.pull(va, delta["next_cursor"])["changes"]
        tail = a.membership_page(va, "trip", record, None, current_revision["next_page_token"], 200)
        assert current_revision["observation_ids"] + tail["observation_ids"] == [*ids, added]
        assert len(read_page(a, vb)[0]) == 2
        next_id = sample(a, va, 226)
        assert a.associate_observation(va, "trip", record, next_id, "recording", 1_797_681_600_000)

    with opened(new, file, ha=True) as a:
        final = a.pull(va, delta["next_cursor"])
        assert len(final["changes"]) == 3 and next_id in json.dumps(final)
        items = read_page(a, va)[0]
        assert len(items) == 456  # 227 observations, 228 polls, one grouped record.
        assert sum(item["entity_type"] == "observation" for item in items) == 227
        latest = sample(a, va, 227)
        assert a.associate_observation(va, "trip", record, latest, "completed", 1_797_681_600_000)
        assert a._c().execute("SELECT count(*) FROM record_membership_appends").fetchone()[0] == 2
        assert a._c().execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not a._c().execute("PRAGMA foreign_key_check").fetchall()

    with opened(old, file) as a:
        first = a.membership_page(va, "trip", record, None, None, 200)
        tail = a.membership_page(va, "trip", record, None, first["next_page_token"], 200)
        assert first["observation_ids"] + tail["observation_ids"] == [*ids, added, next_id, latest]
        assert a.membership_page(va, "trip", record, revision, None, 100) == members
    return {"baseline": BASE, "versions": ["baseline", "local", "baseline", "local", "baseline"],
            "vehicles": 2, "samples": [228, 1], "preserved_member_revision": revision,
            "identity": "preserved", "in_flight_snapshot_pages": "preserved", "cursor": "preserved",
            "integrity": "ok"}


if __name__ == "__main__":
    with TemporaryDirectory(prefix="leapmore-archive-upgrade-") as directory:
        print(json.dumps(check(Path(directory))))
