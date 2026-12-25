"""零跑汽车 API 客户端 —— 基于对官方 App 的逆向分析实现的真实协议。

协议说明见 docs/PROTOCOL.md(公开文档)。
全部常量与算法均在真车真账号上逐条实测过(详见各函数 docstring 里的「实测」标注)。

★ 关键突破:签名密钥可在**纯 Python** 下算出 ★
--------------------------------------------------------------------
App 里 `LoginInfoManager` 用 native(360 VMP)函数把交换响应里的
`signParam` 变成 HMAC 密钥。通过动态调试验证该 native 函数的
差分分析后, 其语义被完整还原为一个纯异或运算(两轮独立会话逐字节吻合):

    HKDFKey = b64d(signParam.r2) XOR b64d(signParam.r3) XOR b64d(carJWT.签名段)

其中 carJWT 就是交换响应里的 accessToken。三者都是**服务端返回的公开数据**,
因此**无需模拟器、无需 root、无需 App** —— 登录后即可在任意 Python 环境算签名。

签名规则(实证:用本文件的实现复现 App 的签名,逐字节一致)
--------------------------------------------------------------------
    map  = 业务参数(GET 查询串 / POST 表单字段) ∪ 参与签名的请求头
    data = 按 key 字典序排序后, 依次拼接各 value(不含 key、无分隔符)
    sign = HMAC_SHA256(HKDFKey, data).hex()

参与签名的请求头(固定 7 个, 值的拼接顺序由 key 决定):
    acceptLanguage, channel, deviceType, source, timestamp, version, deviceId
**不**参与签名(但必须发送):token, userId, carvin, cartype,
    x-region, x-subversion, x-api-signature-version, sign, digest

⚠️ 三个容易踩的坑(全部踩过并实测修正):
    1. `deviceId` **必须参与签名**, 否则 302010205「签名信息校验失败」
    2. `token` / `userId` / `carvin` / `cartype` / `x-*` **不能**参与签名
    3. POST 表单字段**参与签名**; `Content-Type` 必须是 form-urlencoded
       (用 application/json 会被服务端拒绝)

用法:
    from poller.api_client import LeapmotorClient, Session

    client = LeapmotorClient(Session.load("session.json"))
    for v in client.get_vehicle_list():
        print(v.vin, v.car_type, v.nick_name)
    client.ac_on(v.vin, 24)          # 下发空调指令
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
import logging
import random
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

log = logging.getLogger(__name__)

# ── 协议常量(全部实证) ──────────────────────────────────────────────
BASE_URL = "https://appgateway.leapmotor.com"        # 车控服务
API_PREFIX = "/carownerservice/"

# 账号/登录域(解密字符串 URL_APPTEC_NEW_OFFICIAL)
ACCOUNT_BASE = "https://appuser.leapmotor.cn/app-user"

# 全局服务域:车辆列表等挂在这里(与车控服务是两套 host/前缀)
GLOBAL_BASE = "https://app-gw-global-master.leapmotor.com"
GLOBAL_PREFIX = "/app/app-global-service/"

# 应用标识(与 App 实际发出的头一致)
APP_SOURCE = "leapmotor"
APP_CHANNEL = "1"
APP_DEVICE_TYPE = "android"
APP_VERSION = "1.22.98"          # 实测自 App 内存
APP_SUBVERSION = "3.21.3-2"      # 实测自 App 内存
X_API_SIGNATURE_VERSION = "2.0"
DEFAULT_LANGUAGE = "zh-CN"
DEFAULT_REGION = "CN"

# ── 端点 ────────────────────────────────────────────────────────────
# 车控服务 appgateway.leapmotor.com/carownerservice/
EP_REMOTE_CTL = "v3/api/appremotectl"                    # POST form 指令下发
EP_REMOTE_CTL_QUERY = "v3/api/appremotectl/query"        # GET  指令结果查询(需 msgID)
EP_VEHICLE_CONFIG = "v3/api/vehicleinfo/commonConfig"    # GET  车辆配置/能力(需 vin)
EP_HEALTHY_CHARGE = "v3/api/healthyCharging/control"     # 健康充电
EP_PARKING_QUERY = "v3/api/vehicleinfo/parking/query"    # 泊车状态
EP_VERIFY_PWD = "v3/api/appoperate/verifyoperatepwdnew"  # 操作密码(PIN)校验
EP_AGREEMENT = "v3/api/agreement/queryAppAgreement"      # 协议
# 里程 / 能耗(实测可用)
EP_MILEAGE_DETAIL = "v3/api/drivingrecord/mileage/energy/detail"          # 总里程(字段名 vin)
EP_ENERGY_RANK = "v3/api/drivingrecord/getLastNweeks100kmECAndRank"       # 百公里能耗+排名
EP_PLUG_ENERGY = "v3/api/drivingrecord/getPlugInLastNweeks100kmEC"        # 电耗/油耗
EP_LASTWEEK_EC = "v3/api/drivingrecord/getLastweekEC"                     # 上周能耗拆分(驱动/空调/其它)
EP_CHARGE_DETAIL = "charge/daily/detail/page"           # POST JSON 充电逐笔明细(分页, 仅近三个月)
EP_CHARGE_YEAR_STAT = "charge/statistic/year"           # POST JSON 年度充电统计
EP_CAR_PICTURE = "v3/api/carpicture/key"                 # 车辆外观图(返回 OSS 地址)
EP_CHASSIS_QUERY = "v3/api/chassis/query"                # 底盘/驻车照片(返回 OSS 地址)

# 车况信号: **不在 /carownerservice 下**, 而是网关的另一条路由(见 docs/PROTOCOL.md §4)
EP_SIGNAL_QUERY = "/app/app-signal-service/signal/info/query"

# 全局服务 app-gw-global-master.leapmotor.com/app/app-global-service/
EP_CAR_LOGIN = "base/base-user/account/v1/login"         # 交换:账号token → 车端JWT
EP_CAR_REFRESH = "base/base-user/token/v1/refresh"       # 刷新:车端refreshToken → 新token对
EP_VEHICLE_LIST = "v1/vehicle/list"                      # 车辆列表

# 账号服务 appuser.leapmotor.cn/app-user/
EP_SMS_CODE = "applogin/compliance/sendmessagecode"      # GET  发短信验证码
EP_LOGIN = "applogin/check_login_with_phone"             # POST 手机号+验证码登录
EP_TOKEN_EXIST = "applogin/tokenExist"
EP_USER_INFO = "appuserinfo/compliance/queryuserinfo"
EP_LOGOUT = "appuseroperate/logout"
EP_ACCOUNT_REFRESH = "appuseroperate/getnewtoken"        # GET  账号 token 免短信续期(实测可用)

# 登录用的 RSA 公钥(RSA-1024 / PKCS#1 v1.5),硬编码在 App 内,与商城 H5 同一把。
RSA_PUBLIC_KEY = (
    "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDHUIQKhkwNqJFTZPe98mC1lmpbY9r/+7PEWZg8ebqY"
    "XT3sumKRaQ0zcoTx42x0iybmCRXy4CcZrgGAbwKzwqwNw0rFquJ6c7mgQA6k3lZU3p96qBlzK7DSko"
    "FR6mO9pjcd2hlJ8wH+IwI5b8IWWZhwVN/4cM7npG0S0zeRn3soEwIDAQAB"
)

# 操作密码的 AES 兜底密钥(EU 版 SDK 里的同名常量; token 短于 64 字符时使用)
DEFAULT_OPERPWD_AES_KEY = "f1cf0c025baec0e2"
DEFAULT_OPERPWD_AES_IV = "6b6a1fe94e133fd7"

# 操作密码校验端点(EU 是 /oversea/vehicle/v1/operPwd/verify)
EP_VERIFY_OPER_PWD = "v3/api/appoperate/verifyoperatepwdnew"

# 参与签名的请求头(顺序无关, 排序由 key 决定)
SIGNED_HEADERS = (
    "acceptLanguage", "channel", "deviceType", "source", "timestamp", "version", "deviceId",
)

# 账号侧固定头
_ACCOUNT_HEADERS = {
    "APPPlatform": "Android",
    "APPVersion": APP_VERSION,
    "C-VERSIONS": "APP",
    "Content-Type": "application/json;charset=UTF-8",
}


# ── 基础工具 ────────────────────────────────────────────────────────
def b64url_decode(text: str) -> bytes:
    """base64url 解码(容忍缺失的 padding)。"""
    text = text.replace("-", "+").replace("_", "/")
    text += "=" * (-len(text) % 4)
    return base64.b64decode(text)


def derive_hkdf_key(car_token: str, sign_param: dict[str, Any]) -> str:
    """★ 签名密钥派生 —— 纯 Python 实现, 不需要 App / 模拟器 / root ★

    实证: 通过动态调试调用 App 内的 native 派生函数
    `LoginInfoManager.OooO00o(carJWT, r2, r3)` 做差分分析, 得到:

        HKDFKey = b64d(r2) XOR b64d(r3) XOR b64d(carJWT 的第三段)

    两轮独立会话(捕获会话 / 当时活动会话)分别逐字节吻合。
    差分特征也一致:交换 r2/r3 结果不变(异或交换律)、r2==r3 时只剩 JWT 段、
    截断输入则输出等长截断 —— 均符合异或语义。

    :param car_token:  交换响应里的 accessToken(形如 aaa.bbb.ccc 的 JWT)
    :param sign_param: 交换响应里的 signParam {"r2": "...", "r3": "..."}
    :return: 32 字节密钥的 hex 字符串
    """
    parts = car_token.split(".")
    if len(parts) != 3:
        raise ValueError("car_token 不是合法 JWT(需要 3 段)")
    r2 = b64url_decode(sign_param["r2"])
    r3 = b64url_decode(sign_param["r3"])
    sig = b64url_decode(parts[2])
    n = min(len(r2), len(r3), len(sig))
    key = bytes(a ^ b ^ c for a, b, c in zip(r2[:n], r3[:n], sig[:n]))
    return key.hex()


def sort_and_concat(values: dict[str, Any]) -> str:
    """按 key 字典序排序后拼接各 value —— 与 App 的 ParamHeaderExt 一致。

    实证:用本函数复现 App 的签名, 与 App 实际发出的签名
    实际输入串逐字节一致(见 docs/PROTOCOL.md §3)。
    """
    return "".join(str(values[k]) for k in sorted(values))


def md5_mid16(text: str) -> str:
    """App 的 ParamHeaderExt.getEncryptString —— MD5 十六进制串的第 8~24 位。

    实测验证:'a' → c0f1b6a831c399e2;'abc' → 3cd24fb0d6963f7d(均为 MD5 中段)。
    """
    return hashlib.md5(text.encode("utf-8")).hexdigest()[8:24]


def derive_operpwd_key_iv(token: str | None) -> tuple[str, str]:
    """由 token 派生操作密码的 AES-128 key/iv(与 EU SDK 一致)。

    token 至少 64 字符时: key = md5(token[:32])[8:24], iv = md5(token[32:64])[8:24];
    否则回落到内置默认值 —— 注意 **CN 的账号 token 只有 32 字符**, 所以很可能走默认值。
    """
    if not token or len(token) < 64:
        return DEFAULT_OPERPWD_AES_KEY, DEFAULT_OPERPWD_AES_IV
    return (hashlib.md5(token[:32].encode("utf-8")).hexdigest()[8:24],
            hashlib.md5(token[32:64].encode("utf-8")).hexdigest()[8:24])


def encrypt_operate_pwd(pin: str, token: str | None = None) -> str:
    """把操作密码加密成请求里要发的值: AES-128-CBC + PKCS7 + base64。

    与 EU 版 SDK 的 `encrypt_operate_password(pin, token)` 完全一致 ——
    **这才是服务端期望的形态**(明文 / MD5 都会被判"操作密码错误")。
    """
    import base64 as _b64

    from cryptography.hazmat.primitives import padding as _pad
    from cryptography.hazmat.primitives.ciphers import Cipher as _Cipher
    from cryptography.hazmat.primitives.ciphers import algorithms as _alg
    from cryptography.hazmat.primitives.ciphers import modes as _modes

    key, iv = derive_operpwd_key_iv(token)
    padder = _pad.PKCS7(128).padder()
    data = padder.update(pin.encode("utf-8")) + padder.finalize()
    enc = _Cipher(_alg.AES(key.encode("utf-8")), _modes.CBC(iv.encode("utf-8"))).encryptor()
    return _b64.b64encode(enc.update(data) + enc.finalize()).decode("ascii")


def encode_operate_pwd(pwd: str, mode: str = "aes", token: str | None = None) -> str:
    """把操作密码按指定方式编码后放进 `oppwd` 字段。

    实测:服务端会校验该值(错误会累计, 3 次锁 5 分钟), 因此编码方式必须与 App 一致。
    哪种方式正确取决于车型/固件, 所以做成可切换; 默认 plain。
    """
    mode = (mode or "aes").lower()
    if mode in ("aes", "aes_default"):          # 默认 key/iv 或由账号 token 派生
        return encrypt_operate_pwd(pwd, token)
    if mode == "aes_jwt":                        # 由车端 JWT 派生
        return encrypt_operate_pwd(pwd, token)
    if mode == "md5mid16":
        return md5_mid16(pwd)
    if mode == "md5":
        return hashlib.md5(pwd.encode("utf-8")).hexdigest()
    if mode == "rsa":
        return rsa_encrypt_b64url(pwd)
    return pwd


def rsa_encrypt_b64url(text: str) -> str:
    """登录参数加密: RSA-1024 PKCS#1 v1.5 → base64url(去 padding)。

    对应 App 的 `RSAUtils.defaultPublicEncrypt(...)`。
    实测验证:密文 128 字节 / 171 字符, 服务端能正确解出手机号。
    """
    import base64 as _b64

    from cryptography.hazmat.primitives import serialization as _ser
    from cryptography.hazmat.primitives.asymmetric import padding as _pad

    pub = _ser.load_der_public_key(_b64.b64decode(RSA_PUBLIC_KEY))
    ct = pub.encrypt(text.encode("utf-8"), _pad.PKCS1v15())
    return _b64.urlsafe_b64encode(ct).decode("ascii").rstrip("=")


def new_device_id() -> str:
    """生成 32 位 hex 设备标识(App 的 deviceId / APPImei 同源)。

    实测:deviceId 由客户端自选(服务端不校验其来源), 但**必须参与签名**。
    """
    return uuid.uuid4().hex


# ── 会话 ────────────────────────────────────────────────────────────
@dataclass
class Vehicle:
    """车辆条目(来自 /v1/vehicle/list)。"""

    vin: str = ""
    car_id: str = ""
    car_type: str = ""
    nick_name: str = ""
    plate_number: str = ""
    series_name: str = ""
    source: str = "unknown"          # owner / shared / unknown, 来自车辆列表数组
    abilities: list = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    @property
    def year(self) -> int:
        return int(self.raw.get("year") or 0)

    @property
    def right_list(self) -> list[str]:
        """该账号在此车上被授权的 cmdId 列表(rightList 字段)。"""
        raw = self.raw.get("rightList") or ""
        return [x for x in str(raw).split(",") if x]

    def can(self, cmd_id: int) -> bool:
        """该车 + 该账号是否被授权执行某指令。"""
        rl = self.right_list
        return not rl or str(cmd_id) in rl


# ── 坐标系换算(GCJ-02 ↔ WGS-84) ─────────────────────────────────────
# 车端上报的经纬度是 **GCJ-02**(火星坐标,与官方 App / 高德地图一致),
# 而 Home Assistant 的地图、zone(区域)、手机定位都用 **WGS-84** ——
# 同一地点两者在国内相差约 300~500 米(温州实测约 370 米)。
#
# 因此:集成**对外发布 WGS-84**(device_tracker 用换算后的坐标, 用户才能直接
# 在地图上拖一个圆当围栏), 原始 GCJ-02 保留在属性里; 自带的高德地图卡则
# 反向换算回 GCJ-02 再画, 保证车标落在高德底图的正确位置。
#
# 算法即公开的 GCJ-02 偏移公式(国测局加密算法), 逆变换用一次近似迭代,
# 精度在米级, 对"进/出区域"完全够用。

_A_GCJ = 6378245.0                     # 克拉索夫斯基椭球长半轴
_EE_GCJ = 0.00669342162296594323       # 第一偏心率平方


def _out_of_china(lat: float, lon: float) -> bool:
    """国境之外不做偏移(GCJ-02 只在中国大陆生效)。"""
    return not (73.66 < lon < 135.05 and 3.86 < lat < 53.55)


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    """经度偏移多项式。

    ⚠️ GCJ-02 算法有**两个**不同多项式: 纬度用 `_transform_lat`、经度用本函数。
    ⚠️ 坑(已修): 经度方向原来也调的是 `_transform_lat`(纬度多项式) —— 后果是
    对外发布的 WGS-84 偏东 300~800 米(南北向只差米级); 自家卡片因为正反都用同一套
    错误公式、误差往返相消, 界面上反而"看着准", 直到把坐标交给第三方(ha_gaode
    的标准转换)才暴露。修复后: 与公开实现/eviltransform 的参考向量逐位吻合(有单测钉住)。
    """
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def _delta(lat: float, lon: float) -> tuple[float, float]:
    d_lat = _transform_lat(lon - 105.0, lat - 35.0)
    d_lon = _transform_lon(lon - 105.0, lat - 35.0)
    rad_lat = lat / 180.0 * math.pi
    magic = math.sin(rad_lat)
    magic = 1 - _EE_GCJ * magic * magic
    sqrt_magic = math.sqrt(magic)
    d_lat = (d_lat * 180.0) / ((_A_GCJ * (1 - _EE_GCJ)) / (magic * sqrt_magic) * math.pi)
    d_lon = (d_lon * 180.0) / (_A_GCJ / sqrt_magic * math.cos(rad_lat) * math.pi)
    return d_lat, d_lon


def wgs84_to_gcj02(lat: float, lon: float) -> tuple[float, float]:
    """WGS-84 → GCJ-02(给高德/腾讯底图用)。"""
    if _out_of_china(lat, lon):
        return lat, lon
    d_lat, d_lon = _delta(lat, lon)
    return lat + d_lat, lon + d_lon


def gcj02_to_wgs84(lat: float, lon: float) -> tuple[float, float]:
    """GCJ-02 → WGS-84(车端原始坐标 → HA 地图/区域用的坐标)。

    用"减去一次偏移量"的近似法(误差米级), 再迭代一次把误差压到亚米级。
    """
    if _out_of_china(lat, lon):
        return lat, lon
    d_lat, d_lon = _delta(lat, lon)
    w_lat, w_lon = lat - d_lat, lon - d_lon
    # 迭代一次: 用换算结果再算一次偏移, 收敛到 <1 m
    d_lat2, d_lon2 = _delta(w_lat, w_lon)
    return lat - d_lat2, lon - d_lon2


# ── 命令后的"乐观状态"覆盖 ──────────────────────────────────────────
# 车端状态上报有延迟(通常几十秒~几分钟, 车休眠时更久)。如果命令发出后立刻
# 回读车端信号, 会读到**旧值** —— 表现就是"空调能开不能关""开关点完自己弹回去",
# HomeKit/Siri 也会因为读回的状态没变而认为命令失败。
#
# 做法: 命令成功后记下"我认为它现在是什么状态", 直到车端上报了**更新的**
# collectTime 才恢复用真实信号(另加一个兜底 TTL, 防止车端长时间不更新)。
#
# ⚠️ "更新的帧"必须**新到车来得及执行**(真机回弹事故):
# 用户 17:43:35 开遮阳帘, 17:43:36 云端就给了一帧 collect=09:43:36 的新采集 ——
# 它只比命令晚 1 秒, 车根本还没动, 信号 1724 仍是 0。旧逻辑"只要帧更新就失效"
# 被这一帧清掉了乐观状态, 界面 1 秒后从"开"弹回"关", 60 秒后才由真实上报改回 "开"。
# 所以: 帧比命令时戳新、但 **新得不足 OVERRIDE_GRACE_SECONDS** 时, 仍以覆盖值为准。
OVERRIDE_GRACE_SECONDS = 120.0     # 命令后至少"宽限"这么久, 才允许新帧改写状态
CONTROL_CONFIRMATION_SECONDS = 180.0  # 最多等待真实状态确认 3 分钟


class StateOverrides:
    """按 key 记住命令后的临时状态, 车端上报"新到足以生效"的数据后自动失效。"""

    def __init__(self, ttl_seconds: float = 900.0,
                 grace_seconds: float = OVERRIDE_GRACE_SECONDS,
                 confirmation_seconds: float = CONTROL_CONFIRMATION_SECONDS) -> None:
        self._items: dict[str, tuple[Any, int, float, int, int]] = {}
        # 确认跟踪独立于乐观覆盖：一致的新采样立即确认；不一致时真实信号照常显示，
        # 并最多等待 3 分钟，超时记录为未确认。
        self._confirmations: dict[str, tuple[Any, int, float, int]] = {}
        self._confirmation_results: dict[str, tuple[str, Any, int, int]] = {}
        self.ttl = ttl_seconds
        self.grace_ms = int(max(0.0, grace_seconds) * 1000)
        self.confirmation_seconds = max(0.0, confirmation_seconds)

    def remember(self, key: str, value: Any, collect_time: int = 0) -> None:
        """记下 key 的临时值; `collect_time` 是当前这帧车况的采集时刻。"""
        stamp = int(collect_time or 0)
        command_wall_ms = int(time.time() * 1000)
        expires = time.time() + self.ttl
        self._items[key] = (value, stamp, expires, command_wall_ms,
                            command_wall_ms + self.grace_ms)
        self._confirmations[key] = (value, stamp, time.time() + self.confirmation_seconds,
                                    command_wall_ms)
        self._confirmation_results.pop(key, None)

    def recall(self, key: str, collect_time: int = 0) -> Any:
        """取临时值; 车端给出"命令后且已过宽限期"的新状态(或超时)时返回 None。"""
        item = self._items.get(key)
        if item is None:
            return None
        value, stamp, expires, command_wall_ms, grace_until_ms = item
        if time.time() > expires:
            self._items.pop(key, None)
            return None
        if collect_time and stamp and int(collect_time) > stamp:
            # 帧是命令后的采集, 但命令刚发出时车还没执行 —— 宽限期内的旧值不能作数
            sample = int(collect_time)
            sample_ms = sample if sample > 10_000_000_000 else sample * 1000
            if sample_ms >= grace_until_ms and sample_ms >= command_wall_ms - 5_000:
                self._items.pop(key, None)      # 车端已有充分时间执行 → 以车端为准
                return None
        return value

    def forget(self, key: str) -> None:
        self._items.pop(key, None)
        self._confirmations.pop(key, None)
        self._confirmation_results.pop(key, None)

    @staticmethod
    def _sample_is_after_command(sample: int, stamp: int, command_wall_ms: int) -> bool:
        if not sample or sample <= stamp:
            return False
        if sample > 10_000_000_000:  # 毫秒时间戳，给时钟/采样舍入 1 秒
            return sample >= command_wall_ms - 1_000
        # 秒精度时间戳必须落在命令发生后的整秒，避免用命令前几秒的缓存确认。
        return sample >= (command_wall_ms + 999) // 1000

    def confirmation_pending(self, key: str, actual: Any, collect_time: int = 0) -> bool:
        """是否仍在等车端确认；吻合的新采样立即完成，不吻合时最多等待期限。"""
        sample = int(collect_time or 0)
        item = self._confirmations.get(key)
        if item is None:
            result = self._confirmation_results.get(key)
            if result and result[0] == "unconfirmed":
                _status, expected, stamp, command_wall_ms = result
                fresh = self._sample_is_after_command(sample, stamp, command_wall_ms)
                if fresh and actual is not None and actual == expected:
                    self._confirmation_results[key] = ("confirmed", expected, stamp, command_wall_ms)
                    self._items.pop(key, None)
            return False
        expected, stamp, expires, command_wall_ms = item
        if time.time() > expires:
            self._confirmations.pop(key, None)
            self._items.pop(key, None)
            self._confirmation_results[key] = ("unconfirmed", expected, stamp, command_wall_ms)
            return False
        fresh = self._sample_is_after_command(sample, stamp, command_wall_ms)
        if fresh and actual is not None and actual == expected:
            self._confirmations.pop(key, None)
            self._items.pop(key, None)
            self._confirmation_results[key] = ("confirmed", expected, stamp, command_wall_ms)
            return False
        return True

    def confirmation_result(self, key: str) -> str | None:
        """最近一次命令的最终结果；新命令会清掉旧结果。"""
        result = self._confirmation_results.get(key)
        return result[0] if result else None

    def confirmation_value(self, key: str) -> Any:
        item = self._confirmations.get(key)
        if item is not None:
            return item[0]
        result = self._confirmation_results.get(key)
        return result[1] if result else None

    def pending_confirmations(self) -> dict[str, Any]:
        """当前待确认命令的 key→期望值快照，供协调器安排只读确认轮询。"""
        return {key: item[0] for key, item in self._confirmations.items()}

    def unconfirmed_commands(self) -> dict[str, Any]:
        """最近一次已超时但尚无新鲜匹配采样的控车请求。"""
        return {key: item[1] for key, item in self._confirmation_results.items()
                if item[0] == "unconfirmed"}

    def confirmation_seconds_left(self, key: str) -> float | None:
        item = self._confirmations.get(key)
        return max(0.0, item[2] - time.time()) if item else None


def previous_week_window_seconds(now=None) -> tuple[int, int]:
    """上一个**完整自然周**(上周一 00:00:00 ~ 上周日 23:59:59, 本地时区), 秒。

    `getLastweekEC` 要的就是这个"周汇总"窗口(与 EU 版 App 的算法一致):
    传整周返回 driverEC/acEC/otherEC; 传小窗口(如 15 分钟)直接回 `100 未找到数据!`
    —— 它**不是**任意区间接口(实测见 docs/PROTOCOL.md §6.3)。
    用 `datetime.now()`(宿主本地时区), 与集成其它日界(stats/daily_series)同一口径。
    """
    import datetime as _dt
    now = now or _dt.datetime.now()
    this_monday = (now - _dt.timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0)
    start = this_monday - _dt.timedelta(days=7)
    end = this_monday - _dt.timedelta(seconds=1)
    return int(start.timestamp()), int(end.timestamp())


def parse_lastweek_ec(data: Any) -> dict[str, float | None]:
    """把 `getLastweekEC` 的 data 归一成 `{"driver":…, "ac":…, "other":…}`(kWh, float)。

    服务端给的是字符串(实测 `{"driverEC":"86.9","acEC":"8.6","otherEC":"6.2"}`);
    缺字段给 None —— 与 0.0 区分(None = 没这个字段/拿不到, 0.0 = 真的一点都没用)。
    """
    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    d = data if isinstance(data, dict) else {}
    return {"driver": _f(d.get("driverEC")),
            "ac": _f(d.get("acEC")),
            "other": _f(d.get("otherEC"))}


# ── 轮询策略 ────────────────────────────────────────────────────────
MIN_POLL_SECONDS = 60          # (旧的两档函数用)全局下限
# 停车档的下限(可调): 官方 App 静止档是 60s, 但用户可按自己需要调低到 20s;
# 再低没有意义 —— 车端在停车时本来就很少上报新帧。
MIN_PARKED_POLL_SECONDS = 20


def order_addresses_by_family(infos: list, prefer_ipv4: bool = True) -> list:
    """把 `socket.getaddrinfo` 的结果重排: **优先 IPv4**, 同族内保持原顺序。

    为什么需要: 云端域名的 DNS 会返回 **两条 AAAA(IPv6) 且排在 IPv4 之前**;
    当本机/路由的 IPv6 出口变成"黑洞"(SYN 无响应)时, 标准库会顺着地址表**逐个串行**尝试,
    每个都等满客户端超时 —— 2 条 AAAA × 20 秒 = **每轮白等 40 秒**。
    证据: HA 里 351 个慢样本全部落在 40.2 秒的整数倍(×1/×2/×3/×5/×6), 2~40 秒之间一个都没有;
    同一时刻从外部发起同一个请求只要 0.2 秒。

    这里**不是禁用 IPv6**, 只是把它排到 IPv4 之后: v6 正常时依然会被用上(第一组就是 v6),
    真遇到黑洞也最多多等一次"连接超时"。
    """
    four, six, other = [], [], []
    for info in infos or []:
        fam = info[0] if isinstance(info, (tuple, list)) and info else None
        if fam == 2:          # AF_INET
            four.append(info)
        elif fam == 10:       # AF_INET6
            six.append(info)
        else:
            other.append(info)
    return (four + six + other) if prefer_ipv4 else (six + four + other)


def choose_poll_seconds(*, parked: int, trip: int, driving: bool, launch_boost: bool,
                        short_stop: bool = False, rate_limited: bool = False,
                        floor: int = 6, viewing_seconds: int | None = None) -> int:
    """轮询档位决策(纯函数, 便于单测)。

    档位与依据:
      * **行驶中** → `trip`(行程采样间隔，默认 6 秒)。
        这个值同时决定行程轨迹点的时间分辨率。
      * **出发提速**(解锁 / 上电 / 非 P 挡, 且开关打开) → 也用 `trip`:
        停车档默认 60s, 不提速的话"出发后的头一分钟"会整段丢掉(等价 EU 版 mate 的 PARKED_ALERT)。
      * **短停快档**(`short_stop`: 一趟行程刚结束的一段时间内) → 也用 `trip`:
        抓住"下车买个东西 / 接人, 很快又出发"这种短停再出发 —— 停车档 60s 时,
        这类短停+再出发很容易整段漏掉; 窗口长度可配(0 = 关闭)。
        注意: 提速的**判断本身**也要等下一帧才能看到(有 ≤parked 秒的固有延迟), 这是无法消除的。
      * **限流冷却中** → 退避:`max(parked, 下限) * 2`。
      * **其余**(停车 / 充电) → `parked`(默认 60s, 与官方 App 静止档一致; 下限 20s 可调)。

    停车时**不停止轮询**: 车端休眠时本来就不上报, 停轮询只会让"车又动了"发现不了。
    """
    base = max(int(parked), MIN_PARKED_POLL_SECONDS)
    if rate_limited:
        return max(base * 2, 120)
    if driving or launch_boost or short_stop:
        return max(int(trip), floor)
    if viewing_seconds is not None:
        return min(base, max(floor, int(viewing_seconds)))
    return base


def is_c10(car_type, model="") -> bool:
    return bool(re.search(r"(?<![A-Z0-9])C10(?![A-Z0-9])", f"{car_type} {model}", re.I))


def _valid_range_km(value: Any) -> float | None:
    if (isinstance(value, (int, float)) and not isinstance(value, bool)
            and value >= 0 and math.isfinite(value)):
        return value
    return None


def _range_mode(signals: dict) -> str:
    return "CLTC" if signals.get("range_mode_code") == 0 else "WLTC"


def _range_for_mode(signals: dict, kind: str, mode: str) -> tuple[float | None, str | None]:
    alternate = "WLTC" if mode == "CLTC" else "CLTC"
    for condition in (mode, alternate):
        value = _valid_range_km(signals.get(f"range_{kind}_{condition.lower()}"))
        if value is not None:
            return value, f"{condition}:{kind}"
    return None, None


def reev_ranges(signals: dict) -> dict:
    """增程车的"燃油续航 / 纯电续航 / 油电总续航" —— 按工况选定(纯函数, 可单测)。

    工况来自信号 `3262`(0=CLTC, 1=WLTC; 缺失时按 WLTC —— 与官方 App 的分支默认一致)。
    三组各有 CLTC/WLTC 两套, 车端只报一套的情况也存在, 所以缺失时**互相回退**。
    验证过的算术关系(EU mate): 总续航 = 燃油续航 + 纯电续航。
    纯电车没有这些信号 → 全部返回 None。
    """
    if not signals:
        return {"fuel_km": None, "ev_km": None, "total_km": None, "mode": None}
    mode = _range_mode(signals)
    return {
        "fuel_km": _range_for_mode(signals, "fuel", mode)[0],
        "ev_km": _range_for_mode(signals, "ev", mode)[0],
        "total_km": _range_for_mode(signals, "total", mode)[0],
        "mode": mode,
    }


def seat_rows(signals: dict, abilities=()) -> dict:
    """这辆车有没有二排/三排座椅, 以及各有什么功能(纯函数, 可单测)。

    ★ 门控为什么用**能力位**而不是"信号有没有值" ★
    实测(纯电 C10): 它**照样上报** `1879/1880/3727/3728 = 0` —— 值 0 既可能是
    "座椅关着", 也可能是"没这套硬件", 从值上分不出来; 三排的 `12276/12277` 则干脆缺席,
    可以用"是否存在"兜底。而能力位里 22=二排、67=二排通风、85/93=三排左/右加热(见 CN App
    `LpCarTempActivity` 的显隐条件), 实测那辆 C10 的 abilities **不含** 22/67/85/93 → 不会误显示。

    ⚠️ 能力位不是处处可靠(那辆 C10 的 abilities 里也有 "20", 而研究里它在 App 里是"增程"
    判据) —— 所以在二排这种"信号会假阳性"的地方用能力位;增程判定则用"燃油给不给里程
    做贡献"的算术证据(`is_reev`), 单看油量百分比也被实测证明会假阳性。
    """
    ab = {str(x) for x in (abilities or ())}
    sig = signals or {}
    return {
        "rear_heat": "22" in ab,
        "rear_vent": "67" in ab,
        "third_heat_left": "85" in ab or sig.get("seat_heat_third_left") is not None,
        "third_heat_right": "93" in ab or sig.get("seat_heat_third_right") is not None,
    }


# ── 增程(REEV)判定 ──────────────────────────────────────────────────
# 判据只取"燃油在给里程做贡献"的硬证据:
#   ① 燃油续航 > 0(`3256` CLTC / `3259` WLTC, 按工况 3262 选);
#   ② 油电总续航 > 纯电续航(`3258/3261` > `3257/3260`)。
#   ⚠️ **不看** `fuel_level`(3235)/`fuel_ml`(3263) —— 实测(车主反馈): 一辆没有油箱的
#      纯电车 3235 报固定 80, 旧判据"燃油量出现正值"因此把它误判成增程, 燃油块 / 双续航
#      胶囊 / 油耗请求一起冒出来; 而那辆车的续航算术是自洽的纯电(总续航 == 纯电续航)。
#   ⚠️ **不能**只看 `range_total_*`(3258/3261): 所有车都有"综合续航" ——
#      增程车 = 燃油 + 纯电, 纯电车 = 纯电续航, 所以要比它**大于**纯电续航才算证据。
#   ⚠️ 也不看 `fuel_heater_level`(2956): 它是"燃油加热器档位", 常态就是 0。


def range_evidence(primary: tuple, secondary: tuple) -> str | None:
    """Never infer propulsion by comparing readings from two different cycles."""
    fuel, ev, total = primary if primary[0] is not None or None not in primary[1:] else secondary
    extra = total > ev if total is not None and ev is not None else None
    if fuel is not None:
        return "fuel-range" if fuel > 0 and extra is not False else None
    return "combined-range" if extra else None


def is_reev(signals: dict) -> bool:
    """Only positive, non-contradictory same-cycle evidence can latch REEV."""
    if not signals:
        return False
    def cycle(name):
        return tuple(_valid_range_km(signals.get(f"range_{kind}_{name}"))
                     for kind in ("fuel", "ev", "total"))
    cltc, wltc = cycle("cltc"), cycle("wltc")
    return (range_evidence(cltc, wltc) if _range_mode(signals) == "CLTC"
            else range_evidence(wltc, cltc)) is not None


def resolve_reev(signals: dict, known: bool = False) -> bool:
    """综合"**这辆车**是不是增程"的判定(带记忆, 只升不降)。

    "是不是增程"对某个 VIN 来说是**永久的硬件属性**, 不会中途改变 —— 所以一旦见过
    燃油顶出里程的帧就记住(调用方持久化), 之后即使油箱见底也不再判错:
    见过一次的车永久为真; 从未见过的车永远升不上来。
    """
    return bool(known) or is_reev(signals)


def pick_poll_seconds(poll_seconds: int, driving_seconds: int, driving: bool,
                      floor: int = MIN_POLL_SECONDS) -> int:
    """该用哪个轮询间隔: **行驶中快、停车慢**。

    参考 EU 版的双档轮询(它按"已锁 + 已驻车 + 未充电"判定安静后放慢);这里按
    "是否在开"切档: 位置/速度只有开车时才有意义, 停车时没必要高频拉。

    * 行驶间隔**不会超过**停车间隔(用户把停车调得比行驶还短时, 取更短的那个)
    * 有下限(默认 60 秒), 避免把请求打得过密

    停车时**不能停轮询** —— 车端休眠时本来就不上报, 停轮询只会让"车又动了"发现不了。
    """
    poll_seconds = max(int(floor), int(poll_seconds))
    if not driving:
        return poll_seconds
    return max(int(floor), min(int(driving_seconds), poll_seconds))


# ── 车况信号 ────────────────────────────────────────────────────────
# 服务端把全车信号压成一个 `signalMap`: {信号号: 值}。信号号→含义的对照表
# 不是我们猜的, 而是与 EU 版 HA 集成(kerniger/leapmotor-ha)交叉核对过的 ——
# 那份表标注"已用 APK 字段名 + C10/B10 实车校验", 且与国内 App 的
# `ServerCarInfoBean` 字段一一对应(见 docs/PROTOCOL.md §4)。
#
# 本表用来自动生成实体属性, 缺失的信号直接为 None, 不影响其它信号。
SIGNAL_IDS: dict[str, str] = {
    # 位置(优先带符号的 2/3, 依次回落到 3724/3725、2191/2190)
    "2": "longitude",
    "3": "latitude",
    "sts": "signal_time",                    # 车端最后一次上报时间(ms)
    # 电量 / 续航
    "100003": "soc_precise",                 # 电量 %(带小数, 如 36.9)
    "1204": "soc",                           # 电量 %(整数)
    "2188": "range_live",                    # 表显剩余续航 km(纯电车主页那个数)
    # ── 增程(REEV)的续航: CLTC / WLTC 两套, 用信号 3262 选(0=CLTC, 1=WLTC) ──
    #    取自 CN App 的字段名(权威): cltcGasolineRemainMileage / wltcGasolineRemainMileage …
    "3256": "range_fuel_cltc",               # CLTC 燃油续航 km
    "3259": "range_fuel_wltc",               # WLTC 燃油续航 km
    "3257": "range_ev_cltc",                 # CLTC 纯电续航 km
    "3260": "range_ev_wltc",                 # WLTC 纯电续航 km
    "3258": "range_total_cltc",              # CLTC 油电总续航 km
    "3261": "range_total_wltc",              # WLTC 油电总续航 km
    "3262": "range_mode_code",               # 当前工况: 0=CLTC, 1=WLTC
    "3235": "fuel_level",                    # 燃油量 %
    # ⚠️ 3263 的单位是**毫升**(EU 三个项目一致: mate 明确除以 1000;48 L 的油箱报 45382
    #    → 只能是毫升)。对外要 /1000 才是升 —— 名字里带单位, 免得再踩。
    "3263": "fuel_ml",
    # 里程 / 行驶
    "1318": "odometer",                      # 总里程 km(已与里程接口交叉验证)
    "1319": "speed",                         # 车速 km/h
    "1010": "gear",                          # 档位
    "1944": "vehicle_state_code",
    "1480": "parking_brake",                 # 驻车制动
    "1258": "ready",                         # 上电就绪(on3)
    # 四轮胎压(kPa)+ 报警位
    "2646": "tire_fl",
    "2653": "tire_fr",
    "2660": "tire_rl",
    "2667": "tire_rr",
    "2641": "tire_alarm_fl",
    "2648": "tire_alarm_fr",
    "2655": "tire_alarm_rl",
    "2662": "tire_alarm_rr",
    # 门窗
    "1298": "lock_status",                   # 1=已锁, 0=未锁
    "1281": "trunk_open",
    # ⚠️ 这里曾经按 EU 表把 1879/1880/3727/3728 当成"车窗开度" —— 在 CN 车上它们是**后排座椅**!
    #    证据(CN App, 权威): OooOOO0.java 里
    #        leftbackState=get_$1879 / rightbackState=get_$1880  → 二排加热档位
    #        twoLeftWindState=get_$3727 / twoRightWindState=get_$3728 → 二排通风档位
    #    CN 的车窗开度是下面那四个(644/645/865/866); 每轮读到的值都是 "开度 %"。
    "1879": "seat_heat_rear_left",           # 二排左 加热档位 0~3
    "1880": "seat_heat_rear_right",          # 二排右 加热档位
    "3727": "seat_vent_rear_left",           # 二排左 通风档位
    "3728": "seat_vent_rear_right",          # 二排右 通风档位
    "12276": "seat_heat_third_left",         # 三排左 加热档位(C16 6 座; 三排无通风)
    "12277": "seat_heat_third_right",        # 三排右 加热档位
    "644": "window_percent_left_front",      # CN 车窗开度 %: 左前
    "645": "window_percent_left_rear",       # 左后
    "865": "window_percent_right_front",     # 右前
    "866": "window_percent_right_rear",      # 右后
    "1946": "rear_window_heat",
    # 充电
    "1149": "charge_connection",             # 充电枪连接状态
    "1197": "dc_cable_connected",
    "1177": "charging_voltage",              # 充电电压 V
    "1178": "charging_current",              # 充电电流 A
    "1200": "remaining_charge_minutes",      # 剩余充电分钟
    "1182": "battery_min_temp",              # 电池最低温 ℃
    "1186": "battery_heating",               # 电池加热中
    "48": "healthy_charging",                # 健康充电开关
    "47": "charge_plug",
    "3737": "charge_schedule_cancelled",
    "3638": "parking_photo",                 # 驻车照片可用
    # 空调 / 座椅 / 加热
    "1938": "climate_on",
    "3713": "climate_mode",                  # 0=关, 1=极速降温, 3=极速升温, 4=换气
    "1939": "ac_mode",                       # 0=自动, 1=手动(不是冷暖!)
    "1941": "ac_fan_level",
    "2183": "climate_temp_left",
    "2184": "climate_temp_right",
    "1349": "interior_temp",                 # 车内温度 ℃
    "2100": "seat_heat_driver",
    "2101": "seat_vent_driver",
    "2118": "seat_heat_passenger",
    "2119": "seat_vent_passenger",
    "1624": "steering_heat_minutes",           # 剩余分钟/档位(实测常驻 15, 不能当开关用)
    "49": "mirror_heat_left",
    "50": "mirror_heat_right",
    "1348": "ptc_power",
    "2669": "fast_cooling",
    "2681": "fast_heating",
    # 其它
    # 实测(真车): 1724 精确跟随「遮阳帘」指令 240 —— 开后 0→100, 关后回 0,
    # 全量差分里只有它变化。EU 表把它叫天窗开度, 在本车就是**遮阳帘开度(%)**。
    "1724": "sunshade_percent",
    # 天窗: 1718 是**天窗玻璃**开度(0~10 刻度, 24 款 C11 等), 与 1724 的遮阳帘不是一个东西。
    "1718": "sunroof_opening",
    # 车载冰箱(CN 车端; 控制指令尚未解出, 这里只做状态展示)
    "10709": "fridge_on",                     # 冰箱电源 0/1
    "10708": "fridge_mode",                   # 0=冷藏, 1=保温(50℃)
    "10707": "fridge_target_temp",            # 制冷目标温度 ℃(-6~15)
    "10711": "fridge_style",                  # 0=标准, 1=急速
    "10712": "fridge_fault",                  # 故障码, 0=正常
    "11190": "fridge_park_on",                # 离车保温开关 0/1
    "11189": "fridge_park_hours",             # 离车保温时长 h
    "11191": "fridge_park_cycle",             # 0=仅本次, 1=每次
    "11260": "fridge_park_end",               # 离车保温截止(秒级时间戳)
    "2189": "park_assist_enabled",            # 自动泊车可用
    "6047": "speed_limit_unit",               # 限速单位
    "6048": "speed_limit_kmh",                # 限速值
    "12054": "speed_limit_enabled",           # 限速识别开关
    "2956": "fuel_heater_level",              # 燃油加热器油量档位 0~4
    "100011": "ext_100011",                   # 扩展信号(EU 亦未命名)
    "100012": "ext_100012",
    "100013": "ext_100013",
    "100014": "ext_100014",
    "100015": "ext_100015",
    "100016": "ext_100016",
    "100017": "ext_100017",
    "3636": "sentry_mode",
    "1255": "security_armed",                # 原厂防盗/电子围栏设防 0/1
    "1256": "remote_session",
    "1257": "raw_1257",
    "1277": "door_open_driver",              # 主驾左前门 0=关, 1=开
    "1278": "door_open_passenger",           # 副驾右前门
    "1279": "door_open_left_rear",           # 左后门
    "1280": "door_open_right_rear",          # 右后门
    "1282": "raw_1282",
    # 四窗状态: 0=关, 2=开(目视确认: 发 "2" 后四条一起变 2, 四窗全开)
    # ⚠️ 1693~1696 与"左前/右前/左后/右后"的**对应顺序尚未确认**(只验证了同开同关)
    "1693": "window_state_1",
    "1694": "window_state_2",
    "1695": "window_state_3",
    "1696": "window_state_4",
    "1816": "steering_wheel_heating",          # 方向盘加热开关位(0/1) —— 别用 1624 判断开关!
    "1943": "recirculation",                   # 空调循环: 0=外循环, 1=内循环
    "1945": "windshield_defrost",           # 风挡除霜(EU 表 windshieldDefrost)
    "3366": "raw_3366",
    "3736": "charge_completed",              # 充满自动截断标志 0/1
    "6469": "raw_6469",
    "100004": "raw_100004",
    "100010": "raw_100010",
    "11259": "raw_11259",
    "11270": "raw_11270",
    "11271": "raw_11271",
    "14742": "raw_14742",
    "14743": "raw_14743",
    "14745": "raw_14745",
    "14746": "raw_14746",
}

# 这些信号在 signalMap 里是"开关/状态位", 统一按 0/1 语义解释
_ON_FLAGS = ("climate_on", "battery_heating", "ready", "trunk_open", "parking_brake",
             "healthy_charging", "sentry_mode", "charge_plug", "dc_cable_connected",
             "mirror_heat_left", "mirror_heat_right", "rear_window_heat", "fast_cooling",
             "fast_heating", "windshield_defrost", "charge_completed", "security_armed",
             "charge_schedule_cancelled", "recirculation", "fridge_on", "fridge_park_on",
             "door_open_driver", "door_open_passenger", "door_open_left_rear",
             "door_open_right_rear")


def _num(value: Any) -> float | None:
    """把信号值转成数字(信号可能是 int/float/数字字符串/None)。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def coordinate_pair(raw: dict, signals: dict | None = None) -> tuple[float | None, float | None]:
    """Choose latitude and longitude from a single source, preserving signed readings."""
    signals = signals or {}
    lat = _num(signals.get("latitude", raw.get("3")))
    lon = _num(signals.get("longitude", raw.get("2")))
    negative = any(v is not None and v < 0 for v in (lat, lon))
    pairs = [(lat, lon)]
    if not negative:
        # These two backup signals sometimes contain absolute values only.
        pairs.append((_num(raw.get("3725")), _num(raw.get("3724"))))
    pairs.append((_num(raw.get("2190")), _num(raw.get("2191"))))
    for a, b in pairs:
        if a is None or b is None:
            continue
        if -90 <= a <= 90 and -180 <= b <= 180:
            return a, b
        break
    return None, None


