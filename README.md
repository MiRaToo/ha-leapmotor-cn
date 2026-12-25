<p align="center">
  <img src="docs/images/logo.png" alt="零跑汽车 Home Assistant 集成" width="112">
</p>

<h1 align="center">零跑汽车 Home Assistant 集成</h1>

<p align="center">
  在 Home Assistant 中查看零跑车辆状态、使用远程车控，并通过仪表盘卡片查看行程、能耗、充电和 3D 车模。
</p>

<p align="center">
  <a href="https://github.com/MiRaToo/ha-leapmotor-cn/releases/latest"><img alt="集成版本 v0.4.2" src="https://img.shields.io/badge/%E9%9B%86%E6%88%90%E7%89%88%E6%9C%AC-v0.4.2-brightgreen.svg"></a>
  <a href="LICENSE"><img alt="License" src="https://img.shields.io/badge/license-AGPL--3.0-blue"></a>
  <img alt="Home Assistant" src="https://img.shields.io/badge/Home%20Assistant-2024.11%2B-41BDF5?logo=homeassistant&logoColor=white">
</p>

这是一个非官方的 Home Assistant 自定义集成。集成通过零跑云端接口登录，提供车辆实体、行程与能耗记录，以及六张可直接加入 Lovelace 仪表盘的卡片。项目与零跑汽车及其关联公司无隶属、合作或背书关系。

当前集成版本为 **v0.4.2**。[查看本次更新说明](docs/releases/v0.4.2.md)

