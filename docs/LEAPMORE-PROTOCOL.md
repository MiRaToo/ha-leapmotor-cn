# LeapMore 车辆服务协议 v1

本协议由 [HA 集成](LEAPMORE-HA.md)和[独立后端](LEAPMORE-STANDALONE.md)共用。接口清单和字段以 [AppService](../custom_components/leapmotor/app_service.py)、[车辆投影](../custom_components/leapmotor/app_models.py)、[历史读取](../custom_components/leapmotor/app_history.py)为准。旧版 `leapmotor/sync/v1` 和 `sync/v2/membership` 的版本及用途各自保留。

## 传输和身份

| 入口 | 请求 | 响应 |
| --- | --- | --- |
| 独立服务 | HTTPS POST `/api/v1/<operation>`，JSON 对象作为参数。配对不带授权头，之后使用 `Authorization: Bearer <设备令牌>` | `{"result":...}` 或 `{"error":{"code":"..."}}` |
| 魔搭创空间 | 专用 HTTPS API 的每次请求都带 `Authorization: Bearer <魔搭令牌>`。配对成功后，额外携带 `X-LeapMore-Authorization: Bearer <设备令牌>` | 服务端通过 `auth_header` 声明设备凭据头。平台鉴权失败标记为 `studio_auth`，保留设备配对，更新平台令牌后不重放先前的指令。 |
| HA 常规连接 | 已授权管理员的 HA WebSocket。命令 `leapmotor/app/v1/<operation>`，同级 `device_token` 和 `params` 两个字段。配对时前者为空字符串 | HA 标准 result 消息，按 id 对应请求。业务错误读 error.code。此入口不开放 bluetooth/complete |
| HA 原生扩展 | 管理员 HTTPS POST `/api/leapmotor/app/v1/<operation>`，JSON 为 `device_token` 与 `params` | 支持 vehicles、state、control/submit、control/status、bluetooth/status、bluetooth/authorize 和 bluetooth/complete，响应结构同独立服务 |
| HA 局域网 HTTP | 私网直连 `POST /api/leapmotor/lan/v1`。请求体加密，不能携带管理员令牌、Cookie 或代理标头 | 同一路径仅返回加密的业务结果。未能认证的响应只表示连接失败 |
| 独立服务管理台 | 同源 POST `/admin/v1/<operation>`，另用管理员令牌 | 管理员令牌和设备令牌不可互换。备份下载及文件上传使用二进制 |

魔搭账号的仅读令牌可以通过网关访问个人后端。可控车范围取决于零跑授权和设备权限。配对链接只含 `kind`、`url` 和一次性 `code`，不接受平台令牌参数。手机只向相应 `studio-<slug>.api-inference.modelscope.net` 的 HTTPS 入口发送魔搭令牌，拒绝重定向。仅在个人可信手机使用，该凭据也可能读取账号下其他资源。

独立服务和 HA 常规连接使用受信任的 HTTPS，开发时可在本机回环测试。只有 HA 管理员与手机都明确选择局域网时，才能使用下述专用 HTTP 接口。不得通过重定向转交授权或自动降级。设备保存后端地址、连接方式、实例标识、设备标识、设备令牌及可访问车辆。HA 常规连接还需要同一地址的有效 HA 会话。授权码、令牌和操作密码不得进入 URL 查询参数或日志。独立服务的管理令牌、车辆服务令牌、HA 管理员令牌和零跑会话有不同权限。

### HA 局域网加密传输

操作步骤见[按车授权](LEAPMORE-HA.md)。此模式对车辆接口做应用层加密。HTTP 管理网页、登录会话、页面中显示的长码仍可能被窃听或篡改。网络地址、流量大小和时间仍可见。只在可信网络中使用。旧 HA 同步与独立服务的传输方式保持原样。

