<div align="center">

<img src="https://raw.githubusercontent.com/github/explore/main/topics/python/python.png" alt="Python" width="72" />

# XJTUCourtMaster

<p><strong>面向校园体育场馆预约场景的 Web 化自动预约系统</strong></p>

<p>
  在底层自动登录、场馆抓取、场次获取与预约提交能力之上，进一步封装了<br/>
  <strong>用户体系、任务调度、数据库持久化、后台管理、日志复盘</strong> 等完整能力。<br/>
  既可作为个人或小范围团队的预约服务端使用，也适合作为二次开发的基础工程。
</p>

<p>
  <img alt="Python" src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" />
  <img alt="Flask" src="https://img.shields.io/badge/Flask-Web-000000?style=for-the-badge&logo=flask&logoColor=white" />
  <img alt="APScheduler" src="https://img.shields.io/badge/APScheduler-Task%20Scheduling-2E8B57?style=for-the-badge" />
  <img alt="MySQL" src="https://img.shields.io/badge/MySQL-Persistence-4479A1?style=for-the-badge&logo=mysql&logoColor=white" />
  <img alt="OpenCV" src="https://img.shields.io/badge/OpenCV-Captcha-5C3EE8?style=for-the-badge&logo=opencv&logoColor=white" />
  <img alt="Bootstrap" src="https://img.shields.io/badge/Bootstrap-UI-7952B3?style=for-the-badge&logo=bootstrap&logoColor=white" />
</p>

<p>
  <a href="#项目定位">项目定位</a> ·
  <a href="#整体架构">整体架构</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#管理员使用说明">管理员使用说明</a> ·
  <a href="#普通用户使用说明">普通用户使用说明</a> ·
  <a href="#技术说明">技术说明</a> ·
  <a href="#后续可优化方向">后续可优化方向</a>
</p>

</div>

---

## 项目定位

本项目的目标并非仅仅提供一个“到点发请求”的脚本，而是围绕校园体育场馆预约这一实际场景，构建一套**可部署、可管理、可追踪、可复盘、可扩展**的预约系统。

这一类场景通常具有以下特点：

1. 登录链路并不简单，往往涉及学校统一身份认证、MFA 检测、短信验证码验证等步骤；
2. 场馆与场次数据具有明显的时间窗口约束，并非任意时刻都可实时获取；
3. 抢场过程需要尽可能贴近开放时间点，并在较短窗口内持续尝试；
4. 实际使用中，用户需要的不只是“能运行”，还需要**状态可见、任务可管、日志可查、结果可复盘**。

因此，本项目最终形成了如下四层能力：

<table>
  <tr>
    <td><strong>网页交互层</strong></td>
    <td>提供用户登录、场馆浏览、任务创建、任务详情、管理员后台等可视化入口。</td>
  </tr>
  <tr>
    <td><strong>任务调度层</strong></td>
    <td>将“预取场次”和“正式抢场”拆分为两个后台阶段，并支持任务恢复与重挂载。</td>
  </tr>
  <tr>
    <td><strong>数据持久化层</strong></td>
    <td>将账号、会话、场馆、场次、任务、日志、成功记录统一落库到 MySQL。</td>
  </tr>
  <tr>
    <td><strong>预约执行层</strong></td>
    <td>复用底层自动登录、验证码处理、场次抓取和预约提交逻辑，作为真实执行核心。</td>
  </tr>
</table>

---

## 适用对象

### 面向部署者

如果希望自行搭建一个带网页管理、用户体系、任务调度和成功记录的预约服务端，本项目可以直接作为基础工程使用。典型工作包括：

- 配置 MySQL 与运行环境；
- 修改管理员账号、数据库连接与部署参数；
- 在可信环境中部署；
- 按实际学校规则调整时间策略、并发策略和页面展示。

### 面向普通使用者

如果仅希望借助系统完成日常预约，则主要关注以下事项即可：

- 是否已被管理员加入允许登录名单；
- 首次登录是否需要短信验证码；
- 如何查看场馆、创建任务、查看日志和确认成功记录。

下文会分别给出两类使用说明。

---

## 已实现的主要功能

