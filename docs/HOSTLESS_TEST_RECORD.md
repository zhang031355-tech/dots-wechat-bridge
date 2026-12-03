# 实测记录：2026-12-03 至 2026-12-04（北京时间）

基线：b00ebf8ae009556959917bdc802a8ed202e28d1e，原 0.5.0。
测试环境：Linux x86_64，Python 3.12.16，psycopg 3.3.2。
PostgreSQL 18.1 从官方源码构建，源码 SHA256 已与官方发布的校验值比对：
`ff86675c336c46e98ac991ebb306d1b67621ece1d06787beaade312c2c915d54`。
本地测试库仅监听 loopback，不是用户的 Hostless 数据库。

| 检查 | 实际结果 | 范围及限制 |
|---|---|---|
| 原项目修改前测试 | 88/88 OK，1.030 s | 原样运行，无真实账号 |
| 最终离线回归 | 101/101 OK | 原 88 + 新增 13，含本地 TLS 和无真实账号预检 |
| 原依赖独立环境 | 100 项通过、1 项条件跳过，1.629 s | 只安装 requirements.lock；仅 PG 专用 TLS 测试需要可选驱动 |
| schema --check | 通过 | 对外工具和事件 schema 保持一致 |
| pip check | 通过 | 固定本地与云端依赖 |
| PG 回归与集成 | 90/90 OK，11.684 s | GitHub Actions 实际日志；79 项原测试在 PG 重跑 + 11 项新增集成 |
| PG 事务回滚 | 通过 | 插入块后注入异常，块与上传偏移均回滚 |
| 并发重复回复承诺 | 通过 | 复用原 8 线程 ack/final 测试，固定两个槽 |
| 跨连接 worker 锁 | 通过 | 第二 session 被拒绝；关闭后可接手 |
| 会话标记/独占锁丢失 | 通过 | 修改会话标记或移除锁后，查询/事务拒绝继续；关闭后可重新取得独占锁 |
| DB 断开后发送 | 通过 | 发送前数据库失败，模拟发送器调用数为 0 |
| 不确定发送恢复 | 通过 | sending→delivery_unknown，保持稳定 ID，不自动重发 |
| 清空临时目录后恢复 | 通过 | 订阅、游标、回复槽、上传字节可恢复 |
| 部分上传重启续传 | 通过 | 恢复已提交前缀，重复块不追加，余块可完成 |
| SQLite↔PG 私密导入导出 | 通过 | 记录计数、字节及去重槽一致；非空目标拒绝覆盖 |
| 一次性 seed | 通过 | 600 权限、旧实例锁、路径校验、导入收据、不覆盖新游标 |
| DNS 故障诊断 | 通过 | 固定 callback_dns_error，重试保留 eventId |
| HTTPS 回调 | 本地真实 TLS 通过 | 使用测试 CA 校验主机名，独立检查签名与 challenge；测试路由仅在测试中映射到 loopback |
| 官方 Tunnel Runtime 启动 | 通过 | v0.0.22 amd64 官方 ZIP SHA256 校验后实际执行 |
| 运行链路健康 | 通过 | 真 runtime + 真桥接子进程 + 真 PG + 本地模拟控制端；21 次本地 poll 后 ready |
| 只读挂载启动 | 通过 | Linux mount namespace 将项目目录 remount 为只读，/tmp 可写，真实 runtime 健康通过 |
| 完整 OCI 镜像构建 | GitHub Actions 通过 | 初次 Buildah 因开发环境 /dev 挂载权限失败，改在官方 runner 完成 docker build |
| GitHub Actions 容器复测 | **成功，1m 6s** | run 47231246535，commit 067dfc4；0.1 vCPU / 256 MiB、read-only、tmpfs /tmp 启动成功；控制端为合成实现 |
| Hostless 数据库配置 | 通过登录界面核实 | PostgreSQL 18.7 Verified、Healthy；授权缩容 0.2 vCPU / 256 MB，Session 连接池已启用 |
| Hostless 应用与真实微信闭环 | **未运行** | 尚未部署应用/填写秘密；未动真实绑定及订阅 |

79 项 PG 复用测试排除了原套件中 3 项依赖本地 SQLite 启动耗时的子进程
测试和 6 项本机 setup 测试；这些 9 项都在原离线测试中执行。PG stdio 启动
另外由真实官方 runtime smoke 验证。不能把两套重复执行的用例数当成独立
测试数量，也不能将合成回调说成真实 OpenAI Events 已验收。

## 资源样本