def _head_snippet(blob: bytes, n: int = 48) -> str:
    """响应体开头一小段的**可打印**形式(诊断用: 一眼看出是 HTML / JSON / 二进制)。"""
    return "".join(chr(b) if 32 <= b < 127 else "." for b in blob[:n])


MAX_ASSET_BYTES = 32 * 1024 * 1024


def read_asset(response: Any, max_bytes: int = 0) -> bytes:
    """Probe a prefix or reject an oversized complete asset, even without Content-Length."""
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError("无效的素材读取上限")
    prefix = 0 < max_bytes <= MAX_ASSET_BYTES
    length = (getattr(response, "headers", None) or {}).get("Content-Length")
    if not prefix and length is not None:
        try:
            declared = int(length)
        except (TypeError, ValueError):
            declared = None
        if declared is not None and declared > MAX_ASSET_BYTES:
            raise ValueError("素材文件超过大小上限")
    blob = response.read(max_bytes if prefix else MAX_ASSET_BYTES + 1)
    if len(blob) > MAX_ASSET_BYTES:
        raise ValueError("素材文件超过大小上限")
    return blob


def _asset_meta(resp: Any, blob: bytes) -> dict:
    """素材包响应的"形状"描述(诊断用)。**不含** query(里面有 vin/key)与响应体。

    为什么留着它: 车主反馈过素材下载失败("file is not a zip" / "3dkey 响应异常"),
    而这类问题只在特定车型/网络下出现, 本地无法复现 —— 状态码/内容类型/字节数/头部
    这几项能区分"风控页 / 网关错误页 / 登录页 / 真的换了格式"。
    """
    url = ""
    try:
        url = str(resp.geturl() or "")
    except Exception:  # noqa: BLE001
        url = ""
    host, path = "", ""
    if url:
        try:
            from urllib.parse import urlsplit
            parts = urlsplit(url)
            host, path = parts.netloc, parts.path        # 刻意丢掉 query
        except Exception:  # noqa: BLE001
            host = url.split("/")[2] if url.count("/") >= 2 else ""
    headers = getattr(resp, "headers", None)
    return {
        "status": getattr(resp, "status", None),
        "content_type": str((headers.get("Content-Type") if headers else "") or ""),
        "content_length": str((headers.get("Content-Length") if headers else "") or ""),
        "bytes": len(blob),
        "host": host,
        "path": path,
        "head": _head_snippet(blob),
        "looks_zip": blob.startswith(b"PK"),
        "looks_gzip": blob[:2] == b"\x1f\x8b",
    }


