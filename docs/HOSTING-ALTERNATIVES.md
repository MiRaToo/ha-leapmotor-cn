# LeapMore 个人后端的托管备选

2026-12-19 核对。**继续优先验证[魔搭 Docker 模板](../server/STUDIO.md)。** 若免费实例休眠导致漏采，优先做 Cloudflare 云端试点。Vercel Hobby 的连续运行额度不足一个月。两者均只做了本地可行性评估，未创建云资源、连接账户或调用零跑服务，均不列为可部署后端。

| 方案 | 能做什么 | 主要限制 |
|---|---|---|
| Cloudflare Workers + Durable Objects | 本地验证了按车唤醒、SQLite 持久化和停采恢复。单车基准落在公布的免费额度内 | 需迁移后台运行方式和数据库，实地验证出站、精度、费用与隐私 |
| Vercel Cron | 定期检查服务健康、归档等低频任务 | 无法直接按 6 秒触发 |
| Vercel Daemons 测试版 | 可以评估用容器运行独立采集进程 | 需另建 HTTP 接口、外部数据库和跨实例协调，连续运行需考虑付费 |

## 复现本机实验

在 [experiments/hosting](../experiments/hosting/) 下执行。使用 Node.js 22.19.0 或以上，本次为 Node.js 26.14.0、Miniflare 5.20261216.0、workerd 1.20261216.1。仅依赖安装访问公共 npm 源。运行阶段通过 [Miniflare](https://developers.cloudflare.com/workers/testing/miniflare/writing-tests/) 启动本机回环服务，关闭遥测，拦截所有 Worker 出站请求，每次单独创建和清理临时数据库。无需平台 CLI、登录、密钥或真实数据。

```sh
cd experiments/hosting
npm ci --ignore-scripts --no-audit --no-fund
npm test
npm run model
npm run timing
```

- `npm test` 检查 11 项行为，包括取消、重启、重复和迟到响应、限流、无效车况、租约交接与费用公式。
- `npm run model` 在实际本地 Durable Object SQLite 里加速回放，读取 SQL 游标和数据库大小。仅推进虚拟时间，不发 HTTP 请求。闹钟次数按同一调度流程另算。
- `npm run timing` 同时启动两辆模拟车，63 秒内不轮询客户端，结束时读取两条时间线。[实验入口](../experiments/hosting/worker.mjs)只处理固定的模拟目标，不能提供给手机使用。

## Cloudflare 的采集生命周期

Worker 只负责分流。每辆模拟车由独立 Durable Object 保存采集状态和车况。每个对象只有一个闹钟，重复设置会替换原定时间。[官方闹钟语义](https://developers.cloudflare.com/durable-objects/api/alarms/)允许重复投递。未捕获错误从约 2 秒开始指数退避，最多重试 6 次。不能把指定的时间当成准点承诺。

1. 触发时用 [SQLite 同步事务](https://developers.cloudflare.com/durable-objects/api/sqlite-storage-api/)领取 8 秒采集租约，写入代次、序号和预定时刻。提前或重复唤醒不启动第二次读取。
2. 在外部读取前先设恢复闹钟。读取使用 [Fetch](https://developers.cloudflare.com/workers/runtime-apis/fetch/)，2.5 秒超时，禁止跟随重定向。测试桩只允许两个固定的 `.invalid` 模拟地址。返回的目标、车端时间和字段类型必须有效。
3. 回来后复核租约和代次。新帧、缺口和下一次计划同时落盘。车端时间作主键，重复时间不重复写入，过期响应不能覆盖新状态。随后把恢复闹钟改成下一次采样。停采或授权失效会取消闹钟。存储不可写、重试耗尽等故障仍需外部告警和修复。
4. 网络失败按 30、60、120、240、300 秒退避。429 进入 15 分钟冷却，间隔至少 120 秒。出发提速最长 10 分钟，短停快采 5 分钟，充电时退出短停快采。这里用合成信号近似[采集器](../server/collector.py)和[轮询规则](../custom_components/leapmotor/api.py)，未覆盖完整行程识别。

**验证结果。** 两轮本机实际计时各 63 秒，均记录行驶 11 帧、驻车 2 帧。首轮行驶间隔 6,000–6,002 毫秒，驻车间隔 60,001 毫秒，触发偏差 0–2 毫秒。第二轮分别为 6,000–6,007 毫秒、60,013 毫秒、0–13 毫秒。另一次测试完整关闭并重建运行时，保留 SQLite 目录，未发起客户端唤醒，行驶车的第二个闹钟仍触发。虚拟跳过 72 小时只记录缺口和恢复后的新帧。七天加速回放得到 17,640 帧。以上均无法证明真实云端连续运行 72 小时或一周。

## 读写量和存储

单车每天两段各 1 小时驾驶，6 秒一次共 1,200 次。停放 22 小时，60 秒一次共 1,320 次。合计 **2,520 次/日，75,600 次/30 天**。出发信号仍需等下一次驻车采样才能发现。基准不含额外提速、重试、手动刷新、控制或同步。以下均按单车单日统计，最后一列为单日数据库增长的线性外推。

| 合成场景 | 采样次数 | 保存帧 | SQL 读行 | SQL 写行 | 加上闹钟的写行预算 | 增长 MiB/30 天 |
|---|---:|---:|---:|---:|---:|---:|
| 最小帧和一个时间索引 | 2,520 | 2,520 | 15,120 | 10,080 | 15,120 | 4.69 |
| 停车上报每十分钟才变化 | 2,520 | 1,332 | 13,932 | 7,704 | 12,744 | 2.58 |
| 每趟前后各 5 分钟快采 | 2,700 | 2,700 | 16,200 | 10,800 | 16,200 | 5.04 |
| 每帧再加 1 KiB | 2,520 | 2,520 | 15,120 | 10,080 | 15,120 | 100.31 |
| 每帧再加 4 KiB | 2,520 | 2,520 | 15,120 | 10,080 | 15,120 | 333.75 |

最小帧只有上报、计划、触发和收到时间、行驶标记及电量。额外空间用同样大小的零值 BLOB 测试 SQLite 分页。初始库 20,480 字节已扣除。七天最小帧净增 1,122,304 字节。实际档案还要计入加密、轨迹、摘要、索引、授权、控制回执、删除和备份，不能用最小帧推断完整服务容量。

一次正常采样有两次调度状态写入、新帧和时间索引各一行。[索引会增加写入量](https://developers.cloudflare.com/d1/platform/pricing/)。[Durable Objects 计费](https://developers.cloudflare.com/durable-objects/platform/pricing/)还将每次 `setAlarm` 计为一行，本实验每轮两次，基础预算 453,600 行写入/30 天。按日免费 100,000 行写、500 万行读、100,000 次对象请求和 13,000 GB-s 计算，单车基准写入占 15.12%。六车为 90,720 行，七车为 105,840 行，还未计算其他写入。免费额度由账号共享。

**存储先按单车 1 GB 警戒。** [限制页](https://developers.cloudflare.com/durable-objects/platform/limits/)总表列出 10 GB，满盘错误说明进一步区分免费单对象 1 GB、付费 10 GB，免费账号总计 5 GB。每帧额外 4 KiB 时单对象约三个月就需处理容量问题。应在满盘前告警、归档并按策略删除，删除也消耗写入额度。

**执行时间和费用。** 闹钟执行计入对象请求，模拟读取按每次一次出站估算。对象按 128 MB 分配和活跃墙钟时间计费。若每次活跃 1 秒且其余时间[可休眠](https://developers.cloudflare.com/durable-objects/concepts/durable-object-lifecycle/)，约 315 GB-s/日。若持续不可休眠则约 10,800 GB-s/日，两车就超过免费时长。另计手机 API 和账户续期。按[Workers 价格](https://developers.cloudflare.com/workers/platform/pricing/)，免费入口每天 100,000 次、每次 10 ms CPU，出站子请求不另算入口请求。付费账户最低 5 美元/月，对象套餐含每月 100 万请求、400,000 GB-s、5,000 万行写和 5 GB-month 存储。未测云端 CPU、实际账单或真实上游调用数。

## Vercel 的执行窗口和成本

[Cron 限制](https://vercel.com/docs/schedules/cron-jobs/usage-and-pricing)规定 Hobby 每项任务最快每天一次，按 UTC 小时内择时运行。Pro 和 Enterprise 最快每分钟一次。每次触发只读一帧时，两小时驾驶最多约 120 帧，距 1,200 帧差 1,080 帧。若改成每分钟启动一段循环，还要解决函数交接、重复启动、执行超时和共享存储。没有验证这一方案。

[Daemons 测试版](https://vercel.com/docs/daemons)可由 Dockerfile 启动后台进程。新部署上线时新旧实例可能交叠，应响应 `SIGTERM`，停止领取新任务，在宽限期内收尾。[平台限制](https://vercel.com/docs/daemons/limits)包括不接受外部 HTTP/TCP 入站、没有持久本地卷、无法自动扩缩和预览部署。默认 2 GiB，最低 1 GiB。应用需拆为独立采集进程和 Functions 或 Services 提供的 API，通过[外部事务数据库](https://vercel.com/docs/storage)协调。

[本地交接测试](../experiments/hosting/daemon.test.mjs)用两个独立 SQLite 连接模拟共享数据库。新实例须等旧租约过期，旧实例迟到写入被拒绝，同车同上报时间只落一帧。单独打开新空库时历史为空。该实验没有运行 Vercel 容器。正式迁移还需验证数据库端时间、事务隔离、租约续期、故障重连、账号级单次续期、跨区域延迟及迁移回退。

Hobby 团队总共每月 5 小时 Active CPU 和 420 GB-h Provisioned Memory，任一耗尽就会停止 Daemons，直到下一个 UTC 月或升级。等待期间仍计内存。[专属单价](https://vercel.com/pricing)按 Daemons 栏计算，内存每 GB-h 0.0212 美元起，CPU 每小时 0.128 美元起。下表按一实例跑 30 天、75,600 次采样，每次假设 10 ms CPU，共 0.21 CPU-h。假设单人 [Pro 月费](https://vercel.com/docs/plans/pro-plan) 20 美元、20 美元使用抵扣全部可用，表中均为美元。

| 实例 | 仅按内存推算 Hobby 最多运行 | 30 天内存用量 | 内存费 | 含假设 CPU 的用量费 | 计入 Pro 月费与抵扣 |
|---|---:|---:|---:|---:|---:|
| 1 GiB | 17.5 天 | 720 GB-h | 15.26 | 15.29 | 20.00 |
| 2 GiB | 8.75 天 | 1,440 GB-h | 30.53 | 30.55 | 30.55 |

以上仅为起价情景。其他项目占用、[API 函数](https://vercel.com/docs/functions/usage-and-pricing)、外部数据库和备份、构建、流量及税费需另算。实际 CPU 也包括加密和处理响应，外部数据库价格取决于提供商、区域、容量和连接方式。

## 继续试点前的差距

1. **现有 Python 进程需要适配。** [服务存储](../server/storage.py)依赖 SQLCipher、本地文件和单实例锁。[Python Workers](https://developers.cloudflare.com/workers/languages/python/how-python-workers-work/)使用 Pyodide 与 WebAssembly。当前实验仅验证 JavaScript 调度及 SQLite，尚未迁移 Python 依赖、账号会话、密文存储和备份。Vercel 也不能把本地文件当作唯一数据源。
2. **需要补齐协议和权限。** 两个平台均未接入真实登录、短信、令牌轮换、车辆和设备授权、蓝牙首绑、控车或回执、历史同步及行程充电算法。采样去重只能保护采集写入。控制仍需独立校验设备、车辆、动作、时限、请求编号及回执，未知结果禁止自动重发。
3. **需要在线验证。** 经授权后先用无敏感信息的模拟实例核查平台准入、区域和数据驻留、真实出站 DNS/TLS、超时和上游限流。Cloudflare 的[位置提示](https://developers.cloudflare.com/durable-objects/reference/data-location/)不能保证指定区域。单独记录触发偏差、协议时延、冷启动、失败率、CPU、计费行数与存储增长。最初至少 72 小时不打开 App、不外部保活，再跑一周，覆盖多次出发、短停和充电，以及重启、卷重建和备份恢复。通过后再单独申请真实账号的读车验证。
