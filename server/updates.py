"""Opt-in Studio updates. Only signed, dependency-compatible source can be staged."""
from __future__ import annotations

import asyncio
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from zipfile import ZipFile

import aiohttp
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .backup import _database_bytes
from .leap.app_models import AppError, fields, require
from .leap.app_service import BACKEND_VERSION

ORIGIN = "https://leapmore.mirato66.cloud/downloads/backend"
PUBLIC_KEY = "ee921bfc82df4c76da1030a629a4e2968732c885ebe76940ba5a3736fa9c3287"
DEPENDENCIES = sha256(Path(__file__).with_name("requirements.txt").read_bytes()).hexdigest()
MAX_PACKAGE = 12 * 1024**2
MAX_CONTENT = 48 * 1024**2
MANIFEST = "custom_components/leapmotor/manifest.json"
_ALLOWED = re.compile(
    r"(?:LICENSE|README\.md|Dockerfile|\.dockerignore|tools/check_history_export\.py|"
    r"server/(?:requirements\.txt|(?:leap/)?[a-z_]+\.py|static/(?:admin\.css|admin\.js|index\.html|studio\.html))|"
    r"custom_components/leapmotor/(?:[a-z_]+\.py|manifest\.json))"
)


def version(value):
    require(isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}", value),
            "invalid_update")
    return tuple(map(int, value.split(".")))


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def verify(doc):
    require(isinstance(doc, dict) and set(doc) == {
        "schema", "format", "version", "notes", "sha256", "size", "requirements", "signature"
    }, "invalid_update")
    payload = doc.copy()
    signature = payload.pop("signature")
    require(type(doc["schema"]) is int and doc["schema"] == 1 and type(doc["format"]) is int
            and type(doc["size"]) is int and 0 < doc["size"] <= MAX_PACKAGE
            and isinstance(doc["notes"], list) and len(doc["notes"]) <= 8
            and all(isinstance(note, str) and 0 < len(note.strip()) <= len(note) <= 160
                    and not re.search(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", note)
                    for note in doc["notes"])
            and all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
                    for value in (doc["sha256"], doc["requirements"]))
            and isinstance(signature, str) and re.fullmatch(r"[0-9a-f]{128}", signature), "invalid_update")
    version(doc["version"])
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(PUBLIC_KEY)).verify(bytes.fromhex(signature), canonical(payload))
    except Exception:
        raise AppError("invalid_update") from None
    return doc


def check_bundle(data, doc, destination=None):
    verify(doc)
    require(doc["requirements"] == DEPENDENCIES and doc["format"] == 1, "update_conflict")
    require(len(data) == doc["size"] and sha256(data).hexdigest() == doc["sha256"], "invalid_update")
    with ZipFile(BytesIO(data)) as archive:
        names = set(archive.namelist())
        require(len(names) == len(archive.filelist) <= 180 and
                {MANIFEST, "server/__main__.py", "server/updates.py", "server/http.py", "server/studio_boot.py",
                 "server/requirements.txt", "server/__init__.py", "server/leap/__init__.py"} <= names
                and sum(item.file_size for item in archive.filelist) <= MAX_CONTENT, "invalid_update")
        for item in archive.filelist:
            require(_ALLOWED.fullmatch(item.filename) and item.external_attr >> 16 == 0o100644, "invalid_update")
            content = archive.read(item)
            if item.filename == MANIFEST:
                require(json.loads(content)["version"] == doc["version"], "invalid_update")
            elif item.filename == "server/requirements.txt":
                require(sha256(content).hexdigest() == DEPENDENCIES, "update_conflict")
            if destination:
                path = destination / item.filename
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as output:
                    output.write(content)


async def fetch(relative, limit):
    timeout = aiohttp.ClientTimeout(total=45 if limit > 16384 else 8, connect=5)
    try:
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False, auto_decompress=False,
                                         headers={"Accept-Encoding": "identity"}) as session:
            async with session.get(f"{ORIGIN}/{relative}", allow_redirects=False) as response:
                require(response.status == 200, "update_unavailable")
                data = bytearray()
                async for block in response.content.iter_chunked(65536):
                    require(len(data) + len(block) <= limit, "invalid_update")
                    data.extend(block)
                return bytes(data)
    except (aiohttp.ClientError, TimeoutError, OSError):
        raise AppError("update_unavailable") from None


def atomic(path, data):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def check_space(directory):
    size = _database_bytes(directory)
    require(size is not None, "update_conflict")
    require(shutil.disk_usage(directory).free >= size + MAX_CONTENT + MAX_PACKAGE + 32 * 1024**2,
            "insufficient_space")


def check_idle(rt):
    require(not any(c.trips.active or c.charges.active or c._driving() or (c.state and c.state.charging)
                    for c in rt.vehicles.values()), "busy_recording")


