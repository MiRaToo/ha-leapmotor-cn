"""Exercise the HA coordinator and auth context with a fake clock and no network."""
import asyncio
import importlib.util
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from server.leap import account_runtime, api
from server.leap.app_models import AppError, Binding
from server.leap.app_service import AppService


BLOCK = {"_status": 405, "_raw": "<html>aliyun_waf</html>"}
GOOD = {"code": 0, "data": {"signalMap": {"1204": 62}}}


class Base:
    @classmethod
    def __class_getitem__(cls, _):
        return cls

    def __init__(self, hass, logger, *, name, update_interval):
        self.hass = hass
        self.update_interval = update_interval
        self.data = None


@pytest.fixture
def runtime(monkeypatch):
    for module, symbols in {
        "config_entries": dict(ConfigEntry=object),
        "core": dict(HomeAssistant=object),
        "exceptions": dict(ConfigEntryAuthFailed=PermissionError, HomeAssistantError=Exception),
        "helpers.update_coordinator": dict(DataUpdateCoordinator=Base, UpdateFailed=RuntimeError),
    }.items():
        monkeypatch.setitem(sys.modules, "homeassistant." + module, SimpleNamespace(**symbols))
    spec = importlib.util.find_spec("server.leap.coordinator")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    clock = SimpleNamespace(now=int(time.time()) + 60)
    module.time = SimpleNamespace(time=lambda: clock.now, monotonic=time.monotonic)
    renew = AsyncMock(return_value=False)
    monkeypatch.setattr(account_runtime, "async_renew", renew)

    async def execute(fn, *args):
        return fn(*args)

    hass = SimpleNamespace(data={}, async_add_executor_job=execute)

    def create(model="C10", phone="10001"):
        data = dict(phone=phone, device_id="test", vin="VIN-" + model, car_type=model,
                    car_token="test", hkdf_key_hex="ab" * 32)
        entry = SimpleNamespace(entry_id=model, data=data, options={}, async_on_unload=lambda _: None)
        coord = module.LeapmotorCoordinator(hass, entry, ZoneInfo("Asia/Shanghai"))
        coord.client._http = Mock(return_value=BLOCK)
        coord.vehicle = SimpleNamespace(car_type=model)
        coord.state = api.parse_car_state(GOOD)
        coord.app_received_at = 123
        coord._notices_cleared = True
        return coord

    return create, clock, renew


@pytest.mark.parametrize("model", ["C10", "T03", "S01"])
def test_block_pauses_only_account_and_one_success_resumes_sampling(runtime, model):
    create, clock, renew = runtime
    car = create(model)
    sibling = create("C11")
    unrelated = create("B10", phone="10002")
    original = car.state
    report = asyncio.run(car._async_update_data())
    assert "无需重新登录" in report["car_state_problem"]
    assert report["state"] is original and car.app_received_at == 123
    assert car.client._http.call_count == renew.await_count == 1
    assert car.update_interval.total_seconds() == 900
    assert unrelated._waf_blocked_until == 0
    clock.now += 300
    for peer in (car, sibling, create("C16")):
        asyncio.run(peer._async_update_data())
        assert peer._rate_limited_until == 0
        assert peer.update_interval.total_seconds() == 600
        assert peer.client._http.call_count == int(peer is car)
    assert renew.await_count == 1
    clock.now += 600
    car.light_first_refresh = True
    car.client._http.return_value = GOOD
    report = asyncio.run(car._async_update_data())
    assert report["car_state_problem"] == ""
    assert report["state"] is not original and car.app_received_at == clock.now * 1000
    assert car.client._http.call_count == 2
    assert car.update_interval.total_seconds() == 60


def test_vehicle_list_block_does_not_trigger_renew_retry_or_reauth(runtime):
    create, _, renew = runtime
    car = create()
    car.vehicle = None
    car.client.global_call = Mock(return_value=BLOCK)
    report = asyncio.run(car._async_update_data())
    assert report["session_problem"] == "" and "限制访问" in report["car_state_problem"]
    assert car.client.global_call.call_count == renew.await_count == 1
    assert not car.client._http.called


def test_live_grants_block_pauses_collector_instead_of_reusing_permissions(runtime):
    create, _, renew = runtime
    car = create()
    car.client.global_call = Mock(return_value=BLOCK)
    with pytest.raises(AppError) as error:
        asyncio.run(car.async_app_vehicles())
    assert error.value.code == "rate_limited"
    with pytest.raises(AppError) as error:
        asyncio.run(create("C11").async_app_vehicles())
    assert error.value.code == "rate_limited"
    asyncio.run(car._async_update_data())
    assert car.client.global_call.call_count == renew.await_count == 1
    assert not car.client._http.called


def test_business_limit_keeps_slow_polling(runtime):
    create, _, _ = runtime
    car = create()
    car.light_first_refresh = True
    car.client._http.return_value = {"code": 1023}
    asyncio.run(car._async_update_data())
    assert car.update_interval.total_seconds() == 120
    assert car._waf_blocked_until == 0


def test_compatibility_lookup_block_also_stops_optional_requests(runtime):
    create, _, _ = runtime
    car = create("T03")
    car.client._http.return_value = {"code": 100}
    car.client.global_call = Mock(return_value=BLOCK)
    report = asyncio.run(car._async_update_data())
    assert "限制访问" in report["car_state_problem"]
    assert car.client.global_call.call_count == 1
    assert car.client._http.call_count == 2 and car.update_interval.total_seconds() == 900


def test_cooldown_resets_only_after_another_confirmed_block(runtime):
    create, clock, _ = runtime
    car = create()
    asyncio.run(car._async_update_data())
    clock.now += 900
    asyncio.run(car._async_update_data())
    assert car.client._http.call_count == 2
    assert car._waf_blocked_until == clock.now + 900
    assert car.app_received_at == 123


def test_signal_block_allows_authorized_history_and_honors_fresh_revocation(runtime, tmp_path):
    create, _, _ = runtime
    car = create()
    asyncio.run(car._async_update_data())
    assert car._rate_limited_until == 0 and car._waf_blocked_until > time.time()
    grant = {"vin": car.vin, "carType": "C10", "moduleRights": "400", "expireTime": 0}
    response = {"code": 0, "data": {"sharedcars": [grant]}}
    car.client.global_call = Mock(return_value=response)
    car.vehicle = api._extract_vehicles(response)[0]
    car.trips = SimpleNamespace(vin=car.vin, active=None, list_trips=Mock(return_value=[{"id": "trip1"}]))
    binding = Binding("first", "device", frozenset({"state", "mileage"}), car, history_only=True)
    service = AppService("test", tmp_path / "unused.sqlite", AsyncMock(return_value=[binding]))

    def history():
        return asyncio.run(service.handle("history/trips/list", {"vehicle_ref": "first", "vin": car.vin}, "test"))

    assert history()["trips"][0]["id"] == "trip1"
    grant["moduleRights"] = "300"
    with pytest.raises(AppError) as error:
        history()
    assert error.value.code == "forbidden"
    assert car.trips.list_trips.call_count == 1
    assert car.client.global_call.call_count == 2 and car.client._http.call_count == 1