| 样本 | Python RSS 峰值/进程树采样 | CPU / 墙钟 | 磁盘 |
|---|---|---|---|
| SQLite 出站 2 MiB + 小 PNG | 31,940 KiB | 0.090 / 0.090 s | 临时文件 4,743,878 B |
| SQLite 入站文件、小图预览、语音转写 | 77,112 KiB | 0.231 / 0.233 s | 临时文件 2,499,895 B |
| PG 出站 20 MiB 不可压缩块、空目录重启、模拟发送 | 38,336 KiB | 0.900 / 1.986 s | 表及索引/TOAST 22,282,240 B；本地缓存 20,971,520 B |
| 官方 runtime + Python 监督/桥接启动 | 76,156,928 B 进程树采样 | 未作为 CPU 压测 | PG 在另一进程，未包含在此进程树 |

资源脚本：`scripts/outbound-resource-check.py`、`scripts/media-resource-check.py`、
`scripts/pg-resource-check.py`、`scripts/runtime-smoke.py`。发送器、CDN 上传和
控制端使用合成实现，真实微信发送次数 **0**。PG 样本测试块 65,536 B，
20 MiB 全文件 hash、空临时目录恢复及重复发送防护均检查。

这些是开发环境样本，不是 Hostless 0.1 vCPU 上的耗时或托管 PG 的内存峰值；
不是并发压力/长时/24 小时测试，不提供全服务 cgroup OOM 计数。Hostless
最终还须记录应用和 DB 各自 memory peak、CPU、WAL/磁盘与 OOM/重启数。

## 外网结果与故障边界

运行 `scripts/network-check.py --repeat 3`，对 connectors.api.openai.com、
api.openai.com、ilinkai.weixin.qq.com、novac2c.cdn.weixin.qq.com，12 次直接
getaddrinfo 均返回 gaierror，未进入真实 TLS/HTTP 阶段。没有修改 DNS、
添加私有地址白名单、关闭证书验证或发送测试 webhook。

本执行环境通过其他受控渠道可取得官方资料和发行物，不代表 Python 的
直接出站路径可用；也不能用来推断 Hostless 是否能解析。云端须重新运行
该脚本，随后用原订阅和本人无敏感来信做真实验收。根路径返回 404 只能
说明相应 DNS/TLS/HTTP 路径可达，不能证明带签名的真实回调成功。

## 当前交付边界

- 本地开发分支与完整改动已准备；main 未覆盖。
- GitHub 连接器写入返回 403；本人完成网页登录后已创建独立远端分支，PR 尚未创建。
- Hostless 数据库已核实健康和实际版本，并按明确授权缩容和切换 Session 池。
- Billing 页面显示周期费用 $0、无卡、余额 $0，下次周期 2027-01-03 开始。
- 没有读取真实聊天、真实令牌，没有新增订阅，没有发送微信，没有付费变更。
- 所有最终验收中的真实云端常驻、手机退出后的运行和双向回复仍待现场完成。

连接池兼容性补查时新增两项回归。第一次运行 89 项中导出测试报错，原因是
事务内先检查会话后再设隔离级别，PG 拒绝该顺序；现改为事务开始前配置
REPEATABLE READ，重新运行 89/89 通过。随后 20 MiB 恢复及官方 runtime
smoke 也重新执行通过。Hostless 连接池 UI 已验证，不冒称本地测试经过真实
Hostless PgBouncer 或已验证其公网 TLS。

2026-12-04 补充：新增网络预检模式及两项离线用例后，101/101 通过。
新增数据库只读预检集成用例已经 CI 实跑，通过 90/90。预检不读取 runtime key、
聊天表或启动 Tunnel；未配置数据库时明确报告 not_configured，不能将
网络就绪当成数据库或微信验收。

已通过的完整 CI：[47112543505](https://github.com/zhang031355-tech/dots-wechat-bridge/actions/runs/47112543505)。
包含预检的完整 CI：[47231246535](https://github.com/zhang031355-tech/dots-wechat-bridge/actions/runs/47231246535)。
其唯一警告是 checkout@v4 / setup-python@v5 使用的 Node 20 已废弃，runner
自动改用 Node 24 执行；构建、测试及容器 smoke 全部成功。

同时复核原独立 Offline tests 工作流时发现失败：仅安装 requirements.lock
的环境没有可选 psycopg，但 PG 专用测试直接调用了驱动。本机建立仅原依赖
的独立环境重现后，将这一专用测试按驱动存在与否条件执行；原依赖 100 项
通过、1 项跳过，云端依赖 101 项全部执行通过。没有给 Termux 增加 PG 依赖，
也没有跳过原 88 项测试。Python 3.10 / 3.14 矩阵将随本次提交复测。