- 手机填写 HA 的 IPv4 直连地址和实际端口，支持自定义网段和虚拟组网。客户端和集成都排除 0/8、回环、链路本地、组播和保留地址（首段 ≥ 224）。服务核对 TCP 两端地址、请求端口、Host 和固定路径。拒绝代理标头、重定向接力和 URL 查询参数。请求的媒体类型为 `application/json`，最多 160 KiB。明文响应上限 12 MiB。
- 邀请长码形如 `lmi1.<id>.<key>`，配对成功后手机保存独立的 `lmd1.<id>.<key>` 设备凭据。`id` 为 16 字节公开标识，`key` 为 32 字节密钥，均用小写十六进制。两种凭据用途分离。用户先复制长码再提交 HA 表单。普通 12 位码不能用于本接口。
- 请求 JSON 只含 `id`、`iv`、`data`。每次用新的 12 字节随机 IV，以 AES-256-GCM 加密 UTF-8 JSON，例如 `{"ts":1797700000000,"op":"info","params":{}}`。`ts` 为本次请求的 UTC 毫秒时间戳，`op` 为操作名，`params` 为参数对象。附加认证数据为 ASCII `LeapMore/lan/v1/request/<id>`。`iv` 和密文后接 16 字节认证标签形成的 `data` 使用标准 Base64。配对时以邀请密钥为凭证，`params` 省去 `code`，之后用设备密钥。请求中不传 HA 会话和设备密钥。
- 响应只含新生成的 `iv` 与 `data`，附加认证数据为 ASCII `LeapMore/lan/v1/response/<id>/<请求的 Base64 IV>`。认证解密后得到 `{"result":...}` 或 `{"error":{"code":"..."}}`。只有通过验证的业务结果可用来更新授权。超时、外层 HTTP 错误与无效响应不得触发撤权或自动重发控车。
- 服务先认证请求，再校验 90 秒时钟窗口。调用 [AppService](../custom_components/leapmotor/app_service.py) 前，在 `.storage/leapmotor_app_lan_nonces.sqlite` 中持久登记每次请求的标识、IV 和到期时间。重复报文在重启后仍然会被拒绝。已有授权所需的防重放库缺失或代次不匹配时暂停服务。备份需保护设备授权存储和这份记录。
- 发码管理员必须一直有效，服务也会逐次核对设备、车辆和操作权限。仅历史设备仍受下述范围限制。实现见[局域网传输](../custom_components/leapmotor/app_lan.py)和 [HA 授权管理](../custom_components/leapmotor/app_ha.py)。

## 建立和撤销连接

1. 后端创建 5 分钟有效的一次性配对码。独立服务的 `admin/v1/invite` 接受按车映射的 `grants`，每项至少包含 `state`。可选 `location`、`mileage`、`control`、`media`、`bluetooth` 和 `bluetooth_key`。`bluetooth` 只读，申请蓝牙钥匙需另选 `bluetooth_key` 并同时授予 `control` 和 `bluetooth`。真实生效范围还取决于当次云端车型、共享有效期、可见模块和指令。
2. 手机调用 `pair`，提交 `code`（局域网模式省略）、新生成的 UUID `device_id`、`label` 和可选 `purpose`。申请蓝牙钥匙的 Android 或 iOS 完整配对还要注册本次安装生成的 `phone_key` 公钥。不复用已撤销设备的请求标识。成功返回 `instance_id`、`device_id`、`protocol_version: 1`、`token`。客户端拒绝不兼容版本和设备标识不匹配。
3. 手机直连加记录同步时发送 `purpose: "history"`。普通码可以主动缩小用途。专用记录码也要求此字段，误选完整模式返回 `history_only`，未消耗原码。只读设备只可调用 info、vehicles、历史读取和撤销本设备。必须有里程授权。新版管理界面生成的普通码用于此模式时不包含位置。需要轨迹时，在专用记录码上单独允许位置。状态字段 `state` 在此只用于列出车辆，无实时车况权限。
4. 读取 `vehicles`，核对服务端分配的 `id`、完整 VIN 和授权，确认后再持久化连接。取消时尽力撤销未保存的配对。每次按车调用都需用 `vehicle_ref` 指向这个 id。不可凭车型、昵称、列表顺序或尾号关联车辆。手机退出时调用 `devices/revoke` 并传当前 `device_id`，管理端也可单独撤销。

