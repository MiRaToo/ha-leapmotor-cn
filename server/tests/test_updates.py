"""Exercise the real Studio loader on loopback, using only throwaway keys and SQLCipher data."""
import asyncio
from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time

from aiohttp import web
from aiohttp.test_utils import TestServer, TestClient
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from server import updates as u
from server.http import create_app, _RUNTIME
from server.runtime import Runtime
from server.storage import Config, open_database
from server.studio_boot import select
from tools.build_backend_update import stage
from tools.build_studio import files
from tools.check_studio_upgrade import seed, check_access, snapshot


REAL_FETCH = u.fetch


@pytest.fixture
def release(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("LEAPMORE_"):
            monkeypatch.delenv(key)
    env = dict(LEAPMORE_STUDIO_PROXY="1", LEAPMORE_STUDIO_TEMPLATE="1", LEAPMORE_SIMULATE="1",
               LEAPMORE_DATA_DIR=str(tmp_path / "data"), LEAPMORE_MANAGED_BOOT="1",
               LEAPMORE_DATA_KEY=secrets.token_urlsafe(32), LEAPMORE_ADMIN_TOKEN=secrets.token_urlsafe(32))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw().hex()
    base = tmp_path.resolve() / "old"
    for name, content in files():
        path = base / ("server/STUDIO.md" if name == "README.md" else name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.replace(u.PUBLIC_KEY.encode(), public.encode()))
    assert b'server.studio_boot' in (base / "Dockerfile").read_bytes()
    monkeypatch.setattr(u, "PUBLIC_KEY", public)
    candidate = base.with_name("candidate")
    shutil.copytree(base, candidate)
    version = u.version(u.BACKEND_VERSION)
    latest = ".".join(map(str, (*version[:2], version[2] + 1)))
    manifest = candidate / u.MANIFEST
    manifest.write_text(json.dumps(dict(json.loads(manifest.read_bytes()), version=latest)))
    output = base.with_name("feed")
    stage(output, key, ["本机验证"], root=candidate, release=latest)
    doc = json.loads((output / "latest.json").read_bytes())

    async def fetch(relative, limit):
        assert relative in ("latest.json", f"v{latest}/leapmore-source.zip")
        content = (output / relative).read_bytes()
        assert len(content) <= limit
        return content

    monkeypatch.setattr(u, "fetch", fetch)
    return Config.from_env(), base, doc, key, output


@contextmanager
def deployed(root, rollback=False):
    with socket.socket() as temp:
        temp.bind(("127.0.0.1", 0))
        port = temp.getsockname()[1]
    env = {name: value for name, value in os.environ.items() if name.startswith("LEAPMORE_")}
    env.pop("LEAPMORE_MANAGED_BOOT")
    env.update(PORT=str(port), LEAPMORE_UPDATE_ROLLBACK=str(int(rollback)))
    process = subprocess.Popen([sys.executable, "-B", "-m", "server.studio_boot"], cwd=root, env=env)

    def call(path, token, status=200):
        conn = HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            conn.request("POST", path, "{}", {"X-LeapMore-Authorization": "Bearer " + token,
                                              "Content-Type": "application/json"})
            response = conn.getresponse()
            assert response.status == status
            return json.loads(response.read()).get("result")
        finally:
            conn.close()
    try:
        for _ in range(200):
            assert process.poll() is None
            try:
                status = call("/admin/v1/status", env["LEAPMORE_ADMIN_TOKEN"])
                break
            except ConnectionRefusedError:
                time.sleep(.05)
        else:
            pytest.fail("startup timed out")
        yield call, status
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=10)


def test_signed_update_and_rollback_preserve_existing_grants_and_history(release):
    cfg, base, doc, _, _ = release

    async def setup():
        rt = Runtime(cfg)
        try:
            await rt.start(polling=False)
            clients = await seed(rt)
            await rt.admin("prepare", {"version": doc["version"]})
            assert rt.status()["update_pending"] == doc["version"]
            return clients
        finally:
            await rt.close()

    def samples():
        with closing(open_database(cfg.directory / "archive.sqlite", cfg.key, existing=True)) as db:
            return {tuple(row) for row in db.execute("SELECT * FROM observations")}

    def stable_data():
        # The live scheduler adds raw frames and updates recorder checkpoints.
        # Closed trips, charges, tracks, grants and all existing frames must survive.
        data = snapshot(cfg)
        for name in ("observations", "observations_count", "ledger"):
            del data[name]
        return data

    clients = asyncio.run(setup())
    before, frames = stable_data(), samples()
    for rollback in (False, False, True):
        with deployed(base, rollback) as (call, status):
            expected = u.BACKEND_VERSION if rollback else doc["version"]
            assert status["managed_updates"] and status["backend_version"] == expected
            assert status["update_result"] == ("rolled_back" if rollback else "updated")
            for role in ("full", "history"):
                info = call("/api/v1/info", clients[role]["token"])
                assert info["instance_id"] == clients["full"]["instance_id"]
                assert info["managed_updates"] and info["deployment"] == "studio" and info["backend_version"] == expected
            call("/api/v1/info", clients["revoked"]["token"], 401)
            call("/admin/v1/prepare", clients["full"]["token"], 401)
        assert before == stable_data()
        current = samples()
        assert frames <= current
        frames = current

    async def confirm():
        rt = Runtime(cfg)
        try:
            await rt.start(polling=False)
            await check_access(rt, clients)
        finally:
            await rt.close()
    asyncio.run(confirm())


