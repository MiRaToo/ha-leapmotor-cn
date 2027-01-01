"""配置短信登录、车辆选择和重新认证。"""

from __future__ import annotations

import logging
import secrets
from dataclasses import asdict
from typing import Any
from uuid import uuid4

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.helpers import selector
from homeassistant.config_entries import ConfigFlowResult

from .api import (LeapmotorClient, Session, account_refresh_succeeded, car_exchange_succeeded,
                  explicit_success, is_auth_error, is_rate_limited, new_device_id)
from .account_runtime import (AUTH_FIELDS, AUTH_GENERATION_FIELD, account_key, context_key,
                              sync_new_auth)
from .amap import CONF_AMAP_KEY, validate_key
from .const import (
    CAR3D_BG_MODES,
    CONF_BATTERY_KWH,
    CONF_CAR3D_BG,
    CONF_CAR3D_COLOR,
    CONF_CAR3D_IMAGE,
    CONF_ENERGY_TYPE,
    CONF_SHORT_STOP_SECONDS,
    DEFAULT_CAR3D_BG,
    DEFAULT_ENERGY_TYPE,
    DEFAULT_SHORT_STOP_SECONDS,
    ENERGY_TYPES,
    MAX_SHORT_STOP_SECONDS,
    CONF_LAUNCH_BOOST,
    CONF_TRIP_STORE_MB,
    DEFAULT_BATTERY_KWH,
    DEFAULT_LAUNCH_BOOST,
    DEFAULT_TRIP_STORE_MB,
    MAX_BATTERY_KWH,
    MAX_TRIP_STORE_MB,
    MIN_BATTERY_KWH,
    MIN_TRIP_STORE_MB,
    CONF_CHARGING_POLL_SECONDS,
    CONF_VIEW_POLL_SECONDS,
    DEFAULT_CHARGING_POLL_SECONDS,
    DEFAULT_VIEW_POLL_SECONDS,
    CONF_DRIVING_POLL_SECONDS,
    DEFAULT_DRIVING_POLL_SECONDS,
    MIN_DRIVING_POLL_SECONDS,
    CONF_OPERATE_PWD,
    CONF_OPERATE_PWD_MODE,
    DEFAULT_PWD_MODE,
    PWD_MODES,
    CONF_PHONE,
    CONF_POLL_SECONDS,
    CONF_SMS_CODE,
    DEFAULT_POLL_SECONDS,
    DOMAIN,
    MIN_POLL_SECONDS,
)

log = logging.getLogger(__name__)

SMS_TOO_OFTEN = 36        # 验证码发送频繁
SMS_CODE_EXPIRED = 100116  # 验证码已过期(超过 5 分钟)


def _sms_error(response: Any) -> str | None:
    if explicit_success(response, (200,)):
        return None
    if isinstance(response, dict):
        if response.get("code") == SMS_TOO_OFTEN:
            return "sms_too_often"
        if response.get("_status") == 429 or is_rate_limited(response):
            return "risk_cooldown"
    return "sms_failed"


def _session_from_data(data: dict[str, Any]) -> Session:
    return Session(**{k: v for k, v in data.items() if k in Session.__dataclass_fields__})


class LeapmotorConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 4

    def __init__(self) -> None:
        self._phone = ""
        self._session: dict[str, Any] = {}
        self._reauth_entry: config_entries.ConfigEntry | None = None
        self._vehicles: list[Any] = []

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        accounts = self._existing_accounts()
        if user_input is not None:
            existing_id = str(user_input.get("existing_account") or "")
            if existing_id:
                entry = next((e for e in self.hass.config_entries.async_entries(DOMAIN)
                              if e.entry_id == existing_id), None)
                if entry is None:
                    errors["base"] = "account_unavailable"
                else:
                    self._phone = str(entry.data.get(CONF_PHONE) or "").strip()
                    sess = _session_from_data(entry.data)
                    client = LeapmotorClient(sess)
                    sess, _, self._vehicles = await self._saved_account_vehicles(
                        entry, sess, client)
                    result = await self._select_new_vehicle(sess)
                    if result is not None:
                        return result
                    self._session = asdict(sess)
                    errors["base"] = "no_new_vehicle" if self._vehicles else "no_vehicle"
            elif user_input.get(CONF_PHONE):
                phone = str(user_input[CONF_PHONE]).strip()
                sess = Session()
                sess.device_id = new_device_id()
                client = LeapmotorClient(sess)
                try:
                    resp = await self.hass.async_add_executor_job(client.request_sms_code, phone)
                except Exception as err:  # noqa: BLE001
                    log.warning("发送验证码失败: %s", type(err).__name__)
                    errors["base"] = "cannot_connect"
                else:
                    error = _sms_error(resp)
                    if error is None:
                        self._phone = phone
                        self._session = asdict(sess)
                        return await self.async_step_code()
                    errors["base"] = error
            elif accounts:
                errors["base"] = "choose_account"
            else:
                errors["base"] = "phone_required"

        schema: dict[Any, Any] = {vol.Optional(CONF_PHONE): str}
        if accounts:
            schema[vol.Optional("existing_account")] = selector.SelectSelector(
                selector.SelectSelectorConfig(options=[
                    {"value": entry_id, "label": label}
                    for entry_id, label in accounts.items()
                ], mode=selector.SelectSelectorMode.DROPDOWN)
            )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={"notice": "请使用【子账号】, 不要用主账号"},
        )

    async def _saved_account_vehicles(self, entry: config_entries.ConfigEntry,
                                      sess: Session, client: LeapmotorClient
                                      ) -> tuple[Session, LeapmotorClient, list[Any]]:
        """读取已有账号车辆；失效时复用免短信续期，并优先使用运行时最新快照。"""
        wanted = context_key(entry.data, entry.entry_id)
        coordinator = next((item for item in (self.hass.data.get(DOMAIN) or {}).values()
                            if getattr(item, "entry", None) is not None
                            and context_key(item.entry.data, item.entry.entry_id) == wanted), None)
        if coordinator is not None:
            sess, client = coordinator.session, coordinator.client
        try:
            vehicles = await self.hass.async_add_executor_job(client.get_vehicle_list)
        except Exception as err:  # noqa: BLE001
            log.warning("读取已有账号车辆列表失败: %s", type(err).__name__)
            vehicles = []
        if vehicles or not sess.refresh_token:
            return sess, client, vehicles

        try:
            if coordinator is not None:
                from .account_runtime import async_refresh_account
                refreshed = await async_refresh_account(coordinator, force=True)
                # Renewal installs a new client and session together.
                sess, client = coordinator.session, coordinator.client
            else:
                response = await self.hass.async_add_executor_job(client.refresh_account_token)
                refreshed = account_refresh_succeeded(response, sess)
            if refreshed:
                vehicles = await self.hass.async_add_executor_job(client.get_vehicle_list)
        except Exception as err:  # noqa: BLE001
            log.warning("已有账号免短信续期或车辆列表刷新失败: %s", type(err).__name__)
            vehicles = []
        return sess, client, vehicles

    def _existing_accounts(self) -> dict[str, str]:
        """一个账号/登录设备只显示一次，复用时不再请求短信或创建新设备。"""
        choices: dict[tuple[str, str], tuple[str, str]] = {}
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            phone = str(entry.data.get(CONF_PHONE) or "").strip()
            if not phone:
                continue
            key = context_key(entry.data, entry.entry_id)
            if key in choices:
                continue
            label = self._account_label(phone, entry.data)
            choices[key] = (entry.entry_id, label)
        return {entry_id: label for entry_id, label in choices.values()}

    @staticmethod
    def _account_label(phone: str, data: dict[str, Any]) -> str:
        digits = "".join(ch for ch in phone if ch.isdigit())
        if digits.startswith("86") and len(digits) == 13:
            digits = digits[2:]
        masked = (digits[:3] + "****" + digits[-4:]) if len(digits) >= 7 else "已保存账号"
        return f"{masked} · {str(data.get('car_nickname') or data.get('car_type') or '零跑账号')}"

    async def _select_new_vehicle(self, sess: Session) -> ConfigFlowResult | None:
        if not self._vehicles:
            return None
        seen = {str(entry.data["vin"]).upper() for entry in self.hass.config_entries.async_entries(DOMAIN)
                if entry.data.get("vin")}
        available = []
        for vehicle in self._vehicles:
            vin = str(getattr(vehicle, "vin", "") or "").strip().upper()
            if vin and vin not in seen:
                seen.add(vin)
                available.append(vehicle)
        if not available:
            return None
        if len(available) == 1:
            return await self._create_selected_entry(sess, available[0])
        self._session = asdict(sess)
        self._vehicles = available
        return await self.async_step_vehicle()

    def _vehicle_schema(self) -> vol.Schema:
        def label(vehicle: Any) -> str:
            kind = {"owner": "自有车辆", "shared": "共享车辆"}.get(
                str(getattr(vehicle, "source", "unknown")), "车辆")
            name = getattr(vehicle, "nick_name", "") or getattr(vehicle, "car_type", "") or "零跑"
            return f"{name} · {kind} · {str(vehicle.vin)[-6:]}"

        return vol.Schema({vol.Required("vin"): selector.SelectSelector(
            selector.SelectSelectorConfig(options=[
                {"value": str(v.vin), "label": label(v)}
                for v in self._vehicles
            ], mode=selector.SelectSelectorMode.DROPDOWN)
        )})

    async def async_step_vehicle(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if not self._vehicles:
            return self.async_abort(reason="no_new_vehicle")
        if user_input is not None:
            vehicle = next((v for v in self._vehicles
                            if str(v.vin) == str(user_input.get("vin"))), None)
            if vehicle is None:
                errors["base"] = "vehicle_unavailable"
            else:
                if self._reauth_entry is not None:
                    errors["base"] = "reauth_vehicle_mismatch"
                else:
                    return await self._create_selected_entry(Session(**{
                        k: v for k, v in self._session.items()
                        if k in Session.__dataclass_fields__
                    }), vehicle)
        return self.async_show_form(
            step_id="vehicle", data_schema=self._vehicle_schema(), errors=errors,
        )

    async def _create_selected_entry(self, sess: Session, vehicle: Any) -> ConfigFlowResult:
        # 车辆间共享登录会话，各自保存 PIN 和编码方式。
        sess.operate_pwd = ""
        sess.operate_pwd_mode = DEFAULT_PWD_MODE
        sess.car_vin = str(vehicle.vin)
        sess.car_type = str(vehicle.car_type or "")
        data = asdict(sess)
        data.update({CONF_PHONE: self._phone or str(sess.phone or ""),
                     "vin": str(vehicle.vin), "car_type": str(vehicle.car_type or ""),
                     "car_nickname": str(vehicle.nick_name or ""),
                     "vehicle_source": str(getattr(vehicle, "source", "unknown"))})
        await self.async_set_unique_id(f"{DOMAIN}_{vehicle.vin}")
        self._abort_if_unique_id_configured()
        # 新增车辆可能触发续期，先把完整的新会话同步给同账号的其他车辆。
        data[AUTH_GENERATION_FIELD] = sync_new_auth(self.hass, data)
        return self.async_create_entry(
            title=f"零跑 {vehicle.car_type or ''} {str(vehicle.vin)[-6:]}".strip(),
            data=data,
        )

    # 验证码字段可选：留空提交进入独立重发步骤，避免 HA 表单校验拦截。

    def _code_form(self, errors: dict[str, str] | None = None,
                   step_id: str = "code") -> ConfigFlowResult:
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({vol.Optional(CONF_SMS_CODE): str}),
            errors=errors or {},
            description_placeholders={"phone": self._phone},
        )

    async def async_step_code(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            code = str(user_input.get(CONF_SMS_CODE) or "").strip()
            if not code:
                return await self.async_step_code_resend()
            sess = Session(**self._session)
            client = LeapmotorClient(sess)
            try:
                r = await self.hass.async_add_executor_job(client.login, self._phone, code)
            except Exception as err:  # noqa: BLE001
                log.warning("登录失败: %s", type(err).__name__)
                errors["base"] = "cannot_connect"
                r = {}
            if not errors:
                if not explicit_success(r, (200,)) or not sess.token or not sess.account_id:
                    if isinstance(r, dict) and r.get("code") == SMS_CODE_EXPIRED:
                        # 服务端明确说已过期: 直接进重发菜单, 不让用户重填一遍。
                        log.info("验证码已过期, 进入重新发送菜单")
                        return await self.async_step_code_resend()
                    limited = is_rate_limited(r) or isinstance(r, dict) and r.get("_status") == 429
                    errors["base"] = "risk_cooldown" if limited else "invalid_auth"
                else:
                    try:
                        r2 = await self.hass.async_add_executor_job(client.car_login)
                    except Exception as err:  # noqa: BLE001
                        log.warning("车端交换失败: %s", type(err).__name__)
                        errors["base"] = "cannot_connect"
                        r2 = {}
                    if not errors and not car_exchange_succeeded(r2, sess):
                        status = r2.get("_status") if isinstance(r2, dict) else None
                        if is_rate_limited(r2) or status == 429:
                            errors["base"] = "risk_cooldown"
                        elif is_auth_error(r2) or status == 401:
                            errors["base"] = "invalid_auth"
                        else:
                            errors["base"] = "car_login_failed"
            if not errors:
                sess.seal_key()
                try:
                    self._vehicles = await self.hass.async_add_executor_job(client.get_vehicle_list)
                except Exception:  # noqa: BLE001
                    self._vehicles = []
                if not self._vehicles:
                    errors["base"] = "no_vehicle"
                elif self._reauth_entry is not None:
                    old_vin = str(self._reauth_entry.data.get("vin") or "")
                    vehicle = next((v for v in self._vehicles if str(v.vin) == old_vin), None)
                    if vehicle is None:
                        errors["base"] = "reauth_vehicle_missing"
                    elif account_key(self._reauth_entry.data.get(CONF_PHONE)) != account_key(self._phone):
                        errors["base"] = "reauth_account_mismatch"
                    else:
                        data = dict(self._reauth_entry.data)
                        fresh = asdict(sess)
                        data.update({name: fresh[name] for name in AUTH_FIELDS if name in fresh})
                        data.update({"vin": old_vin, "car_vin": old_vin,
                                     "car_type": vehicle.car_type or data.get("car_type", ""),
                                     "car_nickname": vehicle.nick_name or data.get("car_nickname", ""),
                                     "vehicle_source": getattr(vehicle, "source", "unknown")})
                        data[AUTH_GENERATION_FIELD] = sync_new_auth(
                            self.hass, data,
                            excluded_entry_id=self._reauth_entry.entry_id)
                        log.info("重新认证成功, 更新原 VIN 条目及同会话车辆")
                        return self.async_update_reload_and_abort(
                            self._reauth_entry,
                            data_updates={k: data[k] for k in (*AUTH_FIELDS, AUTH_GENERATION_FIELD,
                                      "vin", "car_vin", "car_type", "car_nickname",
                                      "vehicle_source") if k in data},
                        )
                else:
                    result = await self._select_new_vehicle(sess)
                    if result is not None:
                        return result
                    errors["base"] = "already_configured"

        return self._code_form(errors)

    async def async_step_code_resend(self,
                                     user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="code_resend",
            menu_options=["resend", "code"],
            description_placeholders={"phone": self._phone},
        )

    async def async_step_resend(self,
                                user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        sess = Session(**self._session)
        client = LeapmotorClient(sess)
        try:
            resp = await self.hass.async_add_executor_job(client.request_sms_code, self._phone)
        except Exception as err:  # noqa: BLE001
            log.warning("重新发送验证码失败: %s", type(err).__name__)
            return self._code_form({"base": "cannot_connect"})
        error = _sms_error(resp)
        if error is None:
            log.info("已重新发送验证码")
            return self._code_form(step_id="code_resent")
        return self._code_form({"base": error})

    async def async_step_code_resent(self,
                                     user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._code_form(step_id="code_resent")
        return await self.async_step_code(user_input)

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """重新认证沿用原 deviceId，避免为同一账号另建会话。"""
        self._reauth_entry = self._get_reauth_entry()
        self._phone = str(entry_data.get(CONF_PHONE) or
                          self._reauth_entry.data.get(CONF_PHONE) or "")
        sess = Session()
        sess.device_id = str(self._reauth_entry.data.get("device_id") or new_device_id())
        sess.version = str(self._reauth_entry.data.get("version") or sess.version)
        sess.sub_version = str(self._reauth_entry.data.get("sub_version") or sess.sub_version)
        self._session = asdict(sess)
        try:
            client = LeapmotorClient(sess)
            resp = await self.hass.async_add_executor_job(client.request_sms_code, self._phone)
            err = _sms_error(resp)
            if err is None:
                return await self.async_step_code()
        except Exception as failure:  # noqa: BLE001
            log.warning("重新认证发送验证码失败: %s", type(failure).__name__)
            err = "cannot_connect"
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_PHONE): str}),
            errors={"base": err},
            description_placeholders={"notice": "请使用【子账号】, 不要用主账号"},
        )

    @staticmethod
    def async_get_options_flow(entry: config_entries.ConfigEntry) -> "LeapmotorOptionsFlow":
        return LeapmotorOptionsFlow(entry)