@dataclass
class CarState:
    """一帧车况。字段见 SIGNAL_IDS;未上报的信号为 None。"""

    vin: str = ""
    collect_time: int = 0                    # 服务端采集时间(epoch ms)
    signals: dict[str, float] = field(default_factory=dict)   # 名称 → 值(已按表翻译)
    raw: dict[str, Any] = field(default_factory=dict)         # 原始 signalMap(保留原键)
    native_raw: dict[str, Any] = field(default_factory=dict)  # 同步档案允许字段的原键/原值
    raw_layout: str = "signal_map"
    source_timestamps: dict[str, Any] = field(default_factory=dict)
    source_vin: str = ""
    coordinate_system: str = "unknown"
    seat_folds: dict[str, Any] = field(default_factory=dict)
    # 响应里的业务码(0=成功)。解析函数**不会**因非 0 抛异常(它只回空对象),
    # 所以调用方要拿这个码去判断"是限流/风控还是普通失败"(见 is_rate_limited)。
    resp_code: int | None = None
    waf_blocked: bool = False

    # ── 便捷读取 ──
    def get(self, name: str) -> float | None:
        return self.signals.get(name)

    def flag(self, name: str) -> bool | None:
        """开关类信号: 0/1 → False/True;未知 → None。"""
        v = self.signals.get(name)
        if v is None:
            return None
        return bool(int(v))

    @property
    def latitude(self) -> float | None:
        return coordinate_pair(self.raw, self.signals)[0]

    @property
    def longitude(self) -> float | None:
        return coordinate_pair(self.raw, self.signals)[1]

    @property
    def latitude_wgs(self) -> float | None:
        """纬度, **WGS-84**(HA 地图 / zone / 手机口径)。

        车端给的是 GCJ-02, 这里换算成国际标准坐标 —— 用户才能直接在地图上
        拖一个圆当围栏; 原始值见 `latitude`。
        """
        lat, lon = self.latitude, self.longitude
        if lat is None or lon is None:
            return None
        return gcj02_to_wgs84(lat, lon)[0]

    @property
    def longitude_wgs(self) -> float | None:
        """经度, WGS-84(说明见 `latitude_wgs`)。"""
        lat, lon = self.latitude, self.longitude
        if lat is None or lon is None:
            return None
        return gcj02_to_wgs84(lat, lon)[1]

    @property
    def soc(self) -> float | None:
        """电量 %(优先带小数的精确值)。"""
        v = self.signals.get("soc_precise")
        if v is None:
            v = self.signals.get("soc")
        return v

    @property
    def range_km(self) -> float | None:
        """表显剩余续航 km。"""
        return self.range_with_basis()[0]

    def range_with_basis(self, *, reev: bool | None = None, c10: bool = False) -> tuple[float | None, str | None]:
        """返回表显剩余续航和实际信号口径；HA 传入该车辆已判定的能源类型。"""
        if reev is None:
            reev = is_reev(self.signals)
        mode = _range_mode(self.signals)
        live = _valid_range_km(self.signals.get("range_live"))
        # Quarantine four-digit BEV outliers only for C10. Never clip an extended-range total.
        electric_c10 = c10 and not reev
        if electric_c10 and live is not None and live >= 1000:
            live = None
        if not reev and live is not None:
            return live, "live"

        # Keep the same fallback order as the phone. Never add fuel to a
        # reported total, or mix CLTC and WLTC components.
        if reev and _range_for_mode(self.signals, "total", mode)[0] is None:
            for condition in (mode, "WLTC" if mode == "CLTC" else "CLTC"):
                fuel = _valid_range_km(self.signals.get("range_fuel_" + condition.lower()))
                ev = _valid_range_km(self.signals.get("range_ev_" + condition.lower()))
                if fuel is not None and ev is not None and math.isfinite(fuel + ev):
                    return fuel + ev, condition + ":combined"
            fuel = _range_for_mode(self.signals, "fuel", mode)[0]
            if (live is not None and fuel is not None and _range_for_mode(self.signals, "ev", mode)[0] is None
                    and math.isfinite(live + fuel)):
                return live + fuel, "live:combined"
        kinds = ("total", "ev") if reev else ("ev", "total")
        for kind in kinds:
            value, basis = _range_for_mode(self.signals, kind, mode)
            if value is not None and (not electric_c10 or value < 1000):
                if basis == "WLTC:ev" and self.raw_layout in ("named_signal", "named_data"):
                    basis = "t03:expected"  # 具名帧将 expectedMileage 归一为 3260，实际工况未明示
                return value, basis
        return (live, "live") if live is not None else (None, None)

    def tire_bar(self, corner: str) -> float | None:
        """四轮胎压, 单位 bar(车端上报 kPa)。corner: fl/fr/rl/rr。"""
        v = self.signals.get(f"tire_{corner}")
        return None if v is None else round(v / 100.0, 2)

    @property
    def windows_open(self) -> bool | None:
        """是否有车窗开着(0=关, >0=开); 完全没数据时返回 None。

        ⚠️ 注意别写成 `any(...) or None` —— 那样"全关"(False)会被转成 None。
        本车用 1693~1696 表示四窗状态(0=关, 2=开)。
        """
        states = [self.signals.get(f"window_state_{i}") for i in (1, 2, 3, 4)]
        if all(v is None for v in states):
            return None
        return any(v is not None and v > 0 for v in states)

    @property
    def sunshade_open(self) -> bool | None:
        """遮阳帘是否开着(0=全关, >0=开); 车端没上报时 None。"""
        v = self.signals.get("sunshade_percent")
        return None if v is None else v > 0

    @property
    def doors_open(self) -> dict[str, bool | None]:
        """四门开闭(driver/passenger/left_rear/right_rear); 0=关, 1=开。"""
        return {
            "driver": self.flag("door_open_driver"),
            "passenger": self.flag("door_open_passenger"),
            "left_rear": self.flag("door_open_left_rear"),
            "right_rear": self.flag("door_open_right_rear"),
        }

    @property
    def any_door_open(self) -> bool | None:
        """是否有车门开着; 四门都没上报时 None。"""
        values = [v for v in self.doors_open.values() if v is not None]
        return any(values) if values else None

    @property
    def sunroof_open(self) -> bool | None:
        """天窗是否开着(1718 是 0~10 刻度, >0 即开); 没上报时 None。"""
        v = self.signals.get("sunroof_opening")
        return None if v is None else v > 0

    @property
    def charge_completed(self) -> bool | None:
        """是否已充满(3736 充满自动截断标志); 没上报时 None。"""
        return self.flag("charge_completed")

    @property
    def security_armed(self) -> bool | None:
        """原厂防盗是否已设防(1255); 没上报时 None。"""
        return self.flag("security_armed")

    @property
    def locked(self) -> bool | None:
        """车门锁状态(信号 1298: 1=已锁, 0=未锁)。"""
        v = self.signals.get("lock_status")
        if v is None:
            return None
        return int(v) == 1

    @property
    def charging(self) -> bool | None:
        """是否正在充电。

        ★ 判据以官方 App 为准(已修正): **只有 `1149 == 1` 才算充电中**。
        App 里就是这么写的 —— `LPCarOwnerFragment` 用 `chargeState != 1` 来隐藏"充电中"提示,
        `OooOo00` 把 **0 和 5 并列**当作"未插枪"。

        之前的写法是"电流绝对值 > 1" —— **错的**: 行驶/能量回收时电池电流本来就不为零,
        于是出现过"车在开却显示充电中"。历史数据证实那时的 1149 是 **5**,
        而被我们当成了"插着枪"。

        已知取值(1149, 官方 App 与实测):
          0 = 未插枪 / 未充电
          1 = 充电中
          2 = 已插枪待机(实测出现过一次)
          3 / 4 = 已插枪(预约充电等待等; 见 EU 版同名项目的实测注释)
          5 = **非连接**(真机: 没插枪时与 0 交替出现, 详见 `charge_plugged`)
        除 1 以外都不算充电中 —— 即便插着枪, 只要车端没报"充电中"就不误报。

        ★ 行驶护栏(修 C16 反馈的"行驶中充电中"): 物理上行驶中不可能充电, 但**某些车型
        在行驶中踩电门(能量回收/驱动电流变化)时, 车端会把 `charge_connection` 瞬时报成 1**
        (疑似该信号在部分车型上混入了"能量流动"语义)。因此判据再加一条硬约束:
        **只要车辆正在行驶(D/R 挡或车速 > 0)一律返回 False**, 无论 1149 报什么。
        这样即便车端偶发脏帧, 也不会在行驶中凭空多出一颗"充电中"。
        """
        if self.vehicle_state == "driving":
            return False
        conn = self.signals.get("charge_connection")
        if conn is None:
            return None
        try:
            code = int(conn)
        except (TypeError, ValueError):
            return None
        return code == 1

    @property
    def charge_plugged(self) -> bool | None:
        """充电枪是否插着(1149 **白名单** {1,2,3,4}; None = 车端没上报)。

        ⚠️ 判据是"白名单"而不是"非 0 即插枪" —— **`5` 不是插枪**(已修正):
          * 当晚实测: 车没插枪, 1149 在 **0 与 5 之间每 6~12 秒交替**, 同期 1197(直流枪)=0,
            传感器跟着在"已插枪/未插枪"之间跳 —— 用户看到"没插枪却显示已插枪未充电"。
          * 官方 App(`OooOo00`): 对 S01/T03 这类小车, `chargeState == 0 || == 5` **并列**
            当作"未插枪"; 对 C10 等车干脆不用 1149 判插枪(用 1197/47 枪信号)。
          * EU 版同名项目注释: "state 5 is observed while driving and is not a connection",
            其插枪集合正是 {1,2,3,4}。
        取值语义(白名单): 1=充电中(必然插着) / 2=已插枪待机(实测出现过) /
        3、4=已插枪(预约充电等待等, 见 EU 实测) / 0=未插枪 / 5=非连接(见上)。
        未知值一律**不算插枪**: 误报会凭空多出一颗"已插枪"胶囊, 漏报只是不显示 —— 宁可漏。
        ★ 行驶护栏: 行驶中物理上不可能插着枪, 但个别车型在行驶中会瞬时把 1149 报成 1/2,
        与 `charging` 同样加"行驶中一律 False"的硬约束, 免得行驶中冒出"已插枪未充电"胶囊。
        """
        if self.vehicle_state == "driving":
            return False
        conn = self.signals.get("charge_connection")
        if conn is None:
            return None
        try:
            return int(conn) in (1, 2, 3, 4)
        except (TypeError, ValueError):
            return None

    @property
    def vehicle_state(self) -> str | None:
        """行驶状态: driving / parked(优先档位, 其次车速)。"""
        gear = self.signals.get("gear")
        if gear is not None:
            if int(gear) in (1, 3):
                return "driving"
            if int(gear) in (0, 2):
                return "parked"
        speed = self.signals.get("speed")
        if speed is not None:
            return "driving" if speed > 0 else "parked"
        return None

    @property
    def ac_preset(self) -> str | None:
        """空调快捷预设的**当前状态** —— 只认"专属状态位", 推断不出来就返回 None。

        ⚠️ 踩坑记录(真机): **不能拿 `3713` climateMode 当预设**。它是**普通空调模式**
        (1=制冷 / 3=制热 / 4=换气): 用户点"制热"时 3713=3, 被误读成"极速升温"(界面显示 HI);
        空调空闲时残留的 4 也会被读成"快速除味"。`2669/2681`(rapidCooling/rapidHeating)
        同样只是在特定功能期间才置位, 不能当"当前预设"。

        目前**唯一**能确认与 App 同步的预设状态位是:
          * `1945` windshieldDefrost → 风挡除霜
        其余三项(极速降温 / 极速升温 / 快速除味)车端**不给状态**, 由集成侧本地记忆点亮
        (见 climate.py 的 `_preset_memo`; 空调关闭或车端报出预设即作废)。
        """
        if self.flag("climate_on") is not True:      # 空调没开 → 谈不上预设
            return None
        if self.flag("windshield_defrost"):
            return "风挡除霜"
        mode = self.get("climate_mode")
        # `3713=4`(换气) = App 的"快速除味"(用户实测: 它确实会同步; 点它时车端就是置 4)。
        # ⚠️ 只认 4: 1/3 是普通"制冷/制热"模式, 绝不能当预设(否则点制热会显示成"极速升温")。
        if mode is not None and int(mode) == 4:
            return "快速除味"
        return None


