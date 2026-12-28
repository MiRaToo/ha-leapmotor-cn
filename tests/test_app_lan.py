"""Local, synthetic HA device transport checks. No HA instance or network calls."""
import asyncio
import base64
from contextvars import ContextVar
from copy import deepcopy
import json
import re
import secrets
import sqlite3
import sys
from types import ModuleType, SimpleNamespace
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import pytest

from test_app_service import (ADMIN, BODY, Host, OTHER, PIN, REF, TLS, USER, VIN, denied,
                              ha, home_assistant, now_ms, request)
from _leapmore_service import app_lan as lan


class Post:
    def __init__(self, body, *, peer="192.168.5.20", local="192.168.5.10", host=None, port=8123,
                 headers=(), raw=False):
        self.method = "POST"
        self.raw_path = "/api/leapmotor/lan/v1"
        self.scheme = "http"
        self.remote = peer
        self.raw_headers = [(b"Host", (host if host is not None else f"{local}:{port}").encode()),
                            (b"Content-Type", b"application/json"), *headers]
        self.transport = SimpleNamespace(get_extra_info={"peername": (peer, 43892), "sockname": (local, port)}.get)
        self.content_type = "application/json"
        self.data = body if raw else json.dumps(body).encode()
        self.content_length = len(self.data)
        self.content = self

    async def iter_chunked(self, size):
        for i in range(0, len(self.data), size):
            yield self.data[i:i+size]


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    host = Host(tmp_path)
    original = home_assistant(host)
    original.hass.config.path = lambda *parts: tmp_path.joinpath(*parts)
    manager = ha.Manager(original.hass, original.store, None)
    http = ModuleType("homeassistant.components.http")
    http.current_request = ContextVar("request", default=None)
    http.KEY_HASS_USER = "verified_user"
    http.current_request.set({http.KEY_HASS_USER: ADMIN})
    monkeypatch.setitem(sys.modules, http.__name__, http)
    return SimpleNamespace(manager=manager, host=host, http=http, entry=host.entry)


def encode(raw):
    return base64.b64encode(raw).decode("ascii")


def packet(token, op="info", params=None, *, stamp=None, nonce=None, aad=None, raw=None):
    _, ident, key = token.split(".")
    iv = nonce or secrets.token_bytes(12)
    clear = raw if raw is not None else json.dumps({
        "op": op, "ts": now_ms() if stamp is None else stamp, "params": {} if params is None else params,
    }, ensure_ascii=False).encode()
    data = AESGCM(bytes.fromhex(key)).encrypt(iv, clear, aad or f"LeapMore/lan/v1/request/{ident}".encode())
    return {"id": ident, "iv": encode(iv), "data": encode(data)}


def opened(token, sent, reply):
    _, ident, key = token.split(".")
    assert set(reply) == {"iv", "data"} and reply["iv"] != sent["iv"]
    aad = f"LeapMore/lan/v1/response/{ident}/{sent['iv']}".encode()
    iv = base64.b64decode(reply["iv"], validate=True)
    assert len(iv) == 12
    clear = AESGCM(bytes.fromhex(key)).decrypt(iv, base64.b64decode(reply["data"], validate=True), aad)
    return json.loads(clear)


async def rpc(manager, token, method="info", params=None, *, error=None, **kwargs):
    sent = packet(token, method, params, **kwargs)
    response = await manager.lan.handle(Post(sent))
    assert response is not None
    body = opened(token, sent, response)
    if error:
        assert body == {"error": {"code": error}}
        return
    assert set(body) == {"result"}
    return body["result"]


async def issue(fixture, *, history=False):
    code = lan.new_invitation()
    assert re.fullmatch(r"lmi1\.[a-f0-9]{32}\.[a-f0-9]{64}", code)
    await fixture.manager.configure(fixture.entry, fixture.entry.options, code=code,
                                    lan_admin=ADMIN.id, history_only=history)
    return code


def claim_params(**kwargs):
    return {"device_id": str(uuid4()), "label": "模拟手机", **kwargs}


