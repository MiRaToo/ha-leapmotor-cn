"""A copyable project must never expose a shared admin or write a vehicle database."""
import asyncio
from base64 import b64encode
from hashlib import sha256
import os
import re
import secrets

from aiohttp.test_utils import TestClient, TestServer
import pytest

from server.__main__ import _application
from server.http import _RUNTIME
from server.storage import ConfigurationError
from tools.build_studio import files


@pytest.fixture
def studio(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("LEAPMORE_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("LEAPMORE_STUDIO_TEMPLATE", "1")
    monkeypatch.setenv("LEAPMORE_STUDIO_PROXY", "1")
    monkeypatch.setenv("LEAPMORE_DATA_DIR", str(tmp_path / "private"))
    return tmp_path / "private"


@pytest.mark.parametrize("labels", [False, True])
def test_template_exposes_only_copy_instructions(studio, labels, monkeypatch):
    if labels:
        monkeypatch.setenv("LEAPMORE_DATA_KEY", "COPY_DATA_KEY")
        monkeypatch.setenv("LEAPMORE_ADMIN_TOKEN", "COPY_ADMIN_TOKEN")

    async def check():
        async with TestClient(TestServer(_application())) as client:
            assert _RUNTIME not in client.app
            page = await client.get("/?token=untrusted")
            html = await page.text()
            assert page.status == 200 and "untrusted" not in html
            assert "COPY_DATA_KEY" not in html and "COPY_ADMIN_TOKEN" not in html
            assert "https://modelscope.cn/studios/fork?target=Sumitt/leapmore-backend" in html
            assert "非公开" in html and "LEAPMORE_DATA_KEY" in html and "LEAPMORE_ADMIN_TOKEN" in html
            csp = page.headers["Content-Security-Policy"]
            assert "connect-src 'none'" in csp and "form-action 'none'" in csp and "unsafe-" not in csp
            assert page.headers["Referrer-Policy"] == "no-referrer"
            for tag in ("script", "style"):
                code, = re.findall(rf"<{tag}>(.*?)</{tag}>", html, re.S)
                digest = b64encode(sha256(code.encode()).digest()).decode()
                assert f"{tag}-src 'sha256-{digest}'" in csp
            assert not re.search(r"\b(fetch|localStorage|sessionStorage|indexedDB|cookie|postMessage|"
                                 r"WebSocket|XMLHttpRequest|sendBeacon|console|Math\.random|eval|innerHTML)\b", html)
            assert (await (await client.get("/healthz")).json()) == {"status": "template"}
            for path in ("/admin.js", "/admin.css", "/admin/v1/status", "/api/v1/pair", "/api/v1/vehicles",
                         "/api/v1/commands", "/history", "/.env"):
                assert (await client.get(path)).status == 404
                assert (await client.post(path, json={})).status == 404
    asyncio.run(check())
    assert not studio.exists()


def test_template_is_opt_in_and_partial_setup_does_not_boot(studio, monkeypatch):
    with monkeypatch.context() as settings:
        settings.setenv("LEAPMORE_SIMULATE", "0")
        with pytest.raises(ConfigurationError):
            _application()
    for key in ("LEAPMORE_STUDIO_PROXY", "LEAPMORE_STUDIO_TEMPLATE"):
        with monkeypatch.context() as settings:
            settings.delenv(key)
            with pytest.raises(ConfigurationError):
                _application()
    for key in ("LEAPMORE_ADMIN_TOKEN", "LEAPMORE_DATA_KEY"):
        with monkeypatch.context() as settings:
            settings.setenv(key, secrets.token_urlsafe(32))
            with pytest.raises(ConfigurationError):
                _application()
    assert not studio.exists()


def test_configured_copy_loads_private_simulator(studio, monkeypatch):
    for key in ("LEAPMORE_DATA_KEY", "LEAPMORE_ADMIN_TOKEN"):
        monkeypatch.setenv(key, secrets.token_urlsafe(32))

    async def check():
        async with TestClient(TestServer(_application())) as client:
            assert client.app[_RUNTIME].config.simulation
            html = await (await client.get("/")).text()
            assert "解锁管理台" in html and "复制到我的魔搭" not in html
            assert (await client.post("/admin/v1/status", json={})).status == 401
            assert (await client.get("/studio.html")).status == 404
    asyncio.run(check())


def test_template_only_enabled_in_studio_image():
    assert b"LEAPMORE_STUDIO_TEMPLATE=1" in dict(files())["Dockerfile"]
    assert b"LEAPMORE_STUDIO_TEMPLATE" not in dict(files(compose=True))["Dockerfile"]
