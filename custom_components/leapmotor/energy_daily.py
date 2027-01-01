"""逐日行驶能耗取自 getEC 的驱动、空调和其他分项，不含驻停与待机。

云端 accumulatedEnergyConsume 常缺报，不能代替分项合计。
"""
from __future__ import annotations

import logging
import math
import time
from datetime import date, datetime, time as datetime_time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

STORE_VERSION = 1
ENERGY_FETCH_BUDGET_WS = 10  # 补拉预算以天为单位，分别限制单次 WebSocket 请求与后台轮询。
ENERGY_FETCH_BUDGET_HEAVY = 3
ENERGY_TODAY_TTL_SECONDS = 1800
ENERGY_MISS_RETRY_SECONDS = 3600
ENERGY_KEEP_DAYS = 400
V1_STORE_KEY = "daily_energy_v1"
V1_STORE_VERSION = 2
V1_TODAY_TTL_SECONDS = 1800
V1_MISS_RETRY_SECONDS = 3600


def parse_getec_day(resp: Any) -> dict[str, float] | str | None:
    """返回能耗分项（kWh）、明确无数据的 "empty" 或需要重试的 None。

    查询终点晚于当前时间可能返回 code=2，按可重试错误处理。
    """
    if not isinstance(resp, dict):
        return None
    data = resp.get("data")
    if isinstance(data, dict) and any(
            k in data for k in ("driverEC", "acEC", "otherEC")):
        def _f(v: Any) -> float | None:
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        driver, ac, other = _f(data.get("driverEC")), _f(data.get("acEC")), _f(data.get("otherEC"))
        total = sum(v for v in (driver, ac, other) if v is not None)
        return {"driver": driver, "ac": ac, "other": other, "total": round(total, 2)}
    code = resp.get("code", resp.get("result"))
    msg = str(resp.get("message") or "")
    if code == 100 or "未找到数据" in msg or "no data" in msg.lower():
        return "empty"
    return None


def parse_getec_day_v1(resp: Any) -> dict[str, float] | str | None:
    """v1 要求三个分项均为有限非负数，拒绝布尔值，缺报时不补零。"""
    if not isinstance(resp, dict):
        return None
    data = resp.get("data")
    code = resp.get("code", resp.get("result"))
    message = str(resp.get("message") or "")
    if code == 100 or "未找到数据" in message or "no data" in message.lower():
        return "empty"
    if not isinstance(data, dict) or set(("driverEC", "acEC", "otherEC")) - set(data):
        return None

    def component(value: Any) -> float | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, str):
            if not value or value.strip() != value:
                return None
            try:
                value = float(value)
            except ValueError:
                return None
        if not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else None

    driver, ac, other = (component(data[key]) for key in ("driverEC", "acEC", "otherEC"))
    if driver is None or ac is None or other is None:
        return None
    total = driver + ac + other
    if not math.isfinite(total):
        return None
    return {"driver": driver, "ac": ac, "other": other, "total": total}


def day_windows_v1(days: int, zone: ZoneInfo, now: float | None = None) -> list[tuple[str, int, int]]:
    """HA-configured local calendar windows as closed integer-second ranges."""
    if not isinstance(days, int) or days < 1 or days > 31:
        raise ValueError("invalid_format")
    generated = int(time.time() if now is None else now)
    today = datetime.fromtimestamp(generated, zone).date()
    out: list[tuple[str, int, int]] = []
    for offset in range(days - 1, -1, -1):
        current = today - timedelta(days=offset)
        start_local = datetime.combine(current, datetime_time.min, zone)
        next_local = datetime.combine(current + timedelta(days=1), datetime_time.min, zone)
        start = int(start_local.timestamp())
        natural_end = int(next_local.timestamp()) - 1
        end = generated if offset == 0 else natural_end
        out.append((current.isoformat(), start, min(end, natural_end)))
    return out