async def enroll(fixture, **kwargs):
    invitation = await issue(fixture)
    params = claim_params(**kwargs)
    device = await rpc(fixture.manager, invitation, "pair", params)
    assert device["device_id"] == params["device_id"] and device["protocol_version"] == 1
    assert re.fullmatch(r"lmd1\.[a-f0-9]{32}\.[a-f0-9]{64}", device["token"])
    return device


def restart(manager):
    return ha.Manager(manager.hass, manager.store, deepcopy(manager.store.saved))


@pytest.mark.parametrize("route", [
    {"local": "100.84.5.10", "host": "100.84.5.10", "port": 80},
    {"local": "127.0.0.1", "peer": "127.0.0.1", "host": "100.84.5.10:80", "port": 80},
    {"local": "::1", "peer": "::1", "host": "ha.home.arpa:8080"},
    {"local": "172.19.0.2", "peer": "172.19.0.1", "host": "192.168.5.10"},
    {"local": "10.0.0.7", "host": "203.0.113.8:65000"},
    {"local": "127.0.0.1", "peer": "127.0.0.1", "host": "ha.internal:8123", "headers": [
        (b"Forwarded", b"for=192.0.2.1"), (b"Via", b"1.1 gateway"), (b"X-Real-IP", b"192.0.2.2"),
        (b"X-Forwarded-For", b"192.0.2.3"), (b"X-Forwarded-Host", b"ha.example"),
        (b"X-Forwarded-Proto", b"http"), (b"X-Forwarded-User", b"admin")]},
])
@pytest.mark.parametrize("history", [False, True])
def test_routes_do_not_determine_pairing_or_permissions(fixture, route, history):
    async def run():
        m = fixture.manager
        code = await issue(fixture, history=history)
        params = claim_params(**({"purpose": "history"} if history else {}))
        def routed(body):
            post = Post(body, **route)
            post.remote = "192.0.2.3"  # HA may have applied trusted proxy settings.
            return post

        for rejected in (packet(code, "pair", params, aad=b"invalid"),
                         packet(code, "pair", params, stamp=now_ms() - 120000)):
            assert await m.lan.handle(routed(rejected)) is None
        assert m.pending and not m.lan.journal.path.exists()
        claim = packet(code, "pair", params)
        device = opened(code, claim, await m.lan.handle(routed(claim)))["result"]
        assert not m.pending
        assert await m.lan.handle(Post(packet(code, "pair", params))) is None
        token = device["token"]
        query = packet(token, "vehicles")
        vehicles = opened(token, query, await m.lan.handle(routed(query)))["result"]
        assert vehicles[0]["grants"]["control"] is not history
        m = restart(m)
        assert await m.lan.handle(Post(query)) is None  # Same replay journal across paths.
        assert await rpc(m, token, "vehicles") == vehicles
        if history:
            cmd = packet(token, "control/submit", BODY)
            assert opened(token, cmd, await m.lan.handle(routed(cmd)))["error"]["code"] == "forbidden"
        await m.configure(fixture.entry, fixture.entry.options, revoke=[device["device_id"]])
        fresh = packet(token, "vehicles")
        assert opened(token, fresh, await m.lan.handle(routed(fresh)))["error"]["code"] == "unauthorized"
    asyncio.run(run())


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost:8123", "[::1]:80", "ha:80", "ha.local",
                                   "100.64.0.1", "100.127.255.254", "100.128.0.1", "203.0.113.8"])
def test_proxy_can_rewrite_host_without_socket_identity(host):
    post = Post({}, host=host)
    post.scheme = "https"  # TLS upstream from a reverse proxy.
    post.transport = None
    lan._validate_http(post)


@pytest.mark.parametrize("host", ["", "192.168.5.10:08123", "192.168.5.10:65536", "ha:0",
                                  "192.168.5.10:8123 ", "ha/path", "ha#fragment", "a@192.168.5.10:8123"])
def test_reject_malformed_host(host):
    with denied("invalid_format"):
        lan._validate_http(Post({}, host=host))


@pytest.mark.parametrize("header", ["Proxy-Authorization", "Authorization", "X-Forwarded-Authorization",
                                    "X_Auth_Token", "X-HA-Access", "X-API-Key", "X-LeapMore-Authorization",
                                    "X-Http-Method-Override", "Upgrade", "Cookie", "Content-Encoding",
                                    "Host", "Content-Type"])
