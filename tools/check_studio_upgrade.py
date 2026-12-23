"""Offline upgrade and downgrade rehearsal on disposable SQLCipher data.

Run with the server's Python environment and the local v0.4.0 tag available.
Each process uses the same simulated installation. No backup export/import,
Docker, deployed service, user environment or real vehicle is involved.
"""
from __future__ import annotations

from argparse import ArgumentParser
import asyncio
from contextlib import closing
from dataclasses import asdict
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tarfile
import tempfile
import time
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
BASE = "refs/tags/v0.4.0"
VEHICLE_SETTINGS = ((True, 55.67), (False, 78.9))


async def seed(runtime):
    from server.leap.api import Session
    from server.storage import digest

    first, second = runtime.vehicles
    for ref, (record, capacity) in zip((first, second), VEHICLE_SETTINGS, strict=True):
        await runtime.admin("record", {"vehicle_ref": ref, "record": record, "capacity": capacity})

    async def pair(label, grants, history=False):
        purpose = {"purpose": "history"} if history else {}
        invitation = await runtime.admin("invite", {"grants": grants, **purpose})
        return runtime.db.pair({"code": invitation["code"], "device_id": str(uuid4()),
                                "label": label, **purpose})

    full = await pair("主手机", {first: ["state", "mileage", "control", "location", "media"],
                             second: ["state", "mileage"]})
    await runtime.admin("location", {"device_id": full["device_id"], "vehicle_ref": first, "enabled": False})
    history = await pair("同步", {first: ["state", "mileage", "location"]}, history=True)
    revoked = await pair("旧手机", {first: ["state"]})
    await runtime.admin("revoke", {"device_id": revoked["device_id"]})
    request_id = str(uuid4())
    submit = {"vehicle_ref": first, "vin": runtime.vehicles[first].vin, "request_id": request_id,
              "command": {"kind": "find"}, "pin": "246810", "expires_at": int(time.time() * 1000) + 40_000}
    result = await runtime.service.handle("control/submit", submit, full["token"])
    assert result["msgId"] == request_id and len(runtime.account.client.sent) == 1
    # The simulated account never signs in. Exercise the actual saved-session schema.
    account = Session(phone="00000000000", account_id="example", token=secrets.token_hex(32),
                      refresh_token=secrets.token_hex(32), device_id=str(uuid4()))
    runtime.db.write({"account": asdict(account), "phone_scope": digest(account.phone),
                      "account_scope": digest(account.account_id)})
    return {"full": full, "history": history, "revoked": revoked, "first": first, "second": second}


async def check_access(runtime, clients):
    from server.leap.app_models import AppError

    async def call(key, operation, params=None):
        return await runtime.service.handle(operation, params or {}, clients[key]["token"])

    first, second = clients["first"], clients["second"]
    for ref, (record, capacity) in zip((first, second), VEHICLE_SETTINGS, strict=True):
        car = runtime.vehicles[ref]
        assert car.options["record"] is record
        assert car.options["capacity"] == car.trips.capacity_kwh == car.charges.capacity == capacity
    assert (await call("full", "info"))["instance_id"] == clients["full"]["instance_id"]
    cars = {car["id"]: car for car in await call("full", "vehicles")}
    assert set(cars) == {first, second}
    assert cars[first]["grants"] == {"location": False, "control": True, "mileage": True}
    assert cars[first]["backendAccess"]["media"] is True
    only, = await call("history", "vehicles")
    assert only["id"] == first and only["backendAccess"]["historyOnly"]
    assert only["grants"] == {"location": True, "control": False, "mileage": True}
    route = {"vehicle_ref": first, "vin": only["vin"]}
    trip, = (await call("history", "history/trips/list", route))["trips"]
    track = {**route, "trip_id": trip["id"]}
    assert (await call("history", "history/trips/track", track))["points"]
    assert (await call("history", "history/charging/history", route))["sessions"]
    for key, op, params, expected in [
        ("history", "state", {"vehicle_ref": first}, "forbidden"),
        ("full", "history/trips/track", track, "forbidden"),
        ("revoked", "vehicles", {}, "unauthorized"),
    ]:
        try:
            await call(key, op, params)
        except AppError as exc:
            assert exc.code == expected
        else:
            raise AssertionError(f"Unexpected access: {key} {op}")


