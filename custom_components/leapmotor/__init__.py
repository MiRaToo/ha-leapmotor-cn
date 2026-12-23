"""零跑汽车集成 —— 在 HA 里登录并控制车辆。

架构: 纯 HTTP(不需要 MQTT、不需要附加组件)。
  config_flow 里: 手机号 + 短信验证码 → 车端交换 → 本地派生签名密钥
  coordinator: 轮询车辆信息, 车端 token 快过期时用账号 token 自动续期
  www/: 自带六张卡片 —— 「零跑车辆地图」(高德底图)、「零跑·行程浏览」(行程+轨迹)、
        「零跑·车辆控制」(App 风格主界面)、「零跑·里程耗电」(逐日折线)与
        「零跑·上周能耗」(能耗拆分)及「零跑·自定义数据」(车辆指标组合), 见 docs/dashboard.md
"""

from __future__ import annotations

import asyncio
import logging
# ⚠️ 必须用别名: 本包有 time.py(HA 的 time 平台)。首次 forward setup 导入平台模块后,
# Python 会把子模块挂到**包对象**上 —— 那正是 __init__.py 的全局命名空间, 于是原先
# `import time` 绑定的标准库 time 会被 `custom_components.leapmotor.time` 顶掉; 之后
# 本文件里任何 `time.time()` 都抛 `AttributeError: module
# 'custom_components.leapmotor.time' has no attribute 'time'`。真机复现(issue #8):
# 重载时 setup 在 `_sync_associate_live_record(..., time.time())` 处失败, 卸载时日志
# 出现「同步采集卸载事实写入失败: AttributeError」。
import time as _time
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.setup import async_when_setup

from .cardfiles import CARD_URL_STATIC, async_ensure_card_resource
from . import car3d
from .const import DOMAIN, DEFAULT_POLL_SECONDS, PLATFORMS
from .coordinator import LeapmotorCoordinator

log = logging.getLogger(__name__)

# 本集成只通过「配置条目」接入(手机号验证码登录), 不支持 YAML 配置。
# `async_setup` 仅用于注册自带卡片, 因此声明 config-entry-only 的 schema。
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# 前端模块: 把 www/ 下的六张卡片注册成全局卡片(用户无需手动放 www/ 或配资源)。
# CARD_VERSION 与各自 JS 文件头里的同名常量保持一致(改 JS 记得一起升, 好让浏览器拿到新文件)。
CARD_VERSION = "1.6.21"           # leapmotor-map.js
TRIPS_CARD_VERSION = "1.6.30"     # leapmotor-trips.js
CONTROL_CARD_VERSION = "1.9.80"   # leapmotor-control.js
ENERGY_CARD_VERSION = "1.4.18"    # leapmotor-energy.js
LASTWEEK_CARD_VERSION = "1.1.22"  # leapmotor-lastweek.js
METRICS_CARD_VERSION = "1.0.9"    # leapmotor-metrics.js
_CARDS = (
    ("leapmotor-map.js", CARD_VERSION),
    ("leapmotor-trips.js", TRIPS_CARD_VERSION),
    ("leapmotor-control.js", CONTROL_CARD_VERSION),
    ("leapmotor-energy.js", ENERGY_CARD_VERSION),
    ("leapmotor-lastweek.js", LASTWEEK_CARD_VERSION),
    ("leapmotor-metrics.js", METRICS_CARD_VERSION),
)
_FRONTEND_KEY = "_frontend_registered"
_SYNC_ARCHIVE_KEY = "_sync_archive_v1"
_SYNC_ARCHIVE_STOP_KEY = "_sync_archive_stop_v1"
_DAILY_ENERGY_V1_LOCKS_KEY = "_daily_energy_v1_locks"

