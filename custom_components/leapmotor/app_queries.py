"""Bounded, read-only LeapMore statistics and media. Never forward cloud URLs or credentials."""
from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from http.client import HTTPException
from math import ceil
import re
import secrets
from time import monotonic
from urllib.parse import urlsplit
import weakref

from .api import EP_CHARGE_DETAIL, EP_MILEAGE_DETAIL
from .app_journal import fingerprint
from .app_models import (AppError, CST, DAY, cloud_data, codes, fields, integer, model_year, now_ms,
                         num, require, require_vin, share_expiry)

PACKAGE_LIMIT = 32 * 1024 * 1024
CHUNK_BYTES = 512 * 1024
TRANSFER_LIMIT = 4
CACHE_BYTES = 2 * PACKAGE_LIMIT
TRANSFER_LIFETIME = 300
TRANSFER_IDLE = 60
GRANT_LIFETIME = 20


def _day(value):
    require(isinstance(value, str) and re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", value))
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise AppError("invalid_format") from None


def _time(day):
    return int(datetime.combine(day, time.min, tzinfo=CST).timestamp() * 1000)


def _daily(data, vin):
    rows = []
    for row in data.get("detail") or []:
        if isinstance(row, dict):
            require_vin(row, vin)
            try:
                day = _day(str(row.get("day", ""))[:10])
            except AppError:
                continue
            rows.append({"day": day.isoformat(), "km": num(row.get("accumulatedMileage"), 0)})
    return rows


def _charge(row, vin, location):
    if not isinstance(row, dict):
        return None
    require_vin(row, vin)
    start = integer(row.get("chargeGunStartTs"), 10**12, 10**13)
    end = integer(row.get("chargeGunEndTs"), 10**12, 10**13)
    if not start or not end or end <= start:
        return None
    kind = str(row.get("chargeType", "")).strip().upper()
    kwh = num(row.get("chargeInEnergy"), 0)
    out = {"id": f"official-{start}-{end}", "source": "live", "startedAt": start, "endedAt": end,
           "type": {"SLOW": "ac", "1": "ac", "QUICK": "dc", "2": "dc"}.get(kind, "unknown"),
           "kwh": kwh, "gridKwh": None, "socStart": None, "socEnd": None, "cost": None,
           "partial": kwh is None, "powers": []}
    if kwh is not None:
        out["energyBasis"] = "official"
    if location:
        lat, lon = num(row.get("chargeStartLatitude"), -90, 90), num(row.get("chargeStartLongitude"), -180, 180)
        if lat is not None and lon is not None and (lat or lon):
            out["position"] = {"at": start, "lat": lat, "lon": lon, "coordinate": "unknown"}
    return out


def _picture(url):
    # No redirects, ambient credentials or user-supplied URLs.
    from http.client import HTTPSConnection
    uri = urlsplit(url)
    host = uri.hostname or ""
    require(uri.scheme in ("http", "https") and not uri.username and not uri.password and
            not uri.fragment and uri.port in (None, 443) and
            re.fullmatch(r"(?:[a-z0-9-]+\.)+(?:leapmotor\.(?:com|cn)|oss-cn-[a-z0-9-]+\.aliyuncs\.com)", host),
            "unavailable")
    limit = 6 * 1024 * 1024
    conn = HTTPSConnection(host, timeout=15)
    try:
        conn.request("GET", uri.path + ("?" + uri.query if uri.query else ""))
        response = conn.getresponse()
        require(response.status == 200, "unavailable")
        blob = response.read(limit + 1)
        require(len(blob) <= limit, "unavailable")
    finally:
        conn.close()
    if blob.startswith(b"\xff\xd8\xff"):
        mime = "jpeg"
    elif blob.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "png"
    elif blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        mime = "webp"
    else:
        raise AppError("unavailable")
    return "data:image/" + mime + ";base64," + base64.b64encode(blob).decode("ascii")


def _urls(*objects):
    urls = []
    for data in objects:
        if isinstance(data, dict):
            for field in ("shareBindUrl", "url", "imageUrl", "picUrl", "carPic"):
                candidate = data.get(field)
                if isinstance(candidate, str) and candidate.startswith(("https://", "http://")) and candidate not in urls:
                    urls.append(candidate)
    return urls[:5]


def _model_fields(data):
    model = data.get("modelParam")
    allowed = ("carType", "year", "carTypeCode", "colorCode", "seat", "roofColor", "sdkVersion",
               "theme", "alias", "radius", "offset")
    if not isinstance(model, dict):
        return {}
    fields = {k: model[k] for k in allowed if k in model and
              (type(model[k]) in (float, int) and num(model[k]) is not None or
               isinstance(model[k], str) and re.fullmatch(r"[\w \-.,#]{1,120}", model[k]))}
    # The viewer uses a textual identifier. Keep leading zeros on existing strings.
    car_type = fields.pop("carType", None)
    if isinstance(car_type, str):
        if car_type.strip():
            fields["carType"] = car_type
    elif (identifier := integer(car_type, 1, 2**53 - 1)) is not None:
        fields["carType"] = str(identifier)
    return fields


def _package(client, vin, key, *, limit=PACKAGE_LIMIT, encoded=True):
    require(2 <= limit <= PACKAGE_LIMIT, "unavailable")
    blob = client.fetch_asset_zip(vin, key, max_bytes=limit + 1)
    require(isinstance(blob, bytes) and len(blob) <= limit
            and blob.startswith((b"PK", b"\x1f\x8b")), "unavailable")
    return base64.b64encode(blob).decode("ascii") if encoded else blob


async def _media(operation, params, client, vehicle, check, *, raw_budget=None):
    vin = vehicle["vin"]
    fields(params, optional=("purpose",) if operation == "manifest" else ())
    require(params.get("purpose", "model") in ("picture", "model"))

    async def images(urls, *, optional=False):
        images = []
        for url in urls:
            await check()
            try:
                images.append(await asyncio.to_thread(_picture, url))
            except (AppError, HTTPException, OSError, ValueError):
                continue
        require(optional or not urls or images, "unavailable")
        return images

    if operation == "parking":
        require(vehicle["grants"]["location"], "forbidden")
        if vehicle.get("parkingPhotoSupported") is False:
            return {"url": None, "uploadTime": None}
        response = await asyncio.to_thread(client.get_chassis_picture, vin)
        data = cloud_data(response, vin, allow_empty=True)
        if data is None:
            data = {}
        require(isinstance(data, dict), "unavailable")
        url = data.get("fileUrl")
        picture = None
        if isinstance(url, str) and url:
            await check()
            picture = await asyncio.to_thread(_picture, url)
        return {"url": picture, "uploadTime": num(data.get("uploadTime"), 0)}
    if operation == "pictures":
        response = await asyncio.to_thread(client.get_car_picture, vin)
        data = cloud_data(response, vin, allow_empty=True)
        return [] if response.get("code", response.get("result")) == 100 else await images(_urls(data, response))

    urls = []
    for query in ({"vin": vin, "deviceID": client.session.device_id, "osVersion": "120.0.6099.230"}, {"vin": vin}):
        await check()
        response = await asyncio.to_thread(client.car_call, "v3/api/carpicture/3d/key", query)
        nested = cloud_data(response, vin, allow_empty=True)
        if response.get("code", response.get("result")) == 100:
            data = {}
            continue
        data = nested if isinstance(nested, dict) and nested else response
        require_vin(data.get("modelParam"), vin)
        urls = list(dict.fromkeys([*urls, *_urls(data, response)]))[:5]
        if params.get("purpose") == "picture" and urls or any(data.get(field) for field in
                ("h5Key", "srcKey", "modelParam", "modelType", "modelVersion")):
            break
    model = _model_fields(data)
    kind = integer(data.get("modelType"), 0, 3) or 0
    if not kind:
        if data.get("h5Key") and data.get("srcKey"):
            kind = 3
        elif urls:
            kind = 2
        elif not model and not data.get("modelVersion"):
            kind = 1
    keys = (data.get("h5Key"), data.get("srcKey"))
    complete = (model.get("carType") and model.get("year") and callable(getattr(client, "fetch_asset_zip", None))
                and all(isinstance(key, str) and 1 <= len(key) <= 4096 for key in keys))
    if operation == "manifest":
        version = str(data.get("modelVersion", ""))
        version = version if re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){0,3}", version) else ""
        result = {"modelType": kind, "modelVersion": version, "modelParam": model}
        if kind == 3 and complete:
            result["packageDelivery"] = "chunks-v1"
        picture = {"urls": await images(urls, optional=kind == 3 and params.get("purpose") != "picture")}
        if "carType" in model:
            picture["carType"] = model["carType"]
        if (year := model_year(model.get("year"))) is not None:
            picture["year"] = year
        return {"data": result, "picture": picture}
    if kind == 2 or not kind and not any(keys) and urls:
        raise AppError("picture_only")
    if kind == 1 or not kind and not any(keys) and not model and not data.get("modelVersion"):
        raise AppError("no_model")
    require(complete and (raw_budget is None or kind == 3), "unavailable")
    result = {"modelParam": model}
    for key, name in zip(keys, ("h5", "src")):
        await check()
        if raw_budget is None:
            result[name] = await asyncio.to_thread(_package, client, vin, key)
        else:
            # A cancelled request cannot release its allocation while a
            # blocking download is still reading into memory on a worker.
            task = asyncio.create_task(asyncio.to_thread(
                _package, client, vin, key, limit=min(raw_budget, PACKAGE_LIMIT), encoded=False))
            try:
                result[name] = await asyncio.shield(task)
            except asyncio.CancelledError:
                await asyncio.gather(task, return_exceptions=True)
                raise
            raw_budget -= len(result[name])
    if raw_budget is None:
        await check(upstream=True)
    return result


