"""数据协调器: 轮询车辆信息, 并在 token 快过期时自动续期。"""

from __future__ import annotations

import asyncio
import base64
import functools
import json
import logging
import math
import time
from dataclasses import asdict
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    account_refresh_succeeded,
    car_exchange_succeeded,
    CarState,
    EP_VEHICLE_LIST,
    choose_poll_seconds,
    command_failed,
    is_c10,
    is_reev,
    resolve_reev,
    is_auth_error,
    is_rate_limited,
    is_waf_blocked,
    WAFBlockedError,
    is_signature_error,
    LeapmotorClient,
    parse_lastweek_ec,
    parse_car_picture_url,
    previous_week_window_seconds,
    Session,
    StateOverrides,
    Vehicle,
)
from .app_models import ArchiveSampleClock, VehicleViews
from .const import (

    CHARGE_LIMIT_HOLD_SECONDS,    CONF_BATTERY_KWH,
    CAR_PICTURE_REFRESH_SECONDS,
    CAR_PICTURE_RETRY_SECONDS,
    CONF_LAUNCH_BOOST,
    CONF_ENERGY_TYPE,
    CONF_SHORT_STOP_SECONDS,
    DEFAULT_BATTERY_KWH,
    DEFAULT_ENERGY_TYPE,
    DEFAULT_LAUNCH_BOOST,
    DEFAULT_SHORT_STOP_SECONDS,
    ENERGY_BEV,
    ENERGY_REEV,
    HEAVY_REFRESH_SECONDS,
    LASTWEEK_EC_REFRESH_SECONDS,
    LAUNCH_BOOST_MAX_SECONDS,
    PHOTO_RETRY_EVERY_SECONDS,
    PHOTO_RETRY_STEPS,
    PHOTO_RETRY_WINDOW_SECONDS,
    RATE_LIMIT_COOLDOWN_SECONDS,
    TRIPS_USAGE_REFRESH_SECONDS,
    CONF_CHARGING_POLL_SECONDS,
    CONF_VIEW_POLL_SECONDS,
    CONF_DRIVING_POLL_SECONDS,
    DEFAULT_DRIVING_POLL_SECONDS,
    CONF_OPERATE_PWD,
    CONF_OPERATE_PWD_MODE,
    DEFAULT_PWD_MODE,
    CONF_POLL_SECONDS,
    DEFAULT_POLL_SECONDS,
    DOMAIN,
    RENEW_SKEW_SECONDS,
)
from .energy_daily import (
    compose_days,
    compose_days_v1,
    day_windows_v1,
    ENERGY_FETCH_BUDGET_HEAVY,
    ENERGY_FETCH_BUDGET_WS,
    EnergyDayStore,
    parse_getec_day,
    parse_getec_day_v1,
    trip_rows_by_windows_v1,
)

# 账号 token 续期窗口: 到期前 30 分钟就用 refreshToken 免短信续一次(实测可用)
ACCOUNT_RENEW_SKEW_SECONDS = 1800

log = logging.getLogger(__name__)
WAF_NOTICE = "车辆服务暂时限制访问，冷却后会自动重试，无需重新登录"


def token_expiry(token: str) -> int:
    """解出 JWT 的 exp(秒);解不出返回 0。"""
    try:
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        return int(json.loads(base64.urlsafe_b64decode(p)).get("exp") or 0)
    except Exception:  # noqa: BLE001
        return 0


class LeapmotorCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """一个 coordinator 固定管理一辆车。"""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, timezone: ZoneInfo) -> None:
        self.timezone = timezone
        self.entry = entry
        self.session = Session(**{
            k: v for k, v in entry.data.items() if k in Session.__dataclass_fields__
        })
        self.session.seal_key()          # 老条目也能补出密钥
        # ⚠️ `_apply_options()` 会读 `self.trips`(行程记录器的电池容量), 所以这些字段
        #    必须在它**之前**初始化 —— 这个顺序踩过坑: 曾经把它放在下面, 结果 `__init__`
        #    第 79 行一调用就 AttributeError, 整个集成 setup_error。
        self.trips = None                # 行程记录器(见 trips.py, 由 __init__.py 挂上)
        self.energy_days = None          # 官方逐日能耗缓存(见 energy_daily.py, 由 __init__.py 挂上)
        self.daily_energy_v1 = None
        self._daily_energy_v1_lock = asyncio.Lock()
        self.charge_history_index = None
        self.official_charges = None       # 官方充电记录缓存(见 official_charge.py)
        self._official_charge_lock = asyncio.Lock()
        self.charges = None              # 驻车充电账本，仅吃本轮成功取得的原始帧
        # 是不是增程车: 带记忆的判定(只升不降, 见 api.resolve_reev)。持久化在 config entry
        # 的 `data["reev"]` 里 —— 上次判定过就直接沿用, 不必等这一帧再"看到油"。
        # 选项「能源类型」可以手动推翻: 自动判定对个别车会出错(实测某纯电车报假油量;
        # 也可能有增程车的信号我们没见过), 车主自己指定即可, 不必等我们猜。
        self.reev = self._energy_pref_is_reev()
        self._trips_usage_at = 0.0       # 上次统计"行程存储占用"的时刻(见 _refresh_car_data)
        self._apply_options()
        self.client = LeapmotorClient(self.session)
        self.vin: str = str(entry.data.get("vin") or self.session.car_vin or "")
        if self.vin:
            self.session.car_vin = self.vin
            self.session.car_type = str(entry.data.get("car_type") or self.session.car_type or "")
        self.vehicle: Vehicle | None = None
        self.parking_url: str = ""
        self.car_picture_url: str = ""
        self._car_picture_refresh_at = 0.0
        self._car_picture_lock = asyncio.Lock()
        self.state: CarState | None = None      # 最近一帧车况(见 api.CarState)
        self.app_received_at: int | None = None
        self._app_pending_frame: asyncio.Event | None = None
        self._app_quick_task: asyncio.Task | None = None
        self.app_sample_clock = ArchiveSampleClock()
        self.app_views = VehicleViews(self._app_view_changed)
        entry.async_on_unload(self._close_app_views)
        self.app_lock = asyncio.Lock()
        self.app_unloading = False
        self.sync_archive = None
        self.sync_vehicle_id = ""
        self.last_result: str = ""
        # 会话/轮询出的问题(空 = 正常)。账号 token 只有约 6 小时, 过期后需要重新认证
        self.session_problem: str = ""
        # 车况这一路的问题(空 = 正常)。它和会话是两回事: token 有效也可能拉不到车况
        self.car_state_problem: str = ""
        self._last_renew = 0.0
        # 会话提醒: **只在真的续期失败、且已影响服务时**弹一次(见 _warn_expired);
        # 会话恢复健康后自动清掉残留通知并把此标记复位(见 _clear_stale_session_notices)。
        self._expiry_warned = False
        self._notices_cleared = False           # 本轮健康期是否已清过历史通知(避免每轮都调服务)
        self._plug_energy = {}                   # 增程车的电耗/油耗(见 _refresh_heavy)
        # ── 重数据快照(里程/能耗/配置/照片地址)──
        # 这些数据"变化慢、拉取重", 且**云端偶发取不到**。两处用它:
        #   1) 取不到时**保留上一份**(不要把好数据洗成 unknown);
        #   2) 落盘持久化 → HA 重启后先亮出上次的值, 不必等第二轮重数据周期(否则里程/能耗
        #      传感器在重启后有一段时间是 unknown —— 也就是"重启后实体未知")。
        self._config: dict = {}
        self._charge_plan: dict = {}
        # 已受理的计划字段保留到云端确认或超时；同车计划写入按顺序执行。
        self._charge_plan_hold: dict = {}
        self._charge_plan_lock = asyncio.Lock()
        self._charge_plan_confirm_task: asyncio.Task | None = None
        entry.async_on_unload(self._cancel_charge_plan_confirmation)
        self._mileage: dict = {}
        self._energy: dict = {}
        self._heavy_store = None                 # 懒建 Store(见 async_load_heavy)
        self._heavy_loaded = False
        self._last_heavy = 0.0                  # 上次拉"不常变"数据(配置/里程/能耗)的时刻
        # ── 驻车照片(只在泊车时拍一次, 之后请求拿回同一张)──
        self._photo_upload_ms = 0               # 上次取到的照片上传时刻(判"有没有新照片")
        self._photo_odo = None                  # 上次取照片时的总里程(变了说明又动过车)
        self._photo_retry_until = 0.0           # 迟到重试窗口的截止时刻
        self._photo_last_try = 0.0              # 上次尝试取照片的时刻
        self._photo_pending = False             # True = 地址有了但还没换成新照片(上传中)
        self._photo_retry_count = 0             # 本轮"等上传"窗口里已重试几次(递增退避用)
        self._photo_upload_ms_acc = 0           # 最近一次拿到的 uploadTime(供传感器展示)
        self._photo_force = False               # 「刷新车况」按钮强制重取一次
        # ── 上周能耗拆分(驱动/空调/其它)──
        # 按需取(卡片打开/手动刷新时), **不占轮询**; 缓存在这里, 窗口翻篇或过 1 小时才重取。
        self._lastweek_ec: dict = {}
        self._lastweek_ec_ts = 0.0
        self._lastweek_ec_fetching = False
        # ── 轮询档位 ──
        self._rate_limited_until = 0.0          # 限流/风控冷却截止时刻
        self._waf_blocked_until = 0.0           # 明确的拦截页要求暂停读取，普通限流仍用慢档
        self._launch_boost_until = 0.0          # 出发提速(解锁/上电/非P)的截止时刻
        self._short_stop_until = 0.0            # 短停快档的截止时刻(行程刚结束后的一段时间)
        self._launch_hint_prev = False
        self._prev_vehicle_state = None
        # 首轮刷新只拉车况帧(见 __init__.py 的 async_setup_entry):
        # 启动时别把里程/能耗/照片那 5~6 个请求也串起来 —— 网络慢的时候，每个请求最多等
        # 20 秒超时，实测把 HA 启动拖了 4 分钟(bootstrap 连续 4 条 "Waiting for integrations")。
        self.light_first_refresh = False
        # 上一轮轮询实际花了多久(诊断用: 请求本身只要 0.2 秒, 若这里显示几十秒,
        # 说明这一轮在**网络层/重试**上花了时间(实测：某个地址族被黑洞时, 标准库会逐个地址串行等超时)。
        self.last_cycle_seconds = 0.0
        # 命令后的临时状态: 车端上报新 collectTime 前, 实体以本地值为准
        self.overrides = StateOverrides()
        self._control_confirmation_task: asyncio.Task | None = None
        self._control_confirmation_refresh_tasks: set[asyncio.Task] = set()
        entry.async_on_unload(self._cancel_control_confirmation)
        self._last_resp: dict | None = None     # 出问题那一次的原始响应(判会话失效)

        poll = int(entry.options.get(CONF_POLL_SECONDS) or DEFAULT_POLL_SECONDS)
        super().__init__(
            hass, log, name=f"{DOMAIN} {self.vin}", update_interval=timedelta_seconds(poll)
        )
        # DataUpdateCoordinator installs `self.hass`; account_runtime.attach uses it
        # to register this VIN-bound coordinator in the shared account context.
        from .account_runtime import attach
        attach(self)

    @property
    def app_recording_enabled(self) -> bool | None:
        disabled = getattr(self.entry, "pref_disable_polling", None)
        if self.app_unloading or disabled is True or self.update_interval is None:
            return False
        return True if disabled is False else None

    @property
    def app_collecting(self) -> bool | None:
        """Observe HA's existing timer without scheduling or changing a poll."""
        enabled = self.app_recording_enabled
        if enabled is False or not self.last_update_success:
            return False
        if not enabled or not self.app_sample_clock.last_sample_at:
            return None
        # HA clears this callback while a refresh runs. A missing timer or a
        # version with a different scheduler cannot prove background activity.
        if not callable(getattr(self, "_unsub_refresh", None)):
            return None
        age = int(time.time() * 1000) - self.app_sample_clock.last_sample_at
        if 0 <= age <= max(300, 3 * self.update_interval.total_seconds()) * 1000:
            return True
        return None

    def _apply_options(self) -> None:
        # 行程记录: 电池可用容量会影响耗电/能耗的折算, 选项一改就跟着改。
        # 用 getattr 兜底 —— 这个函数在 __init__ 早期就会被调用, 属性顺序不该成为地雷。
        if getattr(self, "trips", None) is not None:
            self.trips.set_capacity(float(
                self.entry.options.get(CONF_BATTERY_KWH) or DEFAULT_BATTERY_KWH))
        if getattr(self, "charges", None) is not None:
            self.charges.capacity = float(self.entry.options.get(CONF_BATTERY_KWH) or DEFAULT_BATTERY_KWH)
        self.session.operate_pwd = str(self.entry.options.get(CONF_OPERATE_PWD) or "")
        self.session.operate_pwd_mode = str(
            self.entry.options.get(CONF_OPERATE_PWD_MODE) or DEFAULT_PWD_MODE
        )

    # ── 重数据快照的持久化(重启后先亮上次的值, 免一段时间 unknown)──
    async def async_load_heavy(self) -> None:
        """载入上次的里程/能耗/配置/照片地址快照(在首轮刷新前调用)。失败静默。"""
        if self._heavy_loaded:
            return
        self._heavy_loaded = True
        try:
            from homeassistant.helpers.storage import Store
            if self._heavy_store is None:
                self._heavy_store = Store(self.hass, 1, f"leapmotor_{self.vin}_heavy")
            data = await self._heavy_store.async_load() or {}
            self._config = data.get("config") or self._config or {}
            self._charge_plan = data.get("charge_plan") or {}
            self._mileage = data.get("mileage") or {}
            self._energy = data.get("energy") or {}
            self._plug_energy = data.get("plug_energy") or {}
            self.parking_url = data.get("parking_url") or self.parking_url or ""
            self._photo_upload_ms_acc = data.get("photo_upload_ms") or 0
        except Exception as err:  # noqa: BLE001
            log.debug("载入重数据快照失败(忽略): %s", err)

    def _save_heavy(self) -> None:
        """把重数据快照延迟落盘(有变化才写; 失败静默 —— 它只是优化, 不影响主流程)。"""
        try:
            if self._heavy_store is None:
                from homeassistant.helpers.storage import Store
                self._heavy_store = Store(self.hass, 1, f"leapmotor_{self.vin}_heavy")
            self._heavy_store.async_delay_save(
                lambda: {
                    "config": self._config,
                    "charge_plan": self._charge_plan,
                    "mileage": self._mileage,
                    "energy": self._energy,
                    "plug_energy": self._plug_energy,
                    "parking_url": self.parking_url,
                    "photo_upload_ms": self._photo_upload_ms_acc,
                }, 30)
        except Exception as err:  # noqa: BLE001
            log.debug("保存重数据快照失败(忽略): %s", err)

    async def async_get_car_picture_url(self) -> str:
        """按需获取车辆外观图地址, 并在内存中缓存元数据。"""
        now = time.monotonic()
        if now < self._car_picture_refresh_at:
            return self.car_picture_url

        async with self._car_picture_lock:
            now = time.monotonic()
            if now < self._car_picture_refresh_at:
                return self.car_picture_url
            self._car_picture_refresh_at = now + CAR_PICTURE_RETRY_SECONDS
            try:
                response = await self.hass.async_add_executor_job(
                    self.client.get_car_picture, self.vin
                )
            except Exception as err:  # noqa: BLE001
                log.warning("获取车辆外观图地址失败: %s", err)
                return self.car_picture_url

            url = parse_car_picture_url(response)
            if not url and isinstance(response,dict) and response.get("code")!=1023:
                from .car3d import async_info
                from .market_picture import fetch_market_picture
                try:
                    info=await async_info(self.hass,self)
                    param=info.get("model_param") or {}
                    model=str(getattr(self.vehicle,"car_type","") or "")
                    year=param.get("year") if str(param.get("carType","")).upper()==model.upper() else None
                    color=next((c.get("name") for c in info.get("colors",[]) if str(c.get("tsp"))==str(param.get("colorCode"))),"")
                    edition=str(param.get("carTypeCode") or "")
                    # 年款不明时不会请求商城；不把新版在售款悄悄套到旧车上。
                    if year and color and edition:
                        result=await self.hass.async_add_executor_job(functools.partial(fetch_market_picture,model,year,reev=self.reev,color=color,edition=edition))
                        url=result.get("url") or ""
                except Exception as err:  # noqa: BLE001
                    log.debug("公开整车素材未就绪: %s",type(err).__name__)
            if not url:
                code = response.get("code") if isinstance(response, dict) else None
                log.warning("车辆外观图接口未返回 HTTPS 图片地址 (code=%s)", code)
                return self.car_picture_url

            self.car_picture_url = url
            self._car_picture_refresh_at = now + CAR_PICTURE_REFRESH_SECONDS
            return self.car_picture_url

    def invalidate_car_picture_url(self) -> None:
        """清掉外观图元数据缓存 —— 图片下载失败(如签名 URL 过期)时调用, 下次会重新取地址。"""
        self._car_picture_refresh_at = 0.0

    # ── 数据刷新 ──
    @property
    def app_frame_in_flight(self) -> bool:
        pending = self._app_pending_frame
        return pending is not None and not pending.is_set()

    async def async_app_refresh(self) -> None:
        """Join a scheduled read or use the regular coordinator without slow extras."""
        pending = self._app_pending_frame
        if pending is not None and not pending.is_set():
            await pending.wait()
            return
        self._app_quick_task = asyncio.current_task()
        try:
            await self.async_refresh()
        finally:
            self._app_quick_task = None

    async def _async_update_data(self) -> dict[str, Any]:
        # A phone can ask for a frame while HA is already fetching it. Release
        # readers as soon as the VIN-checked frame is published, including
        # failure/cancellation paths so a phone cannot be left hanging.
        pending = self._app_pending_frame = asyncio.Event()
        try:
            return await self._collect_update()
        finally:
            pending.set()
            if self._app_pending_frame is pending:
                self._app_pending_frame = None

    async def _collect_update(self) -> dict[str, Any]:
        """一轮轮询。分三种结局:

        * 正常 → 返回新数据
        * **服务端说会话失效** → 抛 `ConfigEntryAuthFailed`, HA 会弹出「重新认证」
          (用户只需再收一次短信验证码, 不用删集成重装)
        * 其它失败(网络抖动/接口临时 5xx) → **保留上一份数据**, 只把原因记在
          `session_problem` 里 —— 实体不该因为一次轮询失败就全部变 unavailable
        """
        self._apply_options()
        t0 = time.monotonic()
        if time.time() < self._waf_blocked_until:
            # Manual refresh and newly attached vehicles must respect the same
            # deadline without extending it or registering a phantom sample.
            self.car_state_problem = WAF_NOTICE
            self._adapt_poll_interval()
            return self._build_result()
        if self._waf_blocked_until:
            # Restore the regular cadence even if the first renewal after the
            # cooldown fails before reaching the frame reader.
            self._waf_blocked_until = 0.0
            self._adapt_poll_interval()
        archive = getattr(self, "sync_archive", None)
        # Another car can recover the shared archive before this entry has
        # registered its VIN. This entry still needs its own scoped identifier.
        if archive is not None and (not archive.ready or not self.sync_vehicle_id) and (
                archive.ready or t0 >= getattr(self, "_archive_retry_at", 0)):
            self._archive_retry_at = t0 + 60
            try:
                if not archive.ready:
                    await self.hass.async_add_executor_job(archive.run, "recover")
                self.sync_vehicle_id = await self.hass.async_add_executor_job(
                    archive.run, "ensure_vehicle", self.vin,
                    str(self.entry.data.get("car_nickname") or ""), self.entry.entry_id, "")
            except Exception as err:  # archive remains optional to HA operation
                archive.error=type(err).__name__
                archive.ready=False
        try:
            try:
                result = await self._collect()
            except WAFBlockedError:
                self._pause_for_waf(vehicle_list=True)
                result = self._build_result()
            except ConfigEntryAuthFailed:
                raise
            except Exception as err:  # noqa: BLE001
                sync_archive = getattr(self, "sync_archive", None)
                if sync_archive is not None and sync_archive.ready:
                    try:
                        await self.hass.async_add_executor_job(sync_archive.run,"add_capture_event",
                            getattr(self,"sync_vehicle_id",""),{"event":"poll_failed","occurred_at_ms":int(time.time()*1000),
                            "origin":"leapmotor_cloud","request_result":"failure","status":type(err).__name__,
                            "sampling_interval_seconds":int(self.update_interval.total_seconds()) if self.update_interval else None},
                            self.vin or "")
                    except Exception: pass
                if is_auth_error(getattr(self, "_last_resp", None)):
                    self.session_problem = "账号会话已过期, 需要重新登录(发送短信验证码即可)"
                    raise ConfigEntryAuthFailed(self.session_problem) from err
                self.session_problem = f"本轮刷新失败: {str(err)[:160]}"
                if self.data:
                    log.warning("轮询失败, 沿用上一份数据: %s", err)
                    return {**self.data, "session_problem": self.session_problem}
                raise UpdateFailed(str(err)) from err
        finally:
            # 官方充电记录(App 1.23.05): 低频只读同步, 失败不影响本轮轮询。
            official = getattr(self, "official_charges", None)
            if official is not None and self.charges is not None and time.time() >= self._waf_blocked_until:
                try:
                    if official.due():
                        self.hass.async_create_task(self.async_sync_official_charges())
                except Exception:  # noqa: BLE001 - 同步调度失败不应影响车况轮询
                    pass
            # 诊断用: 请求本身约 0.2 秒; 这里常年几十秒说明网络层在等超时/重试(不是 HA 线程池)
            self.last_cycle_seconds = time.monotonic() - t0
            if self.last_cycle_seconds > 60:
                log.warning("本轮轮询耗时 %.0f 秒(请求本身约 0.2 秒; 多半在等网络超时/重试)",
                            self.last_cycle_seconds)
        return result

    # ---- 官方充电记录(App 1.23.05; 低频只读, 只补充电账本) ----
    def sync_official_account(self) -> None:
        """Immediately withdraw old evidence when HA installs a different login."""
        from .official_charge import OfficialChargeStore, official_cache_scope

        store = getattr(self, "official_charges", None)
        if store is None:
            return
        scope = official_cache_scope(self.session.account_id, self.vin)
        if scope == store.account_scope:
            return
        self.official_charges = OfficialChargeStore(
            self.hass, self.vin, account_scope=scope, store=store._store)
        recorder = self.charges
        recorder.account_scope = scope
        recorder.clear_official()
        if recorder.history_index is not None:
            recorder.history_index.restrict_official(scope, False, {s["id"] for s in recorder.sessions})

    async def async_sync_official_charges(self, *, force: bool = False) -> dict[str, Any]:
        """同步官方充电逐笔明细与年度统计, 并把官方充入电量并入本地充电账本。

        - 只读云端, 失败不抛异常(返回 error 字段), 不影响轮询。
        - 首次调用或距上次成功超过 `SYNC_MIN_INTERVAL_SECONDS` 才真正请求。
        - 官方明细只覆盖近三个月; 更早的历史仍以本地记录/估算为准。
        """
        from .official_charge import fetch_snapshot

        store = getattr(self, "official_charges", None)
        recorder = getattr(self, "charges", None)
        if store is None or recorder is None:
            return {"skipped": "not_ready"}
        async with self._official_charge_lock:
            store = self.official_charges
            if not store.account_scope:
                return {"skipped": "account_unknown"}
            now = time.time()
            if not force and not store.due(now):
                return {"skipped": "not_due", "fetched_at": store.fetched_at}
            try:
                snapshot = await self.hass.async_add_executor_job(
                    fetch_snapshot, self.client, self.vin)
            except Exception as err:  # noqa: BLE001
                if store is not self.official_charges:
                    return {"skipped": "account_changed"}
                store.last_error = f"同步失败: {type(err).__name__}"
                store._save()
                return {"error": store.last_error}
            if store is not self.official_charges:
                return {"skipped": "account_changed"}
            records = store.apply_snapshot(snapshot)
            if store.available:
                matches = store.match(recorder.sessions)
                changed = recorder.apply_official(matches)
            else:
                # 当前作用域看不到官方数据: 清掉可能残留的绑定,
                # 避免把上一个账号/上一次同步的车主私密数据展示给现在的账号。
                matches = {}
                changed = recorder.clear_official()
                if recorder.history_index is not None:
                    recorder.history_index.restrict_official(
                        store.account_scope, False, {s["id"] for s in recorder.sessions})
            if snapshot.get("error"):
                # 部分失败时 30 分钟后再试, 不要等满同步周期。
                from .official_charge import SYNC_MIN_INTERVAL_SECONDS
                store.fetched_at = now - (SYNC_MIN_INTERVAL_SECONDS - 1800)
                store._save()
            log.debug("官方充电记录同步: 明细 %d 条, 匹配本地 %d 条(变更 %d), error=%s",
                      len(records), len(matches), changed, snapshot.get("error"))
            return {
                "records": len(records),
                "matched": len(matches),
                "changed": changed,
                "error": snapshot.get("error"),
                "available": store.available,
                "scope": "",
            }

    async def _collect(self, account_retried: bool = False) -> dict[str, Any]:
        self._last_resp = None
        from .account_runtime import async_renew, async_refresh_account

        await async_renew(self)
        # 车辆信息(VIN/授权指令/能力)是**静态的**, 存一次就够 —— 没必要每轮都去拉,
        # 而拉列表用的是账号 token(6 小时就过期)。少依赖它 = 会话过期后还能多干活。
        if self.vehicle is not None:
            await self._refresh_car_data()
            return self._build_result()
        list_revision = self._auth_revision
        try:
            vehicles = await self.hass.async_add_executor_job(self.client.get_vehicle_list)
        except WAFBlockedError:
            raise
        except Exception as err:  # noqa: BLE001
            # 车端 token 赶在续期节流窗口里过期 → 立刻强制续期一次再重试, 避免"失明"十几分钟
            expired = token_expiry(self.session.car_token) < time.time() + 60
            if expired:
                log.warning("车端 token 已过期, 立即强制续期(跳过节流)")
                if await async_renew(self, force=True, observed_revision=list_revision):
                    vehicles = await self.hass.async_add_executor_job(self.client.get_vehicle_list)
                else:
                    raise
            else:
                raise
        for v in vehicles:
            if self.vin and str(v.vin).upper() == self.vin.upper():
                self.vehicle = v
                break
        if self.vehicle is None:
            if vehicles:
                self.session_problem = "已绑定车辆当前不在账号车辆列表中；保留原 VIN 和历史数据"
                raise RuntimeError(f"账号车辆列表中找不到已绑定 VIN {self.vin[-6:]}")
            # 列表为空时**回原接口看一次原因** —— 账号会话失效就是在这里暴露的
            # (get_vehicle_list 只返回列表, 把错误码吞掉了)
            raw = await self.hass.async_add_executor_job(
                self.client.global_call, EP_VEHICLE_LIST)
            if is_waf_blocked(raw):
                raise WAFBlockedError()
            self._last_resp = raw
            if is_auth_error(raw):
                # ★ 账号 token 过期**不再等于必须短信重登**: 先用 refreshToken 免短信续期
                #   (实测 `getnewtoken` code=200; 哪怕 token 已过期也能救回)
                if not account_retried and await async_refresh_account(
                        self, force=True, observed_revision=list_revision):
                    return await self._collect(account_retried=True)
                if self._car_token_alive():
                    # 账号会话死了, 但**车端 token 还能用** —— 车况/控车都走车端接口,
                    # 所以照常干活, 只提醒用户尽快重新认证(实测能多撑约 2 小时)。
                    log.warning("账号会话已过期, 但车端 token 仍有效, 继续提供服务")
                    self.session_problem = (
                        "账号会话已过期(车端 token 仍有效, 还能用约 "
                        f"{int(self._car_token_left() / 60)} 分钟) —— "
                        "请尽快在集成里点「重新认证」")
                    await self._warn_expired()
                    return await self._refresh_car_data_and_return()
                self.session_problem = "账号会话已过期, 需要重新登录(发送短信验证码即可)"
                raise ConfigEntryAuthFailed(self.session_problem)
            raise RuntimeError(
                f"账号下没有可用车辆: {str(raw.get('message') or raw)[:120]}"
                if isinstance(raw, dict) else "账号下没有可用车辆")
        self.session_problem = ""
        self.car_state_problem = ""
        await self._refresh_car_data()      # 内部会重算轮询档位
        return self._build_result()

    async def _refresh_car_data(self) -> None:
        """拉车端数据。**车况帧是唯一每轮都拉的请求**, 其余按需。

        取数策略(依据: 官方 App 6 秒轮询的只有车况接口, 里程/能耗/车图都是"进页面才拉"):
          * **车况帧**: 默认行驶 15s / 停车 60s / 出发提速 15s(见 `_adapt_poll_interval`)——
            行程记录的唯一必需请求
          * **里程 / 能耗 / 配置**: 行驶中一律跳过; 停车时每 >= `HEAVY_REFRESH_SECONDS` 拉一次
          * **驻车照片**: 只在"启动首次 / 新泊车事件 / 总里程较上次取照片时已变化 / 手动刷新"时拉
            —— 照片只在泊车那一刻拍一次并异步上传, 重复请求只会拿回同一张;
            用响应里的 `uploadTime` 判断**是否真的换了新照片**(见 `client.chassis_info`),
            没换就在窗口期内重试几次, 仍没有则标记「待补」交给下一个重数据周期。

        注意: **不再有"账号会话快到期"的提前提醒** —— 账号 token 有免短信续期
        通道(refreshToken 不轮换、可无限续, 见 `_account_refresh_if_needed`), 提前吓唬用户
        纯属噪音; 现在只在**强制续期也失败、且车端被服务端拒收**时才提醒(见 `_warn_expired`)。
        """
        now = time.time()

        # ── 车况帧(每轮必拉)──
        #
        # 两个坑(深夜实测踩到):
        #   1. `get_car_state` 对"被服务端拒收/没有 signalMap"的响应**不抛异常**,
        #      而是回一个**空 CarState** —— 直接赋值会把好数据覆盖成一片 null
        #      (表现为: 电量/续航/位置全变 unknown, 日志里却什么都没有)。
        #   2. 服务端会**不定时把签名材料换掉**(连续观测定性: 每天约 40 次
        #      首拉被 `302010205` 拒签, 换一次车端 token 后重试**必成功**; 与 HA 重启
        #      无关 —— 09-29 零重启那天也有 59 次)。换 token 是签名族错误的唯一解药。
        # 所以: 空结果重试一次 —— **只有签名族错误才换 token**(`is_signature_error`),
        # 网络抖动/未知错误码原样重试即可: 换 token 对它们是白费请求, 还会让别处的
        # 会话失效(单账号单会话)。两次都拿不到就**沿用上一份**, 并把原因写进
        # `car_state_problem`(会出现在「会话状态」传感器上, 不再静默)。
        state = None
        why = "未知原因"
        waf_blocked = False
        for attempt in (1, 2):
            if time.time() < getattr(self, "_waf_blocked_until", 0):
                # Another vehicle on this account has already received a block page.
                self._adapt_poll_interval()
                return
            request_revision = self._auth_revision
            code = None
            try:
                state = await self.hass.async_add_executor_job(
                    self.client.get_car_state, self.vin)
            except Exception as err:  # noqa: BLE001
                state, why = None, f"{type(err).__name__}: {err}"
            else:
                if getattr(state, "waf_blocked", False):
                    waf_blocked = True
                    break
                if state is not None and state.raw:
                    break
                code = getattr(state, "resp_code", None)
                why = f"响应里没有 signalMap(code={code})"
                if is_rate_limited({"code": code}):
                    self._enter_rate_limit("车况接口返回风控/限流提示")
                    break
            if attempt == 1:
                if is_signature_error({"code": code}):
                    log.warning("车况拉取为空(%s), 换一次车端 token 后重试", why)
                    try:
                        from .account_runtime import async_renew
                        await async_renew(self, force=True, observed_revision=request_revision)
                    except (ConfigEntryAuthFailed, UpdateFailed):
                        # Do not probe a different route or retry a rejected session.
                        raise
                    except Exception as err:  # noqa: BLE001
                        log.warning("重试前换 token 异常: %s", type(err).__name__)
                else:
                    log.warning("车况拉取为空(%s), 原样重试一次(不换 token)", why)
        # 保留原来的两次读取和签名续期；只有从未正常读过的 T03 才尝试国内区域路由。
        compatibility_limited = False
        if (not waf_blocked and not (state is not None and state.raw)
                and str(self.session.car_type or "").strip().upper() == "T03"):
            try:
                compatibility = await self.hass.async_add_executor_job(
                    self.client.try_t03_car_state, self.vin, code)
            except Exception as err:  # noqa: BLE001  兼容尝试失败不能打断现有轮询
                log.warning("T03 车况兼容读取未完成: %s", type(err).__name__)
            else:
                if compatibility is not None:
                    if getattr(compatibility, "waf_blocked", False):
                        waf_blocked = True
                    elif compatibility.raw:
                        state = compatibility
                    else:
                        why += f"; T03 兼容读取未取得有效车况(code={compatibility.resp_code})"
                        if is_rate_limited({"code": compatibility.resp_code}):
                            self._enter_rate_limit("T03 车况兼容接口返回风控/限流提示")
                            compatibility_limited = True
        if waf_blocked:
            self._pause_for_waf(vehicle_list=False)
            state = None
        sync_archive = getattr(self, "sync_archive", None)
        # A failed poll must never associate an earlier observation with a new frame.
        self._sync_last_observation_id = ""
        if (state is not None and any(
                reported and str(reported).strip().upper() != str(self.vin).strip().upper()
                for reported in (getattr(state, "vin", ""), getattr(state, "source_vin", "")))):
            if sync_archive is not None and sync_archive.ready:
                try:
                    await self.hass.async_add_executor_job(sync_archive.run,
                        "add_capture_event", getattr(self,"sync_vehicle_id",""),
                        {"event":"poll_failed","occurred_at_ms":int(time.time()*1000),
                         "origin":"leapmotor_cloud","status":"rejected","business_code":"vehicle_conflict"}, self.vin or "")
                except Exception as err:  # noqa: BLE001
                    log.warning("记录脱敏车辆冲突事实失败: %s", type(err).__name__)
            state = None
            why = "响应 VIN 与绑定车辆不符"
        if state is not None and state.raw:
            received_at = int(time.time() * 1000)
            # Archive the native allowlisted payload before business normalization/recording.
            # Archive errors are fail-open: regular HA state and controls continue normally.
            if sync_archive is not None and sync_archive.ready:
                try:
                    native_vin = str(getattr(state, "source_vin", "") or getattr(state, "vin", "") or "").strip().upper()
                    if native_vin and native_vin != str(self.vin).strip().upper():
                        raise ValueError("vehicle_conflict")
                    timestamps = dict(getattr(state, "source_timestamps", {}) or {})
                    self._sync_last_observation_id = await self.hass.async_add_executor_job(
                        sync_archive.run, "ingest", getattr(self,"sync_vehicle_id",""),
                        getattr(state, "raw_layout", "signal_map"),
                        getattr(state, "native_raw", state.raw), timestamps,
                        received_at, getattr(state, "coordinate_system", "unknown"),
                        int(self.update_interval.total_seconds()) if self.update_interval else None,
                        self.vin)
                except Exception as err:  # noqa: BLE001
                    if isinstance(err, ValueError) and str(err) == "vehicle_unavailable":
                        self.sync_vehicle_id = ""  # Re-register this VIN on the next poll.
                        log.warning("原始档案车辆不匹配，本次跳过归档")
                    elif isinstance(err, ValueError) and str(err) == "vehicle_conflict":
                        try:
                            await self.hass.async_add_executor_job(sync_archive.run, "add_capture_event",
                                getattr(self,"sync_vehicle_id",""),{"event":"poll_failed","occurred_at_ms":int(time.time()*1000),"origin":"leapmotor_cloud","status":"rejected","business_code":"vehicle_conflict"},
                                self.vin or "")
                        except Exception: pass
                    else:
                        sync_archive.error = type(err).__name__
                        sync_archive.ready = False
                        log.warning("原始同步档案写入失败(不影响车况): %s", type(err).__name__)
            self.state = state
            self.app_received_at = received_at
            if self._sync_last_observation_id and (clock := getattr(self, "app_sample_clock", None)):
                try:
                    clock.observe(state, received_at)
                except (AttributeError, TypeError, ValueError, OverflowError):
                    # Optional phone metadata must never break HA's state or recorders.
                    pass
            self.car_state_problem = ""
            self._note_reev()
            if pending := getattr(self, "_app_pending_frame", None):
                pending.set()
            if getattr(self, "fuel_days", None) is not None:
                try:
                    self.fuel_days.process(state, reev=self.reev, now=now)
                except Exception as err:  # noqa: BLE001
                    log.warning("行车耗油记录处理失败: %s",type(err).__name__)
            if getattr(self, "charges", None) is not None:
                try:
                    before = self._sync_group_marker("charge")
                    self.charges.process(state, now=now)
                    await self._sync_associate_live_record("charge", now, before)
                except Exception as err:  # noqa: BLE001
                    log.warning("驻车充电记录处理失败: %s", type(err).__name__)
            # 车况拉到了 = 会话是活的: 顺手清掉历史会话提醒(老版本留下的"快到期"通知,
            # 或已恢复后残留的"已过期"通知), 并把提醒标记复位。
            await self._clear_stale_session_notices()
        else:
            if not waf_blocked:
                self.car_state_problem = f"车况未取到({why})"
                log.warning("本轮没取到车况, 沿用上一份数据: %s", why)
            if sync_archive is not None and sync_archive.ready:
                try:
                    await self.hass.async_add_executor_job(
                        sync_archive.run, "add_capture_event", getattr(self, "sync_vehicle_id", ""),
                        {"event":"poll_failed", "occurred_at_ms":int(time.time()*1000),
                         "origin":"leapmotor_cloud", "request_result":"no_valid_frame",
                         "business_code":"waf_blocked" if waf_blocked else getattr(state, "resp_code", None),
                         "sampling_interval_seconds":int(self.update_interval.total_seconds()) if self.update_interval else None},
                        self.vin or "")
                except Exception as err:
                    log.warning("同步采集失败事实写入失败: %s", type(err).__name__)

        # ── 新泊车事件 → 打开照片重试窗口(照片此刻刚拍, 可能还没上传完)──
        cur_state = self.state.vehicle_state if self.state else None
        if self._prev_vehicle_state == "driving" and cur_state == "parked":
            self._photo_retry_until = now + PHOTO_RETRY_WINDOW_SECONDS
            self._photo_pending = True
            # 短停快档: 行程刚结束的一段时间内继续用快档, 便于抓住"短停再出发"
            self._photo_retry_count = 0          # 新一轮"等上传": 退避从头开始
            short = int(self.entry.options.get(CONF_SHORT_STOP_SECONDS,
                                               DEFAULT_SHORT_STOP_SECONDS) or 0)
            self._short_stop_until = (now + short) if short > 0 else 0.0
            log.debug("检测到新泊车事件 -> 照片重试窗口 %ds; 短停快档 %s",
                      PHOTO_RETRY_WINDOW_SECONDS,
                      ("%ds" % short) if short else "已关闭")
        if cur_state:
            self._prev_vehicle_state = cur_state

        # ── 重数据(里程/能耗/配置): 行驶中跳过, 停车时每 >=600s ──
        #    (轻量首轮刷新期间一律跳过 —— 见 light_first_refresh 的说明)
        driving = bool(self.state and (
            self.state.vehicle_state == "driving" or (self.state.get("speed") or 0) > 0))
        # Phone-initiated reads still run archive, trip and charging processing.
        # Leave photos/energy/config due for HA's next periodic update.
        quick_task = getattr(self, "_app_quick_task", None)
        quick = quick_task is not None and quick_task is asyncio.current_task()
        if (not quick and not self.light_first_refresh and not compatibility_limited
                and time.time() >= getattr(self, "_waf_blocked_until", 0)):
            # 重数据(里程/能耗/配置)有**自己的节奏**(`HEAVY_REFRESH_SECONDS`), 与轮询档位无关:
            # 短停快档/出发提速时轮询会切换为行程采样间隔, 但这些数据在 10 分钟内几乎不变 ——
            # 跟着高频拉纯属浪费(它们还会顺带触发 HA 的写库与前端刷新)。
            if self._last_heavy == 0.0 or (not driving
                                          and now - self._last_heavy >= HEAVY_REFRESH_SECONDS):
                self._last_heavy = now
                await self._refresh_heavy()

            # ── 驻车照片(按需 + 迟到兜底)──
            if self._photo_due(self.state, now):
                await self._refresh_photo(self.state, now)

        # ── 行程记录: 把这一帧喂给记录器(状态机/记账/轨迹都在里面)──
        if self.trips is not None and self.state is not None:
            try:
                async with self.trips.transition_lock:
                    try:
                        await self._async_expire_trip(now)
                    except Exception as err:
                        # A deferred write failure must not stop the in-memory
                        # recorder from seeing a fresh frame in this same poll.
                        log.warning("行程账本待重试: %s", type(err).__name__)
                    before = self._sync_group_marker("trip")
                    accepted = self.trips.process(self.state, now=now, reev=self.reev,
                                                  c10=is_c10(getattr(self.vehicle, "car_type", "") or
                                                             getattr(self.session, "car_type", ""),
                                                             getattr(self.vehicle, "series_name", "")),
                                                  frame_received=state is not None and bool(state.raw))
                    await self._sync_associate_live_record("trip", now, before, include_observation=accepted)
            except Exception as err:  # noqa: BLE001
                log.warning("行程记录处理异常: %s", err)
            # 存储占用统计: 给"行程统计"传感器的属性用(内部 60 秒缓存, 这里 5 分钟刷一次即可)
            if now - self._trips_usage_at >= TRIPS_USAGE_REFRESH_SECONDS:
                self._trips_usage_at = now
                try:
                    await self.trips.async_store_usage()
                except Exception as err:  # noqa: BLE001
                    log.debug("行程存储占用统计失败: %s", err)

        # ── 轮询档位: 每轮都要重算(以前只在首轮算, 导致"行驶中提速"从未生效)──
        if getattr(self, "charges", None) is not None:
            before = self._sync_group_marker("charge")
            self.charges.expire(now)
            if before != self._sync_group_marker("charge"):
                await self._sync_associate_live_record("charge", now, before)
        self._adapt_poll_interval()

    async def async_watch_trip_timeout(self) -> None:
        while True:
            try:
                async with self.trips.transition_lock:
                    await self._async_expire_trip(time.time())
            except Exception as err:  # noqa: BLE001
                log.warning("行程失联收尾失败: %s", type(err).__name__)
            await asyncio.sleep(15)

    async def _async_expire_trip(self, now: float) -> None:
        if self.trips is None:
            return
        before = self._sync_group_marker("trip")
        if self.trips.expire(now):
            await self._sync_associate_live_record("trip", now, before, include_observation=False)
            self.async_update_listeners()
        elif self.trips.has_pending_sync:
            await self.trips.async_sync_pending(self.sync_archive, self.sync_vehicle_id, hass=self.hass)

    async def async_end_trip(self, trip_id: str) -> bool:
        if self.trips is None or self.trips.vin != self.vin:
            return False
        async with self.trips.transition_lock:
            now = time.time()
            before = self._sync_group_marker("trip")
            if not self.trips.finish_current(trip_id, self.state, now):
                return False
            await self.async_commit_trip_end(trip_id, now, before)
            return True

    async def async_commit_trip_end(self, trip_id: str, now: float, before) -> None:
        """Shared by HA card and paired phone, while holding the recorder lock."""
        if trip_id != before[0]:
            raise ValueError("conflict")
        await self._sync_associate_live_record("trip", now, before, include_observation=False)
        self.async_update_listeners()

    def _sync_group_marker(self, kind: str) -> tuple[str | None, str | None]:
        recorder = getattr(self, "trips" if kind == "trip" else "charges", None)
        if recorder is None:
            return None, None
        active = getattr(recorder, "_active" if kind == "trip" else "active", None)
        completed = getattr(recorder, "trips" if kind == "trip" else "sessions", [])
        identity = (lambda item: item.id) if kind == "trip" else (lambda item: item.get("id"))
        return identity(active) if active else None, identity(completed[-1]) if completed else None

    async def _sync_associate_live_record(self, kind: str, now: float, before=None, *, include_observation: bool = True) -> None:
        """Publish actual recorder transitions; never guess membership by a time window."""
        archive = getattr(self, "sync_archive", None)
        oid = (getattr(self, "_sync_last_observation_id", "") or None) if include_observation else None
        recorder = getattr(self, "trips" if kind == "trip" else "charges", None)
        if recorder is None:
            return
        active = getattr(recorder, "_active" if kind == "trip" else "active", None)
        completed = getattr(recorder, "trips" if kind == "trip" else "sessions", [])
        identity = (lambda item: str(item.id)) if kind == "trip" else (lambda item: str(item.get("id") or ""))
        groups = [(active, True)] if active is not None and oid else []
        if before is not None:
            previous_active, previous_tail = before
            for item in reversed(completed):
                rid = identity(item)
                if rid == previous_tail:
                    break
                groups.append((item, False))
            # A recorder may replace the active session while completing an old one.
            if previous_active and all(identity(item) != previous_active for item, _ in groups):
                item = next((item for item in reversed(completed) if identity(item) == previous_active), None)
                if item is not None and previous_active != previous_tail:
                    groups.append((item, False))
        links = []
        for item, recording in groups:
            if kind == "trip":
                started, ended = item.started_at, item.ended_at
                partial = item.frozen or item.approx_time
            else:
                started, ended = item.get("started_at"), item.get("ended_at")
                partial = item.get("partial", False)
            phase = "recording" if recording else "partial" if partial else "completed"
            links.append((identity(item), oid, phase,
                          int(float(started)*1000) if started else None,
                          int(float(ended)*1000) if ended else None))
        vehicle_id = getattr(self, "sync_vehicle_id", "")
        if kind == "trip" and hasattr(recorder, "async_sync_pending"):
            await recorder.async_sync_pending(archive, vehicle_id, links, hass=self.hass)
            return
        if archive is None or not archive.ready:
            return
        for link in links:
            try:
                await self.hass.async_add_executor_job(
                    archive.run, "associate_observation", vehicle_id, kind, *link, self.vin)
            except Exception as err:  # archive failure does not affect HA recording/control
                if isinstance(err, ValueError) and str(err) == "vehicle_unavailable":
                    self.sync_vehicle_id = ""
                    log.warning("分组档案车辆不匹配，本次跳过关联")
                    break
                archive.error = type(err).__name__
                archive.ready = False
                log.warning("同步分组关联失败(保留车况与记录): %s", type(err).__name__)
                break

    async def _refresh_heavy(self) -> None:
        """里程 / 能耗 / 配置 —— 变化慢, 只按需拉(见 `_refresh_car_data` 的说明)。

        取数优化:
          * **三个请求并发**(原来串行 ~0.85s → 现在约等于最慢的一个 ~0.3s);
          * **去掉一个重复请求**: `mileage/energy/detail` 带时间窗口时会同时返回
            `totalmileage` / `deliveryDays`(与不带窗口的调用同一个端点), 所以
            原来那次额外的 `get_mileage_detail` 是多余的 —— 直接省掉。
        """
        import asyncio

        async def _call(fn, *args):
            try:
                r = await self.hass.async_add_executor_job(fn, *args)
                return (r.get("data") or {}) if isinstance(r, dict) else {}
            except Exception as err:  # noqa: BLE001
                log.debug("%s 失败: %s", getattr(fn, "__name__", fn), err)
                return {}

        jobs = [
            _call(self.client.get_car_config, self.vin),        # 充电计划/车辆配置
            _call(self.client.get_energy_rank, self.vin),       # 百公里能耗 + 排名 + 周明细
            _call(self.client.get_mileage_range, self.vin, 7),  # 近 7 天(含总里程/交付天数)
        ]
        if self.reev:
            # 增程车才有意义(纯电车这接口没数据)
            jobs.append(_call(self.client.get_plug_energy, self.vin))
        results = await asyncio.gather(*jobs)
        config = results[0] or {}
        energy = results[1] or {}
        mileage_raw = results[2] or {}
        if len(results) > 3:
            plug = results[3] or {}
            if plug:
                self._plug_energy = plug

        # ⚠️ 只在**取到**时才覆盖: 每个 `_call` 在异常时返回 `{}` —— 无条件赋值会把上一次
        # 的好数据洗成空, 于是「百公里能耗/交付天数/总里程」等传感器在云端偶发抽风时变成
        # unknown(即"某些时候实体未知")。保留上一份, 下一轮自然会补上。
        if config:
            self._config = config
            self._charge_plan = ((config.get("config") or {}) if isinstance(config, dict) else {}).get("3") or {}
        if mileage_raw:
            self._mileage = {**mileage_raw, "mileage7": mileage_raw}
        if energy:
            self._energy = energy
        self._save_heavy()          # 快照落盘(重启后能先亮出上次的值)

        # ── 官方逐日能耗(getEC): 缓慢补拉缺的日子 ──
        # 刚升级时缓存是空的, 卡片按需路径会补大头; 这里每轮重数据周期再补几天兜底,
        # 保证"不点卡片也能把历史补齐"。失败的日有 1 小时重试间隔, 不会死磕。
        if getattr(self, "daily_energy_v1", None) is not None:
            try:
                await self.ensure_energy_days_v1(7, budget=ENERGY_FETCH_BUDGET_HEAVY)
            except Exception:  # noqa: BLE001
                log.debug("daily energy v1 background refresh failed", exc_info=True)
        elif self.energy_days is not None:
            try:
                await self.ensure_energy_days(7, budget=ENERGY_FETCH_BUDGET_HEAVY)
            except Exception as err:  # noqa: BLE001
                log.debug("官方逐日能耗补拉失败(忽略): %s", err)

    def _photo_due(self, st, now: float) -> bool:
        """现在该不该去取驻车照片(按需, 不是每轮)。

        触发条件(与"不白问"的取舍):
          * 启动后还没拿到过地址;
          * 用户手动刷新;
          * **新泊车事件后的窗口内** —— 车端拍照是异步上传的, 所以停车后一段时间里
            按**递增退避**重试(15s→30s→60s→120s→300s): 头几次试得快(照片通常秒级到),
            之后越试越慢(车端迟迟不传时快速收敛, 不再浪费请求);
          * 总里程变了(说明车又动过, 可能拍了新照片)。

        速度上限由**车端**决定: 它什么时候传完我们才知道 —— 窗口给足 15 分钟是为了"不错过",
        退避是为了"不白问"; 拿到新的 uploadTime 会立即把窗口关掉(见 `_refresh_photo`)。
        """
        if self._photo_force:
            return True
        if not self.parking_url:
            return True                                   # 启动后还没拿到过
        if now < self._photo_retry_until:
            # 窗口内: 按递增退避决定这一轮要不要试
            idx = min(self._photo_retry_count, len(PHOTO_RETRY_STEPS) - 1)
            if now - self._photo_last_try >= PHOTO_RETRY_STEPS[idx]:
                return True
        odo = st.get("odometer") if st is not None else None
        if odo is not None and self._photo_odo is not None and odo != self._photo_odo:
            return True                                   # 车又动过 -> 可能拍了新照片
        return False

    async def _refresh_photo(self, st, now: float) -> None:
        """取驻车照片。以 `uploadTime` 判断是否换了新照片 —— 这是"迟到兜底"的核心。"""
        self._photo_last_try = now
        self._photo_force = False
        self._photo_retry_count += 1
        try:
            info = await self.hass.async_add_executor_job(self.client.chassis_info, self.vin)
        except Exception as err:  # noqa: BLE001
            log.debug("获取驻车照片失败: %s", err)
            return
        if is_rate_limited(info.get("raw") if isinstance(info, dict) else None):
            self._enter_rate_limit("驻车照片接口返回风控/限流提示")
            return
        url = str(info.get("url") or "")
        upload = int(info.get("upload_time_ms") or 0)
        if url:
            self.parking_url = url
            if upload > self._photo_upload_ms:
                if self._photo_upload_ms:
                    log.debug("驻车照片已更新(uploadTime %s -> %s)", self._photo_upload_ms, upload)
                self._photo_upload_ms = upload
                self._photo_pending = False
                self._photo_retry_until = 0.0
                self._photo_upload_ms_acc = upload
                self._photo_retry_count = 0
            else:
                # 地址有了, 但内容还是上一张 -> 车端可能还在上传
                self._photo_pending = True
                if now >= self._photo_retry_until:
                    self._photo_retry_until = now + PHOTO_RETRY_WINDOW_SECONDS
        else:
            log.debug("驻车照片地址为空(车端可能还没上传完)")
            self._photo_pending = True
            if now >= self._photo_retry_until:
                self._photo_retry_until = now + PHOTO_RETRY_WINDOW_SECONDS
        if st is not None:
            self._photo_odo = st.get("odometer")
        self._save_heavy()      # 照片地址/uploadTime 也进快照(重启后直接亮出上次的地址)

    def force_photo_refresh(self) -> None:
        """「刷新车况」按钮: 强制重取一次照片与重数据(不管节流)。"""
        self._photo_force = True
        self._last_heavy = 0.0

    def _pause_for_waf(self, *, vehicle_list: bool) -> None:
        """Block collection across this login. Only a list block prevents verifying history grants."""
        until = time.time() + RATE_LIMIT_COOLDOWN_SECONDS
        context = getattr(self, "_auth_context", None)
        if context is not None:
            context.waf_blocked_until = max(context.waf_blocked_until, until)
            if vehicle_list:
                context.rate_limited_until = max(context.rate_limited_until, until)
        for peer in tuple(context.coordinators) if context is not None else (self,):
            peer._waf_blocked_until = max(peer._waf_blocked_until, until)
            if vehicle_list:
                peer._rate_limited_until = max(peer._rate_limited_until, until)
            peer.car_state_problem = WAF_NOTICE
            peer._adapt_poll_interval()
        log.warning("%s请求被拦截，暂停采集 %d 秒", "车辆列表" if vehicle_list else "车况",
                    RATE_LIMIT_COOLDOWN_SECONDS)

    def _enter_rate_limit(self, why: str) -> None:
        """命中限流/风控 -> 退避一段时间(期间用慢档), 并写在诊断属性里。"""
        now = time.time()
        context = getattr(self, "_auth_context", None)
        if context is not None:
            until = max(context.rate_limited_until, now + RATE_LIMIT_COOLDOWN_SECONDS)
            context.rate_limited_until = until
            peers = tuple(context.coordinators)
        else:
            until = max(self._rate_limited_until, now + RATE_LIMIT_COOLDOWN_SECONDS)
            peers = (self,)
        if now < self._rate_limited_until and all(peer._rate_limited_until >= until for peer in peers):
            return
        for peer in peers:
            peer._rate_limited_until = until
            if peer is not self:
                peer.car_state_problem = (f"同一账号疑似被限流/风控, 已退避 "
                                          f"{RATE_LIMIT_COOLDOWN_SECONDS // 60} 分钟")
                peer._adapt_poll_interval()
        self.car_state_problem = (f"疑似被限流/风控, 已退避 "
                                  f"{RATE_LIMIT_COOLDOWN_SECONDS // 60} 分钟({why})")
        log.warning("疑似被限流/风控 -> 轮询退避 %d 秒: %s", RATE_LIMIT_COOLDOWN_SECONDS, why)

    def _build_result(self) -> dict[str, Any]:
        return {
            "vehicle": self.vehicle,
            "config": getattr(self, "_config", {}) or {},
            "charge_plan": self._effective_charge_plan(),
            "mileage": getattr(self, "_mileage", {}) or {},
            "energy": getattr(self, "_energy", {}) or {},
            "plug_energy": getattr(self, "_plug_energy", {}) or {},
            "state": self.state,
            "parking_url": self.parking_url,
            "last_result": self.last_result,
            "session_problem": self.session_problem,
            "car_state_problem": self.car_state_problem,
            # 诊断: 每轮实际耗时(请求本身约 0.2s; 常年几十秒说明在网络层等超时)
            "cycle_seconds": round(self.last_cycle_seconds, 1),
            "photo_upload_ms": self._photo_upload_ms_acc,
            "photo_pending": self._photo_pending,
        }

    def _close_app_views(self) -> None:
        self.app_views.close()

    def _app_view_changed(self) -> None:
        """Adjust HA's existing timer only on first entry or last exit."""
        if self.app_recording_enabled is False:
            return
        before = self.update_interval
        self._adapt_poll_interval()
        # The interval setter affects future polls. Re-arm only a live timer,
        # never an in-progress refresh, disabled polling or an unloaded entry.
        schedule = getattr(self, "_schedule_refresh", None)
        if (before != self.update_interval and callable(schedule)
                and callable(getattr(self, "_unsub_refresh", None))):
            schedule()

    @property
    def app_view_seconds(self) -> int:
        """Return the effective foreground cadence even before the first view lease."""
        return self._poll_target(viewing=True)[0]

    def _poll_target(self, *, viewing: bool, update_launch: bool = False) -> tuple[int, str]:
        """Use the same interval for the HA timer and foreground stale-frame checks."""
        now = time.time()
        if now < self._waf_blocked_until:
            return math.ceil(self._waf_blocked_until - now), "车辆服务限制访问"
        opts = self.entry.options
        parked = int(opts.get(CONF_POLL_SECONDS) or DEFAULT_POLL_SECONDS)
        trip = int(opts.get(CONF_DRIVING_POLL_SECONDS) or DEFAULT_DRIVING_POLL_SECONDS)
        view = int(opts.get(CONF_VIEW_POLL_SECONDS) or trip)
        st = self.state
        driving = bool(st and (st.vehicle_state == "driving" or (st.get("speed") or 0) > 0))
        charging = bool(st and st.charging and not driving)
        if charging:
            parked = int(opts.get(CONF_CHARGING_POLL_SECONDS) or parked)

        # Merely reading app_view_seconds must not open or extend a launch window.
        boost_on = bool(opts.get(CONF_LAUNCH_BOOST, DEFAULT_LAUNCH_BOOST))
        launch_hint = False
        if boost_on and st is not None and not driving and not charging:
            gear = st.get("gear")
            gear_hint = gear is not None and gear not in (0, 2)
            launch_hint = bool(st.locked is False or st.flag("ready") or gear_hint)
        new_hint = launch_hint and not self._launch_hint_prev
        if update_launch:
            if new_hint:
                self._launch_boost_until = now + LAUNCH_BOOST_MAX_SECONDS
            elif not boost_on:
                self._launch_boost_until = 0.0
            self._launch_hint_prev = launch_hint
        boost_active = launch_hint and (new_hint or now < self._launch_boost_until)
        short_stop = not driving and not charging and now < self._short_stop_until
        rate_limited = now < self._rate_limited_until
        target = choose_poll_seconds(parked=parked, trip=trip, driving=driving,
                                     launch_boost=boost_active, short_stop=short_stop,
                                     rate_limited=rate_limited,
                                     viewing_seconds=view if viewing else None)
        reason = ("限流退避" if rate_limited else "行驶中" if driving else "出发提速" if boost_active
                  else "短停快档" if short_stop else "手机查看车辆" if viewing and target < parked
                  else "充电" if charging else "停车")
        return target, reason

    def _adapt_poll_interval(self) -> None:
        viewing = bool(getattr(self, "app_views", None) and self.app_views.active)
        target, why = self._poll_target(viewing=viewing, update_launch=True)
        want = timedelta_seconds(target)
        if self.update_interval != want:
            self.update_interval = want
            log.debug("轮询间隔 -> %s 秒(%s)", target, why)

    def remember(self, key: str, value: Any) -> None:
        """命令成功后记下"我认为它现在是什么状态"(车端一上报新数据就自动失效)。"""
        self.overrides.remember(key, value, self.state.collect_time if self.state else 0)
        self._schedule_control_confirmation()

    def recall(self, key: str) -> Any:
        """取命令后的临时状态; 无覆盖(或车端已更新)时返回 None。"""
        return self.overrides.recall(key, self.state.collect_time if self.state else 0)

    def confirmation_pending(self, key: str, actual: Any, collect_time: int = 0) -> bool:
        """云端受理后仍待车端状态信号确认；与乐观显示覆盖的宽限期分开。"""
        pending = self.overrides.confirmation_pending(key, actual, collect_time)
        return pending

    def control_unconfirmed(self) -> dict[str, Any]:
        """已超时但还没有新鲜匹配车端采样的命令。"""
        for key in list(self.overrides.unconfirmed_commands()):
            self.overrides.confirmation_pending(key, self._control_actual(key),
                                                self.state.collect_time if self.state else 0)
        return self.overrides.unconfirmed_commands()

    def _schedule_control_confirmation(self) -> None:
        """为所有在途控制命令合并安排只读确认轮询；绝不重发控制命令。"""
        task = self._control_confirmation_task
        if task is not None and not task.done():
            task.cancel()
        if not self.overrides.pending_confirmations():
            self._control_confirmation_task = None
            return
        self._control_confirmation_task = self.hass.async_create_background_task(
            self._watch_control_confirmations(), "leapmotor control confirmation")

    def _cancel_control_confirmation(self) -> None:
        task = self._control_confirmation_task
        self._control_confirmation_task = None
        if task is not None and not task.done():
            task.cancel()
        for refresh in tuple(self._control_confirmation_refresh_tasks):
            if not refresh.done():
                refresh.cancel()
        self._control_confirmation_refresh_tasks.clear()

    def _control_actual(self, key: str) -> Any:
        st = self.state
        if st is None:
            return None
        from .capabilities import control_values
        return control_values(st, s01=self.client._is_s01(self.vin)).get(key)

    async def _watch_control_confirmations(self) -> None:
        """退避读取车况并结案：命令最多等 180s，之后记录未确认状态。"""
        delays = (1, 3, 7, 15, 25, 35, 45)
        attempt = 0
        try:
            while self.overrides.pending_confirmations():
                pending = self.overrides.pending_confirmations()
                remaining = [self.overrides.confirmation_seconds_left(key) for key in pending]
                wait = min(delays[min(attempt, len(delays) - 1)],
                           max(0.0, min(x for x in remaining if x is not None)))
                await asyncio.sleep(wait)
                for key in list(self.overrides.pending_confirmations()):
                    self.confirmation_pending(key, self._control_actual(key),
                                              self.state.collect_time if self.state else 0)
                if not self.overrides.pending_confirmations():
                    break
                try:
                    # 确认轮询在后台进行；网络慢时不能拖过 180s 的确认截止时间。
                    # 已有读取尚未完成时只推进截止计时，不再叠加刷新请求。
                    if (not self._control_confirmation_refresh_tasks
                            and time.time() >= self._rate_limited_until):
                        refresh = self.hass.async_create_background_task(
                            self._refresh_control_for_confirmation(),
                            "leapmotor control confirmation refresh")
                        self._control_confirmation_refresh_tasks.add(refresh)
                        refresh.add_done_callback(self._control_confirmation_refresh_tasks.discard)
                except Exception as err:  # noqa: BLE001
                    log.debug("安排控制状态确认读取失败: %s", err)
                for key in list(self.overrides.pending_confirmations()):
                    self.confirmation_pending(key, self._control_actual(key),
                                              self.state.collect_time if self.state else 0)
                attempt += 1
        except asyncio.CancelledError:
            raise
        finally:
            if self._control_confirmation_task is asyncio.current_task():
                self._control_confirmation_task = None
        # 超时结果推送给实体与卡片，状态留在 unconfirmed_commands 中等待新鲜回报。
        self.async_update_listeners()

    async def _refresh_control_for_confirmation(self) -> None:
        try:
            await self.async_request_refresh()
        except Exception as err:  # noqa: BLE001
            log.debug("控制状态确认读取失败: %s", err)

    def _car_token_left(self) -> float:
        exp = token_expiry(self.session.car_token)
        return max(0.0, exp - time.time()) if exp else 0.0

    def _car_token_alive(self) -> bool:
        return self._car_token_left() > 120

    async def _warn_expired(self) -> None:
        """**唯一**的会话提醒: 免短信续期也没救回来、且服务端已拒收时, 提醒用户重新认证。

        触发条件(见 `_collect` 的登录分支): 车端请求被服务端判为会话失效, 且
        `_account_refresh_if_needed(force=True)` 也没成功。此时车端 token 可能还活着
        (能再撑约 2 小时), 所以是"提醒"而不是立刻停摆。
        "快到期"之类的提前提醒已删除: 账号 token 平时会被静默续期,
        提前提醒纯属噪音; 提醒发出后若会话恢复健康, 本通知会被
        `_clear_stale_session_notices` 自动清掉。
        """
        if self._expiry_warned:
            return
        self._expiry_warned = True
        self._notices_cleared = False        # 发出提醒后, 等健康周期再清一遍(届时复位标记)
        try:
            from . import account_runtime
            await self.hass.services.async_call(
                "persistent_notification", "create",
                {
                    "title": "零跑汽车: 账号会话需要重新认证",
                    "message": (
                        "自动续期失败, 账号会话已被云端拒收"
                        "(车端 token 若仍有效, 数据还能再更新约两小时)。"
                        "请到 设置 → 设备与服务 → 零跑 点「重新认证」, 收一条短信填进去即可"
                        "(不需要删除集成)。"
                    ),
                    "notification_id": account_runtime.notification_id(
                        self.entry.data, self.entry.entry_id),
                },
                blocking=False,
            )
        except Exception as err:  # noqa: BLE001
            log.debug("发送过期提醒失败: %s", err)

    async def _refresh_car_data_and_return(self) -> dict[str, Any]:
        await self._refresh_car_data()
        return self._build_result()

    async def _clear_stale_session_notices(self) -> None:
        """会话健康时清掉历史会话提醒, 并把"已提醒"标记复位。

        两个用途:
          * 清掉**老版本**可能留下的「登录会话快到期」通知(该预提醒已删除, 但仍挂在
            用户的通知栏里)—— 这条一律清, 因为那个概念已不存在;
          * 「需要重新认证」通知: **只在会话已恢复健康时**才撤掉 —— 如果车端 token
            还活着(账号会话死了但车还能用), 车况帧照常能拉到, 此时**不能**把刚发出的
            提醒撤掉(否则等于没提醒)。

        每次"健康期"只清一次(`_notices_cleared` 节流), 不用每轮都调服务;
        对不存在的通知 dismiss 是无操作, 所以开机首轮也会顺手清一次老残留。
        """
        if self._notices_cleared:
            return
        self._notices_cleared = True
        try:
            await self.hass.services.async_call(
                "persistent_notification", "dismiss",
                {"notification_id": f"{DOMAIN}_session_expiry"},
                blocking=False,
            )
            context = getattr(self, "_auth_context", None)
            peers_unhealthy = bool(context and any(
                peer is not self and peer.session_problem
                for peer in tuple(context.coordinators)))
            if not self.session_problem and not peers_unhealthy:  # 同认证上下文所有车辆恢复后才撤提醒
                from .account_runtime import context_key, notification_id
                await self.hass.services.async_call(
                    "persistent_notification", "dismiss",
                    {"notification_id": notification_id(
                        self.entry.data, self.entry.entry_id)},
                    blocking=False,
                )
                accounts = {
                    context_key(entry.data, entry.entry_id)
                    for entry in self.hass.config_entries.async_entries(DOMAIN)
                }
                if len(accounts) <= 1:
                    await self.hass.services.async_call(
                        "persistent_notification", "dismiss",
                        {"notification_id": f"{DOMAIN}_session_expired"},
                        blocking=False,
                    )
                if self._expiry_warned:
                    self._expiry_warned = False   # 会话已恢复: 将来真出问题时还能再提醒
                    log.info("会话已恢复健康: 已清理会话提醒, 后续失败仍会重新提醒")
        except Exception as err:  # noqa: BLE001
            log.debug("清理会话提醒失败: %s", err)

    # ── token 续期 ──
    def _renew_if_needed(self, *, force: bool = False) -> bool:
        """车端 token 只有 2 小时; 账号 token 约 6 小时, 用它自动续期。

        ⚠️ 本函数跑在**执行器线程**里, 所以不能碰 hass.config_entries
        (实测: 在工作线程里调 async_update_entry 会抛 RuntimeError 并把整个更新搞挂)。
        需要持久化时返回 True, 由事件循环侧调用 _persist()。
        """
        exp = token_expiry(self.session.car_token)
        if force:
            # 已经被服务端以签名类错误拒收了 —— 不管本地怎么算到期时间都得换一份
            log.info("签名被服务端拒收, 强制重新交换车端 token")
        else:
            if not exp or exp - time.time() > RENEW_SKEW_SECONDS:
                return False
            if time.time() - self._last_renew < 900:  # 15 分钟硬性节流
                return False
        acct_exp = self.session.account_token_expires_at
        if acct_exp and time.time() > acct_exp - 60:
            # 本地估算的到期时间**不作为判死依据** —— 之前就是因为这里硬抛异常,
            # 导致会话其实还能用时整个设备被标成不可用。真正失效由服务端响应决定
            # (见 _collect 里的 is_auth_error), 届时 HA 会弹「重新认证」。
            log.info("账号 token 本地估算已到期, 仍尝试续期(以服务端返回为准)")
        self._account_refresh_if_needed()
        self._last_renew = time.time()
        log.info("车端 token 即将过期, 自动重新交换(不需要短信)")
        r = self.client.car_login()
        if not car_exchange_succeeded(r, self.session):
            status = r.get("_status") if isinstance(r, dict) else None
            if is_auth_error(r) or status == 401:
                raise ConfigEntryAuthFailed(
                    "账号会话已过期, 需要重新登录(发送短信验证码即可)")
            if is_rate_limited(r) or status == 429:
                raise UpdateFailed("车端会话续期被限流，请稍后再试")
            code = r.get("code") if isinstance(r, dict) else None
            raise UpdateFailed(f"车端会话续期失败 (code={code if type(code) is int else 'unknown'})")
        self.state = None          # 换了密钥, 旧车况作废
        log.info("车端 token 已续期")
        return True

    def _account_refresh_if_needed(self, *, force: bool = False) -> bool:
        """账号 token(6 小时)**免短信续期** —— 车端 token 续期前顺手做掉。

        形状与实测来源见 `api_client.refresh_account_token()` 的 docstring:
        实测 `code=200`;refreshToken 不轮换, 只要在它有效期内调用就能
        一直续(6 小时 → 长期无需短信重登)。失败**不致命**: 交给 car_login()/
        服务端响应给出真实结论, 避免把还能用的会话误判成失效。
        """
        exp = self.session.account_token_expires_at
        if not self.session.refresh_token:
            return False
        if not force and exp and exp - time.time() > ACCOUNT_RENEW_SKEW_SECONDS:
            return False
        try:
            r = self.client.refresh_account_token()
        except Exception as err:  # noqa: BLE001 — 续期失败不影响主流程
            log.warning("账号 token 免短信续期异常(忽略): %s", type(err).__name__)
            return False
        if account_refresh_succeeded(r, self.session):
            log.info("账号 token 已免短信续期, 剩余 %s 秒",
                     (r.get("data") or {}).get("tokenExpired"))
            return True
        if is_rate_limited(r) or isinstance(r, dict) and r.get("_status") == 429:
            raise UpdateFailed("账号续期被限流，请稍后再试")
        code = r.get("code") if isinstance(r, dict) else None
        log.info("账号 token 续期未成功(code=%s), 继续走交换", code if type(code) is int else "unknown")
        return False

    @property
    def car_state(self) -> CarState | None:
        """最近一帧车况;优先取 data 里的那一份, 保证实体与轮询结果同源。"""
        return (self.data or {}).get("state") or self.state

    async def ensure_lastweek_ec(self, max_age: float = LASTWEEK_EC_REFRESH_SECONDS,
                                 *, force: bool = False) -> dict:
        """上周能耗拆分(驱动/空调/其它, kWh)—— 缓存读, 过期才去云端拉。

        取数策略(实测后定的): 这是**周汇总**(上周一~上周日, 周一零点才翻篇),
        所以只在"卡片打开 / 手动刷新"这类按需时刻取; 缓存失效条件(任一满足):
          * 超过 `max_age`(默认 1 小时);
          * "上周"窗口本身翻篇了(周一凌晨, 缓存里记的 begin 与当前算出的不一致)。
        失败时保留上一次的好数据 —— 数据自带它所属的周窗口, 卡片会如实标出是哪一周。
        """
        now = time.time()
        begin, end = previous_week_window_seconds()
        fresh = bool(self._lastweek_ec) and self._lastweek_ec.get("begin") == begin             and (now - self._lastweek_ec_ts) < max_age
        if fresh and not force:
            return self._lastweek_ec
        if self._lastweek_ec_fetching:
            return self._lastweek_ec or {}
        self._lastweek_ec_fetching = True
        try:
            resp = await self.hass.async_add_executor_job(
                self.client.get_lastweek_ec, self.vin, begin, end)
        except Exception as err:  # noqa: BLE001
            log.debug("上周能耗拆分获取异常: %s", err)
            return self._lastweek_ec or {}
        finally:
            self._lastweek_ec_fetching = False
        data = (resp.get("data") or {}) if isinstance(resp, dict) else {}
        if not isinstance(data, dict) or not any(
                k in data for k in ("driverEC", "acEC", "otherEC")):
            log.debug("上周能耗拆分响应异常(code=%s), 保留旧值",
                      resp.get("code") if isinstance(resp, dict) else None)
            return self._lastweek_ec or {}
        parsed = parse_lastweek_ec(data)
        self._lastweek_ec = {**parsed, "begin": begin, "end": end, "fetched_at": now}
        self._lastweek_ec_ts = now
        log.debug("上周能耗拆分已更新: %s", parsed)
        return self._lastweek_ec

    # ── 官方逐日能耗(getEC 任意窗口 + 持久缓存, 见 energy_daily.py) ──
    async def ensure_energy_days(self, days: int = 7, *, budget: int = 0) -> dict:
        """补齐最近 `days` 天的官方逐日能耗, 返回序列(卡片/传感器共用)。

        官方 getEC 一次只问一天(实测单日窗口可用), 所以:
          * **已完结的日子**拉一次就进持久缓存, 历史不再重问(月视图第二次打开零请求);
          * **今天**还在累积, 按 TTL(30 分钟)重取; 云端还没记到(=未找到数据)时**不落缓存**,
            调用方用本机自记兜底(不会把"今天 0 消耗"错画出来);
          * 单次调用最多补 `budget` 天(卡片按需 20 天、轮询重数据 3 天), 没补完由返回的
            `pending` 计数告知, 卡片会稍后自动续拉(分批到位, 首屏不等一长串请求)。
        """
        from .trips import recent_day_windows

        now = time.time()
        windows = recent_day_windows(int(days), now)
        store: EnergyDayStore | None = self.energy_days
        if store is None:
            return {"days": [], "source": "official", "pending": 0}
        if budget <= 0:
            budget = ENERGY_FETCH_BUDGET_WS
        todo = store.plan(windows, now, fetch_today=True, budget=int(budget))
        for day, begin, end in todo:
            is_today = day == windows[-1][0]
            try:
                resp = await self.hass.async_add_executor_job(
                    self.client.get_lastweek_ec, self.vin, begin, end)
            except Exception as err:  # noqa: BLE001
                log.debug("官方逐日能耗(%s)获取异常: %s", day, err)
                store.record_miss(day, now, is_today=is_today)
                continue
            if is_rate_limited(resp if isinstance(resp, dict) else None):
                self._enter_rate_limit("getEC 返回风控/限流提示")
                store.record_miss(day, now, is_today=is_today)
                break
            parsed = parse_getec_day(resp)
            if parsed == "empty":
                store.record_empty(day, now, is_today=is_today)
            elif isinstance(parsed, dict):
                store.record(day, parsed, now)
            else:
                store.record_miss(day, now, is_today=is_today)
        return self.energy_days_view(int(days), now=now, windows=windows)

    def energy_days_view(self, days: int = 7, *, now: float | None = None,
                         windows: list | None = None) -> dict:
        """从缓存组装逐日序列(不联网; 供 WS 命令与传感器读取)。

        - `km/eff` 的兜底序: 自记行程 → 「近7天里程」传感器(仅 7 天窗口);
        - `kwh` 优先官方 getEC, 官方没有的日子用自记(标 `kwh_src:"trip"` 供界面注明);
        - `pending` = 还差几天没官方数据 —— **不含今天**(今天本来就可能还没生成),
          卡片据此决定要不要过一会儿再拉一次。
        """
        from .trips import recent_day_windows

        now = now or time.time()
        win = windows if windows is not None else recent_day_windows(int(days), now)
        if not win:
            return {"days": [], "source": "official", "pending": 0, "coverage_from": None}
        # 里程: 优先自记(与行程卡同口径); 自记没有的那几天退回云端逐日里程(官方口径)
        trip = (self.trips.daily_series(len(win), now) if self.trips is not None
                else {"days": []})
        trip_by_day = {d["day"]: d for d in trip.get("days", [])}
        km_by_day: dict[str, float] = {}
        cloud_km = self._cloud_mileage_by_day()
        for day, _b, _e in win:
            t = trip_by_day.get(day) or {}
            if t.get("km") is not None:
                km_by_day[day] = float(t["km"])
            elif cloud_km.get(day) is not None:
                km_by_day[day] = float(cloud_km[day])
        store: EnergyDayStore | None = self.energy_days
        official = store.snapshot() if store is not None else {}
        out, source = compose_days(win, km_by_day, official, trip_by_day)
        pending = store.missing(win) if store is not None else 0
        cov = next((d["day"] for d in out
                    if d["km"] is not None or d["kwh"] is not None), None)
        return {"days": out, "source": source, "pending": pending,
                "coverage_from": cov}

    def daily_energy_v1_available(self) -> bool:
        """Whether every local prerequisite for advertising daily-energy v1 exists."""
        store = getattr(self, "daily_energy_v1", None)
        archive = getattr(self, "sync_archive", None)
        return bool(
            store is not None
            and getattr(self, "trips", None) is not None
            and self.timezone.key == self.hass.config.time_zone
            and str(getattr(store, "vin", "") or "").strip().upper()
                == str(getattr(self, "vin", "") or "").strip().upper()
            and getattr(archive, "ready", False)
            and str(getattr(self, "sync_vehicle_id", "") or "").strip()
        )

    def charge_history_v1_available(self) -> bool:
        """Whether the persistent charge index and archive identity are ready."""
        index = getattr(self, "charge_history_index", None)
        archive = getattr(self, "sync_archive", None)
        return bool(
            index is not None
            and str(getattr(index, "vin", "") or "").strip().upper()
                == str(getattr(self, "vin", "") or "").strip().upper()
            and getattr(archive, "ready", False)
            and str(getattr(self, "sync_vehicle_id", "") or "").strip()
        )

    async def ensure_energy_days_v1(self, days: int = 7, *, budget: int = ENERGY_FETCH_BUDGET_WS) -> dict:
        """Strict daily-energy v1 path. One per-coordinator lock covers plan, network and save."""
        store = self.daily_energy_v1
        zone = self.timezone
        if store is None or zone is None:
            raise RuntimeError("daily_energy_unavailable")
        if (not isinstance(days, int) or isinstance(days, bool)
                or days < 1 or days > 31 or not isinstance(budget, int)
                or isinstance(budget, bool) or budget < 1 or budget > 31):
            raise ValueError("invalid_format")
        async with self._daily_energy_v1_lock:
            started_at = int(time.time())
            windows = day_windows_v1(days, zone, started_at)
            todo = store.plan(windows, zone.key, started_at, budget)
            for day, begin, end in todo:
                try:
                    response = await self.hass.async_add_executor_job(
                        self.client.get_lastweek_ec, self.vin, begin, end)
                except Exception:  # noqa: BLE001
                    store.miss(day, started_at)
                    continue
                if is_rate_limited(response if isinstance(response, dict) else None):
                    self._enter_rate_limit("daily energy getEC rate limited")
                    store.miss(day, started_at)
                    break
                parsed = parse_getec_day_v1(response)
                if isinstance(parsed, dict):
                    store.record(day, parsed, zone.key, begin, end, started_at)
                else:
                    # code100 and malformed/partial payloads are never official zero.
                    store.miss(day, started_at)
            # A network call may cross local midnight. Cache rows fetched under the old
            # window remain useful only with their exact proof bounds; regenerate today's
            # response window after all waits complete.
            generated_at = int(time.time())
            current_windows = day_windows_v1(days, zone, generated_at)
            return self.energy_days_v1_view(days, now=generated_at, windows=current_windows)

    def energy_days_v1_view(self, days: int = 7, *, now: float | None = None,
                            windows: list[tuple[str, int, int]] | None = None) -> dict:
        store = self.daily_energy_v1
        zone = self.timezone
        if store is None or zone is None:
            raise RuntimeError("daily_energy_unavailable")
        stamp = int(time.time() if now is None else now)
        win = windows or day_windows_v1(days, zone, stamp)
        if len(win) != days:
            raise ValueError("invalid_format")
        trip_rows = (trip_rows_by_windows_v1(list(self.trips.trips), win, zone)
                     if self.trips is not None else {})
        cloud_km = self._cloud_mileage_by_day()
        km_by_day: dict[str, float] = {}
        km_sources: dict[str, str] = {}
        for day, _begin, _end in win:
            trip_row = trip_rows.get(day) or {}
            if trip_row.get("km") is not None:
                km_by_day[day] = float(trip_row["km"])
                km_sources[day] = "trip"
            elif cloud_km.get(day) is not None:
                km_by_day[day] = float(cloud_km[day])
                km_sources[day] = "official"
        official = {}
        official_status = {}
        today = win[-1][0]
        for day, begin, end in win:
            state = store.state(day, zone.key, begin, end, today=day == today, now=stamp)
            if state:
                official[day], official_status[day] = state
        rows = compose_days_v1(win, official, km_by_day, km_sources, trip_rows,
                               now=stamp, today=today,
                               official_status=official_status)
        known = [row for row in rows if row["km"] is not None or row["kwh"] is not None]
        sources = {row[source] for row in rows
                   for source in ("km_src", "kwh_src") if row[source] is not None}
        source = ("mixed" if len(sources) > 1
                  else "official" if "official" in sources
                  else "trip" if "trip" in sources
                  else "official")
        return {"daily_energy_version": 1, "time_zone": zone.key, "generated_at": stamp,
                "days": rows, "source": source,
                "pending": sum(1 for row in rows if row["km_status"] == "pending" or row["kwh_status"] == "pending"),
                "coverage_from": known[0]["day"] if known else None}

    def _cloud_mileage_by_day(self) -> dict[str, float]:
        """「近7天里程」传感器那份逐日里程(day → km); 拿不到就空 dict。"""
        mileage = ((self.data or {}).get("mileage") or {})
        detail = ((mileage.get("mileage7") or {}).get("detail")
                  or mileage.get("detail") or [])
        out: dict[str, float] = {}
        for x in detail or []:
            if not isinstance(x, dict):
                continue
            day = str(x.get("day") or "")
            km = x.get("accumulatedMileage")
            if day and km is not None:
                try:
                    value = float(km)
                except (TypeError, ValueError, OverflowError):
                    pass
                else:
                    if math.isfinite(value) and value >= 0:
                        out[day] = value
        return out

    def set_charge_plan_cache(self, key: str, value) -> None:
        """本地先记下刚写成功的值, 让界面立刻反映。

        计划字段均开一个 HOLD 窗口: 车端写库有延迟, 紧接着的重数据刷新
        会拿回旧值, 表现为"点完立刻弹回"。窗口内由 `_effective_charge_plan` 顶住本地值,
        云端一旦报出同一个值就立刻解除(见 `_effective_charge_plan`)。
        """
        from .charge_plan import FIELDS
        if key in FIELDS:
            self._charge_plan_hold[key] = (value, time.time() + CHARGE_LIMIT_HOLD_SECONDS)
        plan = dict((self.data or {}).get("charge_plan") or {})
        plan[key] = value
        self.async_set_updated_data({**(self.data or {}), "charge_plan": plan})

    def _effective_charge_plan(self) -> dict:
        """对外(实体/卡片)看到的充电计划。

        已受理字段在云端回报一致或窗口超时后自动交回，不把本地回显当成实车确认。
        """
        from .charge_plan import effective_plan
        return effective_plan(getattr(self, "_charge_plan", {}) or {}, self._charge_plan_hold, time.time())

    def _cancel_charge_plan_confirmation(self) -> None:
        if self._charge_plan_confirm_task:
            self._charge_plan_confirm_task.cancel()
            self._charge_plan_confirm_task = None

    def _schedule_charge_plan_confirmation(self) -> None:
        if self._charge_plan_confirm_task and not self._charge_plan_confirm_task.done():
            return
        self._charge_plan_confirm_task = self.hass.async_create_background_task(
            self._confirm_charge_plan(), "leapmotor charge plan confirmation")

    async def _confirm_charge_plan(self) -> None:
        """只读计划确认，不等待十分钟重数据周期，也不连带取照片和能耗。"""
        attempt = 0
        try:
            while self._charge_plan_hold:
                remaining = max(until for _value, until in self._charge_plan_hold.values()) - time.time()
                await asyncio.sleep(max(.1, min((15, 30, 60)[min(attempt, 2)], remaining)))
                plan = self._effective_charge_plan()
                if self._charge_plan_hold and time.time() >= self._rate_limited_until:
                    try:
                        async with self._charge_plan_lock:
                            raw = await self.hass.async_add_executor_job(self.client.get_charge_plan, self.vin)
                            if raw:
                                self._charge_plan = raw
                        plan = self._effective_charge_plan()
                    except Exception as err:  # noqa: BLE001
                        log.debug("充电计划确认暂未取到: %s", type(err).__name__)
                self.async_set_updated_data({**(self.data or {}), "charge_plan": plan})
                attempt += 1
        finally:
            self._charge_plan_confirm_task = None

    def _persist(self) -> None:
        """把刷新后的会话写回 config entry(HA 会持久化)。

        以原条目数据为底再合并当前会话，保留新旧版本的未知字段、车辆选项和记录器记忆；
        会话里的 car_vin/car_type 则始终写回本协调器固定绑定的那辆车。
        """
        data = dict(self.entry.data)
        data.update(asdict(self.session))
        data["vin"] = self.vin
        data["car_vin"] = self.vin
        data["car_type"] = (self.vehicle.car_type if self.vehicle else
                             self.entry.data.get("car_type", ""))
        if self.vehicle and getattr(self.vehicle, "source", "unknown") != "unknown":
            data["vehicle_source"] = self.vehicle.source
        data["car_nickname"] = self.entry.data.get("car_nickname", "")
        data["phone"] = self.entry.data.get("phone", "")
        # 手动选了「纯电」时顺手把增程记忆清掉 —— 否则切回「自动」会把那次误判捡回来。
        data["reev"] = False if self.energy_pref() == ENERGY_BEV else bool(
            self.reev or self.entry.data.get("reev", False))
        self.hass.config_entries.async_update_entry(self.entry, data=data)

    def _note_reev(self) -> None:
        """每帧复查"是不是增程"; 一旦判定为真 → 持久化 + 重载一次(补建燃油实体)。

        为什么不再"只在 setup 时算一次"(原来在 sensor.async_setup_entry 里):
        首发帧若是退化的(云端抽风/风控/车休眠), 真增程会被判成纯电 —— 那 4 个燃油实体
        (`剩余燃油/燃油续航/油电总续航/油耗`)**永远建不出来**, 卡片上的燃油块、总续航、
        「⚡纯电/⛽燃油」双胶囊全部消失, 只能靠手动重载集成恢复。
        现在改为: 每帧用 `resolve_reev()` 复查(带记忆、只升不降), 判真了就持久化并重载一次。
        判据只认"燃油在给里程做贡献"(见 api.is_reev)—— 单个假的油量百分比不会误升。

        车主在选项里手动选了「纯电」时不复查: 那是明确的人工判定, 优先级高于自动。
        """
        if self.reev:
            return
        if self.energy_pref() == ENERGY_BEV:
            return
        if not resolve_reev(self.state.signals if self.state is not None else {}):
            return
        self.reev = True
        data = dict(self.entry.data)
        data["reev"] = True
        self.hass.config_entries.async_update_entry(self.entry, data=data)
        log.info("检测到燃油续航/总续航证据 → 判定为增程车, 重载以补建燃油实体")
        self.hass.config_entries.async_schedule_reload(self.entry.entry_id)

    def set_powertrain(self, preference: str) -> None:
        """Use the same per-vehicle option as the HA UI, retaining unrelated settings."""
        if preference not in (ENERGY_REEV, ENERGY_BEV, DEFAULT_ENERGY_TYPE):
            raise ValueError("Unknown powertrain")
        reev = (preference == ENERGY_REEV or
                (preference == DEFAULT_ENERGY_TYPE and is_reev(self.state.signals if self.state else {})))
        changed = self.reev != reev
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, CONF_ENERGY_TYPE: preference},
            data={**self.entry.data, "reev": reev})
        self.reev = reev
        if changed:
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)

    def energy_pref(self) -> str:
        """选项里的能源类型: auto(自动判定) / bev(纯电) / reev(增程)。"""
        return str(self.entry.options.get(CONF_ENERGY_TYPE) or DEFAULT_ENERGY_TYPE)

    def _energy_pref_is_reev(self) -> bool:
        """初始化时按选项得出"要不要按增程处理": reev→是, bev→否, auto→沿用记忆。"""
        pref = self.energy_pref()
        if pref == ENERGY_REEV:
            return True
        if pref == ENERGY_BEV:
            return False
        return bool(self.entry.data.get("reev", False))

    # ── 指令 ──
    async def async_app_vehicles(self) -> list[Vehicle]:
        """Read fresh grants without changing the HA entity capability cache."""
        from .account_runtime import async_refresh_account, async_renew
        from .api import _extract_vehicles
        from .app_models import AppError, check_vehicle_list_transport, cloud_data

        if time.time() < self._rate_limited_until:
            raise AppError("rate_limited")
        await async_renew(self)
        revision = self._auth_revision
        response = await self.hass.async_add_executor_job(self.client.global_call, EP_VEHICLE_LIST)
        if is_auth_error(response):
            if await async_refresh_account(self, force=True, observed_revision=revision):
                response = await self.hass.async_add_executor_job(self.client.global_call, EP_VEHICLE_LIST)
        elif is_signature_error(response):
            if await async_renew(self, force=True, observed_revision=revision):
                response = await self.hass.async_add_executor_job(self.client.global_call, EP_VEHICLE_LIST)
        if is_waf_blocked(response):
            self._pause_for_waf(vehicle_list=True)
            raise AppError("rate_limited")
        if is_rate_limited(response):
            self._enter_rate_limit("LeapMore 车辆权限读取限流")
        check_vehicle_list_transport(response)
        cloud_data(response, self.vin)
        return _extract_vehicles(response, unique=False)

    async def async_call(self, method: str, **kwargs) -> dict:
        async with self.app_lock:
            return await self._async_call_serialized(method, **kwargs)

    async def _async_call_serialized(self, method: str, **kwargs) -> dict:
        if method != "set_charge_plan":
            return await self._execute_command(method, **kwargs)
        async with self._charge_plan_lock:
            self._effective_charge_plan()
            kwargs["pending"] = {k: value for k, (value, _until) in self._charge_plan_hold.items()}
            response = await self._execute_command(method, **kwargs)
            if isinstance(response, dict) and response.get("code") == 0:
                for argument, field in {"enable":"isEnable", "soc":"percent", "start":"beginTime", "end":"endTime",
                                        "cycles":"cycles", "circulation":"circulation", "recharge":"recharge"}.items():
                    if kwargs.get(argument) is not None:self.set_charge_plan_cache(field, kwargs[argument])
                self._schedule_charge_plan_confirmation()
            return response

    async def _execute_command(self, method: str, **kwargs) -> dict:
        """调用客户端上的某个指令方法(lock/unlock/find_car/ac_on/...)。

        每个方法内部都会: 先校验操作密码 → 再带 oppwd 下发(state 内容随指令而异)。
        """
        fn = getattr(self.client, method)
        request_revision = self._auth_revision
        try:
            resp = await self.hass.async_add_executor_job(functools.partial(fn, **kwargs))
        except Exception as err:  # noqa: BLE001
            self.last_result = f"{method} 异常: {err}"
            self.async_set_updated_data(self.data or {})
            raise
        if is_signature_error(resp):
            # 车端 JWT 是**轮换**的: 别处(本集成的续期/官方 App)换过一份之后, 旧密钥
            # 签出来的请求会被 302010205 直接拒收。换新 token 再原样发一次即可,
            # 绝不能当成会话失效去弹"重新认证"(那样用户会被反复打扰)。
            log.warning("指令 %s 被签名校验拒收(%s), 换新 token 重试一次",
                        method, resp.get("code"))
            renewed = False
            try:
                from .account_runtime import async_renew
                renewed = await async_renew(
                    self, force=True, observed_revision=request_revision)
            except (ConfigEntryAuthFailed, UpdateFailed):
                self._remember(resp, method)
                raise
            except Exception as err:  # noqa: BLE001
                log.warning("重试前换 token 异常: %s", type(err).__name__)
            if not renewed:
                # 没换成新 token, 重试也只会被同样拒收 —— 如实报失败
                log.warning("车端 token 未能更换, 不再重试")
                self._remember(resp, method)
                self._raise_unless_accepted(method, resp)
                return resp
            try:
                # async_renew publishes a replacement client. Discard the old bound method.
                fn = getattr(self.client, method)
                resp = await self.hass.async_add_executor_job(
                    functools.partial(fn, **kwargs))
            except Exception as err:  # noqa: BLE001
                self.last_result = f"{method} 重试异常: {err}"
                self.async_set_updated_data(self.data or {})
                raise
        self._remember(resp, method)
        self._raise_unless_accepted(method, resp)
        return resp

    def _raise_unless_accepted(self, method: str, resp: dict) -> None:
        """指令没被云端受理时抛出去 —— 让界面上**看得见失败**, 而不是静默"成功"。

        实体侧拿到异常就不会再记乐观状态(否则界面会显示一个根本没发生的动作)。
        `last_result`(最近指令回执)在抛之前已经记好, 诊断信息不丢。
        """
        why = command_failed(resp)
        if why:
            raise HomeAssistantError(f"{method} 指令未受理: {why}；{self.last_result}")

    def _remember(self, resp: dict, label: str) -> None:
        self.last_result = json.dumps(resp, ensure_ascii=False)[:500]
        if isinstance(resp, dict) and resp.get("code") not in (0, None):
            code = resp.get("code")
            if not self.session.operate_pwd:
                hint = "（很可能缺少【操作密码】: 设置 → 设备与服务 → 本集成 → 配置, 填 4 位数字）"
            elif code == 4:
                hint = "（操作密码不正确 —— 请在集成「配置」里核对）"
            elif code == 70:
                hint = "（操作密码连错 3 次, 已锁定 5 分钟）"
            elif code == 40:
                hint = ("（云端回「无此权限」—— 这条指令没被授权给当前账号。"
                        "子账号的授权清单由主账号设定, 空调快捷模式实测子账号常被拒）")
            else:
                hint = ""
            if hint:
                self.last_result = f"{self.last_result} {hint}"
        log.info("指令 %s → %s", label, self.last_result[:200])
        self.async_set_updated_data({**(self.data or {}), "last_result": self.last_result})


# ⚠️ 轮询间隔的最小值: **6 秒**(与 `MIN_DRIVING_POLL_SECONDS` 对齐), 不是 60 秒。
# 这里曾经写死 `max(60, seconds)` —— 那是"两档轮询"(行驶 60/停车 300)时代留下的下限;
# 后来加了"行驶 6 秒"档, 决策函数算出了 6, 却在这个最后一步被悄悄钳成 60,
# 结果**"行驶中提速"从未真正生效**(实测: 用户在开车时轮询仍是 60 秒一次,
# 行程点间隔 60~136 秒、短途行程被整段漏掉而变成"补记")。
MIN_UPDATE_INTERVAL = 6


def timedelta_seconds(seconds: int):
    from datetime import timedelta

    return timedelta(seconds=max(MIN_UPDATE_INTERVAL, seconds))
