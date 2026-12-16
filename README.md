<div align="center">

# XJTUCourtMaster

**面向西安交通大学体育场馆的预约管理 Web 应用**

浏览场馆 · 编排预约任务 · 跟踪执行结果 · 管理订单 · AI 辅助操作

Python 3.10+ · Flask · MySQL · APScheduler · Bootstrap 5

[功能概览](#功能概览) · [界面导览](#界面导览) · [快速开始](#快速开始) · [使用流程](#使用流程) · [配置说明](#配置说明) · [开发与验证](#开发与验证)

</div>

XJTUCourtMaster 把场馆浏览、学校登录、场次缓存、预约任务、订单同步和后台管理组织到同一个界面。用户可以按目标日期与时段挑选场地、建立候选队列，并在任务详情中查看实际提交过程；管理员可以维护允许名单、处理反馈、发送留言和检查历史任务。

项目保留底层认证与预约执行代码，同时提供 Flask 服务、MySQL 持久化、后台调度和 AI 工具调用接口。它依赖学校侧服务与有效账号，**创建任务不代表预约成功；请以学校订单和支付状态为准**。

> 本文对应 2026-12-09 整理的源码快照。下方 24 张图片由当前项目模板、CSS 和 JavaScript 在本地 Chromium 中实际渲染并截图；账号、场馆记录、任务、订单使用合成演示数据。图片用于说明界面与操作入口，不代表真实预约结果。截图没有使用生产数据库、登录凭证或有效入场码。

## 功能概览

| 模块 | 已实现的能力 |
| --- | --- |
| 登录与账号 | 普通用户、管理员、允许登录名单、学校认证、短信 MFA、登录状态刷新、待验证记录 |
| 场馆与场次 | 卡片浏览、关键词搜索、收藏、日期切换、缓存读取、主动获取场次、场次矩阵 |
| 预约任务 | 金色单场任务、紫色候选任务、候选顺序、多时段候选、去重检查、取消与归档 |
| 后台执行 | 名义开放时间与提前发送分离、通道独立连接复用、认证预热、验证码池、数据库候选快照、任务恢复 |
| 历史推荐 | 全站近 90 天按场馆和时段汇总成功率，展示样本和订单数，绿色微光推荐、悬停说明、确认弹窗参考 |
| 结果核对 | 任务日志、提交状态、回执丢失后的订单核对、成功订单归因、待确认结果保留 |
| 我的场次 | 学校订单同步、支付状态、订单详情、凭据页面、截图与打印入口 |
| 场次共享 | 交易市场页面、使用申请、接受或拒绝、撤回、凭据访问判断 |
| 管理后台 | 用户总览、允许名单、身份视角切换、定向与全体留言、反馈工单、成员场次汇总、归档分析 |
| AI 助手 | 角色化工具、场馆与任务查询、创建任务、运行诊断、流式回答、会话持久化、工具审计 |

当前是一个单体 Python 项目，前端使用服务端模板和原生 JavaScript，**不需要 Node.js 构建前端**。Playwright 用于浏览器截图等功能，普通页面请求不需要启动浏览器。

## 界面导览

截图原文件位于 [`docs/screenshots/`](docs/screenshots/)。桌面视口为 **1440 × 1080**，手机示例为 **390 × 844**。场馆封面使用项目自带 SVG 占位图，避免将真实现场照片和账号资料混入演示。

### 登录与浏览

**01 · 登录入口。** 公告、学校账号登录和系统使用提示集中展示；管理员使用部署者配置的独立账号。

![登录入口](docs/screenshots/01-login.png)

**02 · 短信验证。** 学校认证触发 MFA 时，登录页显示验证码输入流程。演示手机号不对应真实用户。

![短信验证](docs/screenshots/02-login-mfa.png)

**03 · 场馆广场。** 查看场馆、位置、开放提前量和场地数量，从卡片进入场次详情。

![场馆广场](docs/screenshots/03-home.png)

**04 · 搜索结果。** 示例输入“羽毛球”后，卡片列表缩小为匹配场馆。

![场馆搜索](docs/screenshots/04-search.png)

**05 · 我的收藏。** 收藏常用场馆后，可以从这里直接进入场次矩阵。

![我的收藏](docs/screenshots/05-favorites.png)

### 选择场次与查看任务

**06 · 场次矩阵。** 按时段和场地查看可预约、已占用等状态。切换日期读取本地缓存，“获取当前日期”才主动更新学校场次。

![场次矩阵](docs/screenshots/06-venue-matrix.png)

**07 · 任务确认。** 在矩阵中选择场地后打开确认弹窗，检查时段、场地和任务类型，再决定是否提交。

![任务确认弹窗](docs/screenshots/07-task-selection.png)

**08 · 我的任务。** 同时展示总状态、缓存校验状态与预约执行状态；“待订单确认”保留了回执尚未确认的语义。

![我的任务](docs/screenshots/08-tasks.png)

**09 · 任务详情。** 查看候选顺序、计划时间和执行日志。当前代码还会保存创建时的候选参数快照，便于事后核对。

![任务详情与日志](docs/screenshots/09-task-detail.png)

**10 · 我的场次。** 点击“查看凭据”，在订单列表内查看订单页和二维码两张截图。

![我的场次](docs/screenshots/10-my-courts.png)

### 反馈与 AI

**11 · 联系管理员。** 按预约问题、账号问题或功能建议提交工单，并查看处理状态。

![提交反馈](docs/screenshots/11-feedback.png)

**12 · 反馈详情。** 用户问题与管理员答复保留在同一条工单中。

![反馈回复](docs/screenshots/12-feedback-detail.png)

**15 · AI 助手。** 侧栏提供快捷任务与对话入口。截图展示界面入口；真实模型响应需要自行配置兼容 API。

![AI 助手侧栏](docs/screenshots/23-ai-assistant.png)

### 管理与移动端

**16 · 管理员总览。** 汇总用户、允许名单、场馆、场次与进行中的任务。

![管理员总览](docs/screenshots/15-admin-dashboard.png)

**17 · 允许登录名单。** 新增成员、编辑备注并启用或停用登录资格。

![允许登录名单](docs/screenshots/16-admin-allowlist.png)

**18 · 用户留言。** 支持指定成员或全体成员，区分普通、重要和其他类别，并跟踪确认状态。

![管理员留言](docs/screenshots/17-admin-messages.png)

**19 · 反馈管理。** 按成员、类别和状态筛选工单，进入详情答复。

![反馈工单管理](docs/screenshots/18-admin-feedback.png)

**20 · 成员场次汇总。** 按日期汇总成功场次和目标任务，并提供成员筛选入口。

![成员场次汇总](docs/screenshots/19-admin-summary.png)

**21 · 归档任务分析。** 任务从活动列表移除后，仍可在归档页面按用户或结果查询。

![归档任务分析](docs/screenshots/20-admin-archive.png)

**22 · 内置操作手册。** 登录、选场、创建任务和结果查看的说明也可以在站内阅读。

![站内操作手册](docs/screenshots/21-guide.png)

**23 · 手机浏览。** 展示窄屏下的导航与单列场馆卡片；宽矩阵和表格可横向滚动。

<img src="docs/screenshots/22-mobile-home.png" alt="手机端场馆广场" width="390">

### 历史数据与推荐

**24 · 推荐场次。** 可预约的绿色按钮以轻微呼吸光提示历史表现较好的时段；悬停或键盘聚焦查看成功次数、已确认任务样本数和确认订单数。金色单场选择与紫色候选选择仍使用原来的颜色和交互。

![历史推荐与场次矩阵](docs/screenshots/24-history-recommendations.png)

**25 · 确认前参考。** 创建任务的原有弹窗增加按所选时段去重的历史参考，不更改场地、候选顺序或提交参数。

![确认弹窗中的历史参考](docs/screenshots/25-history-confirmation.png)

**26 · 手机端提示。** 点击时段旁的信息按钮阅读同一组统计；手机布局与系统“减少动态效果”偏好均受支持。

<img src="docs/screenshots/26-history-mobile.png" alt="手机端历史推荐提示" width="390">

统计口径为全站近 **90 天的自动预约任务**，按 **场馆＋时段** 汇总，不区分同一时段内的具体场地，也不把并发请求数当作样本数。同一任务在活动表和归档表中只计一次；手动立即执行、取消、未发出请求的明确零次提交失败和未确认结果不进入已确认分母。订单后续核对成功时优先视为成功；多时段候选只有能确认实际尝试时段时才归入对应时段，避免把一次任务复制给所有候选。

页面同时展示“成功数 / 已确认样本数”和去重后的确认订单数。历史任务明确成功但旧订单记录已缺失时，可进入成功率，推荐所需的订单门槛仍单独检查。推荐至少需要 **10 个已确认样本、5 笔可归因的确认订单**，且同馆另有足够样本的时段可供比较；按 Wilson 置信下界筛选相对可靠的表现，超过同馆总体成功率后再从合格时段中取前约三分之一。没有足够证据时只显示历史值，不强行标记推荐。

查询只读取聚合所需字段，限定读取行数并缓存 60 秒；数据库暂不可用或历史量超过安全上限时隐藏参考，选场和创建任务继续按原流程运行。页面和公开接口中的这份参考不包含账号、订单号或其他成员明细。**推荐反映历史表现，不承诺本次成功。**

## 工作原理

```mermaid
flowchart LR
    Browser[浏览器：模板 / 原生 JS] --> Web[Flask 路由 main.py]
    Web --> Services[业务编排 services.py]
    Web --> AI[AI 路由与角色工具 llm_model]
    Services --> DB[(MySQL)]
    Services --> Scheduler[APScheduler 后台任务]
    Scheduler --> Bridge[LegacyBookingBridge]
    Bridge --> Auth[学校登录 / MFA]
    Bridge --> Booking[学校场馆与预约服务]
    Bridge --> Pool[本地验证码池]
    AI --> DB
    AI --> Services
    AI --> Model[配置的兼容模型 API]
```

### 一次任务的生命周期

1. **确定目标**：选择实际使用日期、场馆和时段；系统依据场馆提前开放天数计算开放日。
2. **确认缓存与候选**：创建时校验场次缓存和候选列表，保存候选顺序及参数快照。
3. **注册调度**：安排缓存校验、认证预热和预约执行。当前实现围绕本地时间 08:40 的开放点计算任务时间，修改学校适配时需同步检查这一假设。
4. **执行预约**：从数据库读取既定候选，使用预热会话与验证码池完成提交；名义开放时刻独立于提前发送点，提前拒绝后等到开放点再试。每条提交通道持有独立会话并跨轮复用连接，重新认证后重建，任务退出时关闭；预约循环中不重新抓取场次列表。
5. **确认结果**：成功回执写入任务与成功记录；若提交后响应丢失，则停止继续提交并转入本人订单核对。
6. **保留证据**：任务详情展示阶段日志、结果信息和候选快照。删除或清理过期任务走归档路径。

### 如何理解任务状态

| 状态 | 含义与建议 |
| --- | --- |
| `SCHEDULED` | 已保存并安排执行，尚未进入预约阶段。 |
| `PREPARING` / `PREPARED` | 正在准备或已完成相应准备阶段。 |
| `PREPARE_FAILED` | 准备阶段失败；代码支持恢复检查，不等同于学校已经拒绝预约。 |
| `BOOKING` | 正在执行预约。 |
| `AWAITING_ORDER` | 已提交但缺少完整回执，等待订单核对。先查看“我的场次”，避免马上创建重复任务。 |
| `ORDER_UNCONFIRMED` | 本轮核对结束仍未确认归属，保留不确定结果；后续订单同步仍可能提供证据。 |
| `SUCCESS` | 系统确认预约成功；仍应查看学校订单是否需要支付。 |
| `FINISHED` / `FAILED` | 本轮结束或失败，结合日志判断是没有候选、没有发出请求还是响应异常。 |
| `CANCELLED` | 已取消本地任务，不应理解为已经取消学校侧订单。 |

总状态、准备状态与预约状态是不同字段，应结合阅读。**网络超时不等于学校没有创建订单，任务成功也不等于已完成支付。**

## 快速开始

### 1. 准备环境

- Python **3.10 或更高版本**；本次回归验证使用 Python 3.13。
- 可连接的 MySQL，支持 InnoDB 和 `utf8mb4`；建议使用 MySQL 8 系列。
- Linux 是主要部署环境。Gunicorn 和调度器进程锁依赖 Unix 行为，Windows 不作为本文的服务部署目标。
- 服务端需要访问学校认证和场馆服务；启用 AI 时还需访问所配置的模型 API。

```bash
git clone https://github.com/SheepAndPiggy/XJTUCourtMaster.git
cd XJTUCourtMaster
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
mkdir -p data logs
```

如果要使用订单网页截图功能，还需安装浏览器运行时：

```bash
.venv/bin/python -m playwright install chromium
```

Linux 主机若缺少浏览器动态库，可按 Playwright 提示安装系统依赖。只浏览页面、管理任务时不必为此额外启动 Chromium。

### 2. 创建数据库与专用账号

以有数据库管理权限的账号执行下面的 SQL，将示例密码替换为自己的值：

```sql
CREATE DATABASE xjtu_court_credict
  CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'court_app'@'127.0.0.1'
  IDENTIFIED BY 'replace-with-your-database-password';
GRANT ALL PRIVILEGES ON xjtu_court_credict.*
  TO 'court_app'@'127.0.0.1';
```

`credict` 是项目沿用的数据库拼写，**不是文档笔误**；也可以通过 `DB_NAME` 使用其他库名。数据库账号需要建表、建索引和增补列的权限，因为应用启动时会运行 `ensure_app_tables()`，随后初始化底层场馆与场次表。数据库必须先存在并可达。

### 3. 编辑配置

打开 `.env`，至少设置：

```dotenv
SECRET_KEY='替换为独立随机值'
ADMIN_USERNAME='admin'
ADMIN_PASSWORD='替换为强管理员密码'
DB_HOST='127.0.0.1'
DB_PORT=3306
DB_NAME='xjtu_court_credict'
DB_USER='court_app'
DB_PASSWORD='替换为数据库密码'
APP_HOST='127.0.0.1'
PORT=5000
FLASK_DEBUG=false
```

生成随机值的例子：

```bash
python3 -c 'import secrets; print(secrets.token_hex(32))'
```

不要使用代码中的默认管理员密码。未设置 `SECRET_KEY` 时，程序会在 `data/.secret_key` 生成并保存随机值；它影响现有浏览器会话，迁移时应妥善保留。

### 4. 启动并检查

本地调试：

```bash
bash start.sh flask
```

长期运行建议使用 Gunicorn：

```bash
bash start.sh gunicorn
```

浏览器访问 `http://127.0.0.1:5000/login`。另开终端检查：

```bash
curl --fail http://127.0.0.1:5000/health
```

`start.sh` 会激活虚拟环境、加载并导出 `.env`、创建运行目录，再启动所选服务。**启用 AI 时尤其推荐这个入口**：AI 配置通过 `os.environ` 读取，而应用自己的 `.env` 解析器不负责把所有变量导出到环境。

### 5. 首次使用

1. 用配置的管理员账号登录，在“允许登录名单”添加自己的学校账号。
2. 退出管理员身份，用学校账号登录，按提示完成短信验证。
3. 进入场馆详情，选择目标日期并按需获取场次缓存。
4. 从矩阵选择场地，确认任务内容后创建任务。
5. 在“我的任务”查看状态，在“我的场次”核对学校订单与支付情况。

首次登录或主动获取场次会访问学校服务；加载本地页面成功本身不说明学校认证、订单或预约链路已经验证通过。

## 使用流程

### 普通用户

**选择日期。** “目标日期”是实际使用场地的日期，“开放日”是学校开始接受该日期预约的日期。例如提前 3 天开放时，12 月 12 日的目标日期对应 12 月 9 日开放。

**读取与刷新。** 日期切换优先展示数据库记录；需要新数据时使用“实时获取”。若学校当前不提供目标日期的数据，界面不能凭空生成可用场次。

**单场与候选。** 在矩阵上方选择任务类型，点击可选格子，再点取消。金色选择表示分别建立任务，紫色选择表示按候选队列尝试。创建前请阅读确认弹窗，特别是涉及多个时段时的候选顺序。

**查看结果。** 优先检查任务状态和对应订单，而不是仅凭一条日志判定成功。处于“待订单确认”的任务可能已经在学校生成订单，可主动同步本人订单后再判断。

**取消与归档。** 启动前可取消或归档。进入执行或核单状态后，系统会保留任务等待结果，避免覆盖真实回执。归档任务和日志一起提交，失败时保留原记录。学校订单仍由学校系统管理。

**区分实单和沙箱。** “我的任务”中的“立即真实预约”会联系学校。登录后从账号旁的“预约沙箱”打开交互研究报告。阅读报告只加载静态图表数据，不会发单或修改任务。

### 预约策略与实验

正式任务按本地时区的 08:40 执行。准备、登录与场次快照仍提前处理。首次调用提交接口最多提前 20 ms。这个上限来自不同延迟场景的折中，无法据此推断学校服务器的实际开窗时间。任务详情的“提交时间线”记录各通道相对本机计划开放点的偏差和调用耗时。

| 情况 | 后续操作 |
| --- | --- |
| 连接超时或明确未提交 | 保留候选。开放后按 100 ms 起步的指数退避加入 ±20% 抖动，基准最多 1200 ms。 |
| 明确未开场 | 尚未到开放点就等到该时刻，已到则按退避策略重试。 |
| 明确已占用 | 队列移到下一候选，单场停止。 |
| 明确成功、超配额 | 停止提交。 |
| 读取超时、异常回执或结果不明 | 停止所有后续轮次，核对本人的订单。默认从结束后约 15、60、120、300、600 秒核对，无法确认时保留未确认状态。 |

最多 6 轮，每轮沿用任务指定的通道数。连接和回执超时分别为 800 和 4500 ms。开放 10 秒后不再发起新一轮，已在途请求仍等待结果。服务器未提供幂等保证，已在途的并发请求无法撤回，单路的重复风险更低。

**交互报告。** `/booking-lab` 用四节内容解释请求到达、单场概率、带平均请求预算的策略搜索和模型验证。滑动时间轴和曲线、切换场景、选中热图格子或调整删失示例的等待上限，都在浏览器本地完成。历史任务仅展示匿名汇总，和模拟样本分别标注。模拟结果无法直接推断学校的开场时刻。

**复现表格与热图。** 在项目根目录运行 `.venv/bin/python -B -m scripts.build_booking_report`，用已有事件模拟器生成 `static/booking-report.json`。每个场景 50 个策略，训练和留出各 1,024 局。每格保存选参获场数和请求数（`wins`、`calls`）、留出获场数和请求数（`held`、`cost`）、留出未确认局数（`uncertain`），以及同种子配对比较中仅该策略或仅基线获场的局数（`gain`、`loss`）。`tests/test_booking_report.py` 用数值积分和独立抽样核对单场解析解，另行复算每个场景的基线与最优点。

**兼容接口。** 原有登录及 CSRF 保护下的 `POST /api/booking-lab/compare` 和 `POST /api/booking-lab/race` 仍可用于独立实验。报告页不调用这些接口。参数范围见 `app/service/booking_lab.py`。

### 管理员

- **成员管理**：允许名单控制普通用户能否进入系统；总览提供用户及任务统计和身份视角切换。
- **沟通处理**：定向留言适合账号或任务说明，全体留言适合公告；反馈通过工单回复与关闭状态跟踪。
- **结果检查**：场次汇总按目标日期查看成功场次和任务；归档分析保留历史结果，不应作为实时订单数据的唯一来源。
- **删除用户**：涉及账号及关联数据，应在确认影响后操作。

## 配置说明

基础配置集中在 [`app/config/env.py`](app/config/env.py)，Web worker 配置在 [`gunicorn.conf.py`](gunicorn.conf.py)，AI 配置在 [`llm_model/config.py`](llm_model/config.py)。

### 基础与运行参数

| 变量 | 代码默认值 | 说明 |
| --- | --- | --- |
| `APP_HOST` / `PORT` | `0.0.0.0` / `5000` | 监听地址与端口；`.env.example` 为本地访问选用 `127.0.0.1`。 |
| `FLASK_DEBUG` | `false` | 调试开关，长期运行应关闭。 |
| `TZ_NAME` | `Asia/Shanghai` | 调度和页面日期的默认时区。 |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | `admin` / `admin` | 部署前必须替换密码。 |
| `DB_HOST` / `DB_PORT` | `127.0.0.1` / `3306` | MySQL 地址。 |
| `DB_USER` / `DB_PASSWORD` | `root` / `admin` | 建议改为仅能访问项目数据库的专用账号。 |
| `DB_NAME` | `xjtu_court_credict` | 项目数据库名称。 |
| `GUNICORN_WORKERS` | `25` | 也接受 `WEB_CONCURRENCY`；示例从 2 个 worker 起步，按资源调整。 |
| `GUNICORN_TIMEOUT` | `120` | Web worker 超时，单位秒。 |
| `SCHEDULER_WORKERS` / `SCHEDULER_HOT_WORKERS` | `24` / `12` | 后台普通与热点线程池，和 Web worker 数量不同。 |
| `SMS_FORWARDER_SECRET` | 未配置 | 短信转发接口的共享密钥。 |
| `SMS_MFA_WAIT_SECONDS` | `180` | MFA 等待窗口。 |

代码保留 `AUTO_IMPORT_XLSX`、`VENUE_XLSX` 和 `FIELD_XLSX` 的兼容配置，但当前 `ExcelBootstrapper` 已不执行 Excel 导入。新部署应通过学校场馆数据获取流程填充数据库，不需要准备旧 Excel 文件。

### 预约与上游适配

| 变量 | 代码默认值 | 用途 |
| --- | --- | --- |
| `BOOKING_BOOT_LEAD_SECONDS` | `45` | 执行任务相对开放点的启动提前量。 |
| `BOOKING_AUTH_PREWARM_LEAD_SECONDS` | `600` | 首次认证预热提前量。 |
| `BOOKING_AUTH_CONFIRM_LEAD_SECONDS` | `120` | 开放前认证复核提前量。 |
| `BOOKING_EARLY_SUBMIT_SECONDS` | `5` | 首次发送的额外提前量；不改变名义开放时刻。 |
| `BOOKING_LOCAL_OPEN_BIAS_SECONDS` | `3.85` | 准备时间参考量。与额外提前量相加后，真实提交最多提前 20 ms。 |
| `BOOKING_MAX_PARALLEL_SUBMITTERS` | `3` | 配置允许的并发提交上限。 |
| `CAPTCHA_FETCH_WORKERS` | `8` | 验证码获取线程数。 |
| `CAPTCHA_REALTIME_REFILL_ENABLED` | `true` | 验证码池运行中补充。 |
| `COURT_DEFAULT_TIMEOUT` | `10` | 底层默认请求超时。 |
| `COURT_PAY_CONNECT_TIMEOUT` / `COURT_PAY_READ_TIMEOUT` | `0.5` / `0.5` | 提交请求基础超时；执行策略还会按阶段调整。 |
| `COURT_VERIFY_SSL` | `true` | HTTPS 证书验证。 |

`XJTU_LOGIN_HOST`、`XJTU_ORG_HOST`、`XJTU_APP_HOST`、`COURT_BOOKING_APP_ID`、`COURT_REDIRECT_URI` 等用于学校侧适配。路径、公钥、返回格式、开放时间和预约政策可能变化，换环境需逐项核对，不能仅替换域名就假设可用。

`CAPTCHA_DB_PATH` 默认指向 `data/captchas.data`，学校公钥缓存为 `data/public_key.txt`，这些是运行时文件。缺少公钥缓存时，认证代码会尝试从学校公钥接口获取。

### AI 助手

模型连接使用 OpenAI 兼容客户端，历史配置变量沿用 `DEEPSEEK_*` 名称：

```dotenv
DEEPSEEK_API_KEY='your-api-key'
DEEPSEEK_BASE_URL='https://api.deepseek.com'
DEEPSEEK_MODEL='deepseek-chat'
DEEPSEEK_AUTH_HEADER='authorization'
DEEPSEEK_TIMEOUT=60
DEEPSEEK_THINKING=false
DEEPSEEK_REASONING_EFFORT='high'
```

模型标识必须由自己的服务商支持。代码中保留自定义模型清单，其存在不表示任意服务商都提供这些模型，也不应当作最新模型推荐。自托管 LiteLLM 网关如使用专用请求头，可设置 `DEEPSEEK_AUTH_HEADER=x-litellm-api-key`；余额接口可用 `DEEPSEEK_BALANCE_URL` 单独指定。

AI 工具根据普通用户和管理员角色构建，支持查询场馆、读取任务日志、诊断结果、建立预约任务等。生产 Web 会话使用 MySQL 会话存储和工具审计；AI 错误或未设置密钥时，普通预约管理页面仍可工作。

## 部署与维护

### 单机运行

推荐通过反向代理提供 HTTPS，Gunicorn 监听本机端口。部署前配置 `.env`、数据库和目录写权限，再用前述启动命令验证。

仓库的 `install_system_service.sh` 与 `install_system_service_fixed.sh` 是既有部署脚本。**脚本含 `/opt/XJTUCourtMaster` 和 `User=dan` 等固定值，并会写入、启用及重启系统级服务**，不是通用安装器，应先改为自己的路径、账号和服务策略。修正版通过 shell 加载 `.env`，适合需要完整导出 AI 配置的部署。

### 调度器边界

多个 Gunicorn worker 通过本机 `fcntl` 文件锁选出调度进程，避免各 worker 同时注册任务。这是**同机进程协调机制**，不是跨主机分布式锁。

多台服务器连接同一生产数据库，或多个独立容器拥有各自锁文件时，可能重复调度。仓库没有完整的分布式选主方案，多实例部署前需单独设计调度职责。

### 更新与备份

先安排维护窗口，备份数据库、`.env`、`data/.secret_key` 和必要运行数据，再更新源码、安装依赖和重启。启动阶段会增补表结构，回滚源码不等于回滚数据库。

运行日志默认写到 `logs/`，包含应用、错误、访问及预约相关日志；Gunicorn 有独立访问和错误日志。项目提供字段脱敏，但不要据此将整份生产日志视为可公开资料。

## 开发与验证

### 目录结构

```text
XJTUCourtMaster/
├── main.py                      # Flask 应用、页面与 HTTP 路由
├── services.py                  # 数据访问、业务规则、预约桥接、后台调度
├── app/
│   ├── config/                  # 配置、学校接口地址、日志
│   ├── data/                    # 底层数据结构和数据库存储
│   ├── service/                 # 认证、预约请求、验证码及内容处理
│   └── scheduler.py             # 底层调度相关实现
├── llm_model/                   # AI 客户端、角色工具、会话与审计
├── templates/                   # Jinja2 页面模板
├── static/                      # CSS、JavaScript、SVG 占位图
├── tests/                       # 候选、可靠性、审计与参数截断回归
├── scripts/                     # 开发与运维诊断工具
├── docs/
│   ├── screenshots/             # 本文 23 张演示截图
│   ├── ai_assistant_manual.md    # AI 助手说明
│   └── booking_anti_risk_and_speed_plan.md
├── data/                        # 本地运行数据，不纳入版本控制
├── .env.example                 # 可复制的配置模板
├── requirements.txt             # 运行依赖
├── requirements-dev.txt         # 验证依赖
├── gunicorn.conf.py             # Gunicorn 配置
└── start.sh                     # 环境加载与启动入口
```

### 本地测试

在项目根目录执行：

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests -q
```

本次本地完整回归为 **97 passed, 4 subtests passed**。测试使用替身、内存 SQLite 和本机 HTTP/1.1 回环服务，验证候选顺序、提交后超时、订单核对、结果归因、日志失败隔离、候选快照、开放前后重试边界、通道会话隔离与 TCP 连接复用、统计去重与异常口径、时间格式兼容和推荐模板。浏览器另外检查推荐提示、原有选场与候选交互、确认弹窗、手机布局和减少动画效果；它不是学校真实预约成功率测试，也不覆盖所有生产接口。

截图验证还检查页面标题、非空内容、JavaScript 错误、搜索筛选、场地选择弹窗、AI 侧栏和移动端布局。

`scripts/smoke_http.py`、`scripts/smoke_test.py` 等依赖实际部署环境或数据库。即使脚本以“只读”为目标，导入应用仍可能初始化表结构、触发本地运行逻辑，执行前应阅读脚本并选择测试环境。

历史诊断脚本 `analyze_api_responses.py`、`measure_tool_size.py`、`verify_archive.py` 使用 `XJTU_TEST_USERNAME` 指定测试账号，不再内置真实学号。这些脚本仍含既有部署路径或固定测试日期，须先调整到隔离测试环境后使用。

## 常见问题

| 现象 | 优先检查 |
| --- | --- |
| 启动后退出、无法打开登录页 | `.env`、数据库是否创建、账号主机匹配、建表权限及 `logs/error.log`。 |
| `ModuleNotFoundError` | 确认使用 `.venv/bin/python` 或 `start.sh`，依赖装在同一环境。 |
| 普通用户不能登录 | 允许名单是否启用、学校账号是否有效、是否还需短信验证。 |
| 场馆或日期没有场次 | 区分缓存为空与学校未开放数据，检查日期，再按需主动获取。 |
| AI 未启用 | 检查 key、模型标识、base URL、认证头和环境变量导出。 |
| 任务一直等待 | 核对目标日期、开放日、服务器时间和调度主进程，检查日志。 |
| 提交超时但订单成功 | 保留不确定性，先同步“我的场次”，不要把超时直接当失败重试。 |
| 成功后没有入场资格 | 查看学校订单、支付期限和状态，本地状态不是支付凭证。 |
| 页面截图功能报错 | 安装 Chromium 及系统库，检查内存、超时和学校资源可达性。 |

## 当前边界

- 学校接口和政策可能变化，项目不保证持续兼容或预约成功。
- 依赖按版本范围安装，尚未提供完整锁文件和跨平台 CI 矩阵。
- 部分前端基础资源来自 CDN，受限网络环境可考虑固定版本并部署本地副本。
- 凭证、会话、订单和 AI 对话涉及私有信息。限制数据库及服务访问，保护备份，不公开运行数据。
- 多机调度、支付处理和入场核验不由本文演示或测试结果证明。

维护时优先从 `main.py` 路由、`services.py` 业务实现与 `tests/` 回归用例核对行为。历史设计文档用于理解背景，若与源码冲突，以当前实现为准。