以下是脱敏的只读配对示例，示例码无实际权限。

```json
{
  "code": "EXAMPLE00000",
  "device_id": "693c67cf-61fc-4aed-a065-385912100cb5",
  "label": "LeapMore · test",
  "purpose": "history"
}
```

## 车辆、时间和能力

完整连接下，App 在前台并已选定车辆时，为普通 `state` 请求增加随机的 `view_id`（UUID），约每 6 秒沿用一次。首页、空调、记录、设置等页面共用同一标识。手机开启本机记录且原生记录器已接管时，由记录器随采样续期，界面直接使用其结果。每部手机在进入后台、换车或断开连接时，用 `state`、`vehicle_ref` 和 `end_view`（原 UUID）结束自己的查看。结束请求只更新定时器，不返回车况。断网时，每次查看在最后一次续期后 18 秒失效，迟到的续期不会重新开启已结束的查看。

同车多端共用原有调度。查看续期不会每 6 秒触发一次云端请求。行驶、准备出发和短停按行驶间隔采集（默认 15 秒）。驻车或充电时取当前间隔与手机查看间隔中较短的一个，手机查看默认跟随行驶间隔。离开后恢复车辆本身的行驶、短停、出发或停车策略，限流和故障退避优先。后台记录开关保持不变。仅记录设备不能调用 `state`。旧服务返回 `invalid_format` 或 `unsupported` 时，App 去掉查看字段重试一次只读请求。手机手动刷新和指令前检查仍可主动查询。采样成功不代表车辆产生了新上报。

- 管理页面初次完整配对预选车况、位置、里程、媒体、控车、蓝牙资格查询及符合条件的蓝牙钥匙申请权限。协议按管理员提交的范围授权。缺少安装公钥时不授予钥匙申请权限，登记公钥也不会触发签发。显式只读、历史专用连接和已有设备不会自动扩大。管理员可在 HA 车辆配置或独立服务管理页对已有完整连接按车开启或收回 `control`、`location` 和 `media`。登记和令牌保持不变。权限收窄导致进行中的请求中止时，服务返回 `forbidden`。设备身份或令牌失效才应要求重新连接。
- 非历史连接的 `backendAccess.control` 可选，仅说明管理员对本机的选择。实际控车同时检查 `grants.control`、`commandRights`、状态和操作能力。不可根据新字段或控车默认项推断授权。缺少该字段时按老版本处理。历史连接始终禁止后端控车。
- 完整连接可用 `devices/access` 查询当前设备对所选车辆的管理员授权。请求只接收 `vehicle_ref`，响应只含同一引用 `vehicleId` 和布尔值 `control`。该查询不访问零跑云，不返回车架号、账号或车况。未配对、仅记录、已撤销或绑定不匹配的请求无法取得这个结果。客户端可用拒绝结果立即限制本机，允许结果不能单独启用控车。旧服务缺少此接口时沿用原来的有效权限检查。
- 零跑云车辆列表发生网络故障或 HTTP 5xx 时，服务返回 `upstream_unavailable`。此时保留配对并暂停依赖本次核验的操作，恢复后重新读取有效授权。不要自动重发控车命令。
- `freshness` 同时考虑云端采集与车辆实际报告时间。存在有效报告时间时，新采集的旧帧不能重新获得新鲜状态。