<table>
  <thead>
    <tr>
      <th align="left">功能域</th>
      <th align="left">说明</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td><strong>用户登录</strong></td>
      <td>普通用户登录、管理员登录、首次建档、MFA 检测、短信验证码验证、强制重新登录</td>
    </tr>
    <tr>
      <td><strong>场馆浏览</strong></td>
      <td>场馆广场、搜索、收藏、我的收藏、场馆详情页、日期切换、场次矩阵展示</td>
    </tr>
    <tr>
      <td><strong>任务管理</strong></td>
      <td>创建预约任务、查看任务列表、查看任务详情、立即执行、取消任务、删除任务</td>
    </tr>
    <tr>
      <td><strong>执行支撑</strong></td>
      <td>场次预取、正式抢场、滑块验证码自动处理、会话恢复、服务器时间差估计</td>
    </tr>
    <tr>
      <td><strong>结果追踪</strong></td>
      <td>任务日志落库、成功订单记录、我的场次展示、管理员汇总视图</td>
    </tr>
    <tr>
      <td><strong>后台管理</strong></td>
      <td>允许登录名单维护、管理员视角切换、用户删除、全站统计信息查看</td>
    </tr>
  </tbody>
</table>

---

## 整体架构

### 架构概览

```mermaid
flowchart TD
    A[浏览器] --> B[Flask 路由层 main.py]
    B --> C[服务编排层 services.py]
    C --> D[Database]
    C --> E[BackgroundJobManager]
    C --> F[LegacyBookingBridge]
    F --> G[crawler.py]
    F --> H[captcha.py]
    F --> I[data.py / db.py]
    D --> J[(MySQL)]
    E --> J
    I --> J
```

### 关键链路

```mermaid
sequenceDiagram
    participant U as 用户
    participant W as Web 页面
    participant S as services.py
    participant DB as MySQL
    participant B as BackgroundJobManager
    participant L as Legacy 执行层

    U->>W: 登录 / 查看场馆 / 创建任务
    W->>S: 请求业务逻辑
    S->>DB: 读写用户、场馆、场次、任务
    U->>W: 提交预约任务
    W->>S: 创建 booking_job
    S->>B: 注册 prepare / booking 调度
    B->>L: 预取场次 / 正式抢场
    L->>DB: 更新日志与成功记录
    W->>DB: 展示任务详情与我的场次
```

---

## 项目结构

```text
.
├── README.md                        # 当前说明文档
├── main.py                          # Flask 入口：路由、权限、页面逻辑
├── services.py                      # 服务编排层：数据库、调度、桥接、页面数据组装
├── gunicorn.conf.py                 # gunicorn 启动配置
├── requirements.txt                 # Python 依赖
│
├── app/
│   ├── __init__.py                  # 日志初始化
│   ├── config/
│   │   ├── logging_config.py        # 日志配置
│   │   └── sys_config.py            # 学校端接口 URL 常量
│   ├── data/
│   │   ├── data.py                  # Venue / Field / BookingResult 等数据结构
│   │   └── db.py                    # 场馆、场次、凭证、会话等底层数据读写
│   ├── scheduler.py                 # 旧版调度逻辑（保留兼容）
│   └── service/
│       ├── crawler.py               # 登录、会话恢复、场馆抓取、场次抓取、预约提交
│       ├── captcha.py               # 滑块验证码识别与轨迹生成
│       └── utils.py                 # 公钥处理、device_id 生成等工具方法
│
├── templates/                       # Jinja2 页面模板
│   ├── login.html                   # 登录页 / MFA 验证页
│   ├── home.html                    # 场馆广场
│   ├── venue_detail.html            # 场馆详情 / 场次矩阵
│   ├── booking_form.html            # 创建预约任务页
│   ├── tasks.html                   # 我的任务
│   ├── task_detail.html             # 任务详情与日志
│   ├── my_courts.html               # 我的场次
│   ├── favorites.html               # 我的收藏
│   ├── guide.html                   # 操作手册页
│   ├── admin_dashboard.html         # 管理员总览
│   ├── admin_allowlist.html         # 允许登录名单
│   └── admin_booked_slots.html      # 成员成功场次汇总
│
├── static/
│   ├── css/style.css                # 自定义样式
│   └── img/                         # 场馆占位图标
│
└── data/
    └── public_key.txt               # 学校端登录公钥缓存
```