def snapshot(config):
    from server.leap.api import Session
    from server.storage import open_database

    result = {}

    def fingerprint(name, data):
        result[name] = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    for name in ("service", "archive", "commands"):
        path = config.directory / (name + ".sqlite")
        with path.open("rb") as file:
            assert file.read(16) != b"SQLite format 3\0"
        with closing(open_database(path, config.key, existing=True)) as db:
            result["cipher"] = db.execute("PRAGMA cipher_version").fetchone()[0]
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            if name == "service":
                settings = dict(db.execute("SELECT name,value FROM settings"))
                for key in ("instance", "archive_dataset", "account", "account_scope", "phone_scope", "vehicles"):
                    assert json.loads(settings[key])
                    fingerprint(key, json.loads(settings[key]))
                assert Session(**json.loads(settings["account"])).refresh_token
                ledger = {k: json.loads(v) for k, v in settings.items() if k.startswith("ledger:")}
                assert ledger
                fingerprint("ledger", ledger)
                tables = ("devices", "device_history")
            elif name == "archive":
                tables = ("metadata", "observations", "records", "record_observations",
                          "record_memberships", "record_membership_items")
                result["counts"] = dict(db.execute("SELECT kind,count(*) FROM records WHERE deleted=0 GROUP BY kind"))
                assert result["counts"] == {"trip": 2, "charge": 2}
            else:
                tables = ("commands",)
            for table in tables:
                rows = sorted(tuple(row) for row in db.execute(f"SELECT * FROM {table}"))
                assert rows or table.startswith("record_membership"), table
                result[table + "_count"] = len(rows)
                fingerprint(table, rows)
    assert result["devices_count"] == 2 and result["device_history_count"] == 3
    return result


async def worker():
    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
            raise RuntimeError("The upgrade rehearsal must stay offline")

    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    from server.runtime import Runtime
    from server.storage import Config

    if not __debug__ or not sys.flags.isolated:
        raise SystemExit("Run the parent process without --worker")
    clients, env = json.load(sys.stdin)
    os.environ.update(env)
    cfg = Config.from_env()
    assert cfg.simulation and cfg.scenario == "demo"
    expected = Path(env["LEAPMORE_DATA_DIR"])
    if "LEAPMORE_RESTORE_ID" in env:
        expected /= "import-" + env["LEAPMORE_RESTORE_ID"]
    assert cfg.directory == expected / "simulation"
    assert (cfg.parked_seconds, cfg.driving_seconds) == (123, 12)
    assert cfg.public_url == "https://studio.invalid"
    runtime = Runtime(cfg)
    try:
        await runtime.start(polling=False)
        assert not runtime.problem and len(runtime.vehicles) == 2
        if not clients:
            clients = await seed(runtime)
        await check_access(runtime, clients)
    finally:
        await runtime.close()
    json.dump([clients, snapshot(cfg)], sys.stdout)


def check(previous, candidate, directory):
    directory.mkdir()  # Refuse existing installations, even on accidental reuse.
    env = {"LEAPMORE_SIMULATE": "1", "LEAPMORE_DATA_DIR": str(directory),
           "LEAPMORE_ADMIN_TOKEN": secrets.token_urlsafe(32), "LEAPMORE_DATA_KEY": secrets.token_urlsafe(32),
           "LEAPMORE_PARKED_SECONDS": "123", "LEAPMORE_DRIVING_SECONDS": "12",
           "LEAPMORE_PUBLIC_URL": "https://studio.invalid"}
    clients = None

    def run(source):
        # Separate imports and interpreter per start. Ephemeral tokens only cross a private pipe.
        output = subprocess.check_output([sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker"],
                                         cwd=source, env={}, input=json.dumps([clients, env]), text=True, timeout=60)
        return json.loads(output)

    clients, baseline = run(previous)
    for mode in ("default", "restore_id"):
        if mode == "restore_id":
            # Emulate an installation already using an imported directory, preserving all pairings.
            env["LEAPMORE_RESTORE_ID"] = secrets.token_hex(12)
            target = directory / ("import-" + env["LEAPMORE_RESTORE_ID"])
            target.mkdir()
            (directory / "simulation").rename(target / "simulation")
        for step, source in [("baseline", previous), ("upgrade", candidate),
                             ("restart", candidate), ("rollback", previous)]:
            _, current = run(source)
            changed = [key for key in baseline if baseline[key] != current.get(key)]
            if changed:
                raise AssertionError(f"{mode} {step} changed: {changed}")
        print(f"{mode}: v0.4.0 → candidate → restart → v0.4.0 OK, SQLCipher {baseline['cipher']}, "
              f"{baseline['counts']}, observations={baseline['observations_count']}, devices=2, revoked=1")


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=Path, default=ROOT,
                        help="local source or unpacked Studio build containing server/ and custom_components/")
    candidate = parser.parse_args().candidate.resolve()
    with tempfile.TemporaryDirectory(prefix="studio-upgrade-") as folder:
        prior = Path(folder) / "previous"
        archive = subprocess.check_output(["git", "archive", BASE, "server", "custom_components/leapmotor"], cwd=ROOT)
        with tarfile.open(fileobj=io.BytesIO(archive)) as source:
            source.extractall(prior, filter="data")
        check(prior, candidate, Path(folder) / "data")


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        asyncio.run(worker())
    else:
        main()