- `info` 报告实例、协议兼容范围、重新认证提示和汇总状态。不能根据多车汇总判断当前车辆正在采集。
- 0.4.1 起，完整与仅记录配对的 `info` 可返回 `backend_version`、`deployment`（`ha`、`docker` 或 `studio`）和 `managed_updates`（布尔值）。旧版本缺少字段时，手机只提示如何核查。升级操作需要独立管理令牌，设备令牌没有部署权限。
- `vehicles` 提供车辆基本信息、`grants`、`commandRights`、`abilities`、`abilitySource`、`hvac`、`backendAccess` 等。手机必须结合当前权限显示入口。通过 `capabilities` 进一步判断动作是否可用及原因。部分授权不会获得完整车辆能力。
- 有里程授权时可附带 `recording`。字段 `enabled` 表示自动记录配置，`collecting` 表示当前能否确认正在采集，`archiveReady` 表示本车档案可用。`lastSampleAt` 是最近一次有效新增观测在后端的接收时间，`gapCount` 是已检测的采集中断数。无法确认用 null。可选错误 `problem` 只允许 upstream_auth、rate_limited、archive_unavailable、unavailable 或 null。独立后端在自动关闭记录后可附带 `pauseReason`，仅在 `enabled=false` 时有效。取值为 `forbidden`（失去里程权限）、`vehicle_unavailable`（车辆不可用）或 `logout`（退出账号）。旧服务缺少 recording 时请保留未知状态。
- `state` 接受可选布尔 `refresh`。返回车端原始上报 `reportedAt`、旧车采集回退 `recordingFallbackAt`、车况时间 `updatedAt`、服务接收 `receivedAt` 和位置、里程、控制可见性。新协议的时间戳以 UTC 毫秒计。未知测量使用 null，明确的零仍然有效。位置和里程权限变化后不得使用旧缓存补齐。
- `bluetooth/status` 默认只传 `vehicle_ref`，支持手动恢复的设备还可显式请求恢复状态（见下方蓝牙钥匙授权），需要本机对该车同时具备 `state` 和 `bluetooth` 权限。响应示例为 `{"enrollment":"unsupported","reason":"device_binding_unverified","continuation":"unsupported","door_access":"allowed"}`。本机未获 `control` 时，`door_access` 为 `not_paired`。已获 `control` 但当前车辆权限中缺少门锁指令 110 时为 `not_granted`，包含时为 `allowed`。旧服务缺少新字段时请保留未知状态。此查询仅反映当次权限，不能用作授权凭据，不签发或续用蓝牙钥匙，也不返回账号、设备标识、密钥或车架号。具备完整授权的 Android 和 iOS 设备 可能收到 `paired-android-v1` 申请选项，详见下文。
- `diagnostics/read_identity` 只读取身份关系和区域提示。

## 控车和结果

门锁、车窗以及带区域事件编号或投递类型的指令，优先按本车的 `appRegion` 查询回执。后端只向零跑分配的受信任 HTTPS 主机发送结果查询，不接受手机指定目标，不跟随跳转。区域服务缺失或无法解析时可以查询原有车主服务。遇到身份、车辆不匹配或限流错误时停止。手机收到的 `msgId` 仍为本次提交的请求编号。只在云端返回明确值时附带 `sendType`。

门锁受理后，手机同时监听前台车况、查询回执并主动核对车况。只采纳同车、有权限、上报时间晚于操作前且不早于提交时间的新鲜门锁状态。车况先到时只清理本机这一条待查询记录，不伪造后端的已确认回执。普通首页弹窗约 6 秒后收起，最多继续核对到受理后 25 秒。超时保留不确定结果，不会再提交该指令。

完整连接允许从显示「上报延迟」的手机直接发起操作。`control/submit` 每次在后端主动查询车辆。上报已超过 30 分钟时，只有本次查询成功并取得新的云端响应、`reportedAt` 真实存在、`receivedAt` 在本次查询开始后且未超过 90 秒、车辆显示 P 挡、车速为零、驻车且未报告上电就绪，才能继续常用指令的校验。原始上报时间和 `freshness` 保留在回执里。云端返回重复上报不代表车辆已唤醒。停止充电、解锁充电枪、哨兵和仅调温仍需近期状态。操作密码通过后、实际发送前再次校验车辆、权限和时效。只读记录连接不支持控车。

