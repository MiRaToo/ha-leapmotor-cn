"""Studio-only offline loader. The template, not the downloaded package, owns startup."""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp

from .__main__ import _startup_message, main
from .backup import _journal_tables
from .storage import Config, ProcessLock, check_installation, open_database
from .studio_template import needs_setup
from .updates import BACKEND_VERSION, Updates, check_bundle, check_space, version

# Never log child output. Never start collection, renew tokens or call a vehicle in the probe.
_PROBE = """
import asyncio, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
def offline(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo', 'socket.sendto'):
        raise RuntimeError()
sys.addaudithook(offline)
from server.__main__ import main
from server.runtime import Runtime
from server.storage import Config
from server.updates import BACKEND_VERSION
async def run():
    config = Config.from_env()
    if config.directory != Path(sys.argv[2]) or BACKEND_VERSION != sys.argv[3]:
        raise RuntimeError()
    rt = Runtime(config)
    try:
        await asyncio.to_thread(rt.archive.run, 'open')
    finally:
        await rt.close()
asyncio.run(run())
"""
_RUN = """
import atexit, shutil, sys
sys.path.insert(0, sys.argv[1])
atexit.register(shutil.rmtree, sys.argv[1], ignore_errors=True)
from server.__main__ import main
main()
"""


def _snapshot(config):
    """Check identity, sessions, settings, grants and record counts on the disposable copy only."""
    check_installation(config)
    tables = {"service": ("settings", "devices", "device_history", "device_phone_keys", "invitations"),
              "archive": ("metadata", "vehicles", "records", "observations", "record_observations",
                          "record_memberships", "record_membership_items"), "commands": ()}
    result = {}
    for name, names in tables.items():
        path = config.directory / (name + ".sqlite")
        if name == "commands" and not path.exists():
            continue
        with closing(open_database(path, config.key, existing=True)) as db:
            if name == "commands":
                names = _journal_tables(db)
            for table in names:
                if name == "service" or table in ("metadata", "vehicles", "phone_enrollments"):
                    rows = db.execute(f"SELECT * FROM {table} ORDER BY 1")
                    digest = sha256()
                    for row in rows:
                        if table == "settings":
                            key, value = row
                            if key.startswith("ledger:") and key.endswith((":trips", ":charges")):
                                if (json.loads(value) or {}).get("active"):
                                    raise ValueError("busy")
                        digest.update(repr(tuple(row)).encode())
                    result[table] = digest.digest()
                else:
                    result[table] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    return result


def preflight(config, code, release):
    check_space(config.directory)
    with TemporaryDirectory(dir=config.directory, prefix=".probe-") as scratch:
        target = Path(scratch) / config.subdir
        target.mkdir()
        for name in ("service.sqlite", "archive.sqlite", "commands.sqlite"):
            for suffix in ("", "-wal", "-journal"):
                path = config.directory / (name + suffix)
                if path.exists():
                    shutil.copyfile(path, target / path.name)
        probe = replace(config, directory=target, restore_id="")
        before = _snapshot(probe)
        env = dict(os.environ, LEAPMORE_DATA_DIR=scratch, LEAPMORE_RESTORE_ID="")
        subprocess.run([sys.executable, "-I", "-B", "-c", _PROBE, str(code), str(target), release],
                       cwd=code, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=90)
        if _snapshot(probe) != before:
            raise ValueError("incompatible")


def extract(updates, doc):
    path = updates.package(doc)
    if path.is_symlink() or path.stat().st_size != doc["size"]:
        raise ValueError("invalid package")
    code = Path(mkdtemp(prefix="leapmore-"))
    try:
        check_bundle(path.read_bytes(), doc, code)
        return code
    except BaseException:
        shutil.rmtree(code, ignore_errors=True)
        raise


def select(config):
    """Caller holds the installation lock. Never fetch from the network on boot."""
    updates = Updates(config)
    state = updates.load(recover=True)
    base = version(BACKEND_VERSION)
    if not state:
        return None
    if not all((config.directory / name).is_file() for name in ("service.sqlite", "archive.sqlite")):
        raise ValueError("missing installation")
    check_installation(config)
    # A rebuilt base image supersedes any older cached release.
    for slot in ("previous", "active", "pending"):
        if slot in state and version(state[slot]["version"]) <= base:
            state.pop(slot)
            updates.save(state)
    if state.pop("trial", None):
        # Last boot never reported ready. The last working slot is still intact.
        state["result"] = "failed"
        updates.save(state)
    elif os.getenv("LEAPMORE_UPDATE_ROLLBACK") == "1":
        state.pop("pending", None)
        if state.get("result") != "rolled_back":
            state.pop("active", None)
            if "previous" in state:
                state["active"] = state.pop("previous")
            state["result"] = "rolled_back"
        updates.save(state)
    elif state.get("result") == "rolled_back":
        state.pop("result")
        updates.save(state)
    elif "pending" in state:
        doc = state.pop("pending")
        code = None
        try:
            if version(doc["version"]) <= version(state.get("active", {}).get("version", BACKEND_VERSION)):
                raise ValueError("downgrade")
            code = extract(updates, doc)
            preflight(config, code, doc["version"])
        except Exception:
            if code:
                shutil.rmtree(code, ignore_errors=True)
            state["result"] = "failed"
            updates.save(state)
        else:
            updates.save(dict(state, trial=doc))
            return code
    for slot in ("active", "previous"):
        if slot in state:
            try:
                code = extract(updates, state[slot])
            except Exception:
                state.pop(slot)
                state["result"] = "failed"
                updates.save(state)
            else:
                if slot == "previous":
                    state["active"] = state.pop(slot)
                    updates.save(state)
                return code
    return None


def boot():
    os.umask(0o077)
    if os.getenv("LEAPMORE_STUDIO_PROXY") != "1" or (
            os.getenv("LEAPMORE_STUDIO_TEMPLATE") == "1" and needs_setup(os.environ)):
        return main()
    os.environ["LEAPMORE_MANAGED_BOOT"] = "1"
    try:
        config = Config.from_env()
        with closing(ProcessLock(config.directory)):
            code = select(config)
        if code:
            os.execv(sys.executable, [sys.executable, "-I", "-B", "-c", _RUN, str(code)])
    except Exception as error:
        raise SystemExit("启动失败。" + _startup_message(error)) from None
    main()


if __name__ == "__main__":
    boot()
