# Hostless 云端候选版本：审计、配置与切换

核查日期：2026-12-03（北京时间）。基线：上游及 fork 的 main，
`b00ebf8ae009556959917bdc802a8ed202e28d1e`，桥接 0.5.0。
开发分支：`codex/hostless-durable-runtime`。

**这是已做本地验证的候选版本，不是已完成的云端部署。** GitHub 连接器
写入返回 403，已通过本人登录的网页创建独立远端分支。Hostless 已登录核查；
数据库经本人明确授权缩至 0.2 vCPU / 256 MB，并启用 Session 连接池，
状态 Healthy，实际引擎版本已验证为 PostgreSQL 18.7。未覆盖 main、修改
真实微信绑定或订阅、读取凭据或进行付费变更。

## 1. 免费可行性结论

官方旧共享额度为 0.5 vCPU / 1024 MiB / 512 MiB。2026-12-10 预告的新
Free 额度为 **0.3 vCPU / 512 MiB / 512 MiB**，采用硬限制，没有超额计费。
既有账户的适用日由其 Plan 页面及已保存的账期决定，不能把 12 月 10 日当作
所有旧账户的统一切换日。该账户 Billing 实际显示下次周期于 **2027-01-03**
开始，当前周期费用 $0、无支付方式、余额 $0；切换规则为发布后首次续期。
不要为了容量选择 Lite 或添加支付方式。

| 资源 | CPU | 内存 | 持久存储 |
|---|---:|---:|---:|
| PostgreSQL 18，已保存并 Healthy | 0.2 vCPU | 256 MiB | 512 MiB |
| 桥接应用，固定一个实例 | 0.1 vCPU | 256 MiB | 0，使用数据库 |
| 合计 | **0.3 vCPU** | **512 MiB** | **512 MiB** |

数据库通用文档和该账户实际界面均允许 0.2 vCPU / 256 MB，缩容已完成。
部署前仍必须在账户页面确认数据库 Running / Healthy、合计费用 $0、
自动存储扩容关闭、无其他占用、无自动预览副本。任一条件不成立就停止部署。
配置容量恰好用满新额度，不再添加独立 worker、cron、磁盘、预览环境。

“Always on”也不等于永久免维护。Hostless 已公布但尚未启用的清理规则
可能暂停没有应用 HTTP 流量的免费 App；健康探测不算使用，微信的出站轮询
也不能被擅自当作入站 HTTP 访问。上线时核查该规则实际启用情况。若它已
适用于本账户，应评估将同一镜像作为**独立 Worker 替代 App**，而不是添加
第二个进程来制造流量。Worker 文档排除了按 HTTP 流量判闲置的规则。
这一未来规则和套餐变化意味着目前不能保证永久零成本、永不暂停。

## 2. 原项目持久化审计

| 数据 | 原实现 | 丢失的影响 | 云端处理 |
|---|---|---|---|
| subscriptions | probe.sqlite | 回调 URL、签名轮换、到期信息丢失 | PostgreSQL 原值保存 |
| pings | probe.sqlite | 事件稳定 ID、尝试次数、投递状态丢失 | PostgreSQL，提交后才做网络 I/O |
| weixin_accounts | probe.sqlite | owner、机器人令牌、游标、认证状态丢失 | PostgreSQL，禁止变更 owner |
| weixin_peers | probe.sqlite | 最新 context_token 丢失，回复无法发送 | 与入站消息和游标在一个事务更新 |
| weixin_inbox | probe.sqlite | 私信和入站去重身份丢失 | PostgreSQL，稳定主键 |
| weixin_outbox | probe.sqlite | final/ack 槽位和不确定发送记录丢失 | PostgreSQL，保留 sending→delivery_unknown |
| weixin_attachments | SQLite 元数据 + attachments/ 文件 | 元数据可能显示可读但字节已丢失 | 元数据及 64 KiB BYTEA 块同事务持久化 |
| weixin_uploads | SQLite 元数据 + outgoing/ 文件 | 上传偏移与文件不一致，重启无法续传 | 文件块与 received 偏移同事务提交 |
| worker.lock | fcntl 本地文件锁 | 只能防同目录实例 | 原锁保留，另加数据库 session advisory lock |
| profile、health URL、heartbeat | runtime/ | 启动配置/诊断缺失 | /tmp 重建；profile 只引用环境变量 |
| 登录过程 JSON、二维码 | 临时私有文件 | 未完成扫码需重新开始 | 不作为既有绑定迁移的必要状态 |
| 诊断日志 | JSONL 持续追加 | 临时磁盘增长 | 256 KiB 轮转，只记录固定错误类别 |
| Runtime API key | 私有文件引用 | 无法连接 Tunnel | Hostless runtime secret 引用，不进镜像 |