---

## 模块逻辑关系

下面这一部分适合在二次开发、定位问题或阅读源码前先通读一遍。

### 1. 入口层：`main.py`

负责以下事项：

- Flask 应用初始化；
- 配置项注册；
- 登录态控制与权限校验；
- 页面路由与表单提交处理；
- 管理员与普通用户视图切换。

### 2. 服务编排层：`services.py`

这是当前 Web 系统的中枢层，主要职责包括：

- MySQL 连接和建表；
- 场馆与场次页面数据组装；
- 任务创建、更新、删除、日志记录；
- 后台调度器封装；
- 与 legacy 抢场逻辑的桥接。

### 3. 执行层：`app/service/crawler.py`

这是“能否真正完成预约”的核心模块，负责：

- 学校端登录；
- Cookie / Session 恢复；
- 场馆与场次接口请求；
- 预约提交；
- 服务器时间差估计。

### 4. 验证码处理：`app/service/captcha.py`

负责滑块验证码识别和轨迹生成，是正式预约流程能否顺利发出的关键环节之一。

### 5. 数据建模：`app/data/data.py`

将接口返回统一抽象为：

- `Venue`
- `StockSlot`
- `Field`
- `BookingOrder`
- `BookingResult`

这使得页面层、数据库层和调度层之间可以共用同一套业务对象，而不需要反复处理原始 JSON。

### 6. 持久化层：`services.py` + `app/data/db.py`

一部分数据库逻辑在新的 Web 服务层中完成，一部分底层数据存取逻辑仍保留在旧模块中，共同完成：

- 凭证与会话保存；
- 场馆与场次缓存；
- 任务与日志落库；
- 成功订单记录。

---

## 完整业务流程

### 从“用户登录”到“成功预约”

<details open>
<summary><strong>步骤 1：登录与身份校验</strong></summary>

- 管理员通过 `ADMIN_USERNAME` / `ADMIN_PASSWORD` 直接登录后台；
- 普通用户需先存在于 `allowed_site_user` 且处于允许状态；
- 若凭证已存在于 `user_cred`，则直接校验并进入系统；
- 若为首次网页登录，则会触发 device_id 初始化、学校端登录检测，以及可能出现的 MFA 验证流程；
- 若需要短信验证码，系统会将中间状态写入 `pending_mfa_login`，前端切换为验证码输入流程。

</details>

<details open>
<summary><strong>步骤 2：会话建立与持久化恢复</strong></summary>

- 登录成功后，`UserSession` 会序列化保存请求头、Cookie 等会话信息；
- 后续执行任务时，系统会优先尝试内存会话，其次尝试数据库恢复，最后才执行重新登录；
- 该设计可以显著减少频繁重新认证的开销。

</details>

<details open>
<summary><strong>步骤 3：查看场馆与场次</strong></summary>

- 场馆广场优先读取 `venue` 表中的数据进行展示；
- 场馆详情页根据 `venue_id + 日期` 从 `field_slot` 中渲染场次矩阵；
- 若用户点击“获取该日场次”，系统会根据时段与缓存状态决定是否调用真实网络请求，并在成功后回写数据库。

</details>

<details open>
<summary><strong>步骤 4：创建预约任务</strong></summary>

用户在场次矩阵中选中目标格子后，系统会生成一条 `booking_job` 记录，记录内容包括：

- 用户信息；
- 场馆与目标日期；
- 目标时段；
- 可选场地锁定条件；
- 备注；
- 预取执行时间；
- 正式抢场执行时间。

其中，典型调度策略为：

- `open_day = target_day - advanceday`
- 正式抢场调度时间默认接近开放日的 `08:39:50`

</details>

<details open>
<summary><strong>步骤 5：预取场次</strong></summary>

系统会先执行一次 prepare 阶段，尽量在正式抢场前将目标日期场次写入数据库，从而减少正式窗口内的额外接口等待时间。

</details>

<details open>
<summary><strong>步骤 6：正式抢场</strong></summary>