def _vehicle_authority(vehicle):
    if vehicle is None:
        return None
    raw = vehicle.raw
    rights = {k: codes(raw[k]) for k in (
        "rightList", "moduleRights", "viewPermissionList", "carPermissionList", "permissionList") if k in raw}
    return fingerprint([str(vehicle.vin).strip().upper(), vehicle.car_id, vehicle.source, vehicle.car_type,
                        share_expiry(raw), rights])


def _account_authority(items, vin):
    matches = [car for car in items if str(car.vin).strip().upper() == vin.strip().upper()]
    require(len(matches) == 1, "vehicle_unavailable")
    return _vehicle_authority(matches[0])


def _local_authority(coordinator):
    session = coordinator.client.session
    return fingerprint([_vehicle_authority(getattr(coordinator, "vehicle", None)),
                        getattr(session, "account_id", ""), getattr(session, "device_id", ""),
                        getattr(session, "phone", "")])


def _reference(obj):
    try:
        return weakref.ref(obj)
    except TypeError:
        # A slot-only host context may not support weak references.
        return lambda: obj


@dataclass(slots=True, repr=False)
class _Transfer:
    key: str
    token_hash: str
    device_hash: str
    vehicle_ref: str
    scopes: frozenset
    vin: str
    coordinator: Callable[[], object]
    source: Callable[[], object]
    local_authority: str
    account_authority: str
    share_until: int
    grant_until: float
    payload: dict | None = None
    offset: int = 0
    deadline: float = 0
    expires: float = 0
    timer: asyncio.TimerHandle | None = None


