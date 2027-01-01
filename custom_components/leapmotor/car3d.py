"""按 VIN 缓存 3D 查看器与车型模型，只读下载，失败后进入冷却期。"""

from __future__ import annotations

import functools
import gzip
import json
import logging
import os
import re
import tempfile
import time
import zipfile
from io import BytesIO
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


class AssetError(RuntimeError):
    """卡片显示简短消息，detail 保存诊断信息，unsupported 区分素材不可用和请求失败。"""

    def __init__(self, message: str, detail: str = "", unsupported: bool = False,
                 model_type: Any = None) -> None:
        super().__init__(message)
        self.detail = detail
        self.unsupported = unsupported
        self.model_type = model_type


# modelType 仅描述本次下发的素材，收到 2D 时仍可能支持 3D。
MODEL_TYPE_3D = 3
MODEL_TYPE_2D = 2
MODEL_TYPE_NONE = 1
MAX_ZIP_BYTES = 32 * 1024 * 1024        # 解开网关 gzip 后仍执行下载包上限
MAX_EXTRACTED_BYTES = 128 * 1024 * 1024  # 每个包解压到磁盘的文件总大小

# osVersion 与 deviceID 用于匹配官方 App 请求形状；其是否影响云端响应尚未验证。
APP_WEBVIEW_VERSION = "120.0.6099.230"


def asset_params(client: Any, vin: str) -> dict[str, str]:
    """按官方 App 的格式构造参数，设备标识来自当前会话。"""
    s = getattr(client, "session", None)
    params = {"vin": vin, "osVersion": APP_WEBVIEW_VERSION}
    device_id = str(getattr(s, "device_id", "") or "")
    if device_id:
        params["deviceID"] = device_id
    return params


def _domain() -> str:
    """延迟导入以支持脱离 HA 的离线诊断。"""
    from .const import DOMAIN
    return DOMAIN


log = logging.getLogger(__name__)

DIR_NAME = "leapmotor-car3d"
URL_DIR = "car3d"                     # 静态路径后缀: /leapmotor-card/car3d/
ASSET_VERSION = 14                    # 包装页版本: 变了只重铺包装页, 模型不重下
WRAPPER_FILES = ("view.html", "view.js", "textures/skybox_night_starry.jpg")
MODEL_PARAM_FIELDS = ("carType", "year", "carTypeCode", "colorCode", "roofColor",
                      "seat", "sdkVersion", "theme", "alias")
VIEWER_MARK = "index.js"
MANIFEST_NAME = "manifest.json"
_MANIFEST_LOCK = RLock()
THROTTLE_SECONDS = 3                  # 两个素材包之间的请求间隔
COOLDOWN_SECONDS = 900


def root(hass: HomeAssistant) -> Path:
    return Path(hass.config.path(DIR_NAME))


def _vin_fingerprint(vin: object) -> str:
    if __package__:
        from .diag_redact import vin_fingerprint
    else:  # Keep the offline module tests usable when they import car3d directly.
        from diag_redact import vin_fingerprint
    return vin_fingerprint(vin)


async def async_profile_root(hass: HomeAssistant, coord: Any = None) -> Path:
    """按 VIN 定位车模目录，在 executor 检查旧目录归属。"""
    legacy = root(hass)
    fingerprint = _vin_fingerprint(getattr(coord, "vin", None))
    if not fingerprint:
        return legacy
    single_entry = len(hass.config_entries.async_entries(_domain())) == 1
    return await hass.async_add_executor_job(_profile_root_sync, legacy, fingerprint, single_entry)


def _profile_root_sync(legacy: Path, fingerprint: str, single_entry: bool) -> Path:
    with _MANIFEST_LOCK:
        manifest = read_manifest(legacy)
        owner = str(manifest.get("vin_fingerprint") or "")
        if owner == fingerprint:
            return legacy
        if not owner and single_entry:
            # 单车升级时认领旧目录，后续加入的车辆使用各自的目录。
            write_manifest(legacy, {**manifest, "vin_fingerprint": fingerprint})
            return legacy
    return legacy / "vehicles" / fingerprint