`BackgroundJobManager.run_booking_job()` 触发后，会持续短循环执行：

1. 恢复或重建登录会话；
2. 估计服务器时间差；
3. 在数据库中筛选目标场次；
4. 命中可用目标后自动处理滑块验证码并提交预约；
5. 对成功、已预定、未支付等终止态进行收敛处理；
6. 若尚未到开窗点或暂未命中目标，则按策略继续重试；
7. 超出窗口仍无有效结果，则结束任务。

</details>

<details open>
<summary><strong>步骤 7：结果落库与复盘</strong></summary>

- 任务过程日志写入 `booking_job_log`；
- 成功记录写入 `user_booked_slot`；
- 任务详情页可用于排查预取失败、登录失败、选场失败、提交失败等问题。

</details>

---

## 技术说明

### 后端框架与基础依赖

| 类别 | 技术 | 作用 |
|---|---|---|
| Web 框架 | Flask | 路由、模板渲染、登录态管理 |
| 调度器 | APScheduler | 后台任务注册、恢复与执行 |
| 数据库 | MySQL + PyMySQL | 业务数据持久化 |
| 网络请求 | requests | 学校端接口访问 |
| 验证码处理 | OpenCV + NumPy | 滑块识别与轨迹计算 |
| 前端样式 | Bootstrap 5 + Bootstrap Icons + 自定义 CSS | 页面展示与交互 |

### 登录与认证方式

- 登录前会读取或动态获取学校端公钥，并通过 **RSA** 对账号密码加密；
- 支持 MFA 检测与短信验证码验证；
- 支持会话持久化恢复；
- “强制刷新登录”并非简单刷新页面，而是重新走学校端认证链路。

### 场馆与场次建模方式

通过结构化对象封装底层接口数据，优点在于：

- 业务逻辑表达更清晰；
- 页面层与执行层可以共用同一数据语义；
- 后续扩展筛选、缓存和日志输出更容易维护。

### 滑块验证码处理方式

整体处理流程如下：

1. 将背景图与滑块图从 base64 转为 OpenCV 图像；
2. 基于图像匹配估计缺口位置；
3. 生成更接近真实操作的滑动轨迹；
4. 将轨迹与时间参数一并提交给预约接口。

### 时间策略

本项目并非单纯依赖本机时间，而是采用了两层优化：

- **预取阶段**：提前写入目标场次数据；
- **时间差估计**：通过学校端响应头估计 `server_time - local_time`，使正式提交更贴近服务器视角的开放时刻。

### 调度与并发保护

每个任务被拆分为两个阶段：

- `prepare`：预取场次；
- `booking`：正式抢场。

为避免多执行器环境下的重复执行，`run_booking_job()` 会先通过数据库状态原子更新抢占执行权。其意义在于：

- 多个 worker 可同时监听调度；
- 但同一个 `booking_job` 只会由一个执行器真正进入正式逻辑；
- 这为后续多进程部署打下了较稳妥的基础。

---

## 数据表说明

| 表名 | 作用 |
|---|---|
| `user_cred` | 保存用户账号、密码、device_id、token 等凭证信息 |
| `user_session` | 保存序列化后的会话状态 |
| `pending_mfa_login` | 保存待完成验证码验证的登录流程 |
| `allowed_site_user` | 允许登录名单 |
| `favorite_venue` | 用户收藏场馆 |
| `venue` | 场馆信息 |
| `field_slot` | 场馆某日某时段库存信息 |
| `booking_job` | 预约任务主表 |
| `booking_job_log` | 任务执行日志 |
| `user_booked_slot` | 成功预约记录 |

如果后续需要增加通知、审计、统计报表、风控或支付状态追踪，通常也会在上述表结构基础上继续扩展。

---

## 环境要求

<table>
  <tr>
    <td><strong>Python</strong></td>
    <td>建议 3.10 及以上</td>
  </tr>
  <tr>
    <td><strong>MySQL</strong></td>
    <td>建议 5.7+，更推荐 8.0+</td>
  </tr>
  <tr>
    <td><strong>操作系统</strong></td>
    <td>建议 Linux 服务器部署；Windows 更适合本地开发</td>
  </tr>