代码托管：[GitHub](https://github.com/MiRaToo/ha-leapmotor-cn) · [GitCode 同步仓库](https://gitcode.com/MiraRato/ha-leapmotor-cn)。日常更新以 GitHub 为准，GitCode 通过仓库镜像自动同步代码、分支和标签。

## 魔搭免上传部署

**已经有自己的空间？** 请看[如何更新魔搭创空间里的 LeapMore 后端](docs/STUDIO-UPDATE.md)，无需再次复制。

**[打开部署模板，生成密文](https://modelscope.cn/studios/Sumitt/leapmore-backend)** · [已有密文，直接复制创空间](https://modelscope.cn/studios/fork?target=Sumitt/leapmore-backend)

> **先把「公开」改成「非公开」。** 魔搭复制页可能沿用公开模板的可见性。请确认所有者是自己的账号，再填写密文。

1. 登录魔搭，打开模板，点「生成两份密文」。将数据密钥和管理员密文分别备份，刷新页面后无法找回。
2. 点「复制到我的魔搭」或空间顶部的「复制」。取一个英文名，选**非公开、Docker、免费 CPU**，把两份密文填到同名的密文变量，核对费用后点「复制创空间」。无需下载或上传源码。
3. 等自己的空间显示「运行中」，在「内容」页用管理员密文解锁。默认是模拟车辆。确认空间非公开且有车主授权后，将运行变量 `LEAPMORE_SIMULATE` 设为 `0` 并重启，用零跑子账号登录一次。独立后端 0.4.1 起，有里程权限的新车默认开启记录，可在管理台逐车关闭。
4. 点「配对新手机」并复制配对链接。在支持个人后端的 LeapMore 选择「连接个人后端 → 魔搭」，粘贴链接，再单独填写自己的[魔搭只读令牌](https://modelscope.cn/my/settings/token)。手机无需再登录零跑。已用手机登录的用户也可只同步记录。

公开模板没有车辆或管理接口。令牌能读取你账号下的其他资源，只填在自己的手机上。免费资源可能休眠，期间会漏记，请定期备份。[完整教程与排查](server/STUDIO.md) · [自管 Docker](server/DOCKER.md)

## 功能

| 区域 | 能力 |
|---|---|
| 车辆控制 | 车门锁、后备箱、车窗、寻车、空调、座椅加热与通风、方向盘与后视镜加热、电池预热、健康充电和预约充电。可用控件按车辆实际能力显示。 |
| 车辆状态 | 位置、电量、续航、充电、空调、车门车窗与天窗、车载冰箱、车内温度和轮胎压力；增程车型显示燃油相关数据。 |
| 行程与能耗 | 本机记录行程轨迹、里程和电量变化；提供每日能耗、近期统计与图表。 |
| 充电 | 本地充电记录与官方「充电记录」（充入电量、次数、年度统计）对照、充电与行驶能耗图表、交流峰谷价和多时段电价、直流分时价，以及单次价格修正。 |
| 车机工具 | 预约充电与预热、发送目的地、全景壁纸上传、高德地图搜索和多投影面车衣。 |
| 3D 车模 | 可旋转的整车模型、车漆与背景设置、车型素材采集，以及可导出的诊断信息。 |

### Lovelace 卡片

安装集成后，六张自带卡片会自动注册：

| 卡片 | 用途 |
|---|---|
| <code>custom:leapmotor-control</code> | 车辆状态、远程控制、空调、充电、轮胎和 3D 车模 |
| <code>custom:leapmotor-map</code> | 车辆位置与地理围栏 |
| <code>custom:leapmotor-trips</code> | 行程记录、轨迹和趋势 |
| <code>custom:leapmotor-energy</code> | 每日里程与能耗 |
| <code>custom:leapmotor-lastweek</code> | 近期能耗拆分 |
| <code>custom:leapmotor-metrics</code> | 自定义数据卡，可添加多张卡并分别选择指标 |

卡片提供玻璃拟态、轻阴影、新粗野主义、极简扁平和孟菲斯五种界面风格，默认使用玻璃拟态；风格设置在卡片间保持一致。自定义数据卡支持车辆状态、行程统计和 Home Assistant 实体数据，每张卡独立保存所选内容。卡片配置示例见[仪表盘与卡片说明](docs/dashboard.md)。

控制卡片的设置中可切换“自动 / 3D”与“仅 2D”；2D 外观可按商城车型、年款、能源、配置和颜色选择，并调整车图大小。“隐藏卡片外框”默认关闭，开启后去掉卡片最外层的边框和阴影，保留内部子卡片效果。

T03 车况读取提供[尝试性兼容与验证说明](docs/T03-COMPATIBILITY.md)，仍需中国版车主验证；其它车型继续使用原有车况链路。

## 安全接入建议

建议使用单独的零跑子账号接入。零跑云同一账号通常只允许一个活跃登录，而集成需要持续轮询；使用主账号可能影响官方 App 的登录状态。

1. 在官方 App 中通过“车辆共享”邀请子账号，并由子账号接受邀请。
2. 在 Home Assistant 中使用子账号手机号和短信验证码完成登录。
3. 只在本人拥有或获得车主明确授权的车辆上使用远程控制。

## LeapMore 个人后端（试用）

建议配合 [LeapMore 0.2.2](https://github.com/MiRaToo/LeapMore/releases) 使用。通过 100.x 等自定义 IPv4 网段进行 HA 局域网 HTTP 加密配对时，需要同时升级 App 和集成。自管 Docker 的零跑短信登录在[后端管理网页](server/DOCKER.md#在网页用短信验证码登录)完成。模拟环境不显示手机号。手机只需填写个人后端地址和一次性配对码。

有 HA 时可让手机[按车配对现有集成](docs/LEAPMORE-HA.md)。没有 HA 时可在本机用 [Docker 或魔搭创空间模板](docs/LEAPMORE-STANDALONE.md)运行独立服务。两者共用车辆接口。请在一处管理同一零跑子账号的登录与续期，避免会话冲突。

首次完整连接默认勾选车辆支持的权限，配对后可按车、按设备调整远程控制、定位和媒体。钥匙需要在支持的手机上确认申请。只需要后端记录时，保留 LeapMore 手机登录，在「我的 → 记录同步 → 仅同步记录」连接 HA、魔搭或 Docker。控车和蓝牙仍走手机直连。需要历史轨迹时请在后端为仅记录码单独允许位置。

手机可以继续直连，也可以只同步记录，或由后端负责车况和控车。新接口默认关闭，独立模板默认模拟。在可信家庭网络或虚拟组网中，使用 HTTP 直连的 HA 可在选项中生成局域网加密长码。手机无需输入 HA 令牌，管理网页和长码仍需可信网络。[蓝牙钥匙](docs/LEAPMORE-HA.md#蓝牙钥匙)支持由已配对的手机发起首绑和原机续用，仍需零跑云与车辆实测。自动签到仅在手机直连模式提供。魔搭实际常驻和数据持久性仍待验证。[其他托管方式的实验结果](docs/HOSTING-ALTERNATIVES.md)另列。

## 安装

### 1. Marketplace 安装（推荐）

适用于 Home Assistant Core 2026.11 及更新版本。

1. 打开「设置 → 应用市场（Marketplace）」，搜索 `ha-leapmotor-cn`，打开「零跑汽车」条目并点击「安装」。
2. 默认下载源为 GitHub。如果加载目录或下载安装包失败，可在应用市场右上角「⋮ → 下载源」中选择「非官方中国中继」（中国社区提供），点击「提交」后重新搜索并安装。只选择你信任的下载源。详见 [Home Assistant 下载源说明](https://www.home-assistant.io/integrations/marketplace/#download-source)。
3. 安装后按配置向导登录。若系统提示重启，先按提示重启；如果没有弹出向导，前往「设置 → 设备与服务 → 添加集成」，搜索「零跑汽车」。

### 2. 手动安装

没有应用市场，或暂时搜索不到项目时，可手动安装。

1. 从 [GitHub Releases](https://github.com/MiRaToo/ha-leapmotor-cn/releases/latest) 下载发布版源码压缩包，或从 [GitCode 同步仓库](https://gitcode.com/MiraRato/ha-leapmotor-cn) 下载对应版本的源码并解压。
2. 将解压后的 `custom_components/leapmotor` 目录复制到 Home Assistant 配置目录下的 `custom_components/`，确保最终路径为 `/config/custom_components/leapmotor/`（以实际配置目录为准）。
3. 重启 Home Assistant，前往「设置 → 设备与服务 → 添加集成」，搜索「零跑汽车」并完成登录。

安装后会创建车辆设备及对应实体。卡片资源由集成自动注册；在仪表盘中添加相应的自定义卡片即可。详细步骤见[接入指南](docs/SETUP.md)与[部署说明](docs/DEPLOY.md)。

> **旧版本升级提示**：从 v0.3.6 或更早版本升级后，如果没有在仪表盘中手动引用旧卡片文件，可以删除遗留的 `/config/www/leapmotor-card/` 目录；集成已不再使用或更新该目录。

## 配置与数据

集成选项可在“设置 → 设备与服务 → 零跑汽车 → 配置”中调整，包括轮询间隔、电池可用容量、轨迹存储上限和能源类型。高德地图 Web Key 与车机工具的使用方法见[预约与车机工具](docs/vehicle-tools.md)。

行程摘要、轨迹、充电账本和官方充电记录缓存保存在 Home Assistant 本机。本地充电账本会保存本次驻车充电期间的首个有效坐标，只有获得定位权限的配对设备才能通过 LeapMore 读取充电位置。官方充电记录缓存只保存时间、类型、电量与年度汇总，不保存充电位置。车辆状态和车控请求通过零跑云端接口传输。本项目不提供零跑官方云服务。

## 文档

完整索引见[文档目录](docs/README.md)。

- [接入指南](docs/SETUP.md)
- [仪表盘与卡片](docs/dashboard.md)
- [行程记录](docs/trips.md)
- [充电记录与电费](docs/charging.md)
- [预约与车机工具](docs/vehicle-tools.md)
- [车型能力与素材](docs/vehicle-capabilities.md)
- [3D 车模诊断](docs/3D-TROUBLESHOOTING.md)
- [云 API 协议说明](docs/PROTOCOL.md)
- [HA / App 原始数据同步协议 v1](docs/APP-DATA-SYNC-V1.md)
- [HomeKit 与语音平台](docs/homekit.md)

## 致谢

本项目的部分协议实现与资料，参考并借鉴了以下开源项目：

- [ProtossBlaster/leapmotor-mate](https://github.com/ProtossBlaster/leapmotor-mate)
- [kerniger/leapmotor-ha](https://github.com/kerniger/leapmotor-ha)
- [markoceri/leapmotor-api](https://github.com/markoceri/leapmotor-api)

## 免责声明

**请在使用前完整阅读本节。继续安装或使用本项目，即视为你已知悉并接受以下全部内容。**

- **个人项目**：本项目由个人开发者出于自用与学习目的编写，**不是零跑汽车官方产品**，
  与零跑汽车及其关联公司无任何隶属、合作或背书关系，也未获得其授权或认可。
- **风险自负**：本项目需要你在 Home Assistant 中保存账号会话与**车辆操作密码**，
  并向零跑云下发真实的车辆控制指令。**使用本项目所产生的一切后果，由使用者自行承担** ——
  包括但不限于车辆状态异常、账号被限制或封禁、数据丢失、违反平台服务条款等。
  请先确认你清楚每条指令会对车辆做什么，**不要在不确定的场景下远程操作**。
- **接口可能失效**：本项目依赖零跑云端接口。零跑随时可能调整接口、
  签名方式、权限策略或风控规则，届时集成的**部分或全部功能可能失效**，
  作者无法保证持续可用，也没有义务为此提供支持或更新。
- **使用限制**：请仅在你**本人所有或获得车主明确授权**的车辆上使用本项目。
  **禁止**用于商业用途、批量或自动化滥用、规避平台风控，以及任何违反法律法规的用途。
- **无担保**：本项目按“现状（as is）”提供，不附带任何明示或暗示的担保，
  包括但不限于适销性与特定用途适用性；作者不承担任何直接或间接损失的赔偿责任。
- **第三方权利**：本项目涉及的第三方品牌、商标、服务名称与图标 ——
  包括零跑 / Leapmotor 的名称与商标、随项目使用的车型外观图素材、高德地图瓦片服务、
  Home Assistant 等 —— **均归各自权利人所有**。本项目仅在“标识与说明”的范围内引用，
  不主张任何相关权利；若权利人认为使用不当，请联系作者删除。
- **合规提醒**：请遵守你所在地区的法律法规以及零跑汽车的用户协议与隐私政策。
  因使用本项目而与第三方产生的纠纷，由使用者自行解决与承担。

## 许可证

[GNU AGPL-3.0](./LICENSE)