`control/verify` 只验证本次 VIN 和操作密码，不能替代提交授权。`control/submit` 传 `vehicle_ref`、`vin`、`pin`、`request_id`（UUID）、`expires_at`（从服务器当前时间起最多 90 秒）及 `command`。只接受[定义好的操作和参数](../custom_components/leapmotor/app_actions.py)。服务器按车串行检查，结合车况时效、驻车条件、共享授权和口令决定是否发送。重复编号与内容冲突时拒绝。设备和车辆共同限定回执的读取范围。

| 类别 | 操作 |
| --- | --- |
| 车身 | lock、find、trunk、window、shade、sentry |
| 座舱 | climate、seat、cabinHeat、preheat、prepare、prepareSchedule |
| 充电 | charge、unlockChargeConnector、stopCharge |
| 导航 | navigation，另外需要定位授权 |

提交回执中的 `msgId` 对应原请求编号。成功受理后仍需校验实际结果。使用 `control/status` 加 `vehicle_ref`、`request_id` 查询 pending、confirmed 或 failed。网络超时或 delivery_unknown 时查原请求与实际车况，不自动重发。服务重启不能把状态不明的操作当成未发送。预约可用 `plans/charge`、`plans/preheat`、`plans/preparation` 读取。`control/charge-plan` 用 before 与 patch 核对实际配置。充电预约要求 190，健康充电另查 480。

## 历史、媒体和统计

- `history/v1/info` 与 `history/v1/vehicles` 返回档案能力和车辆身份。档案由 `source_id + dataset_id + vehicle_id` 区分，服务车辆 id 不直接充当档案主键。使用 `history/v1/bootstrap` 获取快照，`history/v1/pull` 传游标增量更新。`history/v2/memberships` 批量查询记录关联的观测，`history/v2/membership` 读取续页。客户端按服务声明的上限取页，目前单页最多 1000 项，每批最多 32 组。大响应可提前分页。
- 账本接口为 `history/trips/list`、`history/trips/track`、`history/charging/history`、`history/charging/records/v1`、`history/energy/daily`、`history/energy/lastweek`、`history/temperature`，同时传本车 VIN。`history/trips/end` 需要完整用途和允许结束本段的状态。仅历史用途禁止写入。
- 无定位权限时不请求轨迹，在历史请求设置 `omit_location: true`。手机需要隐藏定位且服务未声明 `supports_omit_location` 时停止同步。读取中授权变化、服务中断或页码错误时不能提交半份快照或推进本地游标。恢复备份或游标失效时只重建对应档案。
- `media/pictures`、`media/manifest`、`media/packages`、`media/parking` 由后端按媒体授权返回限定素材。驻车照片还要定位权限。统计操作位于 `statistics/`，包括 energy、mileage-days、mileage-summary、lifetime、rank、composition、weekly、charges、fuel，要求里程授权。

### 行程和充电的电量来源

`history/trips/list` 的已结束行程、`history/charging/history` 的会话和 `history/charging/records/v1` 的索引行可在行的顶层携带 `energy_source`。旧版金额、电量和效率原样保留。手机调整可用容量只影响本机估算，不改写 HA 或独立服务的账本。

| `energy_source` | 依据和计算方式 |
| --- | --- |
| `official` | 已匹配的官方充入量。优先保留该值，包括按原始采样区间分摊过的记录。 |
| `power` | 对车辆上报的功率积分得到的车端电量。保留积分值，电网取电量仍需按效率估算。 |
| `soc` | 由电池电量百分比变化和后端容量估算。行程取 `start_soc - end_soc`，充电取 `soc_end - soc_start`。有效的正差值乘以手机选择的可用容量，再除以 100。 |
| `mixed` | 同时使用功率积分和 SOC 估算，或原始区间已经合并。近期充电有完整、连续且可核对的分段时同时提供 `power_kwh` 和 `soc_delta_pct`，只将后者按容量换算，加上前者即为总充入量。缺少任一字段时保留原估算。 |