原来所有 Store 共用一个 SQLite connection 和 RLock；SQL 包含 WAL、PRAGMA、
sqlite_master、隐式 rowid、qmark 参数、INSERT OR IGNORE / REPLACE。
本版本显式替换 upsert、列出无列名 INSERT 的字段，隔离元数据查询，给需要
稳定顺序的 PG 表增加 identity rowid，REAL 映射 double precision，指定 UTF-8。
SQLite 默认路径和 Termux 安装流程保留；本地不需要安装 PG 驱动。

## 3. A / B / C 方案比较

| 路线 | 开发成本 | 一致性与重启 | 安全与资源 | 结论 |
|---|---|---|---|---|
| A：可选 PostgreSQL 后端 | 中等；SQL 方言边界、媒体块、迁移工具 | 原子保存游标、队列、回复槽和文件块；无定期备份窗口 | 一个数据库连接；TLS verify-full；已有数据库可复用 | **采用，仍需账户和云端验收** |
| B：保留 SQLite，远程保存快照/WAL | 初看改动小，可靠实现成本高 | 定期上传会丢失最近承诺；逐提交复制还需 fencing、冲突和文件事务 | 同样需要远程存储；全快照放大流量，媒体仍须另外保存 | 不采用异步快照冒充可靠持久化 |
| C：原 SQLite + 平台持久卷 | 代码修改最少 | 本地事务自然保留 | 平台磁盘最小 1 GiB，新 Free 只有 512 MiB；当前还有支付资格要求 | 不满足当前零成本条件 |
| C：对象存储或临时缓存 | 需额外适配 | 缓存会清空；对象存储不能直接提供 SQLite 文件锁语义 | 新 Free 不提供对象存储实例 | 不采用 |

媒体总缓存继续共享 128 MiB / 7 天，单文件 20 MiB，块 64 KiB。数据库消息
历史和去重记录不会被自动删除，需维护容量。pg_database_size 不包含整个
集群的 WAL、系统文件和平台日志；512 MiB 是配置上限，不是无限历史。
safe-status 给出数据库大小与 256 MiB 警戒提示，最终看 Hostless 实际磁盘指标。
不开自动扩容，也不通过删除去重记录来隐瞒容量问题。

## 4. 可以填写的应用配置

| 字段 | 值 |
|---|---|
| App Name | dotswechat |
| Repository | 本人的 fork：zhang031355-tech/dots-wechat-bridge |
| Deploy Branch | 审查阶段用 codex/hostless-durable-runtime；通过后再决定合并 main |
| Runtime | Docker / Custom（若 UI 要求语言选 Python 3.12；实际由镜像定义） |
| Framework | Other / None，以实际可选项为准 |
| Build System | Docker |
| Working / Build Context Directory | / |
| Dockerfile Path | Dockerfile |
| Build Command | 留空；RUN 步骤已在 Dockerfile 定义 |
| Post Build Command | 留空；禁止在 build 阶段连接真实数据库 |
| Start Command | python /app/scripts/cloud-entrypoint.py |
| CPU min / max | 0.1 / 0.1 vCPU |
| Memory min / max | 256 / 256 MiB |
| Replicas min / max | 1 / 1 |
| Health Check | HTTP /readyz，30 秒；使用平台注入的 PORT |
| Redeploy order | **Stop the old copy first** |
| Storage | No disk |
| Automatic previews | 关闭，防止副本和额度冲突 |
| Restart | 使用平台失败重启机制；不在容器里运行 systemd |
| Persistent strategy | PostgreSQL 为权威数据；/tmp 仅为可重建缓存 |

HTTP 健康端点只返回 ok/unavailable，不公开 Tunnel 管理界面或 MCP 接口。
Tunnel 健康监听保留 127.0.0.1；公共健康返回后台缓存值，避免超过 Hostless
一秒探测超时。健康意味着进程、数据库操作心跳及 Tunnel 就绪，不表示
微信事件已被 Dot 处理或消息已送达手机。

| 环境变量 | 用途 | Secret |
|---|---|---|
| CONTROL_PLANE_TUNNEL_ID | 复用现有 Tunnel ID，不创建新 Tunnel | 可按秘密保存 |
| CONTROL_PLANE_API_KEY | 本人现有专用 runtime key，Tunnels Read + Use | **是** |
| BRIDGE_DATABASE_URL | PG 连接串，从数据库界面直接填入，sslmode=verify-full | **是** |
| BRIDGE_CALLBACK_HOSTS | connectors.api.openai.com，精确主机名 | 否 |
| BRIDGE_STATE_SEED | 首次导入私密状态，见下一节；不是代码或共享文件 | **是，一次性** |
| BRIDGE_ACTIVATE | 正式切换时才设 1；未设置时拒绝启动真实实例 | 否 |
| BRIDGE_PREFLIGHT | 云端预检时设 1，不启动 Tunnel 或微信轮询；正式切换前移除 | 否 |
| BRIDGE_RUNTIME_DIR | /tmp/dotsbridge（默认） | 否 |
| PORT | 由平台注入；代码读取此值 | 否 |
| GOMEMLIMIT / GOMAXPROCS | 镜像默认 64MiB / 1；Go 内存软目标，不替代平台硬限额 | 否 |
| CONTROL_PLANE_POLL_CHANNELS | 镜像默认 main，只处理本 MCP 通道 | 否 |

