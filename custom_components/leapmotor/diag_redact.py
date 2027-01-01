"""诊断导出仅允许指定的配置字段，避免新增敏感字段被默认公开。"""
from __future__ import annotations

import hashlib

LOCATION_SIGNAL_IDS = ("2", "3", "3724", "3725")
LOCATION_FIELD_NAMES = ("latitude", "longitude", "latitudeSigned", "longitudeSigned",
                        "lat", "lon", "lng", "2190", "2191")

# 凭据配置（包括 operate_pwd_mode）一律不导出。
ENTRY_DATA_ALLOWLIST = (
    "car_type",
    "car_nickname",
    "sub_version",    # 车机版本
    "version",        # 会话结构版本
    "reev",
)


def mask_value(value: object) -> str:
    """只保留值的类型和字符串长度。"""
    if value is None or value == "":
        return ""
    s = str(value)
    return f"<{type(value).__name__}:len{len(s)}>"


def vin_fingerprint(vin: object) -> str:
    """用稳定指纹关联同车诊断，避免泄露可识别车辆的 VIN 尾号。"""
    s = str(vin or "")
    if not s:
        return ""
    return "vin-" + hashlib.sha256(s.encode("utf-8")).hexdigest()[:12]


def redact_entry_data(data: dict | None) -> dict:
    """连同未获准导出的字段名一起移除。"""
    out: dict = {}
    for k in ENTRY_DATA_ALLOWLIST:
        if k in (data or {}):
            out[k] = (data or {})[k]
    return out


def redact_signals(raw: dict | None) -> dict:
    """掩盖位置值，保留信号键和其他值供车型对比。"""
    out: dict = {}
    for k, v in (raw or {}).items():
        if str(k) in LOCATION_SIGNAL_IDS or str(k) in LOCATION_FIELD_NAMES:
            out[str(k)] = "<masked-location>"
        else:
            out[str(k)] = v
    return out