def test_only_admin_can_prepare_cancel_and_check(release, monkeypatch):
    cfg, _, doc, _, output = release

    async def run():
        async with TestClient(TestServer(create_app(cfg, polling=False))) as client:
            async def admin(op, params, status=200, authorized=True):
                headers = {"X-LeapMore-Authorization": "Bearer " + cfg.admin} if authorized else {}
                reply = await client.post("/admin/v1/" + op, json=params, headers=headers)
                assert reply.status == status, await reply.text()
                return (await reply.json())["result" if status == 200 else "error"]
            await admin("updates", {}, 401, False)
            await admin("updates", {}, 503)
            info = await admin("updates", {"manual": True})
            assert info == dict(version=doc["version"], notes=doc["notes"], compatible=True)
            params = {"version": doc["version"]}
            await admin("prepare", {"version": "0.0.0"}, 409)
            rt = client.app[_RUNTIME]
            with monkeypatch.context() as patch:
                patch.setattr(next(iter(rt.vehicles.values())), "_driving", lambda: True)
                assert (await admin("prepare", params, 409))["code"] == "busy_recording"
            assert await admin("prepare", params) == params
            await admin("prepare", params, 409)
            await admin("cancelupdate", {})
            assert not rt.updates.package(doc).exists()
            package = output / f"v{doc['version']}/leapmore-source.zip"
            package.write_bytes(b"broken")
            await admin("prepare", params, 422)
            assert "pending" not in rt.updates.load()
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["damaged", "trial", "active_trip", "probe", "metadata"])
def test_failed_trial_keeps_original_data(release, failure, monkeypatch):
    cfg, _, doc, _, _ = release

    async def run():
        rt = Runtime(cfg)
        try:
            await rt.start(polling=False)
            await seed(rt)
            await rt.admin("prepare", {"version": doc["version"]})
            if failure == "active_trip":
                rt.db.write({"ledger:test:trips": {"active": {"id": "new"}}})
            return rt.updates
        finally:
            await rt.close()

    updates = asyncio.run(run())
    before = snapshot(cfg)
    if failure == "metadata":
        (updates.directory / "state.json").write_bytes(b"{")
    if failure == "damaged":
        updates.package(doc).write_bytes(b"broken")
    if failure == "trial":
        code = select(cfg)
        assert code
        shutil.rmtree(code)  # Simulate a crash before the candidate reports ready.
    if failure == "probe":
        monkeypatch.setattr("server.studio_boot._PROBE", "raise RuntimeError()")
    assert select(cfg) is None
    assert updates.load() == {"result": "failed"}
    assert snapshot(cfg) == before


def test_signed_fields_and_bundle_validation(release, monkeypatch):
    cfg, _, doc, key, output = release
    data = (output / f"v{doc['version']}/leapmore-source.zip").read_bytes()
    with pytest.raises(u.AppError):
        u.verify(dict(doc, notes=["变更"]))
    with pytest.raises(u.AppError):
        u.check_bundle(data[::-1], doc)
    for changes in (dict(requirements="0" * 64), dict(version="0.0.1"), dict(format=2)):
        altered = dict(doc, **changes)
        del altered["signature"]
        altered["signature"] = key.sign(u.canonical(altered)).hex()
        with pytest.raises(u.AppError):
            u.check_bundle(data, altered)
    monkeypatch.delenv("LEAPMORE_STUDIO_PROXY")
    assert not u.Updates(cfg).managed


def test_insufficient_space_and_changed_dependency_do_not_stage(release, monkeypatch):
    cfg, _, doc, key, output = release

    async def run():
        rt = Runtime(cfg)
        try:
            await rt.start(polling=False)
            params = {"version": doc["version"]}
            with monkeypatch.context() as patch:
                patch.setattr(shutil, "disk_usage", lambda _: type("Disk", (), {"free": 0}))
                with pytest.raises(u.AppError) as caught:
                    await rt.admin("prepare", params)
                assert caught.value.code == "insufficient_space"
            doc.pop("signature")
            doc["requirements"] = "1" * 64
            doc["signature"] = key.sign(u.canonical(doc)).hex()
            (output / "latest.json").write_bytes(u.canonical(doc))
            assert not (await rt.admin("updates", {"manual": True}))["compatible"]
            with pytest.raises(u.AppError) as caught:
                await rt.admin("prepare", params)
            assert caught.value.code == "update_conflict"
            assert not rt.updates.directory.exists()
        finally:
            await rt.close()
    asyncio.run(run())

def test_official_feed_transport_is_bounded_and_sends_no_credentials(release, monkeypatch):
    cfg, _, doc, _, output = release
    monkeypatch.setattr(u, "fetch", REAL_FETCH)

    async def run():
        calls = []

        async def serve(request):
            assert not {"Authorization", "Cookie", "X-LeapMore-Authorization"} & set(request.headers)
            assert not request.query
            calls.append(request.path)
            if request.path == "/redirect":
                raise web.HTTPFound("/latest.json")
            return web.Response(body=(output / request.path[1:]).read_bytes())

        site = web.Application()
        site.router.add_get("/{name:.+}", serve)
        async with TestServer(site) as test:
            monkeypatch.setattr(u, "ORIGIN", str(test.make_url("/")).rstrip("/"))
            rt = Runtime(cfg)
            try:
                await rt.start(polling=False)
                await rt.admin("prepare", {"version": doc["version"]})
                assert calls == ["/latest.json", f"/v{doc['version']}/leapmore-source.zip"]
                for url, limit in (("latest.json", 3), ("redirect", 16384)):
                    with pytest.raises(u.AppError):
                        await u.fetch(url, limit)
                assert calls[-1] == "/redirect"
            finally:
                await rt.close()
    asyncio.run(run())