class DailyEnergyV1Store:
    """Isolated strict cache; old EnergyDayStore values are never promoted."""

    def __init__(self, hass: Any, vin: str, store: Any = None, *, time_zone: str) -> None:
        self.time_zone = time_zone
        self.vin = str(vin or "").strip().upper()
        if store is not None:
            self._store = store
        else:
            from homeassistant.helpers.storage import Store
            self._store = Store(hass, V1_STORE_VERSION, f"leapmotor_{self.vin}_{V1_STORE_KEY}")
        self._days: dict[str, dict] = {}
        self._tried: dict[str, float] = {}

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        raw_days = data.get("days") if isinstance(data, dict) else {}
        self._days = {}
        for day, value in (raw_days or {}).items():
            if self._valid_record(day, value):
                self._days[str(day)] = value
        raw_tried = data.get("tried") if isinstance(data, dict) else {}
        now = time.time()
        self._tried = {str(day): float(at) for day, at in (raw_tried or {}).items()
                       if self._valid_day(day) and self._number(at)
                       and float(at) <= now + 300 and now - float(at) < 86400 * 2}

    @staticmethod
    def _number(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)) and float(value) >= 0

    @staticmethod
    def _integer(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0

    @staticmethod
    def _valid_day(value: Any) -> bool:
        if not isinstance(value, str):
            return False
        try:
            return date.fromisoformat(value).isoformat() == value
        except ValueError:
            return False

    def _valid_record(self, day: Any, value: Any) -> bool:
        if not self._valid_day(day) or not isinstance(value, dict):
            return False
        time_zone = value.get("time_zone")
        if (str(value.get("vin") or "").strip().upper() != self.vin
                or value.get("day") != day or not isinstance(time_zone, str) or not time_zone
                or not all(self._number(value.get(key))
                           for key in ("driver", "ac", "other", "total"))
                or not all(self._integer(value.get(key))
                           for key in ("start_ts", "end_ts", "at"))
                or value["end_ts"] < value["start_ts"]):
            return False
        total = float(value["driver"]) + float(value["ac"]) + float(value["other"])
        return math.isclose(float(value["total"]), total, rel_tol=1e-12, abs_tol=1e-12)

    def _dump(self) -> dict[str, Any]:
        if len(self._days) > ENERGY_KEEP_DAYS:
            for day in sorted(self._days)[:-ENERGY_KEEP_DAYS]:
                self._days.pop(day, None)
        return {"contract_version": 1, "vin": self.vin,
                "days": self._days, "tried": self._tried}

    def _save_soon(self) -> None:
        self._store.async_delay_save(self._dump, 5)

    def record(self, day: str, parsed: dict[str, float], time_zone: str, start: int, end: int,
               now: float | None = None) -> None:
        if (not self._valid_day(day) or time_zone != self.time_zone
                or not isinstance(parsed, dict)):
            raise ValueError("invalid_format")
        components = [parsed.get(key) for key in ("driver", "ac", "other")]
        if not all(self._number(value) for value in components):
            raise ValueError("invalid_format")
        bounds = (start, end)
        if not all(self._integer(value) for value in bounds) or end < start:
            raise ValueError("invalid_format")
        stamp = int(time.time() if now is None else now)
        if stamp < 0:
            raise ValueError("invalid_format")
        driver, ac, other = (float(value) for value in components)
        total = driver + ac + other
        if not math.isfinite(total):
            raise ValueError("invalid_format")
        self._days[day] = {"vin": self.vin, "day": day, "time_zone": time_zone,
                           "start_ts": int(start), "end_ts": int(end),
                           "driver": driver, "ac": ac,
                           "other": other, "total": total, "at": stamp}
        self._tried.pop(day, None)
        self._save_soon()

    def miss(self, day: str, now: float | None = None) -> None:
        if not self._valid_day(day):
            raise ValueError("invalid_format")
        self._tried[day] = float(time.time() if now is None else now)
        self._save_soon()

    def _cached(self, day: str, time_zone: str, start: int, end: int,
                *, today: bool) -> dict | None:
        value = self._days.get(day)
        if (time_zone != self.time_zone or not value or not self._valid_record(day, value)
                or value.get("time_zone") != time_zone or value.get("start_ts") != start):
            return None
        if today:
            if value.get("end_ts") < start or value.get("end_ts") > end:
                return None
        elif value.get("end_ts") != end:
            return None
        return value

    def state(self, day: str, time_zone: str, start: int, end: int,
              *, today: bool, now: float) -> tuple[dict, str] | None:
        value = self._cached(day, time_zone, start, end, today=today)
        if value is None:
            return None
        if not today:
            return value, "ready"
        failed_at = float(self._tried.get(day, 0.0))
        if failed_at > float(value["at"]) or now - float(value["at"]) >= V1_TODAY_TTL_SECONDS:
            return value, "stale"
        return value, "ready"

    def get(self, day: str, time_zone: str, start: int, end: int,
            *, today: bool = False, now: float | None = None) -> dict | None:
        state = self.state(day, time_zone, start, end, today=today,
                           now=float(time.time() if now is None else now))
        return state[0] if state else None

    def plan(self, windows: list[tuple[str, int, int]], time_zone: str, now: float, budget: int) -> list[tuple[str, int, int]]:
        todo = []
        today = windows[-1][0] if windows else ""
        for item in windows:
            day, start, end = item
            is_today = day == today
            state = self.state(day, time_zone, start, end, today=is_today, now=now)
            if not is_today and state is not None:
                continue
            if is_today and state is not None and state[1] == "ready":
                continue
            failed_at = float(self._tried.get(day, 0.0))
            if failed_at and now - failed_at < V1_MISS_RETRY_SECONDS:
                continue
            todo.append(item)
            if len(todo) >= max(1, int(budget)): break
        return todo


def compose_days_v1(windows: list[tuple[str, int, int]], parsed_days: dict[str, dict],
                    km_by_day: dict[str, float], km_sources: dict[str, str],
                    trip_by_day: dict[str, dict],
                    *, now: float, today: str,
                    official_status: dict[str, str] | None = None) -> list[dict]:
    """Compose source-aware v1 rows without filling unknown values with zero."""
    statuses = official_status or {}

    def metric(value: Any) -> float | None:
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if math.isfinite(number) and number >= 0 else None

    out = []
    for day, start, end in windows:
        official = parsed_days.get(day)
        trip = trip_by_day.get(day) or {}
        km = metric(km_by_day.get(day))
        km_src = km_sources.get(day) if km is not None else None
        if km_src not in ("official", "trip"):
            km = km_src = None
        if km is None:
            km = metric(trip.get("km"))
            km_src = "trip" if km is not None else None
        if km is None:
            km_status = "pending" if day == today else "unavailable"
        else:
            km_status = "ready"
        drv = metric(official.get("driver")) if official else None
        ac = metric(official.get("ac")) if official else None
        oth = metric(official.get("other")) if official else None
        official_valid = False
        if drv is not None and ac is not None and oth is not None:
            official_total = drv + ac + oth
            recorded_total = metric(official.get("total")) if official else None
            if (recorded_total is not None and math.isfinite(official_total)
                    and math.isclose(recorded_total, official_total, rel_tol=1e-12, abs_tol=1e-12)):
                kwh, kwh_src = official_total, "official"
                kwh_status = statuses.get(day, "ready")
                if kwh_status not in ("ready", "stale"):
                    kwh_status = "stale"
                official_valid = True
        if not official_valid and (trip_kwh := metric(trip.get("kwh"))) is not None:
            kwh, kwh_src, kwh_status = trip_kwh, "trip", "ready"
            drv = ac = oth = None
        elif not official_valid:
            kwh = kwh_src = drv = ac = oth = None
            kwh_status = "pending" if day == today else "unavailable"
        eff = round(kwh / float(km) * 100.0, 1) if km is not None and float(km) > 0.5 and kwh is not None and kwh > 0 else None
        out.append({"day": day, "start_ts": int(start), "end_ts": int(end),
                    "km": round(float(km), 1) if km is not None else None, "km_src": km_src,
                    "km_status": km_status, "kwh": kwh,
                    "kwh_src": kwh_src, "kwh_status": kwh_status, "eff": eff,
                    "drv": drv, "ac": ac, "oth": oth})
    return out


def trip_rows_by_windows_v1(trips: list[Any], windows: list[tuple[str, int, int]],
                            zone: ZoneInfo) -> dict[str, dict[str, float | None]]:
    """Bucket completed trips by HA-configured local day, with same-zone windows."""
    if not windows:
        return {}
    first_begin = min(begin for _, begin, _ in windows)
    last_end = max(end for _, _, end in windows)
    ended_by_day: dict[str, list[tuple[Any, int]]] = {}
    first_stamp: int | None = None
    for trip in trips:
        value = getattr(trip, "ended_at", None)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)) and value > 0:
            stamp = int(value)
            if first_stamp is None or stamp < first_stamp:
                first_stamp = stamp
            if first_begin <= stamp <= last_end:
                day = datetime.fromtimestamp(stamp, zone).date().isoformat()
                ended_by_day.setdefault(day, []).append((trip, stamp))
    first_day = (datetime.fromtimestamp(first_stamp, zone).date().isoformat()
                 if first_stamp is not None else None)
    rows: dict[str, dict[str, float | None]] = {}
    for day, begin, end in windows:
        known = first_day is not None and day >= first_day
        km = 0.0 if known else None
        kwh = 0.0 if known else None
        for trip, stamp in ended_by_day.get(day, ()):
            if stamp < begin or stamp > end:
                continue
            distance = getattr(trip, "distance_km", None)
            energy = getattr(trip, "energy_kwh", None)
            if (isinstance(distance, (int, float)) and not isinstance(distance, bool)
                    and math.isfinite(float(distance)) and float(distance) >= 0):
                km = float(km or 0.0) + float(distance)
            if (isinstance(energy, (int, float)) and not isinstance(energy, bool)
                    and math.isfinite(float(energy)) and float(energy) >= 0):
                kwh = float(kwh or 0.0) + float(energy)
        rows[day] = {"km": round(km, 1) if km is not None else None,
                     "kwh": round(kwh, 2) if kwh is not None else None}
    return rows