不把真实连接串写进本文件。Hostless 公网 PG 入口应保留 TLS 及证书/主机名
验证；此实现默认系统 CA。不要把 sslmode 改成 disable/require 来绕过校验。
平台给出的 .internal PG 示例使用明文，当前候选版不自动降级使用它。
用户名与连接目标从已存在的数据库页面选取，不新建付费数据库。

**连接池必须为 Session（或真正的直连），不能用 Transaction 模式。**
Hostless Settings → General → Connection pooling 已经本人授权设为 Session，
界面显示 `Current mode: Session`。它不增加实例、规格或费用；每个客户端
独占一个服务器连接，程序只有一个共享连接。会话锁是单实例保护的一部分。
启动配置通过 SQL 设置超时，不添加 PgBouncer 可能拒绝的 startup options。
每个应用事务先核验后端 PID、随机会话标记和独占锁；独立语句也把核验和
语句放在同一个事务内。会话或锁丢失即停止，不自动重连、不继续发送。
误接 Transaction 池可能遗留服务器会话锁，需停止所有客户端并由平台安全
排空连接池后恢复 Session；不能绕过锁直接开第二个实例。

Docker 安装官方 **tunnel-client-runtime 0.0.22**，支持 amd64 / arm64 并固定
各自发行 ZIP 的 SHA256，保留 LICENSE / NOTICE / 依赖清单。amd64 已实跑；
arm64 路径尚未在此执行环境运行。所有 pip 依赖在构建阶段安装；运行目录只读。

### 云端预检，保留手机旧实例

首次创建应用可只填 `BRIDGE_PREFLIGHT=1`，其他运行密钥暂不填，使用上表的
单实例资源和启动命令。此时应用仅对四个固定公共域名做 DNS、校验证书的
HTTPS HEAD 请求，不使用 runtime key，不登录、不拉取聊天、不投递事件。
每十分钟输出一份无凭据的网络/资源结果；这不是制造应用访问的保活措施。
`/readyz` 只表示这些预检通过，不表示 Tunnel 或微信已连通。

随后由本人在 Hostless 环境变量秘密界面私下填写 `BRIDGE_DATABASE_URL`。
预检只读取版本、执行 SELECT 1、核验两个独立客户端的会话锁互斥；不读取
聊天表，不创建业务表或改动绑定。日志中的 `database.status=not_configured`
表示尚未测数据库，即使 HTTP 已就绪也不能当作数据库验收。
网络/数据库均通过后再安排下一节的正式迁移。`BRIDGE_PREFLIGHT=1` 与
`BRIDGE_ACTIVATE=1` 互斥；同时设置会拒绝启动。正式切换移除预检变量。

## 5. 手机一次性迁移与回滚

**不要现在先停止仍在使用的旧服务。** 先提交分支、通过镜像构建，
核实免费额度、地区及工作负载资格。正式切换需要本人确认停机窗口。

1. 禁用自动预览；确认不会启动第二个真实 Tunnel/微信轮询实例。准备原源码、
   runtime 的私有备份，记录旧启动方式。保留旧绑定，绝不重新扫码换账号。
2. 本人确认后，停止手机旧 Tunnel，等待桥接子进程及 worker.lock 完全释放。
   不能只关掉显示终端却让后台进程继续运行。
3. 手机切到经审查的开发分支，在原项目目录运行下面的**本地**命令。
   它读取停机后的 SQLite 一致快照、合法媒体文件，生成权限 600 的文件，
   不打印文件内容。若旧 worker 仍在运行会拒绝导出。

   ```sh
   .venv/bin/python scripts/state-seed.py --state-dir runtime/state --output runtime/secrets/cloud-state-seed.txt
   ```

4. 本人私下打开生成文件，直接复制到 **Hostless BRIDGE_STATE_SEED 秘密字段**，
   不发聊天、不上传 GitHub、不用截图传递。Runtime key、数据库 URL 也只填入
   平台秘密界面。种子最多 64 KiB；平台若拒绝长度或脚本提示过大，停止，
   另选已验证的私有传输，不分段贴到公开位置。