async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """配置条目迁移(累积式: 老条目会一路补到最新版本)。

    v1 → v2(行程记录): 轮询默认值改了语义 —— 停车 300→60 秒、行驶 60→6 秒,
    并新增「出发提速」与「电池可用容量」。老条目里存的是旧默认值, 这里显式换成新默认,
    免得升级后仍停在"停车 300 秒"(那样行程起点会晚最多 5 分钟才被发现)。
    v2 → v3(短停快档): 新增「短停快档」时长(行程结束后仍用快档的窗口, 0=关)。
    v3 → v4(可用容量修正): 电池默认从 69.9(毛容量)改为 67.0(**可用**容量, mate #246
    实测实证)。只改"恰好是旧默认 69.9"的条目 —— 用户自己调过的值一律不动。
    """
    if entry.version >= 4:
        return True
    new = dict(entry.options)
    from .const import (CONF_BATTERY_KWH, CONF_DRIVING_POLL_SECONDS, CONF_LAUNCH_BOOST,
                        CONF_POLL_SECONDS, CONF_SHORT_STOP_SECONDS, DEFAULT_BATTERY_KWH,
                        DEFAULT_DRIVING_POLL_SECONDS, DEFAULT_LAUNCH_BOOST,
                        DEFAULT_POLL_SECONDS, DEFAULT_SHORT_STOP_SECONDS)
    if entry.version < 2:
        if int(new.get(CONF_POLL_SECONDS) or 0) in (0, 300):
            new[CONF_POLL_SECONDS] = DEFAULT_POLL_SECONDS
        if int(new.get(CONF_DRIVING_POLL_SECONDS) or 0) in (0, 60):
            new[CONF_DRIVING_POLL_SECONDS] = DEFAULT_DRIVING_POLL_SECONDS
        new.setdefault(CONF_LAUNCH_BOOST, DEFAULT_LAUNCH_BOOST)
        new.setdefault(CONF_BATTERY_KWH, DEFAULT_BATTERY_KWH)
    new.setdefault(CONF_SHORT_STOP_SECONDS, DEFAULT_SHORT_STOP_SECONDS)
    if entry.version < 4:
        try:
            if float(new.get(CONF_BATTERY_KWH) or 0) == 69.9:   # 旧的 C10 默认(毛容量)
                new[CONF_BATTERY_KWH] = DEFAULT_BATTERY_KWH
                log.info("配置条目迁移: 电池容量 69.9 → %.1f kWh(可用容量口径)", DEFAULT_BATTERY_KWH)
        except (TypeError, ValueError):
            new[CONF_BATTERY_KWH] = DEFAULT_BATTERY_KWH
    hass.config_entries.async_update_entry(entry, options=new, version=4)
    log.info("配置条目已迁移到 v4: 停车 %ss / 行程采样 %ss / 出发提速 %s / 短停快档 %ss / 电池 %s kWh",
             new.get(CONF_POLL_SECONDS), new.get(CONF_DRIVING_POLL_SECONDS),
             new.get(CONF_LAUNCH_BOOST), new.get(CONF_SHORT_STOP_SECONDS),
             new.get(CONF_BATTERY_KWH))
    return True


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """注册自带的前端卡片(幂等: 重复 setup 不会重复注册静态路径/资源)。失败不影响集成本体。"""
    data = hass.data.setdefault(DOMAIN, {})
    try:
        from .app_ha import async_register as register_app
        await register_app(hass)
    except Exception as err:  # Existing HA entities must work even if enrollment storage is unavailable.
        log.warning("LeapMore 接入暂不可用: %s", type(err).__name__)
    # 只读素材诊断与采集服务属于正式集成能力, 重复 setup 时由注册函数自行保持幂等。
    try:
        from .asset_services import async_register_asset_services

        await async_register_asset_services(hass)
        log.info("已注册素材采集与 3D 素材探针服务")
    except Exception as err:  # noqa: BLE001
        log.warning("注册素材服务失败(不影响集成本体): %s", err)

    if data.get(_FRONTEND_KEY):
        return True
    # 先置位再注册: 静态路径重复注册在有些 HA 版本会直接抛错, 宁可失败后等下个版本修
    data[_FRONTEND_KEY] = True

    from homeassistant.components.http import StaticPathConfig

    base = Path(__file__).parent / "www"
    try:
        # 先注册卡片路由，再将对应 URL 提供给首页和仪表盘。
        await hass.http.async_register_static_paths(
            [StaticPathConfig(CARD_URL_STATIC + name, str(base / name), cache_headers=False)
             for name, _ver in _CARDS]
            + [StaticPathConfig(CARD_URL_STATIC + "carimg", str(base / "carimg"),
                                cache_headers=False)]
        )
        urls = [f"{CARD_URL_STATIC}{name}?v={ver}" for name, ver in _CARDS]

        async def _add_card_urls(hass: HomeAssistant, _component: str) -> None:
            from homeassistant.components.frontend import add_extra_js_url

            for url in urls:
                add_extra_js_url(hass, url)

        async_when_setup(hass, "frontend", _add_card_urls)
        await _ensure_lovelace_resources(hass, urls)
    except Exception as err:  # noqa: BLE001
        log.warning("前端卡片注册失败(不影响控车): %s", err)

    car3d_dir = car3d.root(hass)
    try:
        await hass.async_add_executor_job(car3d.install_wrapper, car3d_dir, car3d.wrapper_src())
    except Exception as err:  # noqa: BLE001
        log.warning("铺 3D 车模包装页失败: %s", err)
    try:
        await hass.http.async_register_static_paths(
            [StaticPathConfig(CARD_URL_STATIC + car3d.URL_DIR, str(car3d_dir), cache_headers=True)]
        )
    except Exception as err:  # noqa: BLE001
        log.warning("3D 车模静态路径注册失败: %s", err)
    return True


