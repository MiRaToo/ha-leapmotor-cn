"""验证码超时后「重新发送验证码」的配置流程回归测试。

背景: HA 的配置表单只有一个提交按钮, 而且会在前端拦下空的必填字段
(`ui.panel.config.integrations.config_flow.not_all_required_fields`) —— 旧的
「必填验证码 + 重新发送勾选框」在验证码超时后根本提交不出去, 请求到不了后端。

所以这里钉住三件事:
  1. `sms_code` 必须是**可选**字段(空表单能过 schema);
  2. 留空提交 / 服务端说过期(100116) → 进入**单独的重发菜单**(按钮);
  3. 重发成功后回到验证码表单, 失败按错误类型回到表单显示错误。
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
import importlib
import json
import re
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG = "_leapmotor_config_flow_test"
RESEND_MENU = {"resend", "code"}


# ── 替身: CI 只装 pytest, 这里补上 config_flow 需要的 HA / voluptuous 表面 ──
class _ConfigFlow:
    domain = None

    def __init_subclass__(cls, domain=None, **kwargs):
        super().__init_subclass__(**kwargs)
        if domain is not None:
            cls.domain = domain

    def __init__(self):
        self.hass = None
        self.context = {}
        self.flow_id = "test-flow"
        self.handler = "leapmotor"
        self.source = "user"

    def async_show_form(self, *, step_id, data_schema=None, errors=None,
                        description_placeholders=None, last_step=None, preview=None):
        return {"type": "form", "step_id": step_id, "data_schema": data_schema,
                "errors": errors or {},
                "description_placeholders": description_placeholders or {}}

    def async_show_menu(self, *, step_id, menu_options, description_placeholders=None):
        return {"type": "menu", "step_id": step_id, "menu_options": list(menu_options),
                "description_placeholders": description_placeholders or {}}

    def async_abort(self, **kwargs):
        return {"type": "abort", **kwargs}

    def async_create_entry(self, **kwargs):
        return {"type": "create_entry", **kwargs}


def _install_voluptuous() -> types.ModuleType:
    """有真 voluptuous 就用真的, 没有就装一个最小的替身(只覆盖用到的三种对象)。"""
    try:
        return importlib.import_module("voluptuous")
    except ImportError:
        pass

    vol = types.ModuleType("voluptuous")

    class _Marker:
        def __init__(self, schema, default=...):
            self.schema = schema
            self.default = default

    class Optional(_Marker):
        pass

    class Required(_Marker):
        pass

    class Schema:
        def __init__(self, schema):
            self.schema = dict(schema)

        def __call__(self, data):
            out = {}
            for marker, _validator in self.schema.items():
                name = marker.schema if isinstance(marker, _Marker) else marker
                if name in data and data[name] != "":
                    out[name] = data[name]
                elif isinstance(marker, Required):
                    raise ValueError(f"required key not provided: {name}")
                elif getattr(marker, "default", ...) is not ...:
                    out[name] = marker.default
            return out

    vol.Optional, vol.Required, vol.Schema = Optional, Required, Schema
    sys.modules["voluptuous"] = vol
    return vol


def _install_homeassistant() -> None:
    class _Selector:
        def __init__(self, *args, **kwargs):
            pass

        def __call__(self, value):
            return value

    class _Mode:
        DROPDOWN = "dropdown"
        BOX = "box"
        PASSWORD = "password"

    selector = types.ModuleType("homeassistant.helpers.selector")
    selector.__getattr__ = lambda _name: _Selector
    selector.SelectSelectorMode = _Mode
    selector.NumberSelectorMode = _Mode
    selector.TextSelectorType = _Mode

    config_entries = types.ModuleType("homeassistant.config_entries")
    config_entries.ConfigFlow = _ConfigFlow
    config_entries.OptionsFlow = _Selector
    config_entries.ConfigEntry = object
    config_entries.ConfigFlowResult = dict

    core = types.ModuleType("homeassistant.core")
    core.HomeAssistant = object

    helpers = types.ModuleType("homeassistant.helpers")
    helpers.selector = selector
    homeassistant = types.ModuleType("homeassistant")
    homeassistant.config_entries = config_entries
    homeassistant.core = core
    homeassistant.helpers = helpers

    for name, module in {
        "homeassistant": homeassistant,
        "homeassistant.config_entries": config_entries,
        "homeassistant.core": core,
        "homeassistant.helpers": helpers,
        "homeassistant.helpers.selector": selector,
    }.items():
        sys.modules[name] = module


class FakeHass:
    def __init__(self):
        self.data = {}
        self.config_entries = SimpleNamespace(
            async_entries=lambda _domain: [],
            async_update_entry=lambda *_args, **_kwargs: None,
        )

    async def async_add_executor_job(self, func, *args):
        return func(*args)


class FakeClient:
    """只实现配置流程用到的方法; 响应由各测试改类属性。"""

    sms_response = {"code": 200}
    login_response = {"code": 200}
    car_login_response = {"code": 200}

    def __init__(self, session):
        self.session = session
        self.sms_calls = 0

    def request_sms_code(self, _phone):
        self.sms_calls += 1
        return dict(FakeClient.sms_response)

    def login(self, _phone, _code):
        response = dict(FakeClient.login_response)
        if response.get("code") == 200:
            self.session.account_id = "synthetic-account"
            self.session.token = "account-token"
            self.session.refresh_token = "refresh-token"
        return response

    def car_login(self):
        self.session.car_token = "car-token"
        self.session.sign_param = {"r2": "r2", "r3": "r3"}
        self.session.hkdf_key_hex = "00" * 32  # 跳过真实密钥派生
        return dict(FakeClient.car_login_response)

    def get_vehicle_list(self):
        return []


@pytest.fixture(scope="module")
def flow():
    saved = dict(sys.modules)
    vol = _install_voluptuous()
    _install_homeassistant()
    package = types.ModuleType(PKG)
    package.__path__ = [str(ROOT / "custom_components" / "leapmotor")]
    sys.modules[PKG] = package
    try:
        module = importlib.import_module(f"{PKG}.config_flow")
        yield SimpleNamespace(mod=module, vol=vol)
    finally:
        for name in [name for name in sys.modules if name not in saved]:
            del sys.modules[name]
        sys.modules.update(saved)


@pytest.fixture
def client(flow, monkeypatch):
    monkeypatch.setattr(flow.mod, "LeapmotorClient", FakeClient)
    FakeClient.sms_response = {"code": 200}
    FakeClient.login_response = {"code": 200}
    FakeClient.car_login_response = {"code": 0, "data": {
        "accessToken": "car-token", "signParam": {"r2": "r2", "r3": "r3"}}}
    return FakeClient


def _run(coro):
    return asyncio.run(coro)


def _flow(flow) -> object:
    instance = flow.mod.LeapmotorConfigFlow()
    instance.hass = FakeHass()
    instance._phone = "+8613800000000"
    instance._session = {"device_id": "device-1"}
    return instance


def _fields(schema) -> dict:
    return {getattr(key, "schema", key): key for key in schema.schema}


# ── 表单本身: 验证码可选, 旧勾选框已移除 ──
def test_sms_code_is_optional_so_empty_form_can_submit(flow, client):
    result = _run(_flow(flow).async_step_code())

    assert result["type"] == "form"
    assert result["step_id"] == "code"
    fields = _fields(result["data_schema"])
    assert set(fields) == {"sms_code"}
    assert isinstance(fields["sms_code"], flow.vol.Optional), "必填会把重发堵在前端校验里"
    # 前端对空字段只发非空值, 空 dict 必须能通过 schema
    assert result["data_schema"]({}) == {}
    assert result["data_schema"]({"sms_code": "123456"}) == {"sms_code": "123456"}


# ── 超时/留空 → 单独的重发菜单 ──
@pytest.mark.parametrize("user_input", [{}, {"sms_code": ""}, {"sms_code": "   "}])
def test_submitting_without_code_opens_resend_menu(flow, client, user_input):
    result = _run(_flow(flow).async_step_code(user_input))

    assert result["type"] == "menu"
    assert result["step_id"] == "code_resend"
    assert set(result["menu_options"]) == RESEND_MENU


def test_expired_code_opens_resend_menu(flow, client):
    client.login_response = {"code": 100116}
    result = _run(_flow(flow).async_step_code({"sms_code": "123456"}))

    assert result["type"] == "menu"
    assert result["step_id"] == "code_resend"


def test_wrong_code_stays_on_form_with_error(flow, client):
    client.login_response = {"code": 100115}
    result = _run(_flow(flow).async_step_code({"sms_code": "123456"}))

    assert result["type"] == "form"
    assert result["step_id"] == "code"
    assert result["errors"] == {"base": "invalid_auth"}


@pytest.mark.parametrize("response,error", [
    ({"code": 0, "data": {"accessToken": "car-token"}}, "car_login_failed"),
    ({"code": 401}, "invalid_auth"), ({"code": 1023}, "risk_cooldown"),
    ({"code": 0, "_status": 429}, "risk_cooldown"),
])
def test_exchange_must_succeed_even_if_client_retained_credentials(flow, client, response, error, caplog):
    client.car_login_response = {**response, "message": "private-placeholder"}
    instance = _flow(flow)
    result = _run(instance.async_step_code({"sms_code": "123456"}))
    assert result["errors"] == {"base": error}
    assert not instance._vehicles and "private-placeholder" not in caplog.text


def test_failed_http_login_does_not_proceed_to_vehicle_exchange(flow, client, monkeypatch):
    client.login_response = {"code": 200, "_status": 503}
    monkeypatch.setattr(client, "car_login", lambda _self: pytest.fail("unexpected exchange"))
    assert _run(_flow(flow).async_step_code({"sms_code": "123456"}))["errors"] == {"base": "invalid_auth"}


@pytest.mark.parametrize("response,error", [
    ({"code": 200, "_status": 503}, "sms_failed"),
    ({"code": 200, "_status": 429}, "risk_cooldown"),
    ({"code": 200, "data": False}, "sms_failed"),
    ({"code": 36}, "sms_too_often"),
])
def test_every_sms_entry_rejects_http_or_business_failures(flow, client, response, error, caplog):
    client.sms_response = {**response, "message": "private-placeholder"}
    instance = _flow(flow)
    entry = SimpleNamespace(data={"phone": "synthetic", "device_id": "synthetic"})
    instance._get_reauth_entry = lambda: entry
    assert _run(instance.async_step_user(entry.data))["errors"] == {"base": error}
    assert _run(instance.async_step_resend())["errors"] == {"base": error}
    assert _run(instance.async_step_reauth(entry.data))["errors"] == {"base": error}
    assert "private-placeholder" not in caplog.text


def test_saved_account_reads_the_replacement_session_and_client(flow, client, monkeypatch):
    instance = _flow(flow)
    runtime = importlib.import_module(f"{PKG}.account_runtime")
    entry = SimpleNamespace(entry_id="entry", data={"phone": "synthetic", "device_id": "device"})
    old = flow.mod.Session(token="old", refresh_token="refresh")
    new = flow.mod.Session(token="fresh", refresh_token="refresh")
    coordinator = SimpleNamespace(entry=entry, session=old, client=client(old))
    instance.hass.data[flow.mod.DOMAIN] = {"entry": coordinator}

    async def replace(host, *, force):
        assert host is coordinator and force
        host.session, host.client = new, client(new)
        host.client.get_vehicle_list = lambda: ["synthetic"]
        return True

    monkeypatch.setattr(runtime, "async_refresh_account", replace)
    result = _run(instance._saved_account_vehicles(entry, old, coordinator.client))
    assert result == (new, coordinator.client, ["synthetic"])


# ── 菜单里的重发按钮: 不需要任何输入, 成功回到验证码表单 ──
def test_resend_needs_no_input_and_returns_to_code_form(flow, client):
    instance = _flow(flow)
    menu = _run(instance.async_step_code({}))
    assert menu["type"] == "menu"

    result = _run(instance.async_step_resend())

    assert result["type"] == "form"
    assert result["step_id"] == "code_resent"
    assert isinstance(_fields(result["data_schema"])["sms_code"], flow.vol.Optional)


@pytest.mark.parametrize("code, error", [(36, "sms_too_often"), (1023, "risk_cooldown")])
def test_resend_failure_reports_error_on_form(flow, client, code, error):
    client.sms_response = {"code": code}
    result = _run(_flow(flow).async_step_resend())

    assert result["type"] == "form"
    assert result["errors"] == {"base": error}


def test_resent_form_submit_delegates_to_normal_code_check(flow, client):
    result = _run(_flow(flow).async_step_code_resent({}))

    assert result["type"] == "menu"
    assert result["step_id"] == "code_resend"


def test_valid_code_still_runs_login_and_vehicle_lookup(flow, client):
    result = _run(_flow(flow).async_step_code({"sms_code": "123456"}))

    assert result["type"] == "form"
    assert result["errors"] == {"base": "no_vehicle"}  # 假账号名下没有车


# ── 翻译契约: 三种语言都要有菜单文案, 且不再有 resend 字段 ──
@pytest.mark.parametrize("name", ["strings.json",
                                  "translations/zh-Hans.json",
                                  "translations/en.json"])
def test_translation_files_match_new_flow(flow, name):
    data = json.loads((ROOT / "custom_components" / "leapmotor" / name)
                      .read_text(encoding="utf-8"))
    step = data["config"]["step"]

    assert set(step["code"]["data"]) == {"sms_code"}, "旧「重新发送」勾选框必须移除"
    assert step["code_resend"]["title"].strip()
    assert set(step["code_resend"]["menu_options"]) == RESEND_MENU
    assert step["code_resend"]["description"].strip()
    assert set(step["code_resent"]["data"]) == {"sms_code"}
    assert step["code_resent"]["description"].strip()
    assert "勾选" not in step["code"]["description"]
    options = data["options"]
    for section in ("data", "data_description"):
        assert options["step"]["init"][section]["leapmore_history_only"].strip()
        assert options["step"]["init"][section]["leapmore_lan_pair"].strip()
    assert "HTTP" in options["step"]["init"]["data_description"]["leapmore_lan_pair"]
    assert options["error"]["leapmore_lan_admin"].strip()
    for lan in ("leapmore_lan_pair", "leapmore_lan_history_pair"):
        assert "HTTP" in options["step"][lan]["title"]
        description = options["step"][lan]["description"]
        assert "{code}" in description and "{count}" in description and "HTTP" in description
    assert options["error"]["leapmore_mileage_required"].strip()
    assert "C10" not in data["selector"]["leapmore_scopes"]["options"]["bluetooth_key"]
    assert "C10" not in options["step"]["init"]["data_description"]["leapmore_scopes"]
    assert options["step"]["init"]["data"]["leapmore_control_devices"]
    assert options["step"]["init"]["data_description"]["leapmore_control_devices"]
    assert "C10" not in options["error"]["leapmore_bluetooth_key_requirements"]
    for kind in ("leapmore_pair", "leapmore_lan_pair"):
        assert "{key_count}" in options["step"][kind]["description"]
        assert "{control_count}" in options["step"][kind]["description"]
    history = options["step"]["leapmore_history_pair"]
    assert history["title"] != options["step"]["leapmore_pair"]["title"]
    assert "{code}" in history["description"] and "{count}" in history["description"]


@pytest.mark.parametrize("history", [True, False])
def test_lan_option_needs_same_active_admin_and_explicit_submission(flow, monkeypatch, tmp_path, history):
    app = importlib.import_module(f"{PKG}.app_ha")
    http = types.ModuleType("homeassistant.components.http")
    http.current_request = ContextVar("HA request", default=None)
    http.KEY_HASS_USER = "verified_user"
    monkeypatch.setitem(sys.modules, http.__name__, http)
    admin = SimpleNamespace(id="admin-A", is_admin=True, is_active=True)
    other = SimpleNamespace(id="admin-B", is_admin=True, is_active=True)

    async def lookup(uid):
        return {admin.id: admin, other.id: other}.get(uid)

    entry = SimpleNamespace(entry_id="entry", title="synthetic", options={},
                            data={"vin": "SYNTHETIC", "account_id": "simulation"})
    hass = FakeHass()
    hass.auth = SimpleNamespace(async_get_user=lookup)
    hass.config = SimpleNamespace(path=lambda *parts: tmp_path.joinpath(*parts))
    hass.config_entries.async_entries = lambda domain: [entry]
    hass.config_entries.async_schedule_reload = lambda _: None
    manager = app.Manager(hass, None, None)
    hass.data[app.MANAGER] = manager
    options = flow.mod.LeapmotorOptionsFlow(entry)
    options.hass = hass
    for name in ("async_show_form", "async_create_entry", "async_abort"):
        setattr(options, name, types.MethodType(getattr(_ConfigFlow, name), options))

    async def run():
        form = await options.async_step_init()
        assert not form["data_schema"]({})[app.PAIR_LAN]
        assert set(form["data_schema"]({})[app.SCOPES_KEY]) == {"location", "mileage", "media", "control", "bluetooth", "bluetooth_key"}
        entry.data["car_type"] = "T03"
        full = (await options.async_step_init())["data_schema"]({})
        assert set(full[app.SCOPES_KEY]) == {"location", "mileage", "media", "control", "bluetooth", "bluetooth_key"}
        assert not full[app.ENABLED] and not full[app.PAIR_HISTORY_LOCATION]
        entry.options = {app.ENABLED: True, app.REF: "saved", app.SCOPES_KEY: []}
        assert (await options.async_step_init())["data_schema"]({})[app.SCOPES_KEY] == []
        entry.options = {}
        entry.data.pop("car_type")
        # An old installation that explicitly omitted key approval must keep
        # that choice and still reject newly requested incomplete grants.
        entry.options = {app.ENABLED: True, app.REF: "saved", app.SCOPES_KEY: ["control", "bluetooth"]}
        assert (await options.async_step_init())["data_schema"]({})[app.SCOPES_KEY] == ["control", "bluetooth"]
        for prerequisite in ("bluetooth", "control"):
            for issue in (True, False):
                invalid = {app.ENABLED: True, app.PAIR: issue, app.SCOPES_KEY: ["bluetooth_key", prerequisite]}
                retry = await options.async_step_init(invalid)
                assert retry["errors"] == {app.SCOPES_KEY: "leapmore_bluetooth_key_requirements"}
                assert not manager.pending
        entry.options = {}
        flags = {app.PAIR_LAN: True, app.PAIR_HISTORY_ONLY: history,
                 app.SCOPES_KEY: ["mileage", "control", "bluetooth", "bluetooth_key"]}
        denied = await options.async_step_init(flags)
        assert denied["errors"] == {app.ENABLED: "leapmore_disabled"}
        flags[app.ENABLED] = True
        denied = await options.async_step_init(flags)
        assert denied["errors"] == {app.PAIR_LAN: "leapmore_lan_admin"}
        http.current_request.set({http.KEY_HASS_USER: admin})
        if history:
            denied = await options.async_step_init({**flags, app.SCOPES_KEY: ["control"]})
            assert denied["errors"] == {app.SCOPES_KEY: "leapmore_mileage_required"}
        expected = "leapmore_lan_history_pair" if history else "leapmore_lan_pair"
        preview = await options.async_step_init(flags)
        submit = getattr(options, "async_step_" + expected)
        assert preview["step_id"] == expected and not manager.pending
        assert not _fields(preview["data_schema"])
        http.current_request.set({http.KEY_HASS_USER: other})
        assert (await submit({}))["type"] == "abort" and not manager.pending
        http.current_request.set({http.KEY_HASS_USER: admin})
        preview = await options.async_step_init(flags)
        entry.data["account_id"] = "different-owner"
        assert (await submit({}))["type"] == "abort" and not manager.pending
        entry.data["account_id"] = "simulation"
        preview = await options.async_step_init({**flags, app.PAIR: True})
        assert preview["step_id"] == expected
        assert preview["description_placeholders"].get("key_count") == (None if history else "1")
        assert preview["description_placeholders"].get("control_count") == (None if history else "1")
        code = preview["description_placeholders"]["code"]
        assert re.fullmatch(r"lmi1\.[a-f0-9]{32}\.[a-f0-9]{64}", code)
        assert not manager.pending and not manager.lan.journal.path.exists()
        saved = await submit({})
        assert saved["type"] == "create_entry" and code not in str(saved)
        assert not set(saved["data"]) & {app.PAIR_LAN, app.PAIR_HISTORY_ONLY, app.PAIR}
        assert not options._code and len(manager.pending) == 1
        invitation = next(iter(manager.pending.values()))
        assert invitation["approved_by"] == admin.id and invitation["history_only"] is history
        assert ("control" in invitation["grants"]["entry"]["scopes"]) is not history
        entry.options = saved["data"]
        again = await options.async_step_init()
        assert not again["data_schema"]({})[app.PAIR_LAN]
        http.current_request.set(None)
        ordinary = await options.async_step_init({app.PAIR: True, app.ENABLED: True})
        assert ordinary["step_id"] == "leapmore_pair"
        assert ordinary["description_placeholders"]["key_count"] == "0"
        assert re.fullmatch(r"[A-F0-9]{12}", ordinary["description_placeholders"]["code"])
    _run(run())


@pytest.mark.parametrize("saved", [True, False])
def test_new_vehicle_selection_filters_existing_and_duplicate_vins(flow, client, monkeypatch, saved):
    instance = _flow(flow)
    entry = SimpleNamespace(entry_id="old", data={"phone": instance._phone, "vin": "VIN-A"})
    instance.hass.config_entries.async_entries = lambda _: [entry]
    vehicles = [SimpleNamespace(vin=vin, car_type="C10", nick_name="test")
                for vin in ("vin-a", "VIN-B", "vin-b", "VIN-C")]
    monkeypatch.setattr(client, "get_vehicle_list", lambda self: vehicles)

    async def select(sess, vehicle):
        return {"vin": vehicle.vin, "type": "create_entry"}

    instance._create_selected_entry = select
    if saved:
        result = _run(instance.async_step_user({"existing_account": "old"}))
    else:
        result = _run(instance.async_step_code({"sms_code": "123456"}))
    assert result["step_id"] == "vehicle"
    assert [v.vin for v in instance._vehicles] == ["VIN-B", "VIN-C"]
    assert _run(instance.async_step_vehicle({"vin": "VIN-C"})) == {"vin": "VIN-C", "type": "create_entry"}