def test_ambient_auth_and_duplicate_headers_rejected(header):
    with denied("invalid_format"):
        lan._validate_http(Post({}, headers=[(header.encode(), b"ignored")]))


def test_only_context_admin_activates_code_and_each_request_rechecks(fixture):
    async def run():
        m, http = fixture.manager, fixture.http
        for current in (None, USER, OTHER, SimpleNamespace(id=ADMIN.id, is_active=False, is_admin=True)):
            http.current_request.set({http.KEY_HASS_USER: current})
            with denied("forbidden"):
                await issue(fixture)
        assert not m.pending and not m.store.saved and not m.lan.journal.path.exists()
        http.current_request.set({http.KEY_HASS_USER: ADMIN})
        code = await issue(fixture)
        assert code not in repr(m.pending) and code.split(".")[2] not in repr(m.pending)
        original = m.hass.auth.async_get_user

        async def demoted(_):
            return USER

        m.hass.auth.async_get_user = demoted
        params = claim_params()
        await rpc(m, code, "pair", params, error="forbidden")
        assert m.pending and not m.store.saved
        m.hass.auth.async_get_user = original
        token = (await rpc(m, code, "pair", params))["token"]
        saved = json.dumps(m.store.saved)
        assert all(secret not in saved for secret in (code, token, token.split(".")[2], VIN))
        assert not m.pending
        assert await m.lan.handle(Post(packet(code, "pair", params))) is None
        assert (await rpc(m, token, "state", BODY))["vehicleId"] == REF
        m.hass.auth.async_get_user = demoted
        for op, args in (("info", {}), ("vehicles", {}), ("devices/revoke", {"device_id": params["device_id"]})):
            await rpc(m, token, op, args, error="forbidden")
        m.hass.auth.async_get_user = original
        assert await rpc(restart(m), token)
    asyncio.run(run())


def test_history_purpose_narrowing_expiry_and_cross_transport_isolation(fixture):
    async def run():
        m, entry = fixture.manager, fixture.entry
        code = await issue(fixture, history=True)
        params = claim_params()
        await rpc(m, code, "pair", {**params, "code": code}, error="invalid_format")
        await rpc(m, code, "pair", params, error="history_only")
        await rpc(m, code, "info", error="unauthorized")
        with denied("invalid_format"):
            await m.handle("pair", {**params, "code": code}, "", ADMIN, TLS)
        token = (await rpc(m, code, "pair", {**params, "purpose": "history"}))["token"]
        assert not (await rpc(m, token, "vehicles"))[0]["grants"]["control"]
        for name in ("state", "control/submit", "history/trips/end", "plans/charge"):
            await rpc(m, token, name, BODY, error="forbidden")
        with denied("unauthorized"):
            await m.handle("info", {}, token, ADMIN, TLS)
        expired = await issue(fixture)
        next(iter(m.pending.values()))["until"] = 0
        assert await m.lan.handle(Post(packet(expired, "pair", claim_params()))) is None
        await m.configure(entry, entry.options, code="ORDINARY")
        ordinary = await m.handle("pair", {**claim_params(), "code": "ORDINARY"}, "", ADMIN, TLS)
        assert await m.handle("info", {}, ordinary["token"], ADMIN, TLS)
        assert (await rpc(m, token))["instance_id"] == ordinary["instance_id"]
        phone = await enroll(fixture, purpose="history")
        await rpc(m, phone["token"], "state", BODY, error="forbidden")
    asyncio.run(run())