# 新版 HA 保存选项时自动重载；旧版在 async_step_init 中手动调度。
_OptionsFlowBase = getattr(config_entries, "OptionsFlowWithReload", config_entries.OptionsFlow)


class LeapmotorOptionsFlow(_OptionsFlowBase):
    """保存车辆选项后仅重载一次，兼容旧版 HA。"""

    def __init__(self, entry: config_entries.ConfigEntry) -> None:
        self._entry = entry

    async def _usage_text(self) -> str:
        """存储统计不可用时留空，避免阻塞选项页。"""
        try:
            coord = (self.hass.data.get(DOMAIN) or {}).get(self._entry.entry_id)
            rec = getattr(coord, "trips", None)
            if rec is None:
                return ""
            usage = await rec.async_store_usage()
            text = (f"轨迹 {usage['tracks_mb']} MB + 摘要 {usage['index_mb']} MB"
                    f",共 {usage['months']} 个月")
            limit = usage.get("limit_mb") or 0
            return text + (f"(上限 {limit:.0f} MB)" if limit else "(当前不限空间)")
        except Exception:  # noqa: BLE001 — 显示用途, 任何异常都不该拦住配置页
            log.debug("行程占用统计不可用", exc_info=True)
            return ""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        from .app_ha import (DEVICE_FIELDS, ENABLED, EXTRA, MANAGER, PAIR, PAIR_HISTORY_LOCATION,
                             PAIR_HISTORY_ONLY, PAIR_LAN, REF, REVOKE, SCOPES_KEY, DeviceEdit, current_lan_admin)
        from .app_lan import new_invitation
        from .app_models import AppError, valid_bluetooth_key_scopes

        errors = {}
        submitted = dict(user_input or {})
        manager = self.hass.data.get(MANAGER)
        opts = self._entry.options
        choices = ["location", "mileage", "media", "control", "bluetooth", "bluetooth_key"]
        first_setup = not opts.get(ENABLED) and not opts.get(REF)
        defaults = list(opts.get(SCOPES_KEY, []))
        # Older releases saved the former defaults even when access was never enabled.
        if first_setup and defaults in ([], ["control"]):
            defaults = list(choices)
        if user_input is not None:
            # A pairing-only submission from an older form may omit these options.
            saved = {key: opts[key] for key in (CONF_POLL_SECONDS, CONF_DRIVING_POLL_SECONDS,
                     CONF_CHARGING_POLL_SECONDS, CONF_VIEW_POLL_SECONDS) if key in opts}
            user_input = {**saved, **user_input}
            view = user_input.get(CONF_VIEW_POLL_SECONDS)
            if view and not MIN_DRIVING_POLL_SECONDS <= view <= 3600:
                errors[CONF_VIEW_POLL_SECONDS] = "invalid_view_interval"
            charging = user_input.get(CONF_CHARGING_POLL_SECONDS)
            if charging and not MIN_POLL_SECONDS <= charging <= 3600:
                errors[CONF_CHARGING_POLL_SECONDS] = "invalid_charging_interval"
            try:
                user_input = {**user_input, CONF_AMAP_KEY: validate_key(user_input.get(CONF_AMAP_KEY))}
            except ValueError:
                errors[CONF_AMAP_KEY] = "invalid_amap_key"
                user_input = None
        if user_input is not None:
            self._extra = user_input.pop(EXTRA, [])
            self._revoke = user_input.pop(REVOKE, [])
            self._device_edit = None
            before = getattr(self, "_editable_devices", {})
            edits = {}
            for scope, field_name in DEVICE_FIELDS.items():
                selected = user_input.pop(field_name, None)
                if selected is None or not user_input.get(ENABLED):
                    continue
                previous = {key for key, row in before.items() if scope in row[1]}
                if (not isinstance(selected, list) or not all(isinstance(v, str) for v in selected)
                        or not set(selected) <= before.keys()):
                    return self.async_abort(reason="leapmore_unavailable")
                if set(selected) != previous:
                    edits[scope] = frozenset(selected)
                    if set(selected) - previous and scope not in user_input.get(SCOPES_KEY, []):
                        if scope in opts.get(SCOPES_KEY, []):
                            errors[field_name] = "leapmore_scope_disabled"
                        else:
                            user_input[SCOPES_KEY] = [*user_input.get(SCOPES_KEY, []), scope]
            if edits:
                try:
                    self._device_edit = DeviceEdit(await current_lan_admin(self.hass), before, edits)
                except Exception:
                    errors["base"] = "leapmore_lan_admin"
            self._history_location = user_input.pop(PAIR_HISTORY_LOCATION, False) is True
            self._history_only = user_input.pop(PAIR_HISTORY_ONLY, False) or self._history_location
            self._lan_pair = user_input.pop(PAIR_LAN, False) is True
            self._lan_admin = None
            self._preview_grants = None
            pair = user_input.pop(PAIR, False) or self._history_only or self._lan_pair
            self._draft = user_input
            if "bluetooth_key" in defaults and not valid_bluetooth_key_scopes(user_input.get(SCOPES_KEY, [])):
                # Unchecking either prerequisite must work in one save, including on first setup.
                user_input[SCOPES_KEY] = [s for s in user_input[SCOPES_KEY] if s != "bluetooth_key"]
            if opts.get(REF) or user_input.get(ENABLED):
                self._draft[REF] = opts.get(REF) or str(uuid4())
            if (user_input.get(ENABLED) or self._revoke or pair) and not manager:
                errors["base"] = "leapmore_unavailable"
            elif pair and not user_input.get(ENABLED):
                errors[ENABLED] = "leapmore_disabled"
            elif self._history_location and "location" not in user_input.get(SCOPES_KEY, []):
                errors[PAIR_HISTORY_LOCATION] = "leapmore_scope_disabled"
            elif user_input.get(ENABLED) and not valid_bluetooth_key_scopes(user_input.get(SCOPES_KEY, [])):
                errors[SCOPES_KEY] = "leapmore_bluetooth_key_requirements"
            elif pair and not errors:
                try:
                    self._preview_grants = manager.pairing_grants(
                        self._entry, self._draft, self._extra, history_only=self._history_only,
                        history_location=self._history_location)
                except AppError as exc:
                    if exc.code == "mileage_required":
                        field = EXTRA if "mileage" in self._draft.get(SCOPES_KEY, []) else SCOPES_KEY
                        errors[field] = "leapmore_mileage_required"
                    elif exc.code == "bluetooth_key_requirements":
                        errors[EXTRA] = "leapmore_bluetooth_key_requirements"
                    else:
                        errors["base"] = "leapmore_unavailable"
                else:
                    if self._lan_pair:
                        try:
                            self._lan_admin = await current_lan_admin(self.hass)
                        except Exception:
                            errors[PAIR_LAN] = "leapmore_lan_admin"
                    if not errors:
                        self._code = new_invitation() if self._lan_pair else secrets.token_hex(6).upper()
                        return await self.async_step_leapmore_pair()
            elif not errors:
                return await self._save_options()

        def interval_default(key, default):
            return submitted.get(key, opts.get(key, default))

        def select_many(options):
            return selector.SelectSelector(selector.SelectSelectorConfig(
                options=[{"value": key, "label": value} for key, value in options.items()],
                multiple=True, mode=selector.SelectSelectorMode.DROPDOWN))

        other_cars = {entry.entry_id: entry.title for entry in self.hass.config_entries.async_entries(DOMAIN)
                      if entry.entry_id != self._entry.entry_id and entry.options.get(ENABLED)}
        devices = manager.devices(self._entry.entry_id) if manager else {}
        self._editable_devices = manager.editable_devices(self._entry) if manager else {}
        app_fields = {
            vol.Optional(ENABLED, default=submitted.get(ENABLED, opts.get(ENABLED, False))): selector.BooleanSelector(),
            vol.Optional(SCOPES_KEY, default=submitted.get(SCOPES_KEY, defaults)): selector.SelectSelector(
                selector.SelectSelectorConfig(options=choices,
                                              translation_key="leapmore_scopes", multiple=True,
                                              mode=selector.SelectSelectorMode.DROPDOWN)),
            vol.Optional(PAIR, default=submitted.get(PAIR, False)): selector.BooleanSelector(),
            vol.Optional(PAIR_LAN, default=submitted.get(PAIR_LAN, False)): selector.BooleanSelector(),
            vol.Optional(PAIR_HISTORY_ONLY, default=submitted.get(PAIR_HISTORY_ONLY, False)): selector.BooleanSelector(),
            vol.Optional(PAIR_HISTORY_LOCATION, default=submitted.get(PAIR_HISTORY_LOCATION, False)): selector.BooleanSelector(),
        }
        if other_cars:
            app_fields[vol.Optional(EXTRA, default=[key for key in submitted.get(EXTRA, []) if key in other_cars])] = (
                select_many(other_cars))
        if self._editable_devices:
            labels = {key: f"{row[0]} · {key[-6:]}" for key, row in self._editable_devices.items()}
            for scope, field_name in DEVICE_FIELDS.items():
                selected = [key for key, row in self._editable_devices.items() if scope in row[1]]
                app_fields[vol.Optional(field_name, default=selected)] = select_many(labels)
        if devices:
            app_fields[vol.Optional(REVOKE, default=[])] = select_many(
                {key: f"{label} · {key[-6:]}" for key, label in devices.items()})
        return self.async_show_form(
            step_id="init",
            errors=errors,
            description_placeholders={"usage": await self._usage_text()},
            data_schema=vol.Schema({
                vol.Optional(CONF_AMAP_KEY, default=opts.get(CONF_AMAP_KEY, "")): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Optional(
                    CONF_OPERATE_PWD, default=opts.get(CONF_OPERATE_PWD, "")
                ): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Optional(
                    CONF_OPERATE_PWD_MODE,
                    default=opts.get(CONF_OPERATE_PWD_MODE, DEFAULT_PWD_MODE),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=PWD_MODES, mode=selector.SelectSelectorMode.DROPDOWN,
                        translation_key="operate_pwd_mode",
                    )
                ),
                vol.Optional(
                    CONF_POLL_SECONDS,
                    default=interval_default(CONF_POLL_SECONDS, DEFAULT_POLL_SECONDS),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_POLL_SECONDS, max=3600, step=10,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="秒",
                    )
                ),
                # 行程采样间隔: 行驶中的车况轮询(也是行程轨迹点的时间分辨率)。
                vol.Optional(
                    CONF_DRIVING_POLL_SECONDS,
                    default=interval_default(CONF_DRIVING_POLL_SECONDS, DEFAULT_DRIVING_POLL_SECONDS),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_DRIVING_POLL_SECONDS, max=300, step=1,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="秒",
                    )
                ),
                vol.Optional(
                    CONF_CHARGING_POLL_SECONDS,
                    default=interval_default(CONF_CHARGING_POLL_SECONDS, DEFAULT_CHARGING_POLL_SECONDS),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=3600, step=1,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="秒",
                    )
                ),
                vol.Optional(
                    CONF_VIEW_POLL_SECONDS,
                    default=interval_default(CONF_VIEW_POLL_SECONDS, DEFAULT_VIEW_POLL_SECONDS),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=3600, step=1,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="秒",
                    )
                ),
                vol.Optional(
                    CONF_LAUNCH_BOOST,
                    default=opts.get(CONF_LAUNCH_BOOST, DEFAULT_LAUNCH_BOOST),
                ): selector.BooleanSelector(),
                vol.Optional(
                    CONF_SHORT_STOP_SECONDS,
                    default=opts.get(CONF_SHORT_STOP_SECONDS, DEFAULT_SHORT_STOP_SECONDS),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=MAX_SHORT_STOP_SECONDS, step=60,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="秒",
                    )
                ),
                vol.Optional(
                    CONF_BATTERY_KWH,
                    default=opts.get(CONF_BATTERY_KWH, DEFAULT_BATTERY_KWH),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_BATTERY_KWH, max=MAX_BATTERY_KWH, step=0.1,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="kWh",
                    )
                ),
                vol.Optional(
                    CONF_TRIP_STORE_MB,
                    default=opts.get(CONF_TRIP_STORE_MB, DEFAULT_TRIP_STORE_MB),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_TRIP_STORE_MB, max=MAX_TRIP_STORE_MB, step=10,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="MB",
                    )
                ),
                # 部分车型会误报油量，允许手动覆盖能源类型。
                vol.Optional(
                    CONF_ENERGY_TYPE,
                    default=opts.get(CONF_ENERGY_TYPE, DEFAULT_ENERGY_TYPE),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=ENERGY_TYPES, mode=selector.SelectSelectorMode.DROPDOWN,
                        translation_key="energy_type",
                    )
                ),
                vol.Optional(CONF_CAR3D_COLOR,
                             default=opts.get(CONF_CAR3D_COLOR, "")): str,
                vol.Optional(
                    CONF_CAR3D_BG,
                    default=opts.get(CONF_CAR3D_BG, DEFAULT_CAR3D_BG),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=CAR3D_BG_MODES, mode=selector.SelectSelectorMode.DROPDOWN,
                        translation_key="car3d_bg",
                    )
                ),
                vol.Optional(CONF_CAR3D_IMAGE,
                             default=opts.get(CONF_CAR3D_IMAGE, "")): str,
                **app_fields,
            }),
        )

    async def async_step_leapmore_pair(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            code, self._code = self._code, ""
            return await self._save_options(code=code)
        if self._lan_pair:
            step = "leapmore_lan_history_pair" if self._history_only else "leapmore_lan_pair"
        else:
            step = "leapmore_history_pair" if self._history_only else "leapmore_pair"
        placeholders = {"code": self._code, "count": str(1 + len(self._extra))}
        placeholders["location_count"] = str(sum("location" in grant["scopes"]
                                                  for grant in self._preview_grants.values()))
        if not self._history_only:
            placeholders["media_count"] = str(sum("media" in grant["scopes"]
                                                   for grant in self._preview_grants.values()))
            placeholders["control_count"] = str(sum("control" in grant["scopes"]
                                                    for grant in self._preview_grants.values()))
            placeholders["key_count"] = str(sum("bluetooth_key" in grant["scopes"]
                                                for grant in self._preview_grants.values()))
        return self.async_show_form(
            step_id=step, data_schema=vol.Schema({}), description_placeholders=placeholders)

    async_step_leapmore_history_pair = async_step_leapmore_pair
    async_step_leapmore_lan_pair = async_step_leapmore_pair
    async_step_leapmore_lan_history_pair = async_step_leapmore_pair

    async def _save_options(self, *, code="") -> ConfigFlowResult:
        from .app_ha import MANAGER
        manager = self.hass.data.get(MANAGER)
        if code and not manager:
            return self.async_abort(reason="leapmore_unavailable")
        if manager:
            try:
                await manager.configure(self._entry, self._draft, code=code, extra=self._extra,
                                        revoke=self._revoke, history_only=self._history_only,
                                        device_edit=self._device_edit, history_location=self._history_location,
                                        lan_admin=self._lan_admin, preview_grants=self._preview_grants)
            except Exception:
                return self.async_abort(reason="leapmore_unavailable")
        result = self.async_create_entry(title="", data=self._draft)
        if _OptionsFlowBase is config_entries.OptionsFlow:
            self.hass.config_entries.async_schedule_reload(self._entry.entry_id)
        return result
