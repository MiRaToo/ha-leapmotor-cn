"""Exercise the Studio CLI in-process with generated credentials, no sockets."""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import secrets
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

pytest.importorskip("aiohttp")
from aiohttp.test_utils import make_mocked_request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import check_studio_controls as check


ORIGIN = "https://studio-test-only.api-inference.modelscope.net"


@pytest.fixture
def cli(tmp_path, monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("unexpected outbound client")

    monkeypatch.setattr(check.aiohttp, "ClientSession", no_network)
    admin, gateway = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    env, raw = tmp_path / "fake.env", tmp_path / "fake.token"
    env.write_text(f"LEAPMORE_DATA_KEY=unused\nLEAPMORE_ADMIN_TOKEN={admin}\n")
    raw.write_text(gateway + "\n")
    env.chmod(0o600)
    raw.chmod(0o600)
    return SimpleNamespace(admin=admin, gateway=gateway, env=env, raw=raw, args=[
        "--origin", ORIGIN, "--admin-file", str(env), "--token-file", str(raw), "--simulate-only"])


@pytest.mark.parametrize("slug", ["x", "9", "x--9", "q" * 56])
def test_valid_origins(slug):
    assert check._ORIGIN.fullmatch(ORIGIN.replace("test-only", slug))


@pytest.mark.parametrize("origin", [
    ORIGIN.replace("https:", "http:"), ORIGIN.replace("test-only", "x" * 57),
    ORIGIN.replace("test-only", "-a"), ORIGIN.replace("test-only", "a-"),
    ORIGIN.replace("test-only", ""), ORIGIN.replace("test-only", "UPPER"),
    ORIGIN.replace("test-only", "a.b"), ORIGIN.replace("test-only", "a_b"),
    ORIGIN.replace("studio-", "user@studio-"), ORIGIN.replace("studio-", ""),
    ORIGIN + "/", ORIGIN + ":443", ORIGIN + "?query", ORIGIN + "#id",
    ORIGIN + ".example.org", ORIGIN + "\n", "https://test-only.ms.show",
])
def test_origin_rejected_before_file_or_network(cli, origin, monkeypatch, capsys):
    monkeypatch.setattr(check, "_private_file", lambda path: pytest.fail("read credentials"))
    cli.args[1] = origin
    assert asyncio.run(check.main(cli.args)) == 1
    assert "studio-" not in capsys.readouterr().err


@pytest.mark.parametrize("issue", ["mode", "symlink", "duplicate_admin", "multiline", "same", "too_large"])
def test_bad_input_stays_local_and_redacted(cli, issue, capsys):
    if issue == "mode":
        cli.env.chmod(0o644)
    elif issue == "symlink":
        cli.raw.rename(cli.raw.with_suffix(".target"))
        cli.raw.symlink_to(cli.raw.with_suffix(".target"))
    elif issue == "duplicate_admin":
        cli.env.write_text(cli.env.read_text() * 2)
    elif issue == "multiline":
        cli.raw.write_text(cli.gateway + "\n" + cli.gateway)
    elif issue == "same":
        cli.raw.write_text(cli.admin)
    else:
        cli.raw.write_text(cli.gateway * 300)
    assert asyncio.run(check.main(cli.args)) == 1
    out = capsys.readouterr()
    assert not out.out and out.err == "FAIL: arguments or private files\n"


def test_explicit_simulation_required_and_bad_arguments_redacted(cli, capsys):
    for args in [cli.args[:-1], cli.args + [cli.gateway]]:
        with pytest.raises(SystemExit) as exc:
            asyncio.run(check.main(args))
        assert exc.value.code == 2
        assert capsys.readouterr().err == "Invalid arguments. Use --help.\n"


class Gateway:
    """Stub the gateway only. Run the actual HTTP app, archive and fake car."""

    def __init__(self, app, cli, fault):
        self.app, self.cli, self.fault = app, cli, fault
        self.owner = asyncio.current_task()
        self.calls, self.sensitive = [], [cli.gateway, cli.admin, ORIGIN, check._DEMO_PIN, *check._VINS]

    @asynccontextmanager
    async def session(self, *, trust_env, cookie_jar, timeout):
        assert trust_env is False and isinstance(cookie_jar, check.aiohttp.DummyCookieJar)
        assert 0 < timeout.total <= 30
        yield self

    @asynccontextmanager
    async def request(self, method, url, *, headers, allow_redirects, **kwargs):
        assert url.startswith(ORIGIN + "/") and allow_redirects is False
        path = url.removeprefix(ORIGIN)
        data = kwargs["json"]
        assert (method == "GET" and data is None) if path == "/healthz" else (method == "POST" and data is not None)
        if "Authorization" not in headers:
            assert not headers and path == "/healthz"
            yield SimpleNamespace(status=403 if self.fault == "gateway403" else 401)
            return
        assert headers["Authorization"] == "Bearer " + self.cli.gateway
        self.calls.append(path)
        if path == "/admin/v1/revoke" and self.calls.count(path) == 1:
            if self.fault == "timeout_before_revoke":
                raise TimeoutError(data["device_id"])
            if self.fault == "cancel_revoke":
                self.owner.cancel()
                await asyncio.sleep(0)
        if self.fault == "redirect":
            yield SimpleNamespace(status=307, headers={"Location": "https://elsewhere.invalid/"})
            return
        req = make_mocked_request(method, path, headers={"Content-Type": "application/json", **headers}, app=self.app)
        req._read_bytes = json.dumps(data).encode()
        response = await self.app._handle(req)
        body = json.loads(response.body)
        result = body.get("result")
        if path == "/admin/v1/status" and result:
            self.sensitive.extend(car["vehicle_ref"] for car in result["vehicles"])
            if self.fault == "real" or (self.fault == "switched" and "/api/v1/control/verify" in self.calls):
                result["simulated"] = False
            elif self.fault == "wrong_scenario":
                result["scenario"] = "commute"
            elif self.fault == "extra_car":
                result["vehicles"].append(result["vehicles"][0])
            elif self.fault == "wrong_model":
                result["vehicles"][1]["model"] = "unexpected"
            elif self.fault == "missing_device":
                result["devices"] = []
        if path == "/admin/v1/invite":
            self.sensitive.append(result["code"])
            result["url"] = "https://ignored.invalid/"
        if path == "/api/v1/pair":
            self.sensitive.extend([result["token"], result["device_id"]])
            if self.fault == "lost_pair":
                raise TimeoutError(result["token"])
            if self.fault == "cancel_pair":
                self.owner.cancel()
                await asyncio.sleep(0)
        if path == "/api/v1/vehicles" and result and self.fault == "wrong_vin":
            result[-1]["vin"] = "TEST0000000000009"
        if path == "/api/v1/control/submit" and result:
            self.sensitive.append(result["msgId"])
            if self.fault == "bad_receipt":
                result["msgId"] = "mismatched"
        if path == "/api/v1/state" and result and self.fault == "bad_readback":
            result["locked"] = True
        if path == "/api/v1/control/status" and self.fault == "unconfirmed":
            body["result"] = "pending"
        if path == "/admin/v1/revoke" and self.fault == "lost_revoke" and self.calls.count(path) == 1:
            raise TimeoutError(data["device_id"])
        if self.fault == "still_valid" and path == "/api/v1/vehicles" and "/admin/v1/revoke" in self.calls:
            yield SimpleNamespace(status=200)
            return

        async def chunks(size):
            yield json.dumps(body).encode()

        yield SimpleNamespace(status=response.status, content_type=response.content_type,
                              content=SimpleNamespace(iter_chunked=chunks))


@pytest.mark.parametrize("fault, expected_pairs, sent", [
    (None, 2, 6), ("gateway403", 2, 6), ("redirect", 0, 0), ("real", 0, 0),
    ("wrong_scenario", 0, 0), ("extra_car", 0, 0), ("wrong_vin", 1, 0),
    ("wrong_model", 0, 0), ("missing_device", 1, 0), ("unconfirmed", 2, 1),
    ("lost_pair", 1, 0), ("switched", 2, 0), ("bad_receipt", 2, 1), ("bad_readback", 2, 1),
    ("still_valid", 2, 6), ("lost_revoke", 2, 6),
    ("timeout_before_revoke", 2, 6), ("cancel_pair", 1, 0), ("cancel_revoke", 2, 6),
])
def test_studio_contract(tmp_path, cli, monkeypatch, capsys, fault, expected_pairs, sent):
    pytest.importorskip("sqlcipher3")
    from server import http
    from server.simulation import FakeClient
    from server.storage import Config

    async def run():
        monkeypatch.setattr(http, "os", SimpleNamespace(environ={"LEAPMORE_STUDIO_PROXY": "1"}))
        config = Config(tmp_path / "demo", secrets.token_bytes(32), cli.admin, simulation=True, scenario="demo")
        app = http.create_app(config, polling=False)
        app.on_startup.freeze()
        await app.startup()
        app.freeze()
        try:
            rt = app[http._RUNTIME]
            assert isinstance(rt.account.client, FakeClient)
            # The CLI must leave a pre-existing synthetic registration alone.
            invitation = await rt.admin("invite", {"grants": {next(iter(rt.vehicles)): ["state"]}})
            rt.db.pair({"code": invitation["code"], "device_id": str(uuid4())})
            baseline = rt.db.devices()
            gateway = Gateway(app, cli, fault)
            monkeypatch.setattr(check.aiohttp, "ClientSession", gateway.session)
            cancelled = fault in ("cancel_pair", "cancel_revoke")
            if cancelled:
                with pytest.raises(asyncio.CancelledError):
                    await check.main(cli.args)
            else:
                status = await check.main(cli.args)
            out = capsys.readouterr()
            assert all(secret not in out.out + out.err for secret in gateway.sensitive)
            retried = fault in ("lost_revoke", "timeout_before_revoke")
            if cancelled:
                assert not out.out
            elif fault in (None, "gateway403") or retried:
                assert status == 0, out.err
                assert ("gateway 403" if fault == "gateway403" else "gateway 401") in out.out
                assert gateway.calls.count("/api/v1/control/status") == 6
                assert gateway.calls.count("/api/v1/control/verify") == 3
                assert gateway.calls.count("/api/v1/vehicles") == 5
            else:
                assert status == 1 and not out.out
            assert gateway.calls.count("/admin/v1/invite") == expected_pairs
            assert gateway.calls.count("/api/v1/pair") == expected_pairs
            assert gateway.calls.count("/admin/v1/revoke") == expected_pairs + int(retried)
            assert rt.db.devices() == baseline
            assert rt.account.client.sent == [(check._VINS[0], code)
                                               for code in [110, 110, 230, 230, 170, 170][:sent]]
        finally:
            await app.cleanup()

    asyncio.run(run())