class PackageDelivery:
    """One bounded in-memory store per AppService. Only the next chunk can be read."""

    def __init__(self):
        self._entries: dict[str, _Transfer] = {}
        self._download = asyncio.Lock()

    def _remove(self, entry):
        self._entries.pop(entry.key, None)
        entry.payload = None
        if entry.timer:
            entry.timer.cancel()
            entry.timer = None

    def _expire(self):
        now = monotonic()
        for entry in list(self._entries.values()):
            if entry.expires and entry.expires <= now:
                self._remove(entry)

    def observe_devices(self, token, bindings):
        if not self._entries:
            return
        owner = fingerprint(token)
        for entry in list(self._entries.values()):
            if entry.token_hash != owner:
                continue
            b = next((b for b in bindings if b.vehicle_ref == entry.vehicle_ref), None)
            if (not b or b.history_only or not b.scopes >= entry.scopes
                    or fingerprint(b.device_id) != entry.device_hash or b.coordinator is not entry.coordinator()):
                self._remove(entry)

    def observe_account(self, source, items):
        # Also observe refreshes initiated by other phones on the same account.
        for entry in list(self._entries.values()):
            if entry.source() is not source:
                continue
            try:
                changed = _account_authority(items, entry.vin) != entry.account_authority
            except Exception:
                changed = True
            if changed:
                self._remove(entry)

    def _validate(self, entry, binding, source):
        if entry.expires and entry.expires <= monotonic():
            self._remove(entry)
            raise AppError("expired")
        require(self._entries.get(entry.key) is entry, "forbidden")
        c = binding.coordinator
        if (c is not entry.coordinator() or c.vin != entry.vin or source(c) is not entry.source()
                or getattr(c, "app_unloading", False) or getattr(c, "session_problem", None)
                or entry.share_until and entry.share_until <= now_ms()
                or _local_authority(c) != entry.local_authority):
            self._remove(entry)
            raise AppError("forbidden")

    def _chunk(self, entry, offset):
        # The final offset comparison and advance happen without yielding the
        # event loop, including when two clients race the same continuation.
        require(offset == entry.offset, "conflict")
        data = entry.payload
        h5, src = data["h5"], data["src"]
        split, total = len(h5), len(h5) + len(src)
        end = min(offset + CHUNK_BYTES, total)
        if end <= split:
            block = memoryview(h5)[offset:end]
        elif offset >= split:
            block = memoryview(src)[offset - split:end - split]
        else:
            block = h5[offset:] + src[:end - split]
        result = {"transfer_id": entry.key, "offset": offset, "h5_size": split, "src_size": len(src),
                  "chunk": base64.b64encode(block).decode("ascii"), "modelParam": dict(data["modelParam"])}
        if end == total:
            self._remove(entry)
        else:
            entry.offset = end
            if entry.timer:
                entry.timer.cancel()
            now = monotonic()
            entry.expires = min(entry.deadline, now + TRANSFER_IDLE)
            if entry.share_until:
                entry.expires = min(entry.expires, now + (entry.share_until - now_ms()) / 1000)
            entry.timer = asyncio.get_running_loop().call_later(max(0, entry.expires - now), self._remove, entry)
        return result

    async def request(self, params, binding, token, source, authorize):
        require(params.get("delivery") == "chunks-v1")
        owner, device = fingerprint(token), fingerprint(binding.device_id)
        self._expire()
        c = binding.coordinator

        async def checkpoint(*, force=False):
            self._validate(entry, binding, source)
            renew = force or monotonic() >= entry.grant_until
            await authorize(upstream=renew)
            self._validate(entry, binding, source)
            if renew:
                entry.grant_until = monotonic() + GRANT_LIFETIME

        if "transfer_id" in params or "offset" in params:
            fields(params, ("vehicle_ref", "delivery", "transfer_id", "offset"))
            key, offset = params["transfer_id"], params["offset"]
            require(isinstance(key, str) and re.fullmatch("[0-9a-f]{32}", key))
            require(type(offset) is int and 0 < offset < 2 * PACKAGE_LIMIT)
            entry = self._entries.get(key)
            require(entry and entry.payload, "expired")
            require(entry.token_hash == owner and entry.device_hash == device
                    and entry.vehicle_ref == binding.vehicle_ref, "forbidden")
            require(offset == entry.offset, "conflict")
            await checkpoint()
            return self._chunk(entry, offset)

        fields(params, ("vehicle_ref", "delivery"))
        # Only one pair of assets can be downloaded at a time. Enforce the
        # remaining budget in the transport itself, before allocating a blob.
        async with self._download:
            self._expire()
            for other in list(self._entries.values()):
                if other.token_hash == owner and other.vehicle_ref == binding.vehicle_ref:
                    self._remove(other)
            used = sum(len(item.payload[k]) for item in self._entries.values() if item.payload for k in ("h5", "src"))
            require(len(self._entries) < TRANSFER_LIMIT and used + 4 <= CACHE_BYTES, "unavailable")
            vehicle, items = await authorize(upstream=True)
            entry = _Transfer(secrets.token_hex(16), owner, device, binding.vehicle_ref, binding.scopes,
                              vehicle["vin"], _reference(c), _reference(source(c)), _local_authority(c),
                              _account_authority(items, vehicle["vin"]), vehicle["shareExpiresAt"],
                              monotonic() + GRANT_LIFETIME)
            self._entries[entry.key] = entry
            try:
                from .app_commands import scoped_client
                payload = await _media("packages", {}, scoped_client(c), vehicle, checkpoint,
                                       raw_budget=CACHE_BYTES - used)
                await checkpoint(force=True)
                entry.payload = payload
                entry.deadline = monotonic() + TRANSFER_LIFETIME
                return self._chunk(entry, 0)
            except BaseException:
                self._remove(entry)
                raise


