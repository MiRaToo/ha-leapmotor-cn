"""Offline handling of partial session replies, operation verification and HA renewal."""
import ast
from copy import deepcopy
from dataclasses import asdict
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

import api_client as api


@pytest.fixture
def client(monkeypatch):
    session = api.Session(token="old-account", refresh_token="old-refresh", account_id="old-id",
                          user_id="old-user", phone="old-phone", account_token_expires_at=123,
                          car_token="old-car", car_refresh_token="old-car-refresh",
                          sign_param={"r2": "old-2", "r3": "old-3"}, encrypt_param={"old": True},
                          hkdf_key_hex="aa" * 32, operate_pwd="synthetic-pin")
    instance = api.LeapmotorClient(session)
    monkeypatch.setattr(api, "rsa_encrypt_b64url", lambda _: "synthetic")
    monkeypatch.setattr(instance, "_http", lambda *_a, **_kw: pytest.fail("unexpected HTTP request"))
    monkeypatch.setattr(instance, "_encrypted_pwd", lambda: "synthetic")
    return instance


@pytest.mark.parametrize("method", ["car_login", "refresh_car_token"])
@pytest.mark.parametrize("params", [None, {}, "invalid", {"r2": "new"}, {"r2": "", "r3": "new"}])
def test_missing_exchange_material_never_reuses_previous_session(client, monkeypatch, method, params):
    before = deepcopy(asdict(client.session))
    data = {"accessToken": "wrong-generation", "accountId": "different", "refreshToken": "changed"}
    if params is not None:
        data["signParam"] = params
    monkeypatch.setattr(client, "_exchange_once", lambda *_a, **_kw: {"code": 0, "data": data})
    monkeypatch.setattr(api, "derive_hkdf_key", lambda *_: pytest.fail("incomplete exchange reached derivation"))
    reply = getattr(client, method)()
    assert reply["code"] == -1 and "wrong-generation" not in str(reply)
    assert asdict(client.session) == before


@pytest.mark.parametrize("method", ["car_login", "refresh_car_token"])
def test_exchange_commit_follows_complete_success(client, monkeypatch, method):
    session = client.session
    before = deepcopy(asdict(session))
    fresh = {"accessToken": "fresh-car", "refreshToken": "fresh-refresh", "accountId": "fresh-user",
             "signParam": {"r2": "fresh-2", "r3": "fresh-3"}, "encryptParam": {"new": True}}
    for response in ({"code": 401, "data": fresh}, {"code": 1023, "data": fresh},
                     {"code": 0, "data": {**fresh, "success": False}},
                     {"code": 0, "result": 401, "data": fresh},
                     {"code": 0, "_status": 403, "data": fresh}, {"code": False, "data": fresh}):
        monkeypatch.setattr(client, "_exchange_once", lambda *_a, **_kw: response)
        result = getattr(client, method)()
        if response["code"] in (401, 1023):
            assert result["code"] == response["code"]
        assert not api.explicit_success(result) and asdict(session) == before

    response = {"code": 0, "data": fresh}
    monkeypatch.setattr(client, "_exchange_once", lambda *_a, **_kw: response)

    def failed(token, params):
        assert token == fresh["accessToken"] and params == fresh["signParam"]
        assert asdict(session) == before
        raise ValueError("private exception detail")

    monkeypatch.setattr(api, "derive_hkdf_key", failed)
    assert getattr(client, method)()["code"] == -1 and asdict(session) == before
    monkeypatch.setattr(api, "derive_hkdf_key", lambda *_: "ab")
    assert getattr(client, method)()["code"] == -1 and asdict(session) == before
    monkeypatch.setattr(api, "derive_hkdf_key", lambda *_: "bb" * 32)
    assert api.car_exchange_succeeded(getattr(client, method)(), session)
    assert client.session is session and session.hkdf_key_hex == "bb" * 32
    assert session.car_refresh_token == "fresh-refresh" and session.encrypt_param == {"new": True}
    assert session.account_id == "old-id" and session.user_id == "fresh-user"
    fresh["signParam"].clear()
    assert session.sign_param == {"r2": "fresh-2", "r3": "fresh-3"}


@pytest.mark.parametrize("status", [{"code": 100116}, {"code": 1023}, {"code": False}, {"code": None}, {},
                                    {"code": float("inf")}, {"code": 200, "result": 401},
                                    {"code": 200, "_status": 403}, {"code": 200, "success": False}])
def test_login_and_refresh_rejections_do_not_write_credentials(client, monkeypatch, status):
    original = deepcopy(asdict(client.session))
    credentials = {"token": "new-account", "refreshToken": "new-refresh", "accountId": "new-id",
                   "tokenExpired": 600}
    for data in (credentials, {"appLoginVO": credentials}):
        monkeypatch.setattr(client, "_http", lambda *_a, **_kw: {**status, "data": data})
        login = client.login("new-phone", "synthetic-code")
        assert not api.explicit_success(login)
        if status.get("code") in (100116, 1023):
            assert login["code"] == status["code"]
        assert not api.explicit_success(client.refresh_account_token())
        assert asdict(client.session) == original


def test_nested_negative_login_cannot_be_overridden_by_complete_credentials(client, monkeypatch):
    original = deepcopy(asdict(client.session))
    credentials = {"token": "new-account", "refreshToken": "new-refresh", "accountId": "new-id"}
    for data in ({"success": False, "appLoginVO": credentials}, {"success": False, **credentials}):
        monkeypatch.setattr(client, "_http", lambda *_a, **_kw: {"code": 200, "data": data})
        assert client.login("synthetic", "synthetic")["code"] == -1
        assert client.refresh_account_token()["code"] == -1
        assert asdict(client.session) == original