5. 在确认手机旧实例已退出后，将 BRIDGE_ACTIVATE 设为 1，启动单个云端副本。
   首次导入是一个数据库事务，同时记录种子 SHA256 收据；相同种子的后续启动
   不会覆盖任何新增状态。不同数据不能覆盖非空目标。种子不会传给 Tunnel 子进程。
6. 检查 health/MCP、安全计数、游标、owner 限制及原订阅。过期的订阅只能由
   原调用方刷新原订阅，不能复制签名创建第二个订阅。原失败事件不会自动
   重置为未发生，避免盲目重放。由本人发新的无敏感微信消息做端到端验收。
7. 确认导入及重启成功后，本人从平台配置移除 BRIDGE_STATE_SEED，保留私有
   本地备份；秘密配置的变更若触发重启，继续遵守停止旧副本优先。

更大状态的操作工具已提供：`scripts/transfer-state.py import/export --state-dir ...`。
它只从 BRIDGE_DATABASE_URL 读取连接配置，导出要求全新目录，拒绝覆盖，
保留稳定事件/回复 ID、顺序和完整字节。云端私密文件的实际传输渠道必须先
核实平台能力；未核实前不声称已具备大文件迁移操作闭环。

**回滚分两种情况：** 云端未处理任何新消息时，可停止云端后恢复原手机快照。
云端已经处理新消息时，必须停止云端并导出**最新 PG 状态**，再在手机以新
目录恢复；不能拿旧快照覆盖，否则可能重复回复。原 0.5.0 SQLite 程序可
读取导出的额外可空诊断字段；保留 ack/final 顺序及 delivery_unknown，
不自动重新发送不确定消息。整个过程中同一时刻只启动一个真实实例。

## 6. 测试与未通过关卡

实际结果见 [HOSTLESS_TEST_RECORD.md](HOSTLESS_TEST_RECORD.md)。当前已通过
101 项离线测试（原 88 + 新增 13）、90 项真实 PostgreSQL 集成/复用回归、
本地 TLS 签名回调、官方 runtime 启动和只读挂载、小样本及 20 MiB 资源检查。
这些测试均使用合成账号、消息及回调；没有向真实微信发送消息。

初次 OCI 构建因开发环境 /dev 权限失败后，已在 GitHub Actions 完成真实
Docker 构建和只读根目录、0.1 vCPU / 256 MiB 容器启动验收：
[CI 47231246535](https://github.com/zhang031355-tech/dots-wechat-bridge/actions/runs/47231246535)。
新增预检的数据库集成用例已经实际执行通过。仅安装原 SQLite 依赖时，
100 项通过，1 项 PG 专用测试按条件跳过；云端安装 PG 驱动时 101 项均执行。
Hostless 实机 DNS、TLS、
真实 callback 和微信回复尚未验收。

数据库健康、引擎实际版本、最小规格和实际账期已由登录界面核实。
云端架构/内存/CPU/OOM、重启后的真实
订阅恢复、手机关机后的常驻和至少 24 小时运行记录，都必须留待云端核验。
本地 getaddrinfo 对四个外部目标域名连续三轮均失败；这是当前执行环境证据，
不能推断 Hostless 网络故障，也不能认定迁移必定修好原 Termux DNS。

## 7. 官方依据与资格边界

- [新套餐与硬额度](https://docs.hostless.cloud/billing/account-plans)
- [旧账户切换规则](https://docs.hostless.cloud/billing/move-to-account-plans)
- [数据库缩容下限](https://docs.hostless.cloud/databases/scaling)
- [数据库 TLS 与 PgBouncer](https://docs.hostless.cloud/databases/connecting)
- [只读文件系统](https://docs.hostless.cloud/app/filesystem)
- [持久盘最小容量及资格](https://docs.hostless.cloud/app/configurations)
- [平台一秒健康探测](https://docs.hostless.cloud/app/healthcheck)
- [清理规则及其尚未启用状态](https://hostless.cloud/policy/resource-cleanup)
- [Tunnel 类工作负载的用途与访问限制](https://hostless.cloud/violations/proxy-and-vpn-hosting)
- [OpenAI Tunnel 官方指南](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
- [官方 runtime v0.0.22](https://github.com/openai/tunnel-client/releases/tag/v0.0.22)
- [OpenAI 支持地区](https://developers.openai.com/api/docs/supported-countries)

这是本人私用、固定对象的应用桥接，不提供公共代理/VPN；仍需核实 Hostless
对具体用途的适用规则。OpenAI 服务资格不由云服务器的位置单独决定，
不能把迁移当作规避地区限制的手段。此处没有验证账户/实际使用地资格，
也没有改变任何平台地区设置。若不满足平台规则则停止正式连接。