百分比均在 0–100 范围内，容量和电量单位为 kWh。混合记录的 `soc_delta_pct` 只累计未被功率积分覆盖的 SOC 区间。索引仅保存汇总，无分段依据时不提供拆分值。来源和完整性需分别判断，手机应检查行程的补记或冻结标记、充电的 `active` 和 `partial`、索引的 `phase` 和 `energy.coverage`，跳过缺端点或不完整的 SOC 换算。定位权限不影响以上计量字段。

旧接口或来源不明时可缺省 `energy_source`。旧版 `energy_basis=estimated` 也包括功率积分，不能据此直接按容量重算。索引已有 `energy.basis` 和 `energy.sources`，旧版兼容读取时应核对完整来源列表，未知来源保留原值。官方能耗统计、手填费用和原始记录独立于手机容量偏好。

### 大型车模包

服务在 `media/manifest` 声明 `packageDelivery: "chunks-v1"` 后，手机以 `vehicle_ref` 和 `delivery: "chunks-v1"` 请求 `media/packages`。每页返回 `transfer_id`、`offset`、`h5_size`、`src_size`、`modelParam` 和 `chunk`。按 H5、资源包的顺序拼接，每页最多 512 KiB 原始字节，传输时对当页做 Base64 编码。单个压缩包上限 32 MiB。后续请求加上 `transfer_id` 和已收到的总字节数作为 `offset`。以两包的总长度确定结束，勿将 Base64 字符数作为偏移。

每页检查授权、设备、车辆、顺序及传输标识。两包完整且各页长度与模型参数一致后才允许交给原有加载器。断点失效时丢弃未完成内容。HA 常规连接在同一授权 WebSocket 上读取续页，局域网模式逐页加密且只允许分片。独立 HTTP 服务单独限制续页速率。可用 [本地素材测试](../tools/check_package_media.py) 和 LeapMore 的 `tests/browser-backend-packages.mjs` 做跨端验证。

### 档案、版本升级与手机副本

- 手机校验响应中的档案身份、页码、记录版本、关联数量和采样引用。只有快照或增量全部成功后才更新游标。快照过期、服务重置或游标失效时，仅对这一档案重建一次。中断或拒绝访问时保留上次完整存储，明确撤权后停止读取其缓存。
- [升级演练](../tools/check_archive_upgrade.py) 加载 Git 基线与当前实现，按旧版、新版、回退旧版、再次升级的顺序打开同一临时数据库。比较车辆、来源、数据集、游标和分页的连续性。
- 手机导出的 `leapmore-history` 版本 1 使用 UTF-8，每行一个 JSON 对象，以 LF 结束。文件头记录版本、生成时间、迁移状态和是否含位置。采样序号从 1 开始。行程和充电的 `refs` 仅引用同文件序号。最后两行分别为数量摘要和前面所有行（含 LF）的 SHA-256。[离线核验器](../tools/check_history_export.py) 校验格式、摘要、完整性及关联。结果不能替代来源认证或服务备份。
- 跨授权的本机迁移单独由手机处理。源连接需主动授权复制，目标需核对本机迁移码、车辆及权限。临时包和迁移码都不发送至服务器。服务器授权及原始档案标识始终独立。

## 常见错误

| 代码 | 手机端处理 |
| --- | --- |
| unauthorized、history_only | 核对设备授权、码的有效期与用途。记录专用码在手机直连的「仅同步记录」中使用。 |
| upstream_auth、ha_auth | 分别在后端重新认证零跑或在手机重新授权同一 HA。 |
| forbidden、vehicle_unavailable | 复查共享、车辆归属、完整 VIN 和设备范围。禁止切到另一辆车重试。 |
| stale_state、expired、conflict | 重新取得车况与配置，核对时间和原回执后由用户决定。 |
| delivery_unknown、rate_limited | 查原请求结果或等待限流结束。禁止自动重放控车。 |
| archive_unavailable、cursor_expired、reset_required | 暂停同步、核对服务存储，必要时重建相应档案。 |
| unsupported、invalid_format、unavailable | 检查版本和参数，保留原直连或旧 HA 入口。 |

## 双仓复测