# Both paths preserve the original key, value and type for the sync archive.
_NATIVE_SIGNALS = frozenset({
    "2", "3", "3724", "3725", "2190", "2191", "100003", "1204", "1318", "1319", "1010",
    "1177", "1178", "1182", "1149", "1197", "47", "1258", "bcmKeyPositionOn3", "1944",
    "sts", "collectTime", "collectTimeMs", "longitude", "latitude", "soc", "totalMileage",
    "speed", "gearStatus", "batteryVoltage", "batteryCurrent", "minSingleTemp", "minBatteryTemp",
    "chargeState", "vehicleState", "plugStatus", "dcInputFastCharge", "acInputSlowCharge", "socPrecise",
})


class WAFBlockedError(RuntimeError):
    """The upstream gateway returned a block page instead of a vehicle list."""


def is_waf_blocked(response: Any) -> bool:
    """Require a gateway status AND a recognizable block page. A bare 405 is ambiguous."""
    if not isinstance(response, dict) or response.get("_status") not in (403, 405, 406, 429):
        return False
    raw = response.get("_raw")
    if not isinstance(raw, str):
        return False
    page = raw[:32768].lower()
    return any(marker in page for marker in (
        "aliyun_waf", "aliyunwaf", "aliyundoc.com/zh/waf", "阿里云web应用防火墙",
        "waf.aliyun", "web application firewall", "web应用防火墙",
    ))


def parse_car_state(payload: dict) -> CarState:
    """把 `signal/info/query` 的响应解析成 CarState。"""
    if is_waf_blocked(payload):
        return CarState(waf_blocked=True)
    data = (payload or {}).get("data") if isinstance(payload, dict) else None
    data = data if isinstance(data, dict) else {}
    raw = data.get("signalMap") if isinstance(data.get("signalMap"), dict) else {}
    signals: dict[str, float] = {}
    for sid, name in SIGNAL_IDS.items():
        if sid not in raw:
            continue
        v = raw.get(sid)
        if name in _ON_FLAGS and v is not None:
            n = _num(v)
            signals[name] = n if n is not None else v
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            signals[name] = float(v)
    # 带符号的经纬度可能因为第三方 JSON 序列化丢掉负号 —— 这里保留原始值,
    # 由 CarState.latitude/longitude 决定回落到哪个信号。
    try:
        resp_code = int(payload.get("code")) if isinstance(payload, dict) else None
    except (TypeError, ValueError):
        resp_code = None
    st = CarState(
        vin=str(data.get("vin") or ""),
        collect_time=int(data.get("collectTime") or data.get("collectTimeMs") or 0),
        seat_folds={k: data[k] for k in ("isLeftRearSeatFold", "isRightRearSeatFold") if k in data},
        signals=signals,
        raw={str(k): v for k, v in raw.items()},
        native_raw={str(k): v for k, v in raw.items() if str(k) in _NATIVE_SIGNALS},
        raw_layout="signal_map",
        source_timestamps={**{k: data[k] for k in ("collectTime", "collectTimeMs", "sts") if k in data},
                           **{f"signalMap.{k}": raw[k] for k in ("collectTime", "collectTimeMs", "sts") if k in raw}},
        source_vin=str(raw.get("vin") or data.get("vin") or ""),
        coordinate_system="gcj02",
        resp_code=resp_code,
    )
    return st


# T03/S01 的国内 App 使用具名字段分支；只在明确识别为 T03 或 S01 时归一化，不改其它车型的解析。
# 窗口映射使用国内的 644/645/865/866，不能搬用海外的后排座椅信号号。
_T03_NAMED_SIGNALS = {
    "1204": ("soc",), "100003": ("socPrecise",), "1318": ("totalMileage",), "1319": ("speed",),
    "3260": ("expectedMileage",), "2188": ("liveRemainingRange",),
    "1010": ("gearStatus",), "1944": ("vehicleState",),
    "2": ("longitude",), "3": ("latitude",),
    "1298": ("driverDoorLockStatus",), "1281": ("bbcmBackDoorStatus",),
    "1277": ("lbcmDriverDoorStatus",), "1278": ("rbcmDriverDoorStatus",),
    "1279": ("lbcmLeftRearDoorStatus",), "1280": ("rbcmRightRearDoorStatus",),
    "1258": ("bcmKeyPositionOn3",),
    "2646": ("leftFrontTirePressure",), "2653": ("rightFrontTirePressure",),
    "2660": ("leftRearTirePressure",), "2667": ("rightRearTirePressure",),
    "2641": ("leftFrontTirePressureState",), "2648": ("rightFrontTirePressureState",),
    "2655": ("leftRearTirePressureState",), "2662": ("rightRearTirePressureState",),
    "644": ("leftFrontWindowPercent",), "645": ("leftRearWindowPercent",),
    "865": ("rightFrontWindowPercent",), "866": ("rightRearWindowPercent",),
    "1693": ("driverWindowStatus",), "1694": ("rightFrontWindowStatus",),
    "1695": ("leftRearWindowStatus",), "1696": ("rightRearWindowStatus",),
    "1938": ("acSwitch",), "2183": ("acSetting",),
    "1349": ("indoorTemp", "interiorTemp"), "1941": ("acAirVolume",),
    "1943": ("acCircleMode",), "1177": ("batteryVoltage",),
    "1178": ("batteryCurrent",), "1200": ("chargeRemainTime",),
    "1182": ("minSingleTemp", "minBatteryTemp"), "1149": ("chargeState",),
    "1197": ("dcInputFastCharge",), "47": ("acInputSlowCharge",),
    "1816": ("steeringWheelHeating",), "49": ("leftMirrorHeating",), "50": ("rightMirrorHeating",),
}
_T03_BOOLEAN_SIGNALS = {
    "1298", "1281", "1277", "1278", "1279", "1280", "1258", "1938", "1943",
    "1693", "1694", "1695", "1696", "2641", "2648", "2655", "2662",
    "47", "1197", "1816", "49", "50",
}
T03_COMPAT_COOLDOWN_SECONDS = 3600


def _t03_code(payload: Any) -> int | None:
    value = payload.get("code", payload.get("result")) if isinstance(payload, dict) else None
    try:
        return int(value) if not isinstance(value, bool) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _t03_timestamp(*values: Any) -> int:
    for value in values:
        number = _num(value)
        if number is not None and math.isfinite(number) and number > 0:
            return int(number * 1000 if number < 10_000_000_000 else number)
        if isinstance(value, str):
            try:
                date = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone(timedelta(hours=8)))
                return max(0, int(date.timestamp() * 1000))
            except (ValueError, OverflowError, OSError):
                pass
    return 0


def _has_named_car_signals(source: Any) -> bool:
    return isinstance(source, dict) and any(
        name in source for names in _T03_NAMED_SIGNALS.values() for name in names
    )


def parse_t03_car_state(payload: Any, vin: str) -> CarState:
    """兼容 T03 数字/具名 signalMap 与具名 data；失败和未知值不产生假车况。"""
    if is_waf_blocked(payload):
        return CarState(waf_blocked=True)
    code = _t03_code(payload)
    if is_rate_limited(payload):
        return CarState(resp_code=1023)
    if code != 0:
        return CarState(resp_code=code)
    data = payload.get("data")
    if not isinstance(data, dict):
        return CarState(resp_code=code)
    source_vin=str(data.get("vin") or "")
    source_key = next((key for key in ("signalMap", "signal")
                       if isinstance(data.get(key), dict) and data[key]), None)
    source = data[source_key] if source_key else data
    if not isinstance(source, dict):
        return CarState(resp_code=code)
    for reported_vin in (data.get("vin"), source.get("vin")):
        if reported_vin and str(reported_vin).strip().upper() != str(vin).strip().upper():
            return CarState(vin=str(reported_vin), source_vin=str(reported_vin), resp_code=code)
    source_vin = str(source.get("vin") or source_vin)
    named = _has_named_car_signals(source)
    raw: dict[str, float] = {}
    for sid in (*SIGNAL_IDS, "3724", "3725", "2190", "2191"):
        # 具名帧里的少量数字键可能只是占位(例如 2188=0)，不能压过 expectedMileage。
        names = _T03_NAMED_SIGNALS.get(sid, ()) if named else (sid,)
        for name in names:
            value = source.get(name)
            if isinstance(value, bool):
                if sid not in _T03_BOOLEAN_SIGNALS:
                    continue
                value = int(value)
            if sid in _T03_BOOLEAN_SIGNALS and isinstance(value, str):
                value = {"true": 1, "false": 0}.get(value.strip().lower(), value)
            number = _num(value)
            if number is not None and math.isfinite(number):
                raw[sid] = number
                break
    # 只含时间/未知键的报文不算有效车况，不能覆盖上一帧。
    if not any(key != "sts" for key in raw):
        return CarState(resp_code=code)
    collected = _t03_timestamp(data.get("collectTimeMs"), source.get("collectTimeMs"),
                              data.get("collectTime"), source.get("collectTime"), source.get("sts"))
    reported = _t03_timestamp(source.get("sts"), collected)
    if reported:
        raw["sts"] = reported
    if source_vin and source_vin.strip().upper()!=str(vin).strip().upper():
        return CarState(vin=source_vin,source_vin=source_vin,resp_code=code)
    parsed = parse_car_state({"code": 0, "data": {"vin": vin, "collectTime": collected,
                                                  "signalMap": raw}})
    # Retain original T03 keys/values before the numeric aliases above are normalized.
    parsed.native_raw = {str(k): v for k, v in source.items() if str(k) in _NATIVE_SIGNALS}
    parsed.raw_layout = ("named_signal" if named else "signal_map") if source_key else ("named_data" if named else "signal_map")
    parsed.source_timestamps = {
        **{f"data.{k}": data[k] for k in ("collectTime", "collectTimeMs", "sts") if k in data},
        **{f"source.{k}": source[k] for k in ("collectTime", "collectTimeMs", "sts") if k in source},
    }
    parsed.source_vin=source_vin or vin
    parsed.seat_folds = {k: source.get(k, data.get(k)) for k in ("isLeftRearSeatFold", "isRightRearSeatFold")}
    parsed.coordinate_system="gcj02"
    return parsed


@dataclass
class Session:
    """一套可用的车端会话材料。

    前 4 项来自两步登录(账号登录 + 车端交换);`hkdf_key_hex` 由
    `derive_hkdf_key()` 从 car_token + sign_param 直接算出。
    """

    hkdf_key_hex: str = ""          # 32 字节签名密钥(hex)
    token: str = ""                 # 账号 token(64 位 hex, 短信登录取到, 约 6 小时)
    refresh_token: str = ""         # 账号 refresh token(64 位 hex, 用于免短信续期)
    phone: str = ""                 # 登录手机号(refresh_account_token 需要 RSA(手机号))
    # ── 车端(第二步交换后得到) ──
    car_token: str = ""             # 车端 JWT(车辆/车控接口的 token 头)
    car_refresh_token: str = ""
    sign_param: dict = field(default_factory=dict)      # {"r2":..,"r3":..}
    encrypt_param: dict = field(default_factory=dict)   # {"r2":..,"r3":..}
    user_id: str = ""
    account_id: str = ""          # 登录响应中的账号 ID;与车端交换回写的 user_id 分开保存
    device_id: str = ""
    account_token_expires_at: int = 0   # 账号 token 的到期时刻(epoch 秒;0=未知)
    operate_pwd: str = ""               # 操作密码(PIN); 敏感指令需要
    # 密码在请求里的编码方式(不同车型/固件可能不同):
    #   plain    原样(默认, 最可能)
    #   md5mid16 MD5 十六进制中段(App 的 getEncryptString)
    #   md5      完整 MD5 十六进制
    #   rsa      RSA-1024 加密 + base64url(与登录参数同款)
    operate_pwd_mode: str = "plain"
    car_vin: str = ""
    car_type: str = ""
    version: str = APP_VERSION
    sub_version: str = APP_SUBVERSION

    def __post_init__(self) -> None:
        # 旧配置只有 user_id;升级时保留它作为原先账号 ID 的兼容回退。
        if not self.account_id and self.user_id:
            self.account_id = self.user_id

    @property
    def hkdf_key(self) -> bytes:
        return bytes.fromhex(self.hkdf_key_hex) if self.hkdf_key_hex else b""

    @property
    def usable(self) -> bool:
        """能否用于签名调用(密钥与车端 token 齐备)。"""
        return bool(self.hkdf_key_hex and self.car_token)

    def seal_key(self) -> str:
        """用已有材料算出签名密钥并写入 hkdf_key_hex(幂等)。"""
        if not self.hkdf_key_hex and self.car_token and self.sign_param:
            self.hkdf_key_hex = derive_hkdf_key(self.car_token, self.sign_param)
        return self.hkdf_key_hex

    def save(self, path: str | Path) -> None:
        Path(path).write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8"
        )

    @classmethod
    def load(cls, path: str | Path) -> "Session":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in known})


def explicit_success(response: Any, codes: tuple[int, ...] = (0, 200)) -> bool:
    """Require an explicit integer business code and a successful HTTP response."""
    if not isinstance(response, dict) or "_raw" in response:
        return False
    code, status = response.get("code"), response.get("_status", 200)
    result, data = response.get("result"), response.get("data")
    return (type(code) is int and code in codes and type(status) is int and 200 <= status < 300
            and response.get("success") is not False and data is not False
            and not (isinstance(data, dict) and data.get("success") is False)
            and result is not False and (type(result) is not int or result in (0, 200)))