class Updates:
    def __init__(self, config):
        self.config = config
        self.directory = config.directory / ".updates"
        self.deployment = "studio" if os.getenv("LEAPMORE_STUDIO_PROXY") == "1" else "docker"
        self.managed = self.deployment == "studio" and os.getenv("LEAPMORE_MANAGED_BOOT") == "1"
        self.lock = asyncio.Lock()
        self.cached = None
        self.next_check = 0

    def load(self, *, recover=False):
        require(not self.directory.is_symlink(), "invalid_update")
        path = self.directory / "state.json"
        if not path.exists():
            return {}
        require(not path.is_symlink() and path.is_file(), "invalid_update")
        try:
            require(path.stat().st_size <= 96 * 1024, "invalid_update")
            state = json.loads(path.read_bytes())
            require(isinstance(state, dict) and set(state) <= {"active", "previous", "pending", "trial", "result"}
                    and state.get("result") in (None, "updated", "failed", "cancelled", "rolled_back"),
                    "invalid_update")
            for slot in ("active", "previous", "pending", "trial"):
                if slot in state:
                    verify(state[slot])
            return state
        except (AppError, ValueError, RecursionError):
            if not recover:
                raise AppError("invalid_update") from None
            # Quarantine only update metadata. A broken download must not lock out the owner.
            os.replace(path, self.directory / ("invalid-" + str(time.time_ns()) + ".json"))
            fallback = {"result": "failed"}
            atomic(path, canonical(fallback))
            return fallback

    def save(self, state):
        atomic(self.directory / "state.json", canonical(state))
        keep = {doc["sha256"] for doc in state.values() if isinstance(doc, dict)}
        for path in self.directory.glob("*.zip"):
            if re.fullmatch("[a-f0-9]{64}", path.stem) and path.stem not in keep:
                try:
                    path.unlink()
                except OSError:
                    pass  # Cleanup must never undo a committed transition.

    def package(self, doc):
        return self.directory / (verify(doc)["sha256"] + ".zip")

    def status(self):
        result = dict(backend_version=BACKEND_VERSION, deployment=self.deployment, managed_updates=self.managed)
        if self.managed:
            state = self.load()
            if "pending" in state:
                result["update_pending"] = state["pending"]["version"]
            if "result" in state:
                result["update_result"] = state["result"]
        return result

    def ready(self):
        if not self.managed:
            return
        state = self.load()
        if "trial" in state:
            require(state["trial"]["version"] == BACKEND_VERSION, "update_conflict")
            state.pop("previous", None)
            if "active" in state:
                state["previous"] = state["active"]
            state.update(active=state.pop("trial"), result="updated")
            self.save(state)

    async def latest(self, manual):
        if not manual:
            require(not self.config.simulation and not self.config.test_origin, "update_unavailable")
            if time.monotonic() < self.next_check:
                require(self.cached, "update_unavailable")
                return self.cached
        self.next_check = time.monotonic() + 900
        self.cached = None
        self.cached = verify(json.loads(await fetch("latest.json", 16384)))
        self.next_check = time.monotonic() + 21600
        return self.cached

    async def handle(self, method, params, rt):
        async with self.lock:
            try:
                if method == "updates":
                    fields(params, (), ("manual",))
                    require(type(params.get("manual", False)) is bool)
                    doc = await self.latest(params.get("manual", False))
                    return {"version": doc["version"], "notes": doc["notes"],
                            "compatible": doc["format"] == 1 and doc["requirements"] == DEPENDENCIES}
                require(self.managed, "unsupported")
                state = self.load()
                if method == "cancelupdate":
                    fields(params)
                    require(state.pop("pending", None), "update_conflict")
                    self.save(dict(state, result="cancelled"))
                    return {}
                fields(params, ("version",))
                require(os.getenv("LEAPMORE_UPDATE_ROLLBACK") != "1", "update_conflict")
                require(not state.get("pending") and not state.get("trial")
                        and version(params["version"]) > version(BACKEND_VERSION), "update_conflict")
                check_idle(rt)
                check_space(self.config.directory)
                seen = self.cached
                doc = await self.latest(True)
                require(doc["version"] == params["version"] and doc["format"] == 1
                        and doc["requirements"] == DEPENDENCIES, "update_conflict")
                require(not seen or seen["version"] != doc["version"] or seen["sha256"] == doc["sha256"],
                        "update_conflict")
                data = await fetch(f"v{doc['version']}/leapmore-source.zip", doc["size"])
                await asyncio.to_thread(check_bundle, data, doc)
                check_idle(rt)
                package = self.package(doc)
                await asyncio.to_thread(atomic, package, data)
                try:
                    check_idle(rt)
                except AppError:
                    package.unlink(missing_ok=True)
                    raise
                state.pop("result", None)
                self.save(dict(state, pending=doc))
                return {"version": doc["version"]}
            except AppError:
                raise
            except OSError:
                raise AppError("insufficient_space") from None
            except Exception:
                raise AppError("invalid_update") from None
