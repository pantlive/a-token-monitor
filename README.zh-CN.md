# a-token-monitor

[![CI](https://github.com/pantlive/a-token-monitor/actions/workflows/ci.yml/badge.svg)](https://github.com/pantlive/a-token-monitor/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/a-token-monitor.svg)](https://pypi.org/project/a-token-monitor/)
[![Python](https://img.shields.io/pypi/pyversions/a-token-monitor.svg)](https://pypi.org/project/a-token-monitor/)
[![License: GPL v3+](https://img.shields.io/badge/License-GPL--3.0--or--later-blue.svg)](LICENSE)
[![GitHub: pantlive](https://img.shields.io/badge/GitHub-pantlive-181717?logo=github)](https://github.com/pantlive)

[English](README.md) | 中文

**你在付费用的每个 code agent，一张本地网页全看清。** Codex、Claude Code、Grok、
Kimi Code 等 12 个 agent 的额度窗口、活动会话、token 花费和异常上传，放在同一个常驻
页面里。数据不出本机，只用 Python 标准库就能跑。

![a-token-monitor Dashboard 总览：流量、会话、额度窗口和今日金额](https://raw.githubusercontent.com/pantlive/a-token-monitor/main/docs/screenshots/overview-zh.png)

<sub>截图使用 [`docs/screenshots/generate.py`](docs/screenshots/generate.py) 生成的演示数据，
不含任何真实账号。</sub>

## 快速开始

```bash
pip install a-token-monitor
a-token-monitor daemon --dashboard
```

打开 <http://127.0.0.1:8765/>。默认位置的 agent（`~/.codex`、`~/.claude`、`~/.grok`、
`~/.kimi-code` 等）会被自动发现，不需要写配置文件。想关掉终端后继续运行，用
`a-token-monitor service install --dashboard` 装成后台服务（systemd、launchd 或
Windows 计划任务）。

## 特色功能

### 同一厂商的多个账号，分得清清楚楚

同一个 agent 的个人订阅和工作订阅可以一起监控：每个账号给一个数据目录
（`--codex-home ~/.codex --codex-home ~/.codex-work`，`--claude-home`、`--kimi-home` 等同理，
也可以在设置页里添加）。每个账号按它自己登录数据里的账号 ID 识别，各有一张卡片，
额度窗口和套餐分开显示，会话和 token 用量也分开统计。两个目录登录的是同一个账号时
自动合并成一张卡片；某个目录换号之后，之前的会话仍算在原来那个账号上。

![两个 Codex 订阅（Pro 和 Team）各成一张卡片，旁边是 Claude Code、Grok 和 Kimi](https://raw.githubusercontent.com/pantlive/a-token-monitor/main/docs/screenshots/accounts-zh.png)

### 会话磁盘分析

agent 的数据目录会悄悄变大：每个会话都留下一份日志，动辄几 MB。磁盘页列出每个
agent、每个账号目录占了多少空间，超过阈值时提醒（默认单个目录 5 GiB、合计 10 GiB），
并列出可以归档的会话，体积最大、闲置最久的排在最前。可以按项目批量归档或清理，也可以
逐个处理：归档是带 SHA-256 manifest 的 `tar.gz`，随时能恢复；正在运行的会话和
10 分钟内改动过的文件一律跳过。终端里用 `a-token-monitor disk` 能看到同样的报告。

#### 迁移包（换电脑与知识库）

磁盘页有一个独立的「迁移包」区块：「一键打包所有项目」把所有项目中可处理的会话打包成
归档目录里的 `bundle-<时间戳>.tar.gz`，全程不删除、不修改任何原文件。活动会话和 10 分钟内
写入的文件会跳过，结果里会报告跳过数量。每个包里有 `manifest.json`（格式版本、各目标
Agent 目录，以及每个文件的相对路径、大小、mtime、SHA-256、项目和会话 ID）、`index.md`
（按项目和 Agent 分组的可读索引，列出会话 ID、时间、大小和包内路径，不含对话正文）和
会话文件本身；DSH 还会附带 `session_projcache` 快照。OpenCode 的整库数据库和项目源码
目录不在包内。迁移包里有完整对话，请妥善保管。

迁移时把包复制到新电脑的归档目录（或命令行直接传任意本地路径），再点「解压到本机」。
文件按产品映射到本机各 Agent 目录；同一产品有多个目标时先按 label 匹配，仍不唯一就报为
未映射，不猜测。已有文件和活动中的文件一律跳过、不覆盖；写入以各自目标 home 为根，
拒绝符号链接逃逸；会话里的 `cwd` 不会被改写。解压前会先完整校验迁移包（格式版本、
成员路径、不允许链接和重复成员、不允许 manifest 未声明的数据成员、SHA-256），损坏或
不安全的包不会写入任何文件。本机没有对应 Agent 目标时，跳过数量按 Agent 汇总。新旧
电脑的项目路径不同时，会话仍可查看和统计，但 agent 自带的「继续会话」不保证可用。
命令行同样支持 `sessions --export-all` / `--import-bundle FILE`：默认只预览，加 `--yes`
执行，均支持 `--json`，并与归档、清理、恢复选项互斥。

同一个页面还会列出 agent 自更新留下的旧版本副本（Codex 每个版本约 430 MiB）：正在使用
的那份（`current` 链接、`auto-update-version` 记录、同组里版本最高）永不列入；其余旧版本
可以在页面上勾选后清理（会二次确认，并重新校验一次）。无人值守或把页面开放到局域网时，
用 `--no-package-cleanup` 关掉这个入口。

#### 项目目录占用（手动扫描）

运行产生的中间结果常常不在 agent 数据目录里。磁盘页的「项目目录占用」会从会话记录和
用量索引里发现项目，把子目录归并到 Git 根，并排除家目录、盘符根、agent 数据目录和状态
目录。点击扫描后在后台执行，可随时取消；按实际占盘统计并对硬链接去重，不跟随符号链接、
不跨文件系统，没扫完会在页面上标明。每个项目会标出在其中工作过的 agent，用页面上的
Agent 选择框可以只看某个 agent 的项目和合计；多个 agent 共用的项目在各自筛选下都会显示，
在全部合计里只计一次。

目录分为可重新生成的缓存、疑似运行结果、不确定和受保护四类。Git 跟踪的文件、`.git`、
虚拟环境和密钥配置始终不可删，标记也不能绕过；非 Git 项目的 `build`、`dist`、`target`
归为不确定。`frontend/node_modules` 这类深层目录也会列出：Git 项目里必须被忽略且不含跟踪
文件，非 Git 项目只列缓存；每个项目最多保留体积最大的 200 条，不进入虚拟环境和子仓库。

项目卡片上方的「可删除分析」跨项目按体积列出可删内容，分为「可安全清理」（缓存）和
「需确认」（运行结果，以及 10 分钟内有写入或未扫完的缓存），只有前者计入页面顶部的可释放
合计。含有 `.pem`、`.env` 等文件的 `node_modules` 仍受保护，卡片里会写明原因。

删除前先预览直接子项（按「超过 X 天」或「保留最近 N 次」筛选，默认不勾选），
确认后才会执行；执行前会重查路径归属、符号链接、分类和目录指纹，并跳过 10 分钟内写入和
Linux 上仍被进程占用的内容。`/tmp` 和 `~/.cache` 只显示大小，不在此处删除。
删除后只重扫对应项目，其他项目和删除结果提示仍保留；扫描取消或失败时保留旧结果，并标明
是上次扫描结果。

WSL 下 `/mnt/c` 等项目删除后直接释放 Windows 盘；Linux 文件系统里的项目删除后，还需要
在 Windows PowerShell 执行 `wsl --shutdown`，再用磁盘管理或 `Optimize-VHD` 压缩 WSL
虚拟磁盘（通常是 `ext4.vhdx`）。压缩期间会中断本工具和所有 WSL 程序，所以页面只给出
步骤，不代为执行。

![磁盘与会话管理：各目录占用、按项目归档和可归档会话列表](https://raw.githubusercontent.com/pantlive/a-token-monitor/main/docs/screenshots/disk-zh.png)

### agent 异常上传监控

code agent 会把你的代码发给远端 API，某个 agent 突然发得比平时多得多时，值得知道。
Linux 上按 agent 进程统计外发 TCP 字节（回环不计入，从不读取内容），设有 15 秒突发和
5 分钟累计两档阈值。告警会存进可检索的历史，每条都能关联到当时在该目录下运行的本地
会话，归纳成「推送代码」「读取文件」这类操作。每条告警还会给出可能的原因：长上下文在
每次模型请求时整份重发、图片或工具输出等大块新增内容，或者会话日志解释不了的流量，
并附上依据的数字和建议。macOS 和 Windows 上只列出 agent 进程及其连接，不统计字节数。

![异常流量监控：一个 agent 进程 15 秒外发超过阈值，被标为异常上传](https://raw.githubusercontent.com/pantlive/a-token-monitor/main/docs/screenshots/traffic-zh.png)

![告警历史：落盘的告警，含级别、进程、工作目录和会话上下文入口](https://raw.githubusercontent.com/pantlive/a-token-monitor/main/docs/screenshots/alerts-zh.png)

## 为什么用它

- **额度还剩多少，不用再猜。** Codex、Claude Code、Grok、Kimi Code、Command Code
  直接读各家官方的只读额度接口：5 小时 / 周 / 月窗口、重置时间和套餐名，所有账号并排看。
- **token 花在哪里，一目了然。** 本机会话日志按请求建索引，换算成 token 和 API 等价金额，
  可按天、账号、模型、项目查看，带月度预算进度、缓存节省和可检索的历史。
- **跑偏的会话早发现。** 只有进程正打开着会话文件才算活动会话；轮数太多、上下文太长的
  会话会提示「建议开新会话」。
- **装好就不用管。** 12 个 agent、多账号、零运行时依赖；中英文界面，白天 / 夜间各 5 套主题。

金额是按各家公开价目表换算的 API 等价估算，和订阅账单是两套口径。

## 功能导览

### 用量与 API 等价金额

先看最近 53 周的每日用量热力图（Token / 请求 / 费用可切换），再看近 30 天的金额趋势，
并可按账号、模型或项目拆开，支持筛选、Top 5 排行和月度预算。
账号卡片和概览还会显示**实时输出速度**：Codex 从 rollout 的流式窗口算出精确的首 token
延迟（TTFT）与 TPS；Claude Code 用 transcript 里的 `api-request` 与 `requestRef` 还原
每次请求的生成窗口（旧版日志没有这两类记录时退回相邻消息的时间差）；其它 provider 用
会话日志里新增的输出 token 采样出实时 TPS（日志没有请求开始时刻，TTFT 显示 —）。
最后一次测量会保留展示（带「x 分钟前」），超过一小时不再
显示；守护进程启动时会回读会话文件尾部，重启后立即可见。只读本地日志，不嗅探网络。
token 数量一律压缩显示（`5.86B`、`23.76M`、`181.2K`），不用再一位位去数；鼠标悬浮看
精确值，脚本里用 `--json`。

![用量与费用：53 周热力图、30 天趋势、筛选、预算和按账号明细](https://raw.githubusercontent.com/pantlive/a-token-monitor/main/docs/screenshots/usage-zh.png)

### 使用习惯与省 token 建议

只用 token 元数据（从不读取提示词）：活跃时段、各模型成本、对话规模、最贵的对话，
以及具体能在哪里省 token 的建议。

![习惯分析：使用画像、活跃时段、模型成本和最贵对话](https://raw.githubusercontent.com/pantlive/a-token-monitor/main/docs/screenshots/insights-zh.png)

## 和其他工具比

同类工具大多只做其中一件事：按需扫本地日志出用量报表（[ccusage](https://ccusage.com/)），
或者盯一两家的额度 / 燃烧速度（Claude Code Usage Monitor、tokmeter、CodexBar 等）。
本工具把额度、会话、用量、流量和磁盘放在同一个常驻进程里。

| 能力 | a-token-monitor | ccusage | 额度 / 燃烧速度工具 |
| --- | --- | --- | --- |
| 形态 | 常驻 daemon、网页 Dashboard、CLI | 按需 CLI 报表 | TUI、菜单栏或一次性 Dashboard |
| 运行时依赖 | 仅 Python 标准库 | Node.js | 各不相同 |
| 官方额度窗口 | Codex / Grok / Kimi / Command Code / Claude Code / Antigravity | 以本地日志为主 | 通常一两家 |
| 本地 token 用量 | 11 个 agent，增量索引可检索 | 日志源更广，一次命令出报表 | 通常一两家 |
| 活动会话 | 以进程打开的会话文件为准 | 无实时发现 | 少见 |
| 异常流量 | Linux 按进程统计外发字节，可回看操作 | 无 | 无 |
| 会话归档 | 预览、归档、恢复，跳过活动文件 | 无 | 无 |
| 中文 | CLI、API、Dashboard | 英文为主 | 各不相同 |

一次性扫很多家 CLI 的历史用量，用 ccusage；
额度、会话、流量和磁盘要一直挂着看，用本工具。

## 安装

需要 Python ≥ 3.10；只使用标准库，没有第三方运行时依赖：

```bash
pip install a-token-monitor
# 或用 pipx 隔离安装
pipx install a-token-monitor
```

从源码安装（开发）：

```bash
conda env create -f environment.yml   # 或直接用当前 Python
conda activate a-token-monitor
python -m pip install -e .
```

## 使用

全局参数放在子命令之前。默认状态目录是 `~/.a-token-monitor`，默认账号目录是
`~/.codex`；`--codex-home`、`--grok-home`、`--kimi-home` 等都可以重复传入多个目录。

```bash
# 查看当前账号额度
a-token-monitor quota --json

# 单次发现活动会话
a-token-monitor sessions --json

# 扫描本机 code agent 异常流量（两次采样之间默认隔 1 秒）
a-token-monitor traffic --json

# 查询 / 清理历史异常流量告警
a-token-monitor alerts --days 7 --unread
a-token-monitor alerts --ack-all
a-token-monitor alerts --clear-before 30 --dry-run

# 检索 token 用量历史（按日期、模型、账号、会话）
a-token-monitor usage --days 30 --group model --sort tokens
a-token-monitor usage --account account-work --group model

# 查看 agent 数据目录占用、磁盘提醒和可归档会话
a-token-monitor disk --days 30

# 会话归档（先预览，加 --yes 才执行）与恢复
a-token-monitor sessions --archive --older-than 30
a-token-monitor sessions --archive --older-than 30 --yes
a-token-monitor sessions --restore ~/.a-token-monitor/archives/sessions-<时间戳>.tar.gz

# 迁移包：一键打包所有项目（保留原文件），换电脑后解压
a-token-monitor sessions --export-all --yes
a-token-monitor sessions --import-bundle ~/.a-token-monitor/archives/bundle-<timestamp>.tar.gz --yes

# 持续监控多个账号并启动网页 Dashboard
a-token-monitor \
  --codex-home "$HOME/.codex" \
  --codex-home "$HOME/.codex-work" \
  --commandcode-home "$HOME/.commandcode" \
  daemon \
  --dashboard \
  --dashboard-port 8765
```

Dashboard 默认地址是 `http://127.0.0.1:8765/`，页面与接口由 daemon 内嵌提供，
不需要单独的前端服务。`--dashboard-host 0.0.0.0` 可开放给局域网（例如从
Windows 访问 WSL）——页面默认没有鉴权，请先确认网络可信。

Command Code 的额度读取与官方 CLI 使用同一套凭据优先级：先读环境变量
`COMMAND_CODE_API_KEY`，为空时才读 `~/.commandcode/auth.json`。如果 `cmd` 能读到
额度而 Dashboard 没有，请确认 daemon 或 service 的环境里也有同一个变量；不要把
真实 Key 写进仓库或可提交的 service 配置。

### 版本更新提醒

两端都会提醒：Dashboard 顶栏常驻一个更新按钮，CLI 每个命令在 `stderr` 打印一次
提醒（每个版本只提醒一次）。按钮一直在——第一次检查前显示「检查更新」，检查过没有
新版本显示「已是最新」，一旦出现更新的版本就变青色并带上版本号；缓存过期时点一下
就会重新检测。检查顺序是 GitHub Release → GitHub 标签 → PyPI，结果缓存在状态目录，
所以日常命令只读缓存、不等网络。

```bash
# 立即检查并打印新版本的发布说明
a-token-monitor update --notes

# 机器可读结果；即使检查失败退出码也是 0
a-token-monitor update --json

# 只读缓存结果，完全不联网
a-token-monitor update --cached

# 执行按当前安装方式推导出的升级命令（pip / pipx / git pull），再重启服务
a-token-monitor update --upgrade
```

点开按钮能看到上次检查时间、Release 说明链接，以及按当前安装方式（`pip`、`pipx`
或源码 checkout）推导出的升级命令，可一键复制；「忽略此版本」只取消高亮，版本号和
升级命令仍然看得到。当前运行的版本号显示在侧边栏底部。加
`--no-update-check`（或设置 `A_TOKEN_MONITOR_NO_UPDATE_CHECK=1`）可关闭自动提醒，
GitHub API 限流时设置 `GITHUB_TOKEN` 即可提高限额。

### 常用可调参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--budget-usd` | 无 | 每月 API 等价金额预算，80% 黄告警、100% 红告警 |
| `--upload-warn-mb` / `--upload-alert-mb` | 8 / 32 | 15 秒内单进程外发 MiB 的黄 / 红告警阈值 |
| `--upload-window-warn-mb` / `--upload-window-alert-mb` | 64 / 256 | 5 分钟累计外发 MiB 的黄 / 红告警阈值 |
| `--disk-warn-gb` / `--disk-total-warn-gb` | 5 / 10 | 单个目录 / 合计占用的磁盘提醒阈值（GiB） |
| `--session-turn-warn` | 100 | 会话轮数达到该值提示「建议开新会话」 |
| `--session-context-warn-tokens` | 200.0K | 最近一次上下文达到该值提示「建议开新会话」 |
| `--usage-retention-days` / `--session-retention-days` | 90 / 30 | 用量索引 / 已结束会话历史的保留天数（设置页可在线改） |
| `--alert-retention-days` | 30 | 异常流量告警的保留天数 |
| `--lang en` / `--lang zh` | 自动 | 显式指定 CLI 与 Dashboard 语言 |
| `--no-update-check` | 关闭 | 不检查新版本、不打印更新提醒（也可用 `A_TOKEN_MONITOR_NO_UPDATE_CHECK=1`） |
| `--no-package-cleanup` | 允许清理 | 禁止在网页上清理 agent 的旧版本副本（默认允许，每次仍需页面确认） |

以上参数在 `daemon` 与 `service install` 上都可用。

## Dashboard 详解

- **账号与额度**：每个账号一张卡片，只展示订阅实际提供的额度窗口（`5 小时` / `周` / `月` 等），
  没有的周期不显示；卡片标题是订阅类型
  （`产品 · 套餐`），账号 ID、profile 退到次要信息行。Codex 的套餐名读本地
  `auth.json` 里 `id_token` 的 `chatgpt_plan_type` claim（不解析令牌内容），
  Grok / Command Code 用各自额度接口返回的套餐名，Claude Code 用本地凭据里的
  订阅类型（Pro / Max 等）。读取不到额度窗口的账号（包括本身没有额度概念的
  provider）也保留卡片，继续展示用量与会话。
- **用量与成本估算**：顶部是最近 53 周的每日用量热力图（Token / 请求 / 费用可切换），
  下方按账号 / 模型 / 项目三种维度切换，同一口径聚合；筛选条件可叠加，
  表尾给出合计行与占比，并始终显示账号、项目成本 Top 5。
- **用量检索**：直接检索用量索引：时间范围、模型、账号、关键词四条件筛选，
  四种汇总视图，支持翻页与会话下钻；`GET /api/usage/search` 提供同样能力。
- **告警历史 / 异常流量**：实时进程表 + 历史告警按时间、级别、规则、已读状态
  和关键词检索，可标记已读或按范围删除。
- **分页工作台**：总览展示实时摘要，账号与额度卡片紧跟在 KPI 下方。其余功能各自一页——
  `/traffic` 异常流量、`/usage` / `/insights` 用量与习惯、`/alerts` 告警历史、
  `/search` 用量检索、`/disk` 磁盘与会话。告警历史、用量检索和磁盘管理在打开对应
  页面时加载。`/accounts` 仍打开总览，旧书签继续可用。

告警详情按工作目录和时间窗关联本地会话，优先展示操作目的和对象类别，例如
「发起图片上传」「发起代码推送」「读取代码」「向模型提供图片」，以及时间和本地记录字节数。
明细目前覆盖 Codex、Claude Code、Kimi Code、Command Code、Grok、DeepSeek Harness、OpenCode、Cursor、Gemini CLI、Qwen Code 和 Aider。
命令行 `alerts` 会在每条告警下附上这些行为摘要。
图片输入来自日志中的图片消息块；其他用途根据可识别的调用参数归纳，并标明判断依据。
普通文件读取不会被标为上传，无法识别的调用显示「用途无法判断」，工具输出按调用 ID 关联用途。
这是本地活动线索，不能确认实际网络请求的载荷。此功能会按需读取会话日志，
默认不向页面或 API 返回用户消息、工具参数和搜索词的内容摘要，也不持久化这些内容。
需要消息摘要和目标文件名时，可为 `daemon` 或 `service install` 添加 `--alert-context-content`，
或在 daemon 已运行时到设置页打开内容开关。网页开关保存在 `content-access.json`，优先于
`--alert-context-content`；关闭后不用重启就会立刻不再返回原文。仅允许本机监听地址，
摘要会先脱敏常见 token、密码和 API Key，再截断显示。此开关不适用于
`--dashboard-host 0.0.0.0`（此时只读且不会生效）。一次性命令 `prompts` 和
`alerts context` 仍只看命令行参数。

归档和清理会保留用量统计与提问索引，直到各自的保留期结束；提问原文仍在本机，检索结果会标明原会话已清理或归档。归档、清理和恢复串行执行；删除原会话前再次检查活动状态及文件签名，
压缩期间重新写入或恢复活动的文件会保留。归档和 manifest 在删除前落盘，
恢复时核对 manifest 中的 SHA-256；没有摘要的旧归档仍可恢复。
恢复不会覆盖目标路径上已有的文件或活动会话文件，冲突会跳过并在结果中报告。
扫描目录热更新同时影响额度、活动会话、索引和告警详情。

用量汇总复用按文件增量更新的计价分桶；长上下文与缓存仍按单次请求计算。
检索由 SQLite 完成分组、排序和分页，当前页和整个筛选范围的合计分别返回。
Dashboard 合并同时发生的状态刷新，浏览器在慢请求期间不会叠加轮询。

### 设置页

独立的 `/settings` 页面，目前包含：

- **扫描目录**：查看、添加、编辑和移除各 provider（Codex / Grok / Kimi Code /
  DeepSeek Harness / Command Code / Claude Code / OpenCode / Cursor /
  Gemini CLI / Qwen Code / Aider）的数据目录，修改热重载生效，
  无需重启 daemon，不丢失用量索引检查点。优先级为
  **Web 配置 > 命令行参数 > 自动探测**，持久化在状态目录的 `scan-dirs.json`；
  清空某 provider 的目录表示显式禁用，「重置」回退到命令行参数或自动探测。
  安全限制：只允许当前用户主目录之内、确实存在且可读的目录，`~/.ssh` 等敏感
  目录和状态目录本身不可配置，网页不提供任意路径浏览。
- **历史数据**：展示状态目录与各类索引的磁盘占用，在线修改用量索引
  （默认 90 天）、会话历史（默认 30 天）和告警历史（默认 30 天）的保留天数，
  持久化在 `settings.json`。优先级为 **Web 配置 > 命令行参数 > 默认值**。
  `--alert-retention-days` 在设置页尚未保存覆盖时作为告警历史的初始值。
  清理前给出预览（删除范围 + 预计释放空间）；daemon 每天按生效保留期自动清理
  并 VACUUM 压缩。清理只删过期历史行，绝不影响活动会话和增量索引检查点；
  自动清理失败会记录原因并在 Dashboard 顶栏提示。
- **内容开关**：在 daemon 运行中打开或关闭提问检索和告警内容摘要，持久化在
  `content-access.json`。优先级为 **Web 配置 > `--alert-context-content`**。关闭时保留
  `prompts.sqlite3`，只停掉索引。Dashboard 监听非本机地址（`--dashboard-host 0.0.0.0`）
  时这一块只读且不会生效。一次性命令 `prompts` / `alerts context` 仍只看命令行参数。
- **密钥脱敏**：给每个 agent 切换 关闭 / hook / 代理 / 两者；daemon 运行中直接启停脱敏代理、
  改端口；添加代理上游；编辑 `redact/config.json` 里的规则，并粘贴文本测试。代理设置的优先级为
  **Web 配置 > `--redact-proxy` / `--redact-proxy-port`**，持久化在 `redact/web.json`。
  改端口时会同步改写已经走代理的 agent 配置。改 agent 配置前会先备份，并且只在 Dashboard
  监听本机地址时允许；用 `--dashboard-host 0.0.0.0` 开放时这一块只读（规则测试仍可用）。
  规则列表里会标出默认关闭的规则（公网 IP、主目录用户名），可勾选后通过 `enabled_rules` 打开。
- **时区**：出差时手动指定时区，首页时间、「今日」用量、按天热力图和 CLI 输出都按当地
  日历切分；写 IANA 名字（`Asia/Tokyo`）或固定偏移（`UTC+9`、`UTC-05:30`）都行，
  持久化在 `settings.json` 的 `timezone` 键。留空或点「跟随系统」表示用机器本身的时区。
  日志里不带时区的墙上时间始终按机器时区解析，不受这个设置影响。

### 健康检查

- `GET /healthz`：存活检查。主循环在阈值内（`max(2×扫描间隔, 120s)`）有心跳
  返回 200，卡死或从未完成首轮返回 503。
- `GET /readyz`：就绪检查。关键组件（主循环）失败或未启动完成返回 503；
  响应体带逐组件状态（最后成功时间、脱敏后的最近错误）。单个非关键组件
  （某 provider、流量采集、索引器等）故障只显示降级，不影响就绪状态码。

Dashboard 顶栏据此显示「正常 / 部分降级 / 启动中 / 异常」徽标，点击可查看
异常组件详情。

## 支持的 provider

| Provider | 额度 | 活动会话依据 | 用量来源 |
| --- | --- | --- | --- |
| Codex | App Server `account/rateLimits/read` | 打开的 session JSONL + App Server 状态 | session JSONL 增量索引 |
| Grok | 额度接口（含套餐名） | 打开的会话文件，退回按工作目录匹配 | unified 日志 |
| Kimi Code | `GET {base}/usages`（含 booster 钱包对账） | 打开的 `state.json` / `wire.jsonl` | wire 日志 |
| Antigravity | 本机 `agy usage` 命令（按模型分组各一个窗口） | 暂不识别 | 暂不统计（Gemini 模型单价已内置，见下文） |
| DeepSeek Harness | 无本地额度窗口 | 打开的 `session.lock` | projcache |
| Command Code | `/alpha/whoami`、`/alpha/billing/*`、`/alpha/usage/summary` | 打开的会话 JSONL，退回按工作目录反查 | 会话 JSONL |
| Claude Code | OAuth usage 接口（5 小时 / 周 / Design 窗口） | 打开的会话 JSONL（只读文件头部） | 会话 JSONL 的 `message.usage` |
| OpenCode | 无本地额度窗口 | 运行中的进程 | `opencode.db` 里 assistant 消息的 tokens，只计有记录的次数 |
| Cursor | 无本地额度窗口 | 打开的会话文件，退回按工作目录匹配 | 转录中的 usage/tokens；没有该字段则计 0，不按文本长度估算 |
| Gemini CLI | 无本地额度窗口 | 打开的会话文件，退回按工作目录匹配 | 聊天记录中的 tokens 摘要 |
| Qwen Code | 无本地额度窗口 | 打开的会话文件，退回按工作目录匹配 | 与 Gemini CLI 相同的 tokens 摘要 |
| Aider | 无本地额度窗口 | 打开的 `.aider.chat.history.md`，退回 `{cwd}/.aider.chat.history.md` | 该文件里的 `> Tokens:` 行；满 1000 后按 Aider 四舍五入的显示值计，不是原始接口整数 |

共同口径：

- 每个数据目录独立初始化：目录不存在跳过，读取失败只记日志，不影响其他
  provider；没有任何账号时 daemon 仍可启动（只监控流量与磁盘）。
- 会话识别不读取提示词或工具输出；API Key / token 只用于鉴权请求，不写入
  日志、返回值或 Dashboard。
- Kimi 的 access token 过期时按官方相同的目录锁协议刷新并原子写回；
  各配额接口都有缓存（成功 60 秒、失败 15 秒），避免轮询反复请求。
- Claude Code 额度读 `/api/oauth/usage`（Claude Code `/usage` 命令同款、未公开
  接口，上游可能变动）：Linux / Windows 读 `~/.claude/.credentials.json`，
  macOS 读 Keychain 的「Claude Code-credentials」；access token 过期不主动刷新
  （交给 Claude Code 自己刷新），接口限速激进，所以成功缓存 5 分钟、失败缓存
  1 分钟，被限速或读取失败时只展示账号身份，本地用量统计不受影响。

内置单价覆盖 GPT-6 系列（`gpt-6.1-sol`、`gpt-6.2-sol/astra`、`gpt-6.3-astra`（`gpt-6.3-astra-healthcare` 配置同价）、`gpt-6-astra/sol/luna`）、小米 MiMo、智谱 GLM
（`glm-5.3` 系列）与阶跃星辰（`step-5-preview`）；聚合商前缀、大小写和
官方快照后缀都能命中同一份价格。Claude Code 金额按 Anthropic 公开 API 单价
换算，缓存写按 1.25× 输入价估算。

Gemini CLI 与 Antigravity 用到的 Gemini 模型（Gemini 4、3.8 / 3.6 / 3 Flash、3.1 Pro、
Flash-Lite 系列）按 [Google 官方 API 价格页](https://ai.google.dev/gemini-api/docs/pricing)
的付费 Standard 档估算（2026-12-10 查阅），不代表订阅扣费；3.1 Pro 提示超过 200K 时加价，
3.8 / 3.6 Flash 自 2027-01-01（UTC）起按公告的新价计算。音频输入单价和缓存存储费不计，
价格页没有标价的型号（如 Gemini 2.5 Pro）按未定价处理。Antigravity 的会话用量目前仍不统计。

## 部署与后台服务

### 运行环境

- **Python ≥ 3.10**，只用标准库。macOS 自带的 `python3` 通常是 3.9，需要
  Homebrew / python.org / conda 的 3.10+；Windows 用 python.org、
  Microsoft Store 或 conda 均可。
- **SQLite** 的 JSON1 扩展用于加速聚合；缺失时自动退回 Python 侧聚合，
  功能不受影响，只是检索慢一些。
- 状态目录自动创建为 `0700`，锁文件与配置文件为 `0600`；daemon 通过文件锁
  保证同一状态目录只有一个实例。

### 平台能力对照

| 能力 | Linux | macOS | Windows |
| --- | --- | --- | --- |
| 额度查询、用量索引与检索、告警、磁盘与会话管理、Dashboard、健康检查 | ✅ | ✅ | ✅ |
| 活动会话与进程证据 | ✅ `/proc` | ✅ `ps` + `lsof` | ✅ Toolhelp32 + Restart Manager |
| 异常流量字节统计 | ✅ netlink `INET_DIAG` | ⚠️ 只列进程与连接，不统计字节 | ⚠️ 同 macOS |
| 后台服务 | systemd 用户服务 | launchd LaunchAgent | 计划任务（`schtasks`，登录时启动） |
| 单实例锁 | `flock` | `flock` | `msvcrt.locking` |

### Linux（含 WSL2）

```bash
a-token-monitor service install --dashboard --dashboard-port 8765
a-token-monitor service status
a-token-monitor service logs --lines 100
a-token-monitor service restart
a-token-monitor service stop
a-token-monitor service uninstall
```

WSL2 需要先在 `/etc/wsl.conf` 里启用 `systemd=true` 并重启发行版。
systemd 单元保存在 `~/.config/systemd/user/a-token-monitor.service`。

### macOS

`service` 子命令参数与 Linux 完全一致，自动写入 LaunchAgent：

```bash
a-token-monitor service install --dashboard --dashboard-port 8765
a-token-monitor service status
a-token-monitor service logs --lines 100
a-token-monitor service uninstall
```

- LaunchAgent 位于 `~/Library/LaunchAgents/com.a-token-monitor.daemon.plist`，
  日志写入 `~/.a-token-monitor/launchd.log`。
- `service plist` 打印当前平台的服务定义，便于审查或手工安装。
- 没有 netlink：流量面板与 `traffic` 退化为只显示进程与远端连接（不统计
  字节、不产生流量告警），会明确提示原因。
- 活动会话依赖系统自带的 `ps` 与 `lsof`；`lsof` 被裁剪时会话仍按目录识别，
  但缺少「打开了哪个会话文件」的证据。
- Claude Code 额度从 Keychain 读取 OAuth 凭据：首次读取时 macOS 会弹出
  「是否允许访问 Keychain」对话框，选「允许」后不再出现；这不是程序卡死。
  拒绝授权只会导致 Claude 额度不显示，其余功能不受影响。

### Windows

```powershell
pip install a-token-monitor
a-token-monitor service install --dashboard
a-token-monitor service status
a-token-monitor service logs --lines 100
a-token-monitor service uninstall
```

- 计划任务名 `ATokenMonitor`，登录时启动，`LeastPrivilege`，不需要管理员权限；
  配置写回 `<state_dir>\service.json`，任务定义备份在
  `<state_dir>\a-token-monitor-task.xml`。
- 日志写到 `<state_dir>\daemon.log`，`service logs --follow` 用 Python 轮询，
  不依赖 `tail`。
- 计划任务没有 POSIX 式的优雅停止信号：`service stop` 等价于结束进程，
  SQLite 事务与单实例锁由系统回收，下次启动从检查点继续。
- 进程发现走 Toolhelp32 快照 + Restart Manager（反查会话文件持有者）；
  工作目录由会话文件自身的元数据推断。
- 与 macOS 一样没有 netlink，流量功能退化为 process-only。
- 注意事项：
  - Restart Manager 不可用或文件被更高权限进程持有时，个别会话的活动状态
    可能识别不到；额度、用量索引与 Dashboard 不受影响。
  - NTFS 之外的卷（FAT/exFAT、部分网络盘）拿不到稳定的文件 ID，日志轮转
    检测退化为按大小/时间判断。
  - 状态目录的 `chmod 0700/0600` 在 Windows 上只影响只读位，不构成权限隔离，
    需要严格隔离请用 `icacls` 收紧 ACL。
  - 路径超过 260 字符需要系统开启 `LongPathsEnabled`。
  - npm 安装的 `.cmd` 包装 CLI 会自动用 `cmd.exe /c` 启动，进程识别也会去掉
    `.exe/.cmd/.bat` 后缀与 `node .../cli.js` 包装。
  - 正在被 agent 打开的会话文件无法删除：归档/清理会跳过并说明原因，
    不中断整批操作。
  - 容器或无计划任务场景可直接前台运行：`a-token-monitor ... daemon`。

### 容器

- 监控其他 agent 进程需要共享宿主机 PID 命名空间：`docker run --pid=host ...`；
  否则用量索引照常工作，但活动会话、进程证据和流量归属为空。
- 状态目录挂载为可写（如 `-v "$HOME/.a-token-monitor:/state"` 加
  `--state-dir /state`）；agent 数据目录按需只读挂载。
- Dashboard 端口用 `-p 8765:8765` 暴露，容器内需要 `--dashboard-host 0.0.0.0`。
- 没有 systemd/launchd 时直接前台运行 `daemon`；`/healthz` 与 `/readyz`
  可用于容器与反向代理探测。

## 发给模型前的密钥脱敏

agent 读文件、跑命令时，`.env` 里的密钥、日志里的 token 会随下一次请求一起发给模型。
`redact` 子命令把这些值换成占位符 `[[SECRET:类别:编号]]` 后再发出去。同一个值每次都换成
同一个占位符，请求前缀不变，prompt cache 照常命中。

每个 agent 可以单独选一种方式：

| 方式 | 做法 | 覆盖范围 |
| --- | --- | --- |
| hook | `UserPromptSubmit` 拦下带密钥的提示词；`PostToolUse` 把工具输出里的密钥换成占位符；`PreToolUse` 把工具参数里的占位符还原成原值，命令和写入的文件拿到真实值 | 只管工具输出和提示词；Codex 不能替换输出，脱敏后的文本以 hook 反馈代替原结果 |
| proxy | 本地代理 `127.0.0.1:8790` 改写每个请求正文里的所有文本，模型回复（含流式输出和工具参数）里的占位符再还原 | 全部上下文，包括系统提示和历史消息 |
| both | 两者同时启用 | 同上 |

```bash
a-token-monitor redact scan "token=ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
a-token-monitor redact install --claude both --codex hook --grok hook
a-token-monitor redact status
a-token-monitor redact proxy
a-token-monitor daemon --dashboard --redact-proxy
a-token-monitor redact uninstall
```

- **代理与订阅登录**：代理原样转发 `Authorization` 等请求头，不保存凭据，订阅登录照常生效。
  Claude Code 写 `ANTHROPIC_BASE_URL`，Codex 写 `openai_base_url`（ChatGPT 登录的请求也走这里），
  Grok 写 `[endpoints] cli_chat_proxy_base_url`。只有 Claude Code 的文档写明了订阅登录可以走
  gateway；Codex 与 Grok 用订阅登录走代理，官方文档没写，请自行评估账号风险，拿不准就只用 hook。
- **代理要常驻**：启用 proxy 方式后，代理不运行时这些 agent 会连不上。用 `redact proxy` 前台运行，
  或给 `daemon` / `service install` 加 `--redact-proxy`。代理只监听本机地址，拒绝带 `Origin` 的浏览器请求。
- **Codex**：新 hook 要在 Codex 里运行 `/hooks` 审核信任后才会执行。Codex 默认用 zstd 压缩请求，
  Python 3.14 之前没有内置 zstd，安装代理时会同时写入 `features.enable_request_compression = false`。
  Codex 先尝试 WebSocket，代理返回 426 后它会改用 HTTP。
- **还原**：占位符与原值的对照表保存在 `redact/vault.json`（0600），默认保留 30 天。
  思考过程（thinking / reasoning）不还原，它带签名，必须原样回传。
- **本地日志仍有原文**：各 agent 自己的会话日志在脱敏之前写入，原文还在本机。
- **拦截记录**：Dashboard 设置页显示累计拦下的敏感数据量、阻断的提示词次数，以及最近 100 条拦截
  事件的时间轴表格。日志只记录时间、来源、命中类别/数量和字节数，不保存原值或上下文。
- **规则**：内置 OpenAI / Anthropic / xAI / GitHub / GitLab / AWS / Google / Slack / Stripe / npm /
  Hugging Face 密钥、私钥块、JWT、`Bearer`、URL 里的密码和 `password=...` 这类赋值；另外会精确匹配
  名字含 `TOKEN`、`SECRET`、`API_KEY`、`PASSWORD` 的环境变量的值。个人信息类规则覆盖邮箱、手机号、
  银行卡号（Luhn 校验位）、身份证号（校验码）、美国 SSN（只认实际发放的号段）、护照号（跟在
  passport / 护照 / パスポート 后面）、生日（跟在生日 / 出生 / DOB / born 后面）、IBAN（mod-97 校验位）、
  MAC 地址、序列号（跟在 S/N / Serial / 序列号 后面）、终端提示符或 ssh 命令里的 `user@host`，以及 `hostname:` / `user:`
  这样的行。两类规则默认关闭，需要时在 `enabled_rules` 里显式开启：`/home/`、`/Users/`、`C:\Users\` 主目录里的
  用户名（智能体每次请求都会带上所在目录），以及公网 IP（日志和配置里到处都是；内网、本机和文档示例地址永不替换）。
  `redact/config.json` 可以调整：

```json
{
  "dotenv_files": ["~/project/.env"],
  "literal_values": ["corp-internal-value"],
  "extra_patterns": [{"name": "corp_id", "pattern": "CORP-[0-9]{8}"}],
  "allow_patterns": ["^AKIAIOSFODNN7EXAMPLE$"],
  "disabled_rules": ["jwt"],
  "enabled_rules": ["home_username", "public_ipv4", "public_ipv6"],
  "prompt_action": "block",
  "restore": true,
  "vault_ttl_days": 30
}
```

dsh 没有能改写内容的 hook，只能走代理：用 `redact upstream set <名称> <上游地址>` 登记它的上游，
再把 dsh 那个 provider 的 `baseURL` 改成 `http://127.0.0.1:8790/<名称>`。

以上操作都可以在 Dashboard 设置页的「密钥脱敏」一块里完成。

## 数据与安全

卸载服务不会删除监控数据。状态目录（默认 `~/.a-token-monitor`）内各文件：

| 文件 | 内容 |
| --- | --- |
| `monitor.sqlite3` | 会话登记、额度快照和恢复记录 |
| `usage-index.sqlite3` | 用量索引与增量读取检查点 |
| `traffic-alerts.sqlite3` | 异常流量告警历史 |
| `service.json` | `service install` 保存的 daemon 配置（三个平台一致） |
| `scan-dirs.json` | 设置页保存的 Web 扫描目录覆盖配置 |
| `content-access.json` | 设置页保存的 Web 内容开关 |
| `settings.json` | 设置页保存的 Web 保留天数覆盖配置与时区设置 |
| `archives/` | 会话归档：`sessions-*.tar.gz`（旧命名 `codex-sessions-*` 仍可恢复）及 `.manifest.json`；迁移包：`bundle-*.tar.gz`（保留原文件） |
| `project-usage.json` | 项目目录占用的手动项目和「中间结果」标记（权限 0600，原子写入） |
| `prompts.sqlite3` | 提问索引：脱敏并截断到 4 KiB 的历史提问及各会话文件签名（仅开启内容摘要时生成，见下） |
| `redact/` | 脱敏：`config.json` 规则、`web.json` 设置页保存的代理设置、`key` 占位符密钥、`vault.json` 占位符对照表、`events.jsonl` / `stats.json` 拦截记录与累计统计、`backups/` 改动前的 agent 配置备份 |

提问索引 `prompts.sqlite3` 只在开启内容摘要时建立：带 `--alert-context-content`
（或在设置页打开内容开关）且有状态目录的 `daemon` / Dashboard 会在后台增量扫描会话日志，
`prompts search --alert-context-content` 也会在查询前补齐同一个文件。入库的只有用户提问，
先脱敏常见 token、密码和 API Key，再按 UTF-8 截断到 4 KiB；未变化的会话文件只比对签名，
不重读正文。文件权限为 0600。网页开关关闭时保留该文件，只停止索引。不再需要时，先关掉
网页开关、去掉 `--alert-context-content`（`service install` 需重新安装）并停止 daemon 后，
直接删除 `prompts.sqlite3` 即可；直到再次打开内容摘要前不会重新生成。

Dashboard 除页面和只读接口外，只接受以下写接口：`POST /api/alerts`（告警已读与清理）、
`/api/housekeeping`（归档、清理、恢复与迁移包打包/解压）、`/api/project-usage`（项目扫描、预览与删除）、`/api/scan-dirs`、`/api/history`、
`/api/timezone`（设置页的扫描目录、历史数据与时区）、`/api/content-access`（提问检索与
告警内容摘要开关）、`/api/update`（立即检查更新）、`/api/packages`（旧版本残留清理，默认允许，每次仍需勾选并确认）、
`/api/redact`（密钥脱敏开关与规则）、`/api/subscription-prices`（套餐与月费）和
`/api/banked-resets`（重置卡）。
它们都要求 `Content-Type: application/json` 并限制请求体大小；其余路径的 POST 返回 405。
页面默认没有鉴权，使用 `--dashboard-host 0.0.0.0` 暴露到局域网时请确认
网络内的其他设备可信。

## 开发验证

```bash
python -m pytest tests/ -q    # 或 python -m unittest discover -s tests -v
ruff check src tests
python -m mypy                # 类型检查（范围见 pyproject.toml）
python -m coverage run -m pytest -q && python -m coverage report
```

CI 在 Linux / macOS / Windows × Python 3.10 / 3.13 全矩阵跑同一套测试；
平台专有能力（符号链接、POSIX 权限位、`/proc`）由测试装饰器显式跳过。覆盖率（门槛 78%）
和 mypy 只在 ubuntu / 3.13 跑一次。代码结构、新增 agent 的步骤和项目约定见
[CONTRIBUTING.md](CONTRIBUTING.md)。

## 许可证

GNU General Public License v3.0 或更新版本（`GPL-3.0-or-later`），完整条款见
[LICENSE](LICENSE)。

Copyright (C) 2026 [pantlive](https://github.com/pantlive)

可以自由使用、修改和分发本程序；但分发本程序或其修改版时，必须同样以 GPL
授权，并一并向接收者提供完整源码，不得附加额外限制。