class Queries:
    def __init__(self):
        self._daily_cache = OrderedDict()

    async def request(self, operation, params, binding, vehicle, check):
        from .app_commands import scoped_client
        client = scoped_client(binding.coordinator)
        vin = vehicle["vin"]
        group, method = operation.split("/")
        if group == "media":
            return await _media(method, params, client, vehicle, check)
        now = now_ms()
        today = datetime.fromtimestamp(now / 1000, CST).date()

        async def data(fn, *args, allow_empty=False, **kwargs):
            await check()
            response = await asyncio.to_thread(fn, *args, **kwargs)
            result = cloud_data(response, vin, allow_empty=allow_empty)
            require(isinstance(result, dict), "unavailable")
            return result

        async def totals(start, end, allow_empty=False):
            return await data(client.car_call, EP_MILEAGE_DETAIL,
                              {"vin": vin, "begintime": start, "endtime": end}, allow_empty=allow_empty)

        async def parts(start, end):
            report = await data(client.get_lastweek_ec, vin, start // 1000, end // 1000, allow_empty=True)
            return {key: num(report.get(field), 0) for key, field in
                    (("drive", "driverEC"), ("climate", "acEC"), ("other", "otherEC"))}

        if method == "charges":
            fields(params, optional=("includeLocation",))
            require(type(params.get("includeLocation", False)) is bool)
            location = params.get("includeLocation") and vehicle["grants"]["location"]
            start, end = (today - timedelta(days=89)).isoformat(), today.isoformat()
            report = await data(client.get_charge_records, vin, start_time=start, end_time=end, max_pages=1)
            charges, received = {}, 0
            for page in range(1, 11):
                if page > 1:
                    report = await data(client.car_call, EP_CHARGE_DETAIL, {
                        "vin": vin, "timeZone": "UTC+8", "startTime": start, "endTime": end,
                        "pageSize": 100, "pageNum": page}, method="POST")
                rows = report.get("list")
                require(isinstance(rows, list), "unavailable")
                for row in rows:
                    if charge := _charge(row, vin, location):
                        charges[charge["id"]] = charge
                received += len(rows)
                total = integer(report.get("total"), 0, 10**9)
                page_size = integer(report.get("pageSize"), 1, 1000) or 100
                if not rows or (received >= total if total is not None else len(rows) < page_size):
                    break
            return sorted(charges.values(), key=lambda row: -row["startedAt"])
        if method in ("weekly", "composition", "mileage-days"):
            fields(params, ("from", "through"))
            begin, last = _day(params["from"]), _day(params["through"])
            require(begin <= last and (last - begin).days <= 366 and begin <= today)
            start, end = _time(begin), _time(last) + DAY - 1
            if method == "mileage-days":
                rows = _daily(await totals(start, end, True), vin)
                return [r for r in rows if params["from"] <= r["day"] <= params["through"]]
            values = await parts(start, end if method == "weekly" else min(end, now))
            if method == "composition":
                return None if None in values.values() else values
            return None if all(v is None for v in values.values()) else {**params, "parts": values}
        if method == "lifetime":
            fields(params, ("from",))
            start = params["from"]
            require(type(start) is int and 10**12 <= start <= now)
            return num((await totals(start, now)).get("totalEnergy"), 0)
        if method == "energy":
            fields(params, ("days",), ("through",))
            count, through = params["days"], params.get("through", now)
            require(type(count) is int and 1 <= count <= 31 and type(through) is int and 10**12 <= through)
            end = min(through, now)
            last = datetime.fromtimestamp(end / 1000, CST).date()
            first = last - timedelta(days=count - 1)
            mileage = {row["day"]: row["km"] for row in _daily(await totals(_time(first), end, True), vin)}
            results = []
            for i in range(count):
                day = first + timedelta(days=i)
                start = _time(day)
                through_ms = min(end, start + DAY - 1)
                key = (binding.vehicle_ref, vin, client.session.account_id, day)
                covered, kwh = self._daily_cache.get(key, (0, None))
                # A partial day must never become yesterday's total or cover
                # an earlier cutoff. Current-day results can age for 30 minutes.
                if not (covered == through_ms or day == today and 0 <= through_ms - covered < 1_800_000):
                    breakdown = await parts(start, through_ms)
                    kwh = None if None in breakdown.values() else num(sum(breakdown.values()), 0)
                    if kwh is not None and through_ms > covered and (end >= start + DAY - 1 or day == today):
                        self._daily_cache[key] = (through_ms, kwh)
                        if len(self._daily_cache) > 2000:
                            self._daily_cache.popitem(last=False)
                km = mileage.get(day.isoformat())
                results.append({"day": day.isoformat(), "km": km, "kwh": kwh,
                                "efficiency": num(kwh / km * 100) if kwh is not None and km else None})
            return results
        fields(params)
        if method == "mileage-summary":
            month_start = _time(today.replace(day=1))
            report = await totals(month_start, now)
            days = num(report.get("deliveryDays"), 0, 50_000)
            delivered = _time(today) - ceil(days) * DAY if days is not None else None
            prior = delivered is not None and delivered < month_start
            return {"deliveryDays": days, "totalKm": num(report.get("totalmileage"), 0),
                    "totalEnergy": num(report.get("totalEnergy"), 0) if delivered and not prior else None,
                    "lifetimeFrom": delivered if prior else None,
                    "monthKm": num(report.get("totalAccumulatedMileage"), 0), "daily": _daily(report, vin)}
        if method == "rank":
            result = (await data(client.get_energy_rank, vin)).get("rankResult") or {}
            match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*%", str(result.get("rank", "")).strip())
            rank = match[1] + "%" if match and num(match[1], 0, 100) is not None else None
            return {"rank": rank, "efficiency": num(result.get("hundredKmEC"))}
        if method == "fuel":
            report = await data(client.get_plug_energy, vin, allow_empty=True)
            nested = report.get("hundredKmEC")
            primary = nested.get("oc100km") if isinstance(nested, dict) else None
            return num(report.get("oc100km") if primary is None else primary)
        raise AppError("unsupported")
