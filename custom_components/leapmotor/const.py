"""零跑汽车集成常量。"""

from __future__ import annotations

from .api import (  # noqa: F401  对外转出, 供各平台引用
    APP_VERSION,
    CMD_AC,
    CMD_CHARGE_BOOK,
    CMD_DOOR,
    CMD_FIND,
    CMD_PREHEAT,
    CMD_SUNSHADE,
    CMD_TRUNK,
    CMD_WINDOW,
    Session,
    Vehicle,
    LeapmotorClient,
    derive_hkdf_key,
    new_device_id,
)

DOMAIN = "leapmotor"

CONF_PHONE = "phone"
CONF_SMS_CODE = "sms_code"
CONF_OPERATE_PWD = "operate_pwd"          # 车辆操作密码(PIN), 4 位数字
CONF_OPERATE_PWD_MODE = "operate_pwd_mode"
# 仅 aes_jwt 经实测可用，其余模式保留用于兼容排查。
PWD_MODES = ["aes_jwt", "aes", "plain", "md5mid16", "md5", "rsa"]
DEFAULT_PWD_MODE = "aes_jwt"
CONF_POLL_SECONDS = "poll_seconds"
CONF_DRIVING_POLL_SECONDS = "driving_poll_seconds"   # 行驶中的轮询间隔
CONF_CHARGING_POLL_SECONDS = "charging_poll_seconds"
CONF_VIEW_POLL_SECONDS = "view_poll_seconds"
CONF_LAUNCH_BOOST = "launch_boost"        # 解锁/上电/非 P 挡时立刻按行程采样间隔轮询
CONF_SHORT_STOP_SECONDS = "short_stop_seconds"  # 行程结束后保持快速轮询的时长，0 表示关闭。
CONF_BATTERY_KWH = "battery_kwh"          # 电池可用容量, 用于把 ΔSOC 折算成 kWh
CONF_TRIP_STORE_MB = "trip_store_mb"  # 0 表示不限。超限只清理轨迹，保留摘要。

CONF_CAR3D_BG = "car3d_bg"
CONF_CAR3D_COLOR = "car3d_color"          # 车漆: 空=自动(云端实车色) / 色表色名(按车型) / #RRGGBB
CONF_CAR3D_IMAGE = "car3d_image"          # 自定义外观图(URL 或 /local/…): 填了就不用 3D
CAR3D_BG_MODES = ["auto", "day", "night"]
DEFAULT_CAR3D_BG = "auto"

# 部分纯电车也会上报油量，允许手动覆盖自动判定。
CONF_ENERGY_TYPE = "energy_type"

ENERGY_AUTO = "auto"
ENERGY_BEV = "bev"
ENERGY_REEV = "reev"
ENERGY_TYPES = [ENERGY_AUTO, ENERGY_BEV, ENERGY_REEV]
DEFAULT_ENERGY_TYPE = ENERGY_AUTO

DEFAULT_LAUNCH_BOOST = True
DEFAULT_SHORT_STOP_SECONDS = 300
MAX_SHORT_STOP_SECONDS = 1800
DEFAULT_BATTERY_KWH = 67.0  # C10 纯电后驱的可用容量，标称总容量为 69.9 kWh。
MIN_BATTERY_KWH = 20.0
MAX_BATTERY_KWH = 150.0
DEFAULT_TRIP_STORE_MB = 300.0
MIN_TRIP_STORE_MB = 0.0
MAX_TRIP_STORE_MB = 2000.0

CHARGE_LIMIT_HOLD_SECONDS = 180  # 车端写入有延迟，暂时忽略云端旧值。
HEAVY_REFRESH_SECONDS = 600  # 停车时刷新里程、能耗和配置，行驶时跳过。
TRIPS_USAGE_REFRESH_SECONDS = 300
# 上周能耗按需获取，跨周时缓存提前失效。
LASTWEEK_EC_REFRESH_SECONDS = 3600
# 驻车照片异步上传，收到新的 uploadTime 后停止重试。
PHOTO_RETRY_WINDOW_SECONDS = 900
PHOTO_RETRY_STEPS = (15, 30, 60, 120, 300)
CAR_PICTURE_REFRESH_SECONDS = 21600
CAR_PICTURE_RETRY_SECONDS = 300
RATE_LIMIT_COOLDOWN_SECONDS = 900  # 限流期间改用慢档。
LAUNCH_BOOST_MAX_SECONDS = 600  # 避免解锁后未出发仍持续高频轮询。

# 停车时仍需轮询，才能发现车辆再次起步。
DEFAULT_POLL_SECONDS = 60
MIN_POLL_SECONDS = 20

# 已保存的行驶间隔（包括 6 秒）继续生效。仅未设置的车辆使用新默认值。
DRIVING_POLL_SECONDS = 6
DEFAULT_DRIVING_POLL_SECONDS = DRIVING_POLL_SECONDS
MIN_DRIVING_POLL_SECONDS = 6
DEFAULT_VIEW_POLL_SECONDS = 0  # 0 跟随当前行驶间隔
DEFAULT_CHARGING_POLL_SECONDS = 0  # 0 跟随当前停车间隔

# 车端令牌提前续期的秒数。
RENEW_SKEW_SECONDS = 600

# HA 设备页按平台注册顺序显示实体。
PLATFORMS = ["lock", "switch", "climate", "number", "time", "button", "sensor",
             "binary_sensor", "device_tracker", "image", "text"]

# 唯一键、显示名称、客户端方法名。
BUTTONS: list[tuple[str, str, str]] = [
    ("find", "寻车鸣笛", "find_car"),
    # 车窗位置由 LeapmotorClient.window_levels 按车型选择
    ("window_open", "车窗-全开", "windows_open"),
    ("window_vent", "车窗-微开", "windows_vent"),
    ("window_half", "车窗-半开", "windows_half"),
    ("window_close", "车窗-关", "windows_close"),
    ("preheat_on", "电池预热-开", "preheat_on"),
    ("preheat_off", "电池预热-关", "preheat_off"),
]