def _failed_response(response: Any, message: str) -> dict:
    """Keep explicit upstream errors. Never turn an ambiguous reply into success."""
    if isinstance(response, dict):
        code = response.get("code")
        if type(code) is int and code not in (0, 200):
            return response
        result = response.get("result")
        if type(result) is int and result not in (0, 200):
            return {**response, "code": result}
        if is_rate_limited(response):
            return {"code": 1023, "message": message}
        if is_auth_error(response):
            return {"code": 401, "message": message}
        if type(response.get("_status")) is int:
            return {"code": -1, "_status": response["_status"], "message": message}
    return {"code": -1, "message": message}


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _car_credentials(response: Any) -> dict:
    data = response.get("data") if explicit_success(response) else None
    if not isinstance(data, dict) or not _text(data.get("accessToken")):
        return {}
    params = data.get("signParam")
    if not isinstance(params, dict) or not all(_text(params.get(name)) for name in ("r2", "r3")):
        return {}
    return data


def car_exchange_succeeded(response: Any, session: Session) -> bool:
    """An old, usable session by itself says nothing about the latest exchange."""
    data = _car_credentials(response)
    return bool(data and session.usable and data["accessToken"] == session.car_token
                and data["signParam"] == session.sign_param)


def account_refresh_succeeded(response: Any, session: Session) -> bool:
    data = response.get("data") if explicit_success(response) else None
    return isinstance(data, dict) and _text(data.get("token")) and data["token"] == session.token


def _pin_reply(response: Any) -> dict:
    fields = response if isinstance(response, dict) else {}
    data, result = fields.get("data"), fields.get("result", 0)
    denied = (data is False or fields.get("verified") is False
              or isinstance(data, dict) and any(data.get(name) is False
                                               for name in ("verified", "success", "result")))
    if not denied and explicit_success(fields, (0,)) and type(result) is int and result in (0, 200):
        return response
    failed = _failed_response(response, "操作密码校验未明确成功")
    if denied and failed.get("code") == -1:
        return {**failed, "data": False}
    return failed


# ── 客户端 ──────────────────────────────────────────────────────────
# ── HTTP 拨号策略: IPv4 优先 + 短连接超时(只重写 connect, 其余交给 http.client) ──
import http.client   # noqa: E402  (放在这里是为了 keep 文件上方"纯协议/纯函数"的整洁)
import socket        # noqa: E402

CONNECT_TIMEOUT = 5          # 仅"建连"用; 读响应仍用调用方给的 timeout(默认 20s)


class _IPv4FirstMixin:
    """共用的拨号逻辑: 按"IPv4 优先"的顺序逐个建连, 建连超时用 CONNECT_TIMEOUT。

    为什么不用 `socket.create_connection`: 它按 getaddrinfo **原顺序**逐个试, 且每个都用同一个
    （较长的)超时 —— 遇到黑洞地址族就是成倍的等待(见 order_addresses_by_family 的说明)。
    """

    def _open_socket(self):
        import socket

        infos = []
        try:
            infos = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        except OSError as err:
            raise OSError(f"DNS 解析失败: {err}") from err
        last_err = None
        for fam, stype, proto, _canon, sockaddr in order_addresses_by_family(infos):
            sock = None
            try:
                sock = socket.socket(fam, stype, proto)
                sock.settimeout(CONNECT_TIMEOUT)      # 只约束"建连"这一步
                sock.connect(sockaddr)
                return sock
            except OSError as err:
                last_err = err
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        raise last_err or OSError("没有可用地址")

    def connect(self):
        """建连成功后, 把 socket 超时换回调用方的值(读响应可能比建连慢)。"""
        import socket

        sock = self._open_socket()
        self.sock = sock
        if getattr(self, "_tunnel_host", None):
            self._tunnel()                                  # type: ignore[attr-defined]
        if self.timeout is not None and self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
            sock.settimeout(self.timeout)


class _IPv4FirstHTTPSConnection(_IPv4FirstMixin, http.client.HTTPSConnection):
    """HTTPS 版: 建连(TCP)走上面的策略, TLS 包装仍用 http.client 自己的实现。"""

    def connect(self):
        import socket

        sock = self._open_socket()
        if getattr(self, "_tunnel_host", None):
            self.sock = sock
            self._tunnel()
            sock = self.sock
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        if self.timeout is not None and self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
            self.sock.settimeout(self.timeout)


class _IPv4FirstHTTPConnection(_IPv4FirstMixin, http.client.HTTPConnection):
    """HTTP 版(仅用于排查/兼容: 我们访问的都是 https)。"""


def _build_opener(ctx):
    """构造一个"IPv4 优先"的 urllib opener(每次调用重建, 无全局状态)。"""
    import urllib.request

    class _HTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(_IPv4FirstHTTPConnection, req)

    class _HTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(_IPv4FirstHTTPSConnection, req, context=ctx)

    return urllib.request.build_opener(_HTTPHandler(), _HTTPSHandler())


def parse_car_picture_url(response: Any) -> str:
    """从车辆外观图接口响应中提取整车图片地址。"""
    if not isinstance(response, dict):
        return ""
    payloads = (response.get("data"), response)
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        for key in ("shareBindUrl", "url", "imageUrl", "picUrl", "carPic"):
            value = payload.get(key)
            if not isinstance(value, str):
                continue
            url = value.strip()
            if url.lower().startswith("http://"):
                url = "https://" + url[7:]
            if url.lower().startswith("https://"):
                return url
    return ""