在 LeapToHA 根目录运行 `python tools/check_app_contract.py ../LeapMore/app --controls`。它调用实际 TypeScript 解析和指令构造代码，再由 Python 模拟服务执行。服务层测试位于 `tests/` 与 `server/tests/`。浏览器分别运行 LeapMore 中的 `browser-standalone.mjs` 和 `browser-standalone-ha.mjs`，后者加 `--records` 可验证手机直连加 HA 历史，加 `--lan --controls` 或 `--lan --records --sources` 可验证局域网控车与只读记录授权。所有样例均为模拟车辆。

## 手机合并诊断

`diagnostics/summary` 是可选的只读操作，只接受 `vehicle_ref`。通过设备凭证和当前车辆列表复核共享关系与授权，等待期间重新检查设备权限。不会提交指令、申请或续签钥匙、开启前台提速或主动读车。云端核验超时或不可用时只返回当前设备自己的近期请求和固定状态码。旧服务不支持时客户端仍能导出手机报告。

- 版本 1 返回 `version`、服务器时间 `at`、`historyOnly`、`check` 及 `recent`。每条记录包括请求类型、阶段、累计毫秒数和固定结果码。手机按相邻阶段计算各自耗时，单独记录本次往返耗时。耗时不能当作车辆动作确认。
- 完整连接可获得 `polling`。具有蓝牙资格查询权限时返回 `bluetooth`，包括本机权限、安装登记和车门资格。具有有效里程权限时才返回 `recording`。历史专用设备只看记录相关状态和请求。
- 记录按服务进程、配对凭证、设备、车辆与授权范围隔离。最多保存 128 个范围，每个范围最多 17 条，仅返回最近 24 小时内的记录。重启清空。响应不携带原始日志、身份或车辆标识、车况正文、地址、位置、凭证、密钥或指令正文。

## 蓝牙钥匙授权

所有车型共用开通和原机续用流程。实际可用性由账号授权、车辆硬件、云端签发和近车认证共同决定。配对不会自动申请钥匙，升级不会替旧配对新增权限。 协议中的历史固定标识保留，便于原机续用。车型只用于选择与手机直连相同的初始参数。

新版后端为具备申请权限且登记安装公钥的手机提供 `backendAccess.keyDiscovery = "corebluetooth-v1"`。iOS 手机仅在首次申请的 `bluetooth/authorize` 中附带同值 `discovery`。服务端将选择绑定在一次性回执上。上游成功返回本车配置且未提供地址时，密封的激活信息可携带 `discovery` 标记，手机使用 CoreBluetooth 发现本车。响应车辆不符或地址损坏时仍拒绝。旧版本、Android 和所有续用保留既有流程，签名、配对、车端认证与设置确认均不变。

完整后端模式沿用协议标识 `paired-android-v1`，Android 和 iOS 测试版使用相同的公钥登记与回执格式。HA、魔搭和 Docker 共用这套实现。车端与零跑云的真实签发条件还需实车验证。这些操作名由 LeapMore 与个人服务约定，不能据此推定零跑支持第三方授权。

