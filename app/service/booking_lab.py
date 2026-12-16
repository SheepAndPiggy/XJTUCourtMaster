"""Isolated court races. No production account, database, scheduler or remote URL."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timedelta
from heapq import heappop, heappush
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import count
from random import Random
from statistics import mean, median
from threading import BoundedSemaphore, Thread
from time import monotonic, sleep

from .booking_runtime import BookingTiming, LIVE_POLICY, ORDER_CHECK_SECONDS, WindowPolicy


RUN_SLOT = BoundedSemaphore(1)

# key, label, default, lower bound, upper bound
PARAMETERS = {
    "提交策略": [
        ("lead_ms", "首发提前量 · ms", LIVE_POLICY.lead_ms, 0, 4000),
        ("warm_ms", "准备提前量 · ms", 12000, 0, 60000),
        ("lanes", "每轮并发数", 1, 1, 3),
        ("early_gap_ms", "未开放后间隔 · ms（0 自动）", 0, 0, 2000),
        ("max_rounds", "对照实验轮数上限（0 只按时间）", 0, 0, 12),
        ("retry_ms", "重试基准 · ms", LIVE_POLICY.retry_ms, 30, 1500),
        ("connect_ms", "连接超时 · ms", LIVE_POLICY.connect_ms, 100, 3000),
        ("read_ms", "回执超时 · ms", LIVE_POLICY.read_ms, 200, 8000),
        ("window_ms", "开放后窗口 · ms", LIVE_POLICY.window_ms, 500, 10000),
        ("confirm_ms", "首次核单等待 · ms", ORDER_CHECK_SECONDS[0] * 1000, 1000, 120000),
    ],
    "模拟环境": [
        ("rivals", "竞争脚本数", 6, 0, 24),
        ("courts", "顺序候选场地数", 3, 1, 8),
        ("rival_ms", "对手首发偏移 · ms", 0, -500, 1000),
        ("spread_ms", "对手时间波动 ± ms", 100, 0, 1000),
        ("clock_ms", "学校时钟领先 · ms", 0, -1500, 1500),
        ("skew_ms", "业务开门偏移 · ms（负值早开）", 0, -500, 500),
        ("background", "同期其他场馆请求数", 0, 0, 600),
        ("burst_ms", "集中到达持续时间 · ms", 800, 100, 3000),
        ("access_ms", "校园网瓶颈每请求占用 · ms", 0, 0, 20),
        ("judge_after_queue", "排到队首再判断开放", 0, 0, 1),
        ("skew_range_ms", "开放波动 ± ms", 0, 0, 500),
        ("prepare_ms", "准备耗时 · ms", 3000, 0, 30000),
        ("transit_ms", "单程网络延迟 · ms", 110, 1, 1500),
        ("jitter_ms", "单程抖动 ± ms", 70, 0, 1500),
        ("service_ms", "处理耗时 · ms", 330, 0, 5000),
        ("queue_ms", "每个排队请求增加 · ms", 25, 0, 250),
        ("slow_pct", "慢响应概率 · %", 15, 0, 100),
        ("connect_pct", "连接失败概率 · %", 4, 0, 100),
        ("loss_pct", "回执丢失概率 · %", 5, 0, 100),
        ("visible_ms", "订单可见延迟 · ms", 8000, 0, 180000),
        ("seed", "随机种子", 161, 0, 999999),
        ("runs", "批量轮次", 100, 10, 300),
    ],
}
LIMITS = {name: (default, lo, hi) for fields in PARAMETERS.values()
          for name, _, default, lo, hi in fields}


def settings(data):
    if not isinstance(data, dict) or data.keys() - LIMITS.keys():
        raise ValueError("只接受页面列出的数值参数")
    result = {}
    for key, (default, lo, hi) in LIMITS.items():
        value = data.get(key, default)
        if type(value) is not int or not lo <= value <= hi:
            raise ValueError(f"{key} 必须是 {lo} 到 {hi} 之间的整数")
        result[key] = value
    return result


class Inventory:
    """Serialize arrivals in server order, with one reservation per actor and court."""
    def __init__(self, config, seed=0):
        self.config = config
        self.owners = {}
        self.visible = {}
        self.access_free = self.busy_until = float("-inf")
        self.trace = []
        self.open_ms = config["skew_ms"] - config["clock_ms"]
        # Arrivals at the shared bottleneck, in the local scheduler's clock.
        # Other venues add traffic but cannot take any of the target courts.
        rand = Random(seed * 1009 + 101)
        half = config["burst_ms"] / 2
        self.background = sorted((rand.uniform(-half, half) for _ in range(config["background"])),
                                 reverse=True)

    def _enqueue(self, at):
        self.access_free = max(at, self.access_free) + self.config["access_ms"]
        service_start = max(self.access_free, self.busy_until)
        self.busy_until = service_start + self.config["queue_ms"]
        return self.access_free, service_start

    def accept(self, actor, court, at):
        while self.background and self.background[-1] <= at:
            self._enqueue(self.background.pop())
        arrived, start = self._enqueue(at)
        judged = start if self.config["judge_after_queue"] else arrived
        if judged < self.open_ms:
            reply = "early"
        elif actor in self.visible:
            reply = "duplicate"
        elif court in self.owners:
            reply = "occupied"
        else:
            reply = "won"
            self.owners[court] = actor
            self.visible[actor] = judged + self.config["visible_ms"]
        self.trace.append(dict(at=round(judged, 1), actor=actor, court=court + 1, event=reply,
                               access_ms=round(arrived-at, 1), queue_ms=round(start-arrived, 1)))
        return reply, start - at


def race(c, seed, *, legacy=False, http=False, wait_after_reply=False):
    """One race. The same client scripts run on an event clock or local HTTP."""
    policy = WindowPolicy(**{key: c[key] for key in asdict(LIVE_POLICY)})
    old_clock = BookingTiming(datetime(2000, 1, 1), 3.85)
    # Independent release jitter, identical for all policies with the same seed.
    offset = c["skew_ms"] + Random(seed * 1009 + 100).randint(-c["skew_range_ms"], c["skew_range_ms"])
    stock = Inventory({**c, "skew_ms": offset}, seed)
    attempts = 0
    receipts = []
    status = "miss"
    lead = 3850 if legacy else policy.lead_ms
    opening = 0
    scale = 10_000  # simulated ms per real second for the bounded HTTP run

    def now():
        return (monotonic() - opening) * scale

    def client(actor):
        nonlocal attempts, status
        # Separate streams keep competitor behaviour stable when user settings change.
        rand = Random(seed * 1009 + actor)
        if actor:
            at = c["rival_ms"] + rand.uniform(-c["spread_ms"], c["spread_ms"])
            court = rand.randrange(c["courts"])
        else:
            at = max(-lead, c["prepare_ms"] - c["warm_ms"])
            court = 0
        # Only the simulated opponents and explicit historical controls cap rounds.
        limit = 4 if actor else 12 if legacy else c["max_rounds"]
        for turn in (range(limit) if limit else count()):
            deadline = 10000 if actor else policy.window_ms
            if at >= deadline or court >= c["courts"]:
                return
            if not actor and not legacy and not policy.can_send(at):
                return
            if http:
                sleep(max(0, (at - now()) / scale))
                at = max(now(), at)
                if at >= deadline:
                    return
            sent_at = at
            replies = []
            # Wait for all lanes before moving on to another court.
            for lane in range(1 if actor else c["lanes"]):
                if not actor:
                    attempts += 1
                    receipts.append(dict(at=round(at, 1), actor=0, court=court + 1,
                                         event="send", lane=lane + 1))
                up = max(1, c["transit_ms"] + rand.uniform(-c["jitter_ms"], c["jitter_ms"]))
                down = max(1, c["transit_ms"] + rand.uniform(-c["jitter_ms"], c["jitter_ms"]))
                connect = 1000 if actor or legacy else policy.connect_ms
                read = 2000 if actor or legacy else policy.read_ms
                failed = rand.random() * 100 < c["connect_pct"] or up > connect
                slow = rand.uniform(1800, 4500) if rand.random() * 100 < c["slow_pct"] else 0
                lost = rand.random() * 100 < c["loss_pct"]
                replies.append((at + up, failed, down, slow, lost, read, connect, lane))
            outcomes = []
            for arrival, failed, down, slow, lost, read, connect, lane in sorted(replies):
                if failed:
                    end, reply = at + connect, "connect"
                else:
                    reply, queue, arrived = yield arrival, court
                    delay = down + c["service_ms"] + queue + slow
                    if lost or delay > read:
                        reply, delay = "unknown", read
                    end = arrived + delay
                outcomes.append((reply, end))
                if not actor:
                    receipts.append(dict(at=round(end, 1), actor=0, court=court + 1,
                                         event="reply_" + reply, sent=round(at, 1), lane=lane + 1))
            kinds = {r for r, _ in outcomes}
            at = max(end for _, end in outcomes)
            if "won" in kinds:
                if not actor:
                    status = "confirmed"
                return
            if "unknown" in kinds or "duplicate" in kinds:
                if not actor:
                    status = "uncertain"
                    for delay in (c["confirm_ms"], *(t * 1000 for t in ORDER_CHECK_SECONDS[1:])):
                        if delay < c["confirm_ms"]:
                            continue
                        if stock.visible.get(0, float("inf")) <= at + delay:
                            status = "reconciled"
                            receipts.append(dict(at=round(at + delay, 1), actor=0,
                                                 court=court + 1, event="verified"))
                            break
                return
            if "occupied" in kinds:
                court += 1
            elif actor:
                at = max(0, at) + rand.uniform(40, 180)
            elif legacy:
                at += old_clock.retry_wait(old_clock.nominal_open + timedelta(milliseconds=at),
                                           uniform=rand.uniform) * 1000
            elif "early" in kinds and c["early_gap_ms"]:
                # Simulation only. Never overlap waves or retry an ambiguous receipt.
                at += c["early_gap_ms"]
            else:
                at += policy.retry_delay(at, turn + 1, rand.uniform,
                                         last_dispatch_ms=None if wait_after_reply else sent_at)

    clients = [client(i) for i in range(c["rivals"] + 1)]
    if not http:
        queue = []
        seq = count()

        def resume(actor, reply=None):
            try:
                at, court = clients[actor].send(reply)
                heappush(queue, (at, next(seq), actor, court))
            except StopIteration:
                pass

        for actor in range(len(clients)):
            resume(actor)
        while queue:
            at, _, actor, court = heappop(queue)
            reply, wait = stock.accept(actor, court, at)
            resume(actor, (reply, wait, at))
    else:
        opening = monotonic() + .06 + max(lead, c["spread_ms"] - c["rival_ms"]) / scale
        _run_http(clients, stock, now, scale, c)
    trace = sorted(stock.trace + receipts, key=lambda row: row["at"])
    first = next((r["at"] for r in stock.trace if r["actor"] == 0 and r["event"] != "early"), None)
    return dict(status=status, won=0 in stock.visible, attempts=attempts, trace=trace,
                open_ms=stock.open_ms, first_valid_ms=None if first is None else round(first - stock.open_ms, 1))


def _run_http(clients, stock, now, scale, c):
    """Private, short-lived loopback server. No configurable destinations or credentials."""
    class Server(HTTPServer):
        request_queue_size = 32

    class Handler(BaseHTTPRequestHandler):
        timeout = 1

        def do_POST(self):
            parts = self.path.strip("/").split("/")
            if len(parts) != 2 or not all(p.isdecimal() and len(p) <= 2 for p in parts):
                return self.send_error(400)
            actor, court = map(int, parts)
            if actor >= len(clients) or court >= c["courts"]:
                return self.send_error(400)
            arrived = now()
            reply, wait = stock.accept(actor, court, arrived)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(f"{reply} {wait} {arrived}".encode())

        def log_message(self, *args):
            pass

    def run(actor):
        reply = None
        while True:
            try:
                arrival, court = clients[actor].send(reply)
            except StopIteration:
                return
            sleep(max(0, (arrival - now()) / scale))
            conn = HTTPConnection(*server.server_address, timeout=1)
            try:
                conn.request("POST", f"/{actor}/{court}", body=b"")
                result, wait, arrived = conn.getresponse().read().decode().split()
                reply = result, float(wait), float(arrived)
            finally:
                conn.close()

    with Server(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, args=(.02,), daemon=True)
        worker.start()
        try:
            with ThreadPoolExecutor(max_workers=len(clients)) as executor:
                list(executor.map(run, range(len(clients))))
        finally:
            server.shutdown()
            worker.join()


def summarize(results):
    n = len(results)
    wins = sum(r["won"] for r in results)
    direct = sum(r["status"] == "confirmed" for r in results)
    recovered = sum(r["status"] == "reconciled" for r in results)
    uncertain = sum(r["status"] == "uncertain" for r in results)
    worst = min(mean(r["won"] for r in results[i::5]) for i in range(5))
    requests = mean(r["attempts"] for r in results)
    valid = [r["first_valid_ms"] for r in results if r["first_valid_ms"] is not None]
    score = 100 * wins / n
    return dict(score=round(max(0, score), 1), wins=wins, direct=direct, recovered=recovered,
                reached=len(valid), first_valid_ms=round(median(valid), 1) if valid else None,
                uncertain=uncertain, worst=round(100 * worst, 1), requests=round(requests, 2))


def compare(c):
    outputs = {}
    for label, config in (("trial", c), ("live", {**c, **asdict(LIVE_POLICY),
                                               "warm_ms": 12000, "confirm_ms": ORDER_CHECK_SECONDS[0]*1000, "early_gap_ms": 0, "max_rounds": 0}),
                          ("legacy", {**c, "window_ms": 10000, "confirm_ms": 120000, "warm_ms": 12000})):
        rows = [race(config, c["seed"] + i, legacy=label == "legacy") for i in range(c["runs"])]
        outputs[label] = summarize(rows)
        if label == "trial":
            outputs["example"] = rows[0]
    return outputs