class EnergyDayStore:
    """按日缓存官方能耗，单独记录空结果和失败的尝试时间以限制重试频率。"""

    def __init__(self, hass: Any, vin: str, store: Any = None) -> None:
        self.vin = vin
        if store is not None:
            self._store = store
        else:
            from homeassistant.helpers.storage import Store
            self._store = Store(hass, STORE_VERSION, f"leapmotor_{vin}_energy_days")
        self._days: dict[str, dict] = {}
        self._tried: dict[str, float] = {}

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        days = data.get("days") if isinstance(data, dict) else {}
        self._days = {str(k): v for k, v in (days or {}).items()
                      if isinstance(v, dict) and isinstance(v.get("total"), (int, float))}
        tried = data.get("tried") if isinstance(data, dict) else {}
        now = time.time()
        self._tried = {str(k): float(v) for k, v in (tried or {}).items()
                       if isinstance(v, (int, float)) and now - float(v) < 86400 * 2}
        log.debug("官方逐日能耗缓存: 已载入 %d 天", len(self._days))

    def _dump(self) -> dict[str, Any]:
        self._prune()
        return {"days": self._days, "tried": self._tried}

    def _save_soon(self, delay: int = 5) -> None:
        self._store.async_delay_save(self._dump, delay)

    def _prune(self) -> None:
        if len(self._days) > ENERGY_KEEP_DAYS:
            for day in sorted(self._days)[:len(self._days) - ENERGY_KEEP_DAYS]:
                self._days.pop(day, None)
        if len(self._tried) > 3:
            for day in sorted(self._tried)[:-3]:
                self._tried.pop(day, None)

    def snapshot(self) -> dict[str, dict]:
        return self._days

    def get(self, day: str) -> dict | None:
        return self._days.get(day)

    def record(self, day: str, parsed: dict, now: float | None = None) -> None:
        self._days[day] = {"driver": parsed.get("driver"), "ac": parsed.get("ac"),
                           "other": parsed.get("other"), "total": parsed.get("total"),
                           "empty": False, "at": now or time.time()}
        self._tried.pop(day, None)
        self._save_soon()

    def record_empty(self, day: str, now: float | None = None,
                     *, is_today: bool = False) -> None:
        """历史日期明确无数据时记零，今天只记尝试时间，以便回退到本地记录。"""
        now = now or time.time()
        if is_today:
            self._tried[day] = now
        else:
            self._days[day] = {"driver": 0.0, "ac": 0.0, "other": 0.0, "total": 0.0,
                               "empty": True, "at": now}
        self._save_soon()

    def record_miss(self, day: str, now: float | None = None, *, is_today: bool = False) -> None:
        """请求失败时只记录尝试时间。"""
        self._tried[day] = now or time.time()
        self._save_soon()

    def plan(self, windows: list[tuple[str, float, float]], now: float,
             *, fetch_today: bool, budget: int,
             today_ttl: float = ENERGY_TODAY_TTL_SECONDS,
             retry_after: float = ENERGY_MISS_RETRY_SECONDS) -> list[tuple[str, int, int]]:
        """按时间顺序补齐缺失日期。最后一个窗口视为今天，单独应用 TTL。"""
        today = windows[-1][0] if windows else ""
        todo: list[tuple[str, int, int]] = []
        for day, begin, end in windows:
            last = self._tried.get(day, 0.0)
            if day == today:
                if not fetch_today:
                    continue
                entry = self._days.get(day)
                last = max(float(entry["at"]) if entry else 0.0, last)
                if now - last < today_ttl:
                    continue
            else:
                if day in self._days:
                    continue
                if last > 0 and now - last < retry_after:
                    continue
            todo.append((day, int(begin), int(end)))
            if len(todo) >= budget:
                break
        return todo

    def missing(self, windows: list[tuple[str, float, float]],
                now: float | None = None) -> int:
        """排除今天和仍在冷却的日期，避免卡片在无法补拉时持续重试。"""
        now = now or time.time()
        today = windows[-1][0] if windows else ""
        return sum(1 for day, _b, _e in windows
                   if day != today and day not in self._days
                   and now - self._tried.get(day, 0.0) >= ENERGY_MISS_RETRY_SECONDS)