async def _ensure_lovelace_resources(hass: HomeAssistant, urls: list[str]) -> None:
    """登记存储模式的仪表盘资源，供使用缓存首页的客户端加载。"""
    try:
        from homeassistant.components import lovelace

        data = hass.data.get(getattr(lovelace, "LOVELACE_DATA", lovelace.DOMAIN))
        resources = data.get("resources") if isinstance(data, dict) else getattr(data, "resources", None)
        if resources is None or not hasattr(resources, "async_create_item"):
            log.debug("lovelace 资源集合不可用, 跳过资源登记")
            return
        await resources.async_get_info()
    except Exception as err:  # noqa: BLE001
        log.debug("加载仪表盘资源失败: %s", err)
        return

    for url in urls:
        try:
            await async_ensure_card_resource(resources, url)
        except Exception as err:  # noqa: BLE001
            log.debug("登记仪表盘资源 %s 失败: %s", url, err)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from homeassistant.util import dt as dt_util

    zone = await dt_util.async_get_time_zone(hass.config.time_zone)
    if zone is None:
        raise ConfigEntryNotReady("无法加载 Home Assistant 配置的时区")
    coordinator = LeapmotorCoordinator(hass, entry, zone)
    # Shared independent archive; its own single worker serializes every SQLite operation.
    data = hass.data.setdefault(DOMAIN, {})
    vin_lock_key = str(coordinator.vin or "").strip().upper()
    coordinator._daily_energy_v1_lock = (
        data.setdefault(_DAILY_ENERGY_V1_LOCKS_KEY, {})
        .setdefault(vin_lock_key, asyncio.Lock())
    )
    archive = data.get(_SYNC_ARCHIVE_KEY)
    if archive is None:
        from .sync_archive import SyncArchive
        archive = SyncArchive(hass.config.path(".storage", "leapmotor_sync_v1.sqlite"), ha_compat=True)
        data[_SYNC_ARCHIVE_KEY] = archive
        try:
            await hass.async_add_executor_job(archive.run, "open")
        except Exception as err:  # archive is optional to HA operation
            archive.error = type(err).__name__
            log.warning("原始同步档案未就绪(车况与控车继续): %s", type(err).__name__)
    if not data.get(_SYNC_ARCHIVE_STOP_KEY):
        from homeassistant.core import Event
        async def _close_sync_archive(_event: Event) -> None:
            try:
                active = [(item.sync_vehicle_id, getattr(item, "vin", "")) for item in data.values()
                          if getattr(item, "sync_archive", None) is archive
                          and getattr(item, "sync_vehicle_id", "")]
                await hass.async_add_executor_job(archive.run, "add_stop_events", active)
            except Exception as err:  # noqa: BLE001
                log.warning("记录同步停止事实失败: %s", type(err).__name__)
            try:
                await hass.async_add_executor_job(archive.run, "close")
                await hass.async_add_executor_job(archive.shutdown)
            except Exception as err:  # noqa: BLE001
                log.warning("关闭原始同步档案失败: %s", type(err).__name__)
        hass.bus.async_listen_once("homeassistant_stop", _close_sync_archive)
        data[_SYNC_ARCHIVE_STOP_KEY] = True
    coordinator.sync_archive = archive
    if archive.ready:
        try:
            coordinator.sync_vehicle_id = await hass.async_add_executor_job(
                archive.run, "ensure_vehicle", coordinator.vin,
                str(entry.data.get("car_nickname") or ""), entry.entry_id, "")
        except Exception as err:  # archive is optional to HA operation
            archive.ready = False
            archive.error = type(err).__name__
            log.warning("原始同步车辆登记失败(车况与控车继续): %s", type(err).__name__)
    if archive.ready:
        try:
            await hass.async_add_executor_job(archive.run,"add_capture_event",coordinator.sync_vehicle_id,
                {"event":"collector_started","occurred_at_ms":int(_time.time()*1000),"origin":"leapmotor_cloud","request_result":"collector ready","sampling_interval_seconds":int(coordinator.update_interval.total_seconds()) if coordinator.update_interval else DEFAULT_POLL_SECONDS},
                coordinator.vin or "")
        except Exception as err: log.warning("同步采集启动事实写入失败: %s: %s", type(err).__name__, err)
    # 先亮出上次的里程/能耗/配置/照片地址快照: HA 重启后这些"变化慢"的传感器不该有一段时间
    # 是 unknown(首轮是轻量刷新, 重数据要到下一轮才拉; 见 light_first_refresh)。
    await coordinator.async_load_heavy()
    # 首轮只拉车况帧: 里程/能耗/配置/照片留到下一个轮询周期。
    # 实测教训: 网络慢时首轮那 10 来个请求(车况 + 换 token 重试 + 4 个重数据 + 照片)
    # 每个都可能等满 20 秒超时, 把 HA 启动拖了 4 分钟; 而启动其实只需要"车况能用"。
    coordinator.light_first_refresh = True
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryAuthFailed:
        raise
    except Exception as err:  # noqa: BLE001
        raise ConfigEntryNotReady(str(err)) from err
    finally:
        coordinator.light_first_refresh = False

    # ── 行程记录器 ──
    # 数据全部来自轮询帧(云端没有逐条行程接口, 见 trips.py 的模块说明);
    # 挂在协调器上, 每轮 `_refresh_car_data()` 结束时喂一帧。
    from .const import (
        CONF_BATTERY_KWH,
        CONF_TRIP_STORE_MB,
        DEFAULT_BATTERY_KWH,
        DEFAULT_TRIP_STORE_MB,
    )
    from .energy_daily import DailyEnergyV1Store, EnergyDayStore
    from .trips import TripRecorder
    recorder = TripRecorder(
        hass, coordinator.vin,
        capacity_kwh=float(entry.options.get(CONF_BATTERY_KWH) or DEFAULT_BATTERY_KWH),
        # 轨迹存储上限(MB): 0 = 不限制 —— 注意别写成 `or DEFAULT`, 0 是有效值
        store_limit_mb=float(entry.options.get(CONF_TRIP_STORE_MB, DEFAULT_TRIP_STORE_MB) or 0.0),
        poll_seconds_getter=lambda: (
            int(coordinator.update_interval.total_seconds())
            if coordinator.update_interval else DEFAULT_POLL_SECONDS),
    )
    await recorder.async_load()
    try:
        await recorder.async_sync_pending(archive, coordinator.sync_vehicle_id)
    except OSError as err:
        # Keep live state available while the per-entry watchdog retries
        # an interrupted track or ledger write.
        log.warning("行程账本仍在等待存储恢复: %s", type(err).__name__)
    # The paired phone already acquires _poll around its final grants check
    # and manual trip completion. HA uses the same per-vehicle boundary.
    coordinator._poll = recorder.transition_lock
    coordinator.trips = recorder
    entry.async_create_background_task(hass, coordinator.async_watch_trip_timeout(), "leapmotor trip timeout")
    # ── 官方逐日能耗缓存(getEC; 见 energy_daily.py)──
    # 卡片/传感器的「每日耗电」数据源。已完结的日子拉一次进持久缓存, 历史不变。
    energy_days = EnergyDayStore(hass, coordinator.vin)
    await energy_days.async_load()
    coordinator.energy_days = energy_days
    daily_energy_v1 = DailyEnergyV1Store(hass, coordinator.vin, time_zone=zone.key)
    await daily_energy_v1.async_load()
    coordinator.daily_energy_v1 = daily_energy_v1
    from .charging import ChargeRecorder
    from .official_charge import OfficialChargeStore, official_cache_scope
    scope = official_cache_scope(coordinator.session.account_id, coordinator.vin)
    charges = ChargeRecorder(hass, coordinator.vin,
                             capacity_kwh=float(entry.options.get(CONF_BATTERY_KWH) or DEFAULT_BATTERY_KWH),
                             timezone=zone, account_scope=scope)
    await charges.async_load()
    official_charges = OfficialChargeStore(hass, coordinator.vin, account_scope=scope)
    try:
        await official_charges.async_load()
    except Exception as err:  # the live account can fetch a fresh snapshot
        log.warning("官方充电缓存加载失败: %s", type(err).__name__)
        official_charges = OfficialChargeStore(hass, coordinator.vin, account_scope=scope)
    coordinator.official_charges = official_charges
    if official_charges.available:
        charges.apply_official(official_charges.match(charges.sessions))
    else:
        charges.clear_official()
    coordinator.charges = charges
    coordinator.sync_official_account()
    try:
        from .charge_history import ChargeHistoryIndex
        charge_history = ChargeHistoryIndex(hass, coordinator.vin)
        await charge_history.async_load()
        charges.attach_history(charge_history, official_available=bool(coordinator.official_charges.available))
        coordinator.charge_history_index = charge_history
    except Exception as err:  # noqa: BLE001
        log.warning("充电历史索引未就绪(旧充电记录继续可用): %s", type(err).__name__)
    if charges.account_scope:
        entry.async_create_background_task(
            hass, coordinator.async_sync_official_charges(force=True),
            "leapmotor official charge sync")
    # Use an entry-owned task. HA cancels and joins it on unload, even while it
    # is waiting for an unavailable archive to recover (issue #8).
    entry.async_create_background_task(
        hass, _async_retry_sync_history(hass, coordinator),
        "leapmotor raw history migration")
    from .fuel_daily import FuelDayRecorder
    fuel_days = FuelDayRecorder(hass, coordinator.vin, zone)
    await fuel_days.async_load()
    coordinator.fuel_days = fuel_days
    if coordinator.state is not None:
        charges.process(coordinator.state)
        await coordinator._sync_associate_live_record("charge", _time.time())
    _register_ws_api(hass)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # ⚠️ 这里**故意不注册"条目更新就重载"的监听器**(定位到的重载风暴):
    # 集成每 ~2 小时把续期后的 token 写回条目(data 变化), 而 HA 的 update listener
    # 在**任何**条目变化(含仅 data)时都会触发 —— 于是每天几十次整批实体 unavailable、
    # 内存态(乐观状态/照片窗口/行程记录器)反复重建。正确做法:
    #   * 选项变更 → 由 OptionsFlowWithReload 自动重载(见 config_flow), 两者 HA 明确互斥;
    #   * token 落盘 → 什么都不该发生;
    #   * 重新认证写回新会话 → 由认证流程自己调度一次重载。
    return True