</table>

---

## 快速开始

### 1. 克隆项目

```bash
git clone https://github.com/SheepAndPiggy/XJTUCourtMaster.git
cd XJTUCourtMaster
```

### 2. 安装依赖

```bash
pip install -r requirements.txt
```

> 原始说明中若出现 `requirement.txt`，以仓库实际文件 `requirements.txt` 为准。

### 3. 创建数据库

```sql
CREATE DATABASE xjtu_court_credict CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
```

### 4. 修改配置

当前版本的关键配置主要位于 `main.py`，至少应修改如下内容：

```python
app.config["SECRET_KEY"] = "change-me-in-production"
app.config["ADMIN_USERNAME"] = "admin"
app.config["ADMIN_PASSWORD"] = "admin"

app.config["DB_HOST"] = "127.0.0.1"
app.config["DB_PORT"] = 3306
app.config["DB_USER"] = "root"
app.config["DB_PASSWORD"] = "admin"
app.config["DB_NAME"] = "xjtu_court_credict"

app.config["SCHEDULER_WORKERS"] = 12
```

优先修改项：

- `SECRET_KEY`
- 管理员账号密码
- 数据库连接信息

### 5. 本地启动

```bash
python main.py
```

默认监听：

```text
0.0.0.0:5000
```

### 6. gunicorn 部署

项目已提供 `gunicorn.conf.py`，可直接使用：

```bash
gunicorn -c gunicorn.conf.py main:app
```

当前配置示例：

- `bind = 0.0.0.0:5000`
- `workers = 4`
- `timeout = 120`

---

## 管理员使用说明

### 首次启动建议顺序

1. 启动项目；
2. 使用管理员账号登录；
3. 进入“允许登录名单”；
4. 将普通用户加入允许名单；
5. 由普通用户自行完成首次登录与建档。

### 管理员可查看的信息

管理员总览页一般可查看：

- 用户数量；
- 允许登录数量；
- 场馆数与场次数；
- 进行中任务数；
- 每个用户的设备 ID、收藏数、任务数、成功记录数、最近更新时间等。

### 管理员可执行的操作

- 新增或停用允许登录用户；
- 查看成员成功场次汇总；
- 切换到指定用户视角协助排查；
- 删除用户及其关联数据。

### 删除用户时需要注意

当前逻辑会级联删除以下内容：

- 凭证；
- 会话；
- 收藏；
- 任务与任务日志；
- 成功场次记录；
- 允许名单记录；
- 待 MFA 验证记录。

因此，删除用户前应确认相关数据是否仍需保留。

---

## 普通用户使用说明

### 登录前提

普通用户需要同时满足以下条件：

1. 已被管理员加入允许登录名单；
2. 持有可正常使用的学校账号密码。

### 第一次登录流程

1. 打开登录页；
2. 输入学校账号密码；
3. 如学校端要求短信验证码，则根据页面提示完成验证；
4. 登录成功后，系统会保存凭证和会话；
5. 后续使用通常无需每次重复完成完整登录流程。

### 建议先执行一次“强制刷新登录”的情况

适用于以下场景：

- 长时间未使用系统；
- 即将执行较重要的预约任务；
- 怀疑学校端会话已失效；
- 日志中出现明显与登录状态有关的问题。

### 场馆浏览与场次查看

登录后进入“场馆广场”，可进行：

- 场馆搜索；
- 查看场馆信息；
- 收藏常用场馆。

进入场馆详情页后，可：

1. 切换日期；
2. 点击“获取该日场次”；
3. 查看场次矩阵。

场次矩阵颜色含义如下：

| 颜色 | 含义 |
|---|---|
| 绿色 | 当前判断为可预约 |
| 蓝色 | 系统中已有任务正在抢该格子 |
| 黄色 | 已被预定 |
| 红色 | 当前不可预约 |

### 创建任务建议

当目标格子为绿色时，可直接进入任务创建页。建议重点关注：

- `target_day`：目标日期必须准确；
- `time_no`：目标时段必须准确；
- `field_id / display_name / code_name / num`：属于可选锁定条件，并非越多越好；
- `force_relogin`：适用于担心账号状态不稳的情况；
- `note`：建议写明任务用途，方便后续区分。