class LeapmotorClient:
    """零跑汽车客户端(仅标准库 + cryptography 做 RSA)。"""

    def __init__(self, session: Session | None = None, timeout: int = 20):
        self.session = session or Session()
        self.timeout = timeout
        if not self.session.device_id:
            self.session.device_id = new_device_id()
        # 最近一次素材包响应的元数据(诊断用: 有车主反馈过"file is not a zip", 光看异常
        # 分不出是风控页 / 网关错误页 / 还是真的换了格式)。只放"形状", 不含 query(里面有
        # vin 与 key)与响应体。
        self.last_asset_meta: dict = {}
        self._legacy_routes: dict[str, tuple[float, str]] = {}
        self._t03_state_paths: dict[str, tuple[str, bool, float]] = {}
        self._t03_primary_ok: set[str] = set()
        self._t03_probe_after: dict[str, float] = {}
        self.last_state_meta: dict[str, Any] = {}

    # ---- HTTP 底层 ----
    def _http(self, method: str, url: str, headers: dict[str, str],
              body: Any = None, form: bool = False) -> dict:
        import ssl
        import urllib.error
        import urllib.request

        data = None
        hdrs = dict(headers)
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        elif body is not None:
            if form:
                data = urlencode(body).encode("utf-8")
                hdrs["Content-Type"] = "application/x-www-form-urlencoded"
            else:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json;charset=UTF-8")

        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        ctx = ssl.create_default_context()
        opener = _build_opener(ctx)          # IPv4 优先(见文件上方的拨号策略说明)
        error_status = None
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            error_status = e.code
            raw = e.read().decode("utf-8", "replace")
            log.warning("HTTP %s %s", e.code, url.partition("?")[0])
        except Exception as e:  # 网络层异常也给调用方一个可判断的结构
            log.warning("请求失败 %s: %s", url.partition("?")[0], type(e).__name__)
            return {"code": -1, "message": f"网络错误: {type(e).__name__}", "data": None}

        try:
            result = json.loads(raw)
        except json.JSONDecodeError:
            result = {"_raw": raw}
        if error_status is not None:
            # Keep the HTTP failure for consumers that require affirmative acceptance.
            return {**(result if isinstance(result, dict) else {}), "_status": error_status}
        return result

    # ---- 请求头 + 签名 ----
    def _signed_headers(self) -> dict[str, str]:
        """构造参与签名的 7 个头(其余头不参与)。"""
        s = self.session
        return {
            "acceptLanguage": DEFAULT_LANGUAGE,
            "channel": APP_CHANNEL,
            "deviceType": APP_DEVICE_TYPE,
            "source": APP_SOURCE,
            "timestamp": str(int(time.time() * 1000)),
            "version": s.version or APP_VERSION,
            "deviceId": s.device_id,
        }

    def _extra_headers(self) -> dict[str, str]:
        """发送但不参与签名的头。"""
        s = self.session
        h = {
            "x-region": DEFAULT_REGION,
            "x-subversion": s.sub_version or APP_SUBVERSION,
            "x-api-signature-version": X_API_SIGNATURE_VERSION,
        }
        if s.car_token:
            h["token"] = s.car_token
        if s.user_id:
            h["userId"] = str(s.user_id)
        if s.car_vin:
            h["carvin"] = s.car_vin
        if s.car_type:
            h["cartype"] = s.car_type
        return h

    def sign(self, payload: dict[str, Any], *, signed_headers: dict | None = None) -> str:
        """对「业务参数 ∪ 签名头」求 HMAC-SHA256。"""
        merged = dict(payload)
        merged.update(self._signed_headers() if signed_headers is None else signed_headers)
        return hmac.new(
            self.session.hkdf_key, sort_and_concat(merged).encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def build_headers(self, payload: dict[str, Any] | None = None, *,
                      account_scope: bool = False) -> dict[str, str]:
        payload = dict(payload or {})
        headers = self._signed_headers()
        sig = self.sign(payload, signed_headers=headers)
        headers.update(self._extra_headers())
        if account_scope and self.session.account_id:
            headers["userId"] = str(self.session.account_id)
        headers["sign"] = sig
        headers["digest"] = sig
        return headers

    def _require_session(self) -> None:
        if not self.session.hkdf_key_hex:
            raise RuntimeError("缺少签名密钥: 先调用 car_login() 或 session.seal_key()")

    # ---- 车控服务(appgateway /carownerservice/) ----
    def car_call(self, path: str, params: dict[str, Any] | None = None,
                 method: str = "GET", form: bool = False) -> dict:
        """调用车控接口。params 为查询串(GET)或表单字段(POST), **均参与签名**。"""
        self._require_session()
        params = dict(params or {})
        url = f"{BASE_URL}{API_PREFIX}{path.lstrip('/')}"
        headers = self.build_headers(params)
        if method == "GET":
            if params:
                url += ("&" if "?" in url else "?") + urlencode(params)
            return self._http("GET", url, headers)
        return self._http(method, url, headers, params, form=form)

    def fetch_asset_zip(self, vin: str, key: str, timeout: int = 180,
                        max_bytes: int = 0) -> bytes:
        """下载车型素材包(`carpicture/key/package`), 返回 zip 原始字节。

        只读 GET, 一次调用 = 一个请求(素材包 2~11 MB, 所以超时单独给); 3D 车模的
        "查看器包"与"本车模型包"都从这里取, 每个车只下一次(见 car3d.py)。
        完整下载最多 32 MiB。`max_bytes` 在此范围内时只读指定长度的前缀，供探针使用。

        不是 zip 时**不在这里抛** —— 返回原样并把响应形状记进 `self.last_asset_meta`
        (状态码/内容类型/字节数/头部片段)。实测有车主反馈 "file is not a zip": 云端有时
        会用一个 200 的 JSON/HTML 代替素材包(未开通 / 风控 / 网关拦截), 只留这些特征
        才能远程定位到底是哪种。
        """
        import ssl
        import urllib.request

        self._require_session()
        params = {"vin": vin, "key": key}
        url = f"{BASE_URL}{API_PREFIX}v3/api/carpicture/key/package?" + urlencode(params)
        req = urllib.request.Request(url, headers=self.build_headers(params), method="GET")
        ctx = ssl.create_default_context()
        self.last_asset_meta = {}
        with _build_opener(ctx).open(req, timeout=timeout) as resp:
            blob = read_asset(resp, max_bytes)
            self.last_asset_meta = _asset_meta(resp, blob)
            ctype = str(self.last_asset_meta.get("content_type") or "")
        if not blob.startswith(b"PK"):
            log.warning("素材包响应不是 zip: %d 字节, Content-Type=%r, 头部=%r",
                        len(blob), ctype, self.last_asset_meta.get("head") or "")
        return blob

    # ---- 全局服务(app-gw-global-master /app/app-global-service/) ----
    def global_call(self, path: str, params: dict[str, Any] | None = None) -> dict:
        self._require_session()
        params = dict(params or {})
        url = f"{GLOBAL_BASE}{GLOBAL_PREFIX}{path.lstrip('/')}"
        if params:
            url += ("&" if "?" in url else "?") + urlencode(params)
        return self._http("GET", url, self.build_headers(params, account_scope=True))

    # ---- 账号 / 登录 ----
    def _account_headers(self) -> dict[str, str]:
        h = dict(_ACCOUNT_HEADERS)
        h["APPImei"] = self.session.device_id
        return h

    def request_sms_code(self, phone: str) -> dict:
        """发送短信验证码。

        实测:`GET /app-user/applogin/compliance/sendmessagecode?phoneNo=<RSA>`
        - 手机号必须 RSA 加密(base64url 去 padding), 否则报 1019
        - `smDeviceId`(数美反欺诈设备指纹)**可以省略** —— 省略时服务端直接放行
        - 同一号码 60s 内重复请求报错码 36(发送频繁)
        """
        url = f"{ACCOUNT_BASE}/{EP_SMS_CODE}?phoneNo={rsa_encrypt_b64url(phone)}"
        return self._http("GET", url, self._account_headers())

    def login(self, phone: str, sms_code: str) -> dict:
        """手机号 + 验证码登录 → 账号 token。

        实测(真实账号端到端跑通,抓包逐字段核对):

            POST /app-user/applogin/check_login_with_phone
                 ?phoneNoCiphertext=<RSA(手机号)>&smsCode=<明文验证码>
                 &os=android&pageUrl=精选&deviceID=<32位hex>

        三个容易写错的点(都踩过,报 `1019 参数不能为空`):
          1. 参数在 **query string** 里,不是表单体(请求体为空)
          2. 字段名是 `phoneNoCiphertext`(不是 `phoneNo`)、`smsCode`
          3. **验证码是明文** —— 只有手机号要 RSA 加密

        成功响应里 token 藏在 **`data.appLoginVO`**:
            {"code":200,"data":{"appLoginVO":{"token":"32位hex","refreshToken":"…",
              "tokenExpired":"21599","accountId":"…","nickname":"LP_xxx"}}}
        注意 `tokenExpired` 约 21600 秒(6 小时),与车端 token 的 2 小时不同。

        风控:同一环境短时间多次失败会返回
        `1023 您的账号环境疑似高风险，请10分钟后再尝试`。
        **该状态下的重试会延长冷却时间** —— 必须静默等待, 不要轮询重试
        (这个坑我们踩过:90s 轮询把 10 分钟冷却拖成了数小时)。
        """
        url = f"{ACCOUNT_BASE}/{EP_LOGIN}"
        query = urlencode({
            "phoneNoCiphertext": rsa_encrypt_b64url(phone),
            "smsCode": sms_code,                 # 明文, 不加密
            "os": "android",
            "pageUrl": "精选",
            "deviceID": self.session.device_id,
        })
        resp = self._http("POST", f"{url}?{query}", self._account_headers(), b"", form=False)

        if not explicit_success(resp, (200,)):
            return _failed_response(resp, "账号登录未成功")
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        vo: dict = {}
        for key in ("appLoginVO", "appOneLoginVO", "appOtherLoginVO"):
            if isinstance(data.get(key), dict):
                vo = data[key]
                break
        if not vo:
            vo = data if (data.get("token") or data.get("accessToken")) else {}
        if not vo and isinstance(resp.get("appLoginVO"), dict):
            vo = resp["appLoginVO"]

        token = vo.get("token") or vo.get("accessToken")
        uid = vo.get("accountId") or vo.get("userId") or vo.get("id")
        if (not _text(token) or not (_text(uid) or type(uid) is int)
                or vo.get("success") is False):
            return _failed_response(resp, "账号登录响应不完整")
        # 账号 token 约 6 小时(响应里的 tokenExpired 是剩余秒数, 实测 21599)
        try:
            ttl = int(float(vo.get("tokenExpired") or vo.get("expiresIn") or 0))
        except (TypeError, ValueError, OverflowError):
            ttl = 0
        s = self.session
        s.phone = phone
        s.token = token
        s.account_token_expires_at = int(time.time()) + ttl if ttl > 0 else 0
        s.refresh_token = vo["refreshToken"] if _text(vo.get("refreshToken")) else ""
        s.account_id = s.user_id = str(uid)
        return resp

    def refresh_account_token(self, phone: str | None = None) -> dict:
        """**账号 token 续期(免短信)** —— 实测拿到 `code=200`,token 延 6 小时。

        形状来源:抓取 App 自己发出的请求(叠加反汇编
        `com.leapmotor.network.TokenRefreshManager.getTokenRefreshCall()` +
        `BaseApi.getNewToken` + `HeadersInterceptor`),signStr 与抓包**逐字节一致**:

            GET https://appuser.leapmotor.cn/app-user/appuseroperate/getnewtoken
                ?timespan=<毫秒>&nonce=<5~8位随机>&deviceID=<登录时用的 deviceId>
                &accountId=<accountId>&accountNumber=<RSAurl(手机号)>
                &signStr=<MD5(按 key 排序拼接各 value)[8:24]>
            XFX-CDN-CROSS-REFRESH-NODE: <refreshToken>    ← 唯一必需的凭据头

        要点(全部实测, 见 docs/PROTOCOL.md §3):
          * refreshToken 走**请求头** `XFX-CDN-CROSS-REFRESH-NODE`,不是 query/body;
            缺这个头时服务端直接 500(之前所有"签名参数生成异常"的尝试都源于此)
          * 签名串 = {accountId, accountNumber, deviceID, nonce, refreshtoken, timespan}
            六个值按 key 字典序拼接,取 MD5 十六进制第 8~24 位(App 的
            `MD5Util.getEncryptString`);`refreshtoken` **只参与签名、不作为参数发送**
          * `deviceID` 必须与**登录时**一致(服务端把 refreshToken 绑在登录设备上):
            换成别的设备 id 返回 `code=45 refreshtoken失效`
          * 实测 `XFX-CDN-CROSS-NODE`(账号 token 头)服务端**不校验**:换成无效值、
            甚至删掉,都照样 200 → **账号 token 已过期也能救回来**
          * 响应 `{"code":200,"data":{"token":<新token>,"refreshToken":<原值>,
            "tokenExpired":"21600",...}}` —— refreshToken **不轮换**,只要它自身没过期
            就能无限续期(6 小时 → 长期免登录)

        成功时把新 token 写回 `session.token` 并刷新 `account_token_expires_at`。
        """
        s = self.session
        if not s.refresh_token:
            raise RuntimeError("缺少 refresh_token: 先 login() 或以会话材料载入")
        ph = phone or s.phone
        account_id = s.account_id or s.user_id
        if not account_id or not ph:
            raise RuntimeError("缺少 accountId / 手机号, 无法构造账号刷新请求")
        params = {
            "timespan": str(int(time.time() * 1000)),
            "nonce": str(random.randint(10000, 10000000)),
            "deviceID": s.device_id or new_device_id(),
            "refreshtoken": s.refresh_token,     # 只进签名串, 不进 query
            "accountId": account_id,
            "accountNumber": rsa_encrypt_b64url(ph),
        }
        params["signStr"] = md5_mid16("".join(v for _, v in sorted(params.items())))
        params.pop("refreshtoken")
        headers = self._account_headers()
        headers.pop("Content-Type", None)        # GET 不带 body
        headers.update({
            "XFX-CDN-CROSS-REFRESH-NODE": s.refresh_token,
            "XFX-CDN-VRS": "v4",
            "C-VERSIONS": "APP",
        })
        if s.token:
            headers["XFX-CDN-CROSS-NODE"] = s.token   # 服务端不校验, 仅为与 App 一致
        url = f"{ACCOUNT_BASE}/{EP_ACCOUNT_REFRESH}?{urlencode(params)}"
        resp = self._http("GET", url, headers)
        data = resp.get("data") if explicit_success(resp) else None
        if not isinstance(data, dict) or not _text(data.get("token")):
            return _failed_response(resp, "账号刷新未成功")
        try:
            ttl = int(float(data.get("tokenExpired") or 0))
        except (TypeError, ValueError, OverflowError):
            ttl = 0
        s.token = data["token"]
        if data.get("accountId") not in (None, ""):
            s.account_id = str(data["accountId"])
        if _text(data.get("refreshToken")):
            s.refresh_token = data["refreshToken"]
        if ttl > 0:
            s.account_token_expires_at = int(time.time()) + ttl
        log.info("账号 token 刷新成功(免短信), %s 秒后过期", ttl or "?")
        return resp

    def _exchange_once(self, body: dict, *, with_sign: bool = True, upper: bool = True,
                       path: str = EP_CAR_LOGIN, host: str = GLOBAL_BASE) -> dict:
        """按指定变体发一次交换请求(见 car_login 的说明)。

        `path`/`host` 可换 —— 刷新接口(`/base/base-user/token/v1/refresh`)与交换
        同族、同签名方式, 只是路径不同。
        """
        url = f"{host.rstrip('/')}/{path.lstrip('/')}"
        ts = str(int(time.time() * 1000))
        # 与抓包逐字段一致:6 个基础头 + nonce;不送 deviceId/cartype/carvin/token
        core = {
            "acceptLanguage": DEFAULT_LANGUAGE,
            "channel": APP_CHANNEL,
            "deviceType": APP_DEVICE_TYPE,
            "source": APP_SOURCE,
            "timestamp": ts,
            "version": self.session.version or APP_VERSION,
            "nonce": str(random.randint(1000000, 9999999)),
        }
        headers = dict(core)
        headers.update({
            "x-region": DEFAULT_REGION,
            "x-subversion": self.session.sub_version or APP_SUBVERSION,
            "x-api-signature-version": X_API_SIGNATURE_VERSION,
            "Content-Type": "application/json; charset=utf-8",
        })
        if with_sign:
            # ★ 关键: 这个端点用 **SHA256**,不是 HMAC, 且**请求体字段参与签名**
            #   (离线穷举反推出来的, 见 docs/PROTOCOL.md §3)
            merged = {**core, **body}
            digest = hashlib.sha256(sort_and_concat(merged).encode("utf-8")).hexdigest()
            headers["sign"] = digest.upper() if upper else digest
            headers["digest"] = headers["sign"]
        return self._http("POST", url, headers, body, form=False)

    def _accept_car_exchange(self, response: Any) -> dict:
        """Validate and derive from this reply before updating any live session field."""
        data = _car_credentials(response)
        if not data:
            return _failed_response(response, "车端会话响应不完整")
        token, params = data["accessToken"], dict(data["signParam"])
        try:
            new_key = derive_hkdf_key(token, params)
        except (TypeError, KeyError, ValueError):
            return _failed_response(response, "车端会话参数无效")
        if not isinstance(new_key, str) or len(new_key) != 64:
            return _failed_response(response, "车端会话参数不完整")
        session = self.session
        refresh = data.get("refreshToken")
        encrypt = data.get("encryptParam")
        uid = data.get("accountId")
        # Keep the shared session object. Do not mix fields from separate exchanges.
        vars(session).update(
            car_token=token, sign_param=params, hkdf_key_hex=new_key,
            car_refresh_token=refresh if _text(refresh) else session.car_refresh_token,
            encrypt_param=dict(encrypt) if isinstance(encrypt, dict) else {},
            user_id=str(uid) if _text(uid) or type(uid) is int else session.user_id,
        )
        return response

    def car_login(self, tries: int = 4) -> dict:
        """**车端登录**: 用账号 token 换取车端 JWT 与签名密钥材料。

        请求形状来自运行时抓包,且签名算法是**离线穷举反推**出来的:

            POST https://app-gw-global-master.leapmotor.com/base/base-user/account/v1/login
            Content-Type: application/json; charset=utf-8
            body: {"identifier":"<accountId>", "security":"<账号token>", "identifierType":"1"}

            sign = SHA256( 排序拼接( 6个基础头 + nonce + **body 的 3 个字段** ) )

        实证过程(见 docs/PROTOCOL.md §3):
          * 抓包里这个端点的 sign 是 **SHA256**,不是 HMAC —— 因为交换发生在拿到
            签名密钥之前, 走的是"无需登录"分支(附录 A.4)
          * body 的 identifier / security / identifierType **参与签名**
          * 用**已过期**的账号 token 验证修复后, 错误从 `302002002 签名信息校验失败`
            变成 `302010202 第三方TOKEN失效` —— 即签名这关已过, 只剩 token 有效期

        成功响应:
            {"code":0,"message":"SUCCESS","data":{
               "accountId":…, "accessToken":"eyJ…",   # 车端 JWT
               "refreshToken":"eyJ…", "tokenExpireTime":7200,
               "signParam":{"r2":"…","r3":"…"}, "encryptParam":{"r2":"…","r3":"…"}}}

        本方法会自动调用 `derive_hkdf_key()` 把签名密钥算好 —— 之后即可直接调车控接口。

        :param tries: 签名变体最多试几次(大小写/带不带签名);正常情况第 1 次就成。
        """
        s = self.session
        account_id = s.account_id or s.user_id
        if not s.token or not account_id:
            raise RuntimeError("需要先完成账号登录(缺少 token 或 userId)")
        body = {
            "identifier": str(account_id),
            "security": s.token,
            "identifierType": "1",
        }
        variants = [(True, True), (True, False), (False, False)][:max(1, tries)]
        last: dict = {}
        for with_sign, upper in variants:
            resp = self._exchange_once(body, with_sign=with_sign, upper=upper)
            last = self._accept_car_exchange(resp)
            if last["code"] not in SIGNATURE_ERROR_CODES or "_status" in last:
                break
        return last

    def refresh_car_token(self) -> dict:
        """**车端 token 刷新**: 用 refreshToken 换新的 accessToken/refreshToken。

        形状来自对官方 App 的反汇编(详见 docs/PROTOCOL.md §3):
        类 `com.dahua.leapmotor.lpcar_login.OooO00o` 的字节码等价于

            body = hashMapOf("refreshToken" to LoginInfoManager.getRefreshToken())
            url  = URLFactory.createURLData(ServerConfig.GLOBAL_SERVER_URL,
                                            "/base/base-user", "/token/v1/refresh")
            HttpRequestUtil.postJson(url, RequestLabel.REFRESH, body, callback)

        即:

            POST https://app-gw-global-master.leapmotor.com/base/base-user/token/v1/refresh
            Content-Type: application/json; charset=utf-8
            body: {"refreshToken": "<交换响应里的 refreshToken(JWT)>"}

            sign = SHA256( 排序拼接( 6个基础头 + nonce + body 字段 ) ).upper()

        与车端登录交换(`car_login`)共用同一条 `HttpRequestUtil.postJson` 通道与同一套
        签名规则(`_exchange_once`),只是 `RequestLabel` 从 LOGIN 换成 REFRESH。
        **不要**额外发 `token` 头 —— 实测带上它会变成签名校验失败(302002002)。

        实测: 手里会话的账号 token 05:41 过期、车端 accessToken 07:06 过期,
        之后该端点对正确形状返回 `302010219 登陆过期`(字段名认得出、会话已死);
        `{"refreshToken": <32位hex 账号refresh>}` 则返回 `TOKEN令牌刷新异常` ——
        即 body 里 `refreshToken` 字段是被服务端识别的,形状无误。**成功响应尚未实测到**。

        成功时(契约同交换:`data.accessToken` / `data.refreshToken` /
        `signParam` / `encryptParam`)本方法会把新 token 写回 `session` 并重算签名密钥;
        与 App 行为一致 —— App 每次刷新成功后也会保存新的 token 到 MMKV
        (`保存新的Token:` / `login_info_token` / `login_info_refresh_token`)。
        """
        s = self.session
        if not s.car_refresh_token:
            raise RuntimeError("缺少 car_refresh_token: 先 car_login() 或从会话材料载入")
        body = {"refreshToken": s.car_refresh_token}
        resp = self._exchange_once(body, with_sign=True, upper=True,
                                   path=EP_CAR_REFRESH, host=GLOBAL_BASE)
        return self._accept_car_exchange(resp)

    # ---- 车辆 ----
    def get_vehicle_list(self) -> list[Vehicle]:
        """车辆列表(GET 全局服务 /v1/vehicle/list)。

        实测:返回 data.sharedcars[] / bindcars[]。
        共享车(子账号被授权的车)在 sharedcars 里, 其 rightList 字段是
        **该账号在此车上被授权的 cmdId 清单** —— 判断某条指令能否下发就看它。
        """
        resp = self.global_call(EP_VEHICLE_LIST)
        if is_waf_blocked(resp):
            raise WAFBlockedError("waf_blocked")
        items = _extract_vehicles(resp)
        if items:
            s = self.session
            # 只有一辆车时自动作为默认车辆, 后续车控头 carvin 即带上
            if not s.car_vin and len(items) == 1:
                s.car_vin = items[0].vin
                if items[0].car_type:
                    s.car_type = items[0].car_type
        return items

    def get_car_config(self, vin: str = "") -> dict:
        """车辆配置/能力(GET /v3/api/vehicleinfo/commonConfig?vin=...)。

        实测:返回 data.config —— 含充电日程(percent/cycles/endTime)等配置项。
        """
        vin = vin or self.session.car_vin
        old = self.session.car_vin
        self.session.car_vin = vin
        try:
            return self.car_call(EP_VEHICLE_CONFIG, {"vin": vin})
        finally:
            self.session.car_vin = old

    def remote_control(self, vin: str, cmd_id: int | str,
                       state: dict[str, Any] | None = None,
                       extra: dict[str, Any] | None = None, *, before_send=None) -> dict:
        """远程控制指令下发(POST form /v3/api/appremotectl)。

        表单必填: cmdid / state / carvin / nonce(缺任一回 `Required String parameter 'x'`)
        有操作密码时: 先 oprpwd 校验(verifyoperatepwdnew), 再带上 oppwd 下发。

        ★ `state` 是"指令内容"对象, 内容随指令而异, 而且**值都是字符串枚举** ★
        实测教训: 曾经用 `{"operate":1}` 下发车门 —— 服务端**受理**(code 0)但**车不会动**,
        因为车端不认这个结构。正确形态(见 CMD_* 辅助方法与 docs/PROTOCOL.md §6.2):

            车门 110     {"value":"lock"} / {"value":"unlock"}
            寻车 120     {"value":"true"}
            后备箱 130   {"value":"true"|"false"}
            车窗 230     位置按车型确定，见 window_levels()
            遮阳帘 240   {"value":"10"|"0"}
            电池预热 160 {"value":"ptcon"|"ptcoff"}
            充电开关 193 {"value":"start"|"stop"}
            空调 170     {"circle":"out","mode":"wind","operate":"manual|auto",
                          "position":"all","temperature":"26","windlevel":3,"wshld":"0"}
                         关: operate="off" (★不是 "close" —— 实测车端不执行, 见 ac_off)

        :param state: 指令内容(JSON 对象); 用下面的 lock()/unlock() 等封装更省事
        :param extra: 额外表单字段(排查用)
        """
        booking = before_send is not None and cmd_id in (360, 361)
        base = self._legacy_vehicle_base(vin) if booking else ""
        if self.session.operate_pwd:
            # 先校验密码; 不通过就直接返回(不再下发, 省得又记一次错误)
            v = _pin_reply(self.verify_operate_pwd(vin or self.session.car_vin))
            if before_send is not None:
                before_send(dict(v))
            if v["code"] != 0:
                return v
        elif before_send is not None:
            raise ValueError("PIN required")
        body: dict[str, Any] = {
            "cmdid": str(cmd_id),
            "state": json.dumps(state or {}, ensure_ascii=False, separators=(",", ":")),
            "carvin": vin or self.session.car_vin,
            "nonce": str(random.randint(1000000, 9999999)),
        }
        if self.session.operate_pwd:
            body["oppwd"] = self._encrypted_pwd()
        body.update(extra or {})
        old = self.session.car_vin
        if vin:
            self.session.car_vin = vin
        try:
            if booking:
                fields = self._legacy_params(body)
                return self._legacy_response(self._http(
                    "POST", f"{base}{API_PREFIX}{EP_REMOTE_CTL}", self.build_headers(fields), fields, form=True))
            return self.car_call(EP_REMOTE_CTL, body, method="POST", form=True)
        finally:
            self.session.car_vin = old

    def _encrypted_pwd(self) -> str:
        """按当前模式把操作密码编码成请求值。aes_jwt 用车辆 token 派生密钥。"""
        s = self.session
        tok = (s.car_token or s.token) if s.operate_pwd_mode == "aes_jwt" else s.token
        return encode_operate_pwd(s.operate_pwd, s.operate_pwd_mode, tok)

    def verify_operate_pwd(self, vin: str = "") -> dict:
        """校验操作密码(车控前的第一步, 与 App 一致)。

        实测: 缺参数报 `Required String parameter 'vin'/'oprpwd' is not present`,
        所以字段是 **vin + oprpwd**; 密码值必须是加密后的(base64)。
        """
        vin = vin or self.session.car_vin
        return _pin_reply(self.car_call(EP_VERIFY_OPER_PWD,
                                        {"vin": vin, "oprpwd": self._encrypted_pwd()},
                                        method="POST", form=True))

    def query_command(self, msg_id: str, vin: str = "") -> dict:
        """指令结果查询(GET /v3/api/appremotectl/query?msgID=...)。

        实测:缺少 msgID 会报 `Required String parameter 'msgID' is not present`。
        """
        old = self.session.car_vin
        if vin:
            self.session.car_vin = vin
        try:
            return self.car_call(EP_REMOTE_CTL_QUERY, {"msgID": str(msg_id)})
        finally:
            self.session.car_vin = old

    def wait_command(self, msg_id: str, vin: str = "", timeout: float = 25.0,
                     interval: float = 1.5) -> dict:
        """轮询指令结果直到有明确结论或超时。"""
        deadline = time.time() + timeout
        last: dict = {}
        while time.time() < deadline:
            last = self.query_command(msg_id, vin=vin)
            data = last.get("data") if isinstance(last.get("data"), dict) else {}
            status = str(data.get("status", data.get("result", ""))).lower()
            if status in ("1", "2", "success", "fail", "failed", "true", "false"):
                return last
            time.sleep(interval)
        return last

    # ---- 常用指令封装(state 内容全部来自 EU SDK 的实测映射 + CN App bean) ----
    def lock(self, vin: str = "") -> dict:
        """锁车(cmdId 110, state={"value":"lock"})。"""
        return self.remote_control(vin, CMD_DOOR, {"value": "lock"})

    def unlock(self, vin: str = "") -> dict:
        """解锁(cmdId 110, state={"value":"unlock"})。"""
        return self.remote_control(vin, CMD_DOOR, {"value": "unlock"})

    def find_car(self, vin: str = "") -> dict:
        return self.remote_control(vin, CMD_FIND, {"value": "true"})

    def trunk(self, vin: str = "", on: bool = True) -> dict:
        """后备箱开关(on=True 开 / False 关)。车端状态信号 `1281`(0=关, 1=开)。"""
        return self.remote_control(vin, CMD_TRUNK, {"value": "true" if on else "false"})

    def open_trunk(self, vin: str = "") -> dict:
        return self.trunk(vin, on=True)

    def close_trunk(self, vin: str = "") -> dict:
        return self.trunk(vin, on=False)

    # 车窗档位 → 指令值。**刻度是 0~10, 不是 0~100**:
    #   * EU 版开源项目在 B10 上的实测结论(他们文档里的 v1.11.x 记录):
    #     "only 0 / 2 / 5 / 10 move the car = closed / ~20% (vent) / ~50% / fully open",
    #     其余取值(1,3,4,6..9, 以及 25/50/100) 云端回"请求成功"但车端不动。
    #   * 我们自己在 C10 上复核过其中两点: `100` 与 `1` 发了车不动, `2`/`0` 确实动
    #     —— 与 0~10 刻度一致、与 0~100 刻度矛盾。
    #   * S01 的位置刻度方向相反，与 LeapMore 的 closed / vent 保持一致。
    WINDOW_LEVELS: dict[str, str] = {"close": "0", "vent": "2", "half": "5", "open": "10"}
    S01_WINDOW_LEVELS: dict[str, str] = {"close": "10", "vent": "8", "half": "5", "open": "0"}

    def window_levels(self, vin: str = "") -> dict[str, str]:
        """按当前会话绑定的车型选择车窗位置，避免影响其它车辆。"""
        if self._is_s01(vin or self.session.car_vin):
            return self.S01_WINDOW_LEVELS
        return self.WINDOW_LEVELS

    def windows_open(self, vin: str = "", value: str = "") -> dict:
        """默认全开；显式传入的协议位置值保持原样。"""
        v = value or self.window_levels(vin)["open"]
        return self.remote_control(vin, CMD_WINDOW, {"value": str(v)})

    def windows_vent(self, vin: str = "") -> dict:
        """微开(≈20%)。"""
        return self.windows_open(vin, value=self.window_levels(vin)["vent"])

    def windows_half(self, vin: str = "") -> dict:
        """半开(≈50%)。"""
        return self.windows_open(vin, value=self.window_levels(vin)["half"])

    def windows_close(self, vin: str = "") -> dict:
        """全关。"""
        return self.windows_open(vin, value=self.window_levels(vin)["close"])

    def sunshade(self, vin: str = "", on: bool = True) -> dict:
        """遮阳帘开关(on=True 开 / False 关)。状态信号 `1724`(0=全关, 100=全开)。"""
        return self.remote_control(vin, CMD_SUNSHADE, {"value": "10" if on else "0"})

    def sunshade_open(self, vin: str = "") -> dict:
        return self.sunshade(vin, on=True)

    def sunshade_close(self, vin: str = "") -> dict:
        return self.sunshade(vin, on=False)

    def preheat_on(self, vin: str = "") -> dict:
        return self.remote_control(vin, CMD_PREHEAT, {"value": "ptcon"})

    def preheat_off(self, vin: str = "") -> dict:
        return self.remote_control(vin, CMD_PREHEAT, {"value": "ptcoff"})

    def ac_on(self, vin: str = "", temperature: float = 24.0,
              mode: str = "wind", operate: str = "manual",
              windlevel: int = 3, circle: str = "out") -> dict:
        """开空调(cmdId 170)。temperature 16~32, windlevel 1~7。"""
        content = {
            "circle": circle,               # in / out
            "mode": mode,                   # cold / hot / wind
            "operate": operate,             # manual / auto (关空调见 ac_off: 用 "off")
            "position": "all",
            "temperature": str(int(round(temperature))),
            "windlevel": int(windlevel),
            "wshld": "0",
        }
        return self.remote_control(vin, CMD_AC, content)

    def ac_off(self, vin: str = "", temperature: float = 26.0,
               windlevel: int = 4, mode: str = "nohotcold",
               circle: str = "out") -> dict:
        """关空调(cmdId 170)。

        ★★ 值必须是 `operate:"off"` —— **不是 `"close"`** ★★
        真车对比(读车端信号 1938):
          `{"operate":"close"}`         → 云端 code=0「请求成功」, 但车端**毫无反应**
          `{"operate":"off", 完整字段}` → 18 秒内 1938 由 1 变 0, 空调确实关闭 ✓
        报文形状照抄 App 的 `AirController.OooO00o(false)`: operate=off 加上
        温度/风量/模式/circle, 再显式 setPosition("all") / setWshld("1")。
        (`"close"` 在 CN 版 App 里**一次都没被调用过**, 属于早期从 EU 文档抄错的取值。)
        """
        content = {
            "circle": circle,
            "mode": mode,
            "operate": "off",
            "position": "all",
            "temperature": str(int(round(temperature))),
            "windlevel": int(windlevel),
            "wshld": "1",
        }
        return self.remote_control(vin, CMD_AC, content)

    # ---- 空调 ----
    AC_QUICK: dict[str, dict[str, Any]] = {
        # 与 App 上的四个快捷选项对应(EU 版实测表)
        "boost_cool": {"circle": "in",  "mode": "cold",      "operate": "manual",
                       "position": "all", "temperature": "18", "windlevel": 7, "wshld": "1"},
        "boost_heat": {"circle": "in",  "mode": "hot",       "operate": "manual",
                       "position": "all", "temperature": "32", "windlevel": 7, "wshld": "1"},
        "deodorize":  {"circle": "out", "mode": "nohotcold", "operate": "manual",
                       "position": "all", "temperature": "24", "windlevel": 4, "wshld": "1"},
        "defrost":    {"circle": "in",  "mode": "nohotcold", "operate": "auto",
                       "position": "all", "temperature": "24", "windlevel": 7, "wshld": "2"},
    }

    def ac_quick(self, vin: str = "", mode: str = "boost_cool") -> dict:
        """空调快捷模式: boost_cool(极速降温) / boost_heat(极速升温) /
        deodorize(快速除味) / defrost(风挡除霜)。"""
        content = dict(self.AC_QUICK.get(mode) or self.AC_QUICK["boost_cool"])
        return self.remote_control(vin, CMD_AC, content)

    # ---- 座椅 / 方向盘 / 后视镜 ----
    def set_seat(self, vin: str = "", position: str = "driver", level: int = 0,
                 heat: bool = True) -> dict:
        """座椅加热/通风。position: driver/copilot;level: 0(关)~3。

        实测(EU 版在 B10/C10 上验证过的形态): {"position":"driver","level":"2"}
        —— 不是库里旧的 {"value":"位置,档位"}。
        """
        cmd = CMD_SEAT_HEAT if heat else CMD_SEAT_VENT
        return self.remote_control(vin, cmd, {"position": position, "level": str(int(level))})

    def steering_heat(self, vin: str = "", on: bool = True) -> dict:
        """方向盘加热。

        ⚠️ 上游 EU 版实测(B10)用的是 **`{"level":"2"}` 开 / `{"level":"1"}` 关**,
        不是 SDK 里那个 `{"value":"on"/"off"}` —— 后者云端会受理但车不执行。
        """
        return self.remote_control(vin, CMD_STEERING_HEAT, {"level": "2" if on else "1"})

    def mirror_heat(self, vin: str = "", on: bool = True) -> dict:
        return self.remote_control(vin, CMD_MIRROR_HEAT, {"value": "2" if on else "1"})

    # ---- 哨兵 / 健康充电 ----
    def sentry(self, vin: str = "", on: bool = True) -> dict:
        """哨兵模式 —— **cmdId 400, 值用 "on"/"off"**。

        ★ 怎么找到的(别再改回 220)★
        从 CN 版 App 的 dex 里挖出点击「哨兵模式」开关的真实链路:

            // LPCarOwnerFragment 的开关回调 → Lo0000O0/OooOo;->OooO00o(Z…)
            MqttUtils.sendRemoteControl(getString2(1080), isChecked ? getString2(14399)
                                                                   : getString2(10124));
            // 1080="400", 14399="on", 10124="off"
            // sendRemoteControl(cmdId, value) → OooOOO0.OooO00o().OooO00o(400, value,
            //                                                 "normal_type") → appremotectl

        三条独立印证:
          * 该方法第一句就是 `can(400)`(`const/16 v1, 400` → 权限判断), 说明 400 是哨兵码;
          * `{"value":"off"}` / `{"value":"on"}` 与 App 的取值完全一致;
          * 车端侧: 官方 App 开哨兵后车况信号 `3636` 立刻由 0 变 1(实测稳定), 说明
            这条状态位是可信的 —— 之前用 220 时它永远不动, 是因为 220 根本不是哨兵指令
            (EU 版项目当年也只验到 "220 accepted but never actuates", 同样栽在这个码上)。

        ⚠️ **权限**: 哨兵的权限码就是 400 —— 子账号的 `rightList` 里通常没有它,
        云端会回 `code=40 无此权限`, 与报文无关。**而且零跑的主账号侧无法把哨兵
        授权给子账号**, 所以本集成(HOME ASSISTANT)里**不再暴露哨兵开关** ——
        方法保留只为把协议知识写清楚, 用主账号的脚本仍可调用。
        """
        return self.remote_control(vin, CMD_SENTRY, {"value": "on" if on else "off"})

    def healthy_charging(self, vin: str = "", on: bool = True, *, before_send=None) -> dict:
        """健康充电开关。

        ★ 实测: 应该用**专用接口**而不是 cmdId 480 ——

            POST /carownerservice/v3/api/healthyCharging/control
            表单: carvin=<VIN> & state=0|1 (& oppwd=<加密密码>)
            → {"code":0,"message":"请求成功"}         两个方向都实测通过

        cmdId 480 也"受理"(code 0)但车端可能不执行 —— 与哨兵模式同类问题。
        """
        vin = vin or self.session.car_vin
        if self.session.operate_pwd:
            v = _pin_reply(self.verify_operate_pwd(vin))
            if before_send is not None:
                before_send(dict(v))
            if v["code"] != 0:
                return v
        elif before_send is not None:
            raise ValueError("PIN required")
        body: dict[str, Any] = {"carvin": vin, "state": 1 if on else 0}
        if self.session.operate_pwd:
            body["oppwd"] = self._encrypted_pwd()
        return self.car_call(EP_HEALTHY_CHARGE, body, method="POST", form=True)

    # ---- 充电计划(充电上限 + 预约充电) ----
    def get_charge_plan(self, vin: str = "") -> dict:
        """读取当前充电计划 —— 直接复用 commonConfig 的 config.3 段。

        实测该段字段: {"cycles","endTime","percent","isEnable","recharge","beginTime",
        "circulation","updateTime"} —— 正好对应下发的字段(percent=充电上限)。
        """
        r = self.get_car_config(vin)
        cfg = ((r.get("data") or {}) if isinstance(r, dict) else {}).get("config") or {}
        return cfg.get("3") or {}

    def set_charge_plan(self, vin: str = "", *, enable: int | None = None,
                        soc: int | None = None, start: str | None = None,
                        end: str | None = None, cycles: str | None = None,
                        circulation: int | None = None, recharge: int | None = None,
                        pending: dict | None = None) -> dict:
        """下发充电计划(cmdId 190)。只传要改的字段, 其余沿用当前计划。

        :param enable: 预约充电开关 0/1
        :param soc:    充电上限 50~100
        :param start:  开始时间 "HH:MM"
        :param end:    结束时间 "HH:MM"
        """
        cur = self.get_charge_plan(vin) or {}
        if not cur:raise ValueError("当前充电计划未读到，未下发默认值；请稍后重试")
        # 同车上一条已受理的修改可能尚未写回配置，不能被下一条命令覆盖。
        if pending:cur={**cur,**{k:v for k,v in pending.items() if k in {"isEnable","percent","beginTime","endTime","cycles","circulation","recharge"}}}
        content = {
            "chargeEnable": int(cur.get("isEnable", 0) if enable is None else enable),
            "chargesoc": int(cur.get("percent", 80) if soc is None else soc),
            "circulation": int(cur.get("circulation", 0) if circulation is None else circulation),
            "cycles": str(cur.get("cycles", "1,1,1,1,1,1,1") if cycles is None else cycles),
            "endtime": str(cur.get("endTime", "08:00") if end is None else end),
            "recharge": int(cur.get("recharge", 0) if recharge is None else recharge),
            "starttime": str(cur.get("beginTime", "00:00") if start is None else start),
        }
        return self.remote_control(vin, CMD_CHARGE_PLAN, content)

    def climate_book(self, vin: str = "", controls: Any = None) -> dict:
        """空调预约(cmdId 171)。controls 结构未实测, 暂按 [] 下发。"""
        return self.remote_control(vin, CMD_CLIMATE_BOOK, {"controls": controls or []})

    def get_preheat_schedule(self, vin: str = "") -> dict:
        """按 App 的预约读取接口获取电池预热列表；失败时不生成虚假计划。"""
        return self._get_appointment(vin, "161")

    def get_preparation_schedule(self, vin: str = "") -> dict:
        return self._get_appointment(vin, "361")

    def _get_appointment(self, vin: str, command: str) -> dict:
        self._require_session()
        vin=vin or self.session.car_vin
        base=self._legacy_vehicle_base(vin)
        params=self._legacy_params({"carvin":vin,"cmdid":command})
        url=f"{base}{API_PREFIX}v3/api/appremotectl/getappointment?{urlencode(params)}"
        return self._legacy_response(self._http("GET",url,self.build_headers(params)))

    def _legacy_vehicle_base(self, vin: str) -> str:
        """App ServicePathUrlParser 用车辆路由 appCenter 替换旧接口的静态域名。"""
        if not vin:raise ValueError("缺少所选车辆")
        cached=self._legacy_routes.get(vin)
        if cached and time.monotonic()<cached[0]:return cached[1]
        response=self.global_call("v1/vehicle/getCarRoute",{"vin":vin})
        data=response.get("data") if isinstance(response,dict) and response.get("code")==0 else None
        if not isinstance(data,dict) or data.get("vin",vin)!=vin:raise ValueError("车辆服务路由暂不可读")
        base=str(data.get("appCenter") or "").rstrip("/")
        parsed=urlsplit(base)
        host=parsed.hostname or ""
        if (parsed.scheme!="https" or not host.endswith((".leapmotor.com",".leapmotor.cn"))
                or parsed.username or parsed.password or parsed.port not in (None,443)
                or parsed.path or parsed.query or parsed.fragment):
            raise ValueError("车辆服务路由无效")
        self._legacy_routes[vin]=(time.monotonic()+300,base)
        return base

    @staticmethod
    def _legacy_response(response) -> dict:
        if not isinstance(response,dict):return {"code":-1,"message":"未识别云端响应"}
        code=response.get("code",response.get("result"))
        if type(code) is not int:return {"code":-1,"message":"云端未返回明确受理结果"}
        return {**response,"code":code}

    def _legacy_params(self, fields: dict, *, enrollment_public_key: bytes | None = None) -> dict:
        # Only the C10 enrollment request has a separate phone recipient.
        # The login session and account headers always identify the actual host.
        device = self.session.device_id
        if enrollment_public_key is not None:
            if len(enrollment_public_key) != 91 or set(fields) != {"vin"}:
                raise ValueError("Unexpected enrollment recipient")
            device = hashlib.sha256(enrollment_public_key).hexdigest()[:32]
        fields={**fields,"timespan":str(int(time.time()*1000)),"nonce":str(random.randint(1000000,9999999)),"deviceID":device}
        fields["signStr"]=md5_mid16("".join(str(v) for _,v in sorted({**fields,"token":self.session.token}.items())))
        return fields

    def set_preheat_schedule(self, vin: str = "", *, controls: list) -> dict:
        return self.remote_control(vin, CMD_PREHEAT_BOOK, {"controls":controls})

    def send_destination(self, vin: str = "", *, name: str, address: str, latitude: float,
                         longitude: float, poi_id: str = "", coordinate_type: str = "gcj02", use_wgs84: bool = False) -> dict:
        """App MqttUtils.sendSyncPath 的 180 载荷；能力 39 的车端使用 WGS84。"""
        if coordinate_type not in ("gcj02","wgs84"):raise ValueError("坐标类型无效")
        lat,lon=float(latitude),float(longitude)
        if not math.isfinite(lat) or not math.isfinite(lon) or not -90<=lat<=90 or not -180<=lon<=180:raise ValueError("坐标无效")
        wants_wgs=bool(use_wgs84)
        if coordinate_type=="gcj02" and wants_wgs:lat,lon=gcj02_to_wgs84(lat,lon)
        if coordinate_type=="wgs84" and not wants_wgs:lat,lon=wgs84_to_gcj02(lat,lon)
        return self.remote_control(vin,180,{"addresskey":poi_id,"address":address,"addressname":name,"latitude":str(lat),"longitude":str(lon),"linenum":"0"})

    def upload_panorama(self, vin: str = "", *, image: bytes, mime: str) -> dict:
        """App 全景壁纸 multipart：type=3，文件字段 file。不记录图片和表单凭据。"""
        self._require_session()
        if mime not in ("image/jpeg","image/png") or not image or len(image)>2*1024*1024:raise ValueError("图片须为不超过 2 MiB 的 JPEG 或 PNG")
        vin=vin or self.session.car_vin
        base=self._legacy_vehicle_base(vin)
        boundary="Leapmotor"+uuid.uuid4().hex
        fields=self._legacy_params({"vin":vin,"type":"3","model":self.session.car_type,"deviceId":self.session.device_id})
        chunks=[]
        for k,v in fields.items():chunks.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n').encode())
        chunks.extend([(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="panorama.{"jpg" if mime=="image/jpeg" else "png"}"\r\nContent-Type: {mime}\r\n\r\n').encode(),image,f'\r\n--{boundary}--\r\n'.encode()])
        headers=self.build_headers(fields);headers["Content-Type"]="multipart/form-data; boundary="+boundary
        return self._legacy_response(self._http("POST",f"{base}{API_PREFIX}v3/api/wallpaper/upload",headers,b"".join(chunks)))

    # ---- 里程 / 能耗(实测可用) ----
    def get_mileage_range(self, vin: str = "", days: int = 7) -> dict:
        """近 N 天的逐日里程/能耗(绘图用)。

        实测 `GET .../mileage/energy/detail?vin=&begintime=&endtime=`(毫秒时间戳):
            {"totalAccumulatedMileage":604,   # 区间累计里程 km
             "totalEnergy":1935,              # 区间累计能耗 kWh
             "totalmileage":9598, "deliveryDays":436,
             "detail":[{"day":"2026-09-20","currentMileage":9015,
                        "accumulatedMileage":22,"accumulatedEnergyConsume":0}, …]}
        不带时间范围时只返回总里程(见 get_mileage_detail)。
        """
        vin = vin or self.session.car_vin
        end = int(time.time() * 1000)
        begin = end - int(days) * 86400 * 1000
        return self.car_call(EP_MILEAGE_DETAIL,
                             {"vin": vin, "begintime": begin, "endtime": end}, method="GET")

    def get_mileage_detail(self, vin: str = "") -> dict:
        """总里程与交付天数。

        实测 `GET v3/api/drivingrecord/mileage/energy/detail?vin=<VIN>`
        → {"totalmileage": 9598, "deliveryDays": 436}
        注意这个接口的字段名是 **vin**(不是 carvin)。
        """
        return self.car_call(EP_MILEAGE_DETAIL, {"vin": vin or self.session.car_vin})

    def get_energy_rank(self, vin: str = "") -> dict:
        """最近百公里能耗 + 排名 + 每周能耗明细。

        实测 GET v3/api/drivingrecord/getLastNweeks100kmECAndRank?carvin=<VIN>
        → {"rankResult":{"rank":"1%","hundredKmEC":21.2},
           "weeklyEC":[{"weekStart":"2026-08-10","hundredKmEC":19.8,"weekEnd":"..."},…]}
        """
        return self.car_call(EP_ENERGY_RANK, {"carvin": vin or self.session.car_vin})

    def get_plug_energy(self, vin: str = "") -> dict:
        """电耗/油耗(百公里): GET getPlugInLastNweeks100kmEC → ec100km / oc100km。"""
        return self.car_call(EP_PLUG_ENERGY, {"carvin": vin or self.session.car_vin})

    # ---- 官方充电记录(App 1.23.05 新增) ----
    def get_charge_records(self, vin: str = "", *, start_time: str, end_time: str,
                           timezone: str = "UTC+8", page_size: int = 100,
                           max_pages: int = 10) -> dict:
        """充电逐笔明细(官方「充入电量」数据源)。

        实测 `POST /carownerservice/charge/daily/detail/page`(JSON body, 参与签名):
            {"vin": ..., "timeZone": "UTC+8", "startTime": "2026-09-01",
             "endTime": "2026-11-21", "pageNum": 1, "pageSize": 100}
        → {"code":0,"result":0,"data":{"pageNum":1,"pageSize":100,"total":11,
           "list":[{"chargeGunStartTs":1793541608000,"chargeGunEndTs":1793573963000,
                    "chargeEarliestTs":...,"chargeLatestTs":...,
                    "chargeType":"SLOW"|"QUICK","chargeInEnergy":56.11,
                    "chargeStartLongitude":"...","chargeStartLatitude":"...",
                    "zone":"UTC+8"}, …]}}
        - 服务端只保留近三个月左右; 更早的区间会返回空列表。
        - CN 侧 `chargeType` 是 **"SLOW"/"QUICK" 字符串**(海外旧版是 "1"/"2"),
          映射为本地 `ac`/`dc`; `chargeInEnergy` 单位 kWh(即 App 显示的「度」)。
        - `totalPage` 实测恒为 0, 分页用 `total` 与返回条数判断。
        返回原始响应(dict); 解析/归一化见 official_charge.py。
        """
        vin = vin or self.session.car_vin
        params = {
            "vin": vin, "timeZone": timezone,
            "startTime": start_time, "endTime": end_time,
            "pageNum": 1, "pageSize": max(1, int(page_size)),
        }
        first = self.car_call(EP_CHARGE_DETAIL, dict(params), method="POST")
        total = None
        data = first.get("data") if isinstance(first, dict) else None
        if isinstance(data, dict):
            rows = list(data.get("list") or [])
            try:
                total = int(data.get("total") or 0)
            except (TypeError, ValueError):
                total = None
        else:
            rows = []
        if not rows or total is None or len(rows) >= total:
            return first
        merged = dict(first)
        merged_data = dict(data or {})
        merged_data["list"] = rows
        page = 2
        while page <= max_pages and len(rows) < total:
            params["pageNum"] = page
            resp = self.car_call(EP_CHARGE_DETAIL, dict(params), method="POST")
            page_data = resp.get("data") if isinstance(resp, dict) else None
            chunk = list((page_data or {}).get("list") or [])
            if not chunk:
                break
            rows.extend(chunk)
            page += 1
        merged_data["list"] = rows
        merged_data["total"] = max(total or 0, len(rows))
        merged["data"] = merged_data
        return merged

    def get_charge_year_stat(self, vin: str = "", year: int | None = None,
                             timezone: str = "UTC+8") -> dict:
        """年度充电统计(累计充入电量/次数/快充占比 + 逐月电量)。

        实测 `POST /carownerservice/charge/statistic/year`(JSON body):
            {"vin": ..., "year": 2026}   # timeZone 可选, 服务端会忽略
        → {"code":0,"result":0,"data":{
             "totalChargeCounts":35,"totalChargeInEnergy":1612.0,
             "fastChargePercent":82.9,
             "chargeStatisList":[{"vin":"...","statisDay":"2026-11-01 00:00:00",
                                  "accountId":"...","chargeInEnergy":67.07},…]}}
        - `year` 必填; 无数据年份返回 0/0/0 且 `chargeStatisList` 为 null。
        - `chargeStatisList` 是按月聚合(`statisDay` 为该月 1 日), 只有月电量。
        - 该接口只能看到「车主账号」的充电记录; 子账号实测返回空(见 PRIVATE 文档)。
        """
        if year is None:
            year = int(datetime.now().year)
        return self.car_call(EP_CHARGE_YEAR_STAT,
                             {"vin": vin or self.session.car_vin, "year": int(year)},
                             method="POST")

    def get_lastweek_ec(self, vin: str = "", begintime: int | None = None,
                        endtime: int | None = None) -> dict:
        """上周能耗拆分: 驱动 / 空调 / 其它(单位 kWh)。

        实测(真车只读): `GET .../getLastweekEC?carvin=&begintime=&endtime=`
        传**整周窗口**(上周一 00:00:00 ~ 上周日 23:59:59, 秒)返回:
            {"driverEC": "86.9", "acEC": "8.6", "otherEC": "6.2"}
        值都是字符串(见 parse_lastweek_ec); 小窗口会回 `code=100 未找到数据!`,
        所以窗口由 `previous_week_window_seconds()` 统一算, 不要传任意区间。
        """
        vin = vin or self.session.car_vin
        if begintime is None or endtime is None:
            begintime, endtime = previous_week_window_seconds()
        return self.car_call(EP_LASTWEEK_EC,
                             {"carvin": vin, "begintime": int(begintime),
                              "endtime": int(endtime)}, method="GET")

    # ---- 车辆图片 ----
    def get_car_picture(self, vin: str = "") -> dict:
        """车辆外观图(GET /v3/api/carpicture/key)。返回整图/分部件图的 OSS 地址与 key。"""
        return self.car_call(EP_CAR_PICTURE, {"vin": vin or self.session.car_vin})

    def get_chassis_picture(self, vin: str = "") -> dict:
        """底盘/驻车照片(GET /v3/api/chassis/query)。

        实测返回 data.fileUrl —— OSS 上的 ChassisPicture 图片地址(带签名, 可直接 GET)。
        """
        return self.car_call(EP_CHASSIS_QUERY, {"vin": vin or self.session.car_vin})

    def chassis_info(self, vin: str = "") -> dict:
        """驻车照片的**地址与上传时间**(给"照片更新了没有"用)。

        实测:
            {"data": {"fileUrl": "http://lp-carnet.oss-.../ChassisPicture/prod/<VIN>?Expires=…",
                      "uploadTime": 1790590434026}}

        ★ 为什么需要它 ★
        驻车照片只在**泊车那一刻**拍一次, 之后异步上传到 OSS; 请求同一个接口只会拿回同一张。
        图片 URL 里的签名是固定的、对图片发 HEAD 会 403(取不到 ETag / Last-Modified),
        所以**唯一可用于判断"有新照片"的字段是 `uploadTime`**(车端上传时刻, 毫秒)。
        调用方应: 记住上次 uploadTime, 只有它变大时才认为照片更新了。
        """
        r = self.car_call(EP_CHASSIS_QUERY, {"vin": vin or self.session.car_vin})
        data = (r.get("data") or {}) if isinstance(r, dict) else {}
        if not isinstance(data, dict):
            data = {}
        try:
            upload = int(data.get("uploadTime") or 0)
        except (TypeError, ValueError):
            upload = 0
        return {"url": str(data.get("fileUrl") or ""), "upload_time_ms": upload, "raw": r}

    # ---- 车况(全量信号) ----
    def get_car_state(self, vin: str = "") -> CarState:
        """拉一帧完整车况(GPS / 电量 / 续航 / 四轮胎压 / 门窗 / 充电 / 空调...)。

        这是国内 App 车况页的唯一来源。踩过的坑, 换实现时别再犯:

          * 路径 **不在** `/carownerservice` 下 —— 它挂在网关的另一条路由上:
                POST https://appgateway.leapmotor.com/app/app-signal-service/signal/info/query
            用 `/carownerservice/...` 或 global 网关都会 404。
          * 方法必须是 **POST**; 表单字段 `vin=<VIN>`, 参数照样参与签名。
          * 返回 `data.signalMap` 是 {信号号: 值} 的裸表, 需要 SIGNAL_IDS 翻译;
            `data.collectTime` 即"状态更新时间"。

        路径见 docs/PROTOCOL.md: 从解密字符串里拿到
        `/app/app-signal-service` + `/signal/info/query` 两条常量, 再用
        `/app/app-control-service`(车控同族路由)在 appgateway 上探到同一网关,
        最终确认路由存在(此前返回 302002004 TOKEN已过期 而不是 404)。
        """
        vin = vin or self.session.car_vin
        self._require_session()
        t03 = self._is_t03(vin)
        if t03 and vin in self._t03_state_paths:
            base, form, expires = self._t03_state_paths[vin]
            if time.monotonic() < expires:
                return self._read_t03_state(vin, base, form=form, strategy="t03-route")
            del self._t03_state_paths[vin]
        body: dict[str, Any] = {"vin": vin}
        url = f"{BASE_URL}{EP_SIGNAL_QUERY}"
        resp = self._http("POST", url, self.build_headers(body), body, form=True)
        s01 = self._is_s01(vin)
        data = resp.get("data") if s01 and isinstance(resp, dict) else None
        s01_named = isinstance(data, dict) and _has_named_car_signals(data.get("signalMap"))
        # S01 的数字帧继续使用标准解析，保留充电枪等开关信号的布尔值。
        state = parse_t03_car_state(resp, vin) if t03 or s01_named else parse_car_state(resp)
        if t03 or s01:
            self._note_t03_state(resp, state, "standard", BASE_URL, True)
        if t03 and state.raw:
            self._t03_primary_ok.add(vin)
        return state

    def _is_t03(self, vin: str) -> bool:
        return (str(self.session.car_type or "").strip().upper() == "T03"
                and vin == self.session.car_vin)

    def _is_s01(self, vin: str) -> bool:
        return (str(self.session.car_type or "").strip().upper() == "S01"
                and vin == self.session.car_vin)

    def _note_t03_state(self, response: Any, state: CarState, strategy: str,
                        base: str, form: bool) -> None:
        data = response.get("data") if isinstance(response, dict) else None
        source = next((data[key] for key in ("signalMap", "signal")
                       if isinstance(data.get(key), dict) and data[key]), data) if isinstance(data, dict) else None
        named = _has_named_car_signals(source)
        self.last_state_meta = {
            "strategy": strategy, "host": urlsplit(base).hostname,
            "encoding": "form" if form else "json", "code": state.resp_code,
            "schema": "named" if named else "numbered" if isinstance(source, dict) else "empty",
            "recognized_signal_count": len(state.signals),
        }

    def _read_t03_state(self, vin: str, base: str, *, form: bool, strategy: str) -> CarState:
        body = {"vin": vin}
        headers = self.build_headers(body)
        headers.update({"cartype": "T03", "carvin": vin})
        response = self._http("POST", f"{base}{EP_SIGNAL_QUERY}", headers, body, form=form)
        state = parse_t03_car_state(response, vin)
        self._note_t03_state(response, state, strategy, base, form)
        return state

    def try_t03_car_state(self, vin: str, previous_code: int | None) -> CarState | None:
        """原链路完成重试后才调用；只读、限次探测，成功后按 VIN 复用。

        国内 App 已确认使用 getCarRoute.appRegion + JSON 车况请求。没有证据的海外
        旧端点不进入发布版；失败最多每小时再尝试一次，已正常读过的车不切换路径。
        """
        if (not self._is_t03(vin) or vin in self._t03_primary_ok or vin in self._t03_state_paths
                or previous_code not in {0, 100, *SIGNATURE_ERROR_CODES}
                or time.monotonic() < self._t03_probe_after.get(vin, 0)):
            return None
        self._t03_probe_after[vin] = time.monotonic() + T03_COMPAT_COOLDOWN_SECONDS
        self._require_session()
        route = self.global_call("v1/vehicle/getCarRoute", {"vin": vin})
        if is_waf_blocked(route):
            return CarState(waf_blocked=True)
        code = 1023 if is_rate_limited(route) else _t03_code(route)
        data = route.get("data") if isinstance(route, dict) else None
        if code != 0 or not isinstance(data, dict) or data.get("vin", vin) != vin:
            self.last_state_meta = {"strategy": "t03-route-discovery", "code": code,
                                    "recognized_signal_count": 0}
            return CarState(resp_code=code)
        base = str(data.get("appRegion") or "").rstrip("/")
        try:
            parsed = urlsplit(base)
            valid = not (parsed.scheme != "https" or not (parsed.hostname or "").endswith(
                (".leapmotor.com", ".leapmotor.cn")) or parsed.username or parsed.password
                or parsed.port not in (None, 443) or parsed.path or parsed.query or parsed.fragment)
        except ValueError:
            valid = False
        if not valid:
            self.last_state_meta = {"strategy": "t03-route-discovery", "error": "invalid_appRegion",
                                    "recognized_signal_count": 0}
            return None
        # 原网关的 form 已试过；只在不同区域且 JSON 明确无数据时再试该区域的 form。
        modes = [False, True] if base != BASE_URL else [False]
        for form in modes:
            state = self._read_t03_state(vin, base, form=form, strategy="t03-route-probe")
            if state.raw:
                self._t03_state_paths[vin] = (base, form, time.monotonic() + T03_COMPAT_COOLDOWN_SECONDS)
                log.info("T03 车况兼容读取成功，后续复用本车区域路由")
                return state
            if state.resp_code not in (0, 100):
                return state
        return state


# ── 指令码(cmdId) ───────────────────────────────────────────────────
# 权威来源:App 资源 `assets/allcarper.json` 的权限码表(peimissCode → 名称)。
# 车辆列表里的 rightList 就是这些码的授权子集;车辆列表的 abilities 是能力位。
CMD_POWER = 100        # 点熄火
CMD_DOOR = 110         # 车门(state: 1=锁, 2=解锁; 以上车实测为准)
CMD_FIND = 120         # 寻车鸣笛
CMD_TRUNK = 130        # 后备箱
CMD_AUTO_PARK = 150    # 自动泊车
CMD_PREHEAT = 160      # PTC 预热
CMD_PREHEAT_BOOK = 161  # PTC 预热预约
CMD_AC = 170           # 空调控制
CMD_AC_BOOK = 171      # 空调预约
CMD_ROUTE_SYNC = 180   # 路径同步
CMD_CHARGE_BOOK = 190  # 预约充电
CMD_TRIP_LOG = 200     # 途记
CMD_DVR = 210          # 行车录像
CMD_TRIP = 220         # 行程
CMD_WINDOW = 230       # 车窗控制
CMD_SUNSHADE = 240     # 遮阳帘控制
CMD_SENTRY = 400              # 哨兵模式({"value":"on"/"off"}; 见 sentry() 的取证)
CMD_SEAT_HEAT = 301           # 座椅加热(position + level 0~3)
CMD_STEERING_HEAT = 320       # 方向盘加热(on/off)
CMD_SEAT_VENT = 370           # 座椅通风(position + level 0~3)
CMD_MIRROR_HEAT = 440         # 后视镜加热(2=开, 1=关)
CMD_HEALTHY_CHARGE = 480      # 健康充电(1=开, 0=关)
CMD_CHARGE_PLAN = 190         # 充电计划(充电上限 + 预约充电)
CMD_CLIMATE_BOOK = 171        # 空调预约
CMD_PREHEAT_BOOK = 161        # 电池预热预约


# ── 会话失效的判定 ──────────────────────────────────────────────────
# 这些是服务端"你的登录/token 不认了"的错误码 —— 与签名错(302002002)、
# 参数错(1)、业务错(其它)区分开, 因为只有它们需要用户重新登录。
AUTH_ERROR_CODES = {
    302002004,    # TOKEN已过期
    302010202,    # 第三方TOKEN失效
    302010219,    # 令牌刷新异常 / 登陆过期(实测于 token/v1/refresh)
    401,
}
# 注意: 302010205(签名信息校验失败) **不算**会话失效 —— 实测它也会在
# "HA 重启窗口内下发指令"时偶发(命令发出去了、服务端拒签), 误判会导致弹
# 无意义的"重新认证"。它属于可重试的临时错误, 交给用户重按或下轮轮询即可。
AUTH_ERROR_HINTS = ("TOKEN已过期", "TOKEN失效", "登陆过期", "登录已过期", "未登录",
                    "token已过期", "token 已过期", "not login")

# 账号会话最长可用时间(小时)。服务端对此的答复是 tokenExpireTime,
# 实测约 6 小时; 到期后必须重新收短信登录(除非刷新接口可用, 见 docs/PROTOCOL.md §3)。
ACCOUNT_SESSION_HOURS = 6


# 签名类错误: 请求**没被受理**, 与"会话失效"是两回事。
# 最常见的成因是车端 JWT 刚被轮换, 本地还在用换下来的旧密钥签名 —— 重新交换一次即可。
SIGNATURE_ERROR_CODES = {302002002, 302010205, 39}


# 指令"受理成功"的错误码: 车控/全局服务成功时给 0, 少数接口给 200, 不带 code 也当成功。
OK_CODES = (0, 200, None)


def command_failed(resp: Any) -> str | None:
    """指令是否**没被受理**: 失败时返回原因文本, 受理成功时返回 None。

    注意 `code=0` 只代表"请求合法", **不代表车执行了**(见 docs/PROTOCOL.md §6.2),
    所以这里只判"云端是否受理", 不代表车端动作已经发生。

    ★ 为什么需要它 ★ 之前实体在 `async_call` 之后**无条件**记下乐观状态,
    于是像 `code=40 无此权限`(实测: 子账号调空调快捷模式)这种被拒的指令,
    HA 界面也会显示"已开启" —— 对用户是撒谎。现在失败会抛给 HA 弹提示。
    """
    if not isinstance(resp, dict):
        return None
    code = resp.get("code")
    if code in OK_CODES:
        return None
    msg = resp.get("message") or resp.get("result") or ""
    return f"code={code} {msg}".strip()


# 限流/风控类错误: 官方提示语是 "环境被风控(1023)"。收到这类错误要**退避**,
# 不能继续按 6 秒的行程采样节奏硬冲 —— 否则会把冷却时间拖长。
RATE_LIMIT_CODES = {1023}


def is_rate_limited(resp: Any) -> bool:
    """服务端是否以"限流/风控"为由拒绝(调用方应拉长轮询间隔并冷却一段时间)。"""
    if not isinstance(resp, dict):
        return False
    try:
        if int(resp.get("code")) in RATE_LIMIT_CODES:
            return True
    except (TypeError, ValueError, OverflowError):
        pass
    text = str(resp.get("message") or "")
    return "风控" in text or "频繁" in text


def is_signature_error(resp: Any) -> bool:
    """服务端是否以"签名/密钥不对"为由拒收(可用于刷新车端 token 后原样重发)。"""
    if not isinstance(resp, dict):
        return False
    try:
        return int(resp.get("code")) in SIGNATURE_ERROR_CODES
    except (TypeError, ValueError):
        return False


def is_auth_error(resp: Any) -> bool:
    """响应是否表示"需要重新登录"。"""
    if not isinstance(resp, dict):
        return False
    code = resp.get("code")
    if isinstance(code, int) and code in AUTH_ERROR_CODES:
        return True
    text = f"{resp.get('message') or ''}{resp.get('description') or ''}{resp.get('data') or ''}"
    return any(h in text for h in AUTH_ERROR_HINTS)


def _extract_vehicles(resp: dict, *, unique: bool = True) -> list[Vehicle]:
    """从响应里抽出车辆条目(App 的响应形状多样, 这里做宽容解析)。"""
    out: list[Vehicle] = []
    if not isinstance(resp, dict):
        return out
    data = resp.get("data")
    if not isinstance(data, dict):
        return out
    items: list[tuple[dict, str]] = []
    for key in ("sharedcars", "bindcars", "cars", "list", "vehicleList"):
        v = data.get(key)
        if isinstance(v, list):
            source = "shared" if key == "sharedcars" else "owner" if key == "bindcars" else "unknown"
            items.extend((x, source) for x in v if isinstance(x, dict))
    if not items and isinstance(data.get("vin"), str):
        items.append((data, "unknown"))
    for item, source in items:
        vin = item.get("vin") or item.get("carVin") or item.get("carvin") or ""
        existing = (next((vehicle for vehicle in out
                          if str(vehicle.vin).upper() == str(vin).upper()), None)
                    if vin else None)
        if unique and existing is not None:
            if source == "owner":
                existing.source = source
            continue
        out.append(Vehicle(
            vin=vin,
            car_id=str(item.get("carId") or item.get("id") or ""),
            car_type=item.get("carType") or item.get("carTypeCode") or item.get("series") or "",
            nick_name=item.get("nickName") or item.get("vinNickname") or item.get("name") or "",
            plate_number=item.get("plateNumber") or item.get("plateNo") or "",
            series_name=item.get("seriesName") or "",
            source=source,
            abilities=list(item.get("abilities") or item.get("ability") or []),
            raw=item,
        ))
    return out
