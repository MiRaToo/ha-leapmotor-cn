"""Exercise the non-demo account manager with an injected provider. Never contact the cloud."""
import asyncio
import secrets
import time
from urllib.error import HTTPError, URLError

import pytest

from server.account import Account, _expires
from server.leap.app_models import AppError
from server.storage import Config, Database


@pytest.fixture
def database(tmp_path):
    cfg = Config(tmp_path, secrets.token_bytes(32), secrets.token_urlsafe(32))
    db = Database(cfg)
    try:
        yield db
    finally:
        db.close()


class Provider:
    def __init__(self):
        self.events = []
        self.name = "owner-1"
        self.list_result = {"code": 0, "data": {"sharedcars": [{"vin": "TEST0000000000001", "carId": "c1"}]}}
        self.renew_code = 200
        self.exchange_code = 0
        self.exchange_params = True
        self.sms_code = 200
        self.login_code = 200

    def __call__(self, session):
        provider = self

        class Client:
            def request_sms_code(self, phone):
                provider.events.append("sms")
                return {"code": provider.sms_code}

            def login(self, phone, code):
                provider.events.append("login")
                assert phone == session.phone
                session.account_id = provider.name
                session.account_token_expires_at = int(time.time()) + 3600
                session.token = "initial-account-token"
                session.refresh_token = "refresh-1"
                session.operate_pwd = "never-store"
                session.car_vin = "never-store"
                session.car_type = "never-store"
                session.device_id = "fixture-device"
                return {"code": provider.login_code}

            def car_login(self):
                provider.events.append("exchange")
                session.car_token = "car-" + str(provider.events.count("exchange"))
                session.hkdf_key_hex = "aa" * 32
                data = {"accessToken": session.car_token}
                if provider.exchange_params:
                    session.sign_param = {"r2": "synthetic", "r3": "bound"}
                    data["signParam"] = dict(session.sign_param)
                return {"code": provider.exchange_code, "data": data}

            def refresh_account_token(self):
                provider.events.append("renew")
                session.account_id = provider.name
                session.account_token_expires_at = int(time.time()) + 3600
                session.refresh_token = "refresh-2"
                session.token = "renewed-account-token"
                return {"code": provider.renew_code, "data": {"token": session.token}}

            def global_call(self, method):
                provider.events.append("vehicles")
                if isinstance(provider.list_result, Exception):
                    raise provider.list_result
                return provider.list_result
        result = Client()
        result.session = session
        return result


async def sign_in(db, provider):
    account = Account(db, provider)
    await account.sms("10000000000")
    vehicles = await account.login("123456")
    assert len(vehicles) == 1 and vehicles[0].source == "shared"
    return account


def test_one_login_survives_restart_and_concurrent_refresh(database):
    async def run():
        provider = Provider()
        account = await sign_in(database, provider)
        assert provider.events == ["sms", "login", "exchange", "vehicles"]
        original = database.read("account")
        assert original["operate_pwd"] == original["car_type"] == original["car_vin"] == ""
        again = Account(database, provider)
        assert again.client.session.device_id == account.client.session.device_id
        grant = await again.vehicles()
        client = again.for_vehicle(grant[0])
        client.session.operate_pwd = "not-shared"
        assert again.client.session.operate_pwd == ""
        rejected = again.client.session.car_token
        await asyncio.gather(*(again.vehicles(rejected) for _ in range(8)))
        assert provider.events.count("sms") == provider.events.count("login") == provider.events.count("renew") == 1
        assert provider.events.count("exchange") == 2
        assert database.read("account")["refresh_token"] == "refresh-2"
        assert again.client.session.car_token != rejected
        assert again.client.session.device_id == "fixture-device"
    asyncio.run(run())


def test_renewal_fails_closed_if_owner_changes(database):
    async def run():
        provider = Provider()
        account = await sign_in(database, provider)
        provider.name = "different-owner"
        with pytest.raises(AppError, match="upstream_auth"):
            await account.vehicles(account.client.session.car_token)
        assert database.read("account")["account_id"] == "owner-1"
        assert database.read("reauth")
        old = list(provider.events)
        with pytest.raises(AppError, match="upstream_auth"):
            await Account(database, provider).vehicles()
        assert provider.events == old
    asyncio.run(run())


def test_rate_limit_survives_restart_without_retry(database):
    async def run():
        provider = Provider()
        provider.sms_code = 1023
        with pytest.raises(AppError, match="rate_limited"):
            await Account(database, provider).sms("10000000000")
        assert database.read("cooldown") > time.time() + 800
        with pytest.raises(AppError, match="rate_limited"):
            await Account(database, provider).sms("10000000000")
        assert provider.events == ["sms"]
    asyncio.run(run())


def test_ticket_lifetime_and_phone_binding(database):
    async def run():
        provider = Provider()
        account = Account(database, provider)
        await account.sms("10000000000")
        restarted = Account(database, provider)
        with pytest.raises(AppError, match="expired"):
            await restarted.login("123456")
        with pytest.raises(AppError, match="rate_limited"):
            await restarted.sms("10000000000")
        await account.login("123456")
        with pytest.raises(AppError, match="expired"):
            await account.login("123456")
        await account.logout()
        assert not database.read("account")
        database.write({"last_sms": 0})
        with pytest.raises(AppError, match="conflict"):
            await Account(database, provider).sms("10000000001")
        assert provider.events.count("sms") == 1
    asyncio.run(run())