def compose_days(windows: list[tuple[str, float, float]],
                 km_by_day: dict[str, float],
                 official: dict[str, dict],
                 trip_by_day: dict[str, dict],
                 min_eff_km: float = 0.5) -> tuple[list[dict], str]:
    """按天优先采用官方能耗，缺失时回退到本地行程。返回逐日数据与总体来源。"""
    out: list[dict] = []
    n_off = n_trip = 0
    for day, _begin, _end in windows:
        entry = official.get(day)
        t = trip_by_day.get(day) or {}
        km = km_by_day.get(day)
        if km is None and t.get("km") is not None:
            km = t.get("km")
        if entry is not None and entry.get("total") is not None:
            kwh = float(entry["total"])
            kwh_src = "official"
            n_off += 1
        elif t.get("kwh") is not None:
            kwh = float(t["kwh"])
            kwh_src = "trip"
            n_trip += 1
        else:
            kwh, kwh_src = None, None
        eff = None
        if km is not None and kwh is not None and float(km) > min_eff_km and kwh > 0:
            eff = round(kwh / float(km) * 100.0, 1)
        out.append({
            "day": day,
            "km": (round(float(km), 1) if km is not None else None),
            "kwh": (round(kwh, 2) if kwh is not None else None),
            "eff": eff,
            "kwh_src": kwh_src,
            "drv": entry.get("driver") if entry else None,
            "ac": entry.get("ac") if entry else None,
            "oth": entry.get("other") if entry else None,
        })
    if n_off and n_trip:
        source = "mixed"
    elif n_off:
        source = "official"
    elif n_trip:
        source = "trip"
    else:
        source = "official"
    return out, source