def wrapper_src() -> Path:
    """返回集成自带的包装页和贴图目录。"""
    return Path(__file__).parent / "www" / "car3d"


def model_prefix(car_type: str, year: Any, car_type_code: str = "") -> str:
    """B05 包含 Lafa5 和 Lafa5Ultra，模型检查和色表读取须按同一版型规则选择目录。"""
    if car_type == "B05":
        car_type = "Lafa5Ultra" if "ultra" in str(car_type_code or "").lower() else "Lafa5"
    return f"{car_type}_{year}"


def viewer_ready(base: Path) -> bool:
    return (base / VIEWER_MARK).is_file()


def model_ready(base: Path, car_type: str, year: Any, car_type_code: str = "") -> bool:
    if not car_type:
        return False
    sub = base / model_prefix(car_type, year, car_type_code)
    try:
        return any(sub.glob("*_car.fbx"))
    except OSError:
        return False


def read_manifest(base: Path) -> dict:
    try:
        with _MANIFEST_LOCK:
            return json.loads((base / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_manifest(base: Path, data: dict) -> None:
    try:
        with _MANIFEST_LOCK:
            base.mkdir(parents=True, exist_ok=True)
            (base / MANIFEST_NAME).write_text(
                json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as err:
        log.warning("写 3D 素材清单失败: %s", err)


def note_unsupported(base: Path, model_type: Any, reason: str) -> None:
    """在清单中记录云端明确无车模的结果，避免每次打开卡片都重新下载。"""
    man = read_manifest(base)
    man["unsupported"] = {"model_type": model_type, "reason": reason,
                          "checked_at": time.time()}
    write_manifest(base, man)


def status(base: Path) -> dict:
    """只读取本地状态，不访问云端。"""
    man = read_manifest(base)
    model = man.get("model") or {}
    car_type, year = model.get("car_type") or "", model.get("year")
    param = model.get("param") or {}
    return {
        "dir": str(base),
        "viewer": viewer_ready(base),
        "model": model_ready(base, car_type, year, param.get("carTypeCode") or ""),
        "car_type": car_type,
        "year": year,
        "model_param": param,
        "unsupported": man.get("unsupported") or None,
        "asset_version": int(man.get("asset_version") or 0),
        "fetched_at": man.get("fetched_at"),
        "colors": man.get("colors") or [],
        "preload": model_preloads(base, car_type, year, param),
    }


def model_preloads(base: Path, car_type: str, year: Any, param: dict) -> list[str]:
    """只提示本车实际存在的 FBX；未知别名交给官方查看器自行选择。"""
    if param.get("alias"):
        return []
    prefix = model_prefix(car_type, year, param.get("carTypeCode") or "")
    if not re.fullmatch(r"[A-Za-z0-9]+_[0-9]{4}", prefix):
        return []
    return [rel for part in ("starter", "full")
            if (base / (rel := f"{prefix}/{prefix}_{part}_car.fbx")).is_file()]


def ready(base: Path) -> bool:
    """就绪状态仅取决于查看器和模型，包装页可独立升级。"""
    st = status(base)
    return bool(st["viewer"] and st["model"])


def parse_paint_colors(csv_text: str) -> list[dict]:
    """只保留 id_TSP 非空的车漆，云端 colorCode 使用这一列。"""
    out: list[dict] = []
    lines = [ln for ln in str(csv_text or "").replace("\r\n", "\n").split("\n") if ln.strip()]
    if not lines:
        return out
    head = [c.strip().lstrip("\ufeff") for c in lines[0].split(",")]
    try:
        i_name = head.index("Desc")
        i_tsp = head.index("id_TSP")
        i_val = head.index("ColorValue")
    except ValueError:
        return out
    for ln in lines[1:]:
        cols = ln.split(",")
        if len(cols) <= max(i_name, i_tsp, i_val):
            continue
        tsp, name, val = cols[i_tsp].strip(), cols[i_name].strip(), cols[i_val].strip()
        if not tsp or not name:
            continue
        if len(val) == 7 and val.startswith("#"):
            out.append({"tsp": int(tsp) if tsp.isdigit() else tsp, "name": name,
                        "hex": val.upper()})
    return out


def colors_of(base: Path, car_type: str, year: Any, car_type_code: str = "") -> list[dict]:
    """色表不可用时返回空列表，卡片仅显示自动选色。"""
    if not car_type:
        return []
    sub = base / model_prefix(car_type, year, car_type_code)
    try:
        for path in sorted(sub.glob("*CarPaintConfig.csv")):
            return parse_paint_colors(path.read_text(encoding="utf-8-sig", errors="replace"))
    except OSError:
        pass
    return []


# 阻塞式装配；调用方放进 executor。
def safe_extract(zip_bytes: bytes, dest: Path) -> int:
    """解压到 dest, 拒绝越界条目(绝对路径 / `..`)与符号链接。返回文件数。"""
    dest.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(BytesIO(zip_bytes)) as zf:
        if sum(info.file_size for info in zf.infolist()) > MAX_EXTRACTED_BYTES:
            raise AssetError("素材包解压后超过大小上限")
        remaining = MAX_EXTRACTED_BYTES
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if name.endswith("/"):
                continue
            parts = [p for p in name.split("/") if p not in ("", ".")]
            if not parts or name.startswith("/") or any(p == ".." for p in parts):
                log.warning("素材包里有越界条目, 已跳过: %s", info.filename[:120])
                continue
            if (info.external_attr >> 16) & 0o170000 == 0o120000:      # 符号链接
                log.warning("素材包里符号链接, 已跳过: %s", info.filename[:120])
                continue
            target = dest.joinpath(*parts)
            if ":" in parts[0] or not target.resolve().is_relative_to(dest.resolve()):
                log.warning("素材包条目不在目标目录内, 已跳过")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                while chunk := src.read(min(64 * 1024, remaining + 1)):
                    if len(chunk) > remaining:
                        raise AssetError("素材包解压后超过大小上限")
                    dst.write(chunk)
                    remaining -= len(chunk)
            count += 1
    return count


def prepare_static_assets(base: Path) -> None:
    """为现有静态服务生成 gzip 副本；失败仍可加载原文件，不改官方素材。"""
    for name in ("index.js", "FBX.worker.js"):
        source, target = base / name, base / f"{name}.gz"
        temporary: Path | None = None
        try:
            if not source.is_file():
                continue
            stamp = source.stat()
            if target.is_file() and target.stat().st_mtime_ns == stamp.st_mtime_ns:
                continue
            # 静态服务会优先选择 .gz；旧副本必须先失效，压缩失败时才能真正回退原文件。
            target.unlink(missing_ok=True)
            packed = gzip.compress(source.read_bytes(), compresslevel=6, mtime=0)
            if len(packed) >= stamp.st_size:
                continue
            if source.stat().st_mtime_ns != stamp.st_mtime_ns:
                continue
            with tempfile.NamedTemporaryFile(dir=base, prefix=f".{name}.", delete=False) as out:
                temporary = Path(out.name)
                out.write(packed)
            os.utime(temporary, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            temporary.replace(target)
        except OSError as err:
            log.warning("3D 静态资源压缩未完成，继续使用原文件: %s", err)
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


def install_wrapper(base: Path, src: Path, version: int | None = None) -> list[str]:
    """就地升级包装页和贴图，保留已下载的查看器和车型模型。"""
    version = ASSET_VERSION if version is None else version
    base.mkdir(parents=True, exist_ok=True)
    prepare_static_assets(base)
    man = read_manifest(base)
    if int(man.get("asset_version") or 0) == version and all(
            (base / f).is_file() for f in WRAPPER_FILES):
        return []
    done: list[str] = []
    for rel in WRAPPER_FILES:
        s = src / rel
        if not s.is_file():
            log.warning("包装页源文件缺失: %s", s)
            continue
        d = base / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        d.write_bytes(s.read_bytes())
        done.append(rel)
    if done:
        man["asset_version"] = version
        write_manifest(base, man)
    return done


def _oss_dir(url: Any) -> str:
    """仅提取素材目录名，避免将含签名的完整地址写入报告。"""
    s = str(url or "")
    if not s:
        return ""
    try:
        from urllib.parse import urlsplit
        return urlsplit(s).path.lstrip("/").split("/")[0]
    except Exception:  # noqa: BLE001
        return ""


def _key_shape(value: Any) -> Any:
    """诊断中只保留密钥长度和前缀。"""
    s = str(value or "")
    if not s:
        return None
    return {"len": len(s), "prefix": s[:6]}


def zip_summary(blob: bytes) -> dict:
    try:
        with zipfile.ZipFile(BytesIO(blob)) as zf:
            names = zf.namelist()
        return {"valid": True, "entries": len(names), "names": names[:60]}
    except Exception as err:  # noqa: BLE001  任何解析失败都只是"不是有效 zip"
        return {"valid": False, "note": f"{type(err).__name__}: {err}"[:160]}


def _write_report(dest: Path, report: dict) -> Path:
    path = dest / f"car3d_diag_{time.strftime('%Y%m%d_%H%M%S')}.json"
    try:
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as err:
        log.warning("写 3D 诊断报告失败: %s", err)
    return path


def _extract_package(client: Any, vin: str, base: Path, key: str, what: str) -> None:
    """下载并解压素材，失败时附带响应元数据。"""
    blob = client.fetch_asset_zip(vin, key)
    if hit := _package_risk(blob):
        raise AssetError(hit, detail=f"{what}: 风控响应, 已停止下载")
    try:
        safe_extract(zip_bytes(blob, what), base)
    except AssetError as err:
        meta = getattr(client, "last_asset_meta", None) or {}
        if meta:
            err.detail = (err.detail + "; HTTP " + json.dumps(
                meta, ensure_ascii=False, sort_keys=True))[:600]
        raise


def _package_risk(blob: bytes) -> str:
    """素材接口也可能返回 JSON 风控响应；遇到它不能接着下载下一包。"""
    if blob.startswith(b"PK"):
        return ""
    try:
        return _risk_hit(json.loads(blob.decode("utf-8-sig")))
    except (ValueError, UnicodeError):
        return ""


def _data(resp: Any) -> dict:
    data = resp.get("data") if isinstance(resp, dict) else None
    return data if isinstance(data, dict) else {}


def _model_param(data: dict) -> dict:
    param = data.get("modelParam")
    return {k: v for k, v in param.items() if k in MODEL_PARAM_FIELDS} if isinstance(param, dict) else {}


def probe_extra(*, integration_version: str = "", car_type: str = "", sub_version: str = "",
                vin_fingerprint: str = "", ready: bool = False, status: dict | None = None,
                state: dict | None = None, energy_pref: str = "", latched: bool = False,
                signals: dict | None = None) -> dict:
    """汇总本地车模状态和增程判定依据，供诊断报告与云端结果对照。"""
    from .api import is_reev, reev_ranges

    sig = dict(signals or {})
    stat = dict(status or {})
    for noisy in ("colors", "dir"):
        stat.pop(noisy, None)
    return {
        "integration_version": str(integration_version or ""),
        "car_type": str(car_type or ""),
        "sub_version": str(sub_version or ""),
        "vin_fingerprint": str(vin_fingerprint or ""),
        "car3d": {
            "ready": bool(ready),
            "status": stat,
            "state": (state or {}).get("state"),
            "last_error": (state or {}).get("error") or "",
            "last_error_detail": (state or {}).get("detail") or "",
        },
        "reev": {
            "pref": str(energy_pref or ""),
            "latched": bool(latched),
            "now": is_reev(sig),
            "ranges": reev_ranges(sig),
        },
    }


def probe_sync(client: Any, vin: str, dest: Path, *, extra: dict | None = None,
               deep: bool = False, variants: bool = True,
               sleeper: Callable[[float], None] = time.sleep) -> dict:
    """只读检查 3D 和 2D 素材，命中风控立即停止。

    深度检查会保存异常包。JSON 报告省略 VIN 和完整素材密钥。
    """
    dest.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {
        "probed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "deep": bool(deep),
        "variants": bool(variants),
        "requests": 0,
        **(extra or {}),
    }

    params = asset_params(client, vin)
    key3d = client.car_call("v3/api/carpicture/3d/key", params, method="GET")
    report["requests"] += 1
    report["key3d_params"] = sorted(params.keys())
    report["key3d_envelope"] = envelope(key3d)
    report["key3d_risk"] = _risk_hit(key3d) or ""
    if variants and not report["key3d_risk"]:
        # 比较完整参数与仅传 VIN 时下发的素材类型。
        try:
            sleeper(THROTTLE_SECONDS)
            bare = client.car_call("v3/api/carpicture/3d/key", {"vin": vin}, method="GET")
            report["requests"] += 1
            d_full = _data(key3d)
            d_bare = _data(bare)
            report["key3d_variants"] = {
                "full(deviceID+vin+osVersion)": {
                    "envelope": envelope(key3d),
                    "model_type": d_full.get("modelType"),
                    "has_model_param": bool(d_full.get("modelParam")),
                },
                "bare(vin)": {
                    "envelope": envelope(bare),
                    "model_type": d_bare.get("modelType"),
                    "has_model_param": bool(d_bare.get("modelParam")),
                },
            }
            if hit := _risk_hit(bare):
                report["key3d_risk"] = hit
            elif not d_full.get("h5Key") and d_bare.get("h5Key"):
                key3d = bare
                report["effective_variant"] = "bare(vin)"
        except Exception as err:  # noqa: BLE001  对比失败不影响主流程
            report["key3d_variants"] = {"bare(vin) 请求失败": f"{type(err).__name__}: {err}"[:160]}
    data = _data(key3d)
    report["modelParam"] = _model_param(data)
    report["model_type"] = data.get("modelType")
    report["model_version"] = data.get("modelVersion")
    report["data_keys"] = sorted(data.keys()) if isinstance(data, dict) else []
    report["oss_dir"] = _oss_dir(data.get("shareBindUrl"))
    report["keys"] = {k: _key_shape(data.get(k)) for k in ("h5Key", "srcKey")}
    if report["key3d_risk"]:
        report["stopped"] = "风控命中, 未继续(不重试)"
        _write_report(dest, report)
        return report

    packages: list[dict[str, Any]] = []
    for label, key_name in (("查看器包(h5Key)", "h5Key"), ("本车模型包(srcKey)", "srcKey")):
        key = str(data.get(key_name) or "")
        if not key:
            packages.append({"what": label, "skipped": "云端没给这个 key"})
            continue
        sleeper(THROTTLE_SECONDS)
        try:
            blob = client.fetch_asset_zip(vin, key, max_bytes=0 if deep else 65_536)
            report["requests"] += 1
            http = dict(getattr(client, "last_asset_meta", None) or {})
            item: dict[str, Any] = {"what": label, "key": _key_shape(key), "http": http}
            if hit := _package_risk(blob):
                item["risk"] = hit
                packages.append(item)
                report["stopped"] = "素材包返回风控, 未继续(不重试)"
                report["packages"] = packages
                _write_report(dest, report)
                return report
            if deep:
                item["zip"] = zip_summary(blob)
                if not item["zip"]["valid"]:
                    saved = dest / f"pkg_not_zip_{label.split('(')[0]}_{int(time.time())}.bin"
                    saved.write_bytes(blob)
                    item["saved"] = saved.name
            else:
                item["looks_zip"] = blob.startswith(b"PK")
            packages.append(item)
        except Exception as err:  # noqa: BLE001  探针不能因为单个包失败而中断
            report["requests"] += 1
            packages.append({"what": label, "key": _key_shape(key),
                             "error": f"{type(err).__name__}: {err}"[:200],
                             "http": dict(getattr(client, "last_asset_meta", None) or {})})
    report["packages"] = packages

    sleeper(THROTTLE_SECONDS)
    try:
        pic = client.car_call("v3/api/carpicture/key", {"vin": vin}, method="GET")
        report["requests"] += 1
        report["car2d_envelope"] = envelope(pic)
        report["car2d_risk"] = _risk_hit(pic) or ""
        d2 = (pic or {}).get("data") or {}
        report["car2d_fields"] = sorted(d2.keys()) if isinstance(d2, dict) else []
    except Exception as err:  # noqa: BLE001
        report["car2d_error"] = f"{type(err).__name__}: {err}"[:200]

    _write_report(dest, report)
    return report


def _risk_hit(resp: Any) -> str:
    """云端风控/限流响应(code=1023)时返回提示文本。"""
    if not isinstance(resp, dict):
        return ""
    code = str(resp.get("code") if resp.get("code") is not None else "")
    msg = str(resp.get("msg") or resp.get("message") or "")
    if code in ("1023", "1024") or "频繁" in msg or "限制" in msg:
        return f"云端风控命中(code={code or '?'})"
    return ""


def envelope(resp: Any, limit: int = 120) -> str:
    """记录响应码与字段结构，区分云端拒绝和空载荷，省略敏感值。"""
    if not isinstance(resp, dict):
        return f"响应类型={type(resp).__name__}"
    parts = []
    for k in ("code", "result"):
        if resp.get(k) is not None:
            parts.append(f"{k}={resp[k]}")
    msg = str(resp.get("msg") or resp.get("message") or "").strip()
    if msg:
        parts.append(f"message={msg[:limit]!r}")
    data = resp.get("data")
    if data is None:
        parts.append("data=无")
    elif isinstance(data, dict):
        parts.append(f"data 键={sorted(data.keys())}")
        for k in ("modelType", "modelVersion"):
            if k in data:
                parts.append(f"{k}={data[k]!r}")
    elif isinstance(data, (list, str)):
        parts.append(f"data 类型={type(data).__name__}长度={len(data)}")
    else:
        parts.append(f"data 类型={type(data).__name__}")
    return ", ".join(parts)


def zip_bytes(blob: bytes, what: str) -> bytes:
    """网关可能以 HTTP 200 返回 JSON 或 HTML，解压前先验证包格式。"""
    if not blob:
        raise AssetError(f"{what}为空(云端返回 0 字节)", detail=f"{what}: 0 字节")
    if blob[:2] == b"\x1f\x8b":                     # gzip magics: 少数网关会套一层
        try:
            with gzip.GzipFile(fileobj=BytesIO(blob)) as stream:
                blob = stream.read(MAX_ZIP_BYTES + 1)
        except (OSError, EOFError) as err:
            raise AssetError(f"{what}解压失败(响应是 gzip 但不是有效数据)",
                             detail=f"{what}: gzip 解压失败: {err}") from err
    if len(blob) > MAX_ZIP_BYTES:
        raise AssetError(f"{what}超过大小上限")
    if not blob.startswith(b"PK"):
        head = "".join(chr(b) if 32 <= b < 127 else "." for b in blob[:48])
        raise AssetError(
            f"{what}不是压缩包(云端返回了 {len(blob)} 字节的非 zip 内容)",
            detail=f"{what}: {len(blob)} 字节, 头部(可打印)= {head!r}")
    if not zipfile.is_zipfile(BytesIO(blob)):
        raise AssetError(f"{what}下载不完整(缺少 zip 结尾记录)", detail=f"{what}: {len(blob)} 字节")
    return blob


def _key3d_has_payload(resp: Any) -> bool:
    if not isinstance(resp, dict):
        return False
    data = resp.get("data")
    if not isinstance(data, dict) or not data:
        return False
    return any(bool(data.get(k))
               for k in ("modelParam", "h5Key", "srcKey", "modelType", "modelVersion"))


def fetch_key3d(client: Any, vin: str, *,
                sleeper: Callable[[float], None] = time.sleep) -> tuple[Any, str]:
    """优先使用 App 参数。若无有效内容且未触发风控，则只带 VIN 重试一次。"""
    app_resp = client.car_call("v3/api/carpicture/3d/key", asset_params(client, vin), method="GET")
    if _key3d_has_payload(app_resp) or _risk_hit(app_resp):
        return app_resp, "App 参数(deviceID+vin+osVersion)"
    sleeper(THROTTLE_SECONDS)
    bare = client.car_call("v3/api/carpicture/3d/key", {"vin": vin}, method="GET")
    if _key3d_has_payload(bare) or _risk_hit(bare):
        return bare, "只发 vin(App 参数无内容时回退)"
    return app_resp, "App 参数/只发 vin 都无内容"


def assemble_sync(client: Any, vin: str, base: Path,
                  wrapper: Path | None = None, *,
                  sleeper: Callable[[float], None] = time.sleep,
                  force: bool = False) -> dict:
    """在执行器中装配查看器、模型与包装页，未强制刷新时复用已有素材。"""
    base.mkdir(parents=True, exist_ok=True)
    wrapper = wrapper or wrapper_src()
    installed = install_wrapper(base, wrapper)

    st = status(base)
    if not force and st["viewer"] and st["model"]:
        st["changed"] = bool(installed)
        st["colors"] = st["colors"] or colors_of(
            base, st["car_type"], st["year"], st["model_param"].get("carTypeCode") or "")
        st["ready"] = True
        return st

    key3d, param_note = fetch_key3d(client, vin, sleeper=sleeper)
    hit = _risk_hit(key3d)
    if hit:
        raise AssetError(hit, detail=f"3d/key: {envelope(key3d)}")
    payload = _data(key3d)
    model_param = _model_param(payload)
    h5_key, src_key = str(payload.get("h5Key") or ""), str(payload.get("srcKey") or "")
    detail = f"{envelope(key3d)}; 参数={param_note}"
    model_type = payload.get("modelType")
    if model_type == MODEL_TYPE_2D:
        raise AssetError("云端这次没有下发 3D 素材(只返回了 2D 模式)",
                         detail=detail, unsupported=True, model_type=model_type)
    if model_type == MODEL_TYPE_NONE:
        raise AssetError("云端没有这辆车的车模素材",
                         detail=detail, unsupported=True, model_type=model_type)
    if not model_param.get("carType"):
        log.warning("3d/key 响应里没有车型参数: %s", detail)
        # 空响应不能证明车型不支持；保留响应形状供诊断。
        raise AssetError("云端没有返回这辆车的 3D 车型参数，请导出诊断以确认原因",
                         detail=f"3d/key: {detail}")
    car_type, year = model_param.get("carType"), model_param.get("year")
    car_type_code = model_param.get("carTypeCode") or ""
    need_viewer = force or not viewer_ready(base)
    need_model = force or not model_ready(base, car_type, year, car_type_code)

    fetched = 0
    if need_viewer:
        if not h5_key:
            raise AssetError("云端未返回查看器素材 key", detail=f"3d/key: {detail}")
        _extract_package(client, vin, base, h5_key, "查看器素材包")
        fetched += 1
    if need_model:
        if not src_key:
            raise AssetError("云端未返回车型模型 key", detail=f"3d/key: {detail}")
        sleeper(THROTTLE_SECONDS if fetched else 0)
        _extract_package(client, vin, base, src_key, "车型模型包")
        fetched += 1

    install_wrapper(base, wrapper)
    files = {"viewer": viewer_ready(base), "model": model_ready(base, car_type, year, car_type_code)}
    if not all(files.values()):
        raise AssetError("素材包内缺少查看器或对应车型模型，请运行深度诊断",
                         detail=f"期望 index.js 与 {model_prefix(car_type, year, car_type_code)}/*_car.fbx")
    colors = colors_of(base, car_type, year, car_type_code)
    write_manifest(base, {
        "asset_version": ASSET_VERSION,
        "vin_fingerprint": _vin_fingerprint(vin),
        "key3d_params": param_note,
        "fetched_at": time.time(),
        "model": {"car_type": car_type, "year": year,
                  "param": model_param},
        "colors": colors,
        "files": files,
    })
    st = status(base)
    st["changed"] = True
    st["fetched"] = fetched
    st["ready"] = bool(st["viewer"] and st["model"])
    st["colors"] = colors or st["colors"]
    log.info("3D 车模素材已装配: %s %s (下载 %d 个包)", car_type, year, fetched)
    return st


STATE_KEY = "_car3d"
PROFILES_KEY = "_car3d_profiles"
_EMPTY_STATE: dict = {"state": "idle", "error": "", "detail": "", "last_try": 0.0, "task": None}


def _state(hass: HomeAssistant, coord: Any = None) -> dict:
    data = hass.data.setdefault(_domain(), {})
    if coord is None:
        return data.setdefault(STATE_KEY, dict(_EMPTY_STATE))
    key = _vin_fingerprint(str(getattr(coord, "vin", "") or "")) or str(
        getattr(getattr(coord, "entry", None), "entry_id", "unknown"))
    return data.setdefault(PROFILES_KEY, {}).setdefault(key, dict(_EMPTY_STATE))


async def async_info(hass: HomeAssistant, coord: Any = None) -> dict:
    """读取本地车模状态、色表和选项。"""
    base = await async_profile_root(hass, coord)
    st = await hass.async_add_executor_job(status, base)
    if st["model"] and not st["colors"]:
        st["colors"] = await hass.async_add_executor_job(
            colors_of, base, st["car_type"], st["year"],
            st["model_param"].get("carTypeCode") or "")
    st["ready"] = bool(st["viewer"] and st["model"])
    opts = dict(getattr(getattr(coord, "entry", None), "options", {}) or {})
    st["options"] = {k: opts.get(k) for k in ("car3d_color", "car3d_bg", "car3d_image")}
    relative = base.relative_to(root(hass)).as_posix()
    suffix = f"{relative}/" if relative != "." else ""
    st["base_url"] = f"/leapmotor-card/{URL_DIR}/{suffix}view.html"
    state = _state(hass, coord)
    st["state"] = state["state"]
    st["error"] = state["error"]
    st["detail"] = state.get("detail") or ""
    # 优先显示运行时错误，否则使用清单中持久化的素材状态。
    if st["state"] in ("idle", "") and not st["ready"] and not st["error"]:
        uns = st.get("unsupported") or {}
        if uns:
            st["state"] = "unsupported"
            st["error"] = str(uns.get("reason") or "")
    return st


async def async_ensure(hass: HomeAssistant, coord: Any, *, force: bool = False) -> dict:
    """按需启动后台装配，立即返回状态供卡片轮询。"""
    state = _state(hass, coord)
    if state["state"] == "downloading":
        return {"state": "downloading", "started": False}
    base = await async_profile_root(hass, coord)
    is_ready = not force and await hass.async_add_executor_job(ready, base)
    if state["state"] == "downloading":
        return {"state": "downloading", "started": False}
    if not force:
        if is_ready:
            return {"state": "ready", "started": False}
        now = time.time()
        if state["last_try"] and now - state["last_try"] < COOLDOWN_SECONDS:
            return {"state": "error", "started": False,
                    "error": state["error"] or "刚失败过, 稍后再试"}

    state.update({"state": "downloading", "error": "", "detail": "", "last_try": time.time()})

    async def _run() -> None:
        try:
            job = functools.partial(assemble_sync, coord.client, coord.vin, base,
                                    None, sleeper=time.sleep, force=force)
            await hass.async_add_executor_job(job)
            state["state"] = "ready"
        except Exception as err:  # noqa: BLE001  网络/素材异常都退化成"用不了 3D", 不影响卡片其余功能
            unsupported = bool(getattr(err, "unsupported", False))
            state["state"] = "unsupported" if unsupported else "error"
            state["error"] = str(err)[:200]
            # 诊断详情不得包含 VIN 或签名。
            state["detail"] = str(getattr(err, "detail", "") or "")[:600]
            if unsupported:
                # 仅持久化云端明确无素材的结论，允许后续重试临时的 2D 降级。
                if getattr(err, "model_type", None) == MODEL_TYPE_NONE:
                    await hass.async_add_executor_job(
                        note_unsupported, base, MODEL_TYPE_NONE, state["error"])
                    log.info("云端没有这辆车的车模素材: %s | %s", err, state["detail"])
                else:
                    log.info("云端这次未下发 3D 素材(modelType=%s): %s",
                             getattr(err, "model_type", None), state["detail"])
            else:
                log.warning("3D 车模素材装配失败: %s%s",
                            err, f" | 详情: {state['detail']}" if state["detail"] else "")

    state["task"] = hass.async_create_task(_run())
    return {"state": "downloading", "started": True}