@pytest.mark.parametrize("wrapper", ["appLoginVO", "appOneLoginVO", "appOtherLoginVO", None])
def test_login_requires_complete_account_response(client, monkeypatch, wrapper):
    before = deepcopy(asdict(client.session))
    values = {"refreshToken": "new-refresh", "accountId": "new-id"}
    response = {"code": 200, "data": {wrapper: values} if wrapper else values}
    monkeypatch.setattr(client, "_http", lambda *_a, **_kw: response)
    assert client.login("different", "synthetic")["code"] == -1
    assert asdict(client.session) == before
    values["token"] = "new-account"
    assert client.login("different", "synthetic")["code"] == 200
    assert client.session.phone == "different" and client.session.token == "new-account"
    assert client.session.refresh_token == "new-refresh" and client.session.account_id == "new-id"


@pytest.mark.parametrize("reply", [None, [], {}, {"code": None}, {"result": 0}, {"code": "0"},
                                   {"code": False}, {"code": 0.0}, {"code": 200}, {"code": 4},
                                   {"code": 0, "_status": 500}, {"code": 0, "_raw": "malformed"},
                                   {"code": 0, "data": False}, {"code": 0, "result": False},
                                   {"code": 0, "data": {"verified": False}}])
def test_ambiguous_pin_replies_never_reach_control(client, monkeypatch, reply):
    monkeypatch.setattr(client, "car_call", lambda *_a, **_kw: pytest.fail("unexpected command"))
    monkeypatch.setattr(client, "verify_operate_pwd", lambda *_: reply)
    for hook in (None, lambda _reply: None, lambda copy: copy.update(code=0)):
        for result in (client.remote_control("synthetic", 120, {}, before_send=hook),
                       client.healthy_charging("synthetic", before_send=hook)):
            assert api.command_failed(result)
            if reply == {"code": 4}:
                assert result == reply


@pytest.mark.parametrize("reply,code", [
    ({"result": 0}, -1), ({"code": 0, "result": 4}, 4), ({"result": 70}, 70),
    ({"code": 49}, 49), ({"code": 0, "data": {"verified": False}}, -1),
])
def test_verification_preserves_explicit_errors_across_both_callers(client, monkeypatch, reply, code):
    def rejection(path, *args, **kwargs):
        assert path == api.EP_VERIFY_OPER_PWD
        return reply

    monkeypatch.setattr(client, "car_call", rejection)
    for result in (client.verify_operate_pwd("synthetic"), client.remote_control("synthetic", 120),
                   client.healthy_charging("synthetic")):
        assert result["code"] == code
        if "data" in reply:
            assert result["data"] is False


def test_only_explicit_pin_success_allows_simulated_send(client, monkeypatch):
    calls = []

    def mock(path, *args, **kwargs):
        calls.append(path)
        return {"code": 0}

    monkeypatch.setattr(client, "car_call", mock)
    assert client.remote_control("synthetic", 120, {}) == {"code": 0}
    assert client.healthy_charging("synthetic") == {"code": 0}
    assert calls == [api.EP_VERIFY_OPER_PWD, api.EP_REMOTE_CTL, api.EP_VERIFY_OPER_PWD, api.EP_HEALTHY_CHARGE]


def coordinator(client):
    """Exercise both real worker methods without importing the HA runtime."""
    path = Path(__file__).resolve().parents[1] / "custom_components/leapmotor/coordinator.py"
    cls = next(node for node in ast.parse(path.read_text()).body
               if isinstance(node, ast.ClassDef) and node.name == "LeapmotorCoordinator")
    names = {"_renew_if_needed", "_account_refresh_if_needed"}
    methods = [node for node in cls.body if getattr(node, "name", None) in names]
    scope = {**vars(api), "ConfigEntryAuthFailed": PermissionError, "UpdateFailed": RuntimeError,
             "log": logging.getLogger(__name__), "token_expiry": lambda _token: 0,
             "ACCOUNT_RENEW_SKEW_SECONDS": 600}
    exec(compile(ast.Module(body=methods, type_ignores=[]), str(path), "exec"), scope)
    host = SimpleNamespace(client=client, session=client.session, state="previous", _last_renew=0)
    for name in names:
        setattr(host, name, scope[name].__get__(host))
    return host


def test_ha_worker_rejects_stale_credentials_and_respects_explicit_errors(client, monkeypatch):
    host = coordinator(client)
    monkeypatch.setattr(client, "refresh_account_token", lambda: {"code": 200, "data": {}})
    assert not host._account_refresh_if_needed(force=True)
    for response, error in (({"code": 0, "data": {"accessToken": "secret-placeholder"}}, RuntimeError),
                            ({"code": 401}, PermissionError), ({"code": 1023}, RuntimeError)):
        monkeypatch.setattr(client, "car_login", lambda: response)
        with pytest.raises(error) as exc:
            host._renew_if_needed(force=True)
        assert "secret-placeholder" not in str(exc.value) and host.state == "previous"
    monkeypatch.setattr(client, "car_login", lambda: {"code": 0, "data": {
        "accessToken": client.session.car_token, "signParam": client.session.sign_param}})
    assert host._renew_if_needed(force=True) and host.state is None
