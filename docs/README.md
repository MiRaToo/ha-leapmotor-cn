# 文档索引

首次安装从 [接入指南](SETUP.md) 开始；安装方式见 [部署说明](DEPLOY.md)，卡片配置见 [仪表盘与卡片](dashboard.md)。

## 安装与使用

| 文档 | 内容 |
|---|---|
| [接入指南](SETUP.md) | 账号准备、登录、会话与常见问题 |
| [部署说明](DEPLOY.md) | HACS、手动安装与独立进程运行 |
| [LeapMore 接入 HA](LEAPMORE-HA.md) | 按车授权、设备配对、旧版兼容、缩小权限和撤销 |
| [LeapMore 独立服务](LEAPMORE-STANDALONE.md) | 无 HA 部署、魔搭与 Docker、模拟验证、备份、迁移和回退 |
| [魔搭空间更新教程](STUDIO-UPDATE.md) | 旧空间首次升级、管理台更新、保留配对、检查结果和回退 |
| [LeapMore 车辆协议](LEAPMORE-PROTOCOL.md) | 车辆授权、记录用途、采集状态、回执和增量同步 |
| [托管可行性](HOSTING-ALTERNATIVES.md) | Cloudflare 和 Vercel 的采样、存储和费用实验 |
| [仪表盘与卡片](dashboard.md) | 六张卡片、界面风格与配置示例 |
| [充电记录与电费](charging.md) | 充电记录、分时电价、数据精度与限制 |
| [预约与车机工具](vehicle-tools.md) | 充电/预热预约、目的地、高德 Key、全景壁纸与本机车衣 |
| [行程记录](trips.md) | 采样、轨迹、存储与常见问题 |
| [地理围栏与自动化](geofence.md) | 区域、距离及自动化示例 |
| [HomeKit 与语音平台](homekit.md) | HomeKit 桥及 Google/Alexa 接入 |

## 能力与故障排查

| 文档 | 内容 |
|---|---|
| [车型能力与素材](vehicle-capabilities.md) | 能力标签、素材来源与已知验证范围 |
| [3D 车模排查](3D-TROUBLESHOOTING.md) | 收集诊断信息、协助排查及样本处理说明 |

## 开发参考

| 文档 | 内容 |
|---|---|
| [开发指南](DEVELOPMENT.md) | 代码结构、实体与指令扩展、构建、测试和调试 |
| [云 API 协议](PROTOCOL.md) | 已确认的接口、签名、信号与指令约定 |
| [HA / App 原始数据同步协议 v1](APP-DATA-SYNC-V1.md) | 逐条同步、完整采样、车辆隔离、游标与旧数据边界；待 App 联调 |
| [App 逐日能耗 v1](APP-DAILY-ENERGY-V1.md) | `leapmotor/energy/daily` 的 v1 契约与能力声明 |
| [App 充电历史 v1](APP-CHARGING-HISTORY-V1.md) | `leapmotor/charging/records/v1` 的分页、游标与幂等约定 |
| [App 数据同步 membership v1](APP-DATA-SYNC-MEMBERSHIP-V1.md) | 多车隔离、成员加入/离开与车辆列表契约 |

## 文档维护约定

公开文档保留当前使用方法、稳定技术结论和必要限制。开发日志、交接、实验记录、审核记录、发布工作流及改造方案使用 `PRIVATE-` 文件名前缀，由 `.gitignore` 统一忽略，只在本地维护。公开文档不链接这些内部文件。

Git 忽略规则不会自动移除已经跟踪的文件；将已有公开文档转为内部文档时，需要同时检查其 Git 跟踪状态。
