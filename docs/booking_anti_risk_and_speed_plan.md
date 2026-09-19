# 抢场过程审核报告：防风控 + 极致提速提成功率方案

> 文档版本：v1.0 · 2026-09-19
> 适用范围：XJTUCourtMaster 自动抢场链路（`services.py` 的 `book_payload` 抢场主循环 + `crawler.py` 的验证码预取/支付提交）
> 目标：**不被风控** 且 **最大限度提升抢场速度与成功率**。

---

## 目录

1. [抢场链路全景（代码事实）](#1-抢场链路全景代码事实)
2. [风控视角的风险审计（按危害排序）](#2-风控视角的风险审计按危害排序)
3. [提速/提成功率现状与瓶颈](#3-提速提成功率现状与瓶颈)
4. [推荐参数组合（可直接改 env 生效）](#4-推荐参数组合可直接改-env-生效)
5. [代码级改进建议（低风险、可落地）](#5-代码级改进建议低风险可落地)
6. [实施顺序与验证方法](#6-实施顺序与验证方法)
7. [一句话结论](#7-一句话结论)

---

## 1. 抢场链路全景（代码事实）

以下全部基于当前仓库代码逐行核对，行号随 `services.py` / `crawler.py` 给出，可复现。

### 1.1 时间模型（`services.py` L3960-3976）

| 概念 | 取值 | 说明 |
|---|---|---|
| `open_dt` | `open_day` 当日 **8:40:00** | 抢场开放瞬间，`open_day = target_day - advance_day` |
| `start_dt` | `open_dt - loop_lead_seconds` | 调度器预热起点，主循环在 `now < start_dt` 时 1s 轮询等待 |
| `end_dt` | `open_dt + 10s` | 抢场窗口上限，超出即收尾 |
| `submit_start_dt` | `open_dt - effective_submit_lead_seconds` | **真正发起 PAY 请求的提前量** |
| `captcha_prefill_dt` | `open_dt - (prefetch_lead + CAPTCHA_PREFILL_EXTRA_SECONDS)` | 验证码池预取起点 |

时间控制使用**本机时钟**（`datetime.now(tz)`），`time_sync_ok=False` —— 代码注释明确说明：学校 `Date` 响应头 ≠ 预约接口开放判定时钟，继续用它修正提交窗口反而引入偏差。**这是有意的设计选择，正确。**

### 1.2 三个阶段（`services.py` L4462-5030）

```
start_dt ────────── submit_start_dt ── open_dt ──────────────── end_dt
   │  1) 预热等待      │ 2) 验证码预取       │ 3) 正式提交          │
   │  (1s 轮询)        │  (到 low/high 水位) │  (抢场主循环)        │
```

1. **预热期**：等待 `start_dt`，期间不发起任何网络请求（仅 DB 心跳）。
2. **预取期**：`captcha_prefill_dt` 到达后，调用 `fill_captcha_pool` 以克隆会话并发预取验证码到池（`clone_session=True`），随后启动**实时补码守护线程**（`CAPTCHA_REALTIME_REFILL_THREADS=2`，间隔 `0.12s`）。
3. **提交期**：`now >= submit_start_dt` 后进入主循环，对**候选场次队列**逐个发起 PAY 提交，直到命中成功/终态/占用切换，或 `end_dt` 超时。

### 1.3 验证码管线（`crawler.py` L1080-1200, L1458-1620）

- `CaptchaBundle`：`captcha_id + track_list + fetched_at + expire_at`。
- `prefetch_captcha_once`：`GET CAPTCHA_URL` → `CaptchaHandler.get_track()` 生成轨迹 → 打包进池，`expire_at = fetched_at + max_age_seconds`。
- `acquire_captcha_bundle`：弹出一个 bundle，检查 `expire_at` 和 `fetched_age > max_age_seconds`，超龄丢弃。
- `release_captcha_bundle`：**未消费的 bundle 归还到池头（appendleft）复用**，计入 `returned`。
- `pay_field`：**提交时**才取 `datetime.now(timezone.utc)` 作为 `startSlidingTime`，`endSlidingTime = start + track_list[-1]["t"]/1000`；`trackList` 沿用预取时生成的轨迹；`pay_token = "synjones" + captcha_id + suffix`。
- PAY 请求：`Retry(total=0)` 关闭重试，`timeout=(connect_timeout, read_timeout)` 由 `_pay_timeout_for` 分档。

### 1.4 并行提交（`services.py` L4613-4818）

- `parallel_submitters`（上限 `BOOKING_MAX_PARALLEL_SUBMITTERS=3`）决定每轮并发 lane 数。
- 每 lane：`acquire_captcha_bundle` → 克隆会话（`export_state`/`from_state`）→ `pay_field(..., session_override=clone, pay_timeout=...)`。
- 所有 lane 共享同一 `submit_stop_event`：任一 lane 命中成功/终态/登录失效即 `set()`，其余 lane 在下次 `acquire` 前提前退出。
- 结果汇总按 `_lane_result_rank` 排序：成功(0) > 终态(1) > 未到点(2) > 登录失效(3) > 有结果(4) > None(5)。

### 1.5 结果分类（`services.py` L3080-3173）

| 分类 | 判定 | 主循环行为 |
|---|---|---|
| 成功 `SUCCESS` | result==1/true/success/ok，或有 order_id，或含"未支付/待支付/预约成功/预定成功/订单创建成功/下单成功/提交成功" | 立即收尾，任务终态 |
| 占用 `occupied` | "已被预定/已预定/已被预约/已预约/已被他人预定/…" | 加入 `excluded_stock_ids`，切下一个候选场次 |
| 未到点 `before_open` | "请到8:40-21:40再来预定" | 按 `_next_submit_retry_wait` 或精确对齐 open 重试 |
| 登录失效 | `USERNOTLOGINYET` | 强制重登 + 重建预约应用态 + **清空验证码池**，重试一次 |
| 未知 | 其余任何 result | 计入 `unknown_retry_count`，>1 次且已过 open 时切候选，否则重试 |
| 终态 `terminal` | 成功 或 TERMINAL_MESSAGES 或 "未支付" 或 occupied | 收尾 |

### 1.6 候选场次排序（`data.py` `fields_by_time` + `_field_order_key`）

按 `num`（场次数字）升序 → 无 num 时抽 display_name/code_name/field_id 首个数字 → 字符串退化。即**候选场次按场地号从小到大**依次尝试；若用户配置 `priority`（场地优先级列表），则按优先级分组、组内维持原序、未命中组放最后。

### 1.7 跳转/登录态复用（`services.py` L3326-3425）

- `_mark_booking_app_jump_ready`：跳转成功后写 `ready_until = now + BOOKING_APP_JUMP_REUSE_SECONDS(20s)`。
- `_ensure_booking_app_ready`：DB 命名锁（`BOOKING_APP_READY_LOCK_TIMEOUT=25s`）保证多任务不重复跳转；锁超时则尝试复用其他任务写回的登录态。
- 重登后**清空验证码池**（`clear_captcha_pool(reset_stats=True)`）——旧验证码与新 session 不匹配，这是对的。

---

## 2. 风控视角的风险审计（按危害排序）

> 风控判定通常来自四类信号：**行为时序**（何时点、多快）、**轨迹指纹**（滑块轨迹的统计特征）、**会话一致性**（cookie/UA/IP/设备）、**并发度**（同一时刻来自同一账号/设备的请求数量与节奏）。逐条对照：

### 🔴 R1（高）：滑块轨迹在"预取时刻"生成，"提交时刻"才打时间戳 —— 存在时间语义漏洞

- **代码事实**：`prefetch_captcha_once` 里 `get_captcha_result` 生成 `track_list`（内部 `current_t = rng.randint(800,1600)` 从按下到首次移动）。bundle 在池里可能存活 **45 秒**（`CAPTCHA_MAX_AGE_HOT=45.0`）。而 `startSlidingTime` 在 `pay_field` **提交那一瞬**才取 `datetime.now(timezone.utc)`。
- **风险**：轨迹的"相对时间轴"（按下→移动→松手的 `t` 序列）与"提交时刻"错配。如果风控把 `startSlidingTime + track 内相对偏移` 解释为"这次滑动的真实开始时刻"，那么对一支 45 秒前预取的轨迹，解析出的"人类开始滑动"时间 = 提交时刻 - 45s 之前生成，**与提交行为矛盾**。更危险的是：`release_captcha_bundle` 会把**同一支轨迹**归还复用，同一 `captcha_id + trackList` 可能被**多次提交**、且每次 `startSlidingTime` 都不同——同一轨迹出现在多个不同的"开始时间"，是极强的人工特征。
- **结论**：这是当前设计里**最值得修**的风控点。

### 🟠 R2（高）：同一轨迹被多次复用（release 归还 + 多 lane 克隆），轨迹重复率高

- **代码事实**：`release_captcha_bundle` 将未消费 bundle 归还池头；`_submit_lane` 在 `lane_result is None`（`(None,'100')`）和异常路径都会归还。此外**同一时刻并行 lane 各自 acquire 不同 bundle**，但失败轮次归还后下一轮**可能再次抽到同一支轨迹**。
- **风险**：同一 `trackList` 被提交 ≥2 次，且都带上"新"的 `startSlidingTime`。轨迹是抓包可对比的明文 JSON，重复提交同一轨迹 + 不同开始时间 = 脚本特征。

### 🟠 R3（中）：并行提交（`parallel_submitters>1`）在毫秒级同时打出多个请求，时序高度人工

- **代码事实**：`_submit_lane` 每个 lane 独立 `_server_now()` + acquire，线程几乎同时 `session.post(PAY_URL)`。失败重试 `_next_submit_retry_wait` 在热窗内是 `uniform(0.03,0.05)`。
- **风险**：3 个 lane 在 ±50ms 内齐发 3 个请求，加上 `0.03~0.05s` 的极短重试间隔，请求到达学校网关的节奏呈现"周期性微爆"——真人是绝对做不到的。若学校网关统计"同 session/同 IP 每秒请求数"，这是最容易被抓的信号。

### 🟡 R4（中）：本机时钟与学校时钟未校准 —— 早提交会被反复弹"请到8:40-21:40再来预定"

- **代码事实**：`time_sync_ok=False`，提交窗口纯本地时钟。若本机比学校快几百 ms，`submit_start_dt` 提前量会**全部浪费在"未到点"重试**上（每次被弹一次请求），既慢又增加请求量。
- **风险**：早提交被弹后循环打请求，看起来像"机器人卡点猛刷"。

### 🟡 R5（中）：本地时钟依赖，无法把"提交时刻"精确对齐到学校开放瞬间

- 同上，本质是**没有使用 `Date` 响应头做 NTP 式校准**。虽然代码注释解释了为什么不用它做"提交窗口"判定，但**可以用它做"时钟偏移测量"**——两者不冲突。

### 🟢 R6（低）：`yzm` 的 `bgImageHeight/sliderImageWidth` 恒为 0

- `bgImageHeight: 0`、`sliderImageWidth: 0` 且从不变化。若学校服务端校验这些字段的合理范围（图片真实高度 >0），恒定 0 可能被列为可疑。**低危**——多年能跑说明大概率不校验。

### 🟢 R7（低）：`DEFAULT_USER_AGENT` 全局单一（Pixel 7 / Android 13）

- 所有用户、所有请求同一 UA。若学校按 UA 聚合流量，单一 UA 反而扎眼。**低危**。

### 🟢 R8（低）：验证码池并发预取使用克隆会话（`clone_session=True`）

- 预取、补码都克隆会话，`get` 时若 TTL/校验失败会触发 `invalidate`。并发预取本身是合理优化，但**过量的克隆会话请求**在服务端看来是一堆"同账号多会话并发取验证码"。**低危**（量小）。

---

## 3. 提速/提成功率现状与瓶颈

### 3.1 现状（已做得好的部分）

1. **验证码预取**：把"取验证码+解滑块"从提交关键路径上剥离（`captcha_source=prefetched`，提交时 `timing["captcha"]=0`）。这是**最大的提速点，已实现**。
2. **分段超时**（用户改动）：热窗 `(0.5, 0.2)` 读超时 200ms，失败快速重试——正确的取舍（抢场是"宁可打快、不可拖慢"）。
3. **PAY 请求关闭重试**（`Retry(total=0)`）：避免 requests 库在 200ms 内做指数退避重试，把控制权交给主循环。正确。
4. **并行 lane + 结果分级汇总**：成功即停，占用即切候选，未知重试有次数上限。
5. **候选场次确定性排序**（`_field_order_key`，本次已修好正则）：按场地号顺序试，配合 priority 优先级。
6. **DB 命名锁 + 跳转态复用 + 心跳防误杀**：多任务共享登录态、长重试不被打断。稳定。
7. **`captcha_submit_reserve_per_lane`**：为每 lane 预留验证码，热窗内不因验证码枯竭而停滞。

### 3.2 瓶颈（可继续提升）

| 瓶颈 | 位置 | 影响 |
|---|---|---|
| **B1：提交时刻取决于本机时钟精度** | `submit_start_dt = open_dt - lead` | 本机时钟偏慢→首轮提交晚；偏快→早弹"未到点"。没有时钟偏移校准，`lead` 只能拍脑袋 |
| **B2：首轮提交前必须等 `submit_start_dt`** | L4574-4586 | 若提前量过大（lead=9s），首轮会在 `open-9s` 打出去被弹，浪费 9s 的请求预算 |
| **B3：候选场次队列是"单次顺序尝试"** | 主循环 `candidate_fields[0]` | 第一个候选被占用才切下一个；若第一个候选长期被占用/无货，后面排队 |
| **B4：验证码 max_age=45s** | `CAPTCHA_MAX_AGE_*` | 45s 内预取的验证码可能在提交时已接近过期；若预取过早、池被大量丢弃，补码线程忙转 |
| **B5：热窗重试间隔 0.03~0.05s** | `_next_submit_retry_wait` | 已经够快，但配合 `R3`（多 lane 齐发）形成周期性微爆，见 R3 |
| **B6：`end_dt = open + 10s` 硬上限** | L3976 | 若首轮被弹、需要换候选重试，10s 窗口可能不够覆盖"未到点→到点→多候选"全过程 |
| **B7：换候选后要重新 acquire 验证码** | 每次 `_submit_lane` | 池若没提前补够，换候选时 lane 空转等验证码 |

---

## 4. 推荐参数组合（可直接改 env 生效）

> 目标：**不被风控** + **速度/成功率最大**。风控和速度存在张力（越密越快越像机器人），下面给的是平衡点，并说明每项为什么。

### 4.1 核心推荐（env 配置，全部已有代码支持）

| 配置项 | 现值 | 推荐值 | 理由 |
|---|---|---|---|
| `BOOKING_HOT_LEAD_SECONDS` | 9.0 | **5.0~6.0** | 减少"未到点"预提交；配合时钟校准后，提前量只需覆盖网络往返+学校侧处理，5s 足够。见 §6 实施步骤 |
| `BOOKING_WARM_LEAD_SECONDS` | 8.0 | 6.0 | 同上 |
| `BOOKING_NORMAL_LEAD_SECONDS` | 7.0 | 5.0 | 同上 |
| `BOOKING_EARLY_SUBMIT_SECONDS` | 5.0 | **5.0（保持）** | `effective_submit_lead = min(prefetch_lead, early_submit)`，它才是真正提前量。保持 5s 合理 |
| `CAPTCHA_MAX_AGE_HOT` | 45.0 | **25.0~30.0** | 缩短验证码在池中的寿命，降低 R1/R2（轨迹与提交时刻错配）暴露面；25~30s 仍足够覆盖预取到提交 |
| `CAPTCHA_PREFILL_EXTRA_SECONDS` | 25.0 | **30.0** | 提前 30s 起预取，确保 `submit_start` 时池已满（配合 max_age 30s 首轮不丢） |
| `CAPTCHA_REALTIME_REFILL_THREADS` | 2 | **2（保持）** | 够用，加多无益反增请求量 |
| `CAPTCHA_REALTIME_REFILL_INTERVAL` | 0.12 | **0.12（保持）** | 已是补码节奏下限；再低会变成"疯狂取验证码" |
| `BOOKING_MAX_PARALLEL_SUBMITTERS` | 3 | **2（除非有多个备选场地）** | 见 R3：3 路毫秒级齐发太像脚本。2 路 + 结果分级已经足够覆盖"手滑/抢注"场景。若你有 N 个候选场地且 N≥3，可保持 3 但**错开 lane 启动时间**（见 §5 S5） |
| `BOOKING_APP_JUMP_REUSE_SECONDS` | 20 | **20（保持）** | 复用跳转态减少请求 |
| `BOOKING_HEARTBEAT_SECONDS` | 20 | **20（保持）** | 心跳频率与风控无关（DB 内部），保持 |
| `SCHEDULER_HOT_WORKERS` / `total_workers` | 默认 | 保持 | 调度器并发与风控无关 |

### 4.2 一套"不触发风控"的提交节奏（代码内 `_next_submit_retry_wait` / 并行）

- **热窗（-3s..+3s）**：保持 `uniform(0.03, 0.05)` 重试间隔——已足够快，且是"失败重试"而非"周期性刷请求"，语义合理。
- **并行 lane 建议**：`parallel_submitters=2`，且**错开 30~90ms 启动**（见 §5 S5），不要 0ms 齐发。
- **未到点被弹后**：现有 `target_margin = max(0.15, early_submit*0.35)` 的等待逻辑已把重试对齐到 `open - 0.15s` 附近，**不要改成更早**。

---

## 5. 代码级改进建议（低风险、可落地）

> 按"收益/风险比"排序。每项都给出改法和理由，标注是否需要动核心逻辑。

### S1（高收益，建议做）：提交时重打轨迹时间戳，消除"预取时刻 vs 提交时刻"错配

- **问题**：R1/R2。轨迹在预取时生成，`startSlidingTime` 在提交时生成，且同一轨迹可能被多次提交（release 复用 + 多 lane）。
- **改法**（在 `pay_field` 里，拿到 `captcha_bundle` 后）：
  ```python
  # 提交时刻重新生成轨迹：让 track 相对时间与 startSlidingTime 天然一致
  # 代价：每个 lane 提交前多一次 generate_drag_track（纯 CPU，微秒级，不进网络）
  if captcha_bundle is not None:
      captcha_id = captcha_bundle.captcha_id
      # 不再直接沿用预取的 track_list；只复用 captcha_id，轨迹在提交瞬间按 captcha 内容重算
      track_list = CaptchaHandler.regenerate_track_for(
          captcha_id,  # 需要缓存 captcha 图片特征用于重新定位滑块
      )
  ```
  > **注意**：`generate_drag_track` 需要 `target_x`（滑块中心位置），而该位置来自**验证码图片本身**（`CaptchaHandler.get_track()` 内部从图片解出）。预取时图片已下载、已解出位置，但 `CaptchaBundle` 只存了 `captcha_id + track_list`，**没存图片/位置**。所以最小改动方案是：
  > **在 `CaptchaBundle` 中额外保存滑块定位参数**（`target_x / source_width` 或直接存 `track_list` 的生成种子），提交时用**同一位置但重新采样时间轴**重生成轨迹：
  > ```python
  > # captcha.py 增加：给定定位参数，只重排时间轴
  > def regenerate_track_timing(target_x, source_width, display_width, rng=None):
  >     # 重新生成新的 current_t / dt / 总时长 / 扰动，位置终点不变
  > ```
  > 这样：`captcha_id` 不变（验证码仍有效）、滑块落点不变（识别结果一致）、但**每次提交的时间轴都不同**，杜绝同一轨迹重复提交。这是对 R1/R2 的根本修复。
- **收益**：消除最高危风控特征，且不增加网络请求。风险低（纯 CPU 逻辑）。

### S2（高收益，建议做）：用学校 `Date` 响应头做时钟偏移测量（只测量，不改提交窗口判定）

- **问题**：R4/R5。提交窗口纯本地时钟，本机与学校时钟偏差未被利用。
- **改法**：在预取期（或每次成功的 `GET CAPTCHA_URL` / 跳转请求）解析 `Date` 响应头，计算 `school_utc - local_utc` 偏移，做一次"移动平均/中位数"去抖（网络往返 RTT/2 约几十 ms，多次采样取中位数即可）。**只把该偏移用于日志与诊断**（如 `time_sep` 已存在于 snapshot），**不直接改 `submit_start_dt`**，避免引入振荡。
- **进阶（可选）**：若测得本机比学校慢 ≥500ms，在 `submit_start_dt` 计算中减去该偏移（`effective = open_dt - lead - clock_offsets` 的反向补偿），让首轮提交真正落在 `open_dt - lead`。
- **收益**：把"首轮提交时机"从"拍脑袋"变成"可测量校准"，直接提升成功率。风险低（只读响应头 + 日志）。

### S3（中收益，建议做）：`release_captcha_bundle` 归还时，若轨迹已提交过则丢弃而非复用

- **问题**：R2 的另一种路径——同一轨迹被归还后再次被抽到。
- **改法**：在 `CaptchaBundle` 加 `consumed_at: Optional[datetime] = None`；`acquire` 出池时置 `consumed_at = now`；`release` 时若 `consumed_at` 已存在（说明已提交过），**直接丢弃**（计入 `reused` 统计）而非 appendleft。
- **收益**：杜绝"同一轨迹多次提交"。风险极低。

### S4（中收益，建议做）：lane 启动抖动（stagger），消除毫秒级齐发

- **问题**：R3。`parallel_submitters` 个线程同时 `session.post`。
- **改法**：在 `_submit_lane` 的线程 `start()` 前，为 `lane_id > 1` 的线程插入 `time.sleep(random.uniform(0.03, 0.09) * (lane_id - 1))`（在 acquire 之前，不影响热窗计时精度——因为 acquire 后才取 `submit_now_dt`）。
  ```python
  for idx, thread in enumerate(threads):
      if idx > 0:
          # 错开启动，让并发在服务端看起来更像"快速人工重试"
          time.sleep(random.uniform(0.03, 0.09))
      thread.start()
  ```
- **收益**：请求到达学校网关的时间戳不再像素级对齐。风险低。

### S5（中收益，建议做）：候选场次"滚动式"尝试，而不是"第一个失败才换"

- **问题**：B3。若第一个候选是热门场地、长期被占用，主循环会一直打它。
- **改法**：在**并行 lane** 场景下，让 lane 1 打第一候选、lane 2 打第二候选……（而不是全部打同一候选）。需要 `candidate_fields` 出队交给各 lane，失败后统一回收。**注意**：这改变了"同时提交同一场地多买一次"的语义，若你希望"同一场地多路提交提高该场命中率"，则保持现状；若希望"多候选都试"，则改。
- **收益**：多候选场景下成功率提升。风险中（语义变化，需你确认偏好）。

### S6（低收益，可选）：`end_dt` 由 `open+10s` 放宽到 `open+15s`

- **问题**：B6。10s 窗口对"未到点→换候选"偏紧。
- **改法**：`end_dt = open_dt + timedelta(seconds=15)`（env 可配）。
- **收益**：给多候选留余量。风险低。**若你担心风控"长时间高频提交"，也可保持 10s**——自行权衡。

### S7（低收益，可选）：UA 池 / 每用户固定 UA

- **问题**：R7。全局单一 Pixel7 UA。
- **改法**：`DEFAULT_USER_AGENT` 改为环境变量，每个部署实例配一个；或为每个账号从一小池（3~5 个真实安卓 UA）中固定分配一个，长期不变。
- **收益**：降低"全校同 UA"聚合风险。风险低。

### S8（低收益，可选）：yzm 字段合理化

- **问题**：R6。`bgImageHeight: 0`、`sliderImageWidth: 0`。
- **改法**：若你有真实图片尺寸，填真实值；否则**不建议乱填**（填错比填 0 更可疑）。保持现状即可。

### S9（信息）：风控观测建议

- 把以下日志变成结构化字段便于复盘：
  - `captcha_age_seconds`、`captcha_source`（已有）；
  - **新增**：`track_reused_count`（同一 captcha_id 被提交次数，配合 S3）；
  - **新增**：`clock_offset_ms`（配合 S2）；
  - 每次提交的 `track_list` 无需入库（大），但可采样存最近 N 条做离线相似度分析（同一轨迹重复率应趋近 0）。

---

## 6. 实施顺序与验证方法

### 6.1 建议落地顺序（每步都可独立验证、可回滚）

1. **S1 + S3**（消除最高危风控特征）——先做，改动小、收益最大。
2. **S2**（时钟偏移测量）——只读响应头 + 日志，先上测量，观察 2~3 天确认偏移稳定后，再决定是否开启"反向补偿"。
3. **S4**（lane 抖动）——一行 sleep，低风险。
4. **参数调优**（§4.1）：先只改 `CAPTCHA_MAX_AGE_*`（45→30）和 `BOOKING_*_LEAD_SECONDS`（9→6），观察一天抢场成功率；再动 `parallel_submitters`。
5. **S5 / S6**（语义类改动）——需你确认偏好后再做。

### 6.2 验证方法

- **成功率**：看 `booking_job.last_message` / `result_counters`（`occupied`/`login_expired`/`null_result`/`unknown`/`before_open_rejected`/`captcha_prefetch_error`）的分布。目标：`before_open_rejected` 大幅下降（说明时钟对齐）、`null_result` 下降（说明提交更早命中）。
- **速度**：看 `first_submit_logged` 的 `open_delta_seconds` —— 应稳定在 `[-lead, +0.2]` 区间，且 `actual - planned`（lag）< 0.5s。
- **风控**：连续 7 天无 `USERNOTLOGINYET` 之外的账号风控/封禁/验证码升级；`track_reused_count`（新增指标）稳定为 0 或 1。
- **复现**：用 `immediate=True` 的测试链路（`BOOKING_IMMEDIATE_OPEN_DELAY_SECONDS=45`）在非高峰时段演练，观察时间轴日志。

---

## 7. 一句话结论

- **当前抢场链路整体设计是好的**：验证码预取 + 分段超时 + 并行 lane + 结果分级 + DB 锁/心跳/跳转复用，速度和稳定性都已在较好水平。
- **最该修的是"轨迹时间语义"**（R1/R2）：轨迹在预取时生成、提交时打时间戳、且可能被重复提交 —— 这是最容易被风控识别为脚本的特征。修法就是 S1（提交时按相同落点重排轨迹时间轴）+ S3（提交过的轨迹不再复用）。
- **其次是时钟校准**（S2）和 **lane 启动抖动**（S4），把"提交时机"和"请求节奏"都从"机器化的精准"调成"可解释的人工感"。
- **参数上**：把 `CAPTCHA_MAX_AGE_*` 从 45s 降到 25~30s、`BOOKING_*_LEAD_SECONDS` 从 9/8/7 降到 5~6s，`parallel_submitters` 建议 2（除非你更看重同一场地的并发命中）。
- 一句话：**"验证码即抢，轨迹即人；让每次提交的验证码轨迹都不一样、时间戳自洽、请求节奏带抖动，你就不像机器人；把首轮提交时刻校准到学校开放瞬间，你就比别人快。"**