### 查看任务与确认结果

任务提交后，可在“我的任务”中查看：

- 总状态；
- 预取状态；
- 抢场状态；
- 是否需要立即执行、取消或删除。

判断是否预约成功，应以以下两处为准：

1. 任务详情日志；
2. “我的场次”页面中的成功记录。

---

## 关键页面截图

### 登录页

<p align="center">
  <img src="./docs/images/login.png" alt="登录页截图占位" width="88%" />
</p>

### 场馆广场

<p align="center">
  <img src="./docs/images/home.png" alt="场馆广场截图占位" width="88%" />
</p>

### 场馆详情 / 场次矩阵

<p align="center">
  <img src="./docs/images/venue_detail.png" alt="场馆详情截图占位" width="88%" />
</p>

### 创建任务页

<p align="center">
  <img src="./docs/images/booking_form.png" alt="创建任务页截图占位" width="88%" />
</p>

### 我的任务页

<p align="center">
  <img src="./docs/images/tasks.png" alt="我的任务页截图占位" width="88%" />
</p>

### 任务详情页

<p align="center">
  <img src="./docs/images/task_detail.png" alt="任务详情页截图占位" width="88%" />
</p>

### 我的场次页

<p align="center">
  <img src="./docs/images/my_courts.png" alt="我的场次页截图占位" width="88%" />
</p>

### 管理员面板

<p align="center">
  <img src="./docs/images/admin_dashboard.png" alt="管理员面板截图占位" width="88%" />
</p>

### 允许登录名单页

<p align="center">
  <img src="./docs/images/admin_allowlist.png" alt="允许登录名单页截图占位" width="88%" />
</p>

---

## 关键注意事项

> 本项目更适合作为“可信环境下的自动预约系统”，而不是默认具备完整公网安全加固能力的通用 SaaS 产品。

### 1. 敏感信息存储

当前实现为了支持自动预约，会在数据库中保存账号、密码、device_id、token 和会话状态。因此建议：

- 仅部署在可信服务器；
- 严格限制数据库访问权限；
- 修改默认管理员密码与 `SECRET_KEY`；
- 未经安全加固，不建议直接开放给完全不受控的公网用户使用。

### 2. 短信验证码限制

后台定时任务运行时，无法替用户人工完成短信验证码输入。因此：

- 首次登录或强制重登时，需要优先在前台网页完成验证；
- 若账号当前必须经过 MFA，而未提前完成，则后台任务可能失败。

### 3. 场次实时获取存在时间窗口

场次并非任意时刻都能稳定实时拉取。在允许窗口之外：

- 页面可能仅展示数据库已有缓存；
- 也可能提示当前不允许实时获取。

### 4. 绿色并不等于最终一定可抢到

绿色表示当前缓存或最新抓取结果判断其可预约，但正式提交时仍可能因为他人更早提交、接口状态变化或瞬时限制而失败。

### 5. 锁定条件不宜滥用

如果只希望抢到该时间段内任意可用场地，建议尽量少填锁定条件；只有明确指定某一块场地时，再使用 `field_id / display_name / code_name / num` 等精确约束。

### 6. “立即执行”更适合排查与补抢

立即执行不会替代正常开放日策略，其更适合：

- 验证链路是否完整；
- 已开放场次的补抢；
- 故障排查。

### 7. 真实执行核心仍在 legacy 模块

当前 Web 系统更多承担管理与可视化职责，真正决定“是否能抢到”的核心仍在旧模块中。因此后续重构时，应重点保护以下能力：

- 登录逻辑；
- 会话恢复；
- 验证码处理；
- 场馆与场次解析；
- 预约提交流程。

---

## 常见问题

<details>
<summary><strong>为什么网页能登录，但任务依然失败？</strong></summary>

常见原因包括：

- 学校端会话已失效；
- 当前账号仍需短信验证，但后台任务无法代为完成；
- 锁定条件写得过死，导致目标场地筛选失败；
- 目标时段在开放瞬间已被他人抢先提交。

</details>

<details>
<summary><strong>为什么“获取该日场次”会失败？</strong></summary>