def test_revocation_and_scope_reduction_are_shared_across_transports(fixture):
    async def run():
        m, entry = fixture.manager, fixture.entry
        first, second = await enroll(fixture), await enroll(fixture)
        assert len(m.devices("entry")) == 2
        await rpc(m, first["token"], "devices/revoke", {"device_id": second["device_id"]}, error="unauthorized")
        await m.configure(entry, {**entry.options, ha.SCOPES_KEY: ["mileage"]})
        await m.configure(entry, entry.options)
        assert (await rpc(m, first["token"], "vehicles"))[0]["grants"] == {
            "control": False, "location": False, "mileage": True}
        await m.configure(entry, entry.options, revoke=[first["device_id"]])
        await rpc(m, first["token"], error="unauthorized")
        assert await rpc(m, second["token"])
        assert (await rpc(m, second["token"], "devices/revoke",
                          {"device_id": second["device_id"]}))["revoked"]
        await rpc(restart(m), second["token"], error="unauthorized")
        third = await enroll(fixture)
        await m.configure(entry, {ha.ENABLED: False})
        await m.configure(entry, entry.options)
        await rpc(m, third["token"], error="unauthorized")
        assert not m.devices("entry")
    asyncio.run(run())


def test_malformed_unauthenticated_and_too_large_never_touch_disk(fixture):
    async def run():
        m = fixture.manager
        code = await issue(fixture)
        sent = packet(code, "pair", claim_params())
        data = base64.b64decode(sent["data"])
        posts = [
            Post({**sent, "id": "f" * 32}),
            Post({**sent, "id": "X" * 32}),
            Post({**sent, "params": {"op": "state"}}),
            Post({**sent, "iv": encode(bytes(13))}),
            Post({**sent, "iv": sent["iv"] + "="}),
            Post({**sent, "data": "bad#"}),
            Post({**sent, "data": encode(data[:-1])}),
            Post({**sent, "data": encode(data[:-1] + bytes([data[-1] ^ 1]))}),
            Post(packet(code, raw=b'{"ts":1,"ts":2,"op":"pair","params":{}}')),
            Post(packet(code, raw=b'{"ts":NaN,"op":"pair","params":{}}')),
            Post(packet(code, raw=b'\xff')),
            Post(packet(code, aad=b"wrong request binding")),
            Post(packet(code, stamp=now_ms() - 100_000)),
            Post(packet(code, stamp=now_ms() + 100_000)),
            Post(packet(code, stamp=True)),
            Post(packet(code, stamp=float(now_ms()))),
            Post(b'{"id":"duplicated",' + json.dumps(sent).encode()[1:], raw=True),
            Post(b"x" * (lan.MAX_BODY + 1), raw=True),
        ]
        for post in posts:
            assert await m.lan.handle(post) is None
        for key, value in (("method", "GET"), ("raw_path", lan.PATH + "?query=not-allowed"),
                           ("content_type", "text/plain"), ("scheme", "ftp")):
            post = Post(sent)
            setattr(post, key, value)
            assert await m.lan.handle(post) is None
        posts[-1].content_length = None
        assert await m.lan.handle(posts[-1]) is None
        assert not m.lan.journal.path.exists()
        assert m.pending and not m.store.saved and not fixture.host.client.calls
        valid = await m.lan.handle(Post(sent))
        assert "token" in opened(code, sent, valid)["result"]
        with pytest.raises(InvalidTag):
            opened(code, packet(code), valid)
    asyncio.run(run())


def test_concurrent_invitation_uses_one_claim_and_journal_is_private(fixture):
    async def run():
        m = fixture.manager
        code = await issue(fixture)
        packets = [packet(code, "pair", claim_params()) for _ in range(6)]
        replies = await asyncio.gather(*(m.lan.handle(Post(p)) for p in packets))
        accepted = [opened(code, p, r)["result"] for p, r in zip(packets, replies)
                    if r is not None and "result" in opened(code, p, r)]
        assert len(accepted) == len(m.devices("entry")) == 1 and not m.pending
        path = m.lan.journal.path
        assert path.stat().st_mode & 0o777 == 0o600
        token = accepted[0]["token"]
        raw = path.read_bytes()
        for private in (token, code, token.split(".")[2], code.split(".")[2], "模拟手机",
                        m.store.saved["lan"]["master"], accepted[0]["device_id"], VIN):
            assert private.encode() not in raw
    asyncio.run(run())