@pytest.mark.parametrize("code,error", [(100116, "upstream_auth"), (1023, "rate_limited"), (None, "unavailable")])
def test_failed_login_never_publishes_mutated_candidate(database, code, error):
    async def run():
        provider = Provider()
        provider.login_code = code
        account = Account(database, provider)
        await account.sms("10000000000")
        with pytest.raises(AppError, match="^" + error + "$"):
            await account.login("123456")
        assert provider.events == ["sms", "login"]
        assert not database.read("account") and not database.read("account_scope")
        assert account.client is None and Account(database, provider).client is None
    asyncio.run(run())


def test_partial_refresh_persists_rotated_refresh_token(database):
    async def run():
        provider = Provider()
        account = await sign_in(database, provider)
        provider.exchange_code = 401
        with pytest.raises(AppError, match="upstream_auth"):
            await account.vehicles(account.client.session.car_token)
        assert database.read("account")["refresh_token"] == "refresh-2"
        assert database.read("reauth")
        assert provider.events.count("exchange") == 2
    asyncio.run(run())


def test_incomplete_exchange_cannot_publish_new_car_token_under_old_parameters(database):
    async def run():
        provider = Provider()
        provider.exchange_params = False
        with pytest.raises(AppError, match="^unavailable$"):
            await sign_in(database, provider)
        assert not database.read("account") and "vehicles" not in provider.events
        database.write({"last_sms": 0})
        provider.exchange_params = True
        account = await sign_in(database, provider)
        original = database.read("account")
        provider.exchange_params = False
        with pytest.raises(AppError, match="^unavailable$"):
            await account.vehicles(account.client.session.car_token)
        current = database.read("account")
        assert current["refresh_token"] == "refresh-2" and not database.read("reauth")
        for field in ("car_token", "sign_param", "hkdf_key_hex"):
            assert current[field] == original[field] == getattr(account.client.session, field)
    asyncio.run(run())


@pytest.mark.parametrize("status, expected", [(401, "upstream_auth"), (429, "rate_limited"), (503, "unavailable")])
def test_http_error_overrides_successful_business_code(database, status, expected):
    with pytest.raises(AppError, match="^" + expected + "$"):
        Account(database, Provider())._check({"code": 0, "_status": status})


@pytest.mark.parametrize("response,expected", [
    ({"_status": 408}, "upstream_unavailable"),
    ({"_status": 500, "_raw": "private error"}, "upstream_unavailable"),
    ({"code": 0, "_status": 503, "data": {"bindcars": []}}, "upstream_unavailable"),
    ({"code": -1, "message": "private error"}, "upstream_unavailable"),
    (TimeoutError("private timeout"), "upstream_unavailable"),
    (ConnectionResetError("private connection"), "upstream_unavailable"),
    (URLError("private URL error"), "upstream_unavailable"),
    (HTTPError("https://example.invalid", 502, "private error", {}, None), "upstream_unavailable"),
    (HTTPError("https://example.invalid", 403, "private error", {}, None), "forbidden"),
    ({"_status": 503, "code": 40}, "forbidden"),
    ({"_status": 429, "code": -1}, "rate_limited"),
    ({"_status": 500, "code": 1023}, "rate_limited"),
    ({"_status": 500, "code": 401}, "upstream_auth"),
    ({"_status": 401, "code": -1}, "upstream_auth"),
    ({"code": 500}, "unavailable"),
    ({"code": -1, "_status": 400}, "unavailable"),
    ({"_raw": "invalid"}, "unavailable"),
    ({"code": 0, "data": {"sharedcars": [False]}}, "unavailable"),
])
def test_only_list_transport_errors_report_upstream_unavailable(database, response, expected):
    async def run():
        provider = Provider()
        account = await sign_in(database, provider)
        provider.list_result = response
        with pytest.raises(AppError, match="^" + expected + "$"):
            await account.vehicles()
        assert bool(database.read("reauth")) == (expected == "upstream_auth")
        assert account.blocked == (expected == "rate_limited")
        assert provider.events.count("renew") == int(expected == "upstream_auth")
        assert provider.events.count("vehicles") == 2 + int(expected == "upstream_auth")
    asyncio.run(run())


@pytest.mark.parametrize("data", [None, {}, {"cars": []}, {"sharedcars": 0}, {"bindcars": [None]},
                                  {"sharedcars": None}, {"bindcars": None, "sharedcars": None}])
def test_malformed_response_does_not_look_like_vehicle_removal(database, data):
    async def run():
        provider = Provider()
        account = await sign_in(database, provider)
        provider.list_result = {"code": 0, "data": data}
        with pytest.raises(AppError, match="^unavailable$"):
            await account.vehicles()
        assert not database.read("reauth")
    asyncio.run(run())


@pytest.mark.parametrize("value", ["", "not-a-token", "a.b.c", "a.e30.c"])
def test_malformed_expiry_is_only_a_hint(value):
    assert _expires(value) == 0