常见原因包括：

- 当前不在允许的实时获取窗口内；
- 学校接口暂时异常；
- 登录状态失效；
- 请求频率较高，受到临时限制。

</details>

<details>
<summary><strong>为什么任务开始了，但没有最终结果？</strong></summary>

“开始执行”只代表调度器已启动，不代表一定已命中目标场地并完成提交。应以任务详情日志为准，检查具体停留在预取、登录、筛选、验证码还是提交阶段。

</details>

<details>
<summary><strong>为什么会出现蓝色格子“某用户预约中”？</strong></summary>

系统会将同一时段同一场地上处于执行中的任务显示为占位状态，以避免用户误判该格子当前完全空闲。

</details>

---

## 设计方法概述

从开发实现角度看，本项目的关键价值不只是功能堆叠，而在于若干核心方法的组合：

### 1. 先缓存，后抢场

通过将“场次查看 / 预取”和“正式预约提交”拆分，可以在正式窗口中尽可能直接从数据库筛选目标数据，降低临场等待真实接口返回的额外耗时。

### 2. 会话持久化恢复

将 session 相关状态序列化并落库，使服务重启后仍有机会恢复可用会话，减少重复登录成本。

### 3. 结构化对象统一业务语义

使用 `Venue`、`Field`、`StockSlot`、`BookingResult` 等统一建模，使页面层、数据库层和执行层共享一致的数据语义。

### 4. 数据库状态抢占执行权

在多进程或多执行器环境下，通过数据库原子更新保证同一 `booking_job` 不会被无序重复执行。

### 5. 贴近服务器时间而非仅依赖本机时间

通过估计学校端时间差，使密集提交阶段更接近服务器所认知的开放时点，从而提升时序判断的可靠性。

---

## 后续可优化方向

### 1. 多 worker + 多任务冗余策略

这是一个非常值得继续优化的方向。

在使用 **gunicorn** 部署时，可以考虑：

- 合理增加 worker 数量；
- 对同一目标场次创建多条逻辑等价任务；
- 让多个执行链路在抢场窗口内形成受控冗余。

这样做的现实意义在于：

- 抢场失败未必来自策略错误，也可能只是某一轮请求恰好遇到验证码误差、网络抖动、服务器异常返回、瞬时超时等偶发因素；
- 如果完全依赖单次执行链路，一次偶然失误就可能浪费掉关键窗口；
- 适当引入冗余，有助于减少“等待服务器返回失败数据”所带来的时间损耗，从而提高整体成功率。

不过需要特别说明：

> 当前实现已经通过数据库原子抢占机制，避免同一个 `booking_job` 被多个执行器重复执行。

因此，如果目标是实现“真正的冗余尝试”，更合理的做法是：

- 创建多条 `job_id` 不同、但目标场次相同的任务；
- 将其设计为**受控的多任务策略**，而不是依赖同一任务在多个 worker 中无序重复运行。

### 2. 配置外置与环境隔离

后续更建议将配置从 `main.py` 中逐步抽离，转为：

- `.env` 管理；
- 独立配置文件；
- 开发 / 测试 / 生产环境分离。

### 3. 安全性增强

可进一步考虑：

- 管理员密码哈希化；
- 敏感字段加密存储；
- 更细粒度的权限控制；
- 登录频率限制；
- 审计日志与异常告警。

### 4. 通知能力补全

可以逐步增加：

- 抢场成功通知；
- 抢场失败摘要通知；
- 任务即将开始提醒；
- 会话失效提醒。

### 5. 可观测性提升

后续还可以继续补充：

- 更细的阶段耗时统计；
- 验证码成功率统计；
- 每类失败原因分布统计；
- 按场馆、按时段、按用户的成功率看板。

---

## 结语

本项目本质上是在“自动预约脚本”之上，继续补齐了一个可实际运营的小型服务端所需要的管理能力与工程结构。

如果只是个人使用，它已经覆盖了常见的预约链路；如果作为二次开发基础，也已经具备较清晰的模块边界。后续若继续在并发策略、安全性、通知机制和运维可观测性方面完善，其可用性仍有较大提升空间。