def test_nonce_persists_across_restarts_and_submissions_remain_idempotent(fixture):
    async def run():
        m = fixture.manager
        device = await enroll(fixture)
        token = device["token"]
        params = request({"kind": "find"})
        sent = packet(token, "control/submit", params)
        responses = await asyncio.gather(*(m.lan.handle(Post(sent)) for _ in range(10)))
        assert responses.count(None) == 9
        result = opened(token, sent, next(r for r in responses if r))["result"]
        assert result["msgId"] == params["request_id"]
        assert await rpc(m, token, "control/submit", params) == result
        m = restart(m)
        assert await m.lan.handle(Post(sent)) is None
        # The original receipt contains state, so a restart can only confirm
        # status by request ID. Retrying it must never send a second command.
        await rpc(m, token, "control/submit", params, error="delivery_unknown")
        assert fixture.host.client.calls.count("pin") == 1
        assert sum(type(item) is tuple and type(item[0]) is int for item in fixture.host.client.calls) == 1
        assert await rpc(m, token, "control/status", {**BODY, "request_id": params["request_id"]}) == "confirmed"
        changed = {**params, "command": {"kind": "lock", "locked": False}}
        await rpc(m, token, "control/submit", changed, error="conflict")
        assert fixture.host.client.calls.count("pin") == 1
        for secret in (PIN, VIN, "模拟手机", device["device_id"], token):
            assert secret.encode() not in m.lan.journal.path.read_bytes()
    asyncio.run(run())


def test_clock_window_future_dated_expiry_pruning_and_rollback(fixture, monkeypatch):
    async def run():
        m = fixture.manager
        first = (await enroll(fixture))["token"]
        second = (await enroll(fixture))["token"]
        t = now_ms() + 1
        clock = [t]
        monkeypatch.setattr(lan, "now_ms", lambda: clock[0])
        assert await rpc(m, first, stamp=t - 90_000)
        nonce = secrets.token_bytes(12)
        future = packet(first, stamp=t + 90_000, nonce=nonce)
        assert await m.lan.handle(Post(future))
        assert await rpc(m, second, stamp=t, nonce=nonce)
        for delta in (-90_001, 90_001):
            assert await m.lan.handle(Post(packet(first, stamp=t + delta))) is None
        clock[0] += 180_000
        m = restart(m)
        assert await m.lan.handle(Post(future)) is None
        assert await rpc(m, first, stamp=clock[0])
        clock[0] += 1
        assert await rpc(m, first, stamp=clock[0])
        with sqlite3.connect(m.lan.journal.path) as db:
            assert not db.execute("SELECT 1 FROM receipts WHERE nonce=?", (nonce,)).fetchone()
        clock[0] = t + 90_000
        assert await restart(m).lan.handle(Post(future)) is None
    asyncio.run(run())


def test_missing_or_swapped_receipts_must_not_enable_replay(fixture):
    async def run():
        m = fixture.manager
        token = (await enroll(fixture))["token"]
        packet_one = packet(token)
        assert await m.lan.handle(Post(packet_one))
        path = m.lan.journal.path
        moved = path.with_suffix(".original")
        path.rename(moved)
        assert await restart(m).lan.handle(Post(packet_one)) is None and not path.exists()
        other = lan.ReplayJournal(path)
        await other.reserve("0" * 32, bytes(12), now_ms(), None)
        assert await restart(m).lan.handle(Post(packet_one)) is None
        path.rename(path.with_suffix(".second"))
        moved.rename(path)
        assert await restart(m).lan.handle(Post(packet_one)) is None
        assert await rpc(m, token)
    asyncio.run(run())


def test_cancelled_request_stays_claimed_and_unexpected_errors_are_opaque(fixture, monkeypatch, caplog):
    async def run():
        m = fixture.manager
        token = (await enroll(fixture))["token"]
        entered = asyncio.Event()

        async def stalled(*_):
            entered.set()
            await asyncio.Event().wait()

        sent = packet(token)
        with monkeypatch.context() as change:
            change.setattr(m.service, "handle", stalled)
            pending = asyncio.create_task(m.lan.handle(Post(sent)))
            await asyncio.wait_for(entered.wait(), 3)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert await restart(m).lan.handle(Post(sent)) is None

        async def failed(*_):
            raise RuntimeError("do-not-report " + token)

        monkeypatch.setattr(m.service, "handle", failed)
        await rpc(m, token, error="unavailable")
        assert token not in caplog.text and "do-not-report" not in caplog.text

        async def huge(*_):
            return "synthetic" * 32

        monkeypatch.setattr(m.service, "handle", huge)
        monkeypatch.setattr(lan, "MAX_REPLY", 128)
        await rpc(m, token, error="unavailable")
    asyncio.run(run())