async def _async_retry_sync_history(hass: HomeAssistant, coordinator) -> None:
    """Let normal collection own archive recovery. Retry only the missing history."""
    delay = 60
    while True:
        if coordinator.sync_archive.ready and coordinator.sync_vehicle_id:
            if await _async_import_sync_history(hass, coordinator):
                return
            await asyncio.sleep(delay)
            delay = min(delay * 2, 3600)
        else:
            await asyncio.sleep(60)


async def _async_import_sync_history(hass: HomeAssistant, coordinator) -> bool:
    """Import retained history without delaying existing entities or changing old Stores."""
    from .trips import COORDS_VERSION
    archive, vid = coordinator.sync_archive, coordinator.sync_vehicle_id
    recorder, charges = coordinator.trips, coordinator.charges
    if recorder.pending_ledger_commit:
        return False
    # Legacy rows have no VIN of their own. Check both per-VIN Stores and
    # the entry, then have the archive worker verify each read and write.
    vin = str(getattr(coordinator, "vin", "") or "").strip().upper()
    if not vin or any(str(getattr(owner, "vin", "") or "").strip().upper() != vin
                      for owner in (recorder, charges)):
        return False

    async def scoped(operation, *args):
        return await hass.async_add_executor_job(archive.run, operation, vid, *args, vin)

    try:
        await scoped("set_migration_status", "pending")
        active = recorder.active
        history = ([active] if active else []) + list(recorder.trips)
        missing = set(await scoped("legacy_pending", "trip", [trip.id for trip in history]))
        for trip in history:
            if trip.id not in missing:
                continue
            if trip is active:
                if recorder.active is not active:
                    continue  # A transition during preflight owns this trip now.
                track = list(recorder._points)
            else:
                track = await recorder.track(trip.id, 0) if trip.point_count and not trip.track_dropped else []
            await scoped("import_legacy", "trip", trip.id, track,
                {"started_at":trip.started_at or None,"ended_at":trip.ended_at or None,
                 "recording":trip is active,"partial":trip.frozen or trip.approx_time,
                 "track_dropped":trip.track_dropped,"coordinate_version":COORDS_VERSION})
        sessions = list(charges.sessions)
        missing = set(await scoped("legacy_pending", "charge", [str(s.get("id") or "") for s in sessions]))
        for session in sessions:
            if str(session.get("id") or "") not in missing:
                continue
            samples, socs = session.get("power_samples", []), session.get("soc_samples", [])
            points = [[row[0], socs[i] if i<len(socs) else None] for i,row in enumerate(samples)]
            await scoped("import_legacy", "charge",
                str(session.get("id") or ""), points,
                {"started_at":session.get("started_at"),"ended_at":session.get("ended_at"),"partial":session.get("partial")})
        await scoped("set_migration_status", "complete")
        return True
    except Exception as err:
        if isinstance(err, ValueError) and str(err) == "vehicle_unavailable":
            # Let the next poll register this entry again without overwriting a
            # newer binding or changing another car's status in the shared DB.
            if coordinator.sync_vehicle_id == vid:
                coordinator.sync_vehicle_id = ""
            log.warning("历史同步车辆不匹配，等待重新登记后重试")
            return False
        try:
            await scoped("set_migration_status", "partial")
        except Exception:
            pass
        log.warning("旧历史同步迁移未完成(保留旧记录并下次重试): %s", type(err).__name__)
        return False


def _register_ws_api(hass: HomeAssistant) -> None:
    """注册给前端卡片用的 WebSocket 命令(幂等)。"""
    try:
        from .ws_api import async_register as _reg
        _reg(hass)
    except Exception as err:  # noqa: BLE001
        log.warning("注册行程 WebSocket 命令失败(卡片会退化成只读属性): %s", err)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is not None:
        coordinator.app_unloading = True
    try:
        ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    except BaseException:
        if coordinator is not None:
            coordinator.app_unloading = False
        raise
    if not ok and coordinator is not None:
        coordinator.app_unloading = False
    if ok:
        coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if coordinator is not None:
            archive = getattr(coordinator, "sync_archive", None)
            if archive is not None and archive.ready:
                try:
                    await hass.async_add_executor_job(
                        archive.run, "add_capture_event", coordinator.sync_vehicle_id,
                        {"event":"collector_stopped", "occurred_at_ms":int(_time.time()*1000),
                         "origin":"leapmotor_cloud", "request_result":"entry unloaded"}, coordinator.vin or "")
                except Exception as err:
                    log.warning("同步采集卸载事实写入失败: %s: %s", type(err).__name__, err)
            from .account_runtime import detach
            detach(coordinator)
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return ok