1. **配对**　发码人针对所选车辆明确授予 `state`、`control`、`bluetooth` 和 `bluetooth_key`。手机通过 Android Keystore 或 iOS 钥匙串生成安装密钥，在配对时登记公钥。历史专用连接、旧配对和仅查询授权不能申请。完整授权才可能在 `info.bluetooth_enrollment` 中看到协议名。按车能力以 `bluetooth/status` 为准。
2. **核验**　后端检查配对设备、当前零跑会话、车辆、角色、共享期限和门锁指令 110。状态查询不会申请或延期。按车返回 `delegation`、`grant_id`、`valid_until`、`door_access`、`enrollment` 和 `continuation`，只表示可尝试的操作。换机、换车、改绑或权限改变时不能沿用原回执。
3. **申请**　手机在用户确认后调用 `bluetooth/authorize`，提交 `vehicle_ref`、`request_id`、`grant_id` 和 `purpose`。用途只允许申请（首次或手动恢复）`enroll` 或原机续用 `continue`。返回用途、请求与授权引用、一次性 `receipt_id`、回执期限 `expires_at` 和授权期限 `valid_until`。时间为 UTC 毫秒，回执有效期最多 50 秒。超时必须重新核对状态。
4. **本机确认**　原生端向 `bluetooth/complete` 提交原请求字段、回执、`previous`、一次性接收公钥 `recipient` 和配对密钥签名 `signature`。后端复核授权，在首绑时使用已有零跑会话提交，手机不能指定上游地址、车架号或登录身份。只返回给目标安装的一次性加密响应 `sealed`。应用界面不接收原生凭据。后端不接收本机钥匙或近车蓝牙报文，手机不接收零跑登录会话。
5. **续用**　手机核对当前安装、同一车辆、账号和角色。本机曾经在 LeapMore 通过车辆确认的直连钥匙可申请续用。通过当前流程保存的待认证记录暂停后也可恢复，仍需完成近车认证。旧直连未确认记录、仅官方 App 持有的钥匙和其他手机的记录不能导入。续用不会调用首次签发。新版客户端在车辆声明 `backendAccess.keyValidity = "vehicle-v1"` 时，查询和申请均传 `validity = "vehicle-v1"`。后端使用真实共享截止时间，无期限时以 `253402300799000` 表示没有额外截止时间。短时回执仍需在 50 秒内使用。通过签名续用可将已有生效授权切换到车辆期限，查询本身不能延长授权。旧客户端沿用旧协议的 24 小时上限。明确撤权、共享到期或配对失效会暂停使用。离线期间可能无法收到撤权，无期限授权可能持续有效。
6. **异常**　每个服务实例、账号和车辆只登记一个目标安装。发出首次申请前，服务会在命令日志的独立表记录摘要与状态。成功或送达结果不明时阻止自动再发。请保留应用数据和服务端记录，在原机确认结果。不要删除日志、换机重试或把配对码放进反馈。只有车辆完成蓝牙认证后才可显示已连接。

申请时，若已有的同车配置或证书响应提供了明确的蓝牙协议版本或有效的距离标定，后端会在加密响应的 `activation` 内附带可选的 `protocolMinor`（8 或 9）和 `calibration`。两项可单独缺省。无效或矛盾的提示会被省略，明确的车架号冲突仍会阻止签发。这些提示不改变授权，不增加云端请求。原机续用不重新签发，旧版手机可以忽略新增字段。

### 本机缺少钥匙时手动恢复

- 手机覆盖升级并保留配对。仅在车辆返回 `backendAccess.keyRecovery = "manual-v1"` 时，手机可在 `bluetooth/status` 附加 `recovery = "manual-v1"`。旧请求保持原响应。旧表中的 `active` 和 `submitted` 记录继续有效。新记录区分提交、封装响应及续用，均不证明手机已保存或车辆已认证。
- 本机明确没有钥匙才显示「重新同步钥匙」。用户确认后，手机在 `bluetooth/authorize` 携带本次查询的 `recovery_id` 并选择 `enroll`。后端复核登记版本和一次性回执，沿用原生签名校验。申请冲突或中断后需重新检查，不能自动重发。正常续用不会签发新钥匙。
- 更换安装身份前，管理员须撤销原手机配对。新手机需要完整配对和本车钥匙申请权限。未能核实撤销时不允许转移。撤销无法即时通知离线手机。办理前请备好其他解锁方式，重新申请可能影响原钥匙。

对应实现见 [配对及回执](../custom_components/leapmotor/app_phone_keys.py)、[云端申请](../custom_components/leapmotor/app_phone_cloud.py) 与 [HA 适配](../custom_components/leapmotor/app_ha.py)。服务端可用 `python -m pytest -q tests/test_app_phone_keys.py tests/test_app_phone_cloud.py` 复测。手机端模拟步骤见配套 LeapMore 仓库的 `docs/backend-bluetooth.md`。早期 `issuer-v1` 接口仅保留实验回归。