def test_unsaved_activation_never_issues_device_and_replacement_code_is_isolated(fixture):
    async def run():
        m = fixture.manager
        code = await issue(fixture)
        m.store.writable = False
        await rpc(m, code, "pair", claim_params(), error="unavailable")
        assert not m.devices("entry") and not m.store.saved and not m.pending
        m.store.writable = True
        replacement = await issue(fixture)
        assert await m.lan.handle(Post(packet(code, "pair", claim_params()))) is None
        assert (await rpc(m, replacement, "pair", claim_params()))["device_id"]
    asyncio.run(run())


def test_model_chunks_remain_bound_to_paired_device(fixture):
    async def run():
        m, client = fixture.manager, fixture.host.client
        first, second = await enroll(fixture), await enroll(fixture)
        client.cloud["media"] = {"vin": VIN, "modelType": 3, "h5Key": "test-h5", "srcKey": "test-src",
                                  "modelParam": {"carType": "C10", "year": "2025"}}
        blobs = {"test-h5": b"PK" + b"x" * (512 * 1024), "test-src": b"PK" + b"y" * 36}
        client.fetch_asset_zip = lambda vin, key, **kwargs: blobs[key]
        token = first["token"]
        manifest = await rpc(m, token, "media/manifest", {**BODY, "purpose": "model"})
        assert manifest["data"]["packageDelivery"] == "chunks-v1"
        await rpc(m, token, "media/packages", BODY, error="unsupported")
        body = {**BODY, "delivery": "chunks-v1"}
        one = await rpc(m, token, "media/packages", body)
        tail = dict(body, offset=512 * 1024, transfer_id=one["transfer_id"])
        await rpc(m, second["token"], "media/packages", tail, error="forbidden")
        two = await rpc(m, token, "media/packages", tail)
        assert base64.b64decode(one["chunk"]) + base64.b64decode(two["chunk"]) == b"".join(blobs.values())
    asyncio.run(run())


def test_lan_device_access_never_contacts_cloud_and_tracks_admin_revocation(fixture):
    async def run():
        fixture.entry.options[ha.SCOPES_KEY] = ["control", "mileage"]
        token = (await enroll(fixture))["token"]
        args = {"vehicle_ref": REF}
        manager = fixture.manager
        assert await rpc(manager, token, "devices/access", args) == {"vehicleId": REF, "control": True}
        fixture.entry.options[ha.SCOPES_KEY] = ["mileage"]
        await manager.configure(fixture.entry, fixture.entry.options)
        assert await rpc(manager, token, "devices/access", args) == {"vehicleId": REF, "control": False}
        history = (await enroll(fixture, purpose="history"))["token"]
        await rpc(manager, history, "devices/access", args, error="forbidden")
        assert not fixture.host.client.calls
    asyncio.run(run())


def test_bluetooth_query_grant_remains_read_only_over_lan(fixture):
    async def run():
        fixture.host.vehicle.car_type = "C10"
        fixture.entry.options[ha.SCOPES_KEY] = ["control", "bluetooth"]
        device = await enroll(fixture)
        token = device["token"]
        args = {"vehicle_ref": REF}
        assert (await rpc(fixture.manager, token))["bluetooth_enrollment"] == "unsupported"
        status = await rpc(fixture.manager, token, "bluetooth/status", args)
        assert status == {"enrollment": "unsupported", "continuation": "unsupported",
                          "door_access": "allowed", "reason": "pairing_scope_required"}
        for purpose in ("enroll", "continue"):
            await rpc(fixture.manager, token, "bluetooth/authorize",
                      {**args, "purpose": purpose, "request_id": str(uuid4()), "grant_id": str(uuid4())},
                      error="unsupported")
        assert set(fixture.host.client.calls) <= {"grants"}

    asyncio.run(run())
