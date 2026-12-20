from __future__ import annotations

import importlib.util
import fcntl
import hashlib
import json
import os
import random
import re
import secrets
import sys
import threading
import time as pytime
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import pymysql
import requests
from apscheduler.executors.pool import (
    ThreadPoolExecutor as APSchedulerThreadPoolExecutor,
)
from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.background import BackgroundScheduler
from flask import current_app
from pymysql.cursors import DictCursor

# ---------------------------------------------------------------------------
# 先把同级 legacy 包目录 app/ 注册成真正的 Python package，避免与根目录 app.py 冲突
# ---------------------------------------------------------------------------


def _json_default(obj):
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    return str(obj)


def _bootstrap_legacy_app_package() -> Path:
    root_dir = Path(__file__).resolve().parent
    pkg_dir = root_dir / "app"
    init_file = pkg_dir / "__init__.py"
    if not init_file.exists():
        raise ImportError(f"未找到 legacy 包目录：{pkg_dir}")

    mod = sys.modules.get("app")
    if mod is not None:
        mod_file = getattr(mod, "__file__", "") or ""
        mod_path = Path(mod_file).resolve() if mod_file else None
        if mod_path == init_file.resolve() or getattr(mod, "__path__", None):
            return pkg_dir
        # 若 sys.modules['app'] 指向根目录 app.py，则强制替换为包
        sys.modules.pop("app", None)

    spec = importlib.util.spec_from_file_location(
        "app",
        str(init_file),
        submodule_search_locations=[str(pkg_dir)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"无法为 legacy 包创建 spec：{pkg_dir}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["app"] = module
    spec.loader.exec_module(module)
    return pkg_dir


LEGACY_APP_DIR = _bootstrap_legacy_app_package()

from app import logger_set_up  # type: ignore  # noqa: E402
from app.config.env import MAX_BOOKING_LANES
from app.config.sys_config import Urls  # type: ignore  # noqa: E402
from app.data.data import BookingResult, Field, Venue  # type: ignore  # noqa: E402
from app.data.db import FieldStore, VenueStore  # type: ignore  # noqa: E402
from app.scheduler import Court, CourtTaskScheduler  # type: ignore  # noqa: E402
from app.service.crawler import (  # noqa: F401
    BookingAuthUnavailable,
    MFARequiredError,
    UserSessionManager,  # type: ignore  # noqa: E402
)

from app.service.booking_runtime import (
    BookingLaneSessions, OPENING_POLICY, LIVE_POLICY, ORDER_CHECK_SECONDS, lane_offset_ms,
)

logger = logger_set_up(__name__)

IMAGE_PREFIX = "http://202.117.17.144:8080/web/upload/image"


# ---------------------------------------------------------------------------
# 配置与基础工具
# ---------------------------------------------------------------------------


def _cfg(config: Dict[str, Any], key: str, default: Any) -> Any:
    val = config.get(key, default)
    return default if val is None else val


def _parse_date(v: Any) -> date:
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v).strip())


def _parse_dt(v: Any) -> Optional[datetime]:
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    s = str(v).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    return None


def _parse_date_safe(v: Any) -> Optional[date]:
    if not v:
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v).strip()[:10])
    except Exception:
        return None


def _to_float_or_none(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except Exception:
        return None


def _order_status_text(status: Any) -> str:
    mapping = {
        1: "完成",
        0: "待处理",
        2: "已取消",
        3: "处理中",
    }
    try:
        return mapping.get(int(status), str(status or "未知"))
    except Exception:
        return str(status or "未知")


def compute_booking_open_day(target_day: str, advanceday: int) -> str:
    return (_parse_date(target_day) - timedelta(days=int(advanceday))).isoformat()


def compute_nearest_prepare_datetime(tz_name: str = "Asia/Shanghai") -> str:
    tz = ZoneInfo(tz_name)
    now = datetime.now(tz)
    start_dt = datetime.combine(now.date(), time(8, 40, 5), tzinfo=tz)
    end_dt = datetime.combine(now.date(), time(21, 40, 0), tzinfo=tz)
    if start_dt <= now <= end_dt:
        return (now + timedelta(seconds=5)).strftime("%Y-%m-%d %H:%M:%S")
    if now < start_dt:
        return start_dt.strftime("%Y-%m-%d %H:%M:%S")
    nxt = datetime.combine(now.date() + timedelta(days=1), time(8, 40, 5), tzinfo=tz)
    return nxt.strftime("%Y-%m-%d %H:%M:%S")


def compute_booking_run_datetime(
    open_day: str | date,
    *,
    boot_lead_seconds: float = 45.0,
) -> str:
    lead = max(0.0, float(boot_lead_seconds or 0.0))
    open_dt = datetime.combine(_parse_date(open_day), time(8, 40, 0))
    return (open_dt - timedelta(seconds=lead)).strftime("%Y-%m-%d %H:%M:%S")


def compute_local_effective_open(
    open_dt: datetime,
    bias_seconds: float,
) -> datetime:
    return open_dt - timedelta(seconds=max(0.0, float(bias_seconds)))


def should_skip_prepare(prepare_run_at: Any, booking_run_at: Any) -> bool:
    p = _parse_dt(prepare_run_at)
    b = _parse_dt(booking_run_at)
    if not p or not b:
        return False
    # 只要预热已经被推迟到抢场当天，或者更晚，就直接跳过
    return p.date() >= b.date()


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def _time_no_start_hour(time_no: str) -> Optional[int]:
    s = str(time_no or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{1,2}):(\d{2})", s)
    if not m:
        return None
    return int(m.group(1))


def _target_weekday(target_day: date | str) -> int:
    return _parse_date(target_day).weekday()


@dataclass(frozen=True)
class BookingStrategyProfile:
    tier: str
    hot_score: int
    hot_reasons: List[str]
    executor_name: str
    captcha_low: int
    captcha_high: int
    captcha_max_age_seconds: float
    prefetch_lead_seconds: float
    refresh_offsets: List[float]
    refresh_budget: int
    retry_before_open: Tuple[Tuple[float, float, float], ...]
    retry_after_open: Tuple[Tuple[float, float, float], ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tier": self.tier,
            "hot_score": self.hot_score,
            "hot_reasons": list(self.hot_reasons),
            "executor_name": self.executor_name,
            "captcha_low": self.captcha_low,
            "captcha_high": self.captcha_high,
            "captcha_max_age_seconds": self.captcha_max_age_seconds,
            "prefetch_lead_seconds": self.prefetch_lead_seconds,
            "refresh_offsets": list(self.refresh_offsets),
            "refresh_budget": self.refresh_budget,
            "slot_source_mode": "database_cache_only_during_booking",
            "network_slot_refresh_during_booking": False,
        }


def build_booking_strategy_profile(
    db: Optional["Database"],
    config: Dict[str, Any],
    *,
    venue_id: int,
    target_day: str | date,
    time_no: str,
) -> BookingStrategyProfile:
    score = 0
    reasons: List[str] = []
    start_hour = _time_no_start_hour(time_no)
    weekday = _target_weekday(target_day)

    if start_hour is not None:
        if 18 <= start_hour <= 21:
            score += 38
            reasons.append("晚间黄金时段")
        elif 16 <= start_hour < 18:
            score += 18
            reasons.append("傍晚热门时段")
        elif 7 <= start_hour <= 9:
            score += 8
            reasons.append("早间集中时段")

    if weekday in (4, 5, 6):
        score += 14
        reasons.append("周末/周五需求更高")

    if db is not None:
        recent_jobs = db.count_recent_similar_jobs(
            int(venue_id),
            weekday=weekday,
            time_no=str(time_no),
            days=21,
        )
        if recent_jobs:
            delta = min(20, recent_jobs * 3)
            score += delta
            reasons.append(f"近 21 天同类任务较多（{recent_jobs} 条）")

        stat = db.get_booking_slot_profile_stat(
            int(venue_id),
            weekday=weekday,
            time_no=str(time_no),
        )
        total_count = _safe_int((stat or {}).get("total_count"))
        if total_count >= 3:
            occupied_count = _safe_int((stat or {}).get("occupied_count"))
            null_count = _safe_int((stat or {}).get("null_result_count"))
            success_count = _safe_int((stat or {}).get("success_count"))
            occupied_ratio = occupied_count / max(total_count, 1)
            null_ratio = null_count / max(total_count, 1)
            success_ratio = success_count / max(total_count, 1)

            if occupied_ratio > 0:
                delta = min(25, round(occupied_ratio * 25))
                if delta > 0:
                    score += delta
                    reasons.append(f"历史占用竞争高（占用率约 {occupied_ratio:.0%}）")

            if null_ratio >= 0.2:
                delta = min(12, round(null_ratio * 12))
                if delta > 0:
                    score += delta
                    reasons.append("历史上验证码/网络抖动较多")

            if total_count >= 5 and success_ratio <= 0.25:
                score += 8
                reasons.append("历史成功率偏低，建议更激进策略")

    score = max(0, min(100, int(score)))

    if score >= 72:
        return BookingStrategyProfile(
            tier="HOT",
            hot_score=score,
            hot_reasons=reasons or ["综合竞争度高"],
            executor_name="hot",
            captcha_low=max(3, int(_cfg(config, "CAPTCHA_LOW_HOT", 3))),
            captcha_high=max(
                max(3, int(_cfg(config, "CAPTCHA_LOW_HOT", 3))),
                int(_cfg(config, "CAPTCHA_HIGH_HOT", 6)),
            ),
            captcha_max_age_seconds=float(_cfg(config, "CAPTCHA_MAX_AGE_HOT", 45.0)),
            prefetch_lead_seconds=float(_cfg(config, "BOOKING_HOT_LEAD_SECONDS", 9.0)),
            refresh_offsets=[],
            refresh_budget=0,
            retry_before_open=((12.0, 8.0, 1.2), (8.0, 4.0, 0.45), (4.0, 0.0, 0.16)),
            retry_after_open=((4.0, 0.0, 0.16), (8.0, 4.0, 0.75)),
        )
    if score >= 42:
        return BookingStrategyProfile(
            tier="WARM",
            hot_score=score,
            hot_reasons=reasons or ["综合竞争度中等"],
            executor_name="default",
            captcha_low=max(3, int(_cfg(config, "CAPTCHA_LOW_WARM", 3))),
            captcha_high=max(
                max(3, int(_cfg(config, "CAPTCHA_LOW_WARM", 3))),
                int(_cfg(config, "CAPTCHA_HIGH_WARM", 5)),
            ),
            captcha_max_age_seconds=float(_cfg(config, "CAPTCHA_MAX_AGE_WARM", 45.0)),
            prefetch_lead_seconds=float(_cfg(config, "BOOKING_WARM_LEAD_SECONDS", 8.0)),
            refresh_offsets=[],
            refresh_budget=0,
            retry_before_open=((12.0, 8.0, 1.4), (8.0, 4.0, 0.6), (4.0, 0.0, 0.24)),
            retry_after_open=((4.0, 0.0, 0.24), (8.0, 4.0, 0.9)),
        )
    return BookingStrategyProfile(
        tier="NORMAL",
        hot_score=score,
        hot_reasons=reasons or ["综合竞争度常规"],
        executor_name="default",
        captcha_low=max(3, int(_cfg(config, "CAPTCHA_LOW_NORMAL", 3))),
        captcha_high=max(
            max(3, int(_cfg(config, "CAPTCHA_LOW_NORMAL", 3))),
            int(_cfg(config, "CAPTCHA_HIGH_NORMAL", 4)),
        ),
        captcha_max_age_seconds=float(_cfg(config, "CAPTCHA_MAX_AGE_NORMAL", 45.0)),
        prefetch_lead_seconds=float(_cfg(config, "BOOKING_NORMAL_LEAD_SECONDS", 7.0)),
        refresh_offsets=[],
        refresh_budget=0,
        retry_before_open=((12.0, 8.0, 1.6), (8.0, 4.0, 0.8), (4.0, 0.0, 0.32)),
        retry_after_open=((4.0, 0.0, 0.32), (8.0, 4.0, 1.0)),
    )


# ---------------------------------------------------------------------------
# Web 侧数据库访问层
# ---------------------------------------------------------------------------


def _parse_field_id_list(payload: Dict[str, Any]) -> List[str]:
    raw = payload.get("field_ids")
    if isinstance(raw, str):
        items = raw.replace("，", ",").split(",")
    elif isinstance(raw, list):
        items = raw
    else:
        items = [raw]

    result: List[str] = []
    seen: set[str] = set()
    for item in items:
        field_id = str(item or "").strip()
        if field_id and field_id not in seen:
            result.append(field_id)
            seen.add(field_id)
    return result


def describe_booking_outcome(result: Dict[str, Any]) -> Dict[str, str]:
    """Summarize recorded evidence without changing submission decisions."""
    status = str(result.get("status") or "FAILED")
    message = str(result.get("message") or "未获得有效预约结果")
    attempts = _safe_int(result.get("attempts"))
    counters = result.get("attempt_counters") or {}
    stats = (result.get("captcha_pool") or {}).get("captcha_stats") or {}
    if status == "SUCCESS":
        return {"code": "ORDER_CREATED", "message": message}
    if status == "AWAITING_ORDER":
        return {"code": "AWAITING_ORDER", "message": message if result.get("message") else "提交回执不完整，等待核对本人订单"}
    if status == "ORDER_UNCONFIRMED":
        return {"code": "ORDER_UNCONFIRMED", "message": message}
    if attempts == 0:
        if _safe_int(stats.get("miss")) > 0:
            return {"code": "NOT_SUBMITTED_VERIFICATION", "message": "未发出预约请求：提交前缺少可用验证码"}
        return {"code": "NOT_SUBMITTED", "message": "未发出预约请求：" + message}
    if counters.get("candidates_exhausted"):
        return {"code": "CANDIDATES_EXHAUSTED", "message": message}
    if message == "数据有误，请重新预定":
        return {"code": "DATA_REJECTED", "message": message}
    if "数量超过限制" in message or "配额" in message:
        return {
            "code": "QUOTA_REJECTED",
            "message": f"{message} 建议：在'我的任务'页面取消不需要的任务后重试。"
        }
    if "同时段已订相同类型场地" in message:
        return {"code": "SAME_SLOT_CONFLICT", "message": "学校提示本人同时段已有同类型订单，请查看我的场次。"}
    if "已被预" in message or "同时段" in message or _safe_int(counters.get("occupied")) > 0:
        return {
            "code": "BOOKING_REJECTED",
            "message": f"{message} 建议：1) 尝试其他时段；2) 创建候选任务覆盖多个场地。"
        }
    if "登录" in message or "认证" in message or _safe_int(counters.get("login_expired")) > 0:
        return {
            "code": "AUTH_EXPIRED",
            "message": f"{message} 建议：在任务创建时启用'强制重登'选项，或检查学校账号状态。"
        }
    return {"code": "UNCONFIRMED_RESPONSE", "message": message}


class Database:
    def __init__(self, config: Dict[str, Any]):
        self.config = dict(config)
        self._conn_lock = threading.Lock()
        self.conn = self._connect()

    def _connect(self):
        return pymysql.connect(
            host=_cfg(self.config, "DB_HOST", "127.0.0.1"),
            port=int(_cfg(self.config, "DB_PORT", 3306)),
            user=_cfg(self.config, "DB_USER", "root"),
            password=_cfg(self.config, "DB_PASSWORD", ""),
            database=_cfg(self.config, "DB_NAME", "xjtu_court_credict"),
            charset="utf8mb4",
            cursorclass=DictCursor,
            autocommit=True,
        )

    def _ensure_conn(self) -> None:
        """保证连接可用；重建时加锁，避免多线程并发 ping 失败后重复 _connect()
        导致旧连接泄漏、self.conn 被乱序覆盖。"""
        with self._conn_lock:
            try:
                self.conn.ping(reconnect=True)
                return
            except Exception:
                pass
            old = self.conn
            self.conn = self._connect()
            if old is not None and old is not self.conn:
                try:
                    old.close()
                except Exception:
                    pass

    def close(self) -> None:
        with self._conn_lock:
            try:
                self.conn.close()
            except Exception:
                pass

    def _fetchone(
        self, sql: str, params: Sequence[Any] | None = None
    ) -> Optional[Dict[str, Any]]:
        self._ensure_conn()
        with self.conn.cursor() as cur:
            cur.execute(sql, params or ())
            return cur.fetchone()

    def _fetchall(
        self, sql: str, params: Sequence[Any] | None = None
    ) -> List[Dict[str, Any]]:
        self._ensure_conn()
        with self.conn.cursor() as cur:
            cur.execute(sql, params or ())
            return list(cur.fetchall())

    def _execute(self, sql: str, params: Sequence[Any] | None = None) -> int:
        self._ensure_conn()
        clipped = self._clip_long_params(sql, params)
        for attempt in range(2):
            try:
                with self.conn.cursor() as cur:
                    affected = cur.execute(sql, clipped)
                self.conn.commit()
                return int(affected)
            except Exception as exc:
                # MySQL 1213 死锁 / 1205 锁等待超时：并发抢场提交与状态更新竞争时偶发。
                # 回滚后立刻重试一次（重试前释放旧游标），避免整个抢场任务被锁异常打断。
                if attempt == 0 and self._is_lock_related_error(exc):
                    try:
                        if getattr(self.conn, "open", False):
                            self.conn.rollback()
                    except Exception:
                        pass
                    continue
                try:
                    if getattr(self.conn, "open", False):
                        self.conn.rollback()
                except Exception:
                    pass
                raise
        raise RuntimeError("数据库写入重试两次后仍失败")  # pragma: no cover

    @staticmethod
    def _is_lock_related_error(exc: Exception) -> bool:
        msg = str(exc)
        return "1213" in msg or "1205" in msg or "Deadlock" in msg or "deadlock" in msg

    # 判定某列是否为"需要截断的短消息列"（varchar(255) 级别）：
    #  booking_job.last_message / booking_slot_profile_stat.last_message /
    #  pending_mfa_login.last_message / user_booked_slot.result_message。
    # 注意：ai_chat_message.content / tool_calls_json（longtext）绝不能截断，
    # 否则 AI 对话的工具结果会被截成 255 字符，助手就会报"工具返回内容被截断了"。
    _MESSAGE_COL_RE = re.compile(r"(?:last_)?message$", re.IGNORECASE)

    @staticmethod
    def _message_param_indices(sql: str) -> List[int]:
        """返回 SQL 中绑定到"短消息列"的 %s 占位符下标（按参数顺序）。

        只处理两种形态：
          * INSERT INTO tbl (col1, col2, ...) VALUES (%s, %s, ...)
              列列表顺序 == VALUES 占位符顺序；
          * UPDATE tbl SET col1 = %s, col2 = IF(%s = '', col2, %s) ...
              按 %s 出现的先后，各自绑定其左侧最近的 SET 目标列。

        解析失败或未命中任何短消息列时返回 []（保守不截断）——
        宁可偶尔触发 MySQL 1406，也绝不损坏 longtext 列的完整内容。
        """
        # 统一用原始 SQL 做匹配与占位符计数（sql.upper() 会把 %s 变成 %S，
        # 破坏占位符定位），列名大小写交给 _MESSAGE_COL_RE(re.I) 处理。
        m_ins = re.search(
            r"INSERT\s+INTO\s+[^(\s]+(?:\s*\(([^)]*)\))?\s*VALUES\s*\(([^)]*)\)",
            sql,
            re.I | re.S,
        )
        if m_ins:
            cols_raw = m_ins.group(1) or ""
            if not cols_raw.strip():
                return []
            cols = [c.strip().strip("`") for c in cols_raw.split(",")]
            values_raw = m_ins.group(2) or ""
            # VALUES 括号内按顶层逗号切 token，逐个与列对齐：
            #   %s  -> 占一个参数位，对应当前列
            #   字面量(数字/NULL/字符串) -> 不占参数位，列继续推进
            # 例：slot_profile_stat 的 VALUES (%s,%s,%s,1,...) 里 "1" 不占参数位，
            #     last_message 列(第13个)对应第12个参数，二者错位必须这样对齐。
            tokens = [t.strip() for t in values_raw.split(",")]
            indices: List[int] = []
            param_idx = 0
            for col, token in zip(cols, tokens):
                if token == "%s":
                    if Database._MESSAGE_COL_RE.search(col):
                        indices.append(param_idx)
                    param_idx += 1
            return indices

        # UPDATE 分支用原始 SQL 分割 %s 定位每个占位符绑定的 SET 目标列
        m_upd = re.search(
            r"UPDATE\s+[^(\s]+\s+SET\s+(.*?)(?:\s+WHERE\s|\s*$)",
            sql,
            re.I | re.S,
        )
        if m_upd:
            set_part = m_upd.group(1)
            segments = set_part.split("%s")
            indices: List[int] = []
            for pos, seg in enumerate(segments[:-1]):
                # 该 %s 左侧最近的 SET 目标列。覆盖三种赋值形态：
                #   "... col = "               -> col（普通赋值）
                #   "... col = IF(%s = '', c"  -> col（IF 三目，%s 在条件里，绑定同一列）
                #   "... col = COALESCE(%s, c" -> col（COALESCE，%s 绑定该列）
                m_col = (
                    re.search(r"([A-Z_]+)\s*=\s*(?:IF|COALESCE)\s*\(?\s*$", seg, re.I)
                    or re.search(r"([A-Z_]+)\s*=\s*$", seg, re.I)
                    or re.search(r"([A-Z_]+)\s*,?\s*$", seg, re.I)
                )
                col = m_col.group(1) if m_col else ""
                if col and Database._MESSAGE_COL_RE.search(col):
                    indices.append(pos)
            return indices

        return []

    @classmethod
    def _clip_long_params(
        cls, sql: str, params: Sequence[Any] | None
    ) -> Sequence[Any] | None:
        """把写入短消息列（varchar 255）的过长字符串截断，避免 MySQL 1406。

        历史教训（本次修复的根因）：旧实现用 sql_lower.count("message") 判断，
        ai_chat_message 表名里的 "message" 会被命中，导致该表 INSERT 的
        content / tool_calls_json（longtext）被无差别截成 255 字符——
        AI 工具返回被截断、对话报"工具返回内容被截断了"。
        现在改为按列解析，只截断绑定到短消息列的参数，其余列原样保留。
        """
        if not params:
            return params
        indices = cls._message_param_indices(sql)
        if not indices:
            return params
        clipped: List[Any] = []
        for i, value in enumerate(params):
            if i in indices and isinstance(value, str) and len(value) > 255:
                clipped.append(value[:255])
            else:
                clipped.append(value)
        return clipped

    def _executemany(self, sql: str, params_list: Sequence[Sequence[Any]]) -> int:
        self._ensure_conn()
        try:
            with self.conn.cursor() as cur:
                affected = cur.executemany(sql, params_list)
            self.conn.commit()
            return int(affected)
        except Exception:
            try:
                if getattr(self.conn, "open", False):
                    self.conn.rollback()
            except Exception:
                pass
            raise

    # ---------------------------
    # user / allow list
    # ---------------------------
    def load_user_cred(self, user_key: str) -> Optional[Dict[str, Any]]:
        return self._fetchone(
            """
            SELECT username, password, device_id, id_token, refresh_token
            FROM user_cred
            WHERE username = %s
            LIMIT 1
            """,
            (user_key,),
        )

    def try_start_booking_job(self, job_id: int, message: str = "开始抢场") -> bool:
        affected = self._execute(
            """
            UPDATE booking_job
            SET status = 'BOOKING',
                last_message = %s,
                updated_at = CURRENT_TIMESTAMP
            WHERE job_id = %s
              AND status IN ('SCHEDULED', 'PREPARED', 'PREPARING', 'PREPARE_FAILED')
            """,
            (message, job_id),
        )
        return int(affected or 0) == 1

    def mark_stale_booking_jobs_failed(
        self, stale_before: datetime, message: str
    ) -> List[int]:
        stale_at = stale_before.strftime("%Y-%m-%d %H:%M:%S")
        rows = self._fetchall(
            """
            SELECT job_id
            FROM booking_job
            WHERE status = 'BOOKING'
              AND booking_run_at < %s
              AND updated_at < %s
            ORDER BY booking_run_at ASC, job_id ASC
            """,
            (stale_at, stale_at),
        )
        job_ids = [int(row["job_id"]) for row in rows]
        for job_id in job_ids:
            self._execute(
                """
                UPDATE booking_job
                SET status = 'FAILED',
                    last_message = %s,
                    last_booking_at = COALESCE(last_booking_at, CURRENT_TIMESTAMP),
                    updated_at = CURRENT_TIMESTAMP
                WHERE job_id = %s AND status = 'BOOKING' AND updated_at < %s
                """,
                (message, job_id, stale_at),
            )
        return job_ids

    def mark_missed_pending_booking_jobs_failed(
        self, missed_before: datetime, message: str
    ) -> List[int]:
        missed_at = missed_before.strftime("%Y-%m-%d %H:%M:%S")
        rows = self._fetchall(
            """
            SELECT job_id
            FROM booking_job
            WHERE status IN ('SCHEDULED', 'PREPARED', 'PREPARING', 'PREPARE_FAILED')
              AND booking_run_at < %s
            ORDER BY booking_run_at ASC, job_id ASC
            """,
            (missed_at,),
        )
        job_ids = [int(row["job_id"]) for row in rows]
        for job_id in job_ids:
            self._execute(
                """
                UPDATE booking_job
                SET status = 'FAILED',
                    last_message = %s,
                    last_booking_at = COALESCE(last_booking_at, CURRENT_TIMESTAMP),
                    updated_at = CURRENT_TIMESTAMP
                WHERE job_id = %s
                  AND status IN ('SCHEDULED', 'PREPARED', 'PREPARING', 'PREPARE_FAILED')
                """,
                (message, job_id),
            )
        return job_ids

    def delete_user_session_cache(self, user_key: str) -> int:
        try:
            with self.conn.cursor() as cur:
                cur.execute("DELETE FROM user_session WHERE user_key = %s", (user_key,))
                affected = int(cur.rowcount or 0)
            self.conn.commit()
            return affected
        except Exception:
            self.conn.rollback()
            raise

    def delete_user_cascade(self, username: str) -> Dict[str, int]:
        """
        彻底删除某个普通用户在本站的所有数据。
        返回各表删除条数，方便管理员提示。
        """
        deleted_logs = 0
        deleted_jobs = 0
        deleted_favorites = 0
        deleted_sessions = 0
        deleted_creds = 0
        deleted_allow = 0

        try:
            with self.conn.cursor() as cur:
                # 先找出该用户的任务，后面要删日志
                cur.execute(
                    "SELECT job_id FROM booking_job WHERE user_key = %s",
                    (username,),
                )
                job_rows = cur.fetchall() or []
                job_ids = [
                    int(r["job_id"]) for r in job_rows if r.get("job_id") is not None
                ]

                if job_ids:
                    placeholders = ", ".join(["%s"] * len(job_ids))
                    cur.execute(
                        f"DELETE FROM booking_job_log WHERE job_id IN ({placeholders})",
                        tuple(job_ids),
                    )
                    deleted_logs = int(cur.rowcount or 0)

                cur.execute("DELETE FROM booking_job WHERE user_key = %s", (username,))
                deleted_jobs = int(cur.rowcount or 0)

                cur.execute(
                    "DELETE FROM favorite_venue WHERE user_key = %s", (username,)
                )
                deleted_favorites = int(cur.rowcount or 0)

                cur.execute("DELETE FROM user_session WHERE user_key = %s", (username,))
                deleted_sessions = int(cur.rowcount or 0)

                cur.execute("DELETE FROM user_cred WHERE username = %s", (username,))
                deleted_creds = int(cur.rowcount or 0)

                cur.execute(
                    "DELETE FROM allowed_site_user WHERE username = %s", (username,)
                )
                deleted_allow = int(cur.rowcount or 0)

                cur.execute(
                    "DELETE FROM user_booked_slot WHERE user_key = %s", (username,)
                )
                deleted_booked_slots = int(cur.rowcount or 0)
                cur.execute(
                    "DELETE FROM pending_mfa_login WHERE username = %s", (username,)
                )
                deleted_pending_mfa = int(cur.rowcount or 0)
                cur.execute(
                    "DELETE FROM admin_user_message WHERE user_key = %s", (username,)
                )
                deleted_admin_messages = int(cur.rowcount or 0)

            self.conn.commit()
            return {
                "logs": deleted_logs,
                "jobs": deleted_jobs,
                "favorites": deleted_favorites,
                "sessions": deleted_sessions,
                "creds": deleted_creds,
                "allowlist": deleted_allow,
                "booked_slots": deleted_booked_slots,
                "pending_mfa": deleted_pending_mfa,
                "admin_messages": deleted_admin_messages,
            }
        except Exception:
            self.conn.rollback()
            raise

    def _token_preview(self, token: Any, *, head: int = 10, tail: int = 6) -> str:
        s = str(token or "").strip()
        if not s:
            return ""
        if len(s) <= head + tail + 3:
            return s
        return f"{s[:head]}...{s[-tail:]}"

    def list_users_for_admin(self) -> List[Dict[str, Any]]:
        rows = self._fetchall("""
            SELECT
                u.username,
                u.device_id,

                COALESCE(a.enabled, 0) AS allowed_enabled,
                COALESCE(a.note, '') AS allow_note,
                a.updated_at AS allow_updated_at,

                COALESCE(f.favorite_count, 0) AS favorite_count,

                COALESCE(j.running_job_count, 0) AS running_job_count,
                COALESCE(j.total_job_count, 0) AS total_job_count,
                j.latest_job_updated_at AS latest_job_updated_at,

                COALESCE(b.booked_count, 0) AS booked_count,
                b.latest_target_day AS latest_target_day,
                b.latest_booked_created_at AS latest_booked_created_at,

                COALESCE(m.active_message_count, 0) AS active_message_count,
                m.latest_message_created_at AS latest_message_created_at

            FROM user_cred u

            LEFT JOIN allowed_site_user a
                ON a.username = u.username

            LEFT JOIN (
                SELECT
                    user_key,
                    COUNT(*) AS favorite_count
                FROM favorite_venue
                GROUP BY user_key
            ) f
                ON f.user_key = u.username

            LEFT JOIN (
                SELECT
                    user_key,
                    SUM(
                        CASE
                            WHEN status IN ('SCHEDULED', 'PREPARING', 'PREPARED', 'BOOKING')
                            THEN 1 ELSE 0
                        END
                    ) AS running_job_count,
                    COUNT(*) AS total_job_count,
                    MAX(updated_at) AS latest_job_updated_at
                FROM booking_job
                GROUP BY user_key
            ) j
                ON j.user_key = u.username

            LEFT JOIN (
                SELECT
                    user_key,
                    COUNT(*) AS booked_count,
                    MAX(target_day) AS latest_target_day,
                    MAX(created_at) AS latest_booked_created_at
                FROM user_booked_slot
                GROUP BY user_key
            ) b
                ON b.user_key = u.username

            LEFT JOIN (
                SELECT
                    user_key,
                    SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active_message_count,
                    MAX(created_at) AS latest_message_created_at
                FROM admin_user_message
                GROUP BY user_key
            ) m
                ON m.user_key = u.username

            ORDER BY u.username ASC
            """)

        for row in rows:
            row["allowed_enabled"] = bool(int(row.get("allowed_enabled") or 0))
            row["favorite_count"] = int(row.get("favorite_count") or 0)
            row["running_job_count"] = int(row.get("running_job_count") or 0)
            row["total_job_count"] = int(row.get("total_job_count") or 0)
            row["booked_count"] = int(row.get("booked_count") or 0)
            row["active_message_count"] = int(row.get("active_message_count") or 0)

        return rows

    def list_users_with_booked_slot_summary(self) -> List[Dict[str, Any]]:
        """
        管理员“成员场次汇总”从本地数据库读取成员、成功场次与任务概览。
        优先展示允许登录名单中的成员；若库里已有历史订单或任务但允许名单中已不存在，
        也会一并展示，避免遗漏历史数据。
        """
        rows = self._fetchall("""
            SELECT
                base.username,
                COALESCE(a.note, '') AS user_note,
                COALESCE(o.booked_count, 0) AS booked_count,
                o.last_target_day,
                COALESCE(j.task_count, 0) AS task_count,
                j.latest_task_target_day
            FROM (
                SELECT username FROM allowed_site_user
                UNION
                SELECT user_key AS username FROM user_order_sync
                UNION
                SELECT user_key AS username FROM booking_job
            ) base
            LEFT JOIN allowed_site_user a ON a.username = base.username
            LEFT JOIN (
                SELECT user_key, COUNT(sync_id) AS booked_count, MAX(target_day) AS last_target_day
                FROM user_order_sync
                GROUP BY user_key
            ) o ON o.user_key = base.username
            LEFT JOIN (
                SELECT user_key, COUNT(job_id) AS task_count, MAX(target_day) AS latest_task_target_day
                FROM booking_job
                GROUP BY user_key
            ) j ON j.user_key = base.username
            ORDER BY base.username ASC
            """)
        for row in rows:
            row["booked_count"] = int(row.get("booked_count") or 0)
            row["task_count"] = int(row.get("task_count") or 0)
        return rows

    def list_booking_jobs_for_admin(
        self,
        *,
        user_keys: Optional[Sequence[str]] = None,
        target_day: Optional[str | date] = None,
    ) -> List[Dict[str, Any]]:
        """
        管理员汇总页直接读取 booking_job，本地数据库查询，不触发任何网络请求。
        日期口径使用任务目标日期 booking_job.target_day，不使用创建时间。
        """
        sql = """
            SELECT bj.*, v.name AS venue_name, COALESCE(a.note, '') AS user_note
            FROM booking_job bj
            LEFT JOIN venue v ON v.venue_id = bj.venue_id
            LEFT JOIN allowed_site_user a ON a.username = bj.user_key
        """
        params: List[Any] = []
        conditions: List[str] = []

        cleaned_users = [str(x).strip() for x in (user_keys or []) if str(x).strip()]
        if cleaned_users:
            placeholders = ", ".join(["%s"] * len(cleaned_users))
            conditions.append(f"bj.user_key IN ({placeholders})")
            params.extend(cleaned_users)

        if target_day:
            conditions.append("bj.target_day = %s")
            params.append(_parse_date(target_day))

        if conditions:
            sql += " WHERE " + " AND ".join(conditions)

        sql += """
            ORDER BY
                bj.user_key ASC,
                bj.target_day DESC,
                bj.booking_run_at ASC,
                bj.created_at DESC,
                bj.job_id DESC
        """

        rows = self._fetchall(sql, tuple(params))
        for row in rows:
            if row.get("payload_json"):
                try:
                    row["payload"] = json.loads(row["payload_json"])
                except Exception:
                    row["payload"] = {}
            else:
                row["payload"] = {}

        return [self._normalize_booking_job_row(row) for row in rows]

    # ---------------------------
    # 场次使用市场 (slot market)
    # 设计：市场自动展示所有人的"今日及之后"成功场次（无需挂单），
    # 任何人可向持有者发起使用请求；同意后请求方获得凭证查看权。
    # ---------------------------

    def list_all_future_slots(
        self, *, target_day: Optional[str | date] = None, viewer_key: str = ""
    ) -> List[Dict[str, Any]]:
        """市场货架：所有人的今日及之后成功场次（自动上架）。

        每条附带：场主备注、该场次的待处理请求数、viewer 是否已有 pending/accepted 请求。
        """
        sql = """
            SELECT u.sync_id, u.user_key AS owner_key, u.order_id,
                   u.target_day, u.time_no, u.service_name, u.field_name,
                   COALESCE(a.note, '') AS owner_note,
                   (SELECT COUNT(*) FROM slot_trade_request r
                     WHERE r.sync_id = u.sync_id AND r.status = 'PENDING') AS pending_requests,
                   EXISTS(SELECT 1 FROM slot_trade_request r2
                          WHERE r2.sync_id = u.sync_id AND r2.requester_key = %s
                            AND r2.status = 'PENDING') AS i_requested,
                   EXISTS(SELECT 1 FROM slot_trade_request r3
                          WHERE r3.sync_id = u.sync_id AND r3.requester_key = %s
                            AND r3.status = 'ACCEPTED') AS i_accepted
            FROM user_order_sync u
            LEFT JOIN allowed_site_user a ON a.username = u.user_key
            WHERE u.target_day >= %s
        """
        params: List[Any] = [
            str(viewer_key or "x"),
            str(viewer_key or "x"),
            date.today().isoformat(),
        ]
        if target_day:
            day_str = (
                target_day.isoformat()
                if hasattr(target_day, "isoformat")
                else str(target_day)
            )
            sql += " AND u.target_day = %s"
            params.append(day_str)
        sql += " ORDER BY u.target_day ASC, u.time_no ASC, u.user_key ASC"
        return self._fetchall(sql, tuple(params))

    def list_my_market_trades(self, user_key: str) -> Dict[str, List[Dict[str, Any]]]:
        """我的市场视角：我收到的请求（按场次聚合）+ 我发出的请求。"""
        received = self._fetchall(
            """
            SELECT r.*, u.target_day, u.time_no, u.service_name, u.field_name,
                   u.user_key AS owner_key, COALESCE(a.note, '') AS requester_note
            FROM slot_trade_request r
            JOIN user_order_sync u ON u.sync_id = r.sync_id
            LEFT JOIN allowed_site_user a ON a.username = r.requester_key
            WHERE u.user_key = %s AND r.status = 'PENDING'
            ORDER BY r.created_at DESC
            """,
            (str(user_key),),
        )
        sent = self._fetchall(
            """
            SELECT r.*, u.target_day, u.time_no, u.service_name, u.field_name,
                   u.user_key AS owner_key, COALESCE(a2.note, '') AS owner_note
            FROM slot_trade_request r
            JOIN user_order_sync u ON u.sync_id = r.sync_id
            LEFT JOIN allowed_site_user a2 ON a2.username = u.user_key
            WHERE r.requester_key = %s
            ORDER BY r.created_at DESC
            """,
            (str(user_key),),
        )
        return {"received": received, "sent": sent}

    def request_slot_use(
        self, sync_id: int, requester_key: str, message: str = ""
    ) -> Tuple[bool, str]:
        """向场次持有者发起使用请求。不能请求自己的场次。"""
        row = self._fetchone(
            "SELECT sync_id, user_key, target_day FROM user_order_sync WHERE sync_id=%s LIMIT 1",
            (int(sync_id),),
        )
        if not row:
            return False, "场次不存在"
        if str(row.get("user_key")) == str(requester_key):
            return False, "这是你自己的场次"
        if row.get("target_day") and row["target_day"] < date.today():
            return False, "该场次已过期"

        dup = self._fetchone(
            """
            SELECT request_id FROM slot_trade_request
            WHERE sync_id = %s AND requester_key = %s AND status = 'PENDING'
            LIMIT 1
            """,
            (int(sync_id), str(requester_key)),
        )
        if dup:
            return False, "你已提交过请求，等待对方处理"

        accepted = self._fetchone(
            """
            SELECT request_id FROM slot_trade_request
            WHERE sync_id = %s AND requester_key = %s AND status = 'ACCEPTED'
            LIMIT 1
            """,
            (int(sync_id), str(requester_key)),
        )
        if accepted:
            return False, "对方已同意过你的请求，直接查看凭证即可"

        self._execute(
            """
            INSERT INTO slot_trade_request (sync_id, requester_key, message, status)
            VALUES (%s, %s, %s, 'PENDING')
            """,
            (int(sync_id), str(requester_key), str(message or "")[:255]),
        )
        return True, "请求已发送，等待场主同意"

    def respond_slot_use(
        self, request_id: int, owner_key: str, accept: bool
    ) -> Tuple[bool, str]:
        """场主处理请求：同意→请求方获凭证查看权；拒绝→关闭。"""
        row = self._fetchone(
            """
            SELECT r.request_id, r.sync_id, r.requester_key, r.status AS req_status,
                   u.user_key AS owner_key
            FROM slot_trade_request r
            JOIN user_order_sync u ON u.sync_id = r.sync_id
            WHERE r.request_id = %s
            LIMIT 1
            """,
            (int(request_id),),
        )
        if not row:
            return False, "请求不存在"
        if str(row.get("owner_key")) != str(owner_key):
            return False, "只有场次持有者可以处理请求"
        if row.get("req_status") != "PENDING":
            return False, "该请求已处理"

        now = datetime.now()
        if accept:
            self._execute(
                "UPDATE slot_trade_request SET status='ACCEPTED', handled_at=%s WHERE request_id=%s",
                (now, int(request_id)),
            )
            return True, "已同意，对方现在可以查看你的订单凭证"
        self._execute(
            "UPDATE slot_trade_request SET status='REJECTED', handled_at=%s WHERE request_id=%s",
            (now, int(request_id)),
        )
        return True, "已拒绝"

    def withdraw_slot_use(self, request_id: int, requester_key: str) -> Tuple[bool, str]:
        """请求方撤回自己的 PENDING 请求。"""
        row = self._fetchone(
            "SELECT request_id, requester_key, status FROM slot_trade_request WHERE request_id=%s LIMIT 1",
            (int(request_id),),
        )
        if not row:
            return False, "请求不存在"
        if str(row.get("requester_key")) != str(requester_key):
            return False, "只能撤回自己的请求"
        if row.get("status") != "PENDING":
            return False, "该请求已处理，无法撤回"
        self._execute(
            "UPDATE slot_trade_request SET status='WITHDRAWN', handled_at=%s WHERE request_id=%s",
            (datetime.now(), int(request_id)),
        )
        return True, "已撤回"

    def user_can_view_slot_credential(self, sync_id: int, user_key: str) -> Tuple[bool, str]:
        """凭证查看权限：场主本人，或有 ACCEPTED 请求的成员。返回 (ok, sync_id_of_order)。"""
        owner = self._fetchone(
            "SELECT user_key FROM user_order_sync WHERE sync_id=%s LIMIT 1",
            (int(sync_id),),
        )
        if not owner:
            return False, ""
        if str(owner.get("user_key")) == str(user_key):
            return True, str(sync_id)
        acc = self._fetchone(
            """
            SELECT r.request_id FROM slot_trade_request r
            JOIN user_order_sync u ON u.sync_id = r.sync_id
            WHERE r.sync_id = %s AND r.requester_key = %s AND r.status = 'ACCEPTED'
            LIMIT 1
            """,
            (int(sync_id), str(user_key)),
        )
        if acc:
            return True, str(sync_id)
        return False, ""

    def list_users_with_slots_on_day(self, target_day: str | date) -> List[Dict[str, Any]]:
        """某目标日期"有场次"的成员汇总（管理员场次汇总表格用）。

        口径：该日有成功场次（user_order_sync.target_day）或有目标任务
        （booking_job.target_day，任意状态）的成员。返回按用户聚合的一行：
        场次数、任务数、场馆/时段摘要、平均提交次数。
        没有场次的成员不出现——页面只展示"当日有场次的成员"。
        """
        day_str = (
            target_day.isoformat()
            if hasattr(target_day, "isoformat")
            else str(target_day)
        )
        rows = self._fetchall(
            """
            SELECT
                base.user_key,
                COALESCE(a.note, '') AS user_note,
                COALESCE(o.booked_count, 0) AS booked_count,
                COALESCE(j.task_count, 0) AS task_count,
                o.venues,
                o.times,
                COALESCE(ast.avg_attempts, 0) AS avg_attempts
            FROM (
                SELECT user_key FROM user_order_sync WHERE target_day = %s
                UNION
                SELECT user_key FROM booking_job
                WHERE target_day = %s
                  AND status IN ('SCHEDULED', 'PREPARING', 'PREPARED', 'BOOKING', 'SUCCESS', 'FINISHED')
            ) base
            LEFT JOIN allowed_site_user a ON a.username = base.user_key
            LEFT JOIN (
                SELECT user_key,
                       COUNT(*) AS booked_count,
                       GROUP_CONCAT(DISTINCT COALESCE(NULLIF(service_name, ''), service_id) SEPARATOR '、') AS venues,
                       GROUP_CONCAT(DISTINCT time_no ORDER BY time_no SEPARATOR '、') AS times
                FROM user_order_sync
                WHERE target_day = %s
                GROUP BY user_key
            ) o ON o.user_key = base.user_key
            LEFT JOIN (
                SELECT user_key, COUNT(*) AS task_count
                FROM booking_job
                WHERE target_day = %s
                  AND status IN ('SCHEDULED', 'PREPARING', 'PREPARED', 'BOOKING', 'SUCCESS', 'FINISHED')
                GROUP BY user_key
            ) j ON j.user_key = base.user_key
            LEFT JOIN (
                SELECT user_key,
                       ROUND(AVG(
                           CASE WHEN JSON_VALID(raw_result_json)
                                THEN JSON_EXTRACT(raw_result_json, '$.attempts')
                                ELSE NULL END
                       ), 1) AS avg_attempts
                FROM user_booked_slot
                WHERE target_day = %s AND raw_result_json IS NOT NULL
                GROUP BY user_key
            ) ast ON ast.user_key = base.user_key
            ORDER BY base.user_key ASC
            """,
            (day_str, day_str, day_str, day_str, day_str),
        )
        for row in rows:
            row["booked_count"] = int(row.get("booked_count") or 0)
            row["task_count"] = int(row.get("task_count") or 0)
            row["avg_attempts"] = float(row.get("avg_attempts") or 0)
        return rows

    def list_booked_slots_for_admin(
        self,
        *,
        user_keys: Optional[Sequence[str]] = None,
        target_day: Optional[str | date] = None,
    ) -> List[Dict[str, Any]]:
        """
        管理员汇总页直接读取 user_order_sync，本地数据库查询，不触发任何网络请求。
        数据口径与“我的场次”完全一致。
        """
        sql = """
            SELECT u.*, COALESCE(a.note, '') AS user_note
            FROM user_order_sync u
            LEFT JOIN allowed_site_user a ON a.username = u.user_key
        """
        params: List[Any] = []
        conditions: List[str] = []

        cleaned_users = [str(x).strip() for x in (user_keys or []) if str(x).strip()]
        if cleaned_users:
            placeholders = ", ".join(["%s"] * len(cleaned_users))
            conditions.append(f"u.user_key IN ({placeholders})")
            params.extend(cleaned_users)

        if target_day:
            conditions.append("u.target_day = %s")
            params.append(_parse_date(target_day))

        if conditions:
            sql += " WHERE " + " AND ".join(conditions)

        sql += """
            ORDER BY
                u.user_key ASC,
                u.target_day DESC,
                COALESCE(u.order_success_at, u.order_created_at, u.created_at) DESC,
                u.sync_id DESC
        """
        return self._fetchall(sql, tuple(params))

    def is_allowed_user(self, username: str) -> bool:
        row = self._fetchone(
            "SELECT enabled FROM allowed_site_user WHERE username = %s LIMIT 1",
            (username,),
        )
        return bool(row and int(row.get("enabled") or 0) == 1)

    def list_allowed_users(self) -> List[Dict[str, Any]]:
        return self._fetchall(
            "SELECT username, enabled, note, created_at, updated_at FROM allowed_site_user ORDER BY username ASC"
        )

    def upsert_allowed_user(self, username: str, note: str = "") -> None:
        self._execute(
            """
            INSERT INTO allowed_site_user (username, enabled, note)
            VALUES (%s, 1, %s)
            ON DUPLICATE KEY UPDATE enabled = 1, note = VALUES(note)
            """,
            (username, note),
        )

    def toggle_allowed_user(self, username: str) -> None:
        self._execute(
            "UPDATE allowed_site_user SET enabled = CASE WHEN enabled = 1 THEN 0 ELSE 1 END WHERE username = %s",
            (username,),
        )

    # ---------------------------
    # admin messages
    # ---------------------------
    def create_admin_user_message(
        self,
        *,
        user_key: str,
        admin_key: str,
        title: str,
        body: str,
        body_html: str = "",
        category: str = "info",
        is_pinned: bool = False,
    ) -> int:
        self._ensure_conn()
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO admin_user_message
                    (user_key, admin_key, title, body, body_html, category, is_pinned)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    str(user_key or "").strip(),
                    str(admin_key or "").strip(),
                    str(title or "").strip(),
                    str(body or "").strip(),
                    str(body_html or "").strip(),
                    str(category or "info").strip(),
                    1 if is_pinned else 0,
                ),
            )
            message_id = int(cur.lastrowid or 0)
        self.conn.commit()
        return message_id

    def create_admin_user_messages_for_all_enabled_users(
        self,
        *,
        admin_key: str,
        title: str,
        body: str,
        body_html: str = "",
        category: str = "info",
        is_pinned: bool = False,
    ) -> int:
        users = [
            str(row.get("username") or "").strip()
            for row in self.list_allowed_users()
            if int(row.get("enabled") or 0) == 1
            and str(row.get("username") or "").strip()
        ]
        if not users:
            return 0

        params = [
            (
                user_key,
                str(admin_key or "").strip(),
                str(title or "").strip(),
                str(body or "").strip(),
                str(body_html or "").strip(),
                str(category or "info").strip(),
                1 if is_pinned else 0,
            )
            for user_key in users
        ]
        return self._executemany(
            """
            INSERT INTO admin_user_message
                (user_key, admin_key, title, body, body_html, category, is_pinned)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            params,
        )

    def list_admin_user_messages(
        self,
        *,
        user_key: str = "",
        include_inactive: bool = True,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        conditions: List[str] = []
        params: List[Any] = []
        if user_key:
            conditions.append("user_key = %s")
            params.append(str(user_key).strip())
        if not include_inactive:
            conditions.append("is_active = 1")

        sql = """
            SELECT message_id, user_key, admin_key, title, body, body_html, category,
                   is_pinned, is_active, read_at, created_at, updated_at
            FROM admin_user_message
        """
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += """
            ORDER BY is_active DESC, is_pinned DESC, created_at DESC, message_id DESC
            LIMIT %s
        """
        params.append(max(1, min(int(limit or 100), 500)))
        rows = self._fetchall(sql, tuple(params))
        for row in rows:
            row["is_pinned"] = bool(int(row.get("is_pinned") or 0))
            row["is_active"] = bool(int(row.get("is_active") or 0))
        return rows

    def list_active_admin_messages_for_user(
        self, user_key: str, *, limit: int = 5
    ) -> List[Dict[str, Any]]:
        return self.list_admin_user_messages(
            user_key=str(user_key or "").strip(),
            include_inactive=False,
            limit=limit,
        )

    def mark_admin_user_message_read(self, message_id: int, user_key: str) -> bool:
        affected = self._execute(
            """
            UPDATE admin_user_message
            SET is_active = 0,
                read_at = COALESCE(read_at, CURRENT_TIMESTAMP),
                updated_at = CURRENT_TIMESTAMP
            WHERE message_id = %s
              AND user_key = %s
              AND is_active = 1
            """,
            (int(message_id), str(user_key or "").strip()),
        )
        return int(affected or 0) == 1

    def deactivate_admin_user_message(self, message_ids: Sequence[int]) -> int:
        ids = list(dict.fromkeys(int(value) for value in message_ids if int(value) > 0))
        if not ids:
            return 0
        placeholders = ",".join("%s" for _ in ids)
        affected = self._execute(
            f"""
            UPDATE admin_user_message
            SET is_active = 0,
                updated_at = CURRENT_TIMESTAMP
            WHERE message_id IN ({placeholders})
              AND is_active = 1
            """,
            tuple(ids),
        )
        return int(affected or 0)

    # ---------------------------
    # user_feedback (用户→管理员 工单)
    # ---------------------------
    def create_user_feedback(
        self,
        *,
        user_key: str,
        title: str,
        body: str,
        category: str = "other",
    ) -> int:
        self._execute(
            """
            INSERT INTO user_feedback (user_key, title, body, category)
            VALUES (%s, %s, %s, %s)
            """,
            (
                str(user_key or "").strip(),
                str(title or "").strip(),
                str(body or "").strip(),
                str(category or "other").strip(),
            ),
        )
        row = self._fetchone(
            "SELECT feedback_id FROM user_feedback WHERE user_key = %s ORDER BY feedback_id DESC LIMIT 1",
            (str(user_key or "").strip(),),
        )
        return int((row or {}).get("feedback_id") or 0)

    def list_user_feedback(
        self,
        *,
        user_key: str = "",
        status: str = "",
        include_inactive: bool = True,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        conditions: List[str] = []
        params: List[Any] = []
        if user_key:
            conditions.append("user_key = %s")
            params.append(str(user_key).strip())
        if status:
            conditions.append("status = %s")
            params.append(str(status).strip())
        if not include_inactive:
            conditions.append("is_active = 1")

        sql = """
            SELECT feedback_id, user_key, title, body, category, status,
                   admin_reply, reply_admin, replied_at, user_replied_at,
                   is_active, created_at, updated_at
            FROM user_feedback
        """
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += """
            ORDER BY
                CASE status WHEN 'pending' THEN 0 WHEN 'replied' THEN 1 ELSE 2 END,
                created_at DESC, feedback_id DESC
            LIMIT %s
        """
        params.append(max(1, min(int(limit or 100), 500)))
        rows = self._fetchall(sql, tuple(params))
        for row in rows:
            row["is_active"] = bool(int(row.get("is_active") or 0))
        return rows

    def list_user_feedback_for_user(
        self, user_key: str, *, limit: int = 50
    ) -> List[Dict[str, Any]]:
        return self.list_user_feedback(
            user_key=str(user_key or "").strip(),
            include_inactive=True,
            limit=limit,
        )

    def get_user_feedback_by_id(
        self, feedback_id: int
    ) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT feedback_id, user_key, title, body, category, status,
                   admin_reply, reply_admin, replied_at, user_replied_at,
                   is_active, created_at, updated_at
            FROM user_feedback
            WHERE feedback_id = %s
            LIMIT 1
            """,
            (int(feedback_id),),
        )
        if row:
            row["is_active"] = bool(int(row.get("is_active") or 0))
        return row

    def reply_user_feedback(
        self,
        feedback_id: int,
        *,
        admin_key: str,
        reply: str,
    ) -> bool:
        affected = self._execute(
            """
            UPDATE user_feedback
            SET status = 'replied',
                admin_reply = %s,
                reply_admin = %s,
                replied_at = COALESCE(replied_at, CURRENT_TIMESTAMP),
                updated_at = CURRENT_TIMESTAMP
            WHERE feedback_id = %s
              AND is_active = 1
            """,
            (str(reply or "").strip(), str(admin_key or "").strip(), int(feedback_id)),
        )
        return int(affected or 0) == 1

    def close_user_feedback(self, feedback_id: int) -> bool:
        affected = self._execute(
            """
            UPDATE user_feedback
            SET status = 'closed',
                updated_at = CURRENT_TIMESTAMP
            WHERE feedback_id = %s
              AND is_active = 1
            """,
            (int(feedback_id),),
        )
        return int(affected or 0) == 1

    def reopen_user_feedback(self, feedback_id: int) -> bool:
        affected = self._execute(
            """
            UPDATE user_feedback
            SET status = 'pending',
                updated_at = CURRENT_TIMESTAMP
            WHERE feedback_id = %s
              AND is_active = 1
            """,
            (int(feedback_id),),
        )
        return int(affected or 0) == 1

    def count_unreplied_feedback(self) -> int:
        row = self._fetchone(
            "SELECT COUNT(*) AS c FROM user_feedback WHERE status IN ('pending','replied') AND is_active = 1"
        )
        return int((row or {}).get("c") or 0)

    def list_pending_feedback_for_user(
        self, user_key: str, *, limit: int = 5
    ) -> List[Dict[str, Any]]:
        """用户侧未读回复提醒：管理员已回复且用户还没确认的工单。"""
        rows = self.list_user_feedback(
            user_key=str(user_key or "").strip(),
            include_inactive=True,
            limit=limit,
        )
        return [r for r in rows if str(r.get("status") or "") == "replied"]

    # ---------------------------
    # venue / favorites / field
    # ---------------------------
    def list_venues(self, keyword: str = "") -> List[Dict[str, Any]]:
        sql = """
            SELECT v.venue_id, v.merccode, v.name, v.address, v.servicetype_id, v.status, v.remain,
                   v.advanceday, v.advancenum, v.maxpeople, v.minpeople,
                   v.coordinatedes, v.image, v.memo, v.flag, v.icon, v.firstchart, v.view_name, v.xy, v.remark,
                   v.api_updated_at,
                   COALESCE(fs.court_count, 0) AS court_count
            FROM venue v
            LEFT JOIN (
                SELECT service_id, COUNT(DISTINCT field_id) AS court_count
                FROM field_slot
                GROUP BY service_id
            ) fs ON fs.service_id = v.venue_id
        """
        params: List[Any] = []
        if keyword:
            sql += " WHERE v.name LIKE %s OR v.address LIKE %s OR v.memo LIKE %s "
            kw = f"%{keyword}%"
            params.extend([kw, kw, kw])
        sql += " ORDER BY v.updated_at DESC, v.venue_id ASC"
        return self._fetchall(sql, params)

    def get_venue(self, venue_id: int) -> Optional[Dict[str, Any]]:
        return self._fetchone(
            """
            SELECT v.*, COALESCE(fs.court_count, 0) AS court_count
            FROM venue v
            LEFT JOIN (
                SELECT service_id, COUNT(DISTINCT field_id) AS court_count
                FROM field_slot
                GROUP BY service_id
            ) fs ON fs.service_id = v.venue_id
            WHERE v.venue_id = %s
            LIMIT 1
            """,
            (venue_id,),
        )

    def list_favorite_venue_ids(self, user_key: str) -> List[int]:
        rows = self._fetchall(
            "SELECT venue_id FROM favorite_venue WHERE user_key = %s ORDER BY created_at DESC",
            (user_key,),
        )
        return [int(r["venue_id"]) for r in rows]

    def list_favorite_venues(self, user_key: str) -> List[Dict[str, Any]]:
        return self._fetchall(
            """
            SELECT v.*, COALESCE(fs.court_count, 0) AS court_count
            FROM favorite_venue f
            JOIN venue v ON v.venue_id = f.venue_id
            LEFT JOIN (
                SELECT service_id, COUNT(DISTINCT field_id) AS court_count
                FROM field_slot
                GROUP BY service_id
            ) fs ON fs.service_id = v.venue_id
            WHERE f.user_key = %s
            ORDER BY f.created_at DESC
            """,
            (user_key,),
        )

    def toggle_favorite(self, user_key: str, venue_id: int) -> bool:
        exists = self._fetchone(
            "SELECT 1 FROM favorite_venue WHERE user_key = %s AND venue_id = %s LIMIT 1",
            (user_key, venue_id),
        )
        if exists:
            self._execute(
                "DELETE FROM favorite_venue WHERE user_key = %s AND venue_id = %s",
                (user_key, venue_id),
            )
            return False
        self._execute(
            "INSERT INTO favorite_venue (user_key, venue_id) VALUES (%s, %s)",
            (user_key, venue_id),
        )
        return True

    def list_days_for_venue(self, venue_id: int) -> List[str]:
        rows = self._fetchall(
            """
            SELECT DISTINCT day
            FROM field_slot
            WHERE service_id = %s AND day IS NOT NULL
            ORDER BY day ASC
            """,
            (venue_id,),
        )
        return [
            r["day"].isoformat() if hasattr(r["day"], "isoformat") else str(r["day"])
            for r in rows
        ]

    def list_field_rows_for_venue_day(
        self, venue_id: int, day: str | date
    ) -> List[Dict[str, Any]]:
        if isinstance(day, str):
            day = _parse_date(day)
        return self._fetchall(
            """
            SELECT field_id, code_name, display_name, num, field_status, outer_stock_id,
                   service_id, stock_id, day, time_no,
                   total_count, used_count, remain, advance_num,
                   price, original_price, stock_status, in_expiry, raw_json
            FROM field_slot
            WHERE service_id = %s AND day = %s
            ORDER BY time_no ASC, CAST(COALESCE(num, 9999) AS SIGNED) ASC, field_id ASC
            """,
            (venue_id, day),
        )

    def find_field_slot(
        self, field_id: str, day: str | date, time_no: str
    ) -> Optional[Dict[str, Any]]:
        if isinstance(day, str):
            day = _parse_date(day)
        return self._fetchone(
            """
            SELECT *
            FROM field_slot
            WHERE field_id = %s AND day = %s AND time_no = %s
            LIMIT 1
            """,
            (field_id, day, time_no),
        )

    def list_active_booking_claims(
        self, venue_id: int, day: str | date
    ) -> List[Dict[str, Any]]:
        if isinstance(day, str):
            day = _parse_date(day)

        placeholders = ", ".join(["%s"] * len(ACTIVE_BOOKING_JOB_STATUSES))
        sql = f"""
            SELECT
                job_id,
                user_key,
                venue_id,
                target_day,
                time_no,
                field_id,
                display_name,
                status,
                payload_json,
                created_at
            FROM booking_job
            WHERE venue_id = %s
              AND target_day = %s
              AND status IN ({placeholders})
            ORDER BY created_at ASC, job_id ASC
        """
        params = [venue_id, day, *ACTIVE_BOOKING_JOB_STATUSES]
        rows = self._fetchall(sql, tuple(params))
        results: List[Dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row.get("payload_json") or "{}")
                raw_ids = payload.get("field_ids") or []
            except Exception:
                payload, raw_ids = {}, []
            if isinstance(raw_ids, str):
                raw_ids = [item.strip() for item in raw_ids.split(",") if item.strip()]
            elif not isinstance(raw_ids, list):
                raw_ids = []
            field_ids = [str(item).strip() for item in raw_ids if str(item).strip()]
            raw_groups = payload.get("candidate_time_groups")
            if isinstance(raw_groups, list) and raw_groups:
                global_rank_by_id = {
                    field_id: index
                    for index, field_id in enumerate(_parse_field_id_list(payload))
                }
                priority_offset = 0
                for group in raw_groups:
                    if not isinstance(group, dict):
                        continue
                    group_time = str(group.get("time_no") or "").strip()
                    group_ids = group.get("field_ids") or []
                    if isinstance(group_ids, str):
                        group_ids = [
                            value.strip()
                            for value in group_ids.split(",")
                            if value.strip()
                        ]
                    elif not isinstance(group_ids, list):
                        group_ids = []
                    group_ids = [str(value).strip() for value in group_ids if str(value).strip()]
                    if not group_time or not group_ids:
                        continue
                    for group_field_id in group_ids:
                        offset = global_rank_by_id.get(group_field_id, priority_offset)
                        expanded = dict(row)
                        expanded["time_no"] = group_time
                        expanded["field_ids"] = [group_field_id]
                        expanded["priority_offset"] = offset
                        expanded["candidate_task_id"] = str(payload.get("candidate_task_id") or "")
                        expanded["task_type"] = "candidate"
                        expanded["candidate_queue"] = False
                        results.append(expanded)
                        priority_offset += 1
                continue

            has_empty_selector = not any(
                str(row.get(key) or "").strip()
                for key in ("field_id", "display_name", "code_name")
            ) and not str(row.get("num") or "").strip()
            inferred_kind = (
                str(payload.get("task_kind") or "")
                or ("candidate" if has_empty_selector or len(field_ids) > 1 else "single")
            )
            if not field_ids and row.get("field_id"):
                field_ids = [str(row["field_id"]).strip()]
            row["field_ids"] = field_ids
            row["candidate_task_id"] = str(payload.get("candidate_task_id") or "")
            row["candidate_queue"] = bool(
                payload.get("candidate_queue")
                or (payload.get("task_kind") == "candidate" and not field_ids)
            )
            row["task_type"] = inferred_kind
            results.append(row)
        return results

    @staticmethod
    def booking_app_ready_lock_name(user_key: str) -> str:
        digest = hashlib.sha1(str(user_key or "").strip().encode("utf-8")).hexdigest()
        return f"xjtu_booking_app_ready:{digest}"

    @staticmethod
    def booking_create_lock_name(*, venue_id: int, target_day: str | date) -> str:
        # 同日配额跨时段，候选优先级跨用户。仅在查冲突和写入期间持锁。
        return f"xjtu_booking_create:{int(venue_id)}:{_parse_date(target_day).isoformat()}"

    def acquire_named_lock(self, name: str, timeout_seconds: int = 2) -> bool:
        row = self._fetchone("SELECT GET_LOCK(%s, %s) AS locked", (name, int(timeout_seconds)))
        return int((row or {}).get("locked") or 0) == 1

    def release_named_lock(self, name: str) -> None:
        try:
            self._fetchone("SELECT RELEASE_LOCK(%s) AS released", (name,))
        except Exception:
            logger.warning(f"⚠️释放数据库命名锁失败：{name}", exc_info=True)

    @staticmethod
    def _booking_selector_from_payload(payload: Dict[str, Any]) -> Dict[str, str]:
        return {
            "field_id": str(payload.get("field_id") or "").strip(),
            "display_name": str(payload.get("display_name") or "").strip(),
            "code_name": str(payload.get("code_name") or "").strip(),
            "num": "" if payload.get("num") is None else str(payload.get("num")).strip(),
            "candidate_task_id": str(payload.get("candidate_task_id") or "").strip(),
        }

    def find_active_duplicate_booking_job(
        self,
        *,
        user_key: str,
        venue_id: int,
        target_day: str | date,
        time_no: str,
        selector: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        day = _parse_date(target_day)
        duplicate_statuses = {*ACTIVE_BOOKING_JOB_STATUSES, "PREPARE_FAILED"}
        placeholders = ", ".join(["%s"] * len(duplicate_statuses))
        rows = self._fetchall(
            f"""
            SELECT *
            FROM booking_job
            WHERE user_key = %s
              AND venue_id = %s
              AND target_day = %s
              AND time_no = %s
              AND status IN ({placeholders})
            ORDER BY created_at DESC, job_id DESC
            """,
            (
                str(user_key or "").strip(),
                int(venue_id),
                day,
                str(time_no or "").strip(),
                *duplicate_statuses,
            ),
        )
        target_selector = self._booking_selector_from_payload(selector or {})
        for row in rows:
            payload = {}
            if row.get("payload_json"):
                try:
                    payload = json.loads(row["payload_json"])
                except Exception:
                    payload = {}
            if self._booking_selector_from_payload(payload) == target_selector:
                return self._normalize_booking_job_row(row)
        return None

    def count_recent_similar_jobs(
        self,
        venue_id: int,
        *,
        weekday: int,
        time_no: str,
        days: int = 21,
    ) -> int:
        row = self._fetchone(
            """
            SELECT COUNT(*) AS c
            FROM booking_job
            WHERE venue_id = %s
              AND time_no = %s
              AND WEEKDAY(target_day) = %s
              AND created_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
            """,
            (int(venue_id), str(time_no), int(weekday), int(days)),
        )
        return int((row or {}).get("c") or 0)

    def get_booking_slot_profile_stat(
        self, venue_id: int, *, weekday: int, time_no: str
    ) -> Optional[Dict[str, Any]]:
        return self._fetchone(
            """
            SELECT *
            FROM booking_slot_profile_stat
            WHERE venue_id = %s AND weekday = %s AND time_no = %s
            LIMIT 1
            """,
            (int(venue_id), int(weekday), str(time_no)),
        )

    def record_booking_slot_profile_outcome(
        self,
        *,
        venue_id: int,
        target_day: str | date,
        time_no: str,
        status: str,
        message: str,
        attempt_counters: Optional[Dict[str, Any]] = None,
        immediate: bool = False,
    ) -> None:
        target = _parse_date(target_day)
        weekday = target.weekday()
        counters = dict(attempt_counters or {})
        self._execute(
            """
            INSERT INTO booking_slot_profile_stat (
                venue_id, weekday, time_no,
                total_count, success_count, finished_count,
                occupied_count, login_expired_count, null_result_count,
                unknown_count, immediate_count,
                last_status, last_message
            ) VALUES (%s, %s, %s, 1, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                total_count = total_count + 1,
                success_count = success_count + VALUES(success_count),
                finished_count = finished_count + VALUES(finished_count),
                occupied_count = occupied_count + VALUES(occupied_count),
                login_expired_count = login_expired_count + VALUES(login_expired_count),
                null_result_count = null_result_count + VALUES(null_result_count),
                unknown_count = unknown_count + VALUES(unknown_count),
                immediate_count = immediate_count + VALUES(immediate_count),
                last_status = VALUES(last_status),
                last_message = VALUES(last_message),
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                int(venue_id),
                int(weekday),
                str(time_no),
                1 if str(status).upper() == "SUCCESS" else 0,
                1 if str(status).upper() == "FINISHED" else 0,
                int(counters.get("occupied") or 0),
                int(counters.get("login_expired") or 0),
                int(counters.get("null_result") or 0),
                int(counters.get("unknown") or 0),
                1 if immediate else 0,
                str(status or ""),
                str(message or "")[:255],
            ),
        )

    # ---------------------------
    # booking jobs
    # ---------------------------
    def create_booking_job(
        self,
        *,
        user_key: str,
        venue_id: int,
        target_day: str,
        open_day: str,
        time_no: str,
        field_id: Optional[str],
        display_name: Optional[str],
        payload: Dict[str, Any],
        prepare_run_at: str,
        booking_run_at: str,
        note: str = "",
        candidates: Optional[Sequence[Field]] = None,
    ) -> int:
        # Web 和助手传入同一批已校验的场次，兼容直接调用数据库接口的旧代码。
        payload = dict(payload)
        if candidates is None:
            rows = self.list_field_rows_for_venue_day(venue_id, target_day)
            candidates = LegacyBookingBridge(Path(__file__).parent).creation_candidates(rows, payload)
        if not candidates:
            raise ValueError("没有可保存的候选场次")
        payload["_creation_snapshot"] = {
            "captured_at": datetime.now().isoformat(timespec="seconds"),
            "candidates": [
                {"field_id": field.field_id, "stock_id": LegacyBookingBridge._field_stock_id(field),
                 "display_name": field.display_name, "code_name": field.code_name,
                 "num": field.num, "time_no": field.time_no,
                 "target_day": str(field.day), "remain": field.remain,
                 "field_status": field.status,
                 "stock_status": field.stock.status if field.stock else None}
                for field in candidates
            ],
        }
        sql = """
            INSERT INTO booking_job (
                user_key, venue_id, target_day, open_day, time_no,
                field_id, display_name, payload_json,
                prepare_run_at, booking_run_at, status, note
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'SCHEDULED', %s)
        """
        try:
            with self.conn.cursor() as cur:
                cur.execute(
                    sql,
                    (
                        user_key,
                        venue_id,
                        target_day,
                        open_day,
                        time_no,
                        field_id,
                        display_name,
                        json.dumps(payload, ensure_ascii=False),
                        prepare_run_at,
                        booking_run_at,
                        note,
                    ),
                )
                job_id = int(cur.lastrowid)
            self.conn.commit()
            return job_id
        except Exception:
            self.conn.rollback()
            raise

    def _normalize_booking_job_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(row)
        raw_status = str(out.get("status") or "").upper()
        has_prepare = out.get("last_prepare_at") is not None
        has_booking = out.get("last_booking_at") is not None

        prepare_status = "WAITING"
        booking_status = "WAITING"
        view_status = raw_status or "UNKNOWN"

        if raw_status == "SCHEDULED":
            prepare_status = "WAITING"
            booking_status = "WAITING"
            view_status = "SCHEDULED"
        elif raw_status == "PREPARING":
            prepare_status = "RUNNING"
            booking_status = "WAITING"
            view_status = "PREPARING"
        elif raw_status == "PREPARED":
            prepare_status = "DONE"
            booking_status = "WAITING"
            view_status = "PREPARED"
        elif raw_status == "PREPARE_FAILED":
            prepare_status = "FAILED"
            booking_status = "WAITING"
            view_status = "PREPARE_FAILED"
        elif raw_status == "BOOKING":
            prepare_status = "DONE" if has_prepare else "WAITING"
            booking_status = "RUNNING"
            view_status = "BOOKING"
        elif raw_status in {"AWAITING_ORDER", "ORDER_UNCONFIRMED"}:
            prepare_status = "DONE"
            booking_status = raw_status
        elif raw_status == "SUCCESS":
            prepare_status = "DONE"
            booking_status = "SUCCESS"
            view_status = "DONE"
        elif raw_status == "FINISHED":
            prepare_status = "DONE"
            booking_status = "FINISHED"
            view_status = "DONE"
        elif raw_status == "FAILED":
            prepare_status = "DONE" if has_prepare else "FAILED"
            booking_status = "FAILED"
            view_status = "FAILED"
        elif raw_status == "CANCELLED":
            prepare_status = "DONE" if has_prepare else "CANCELLED"
            booking_status = "CANCELLED" if has_booking else "WAITING"
            view_status = "CANCELLED"

        out["id"] = int(out.get("job_id") or out.get("id") or 0)
        out["status_raw"] = raw_status
        out["status"] = view_status
        out["prepare_status"] = prepare_status
        out["booking_status"] = booking_status
        out["venue_name"] = out.get("venue_name") or out.get("name") or ""
        try:
            payload = json.loads(out.get("payload_json") or "{}")
        except Exception:
            payload = {}
        out["payload"] = payload
        groups = payload.get("candidate_time_groups") if isinstance(payload, dict) else None
        out["candidate_time_groups"] = groups if isinstance(groups, list) else []
        task_kind = str(payload.get("task_kind") or "").strip() if isinstance(payload, dict) else ""
        out["task_kind"] = task_kind or ("single" if out.get("field_id") else "")
        return out

    def task_payments(self, user_key):
        # The school may return several detail lines per order. Require an exact
        # order + court match and leave ambiguous rows unclassified.
        rows = self._fetchall("""
            SELECT b.source_job_id AS job_id, o.order_status, o.price, o.detail_price,
                   o.pay_expire_at, o.synced_at
              FROM user_booked_slot b JOIN user_order_sync o
                ON o.user_key=b.user_key AND o.order_id=b.order_id AND o.service_id=CAST(b.venue_id AS CHAR)
               AND o.target_day=b.target_day AND o.time_no=b.time_no AND CAST(o.stockdetail_id AS CHAR)=b.field_id
             WHERE b.user_key=%s AND b.source_job_id IS NOT NULL
        """, (user_key,))
        payments = {}
        for row in rows:
            key = row["job_id"]
            payments[key] = row if key not in payments else None
        return payments

    def due_payment_checks(self):
        # Only the elected scheduler runs this scan. Durable attempts survive a restart.
        return self._fetchall("""
            SELECT DISTINCT b.user_key, b.source_job_id AS job_id
              FROM user_booked_slot b JOIN user_order_sync o
                ON o.user_key=b.user_key AND o.order_id=b.order_id AND o.service_id=CAST(b.venue_id AS CHAR)
               AND o.target_day=b.target_day AND o.time_no=b.time_no AND CAST(o.stockdetail_id AS CHAR)=b.field_id
              JOIN booking_job j ON j.job_id=b.source_job_id AND j.user_key=b.user_key
             WHERE o.order_status=0 AND COALESCE(o.detail_price,o.price,0)>0
               AND o.pay_expire_at BETWEEN CURRENT_TIMESTAMP - INTERVAL 1 DAY
                                       AND CURRENT_TIMESTAMP - INTERVAL 30 SECOND
               AND o.synced_at < o.pay_expire_at AND j.status='SUCCESS'
               AND NOT EXISTS (SELECT 1 FROM booking_job_log l WHERE l.job_id=j.job_id
                                AND l.stage='payment_check' AND l.created_at >= o.pay_expire_at
                                AND (l.level='INFO' OR l.created_at > CURRENT_TIMESTAMP - INTERVAL 5 MINUTE))
               AND (SELECT COUNT(*) FROM booking_job_log l WHERE l.job_id=j.job_id
                    AND l.stage='payment_check' AND l.created_at >= o.pay_expire_at) < 2
        """)

    def lane_history(self, user_key):
        rows = self._fetchall("""
            SELECT l.detail_json, CASE WHEN JSON_VALID(j.payload_json)
                     THEN JSON_UNQUOTE(JSON_EXTRACT(j.payload_json, '$.parallel_submitters')) END AS lanes
              FROM booking_job_log l JOIN booking_job j ON j.job_id=l.job_id
             WHERE j.user_key=%s AND j.open_day>=CURRENT_DATE - INTERVAL 13 DAY
               AND l.stage='booking' AND l.detail_json IS NOT NULL
               AND l.message NOT LIKE '开始抢场%%'
        """, (user_key,))
        stats = {}
        for row in rows:
            try:
                detail = json.loads(row["detail_json"])
            except (TypeError, ValueError):
                continue
            if not isinstance(detail, dict) or detail.get("immediate"):
                continue
            events = detail.get("submission_trace")
            if not isinstance(events, list):
                continue
            for event in events:
                if not isinstance(event, dict) or event.get("lane") not in (1, 2, 3):
                    continue
                response = event.get("response")
                key = (_safe_int(row.get("lanes"), 1), event["lane"])
                counts = stats.setdefault(key, dict(total=0, success=0, pending=0, early=0, retry=0))
                counts["total"] += 1
                counts["success"] += response == "SUCCESS"
                counts["pending"] += response == "AWAITING_ORDER"
                counts["early"] += response == "early"
                counts["retry"] += _safe_int(event.get("round")) > 1
        return dict(sorted(stats.items()))

    def list_booking_jobs(self, user_key: str) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT bj.*, v.name AS venue_name
            FROM booking_job bj
            LEFT JOIN venue v ON v.venue_id = bj.venue_id
            WHERE bj.user_key = %s
            ORDER BY bj.created_at DESC, bj.job_id DESC
            """,
            (user_key,),
        )
        return [self._normalize_booking_job_row(row) for row in rows]

    def get_booking_job(self, job_id: int) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT bj.*, v.name AS venue_name
            FROM booking_job bj
            LEFT JOIN venue v ON v.venue_id = bj.venue_id
            WHERE bj.job_id = %s
            LIMIT 1
            """,
            (job_id,),
        )
        return self._normalize_booking_job_row(row) if row else None

    def save_user_booked_slot_from_job(
        self, job_row: Dict[str, Any], result_payload: Dict[str, Any]
    ) -> None:
        payload = job_row.get("payload") or {}
        result_obj = (result_payload or {}).get("result") or {}
        order = result_obj.get("order") or {}
        selected_field = (result_payload or {}).get("selected_field") or {}

        venue = self.get_venue(int(job_row["venue_id"])) or {}
        venue_name = venue.get("name") or None

        sql = """
            INSERT INTO user_booked_slot (
                user_key, source_job_id, venue_id, venue_name,
                target_day, time_no, field_id, display_name,
                order_id, result_message, price,
                start_at, end_at, order_created_at, raw_result_json
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                venue_name = VALUES(venue_name),
                target_day = VALUES(target_day),
                time_no = VALUES(time_no),
                field_id = VALUES(field_id),
                display_name = VALUES(display_name),
                order_id = VALUES(order_id),
                result_message = VALUES(result_message),
                price = VALUES(price),
                start_at = VALUES(start_at),
                end_at = VALUES(end_at),
                order_created_at = VALUES(order_created_at),
                raw_result_json = VALUES(raw_result_json),
                updated_at = CURRENT_TIMESTAMP
        """

        self._execute(
            sql,
            (
                job_row["user_key"],
                job_row["job_id"],
                job_row["venue_id"],
                venue_name,
                job_row["target_day"],
                selected_field.get("time_no")
                or job_row.get("time_no")
                or payload.get("time_no"),
                selected_field.get("field_id")
                or job_row.get("field_id")
                or payload.get("field_id"),
                selected_field.get("display_name")
                or job_row.get("display_name")
                or payload.get("display_name"),
                result_obj.get("order_id"),
                result_payload.get("message"),
                order.get("price"),
                order.get("start_at"),
                order.get("end_at"),
                order.get("created_at"),
                json.dumps(result_payload, ensure_ascii=False, default=_json_default),
            ),
        )

    def list_user_booked_slots(self, user_key: str) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            """
            SELECT *
            FROM user_booked_slot
            WHERE user_key = %s
            ORDER BY target_day DESC, start_at DESC, created_at DESC, booked_id DESC
            """,
            (user_key,),
        )
        return rows

    def list_booked_slot_attempt_stats(
        self,
        *,
        user_keys: Optional[Sequence[str]] = None,
        target_day: Optional[str | date] = None,
    ) -> List[Dict[str, Any]]:
        """
        从 user_booked_slot.raw_result_json 聚合"抢场过程统计"（attempts / attempt_counters）。

        这些字段由抢场模块在成功入库时写入 raw_result_json，但从未被任何页面解析展示。
        这里用 SQL 做聚合，避免在 Python 里逐条解析长文本：
          - attempts: 该次抢场实际提交次数（result.payload.attempts）
          - time_sep: 提交时刻与开放时刻的偏差（秒，负值表示提前）
          - attempts_json: 各失败原因计数（result.payload.attempt_counters）
        按 user_key 分组汇总成功场次的次数与总提交次数，供管理员页面统计展示。
        """
        cleaned_users = [str(x).strip() for x in (user_keys or []) if str(x).strip()]
        params: List[Any] = []
        conditions: List[str] = []
        if cleaned_users:
            placeholders = ", ".join(["%s"] * len(cleaned_users))
            conditions.append(f"user_key IN ({placeholders})")
            params.extend(cleaned_users)
        if target_day:
            conditions.append("target_day = %s")
            params.append(_parse_date(target_day))

        where_sql = (
            "WHERE " + " AND ".join(conditions)
            if conditions
            else "WHERE raw_result_json IS NOT NULL AND raw_result_json != ''"
        )
        sql = f"""
            SELECT
                user_key,
                COUNT(*) AS booked_count,
                COALESCE(SUM(
                    CASE
                        WHEN JSON_VALID(raw_result_json)
                        THEN JSON_EXTRACT(raw_result_json, '$.attempts')
                        ELSE 0
                    END
                ), 0) AS total_attempts,
                COALESCE(AVG(
                    CASE
                        WHEN JSON_VALID(raw_result_json)
                        THEN JSON_EXTRACT(raw_result_json, '$.attempts')
                        ELSE NULL
                    END
                ), 0) AS avg_attempts
            FROM user_booked_slot
            {where_sql}
            GROUP BY user_key
            ORDER BY user_key ASC
        """
        rows = self._fetchall(sql, tuple(params))
        for row in rows:
            row["total_attempts"] = int(row.get("total_attempts") or 0)
            try:
                row["avg_attempts"] = round(float(row.get("avg_attempts") or 0), 1)
            except Exception:
                row["avg_attempts"] = 0.0
        return rows

    def upsert_user_order_sync_rows(
        self, user_key: str, rows: Sequence[Dict[str, Any]]
    ) -> int:
        if not rows:
            return 0

        sql = """
            INSERT INTO user_order_sync (
                user_key, order_id, order_detail_item_id, order_status, order_status_text,
                merchant_name, service_id, service_name, target_day, time_no, field_name,
                order_created_at, order_success_at, pay_expire_at, price, detail_price,
                user_name, user_sno, stock_id, stockdetail_id, raw_order_json, raw_detail_json
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                order_status = VALUES(order_status),
                order_status_text = VALUES(order_status_text),
                merchant_name = VALUES(merchant_name),
                service_id = VALUES(service_id),
                service_name = VALUES(service_name),
                target_day = VALUES(target_day),
                time_no = VALUES(time_no),
                field_name = VALUES(field_name),
                order_created_at = VALUES(order_created_at),
                order_success_at = VALUES(order_success_at),
                pay_expire_at = VALUES(pay_expire_at),
                price = VALUES(price),
                detail_price = VALUES(detail_price),
                user_name = VALUES(user_name),
                user_sno = VALUES(user_sno),
                stock_id = VALUES(stock_id),
                stockdetail_id = VALUES(stockdetail_id),
                raw_order_json = VALUES(raw_order_json),
                raw_detail_json = VALUES(raw_detail_json),
                synced_at = CURRENT_TIMESTAMP
        """

        params_list = []
        for row in rows:
            params_list.append(
                (
                    user_key,
                    row.get("order_id"),
                    row.get("order_detail_item_id"),
                    row.get("order_status"),
                    row.get("order_status_text"),
                    row.get("merchant_name"),
                    row.get("service_id"),
                    row.get("service_name"),
                    row.get("target_day"),
                    row.get("time_no"),
                    row.get("field_name"),
                    row.get("order_created_at"),
                    row.get("order_success_at"),
                    row.get("pay_expire_at"),
                    row.get("price"),
                    row.get("detail_price"),
                    row.get("user_name"),
                    row.get("user_sno"),
                    row.get("stock_id"),
                    row.get("stockdetail_id"),
                    row.get("raw_order_json"),
                    row.get("raw_detail_json"),
                )
            )

        max_attempts = 4
        for attempt in range(1, max_attempts + 1):
            try:
                return self._executemany(sql, params_list)
            except pymysql.err.OperationalError as exc:
                errno = exc.args[0] if exc.args else None
                if errno not in (1205, 1213) or attempt >= max_attempts:
                    raise
                delay = 0.15 * attempt + random.uniform(0.0, 0.08)
                logger.warning(
                    "订单同步入库遇到MySQL锁冲突，准备重试：user=%s, rows=%s, attempt=%s/%s, errno=%s, delay=%.3fs",
                    user_key,
                    len(params_list),
                    attempt,
                    max_attempts,
                    errno,
                    delay,
                )
                pytime.sleep(delay)

        return 0

    def list_user_order_sync_rows(self, user_key: str) -> List[Dict[str, Any]]:
        return self._fetchall(
            """
            SELECT *
            FROM user_order_sync
            WHERE user_key = %s
            ORDER BY target_day DESC, order_created_at DESC, sync_id DESC
            """,
            (user_key,),
        )

    def get_user_order_sync_row(
        self, sync_id: int, user_key: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        if user_key:
            return self._fetchone(
                """
                SELECT *
                FROM user_order_sync
                WHERE sync_id = %s AND user_key = %s
                LIMIT 1
                """,
                (sync_id, user_key),
            )
        return self._fetchone(
            """
            SELECT *
            FROM user_order_sync
            WHERE sync_id = %s
            LIMIT 1
            """,
            (sync_id,),
        )

    def list_pending_jobs_for_reschedule(self) -> List[Dict[str, Any]]:
        rows = self._fetchall("""
            SELECT * FROM booking_job
            WHERE status IN ('SCHEDULED', 'PREPARED', 'PREPARING', 'PREPARE_FAILED', 'BOOKING')
            ORDER BY booking_run_at ASC, job_id ASC
            """)
        for row in rows:
            if row.get("payload_json"):
                try:
                    row["payload"] = json.loads(row["payload_json"])
                except Exception:
                    row["payload"] = {}
        return rows

    def reconcile_booked_slots_with_jobs(
        self, user_key: str, *, window_days: int = 3
    ) -> List[Dict[str, Any]]:
        """用实际提交记录和订单明细作一对一核对；证据不足的任务留待确认。"""
        since = (date.today() - timedelta(days=max(0, int(window_days)))).isoformat()
        jobs = self._fetchall(
            """SELECT j.job_id, j.venue_id, j.target_day, j.time_no, j.status, j.payload_json, j.last_booking_at,
                      CASE WHEN j.status <> 'AWAITING_ORDER' THEN
                        (SELECT l.detail_json FROM booking_job_log l
                         WHERE l.job_id=j.job_id AND l.stage='booking' AND l.detail_json IS NOT NULL
                         ORDER BY l.log_id DESC LIMIT 1)
                      END AS last_receipt
               FROM booking_job j WHERE j.user_key=%s AND j.target_day >= %s
               AND j.status IN ('AWAITING_ORDER', 'ORDER_UNCONFIRMED', 'FAILED', 'FINISHED')""", (user_key, since),
        )
        attempts = {}
        for job in jobs:
            try:
                payload = json.loads(job["payload_json"])
                field = payload.get("_submitted_field") or {}
                # Earlier releases saved the selected field only in the final booking log.
                if not field and job["status"] != "AWAITING_ORDER":
                    final = json.loads(job.get("last_receipt") or "{}")
                    if not final.get("attempts"):
                        continue
                    field = final.get("selected_field") or {}
                finished_at = _parse_dt(job["last_booking_at"])
                submitted_at = _parse_dt(field.get("submitted_at"))
                if not finished_at or not all(field.get(k) for k in ("stock_id", "field_id", "time_no")):
                    continue
                key = (str(job["venue_id"]), str(job["target_day"]), field["time_no"],
                       str(field["stock_id"]), str(field["field_id"]))
                # Old logs lack the request timestamp; admit only orders close to completion.
                earliest = (submitted_at or (finished_at - timedelta(seconds=30))) - timedelta(seconds=5)
                attempts.setdefault(key, []).append((job, earliest, finished_at + timedelta(seconds=10)))
            except (TypeError, ValueError, AttributeError):
                continue
        if not attempts:
            return []
        orders = self._fetchall(
            """SELECT u.* FROM user_order_sync u WHERE u.user_key=%s AND u.target_day >= %s
               AND (u.order_status IN (1, 3) OR (u.order_status=0 AND
                    (u.pay_expire_at IS NULL OR u.pay_expire_at > CURRENT_TIMESTAMP)))
               AND NOT EXISTS (SELECT 1 FROM user_booked_slot b WHERE b.order_id=u.order_id)""",
            (user_key, since),
        )
        by_job = {}
        by_order = {}
        for order in orders:
            key = (str(order["service_id"]), str(order["target_day"]), order["time_no"],
                   str(order["stock_id"]), str(order["stockdetail_id"]))
            created = _parse_dt(order["order_created_at"])
            for job, earliest, latest in attempts.get(key, []):
                if created and earliest <= created <= latest:
                    by_job.setdefault(job["job_id"], []).append((job, order))
                    by_order.setdefault(order["order_id"], []).append(job["job_id"])

        fixed = []
        for matches in by_job.values():
            job, order = matches[0]
            if len(matches) != 1 or len(by_order[order["order_id"]]) != 1:
                continue
            message = f"本人订单已确认（订单 {order['order_id']}，时段 {order['time_no']}）"
            # Both unique keys on user_booked_slot participate, including during concurrent syncs.
            self._ensure_conn()
            self.conn.begin()
            try:
                with self.conn.cursor() as cur:
                    cur.execute("UPDATE booking_job SET status='SUCCESS', last_message=%s, updated_at=CURRENT_TIMESTAMP "
                                "WHERE job_id=%s AND status=%s", (message, job["job_id"], job["status"]))
                    if not cur.rowcount:
                        self.conn.rollback()
                        continue
                    cur.execute("""INSERT INTO user_booked_slot (source_job_id,order_id,user_key,venue_id,
                                target_day,time_no,field_id,display_name,result_message,order_created_at,venue_name)
                                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                                (job["job_id"], order["order_id"], user_key, job["venue_id"], job["target_day"],
                                 order["time_no"], order["stockdetail_id"], order["field_name"], message,
                                 order["order_created_at"], order["service_name"]))
                    # Historical runs recorded their primary slot; pending runs record the submitted slot.
                    profile_time = order["time_no"] if job["status"] in {"AWAITING_ORDER", "ORDER_UNCONFIRMED"} else job["time_no"]
                    cur.execute("""UPDATE booking_slot_profile_stat SET success_count=success_count+1,
                                finished_count=CASE WHEN finished_count>0 THEN finished_count-%s ELSE 0 END
                                WHERE venue_id=%s AND weekday=%s AND time_no=%s""",
                                (int(job["status"] == "FINISHED"), job["venue_id"],
                                 _target_weekday(job["target_day"]), profile_time))
                self.conn.commit()
            except pymysql.err.IntegrityError as exc:
                self.conn.rollback()
                if exc.args[0] == 1062:  # another sync already attributed this order or job
                    continue
                raise
            except Exception:
                self.conn.rollback()
                raise
            fixed.append({"job_id": job["job_id"], "order_id": order["order_id"], "time_no": order["time_no"],
                          "service_name": order["service_name"], "target_day": str(job["target_day"])})
            try:
                self.add_job_log(job["job_id"], "order_sync", "INFO", message)
            except Exception:
                logger.exception("订单已确认，任务日志写入失败 job_id=%s", job["job_id"])
        return fixed

    def update_booking_job_status(
        self, job_id: int, status: str, message: str = ""
    ) -> bool:
        guard = ""
        if status == "PREPARE_FAILED":
            guard = " AND status = 'PREPARING'"
        elif status == "CANCELLED":
            guard = " AND status IN ('SCHEDULED', 'PREPARING', 'PREPARED', 'PREPARE_FAILED')"
        return bool(self._execute(
            "UPDATE booking_job SET status = %s, last_message = %s, updated_at = CURRENT_TIMESTAMP "
            "WHERE job_id = %s" + guard, (status, message, job_id),
        ))

    def mark_prepare_run(self, job_id: int, message: str = "") -> None:
        self._execute(
            """
            UPDATE booking_job
            SET status = 'PREPARED', last_message = %s, last_prepare_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
            WHERE job_id = %s AND status = 'PREPARING'
            """,
            (message, job_id),
        )

    def mark_booking_run(self, job_id: int, status: str, message: str = "") -> None:
        self._execute(
            """
            UPDATE booking_job
            SET status = %s, last_message = %s, last_booking_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
            WHERE job_id = %s AND status = 'BOOKING'
            """,
            (status, message, job_id),
        )

    def heartbeat_booking_job(self, job_id: int, message: str = "") -> None:
        """热抢阶段心跳：只刷新 updated_at，不改变 status，防止主调度器把
        仍在正常抢场（长时间重试/换候选/重登）的任务误判为卡死而标记 FAILED。
        仅在 status 仍为 BOOKING 时生效，避免把已结束任务重新“救活”。"""
        self._execute(
            """
            UPDATE booking_job
            SET updated_at = CURRENT_TIMESTAMP,
                last_message = IF(%s = '', last_message, %s)
            WHERE job_id = %s AND status = 'BOOKING'
            """,
            (message, message, job_id),
        )

    def count_venues(self) -> int:
        row = self._fetchone("SELECT COUNT(*) AS c FROM venue")
        return int((row or {}).get("c") or 0)

    def add_job_log(
        self,
        job_id: int,
        stage: str,
        level: str,
        message: str,
        detail_json: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._execute(
            """
            INSERT INTO booking_job_log (job_id, stage, level, message, detail_json)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                job_id,
                stage,
                level,
                message,
                (
                    json.dumps(detail_json, ensure_ascii=False, default=str)
                    if detail_json is not None
                    else None
                ),
            ),
        )

    def list_job_logs(self, job_id: int) -> List[Dict[str, Any]]:
        rows = self._fetchall(
            "SELECT * FROM booking_job_log WHERE job_id = %s ORDER BY log_id DESC",
            (job_id,),
        )
        for row in rows:
            if row.get("detail_json"):
                try:
                    row["detail"] = json.loads(row["detail_json"])
                except Exception:
                    row["detail"] = None
        return rows

    def delete_booking_job(
        self, job_id: int, delete_logs: bool = True, *, archive: bool = True,
        deleted_by: str | None = None,
    ) -> bool:
        return self._move_booking_job(job_id, archive=archive, remove=True,
                                      delete_logs=delete_logs, deleted_by=deleted_by)

    def archive_booking_job(
        self, job_id: int, *, deleted_by: str | None = None
    ) -> bool:
        return self._move_booking_job(job_id, archive=True, remove=False,
                                      delete_logs=False, deleted_by=deleted_by)

    def _move_booking_job(self, job_id, *, archive, remove, delete_logs, deleted_by):
        # 领取执行与归档争用同一行。锁定后再判断，避免删除正在提交或核单的任务。
        self._ensure_conn()
        self.conn.begin()
        try:
            with self.conn.cursor() as cur:
                cur.execute("SELECT status FROM booking_job WHERE job_id=%s FOR UPDATE", (job_id,))
                row = cur.fetchone()
                if not row or row["status"] in {"BOOKING", "AWAITING_ORDER"}:
                    self.conn.rollback()
                    return False
                if archive:
                    cur.execute("SELECT 1 FROM booking_job_archive WHERE job_id=%s", (job_id,))
                    if cur.fetchone():
                        # 历史归档可能早于当前状态，不能据此删除现有任务或新日志。
                        self.conn.rollback()
                        return not remove
                    cur.execute(
                        """
                        INSERT INTO booking_job_archive (
                            job_id, user_key, venue_id, target_day, open_day, time_no,
                            field_id, display_name, payload_json, prepare_run_at, booking_run_at,
                            status, last_message, note, last_prepare_at, last_booking_at,
                            created_at, updated_at, deleted_by, archived_at
                        )
                        SELECT job_id, user_key, venue_id, target_day, open_day, time_no,
                               field_id, display_name, payload_json, prepare_run_at, booking_run_at,
                               status, last_message, note, last_prepare_at, last_booking_at,
                               created_at, updated_at, %s, CURRENT_TIMESTAMP
                        FROM booking_job WHERE job_id=%s
                        """, (deleted_by, job_id),
                    )
                    cur.execute(
                        """
                        INSERT INTO booking_job_log_archive
                            (job_id, stage, level, message, detail_json, created_at, archived_at)
                        SELECT job_id, stage, level, message, detail_json, created_at, CURRENT_TIMESTAMP
                        FROM booking_job_log WHERE job_id=%s
                        """, (job_id,),
                    )
                if remove:
                    if delete_logs:
                        cur.execute("DELETE FROM booking_job_log WHERE job_id=%s", (job_id,))
                    cur.execute("DELETE FROM booking_job WHERE job_id=%s", (job_id,))
            self.conn.commit()
            return True
        except Exception:
            self.conn.rollback()
            raise

    def list_archived_booking_jobs(
        self,
        *,
        user_key: str | None = None,
        status: str | None = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        """查询归档任务（供分析/管理后台展示）。"""
        sql = "SELECT * FROM booking_job_archive"
        conds: List[str] = []
        params: List[Any] = []
        if user_key:
            conds.append("user_key = %s")
            params.append(user_key)
        if status:
            conds.append("status = %s")
            params.append(status)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY archived_at DESC, job_id DESC LIMIT %s"
        params.append(int(limit))
        rows = self._fetchall(sql, tuple(params))
        out = []
        for r in rows or []:
            normalized = self._normalize_booking_job_row(r)
            out.append(normalized)
        return out

    def get_archived_booking_job_logs(self, job_id: int) -> List[Dict[str, Any]]:
        return self._fetchall(
            """
            SELECT * FROM booking_job_log_archive WHERE job_id = %s
            ORDER BY log_id ASC
            """,
            (job_id,),
        )

    @staticmethod
    def _is_admin_created_booking_row(row: Dict[str, Any]) -> bool:
        payload: Dict[str, Any] = {}
        payload_raw = row.get("payload_json") or row.get("payload")
        if isinstance(payload_raw, dict):
            payload = payload_raw
        elif isinstance(payload_raw, str) and payload_raw.strip():
            try:
                loaded = json.loads(payload_raw)
                if isinstance(loaded, dict):
                    payload = loaded
            except Exception:
                payload = {}

        if str(payload.get("created_by_admin") or "").strip():
            return True
        if payload.get("admin_created") is True:
            return True

        note = str(row.get("note") or "").strip()
        if note.startswith("AI批量任务") or note.startswith("管理员"):
            return True
        return False

    def delete_expired_booking_jobs(
        self,
        *,
        user_key: str,
        before_day: date,
        exclude_admin_created: bool = True,
    ) -> Dict[str, Any]:
        rows = self._fetchall(
            """
            SELECT job_id, user_key, target_day, status, note, payload_json
            FROM booking_job
            WHERE user_key = %s
              AND target_day < %s
            ORDER BY target_day ASC, job_id ASC
            """,
            (user_key, before_day),
        )
        delete_ids: List[int] = []
        skipped_admin_ids: List[int] = []
        for row in rows:
            job_id = int(row.get("job_id") or 0)
            if not job_id:
                continue
            if exclude_admin_created and self._is_admin_created_booking_row(row):
                skipped_admin_ids.append(job_id)
                continue
            delete_ids.append(job_id)

        if not delete_ids:
            return {
                "deleted": 0,
                "deleted_ids": [],
                "skipped_admin": len(skipped_admin_ids),
                "skipped_admin_ids": skipped_admin_ids,
            }

        # 每条任务独立提交，归档失败或状态改变时原记录保留。
        archived_ids = []
        for job_id in delete_ids:
            try:
                if self.delete_booking_job(job_id, deleted_by=user_key):
                    archived_ids.append(job_id)
            except Exception:
                logger.exception(f"归档过期任务失败 job_id={job_id}")

        return {
            "deleted": len(archived_ids),
            "archived": len(archived_ids),
            "deleted_ids": archived_ids,
            "retained": len(delete_ids) - len(archived_ids),
            "skipped_admin": len(skipped_admin_ids),
            "skipped_admin_ids": skipped_admin_ids,
        }

    def save_pending_mfa_login(
        self,
        challenge_id: str,
        purpose: str,
        username: str,
        password: str,
        device_id: str,
        mfa_state: str,
        gid: str,
        phone: str | None,
        next_url: str | None,
        expire_at: datetime,
        session_state: Dict[str, Any] | None = None,
        browser_nonce: Optional[str] = None,
    ) -> None:
        session_state_json = (
            json.dumps(session_state, ensure_ascii=False, default=_json_default)
            if session_state is not None
            else None
        )
        self._execute(
            """
            INSERT INTO pending_mfa_login (
                challenge_id, purpose, username, password,
                device_id, mfa_state, gid, phone, next_url, expire_at,
                session_state, browser_nonce, status, last_message, phone_code, code_source,
                raw_sms_json, resolved_at, code_received_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'PENDING', NULL, NULL, NULL, NULL, NULL, NULL)
            ON DUPLICATE KEY UPDATE
                purpose = VALUES(purpose),
                username = VALUES(username),
                password = VALUES(password),
                device_id = VALUES(device_id),
                mfa_state = VALUES(mfa_state),
                gid = VALUES(gid),
                phone = VALUES(phone),
                next_url = VALUES(next_url),
                expire_at = VALUES(expire_at),
                session_state = VALUES(session_state),
                browser_nonce = VALUES(browser_nonce),
                status = 'PENDING',
                last_message = NULL,
                phone_code = NULL,
                code_source = NULL,
                raw_sms_json = NULL,
                resolved_at = NULL,
                code_received_at = NULL
            """,
            (
                challenge_id,
                purpose,
                username,
                password,
                device_id,
                mfa_state,
                gid,
                phone,
                next_url,
                expire_at,
                session_state_json,
                browser_nonce,
            ),
        )

    def get_pending_mfa_login(self, challenge_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT
                challenge_id, purpose, username, password,
                device_id, mfa_state, gid, phone, next_url, expire_at,
                session_state, browser_nonce, status, last_message, phone_code, code_source,
                raw_sms_json, resolved_at, code_received_at, created_at, updated_at
            FROM pending_mfa_login
            WHERE challenge_id = %s
            LIMIT 1
            """,
            (challenge_id,),
        )
        if not row:
            return None

        expire_at = row.get("expire_at")
        if expire_at and isinstance(expire_at, datetime) and expire_at < datetime.now():
            self.delete_pending_mfa_login(challenge_id)
            return None

        session_state_raw = row.get("session_state")
        if isinstance(session_state_raw, str) and session_state_raw.strip():
            try:
                row["session_state"] = json.loads(session_state_raw)
            except Exception:
                row["session_state"] = None
        elif session_state_raw in (None, ""):
            row["session_state"] = None

        raw_sms_json = row.get("raw_sms_json")
        if isinstance(raw_sms_json, str) and raw_sms_json.strip():
            try:
                row["raw_sms_json"] = json.loads(raw_sms_json)
            except Exception:
                pass

        row["status"] = str(row.get("status") or "PENDING").upper()
        return row


    def list_pending_mfa_logins(
        self,
        *,
        username: Optional[str] = None,
        include_resolved: bool = False,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        sql = """
            SELECT
                challenge_id, purpose, username, password,
                device_id, mfa_state, gid, phone, next_url, expire_at,
                session_state, status, last_message, phone_code, code_source,
                raw_sms_json, resolved_at, code_received_at, created_at, updated_at
            FROM pending_mfa_login
            WHERE expire_at >= %s
        """
        params: List[Any] = [datetime.now()]
        if username:
            sql += " AND username = %s"
            params.append(username)
        if not include_resolved:
            sql += " AND COALESCE(status, 'PENDING') NOT IN ('SUCCESS', 'CANCELLED')"
        sql += " ORDER BY created_at DESC LIMIT %s"
        params.append(int(limit))
        rows = self._fetchall(sql, tuple(params))
        normalized: List[Dict[str, Any]] = []
        for row in rows:
            challenge_id = str(row.get("challenge_id") or "")
            item = self.get_pending_mfa_login(challenge_id)
            if item:
                normalized.append(item)
        return normalized

    def count_pending_mfa_logins(self, username: Optional[str] = None) -> int:
        sql = """
            SELECT COUNT(*) AS c
            FROM pending_mfa_login
            WHERE expire_at >= %s
              AND COALESCE(status, 'PENDING') NOT IN ('SUCCESS', 'CANCELLED')
        """
        params: List[Any] = [datetime.now()]
        if username:
            sql += " AND username = %s"
            params.append(username)
        row = self._fetchone(sql, tuple(params))
        return int((row or {}).get("c") or 0)

    def claim_pending_mfa_login(
        self,
        challenge_id: str,
        *,
        phone_code: str,
        code_source: str,
        raw_sms_json: Any = None,
    ) -> bool:
        raw_sms_json_text = (
            json.dumps(raw_sms_json, ensure_ascii=False, default=_json_default)
            if raw_sms_json is not None
            else None
        )
        affected = self._execute(
            """
            UPDATE pending_mfa_login
            SET status = 'PROCESSING',
                phone_code = %s,
                code_source = %s,
                raw_sms_json = COALESCE(%s, raw_sms_json),
                code_received_at = COALESCE(code_received_at, CURRENT_TIMESTAMP),
                last_message = '验证码已收到，正在自动处理',
                updated_at = CURRENT_TIMESTAMP
            WHERE challenge_id = %s
              AND expire_at >= %s
              AND COALESCE(status, 'PENDING') IN ('PENDING', 'FAILED')
            """,
            (
                str(phone_code or "").strip(),
                str(code_source or "manual")[:32],
                raw_sms_json_text,
                challenge_id,
                datetime.now(),
            ),
        )
        return int(affected or 0) == 1

    def set_pending_mfa_login_status(
        self,
        challenge_id: str,
        *,
        status: str,
        last_message: str = "",
        phone_code: Optional[str] = None,
        code_source: Optional[str] = None,
        raw_sms_json: Any = None,
    ) -> int:
        raw_sms_json_text = (
            json.dumps(raw_sms_json, ensure_ascii=False, default=_json_default)
            if raw_sms_json is not None
            else None
        )
        resolved_at_sql = "CURRENT_TIMESTAMP" if str(status or "").upper() == "SUCCESS" else "NULL"
        sql = f"""
            UPDATE pending_mfa_login
            SET status = %s,
                last_message = %s,
                phone_code = COALESCE(%s, phone_code),
                code_source = COALESCE(%s, code_source),
                raw_sms_json = COALESCE(%s, raw_sms_json),
                resolved_at = {resolved_at_sql},
                updated_at = CURRENT_TIMESTAMP
            WHERE challenge_id = %s
        """
        return self._execute(
            sql,
            (
                str(status or "PENDING").upper(),
                str(last_message or "")[:255],
                phone_code,
                code_source,
                raw_sms_json_text,
                challenge_id,
            ),
        )

    def delete_pending_mfa_login(self, challenge_id: str) -> int:
        return self._execute(
            "DELETE FROM pending_mfa_login WHERE challenge_id = %s",
            (challenge_id,),
        )

    def cleanup_expired_pending_mfa_logins(self) -> int:
        return self._execute(
            "DELETE FROM pending_mfa_login WHERE expire_at < %s",
            (datetime.now(),),
        )


# ---------------------------------------------------------------------------
# 数据准备/建表
# ---------------------------------------------------------------------------


def ensure_app_tables(config: Dict[str, Any]) -> None:
    db = Database(config)
    try:
        table_sqls = [
            """
            CREATE TABLE IF NOT EXISTS slot_trade_request (
                request_id   BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                sync_id      BIGINT UNSIGNED NOT NULL COMMENT '目标场次 user_order_sync.sync_id',
                requester_key VARCHAR(128) NOT NULL,
                message      VARCHAR(255) NULL,
                status       VARCHAR(32) NOT NULL DEFAULT 'PENDING' COMMENT 'PENDING/ACCEPTED/REJECTED/WITHDRAWN',
                handled_at   DATETIME NULL,
                created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (request_id),
                KEY idx_sync (sync_id),
                KEY idx_requester (requester_key),
                KEY idx_status (status)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS user_cred (
                username      VARCHAR(128) NOT NULL,
                password      VARCHAR(255) NOT NULL,
                device_id     VARCHAR(128) NULL,
                id_token      TEXT NULL,
                refresh_token TEXT NULL,
                created_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (username)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS user_session (
                user_key    VARCHAR(128) NOT NULL,
                state_json  LONGTEXT NOT NULL,
                created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (user_key)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS allowed_site_user (
                username    VARCHAR(128) NOT NULL,
                enabled     TINYINT NOT NULL DEFAULT 1,
                note        VARCHAR(255) NULL,
                created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (username)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS admin_user_message (
                message_id  BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                user_key    VARCHAR(128) NOT NULL,
                admin_key   VARCHAR(128) NOT NULL,
                title       VARCHAR(120) NOT NULL DEFAULT '',
                body        TEXT NOT NULL,
                body_html   MEDIUMTEXT NULL,
                category    VARCHAR(32) NOT NULL DEFAULT 'info',
                is_pinned   TINYINT NOT NULL DEFAULT 0,
                is_active   TINYINT NOT NULL DEFAULT 1,
                read_at     DATETIME NULL,
                created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (message_id),
                KEY idx_admin_msg_user (user_key, is_active, created_at),
                KEY idx_admin_msg_admin (admin_key, created_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS user_feedback (
                feedback_id  BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                user_key     VARCHAR(128) NOT NULL,
                title        VARCHAR(120) NOT NULL DEFAULT '',
                body         TEXT NOT NULL,
                category     VARCHAR(32) NOT NULL DEFAULT 'other',
                status       VARCHAR(16) NOT NULL DEFAULT 'pending',
                admin_reply  TEXT NULL,
                reply_admin  VARCHAR(128) NULL,
                replied_at   DATETIME NULL,
                user_replied_at DATETIME NULL,
                is_active    TINYINT NOT NULL DEFAULT 1,
                created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (feedback_id),
                KEY idx_feedback_user (user_key, is_active, created_at),
                KEY idx_feedback_status (status, created_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS favorite_venue (
                user_key    VARCHAR(128) NOT NULL,
                venue_id    BIGINT UNSIGNED NOT NULL,
                created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_key, venue_id),
                KEY idx_fav_user (user_key),
                KEY idx_fav_venue (venue_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS booking_job (
                job_id            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                user_key          VARCHAR(128) NOT NULL,
                venue_id          BIGINT UNSIGNED NOT NULL,
                target_day        DATE NOT NULL,
                open_day          DATE NOT NULL,
                time_no           VARCHAR(64) NOT NULL,
                field_id          VARCHAR(64) NULL,
                display_name      VARCHAR(128) NULL,
                payload_json      LONGTEXT NOT NULL,
                prepare_run_at    DATETIME NOT NULL,
                booking_run_at    DATETIME NOT NULL,
                status            VARCHAR(32) NOT NULL DEFAULT 'SCHEDULED',
                last_message      VARCHAR(255) NULL,
                note              VARCHAR(255) NULL,
                last_prepare_at   DATETIME NULL,
                last_booking_at   DATETIME NULL,
                created_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (job_id),
                KEY idx_job_user (user_key),
                KEY idx_job_status (status),
                KEY idx_job_prepare (prepare_run_at),
                KEY idx_job_booking (booking_run_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS booking_job_log (
                log_id        BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                job_id        BIGINT UNSIGNED NOT NULL,
                stage         VARCHAR(32) NOT NULL,
                level         VARCHAR(16) NOT NULL DEFAULT 'INFO',
                message       VARCHAR(255) NOT NULL,
                detail_json   LONGTEXT NULL,
                created_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (log_id),
                KEY idx_log_job (job_id),
                KEY idx_log_stage (stage)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            # 任务归档表：用户删除任务时不是物理删除，而是归档到这里，保留完整数据供分析。
            # 结构与原表一致，额外加 archived_at 记录归档时间。
            """
            CREATE TABLE IF NOT EXISTS booking_job_archive (
                job_id            BIGINT UNSIGNED NOT NULL,
                user_key          VARCHAR(128) NOT NULL,
                venue_id          BIGINT UNSIGNED NOT NULL,
                target_day        DATE NOT NULL,
                open_day          DATE NOT NULL,
                time_no           VARCHAR(64) NOT NULL,
                field_id          VARCHAR(64) NULL,
                display_name      VARCHAR(128) NULL,
                payload_json      LONGTEXT NOT NULL,
                prepare_run_at    DATETIME NOT NULL,
                booking_run_at    DATETIME NOT NULL,
                status            VARCHAR(32) NOT NULL,
                last_message      VARCHAR(255) NULL,
                note              VARCHAR(255) NULL,
                last_prepare_at   DATETIME NULL,
                last_booking_at   DATETIME NULL,
                created_at        TIMESTAMP NULL,
                updated_at        TIMESTAMP NULL,
                deleted_by        VARCHAR(128) NULL,
                archived_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (job_id),
                KEY idx_arch_user (user_key),
                KEY idx_arch_status (status),
                KEY idx_arch_archived (archived_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS booking_job_log_archive (
                log_id        BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                job_id        BIGINT UNSIGNED NOT NULL,
                stage         VARCHAR(32) NOT NULL,
                level         VARCHAR(16) NOT NULL DEFAULT 'INFO',
                message       VARCHAR(255) NOT NULL,
                detail_json   LONGTEXT NULL,
                created_at    TIMESTAMP NULL,
                archived_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (log_id),
                KEY idx_archlog_job (job_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS booking_slot_profile_stat (
                venue_id            BIGINT UNSIGNED NOT NULL,
                weekday             TINYINT NOT NULL,
                time_no             VARCHAR(64) NOT NULL,
                total_count         INT NOT NULL DEFAULT 0,
                success_count       INT NOT NULL DEFAULT 0,
                finished_count      INT NOT NULL DEFAULT 0,
                occupied_count      INT NOT NULL DEFAULT 0,
                login_expired_count INT NOT NULL DEFAULT 0,
                null_result_count   INT NOT NULL DEFAULT 0,
                unknown_count       INT NOT NULL DEFAULT 0,
                immediate_count     INT NOT NULL DEFAULT 0,
                last_status         VARCHAR(32) NULL,
                last_message        VARCHAR(255) NULL,
                updated_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (venue_id, weekday, time_no),
                KEY idx_slot_profile_updated (updated_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS user_booked_slot (
                booked_id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                user_key          VARCHAR(128) NOT NULL,
                source_job_id     BIGINT UNSIGNED NULL,
                venue_id          BIGINT UNSIGNED NOT NULL,
                venue_name        VARCHAR(255) NULL,
                target_day        DATE NOT NULL,
                time_no           VARCHAR(64) NOT NULL,
                field_id          VARCHAR(64) NULL,
                display_name      VARCHAR(128) NULL,
    
                order_id          VARCHAR(128) NULL,
                result_message    VARCHAR(255) NULL,
                price             DECIMAL(10,2) NULL,
    
                start_at          DATETIME NULL,
                end_at            DATETIME NULL,
                order_created_at  DATETIME NULL,
    
                raw_result_json   LONGTEXT NULL,
    
                created_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    
                PRIMARY KEY (booked_id),
                UNIQUE KEY uk_booked_job (source_job_id),
                UNIQUE KEY uk_booked_order (order_id),
                KEY idx_booked_user (user_key),
                KEY idx_booked_day (target_day),
                KEY idx_booked_venue (venue_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS user_order_sync (
                sync_id               BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                user_key              VARCHAR(128) NOT NULL,
                order_id              VARCHAR(128) NOT NULL,
                order_detail_item_id  VARCHAR(128) NOT NULL,
                order_status          INT NULL,
                order_status_text     VARCHAR(64) NULL,
                merchant_name         VARCHAR(255) NULL,
                service_id            VARCHAR(64) NULL,
                service_name          VARCHAR(255) NULL,
                target_day            DATE NULL,
                time_no               VARCHAR(64) NULL,
                field_name            VARCHAR(128) NULL,
                order_created_at      DATETIME NULL,
                order_success_at      DATETIME NULL,
                pay_expire_at         DATETIME NULL,
                price                 DECIMAL(10,2) NULL,
                detail_price          DECIMAL(10,2) NULL,
                user_name             VARCHAR(128) NULL,
                user_sno              VARCHAR(64) NULL,
                stock_id              BIGINT NULL,
                stockdetail_id        BIGINT NULL,
                raw_order_json        LONGTEXT NULL,
                raw_detail_json       LONGTEXT NULL,
                synced_at             TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                created_at            TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (sync_id),
                UNIQUE KEY uk_user_order_detail (user_key, order_id, order_detail_item_id),
                KEY idx_sync_user (user_key),
                KEY idx_sync_day (target_day),
                KEY idx_sync_order (order_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS pending_mfa_login (
                challenge_id   VARCHAR(64) NOT NULL,
                purpose        VARCHAR(32) NOT NULL DEFAULT 'login',
                username       VARCHAR(128) NOT NULL,
                password       VARCHAR(255) NOT NULL,
                device_id      VARCHAR(128) NOT NULL,
                mfa_state      VARCHAR(255) NOT NULL,
                gid            VARCHAR(128) NOT NULL,
                phone          VARCHAR(64) NULL,
                next_url       VARCHAR(1024) NULL,
                expire_at      DATETIME NOT NULL,
                session_state  LONGTEXT NULL,
                browser_nonce  VARCHAR(64) NULL,
                status         VARCHAR(32) NOT NULL DEFAULT 'PENDING',
                last_message   VARCHAR(255) NULL,
                phone_code     VARCHAR(32) NULL,
                code_source    VARCHAR(32) NULL,
                raw_sms_json   LONGTEXT NULL,
                resolved_at    DATETIME NULL,
                code_received_at DATETIME NULL,
                created_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (challenge_id),
                KEY idx_pending_mfa_expire (expire_at),
                KEY idx_pending_mfa_user (username),
                KEY idx_pending_mfa_purpose (purpose),
                KEY idx_pending_mfa_status (status)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS ai_chat_session (
                session_id       VARCHAR(128) NOT NULL,
                owner_user_key   VARCHAR(128) NOT NULL,
                owner_role       VARCHAR(16) NOT NULL,
                title            VARCHAR(255) NULL,
                created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (session_id),
                KEY idx_ai_session_owner (owner_user_key, owner_role),
                KEY idx_ai_session_updated (updated_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS ai_chat_message (
                message_id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                session_id         VARCHAR(128) NOT NULL,
                role               VARCHAR(16) NOT NULL,
                content            LONGTEXT NULL,
                reasoning_content  LONGTEXT NULL,
                tool_calls_json    LONGTEXT NULL,
                tool_call_id       VARCHAR(128) NULL,
                created_at         TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (message_id),
                KEY idx_ai_message_session (session_id),
                KEY idx_ai_message_role (role)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
            """
            CREATE TABLE IF NOT EXISTS ai_tool_audit_log (
                audit_id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                session_id       VARCHAR(128) NOT NULL,
                user_key         VARCHAR(128) NOT NULL,
                role_type        VARCHAR(16) NOT NULL,
                tool_name        VARCHAR(128) NOT NULL,
                arguments_json   LONGTEXT NULL,
                result_json      LONGTEXT NULL,
                ok               TINYINT NOT NULL DEFAULT 1,
                error_message    VARCHAR(255) NULL,
                created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (audit_id),
                KEY idx_ai_audit_session (session_id),
                KEY idx_ai_audit_user (user_key),
                KEY idx_ai_audit_tool (tool_name)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """,
        ]
        for sql in table_sqls:
            db._execute(sql)

        try:
            db._execute(
                "ALTER TABLE admin_user_message ADD COLUMN body_html MEDIUMTEXT NULL AFTER body"
            )
        except Exception as exc:
            if "1060" not in str(exc) and "Duplicate column" not in str(exc):
                raise

        pending_mfa_session_state_col = db._fetchone(
            """
            SELECT COLUMN_NAME
            FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = %s
            AND TABLE_NAME = 'pending_mfa_login'
            AND COLUMN_NAME = 'session_state'
            LIMIT 1
            """,
            (db.config.get("DB_NAME"),),
        )
        if not pending_mfa_session_state_col:
            db._execute(
                "ALTER TABLE pending_mfa_login ADD COLUMN session_state LONGTEXT NULL AFTER expire_at"
            )

        pending_mfa_extra_columns = {
            "browser_nonce": "ALTER TABLE pending_mfa_login ADD COLUMN browser_nonce VARCHAR(64) NULL AFTER session_state",
            "status": "ALTER TABLE pending_mfa_login ADD COLUMN status VARCHAR(32) NOT NULL DEFAULT 'PENDING' AFTER browser_nonce",
            "last_message": "ALTER TABLE pending_mfa_login ADD COLUMN last_message VARCHAR(255) NULL AFTER status",
            "phone_code": "ALTER TABLE pending_mfa_login ADD COLUMN phone_code VARCHAR(32) NULL AFTER last_message",
            "code_source": "ALTER TABLE pending_mfa_login ADD COLUMN code_source VARCHAR(32) NULL AFTER phone_code",
            "raw_sms_json": "ALTER TABLE pending_mfa_login ADD COLUMN raw_sms_json LONGTEXT NULL AFTER code_source",
            "resolved_at": "ALTER TABLE pending_mfa_login ADD COLUMN resolved_at DATETIME NULL AFTER raw_sms_json",
            "code_received_at": "ALTER TABLE pending_mfa_login ADD COLUMN code_received_at DATETIME NULL AFTER resolved_at",
        }
        for col_name, alter_sql in pending_mfa_extra_columns.items():
            exists = db._fetchone(
                """
                SELECT COLUMN_NAME
                FROM information_schema.COLUMNS
                WHERE TABLE_SCHEMA = %s
                  AND TABLE_NAME = 'pending_mfa_login'
                  AND COLUMN_NAME = %s
                LIMIT 1
                """,
                (db.config.get("DB_NAME"), col_name),
            )
            if not exists:
                db._execute(alter_sql)
    finally:
        db.close()

    # 复用 legacy 表结构定义，确保 venue / field_slot 就绪
    venue_store = VenueStore(
        host=_cfg(config, "DB_HOST", "127.0.0.1"),
        port=int(_cfg(config, "DB_PORT", 3306)),
        user=_cfg(config, "DB_USER", "root"),
        password=_cfg(config, "DB_PASSWORD", ""),
        database=_cfg(config, "DB_NAME", "xjtu_court_credict"),
    )
    field_store = FieldStore(
        host=_cfg(config, "DB_HOST", "127.0.0.1"),
        port=int(_cfg(config, "DB_PORT", 3306)),
        user=_cfg(config, "DB_USER", "root"),
        password=_cfg(config, "DB_PASSWORD", ""),
        database=_cfg(config, "DB_NAME", "xjtu_court_credict"),
    )
    try:
        venue_store.ensure_table()
        field_store.ensure_table()
        field_store.delete_expired()
    finally:
        venue_store.close()
        field_store.close()


class ExcelBootstrapper:
    """兼容旧 app.py；新版不再依赖 Excel。"""

    def __init__(self, config: Dict[str, Any]):
        self.config = dict(config)

    def bootstrap_if_needed(self, venue_xlsx: str = "", field_xlsx: str = "") -> None:
        logger.info(
            "ℹ️ AUTO_IMPORT_XLSX 已忽略：当前版本只从 MySQL / legacy 抢场链路读写。"
        )


# ---------------------------------------------------------------------------
# 页面展示辅助
# ---------------------------------------------------------------------------
ACTIVE_BOOKING_JOB_STATUSES = {"SCHEDULED", "PREPARING", "PREPARED", "PREPARE_FAILED", "BOOKING", "AWAITING_ORDER"}


class SlotState:
    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"
    BLUE = "blue"


def infer_placeholder_image(venue: Dict[str, Any]) -> str:
    raw_image = (
        venue.get("image")
        or venue.get("images")
        or venue.get("pic")
        or venue.get("picture")
        or ""
    )
    if raw_image:
        parts = re.split(r"[,，;；]+", str(raw_image))
        parts = [p.strip() for p in parts if p and p.strip()]
        for part in parts:
            if part.startswith("http://") or part.startswith("https://"):
                return part
            return f"{IMAGE_PREFIX}/{part.lstrip('/')}"

    text = f"{venue.get('name', '')} {venue.get('memo', '')}".lower()
    if "羽毛" in text or "badminton" in text:
        return "/static/img/badminton.svg"
    if "乒乓" in text or "ping" in text:
        return "/static/img/pingpong.svg"
    if "健身" in text or "gym" in text:
        return "/static/img/fitness.svg"
    if "网球" in text or "tennis" in text:
        return "/static/img/tennis.svg"
    if "篮球" in text or "basket" in text:
        return "/static/img/basketball.svg"
    return "/static/img/default.svg"


def build_venue_card(row: Dict[str, Any]) -> Dict[str, Any]:
    court_count = Venue.from_dict(row).court_count
    return {
        "venue_id": int(row.get("venue_id") or row.get("id") or 0),
        "name": row.get("name") or "未命名场馆",
        "address": row.get("address") or "",
        "memo": row.get("memo") or "",
        "image": row.get("image") or "",
        "advanceday": row.get("advanceday"),
        "advancenum": row.get("advancenum"),
        "remain": row.get("remain"),
        "status": row.get("status"),
        "servicetype_id": row.get("servicetype_id"),
        "maxpeople": row.get("maxpeople"),
        "minpeople": row.get("minpeople"),
        "api_updated_at": row.get("api_updated_at"),
        "court_count": int(court_count or 0),
    }


def get_distinct_days_for_venue(db: Database, venue_id: int) -> List[str]:
    return db.list_days_for_venue(venue_id)


def slot_visual_state(row: Dict[str, Any]) -> Tuple[str, str]:
    status = row.get("status")
    if status is None:
        status = row.get("field_status")
    status = int(status or 0)
    stock_status = int(row.get("stock_status") or 0)
    remain = row.get("remain")

    if status == 1 and stock_status == 1 and remain is not None and int(remain) > 0:
        return SlotState.GREEN, "可预约"
    if status == 2:
        return SlotState.YELLOW, "已被预定"
    return SlotState.RED, "不可预约"


def get_slot_matrix(db: Database, venue_id: int, day: str, *, rows=None) -> Dict[str, Any]:
    if rows is None:
        rows = db.list_field_rows_for_venue_day(venue_id, day)
    active_claims = db.list_active_booking_claims(venue_id, day)
    row_by_field = {
        (str(row.get("time_no") or ""), str(row.get("field_id") or "")): row
        for row in rows
    }
    active_task_cells: List[Dict[str, Any]] = []
    for claim in active_claims:
        claim_time = str(claim.get("time_no") or "").strip()
        claim_field_ids = claim.get("field_ids") or []
        if claim.get("task_type") == "candidate" and not claim_field_ids:
            claim_field_ids = [
                str(row.get("field_id") or "")
                for row in rows
                if str(row.get("time_no") or "") == claim_time
                and slot_visual_state(row)[0] == SlotState.GREEN
            ]
        priority_offset = int(claim.get("priority_offset") or 0)
        for priority, field_id in enumerate(claim_field_ids, start=priority_offset + 1):
            row = row_by_field.get((claim_time, str(field_id)))
            if not row:
                continue
            active_task_cells.append(
                {
                    "job_id": int(claim.get("job_id") or 0),
                    "user_key": str(claim.get("user_key") or ""),
                    "time_no": claim_time,
                    "field_id": str(field_id),
                    "field_name": str(
                        row.get("display_name")
                        or row.get("code_name")
                        or row.get("field_id")
                        or ""
                    ),
                    "priority": priority,
                    "task_type": str(claim.get("task_type") or "single"),
                    "candidate_task_id": str(claim.get("candidate_task_id") or ""),
                    "status": str(claim.get("status") or ""),
                }
            )

    time_labels: List[str] = []
    field_labels: List[str] = []
    cell_map: Dict[tuple, Dict[str, Any]] = {}

    # 先把“正在预约中的任务”做成索引
    # 优先按 (time_no, field_id) 精确匹配
    # 如果任务里没有 field_id，再退回到 (time_no, display_name)
    claim_by_field_id: Dict[tuple, List[Dict[str, Any]]] = {}
    claim_by_display_name: Dict[tuple, List[Dict[str, Any]]] = {}

    for claim in active_claims:
        claim_time = str(claim.get("time_no") or "").strip()
        claim_field_id = str(claim.get("field_id") or "").strip()
        claim_display_name = str(claim.get("display_name") or "").strip()

        if claim_time and claim_field_id:
            claim_by_field_id.setdefault((claim_time, claim_field_id), []).append(claim)

        if claim_time and claim_display_name:
            claim_by_display_name.setdefault(
                (claim_time, claim_display_name), []
            ).append(claim)

    # 每个时段"抢候选队列"（未锁定具体场地）的用户聚合。
    # 这些任务 field_id / display_name / code_name / num 都为空，
    # 表示用户在抢"本时段任意场地"，与具体场地格子分开展示。
    candidate_claimers_by_time: Dict[str, List[str]] = {}
    for claim in active_claims:
        claim_time = str(claim.get("time_no") or "").strip()
        if not claim_time:
            continue
        has_selector = any(
            str(claim.get(k) or "").strip()
            for k in ("field_id", "display_name", "code_name")
        )
        num_raw = str(claim.get("num") or "").strip()
        if claim.get("task_type") != "candidate":
            continue
        if not claim.get("candidate_queue") and has_selector:
            continue
        claim_user = str(claim.get("user_key") or "").strip()
        if claim_user:
            lst = candidate_claimers_by_time.setdefault(claim_time, [])
            if claim_user not in lst:
                lst.append(claim_user)

    for row in rows:
        time_no = str(row.get("time_no") or "").strip()
        field_name = str(
            row.get("display_name") or row.get("code_name") or row.get("field_id") or ""
        ).strip()

        field_id = str(row.get("field_id") or "").strip()
        display_name = str(
            row.get("display_name") or row.get("code_name") or row.get("field_id") or ""
        ).strip()

        state, label = slot_visual_state(row)

        # 检查这个格子是否被某个进行中的任务“占位”
        matched_claims = []
        if time_no and field_id:
            matched_claims = claim_by_field_id.get((time_no, field_id), [])

        if not matched_claims and time_no and display_name:
            matched_claims = claim_by_display_name.get((time_no, display_name), [])

        reserved_by_user = None
        reserved_user_list: List[str] = []

        if matched_claims:
            reserved_user_list = [
                str(x.get("user_key") or "").strip()
                for x in matched_claims
                if x.get("user_key")
            ]
            reserved_user_list = [x for x in reserved_user_list if x]
            if reserved_user_list:
                reserved_by_user = reserved_user_list[0]
                has_candidate_claim = any(
                    str(claim.get("task_type") or "") == "candidate"
                    for claim in matched_claims
                )
                state = "candidate" if has_candidate_claim else "single"
                if len(reserved_user_list) == 1:
                    label = f"{reserved_by_user} 预约中"
                else:
                    label = f"{reserved_by_user} 等{len(reserved_user_list)}人预约中"

        if time_no and time_no not in time_labels:
            time_labels.append(time_no)

        if field_name and field_name not in field_labels:
            field_labels.append(field_name)

        cell_map[(time_no, field_name)] = {
            "state": state,
            "state_label": label,
            "label": label,
            "field_id": row.get("field_id"),
            "display_name": row.get("display_name")
            or row.get("code_name")
            or row.get("field_id"),
            "code_name": row.get("code_name"),
            "num": row.get("num"),
            "time_no": time_no,
            "day": day,
            "remain": row.get("remain"),
            "stock_id": row.get("stock_id"),
            "price": row.get("price"),
            # 新增字段，前端可直接读
            "reserved_by_user": reserved_by_user,
            "reserved_user_list": reserved_user_list,
            "has_active_claim": bool(matched_claims),
            # 该时段"抢候选队列"的用户（未锁定具体场地）
            "candidate_claimers": list(candidate_claimers_by_time.get(time_no, [])),
        }

    def _field_sort_key(x: str):
        m = re.search(r"(\d+)", x or "")
        return int(m.group(1)) if m else 9999

    field_labels.sort(key=_field_sort_key)

    return {
        "has_data": len(rows) > 0,
        "time_labels": time_labels,
        "field_labels": field_labels,
        "cell_map": cell_map,
        "rows": rows,
        "active_task_cells": active_task_cells,
        # 每个时段抢候选队列（未锁定具体场地）的用户，供"本时段任意场地"列展示
        "candidate_claimers_by_time": candidate_claimers_by_time,
    }


def load_site_stats(db: Database) -> Dict[str, Any]:
    user_count = int(db._fetchone("SELECT COUNT(*) AS c FROM user_cred")["c"])
    allowlist_count = int(
        db._fetchone("SELECT COUNT(*) AS c FROM allowed_site_user WHERE enabled = 1")[
            "c"
        ]
    )
    venue_count = int(db._fetchone("SELECT COUNT(*) AS c FROM venue")["c"])
    field_slot_count = int(db._fetchone("SELECT COUNT(*) AS c FROM field_slot")["c"])
    favorite_count = int(db._fetchone("SELECT COUNT(*) AS c FROM favorite_venue")["c"])
    job_count = int(db._fetchone("SELECT COUNT(*) AS c FROM booking_job")["c"])
    pending_jobs = int(
        db._fetchone(
            "SELECT COUNT(*) AS c FROM booking_job WHERE status IN ('SCHEDULED', 'PREPARING', 'PREPARED', 'BOOKING')"
        )["c"]
    )
    return {
        "user_count": user_count,
        "allowlist_count": allowlist_count,
        "venue_count": venue_count,
        "field_slot_count": field_slot_count,
        "favorite_count": favorite_count,
        "job_count": job_count,
        "pending_jobs": pending_jobs,
        # 兼容旧命名，避免其他文件仍引用老 key
        "users": user_count,
        "allowed_users": allowlist_count,
        "venues": venue_count,
        "field_slots": field_slot_count,
        "favorites": favorite_count,
        "jobs": job_count,
    }


# ---------------------------------------------------------------------------
# legacy 抢场运行时：按任务创建独立 manager，避免跨线程共用 pymysql 连接
# ---------------------------------------------------------------------------


class CompatUserCredictStore:
    def __init__(self, config: Dict[str, Any]):
        self.conn = pymysql.connect(
            host=_cfg(config, "DB_HOST", "127.0.0.1"),
            port=int(_cfg(config, "DB_PORT", 3306)),
            user=_cfg(config, "DB_USER", "root"),
            password=_cfg(config, "DB_PASSWORD", ""),
            database=_cfg(config, "DB_NAME", "xjtu_court_credict"),
            charset="utf8mb4",
            cursorclass=DictCursor,
            autocommit=True,
        )

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def load(self, user_key: str) -> Optional[Dict[str, Any]]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT username, password, device_id, id_token, refresh_token FROM user_cred WHERE username=%s LIMIT 1",
                (user_key,),
            )
            return cur.fetchone()

    def save(
        self,
        user_key: str,
        password: str,
        device_id: str,
        id_token: str = "",
        refresh_token: str = "",
    ) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO user_cred (username, password, device_id, id_token, refresh_token)
                VALUES (%s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    password = VALUES(password),
                    device_id = VALUES(device_id),
                    id_token = VALUES(id_token),
                    refresh_token = VALUES(refresh_token)
                """,
                (user_key, password, device_id, id_token, refresh_token),
            )
        self.conn.commit()

    def update_tokens(self, user_key: str, id_token: str, refresh_token: str) -> bool:
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE user_cred SET id_token=%s, refresh_token=%s WHERE username=%s",
                (id_token, refresh_token, user_key),
            )
            affected = cur.rowcount
        self.conn.commit()
        return affected > 0


class CompatUserSessionStore:
    def __init__(self, config: Dict[str, Any]):
        self.conn = pymysql.connect(
            host=_cfg(config, "DB_HOST", "127.0.0.1"),
            port=int(_cfg(config, "DB_PORT", 3306)),
            user=_cfg(config, "DB_USER", "root"),
            password=_cfg(config, "DB_PASSWORD", ""),
            database=_cfg(config, "DB_NAME", "xjtu_court_credict"),
            charset="utf8mb4",
            cursorclass=DictCursor,
            autocommit=True,
        )

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def load(self, user_key: str) -> Optional[Dict[str, Any]]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT state_json FROM user_session WHERE user_key=%s LIMIT 1",
                (user_key,),
            )
            row = cur.fetchone()
        if not row:
            return None
        try:
            state = json.loads(row["state_json"])
            return state if isinstance(state, dict) else None
        except Exception:
            return None

    def save(self, user_key: str, state: Dict[str, Any]) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO user_session (user_key, state_json)
                VALUES (%s, %s)
                ON DUPLICATE KEY UPDATE state_json = VALUES(state_json)
                """,
                (user_key, json.dumps(state, ensure_ascii=False, default=str)),
            )
        self.conn.commit()

    def delete(self, user_key: str) -> None:
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM user_session WHERE user_key=%s", (user_key,))
        self.conn.commit()


class LegacyRuntime:
    def __init__(self, config: Dict[str, Any]):
        self.config = dict(config)
        self.cred_store = CompatUserCredictStore(self.config)
        self.session_store = CompatUserSessionStore(self.config)
        self.venue_store = VenueStore(
            host=_cfg(self.config, "DB_HOST", "127.0.0.1"),
            port=int(_cfg(self.config, "DB_PORT", 3306)),
            user=_cfg(self.config, "DB_USER", "root"),
            password=_cfg(self.config, "DB_PASSWORD", ""),
            database=_cfg(self.config, "DB_NAME", "xjtu_court_credict"),
        )
        self.field_store = FieldStore(
            host=_cfg(self.config, "DB_HOST", "127.0.0.1"),
            port=int(_cfg(self.config, "DB_PORT", 3306)),
            user=_cfg(self.config, "DB_USER", "root"),
            password=_cfg(self.config, "DB_PASSWORD", ""),
            database=_cfg(self.config, "DB_NAME", "xjtu_court_credict"),
        )
        # 会话内存 TTL：学校 id_token 本身 30 天有效（JWT exp），
        # 本地 TTL 不宜设得太短（否则 1 小时后每次访问都要重新从持久化恢复/重登）。
        # 默认 7 天，配合 userOnlineDetect 探测做无感续期，大幅减少无谓重登。
        self.manager = UserSessionManager(
            credict_store=self.cred_store,
            store=self.session_store,
            venue_store=self.venue_store,
            field_store=self.field_store,
            default_ttl_seconds=int(
                _cfg(self.config, "SESSION_TTL_SECONDS", 7 * 24 * 3600)
            ),
        )
        self.scheduler = CourtTaskScheduler(
            self.manager, tz_name=_cfg(self.config, "TZ_NAME", "Asia/Shanghai")
        )

    def close(self) -> None:
        for obj in (
            self.cred_store,
            self.session_store,
            self.venue_store,
            self.field_store,
        ):
            try:
                obj.close()
            except Exception:
                pass

    def __enter__(self) -> "LegacyRuntime":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


# ---------------------------------------------------------------------------
# 跨 job 协同：同账号多 job 的提交限速 / 成功联动 / 配额感知
# ---------------------------------------------------------------------------


class UserBookingCoordinator:
    """仅在同场馆、同日期的明确成功/超限后协调兄弟任务。

    正式提交不在此排队；缓存订单仅用于诊断，不作为提交前硬门槛。
    """

    SLOT_OVERLAP_MINUTES = 60

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # user_key -> {job_id: {"time_no": str, "stop": threading.Event}}
        self._active_jobs: Dict[str, Dict[int, Dict[str, Any]]] = {}

    # ---- 注册 / 注销 ----

    @contextmanager
    def booking_slot(self, user_key: str, job_id: int, venue_id: int, target_day: date, time_no: str):
        scope = (venue_id, target_day)
        stop = threading.Event()
        with self._lock:
            jobs = self._active_jobs.setdefault(user_key, {})
            jobs[job_id] = {"scope": scope, "time_no": time_no, "stop": stop}
            running = sum(info["scope"] == scope and not info["stop"].is_set() for info in jobs.values())
        try:
            yield stop, running
        finally:
            self.unregister(user_key, job_id)

    def unregister(self, user_key: str, job_id: int) -> None:
        with self._lock:
            jobs = self._active_jobs.get(user_key)
            if jobs:
                jobs.pop(int(job_id), None)
                if not jobs:
                    self._active_jobs.pop(user_key, None)

    # ---- 规则2：成功联动 ----

    @staticmethod
    def _slot_key(time_no: str) -> Optional[int]:
        """时段起始小时（同 _time_no_start_hour 口径），None 表示无法解析。"""
        s = str(time_no or "").strip()
        m = re.match(r"^(\d{1,2}):(\d{2})", s)
        if not m:
            return None
        return int(m.group(1)) * 60 + int(m.group(2))

    def on_success(
        self, user_key: str, job_id: int, time_no: str
    ) -> List[int]:
        """某 job 成功后：取消同用户时段重叠的兄弟 job，返回被取消的 job_id 列表。

        时段不重叠的 job 不受影响（用户合理地抢多个不同时段）。
        """
        cancelled: List[int] = []
        my_slot = self._slot_key(time_no)
        with self._lock:
            jobs = dict(self._active_jobs.get(user_key, {}))
            current = jobs.get(job_id)
            if current is None:
                return []
            for other_id, info in jobs.items():
                if other_id == job_id or info["scope"] != current["scope"]:
                    continue
                other_slot = self._slot_key(info.get("time_no") or "")
                overlap = (
                    my_slot is not None
                    and other_slot is not None
                    and abs(my_slot - other_slot) < self.SLOT_OVERLAP_MINUTES
                )
                # 无法确认重叠时不误停兄弟任务。
                if overlap:
                    info["stop"].set()
                    cancelled.append(int(other_id))
        if cancelled:
            logger.warning(
                f"🔗同用户时段重叠联动：user={user_key}, job_id={job_id} 成功，"
                f"取消兄弟 job={cancelled}（避免同时段/超配额无效请求）"
            )
        return cancelled

    # ---- 规则3：配额感知 ----

    def check_quota_before_booking(
        self,
        db: Any,
        user_key: str,
        *,
        venue_id: int,
        target_day: Any,
        running_jobs_for_user: int,
    ) -> Tuple[bool, str]:
        """开抢前检查：剩余配额是否容得下本次抢场。

        返回 (ok, reason)。查 venue.advancenum（每场馆不同）与
        user_order_sync 当日已订数。查询失败时放行（不因诊断故障挡抢场）。
        """
        try:
            venue_row = db.get_venue(int(venue_id)) or {}
            daily_limit = _safe_int(venue_row.get("advancenum"), 0)
            if daily_limit <= 0:
                return True, ""
            day_str = (
                target_day.isoformat()
                if hasattr(target_day, "isoformat")
                else str(target_day)
            )
            booked = db._fetchall(
                """
                SELECT COUNT(DISTINCT order_id) AS c
                FROM user_order_sync
                WHERE user_key = %s AND target_day = %s
                  AND service_id = %s
                  AND (order_status IN (1, 3) OR (order_status = 0
                       AND (pay_expire_at IS NULL OR pay_expire_at > CURRENT_TIMESTAMP)))
                """,
                (user_key, day_str, str(venue_id)),
            )
            booked_count = _safe_int((booked[0] or {}).get("c"), 0) if booked else 0
            remain = daily_limit - booked_count
            if remain <= 0:
                return False, f"场馆{venue_id}当日限订{daily_limit}个，已订{booked_count}个"
            return True, ""
        except Exception as exc:
            logger.warning(
                f"⚠️配额检查异常（放行不阻塞抢场）：user={user_key}, "
                f"venue_id={venue_id}, error={exc}"
            )
            return True, ""

    def on_quota_exhausted(self, user_key: str, venue_id: int, target_day: date) -> None:
        with self._lock:
            for info in self._active_jobs.get(user_key, {}).values():
                if info["scope"] == (venue_id, target_day):
                    info["stop"].set()


# 进程级单例：抢场 job 全部经过它协调
BOOKING_COORDINATOR = UserBookingCoordinator()


# ---------------------------------------------------------------------------
# legacy 抢场桥接：真正调用旧模块进行拉场次/抢场
# ---------------------------------------------------------------------------


def _order_check_offsets(config):
    """首次调度和重启恢复使用同一组相对结束时刻的偏移。"""
    raw = _cfg(config, "ORDER_SYNC_RETRY_INTERVALS", "")
    try:
        seconds = tuple(int(v.strip()) for v in str(raw).split(",") if v.strip()) or ORDER_CHECK_SECONDS
        first = max(1, int(_cfg(config, "ORDER_SYNC_DELAY_SECONDS", seconds[0])))
        return (first,) + tuple(sorted({s for s in seconds[1:] if s > first}))
    except (TypeError, ValueError):
        return ORDER_CHECK_SECONDS


class LegacyBookingBridge:
    TERMINAL_MESSAGES = {
        "未支付",
        "已被预定",
        "已预定",
        "已被预约",
        "已预约",
        "已被他人预定",
        "已被他人预约",
        # 接口文案可能混用“预订/预定”，后续会统一归一化，
        # 这里保留原始写法，便于阅读和兼容。
        "已被预订",
        "已预订",
        "已被他人预订",
        "当天预订数量超过限制！",
        "当天预定数量超过限制！",
        "同时段已订相同类型场地！",
        "同时段已定相同类型场地！",
    }

    def __init__(self, base_dir: Path | str, config: Optional[Dict[str, Any]] = None):
        self.base_dir = Path(base_dir)
        self.config: Dict[str, Any] = dict(config or {})
        self._bind_lock = threading.Lock()
        self._app_jump_ready_until: Dict[str, datetime] = {}
        self._app_jump_ready_lock = threading.Lock()
        self._runtime_snapshot_lock = threading.Lock()
        self._runtime_snapshots: Dict[int, Dict[str, Any]] = {}
        self._slot_checks = {}
        # Coalesce same-venue GETs without serializing every venue on slow I/O.
        self._slot_check_lock = threading.Lock()
        self._slot_fetch_locks = [threading.Lock() for _ in range(16)]

    def bind_config(self, config: Dict[str, Any]) -> None:
        with self._bind_lock:
            self.config = dict(config)

    _RUNTIME_SNAPSHOT_MAX_ENTRIES = 200
    _RUNTIME_SNAPSHOT_TTL_SECONDS = 900.0  # 15 分钟

    def _set_runtime_snapshot(
        self, job_id: Optional[int], snapshot: Optional[Dict[str, Any]]
    ) -> None:
        if job_id is None:
            return
        with self._runtime_snapshot_lock:
            if snapshot is None:
                self._runtime_snapshots.pop(int(job_id), None)
                return
            merged = dict(self._runtime_snapshots.get(int(job_id)) or {})
            merged.update(snapshot)
            merged["job_id"] = int(job_id)
            merged["updated_at"] = datetime.now(
                ZoneInfo(_cfg(self.config, "TZ_NAME", "Asia/Shanghai"))
            ).isoformat()
            self._runtime_snapshots[int(job_id)] = merged
            self._prune_runtime_snapshots()

    def _prune_runtime_snapshots(self) -> None:
        """内存有界：清理已结束(active=False)超过 TTL 的快照，并限制总条目数，
        防止长期运行后字典无限增长导致内存泄漏。"""
        now = datetime.now(
            ZoneInfo(_cfg(self.config, "TZ_NAME", "Asia/Shanghai"))
        )
        # _parse_dt 解析为 naive datetime，这里同样用 naive 比较
        stale_before = now.replace(tzinfo=None) - timedelta(
            seconds=self._RUNTIME_SNAPSHOT_TTL_SECONDS
        )
        try:
            to_drop: List[int] = []
            for job_id, snap in self._runtime_snapshots.items():
                updated = snap.get("updated_at")
                if updated and not snap.get("active"):
                    parsed = _parse_dt(updated)
                    if parsed is None or parsed < stale_before:
                        to_drop.append(job_id)
            for job_id in to_drop:
                self._runtime_snapshots.pop(job_id, None)
        except Exception:
            pass
        # 兜底：只保留最近写入的 MAX_ENTRIES 条
        if len(self._runtime_snapshots) > self._RUNTIME_SNAPSHOT_MAX_ENTRIES:
            ordered = sorted(
                self._runtime_snapshots.items(),
                key=lambda kv: str((kv[1] or {}).get("updated_at") or ""),
                reverse=True,
            )
            for job_id, _ in ordered[self._RUNTIME_SNAPSHOT_MAX_ENTRIES:]:
                self._runtime_snapshots.pop(job_id, None)

    def get_runtime_snapshot(
        self, *, job_id: Optional[int] = None, user_key: str = ""
    ) -> Dict[str, Any]:
        with self._runtime_snapshot_lock:
            snapshots = [dict(v) for v in self._runtime_snapshots.values()]
        if job_id is not None:
            for snapshot in snapshots:
                if int(snapshot.get("job_id") or 0) == int(job_id):
                    return snapshot
            return {}
        user_key = str(user_key or "").strip()
        if user_key:
            matched = [s for s in snapshots if s.get("user_key") == user_key]
            matched.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
            return matched[0] if matched else {}
        snapshots.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        return {"snapshots": snapshots}

    def analyze_booking_strategy_payload(
        self, payload: Dict[str, Any]
    ) -> BookingStrategyProfile:
        venue_id = _safe_int(payload.get("court_id") or payload.get("venue_id"), 0)
        target_day = str(payload.get("target_day") or "").strip()
        time_no = str(payload.get("time_no") or "").strip()
        if not venue_id or not target_day or not time_no:
            return BookingStrategyProfile(
                tier="NORMAL",
                hot_score=0,
                hot_reasons=["缺少完整场次参数，已回退到标准策略"],
                executor_name="default",
                captcha_low=max(3, int(_cfg(self.config, "CAPTCHA_LOW_NORMAL", 3))),
                captcha_high=max(
                    max(3, int(_cfg(self.config, "CAPTCHA_LOW_NORMAL", 3))),
                    int(_cfg(self.config, "CAPTCHA_HIGH_NORMAL", 4)),
                ),
                captcha_max_age_seconds=float(
                    _cfg(self.config, "CAPTCHA_MAX_AGE_NORMAL", 45.0)
                ),
                prefetch_lead_seconds=float(
                    _cfg(self.config, "BOOKING_NORMAL_LEAD_SECONDS", 7.0)
                ),
                refresh_offsets=[],
                refresh_budget=0,
                retry_before_open=((12.0, 8.0, 1.6), (8.0, 4.0, 0.8), (4.0, 0.0, 0.32)),
                retry_after_open=((4.0, 0.0, 0.32), (8.0, 4.0, 1.0)),
            )
        db = Database(self.config)
        try:
            return build_booking_strategy_profile(
                db,
                self.config,
                venue_id=venue_id,
                target_day=target_day,
                time_no=time_no,
            )
        finally:
            db.close()

    def analyze_booking_strategy(
        self, *, venue_id: int, target_day: str, time_no: str
    ) -> Dict[str, Any]:
        db = Database(self.config)
        try:
            profile = build_booking_strategy_profile(
                db,
                self.config,
                venue_id=int(venue_id),
                target_day=target_day,
                time_no=time_no,
            )
            return profile.to_dict()
        finally:
            db.close()

    def is_available(self) -> bool:
        return (self.base_dir / "app" / "__init__.py").exists()

    @contextmanager
    def runtime(self) -> Iterable[LegacyRuntime]:
        if not self.is_available():
            raise RuntimeError("未检测到同级 app/ legacy 包目录，无法执行真实抢场。")
        rt = LegacyRuntime(self.config)
        try:
            yield rt
        finally:
            rt.close()

    def _normalize_booking_result(self, raw: Any) -> Optional[BookingResult]:
        if raw is None:
            return None
        if isinstance(raw, BookingResult):
            return raw
        if isinstance(raw, tuple):
            # legacy pay_field 在验证码失败时会返回 (None, '100')
            if raw and isinstance(raw[0], BookingResult):
                return raw[0]
            return None
        return None

    @staticmethod
    def _normalize_message(msg: Any) -> str:
        """统一接口返回文案，避免“预订/预定”导致误判。"""
        return str(msg or "").strip().replace("预订", "预定")

    def _result_message(self, result: Optional[BookingResult]) -> str:
        if result is None:
            return ""
        return self._normalize_message(result.message)

    def _is_login_expired_result(self, result: Optional[BookingResult]) -> bool:
        return self._result_message(result) == "USERNOTLOGINYET"

    # pay_field 网络异常时返回的 message 前缀（见 crawler.pay_field 的
    # RequestException 分支），用于把"网络超时/不可达"与"服务器真实空响应"区分开。
    NETWORK_ERROR_MESSAGE_PREFIX = "__network_error__:"

    def _is_data_rejection(self, result):
        return (result is not None and result.result == "0" and not self._is_success_result(result)
                and self._result_message(result).rstrip("！!。") == "数据有误，请重新预定")

    def _is_network_error_result(self, result: Optional[BookingResult]) -> bool:
        msg = self._result_message(result) or ""
        return msg.startswith(self.NETWORK_ERROR_MESSAGE_PREFIX)

    def _submission_needs_confirmation(self, result: Optional[BookingResult]) -> bool:
        # A connect timeout precedes the POST. Other transport failures can lose a receipt.
        return (self._is_network_error_result(result)
                and self._result_message(result) != self.NETWORK_ERROR_MESSAGE_PREFIX + "ConnectTimeout")

    def _lane_result_rank(self, item: Dict[str, Any]) -> int:
        result = item.get("result")
        if self._is_success_result(result):
            return 0
        if self._submission_needs_confirmation(result):
            return 1
        if self._is_terminal_result(result):
            return 2
        if self._is_before_booking_window_result(result):
            return 3
        if self._is_login_expired_result(result):
            return 4
        return 5 if result is not None else 6

    def _is_occupied_result(self, result: Optional[BookingResult]) -> bool:
        """判断目标场地是否已经被别人占用。"""
        msg = self._result_message(result)
        if not msg:
            return False

        occupied_markers = (
            "已被预定",
            "已预定",
            "已被预约",
            "已预约",
            "已被他人预定",
            "已被他人预约",
            "被他人预定",
            "被他人预约",
        )
        return any(marker in msg for marker in occupied_markers)

    def _is_before_booking_window_result(
        self, result: Optional[BookingResult]
    ) -> bool:
        msg = self._result_message(result)
        if not msg or self._is_success_result(result):
            return False
        normalized = re.sub(r"\s+", "", msg.replace("：", ":"))
        return bool(re.fullmatch(r"请到0?8:40[-~至—]21:40再来预[定约][！!。]?", normalized)
                    or normalized.rstrip("！!。") in {"未到可预定时间", "未到可预约时间"})

    def _is_success_result(self, result: Optional[BookingResult]) -> bool:
        """
        判断“本账号已经抢到/订单已生成”。

        原逻辑主要依赖 result == '1' 或 message == '未支付'，
        但实际接口文案可能是“预约成功/预定成功/订单创建成功/待支付”。
        更稳妥的判断顺序是：
        1. result 为 1/true/success/ok；
        2. 返回体里已经带 order_id 或 order.order_id；
        3. 文案明确表示本账号成功或待支付。
        """
        if result is None:
            return False

        result_flag = str(result.result or "").strip().lower()
        if result_flag in {"1", "true", "success", "ok"}:
            return True

        if result.order_id:
            return True

        if result.order is not None and getattr(result.order, "order_id", None):
            return True

        msg = self._result_message(result)
        success_markers = (
            "未支付",
            "待支付",
            "预约成功",
            "预定成功",
            "订单创建成功",
            "下单成功",
            "提交成功",
        )
        return any(marker in msg for marker in success_markers)

    def _is_terminal_result(self, result: Optional[BookingResult]) -> bool:
        if result is None:
            return False

        if self._is_success_result(result) or self._submission_needs_confirmation(result):
            return True

        msg = self._result_message(result)
        if not msg:
            return False

        normalized_terminal = {
            self._normalize_message(i) for i in self.TERMINAL_MESSAGES
        }
        if msg in normalized_terminal or "数量超过限制" in msg:
            return True

        if "未支付" in msg:
            return True

        if self._is_occupied_result(result):
            return True

        return False

    def _booking_status_from_result(
        self, result: Optional[BookingResult]
    ) -> Tuple[str, str]:
        if result is None:
            return "FAILED", "未获得有效预约结果"

        msg = self._result_message(result) or "无返回消息"

        if self._submission_needs_confirmation(result):
            delay = _order_check_offsets(getattr(self, "config", {}))[0]
            return "AWAITING_ORDER", (
                f"学校可能已经收到请求，约 {delay} 秒后首次自动核单。如未确认会继续核对，请勿重复预约。"
            )
        if self._is_success_result(result):
            return "SUCCESS", msg

        if self._is_terminal_result(result):
            return "FINISHED", msg

        return "FAILED", msg

    def _next_booking_wait_seconds(
        self,
        now_dt: datetime,
        open_dt: datetime,
        profile: Optional[BookingStrategyProfile] = None,
    ) -> float:
        """
        核心策略：
        - 开窗前后 4 秒最密
        - 前后 8 秒次密
        """
        delta = (open_dt - now_dt).total_seconds()

        if profile is not None:
            for upper, lower, wait_max in profile.retry_before_open:
                if lower < delta <= upper:
                    low = max(0.05, wait_max * 0.45)
                    return random.uniform(low, wait_max)

            after = -delta
            for upper, lower, wait_max in profile.retry_after_open:
                if lower <= after <= upper:
                    low = max(0.05, wait_max * 0.45)
                    return random.uniform(low, wait_max)

            baseline = (
                0.9
                if profile.tier == "HOT"
                else (1.05 if profile.tier == "WARM" else 1.2)
            )
            return random.uniform(max(0.1, baseline * 0.6), baseline)

        # 开窗前
        if 8 < delta <= 12:
            return random.uniform(1, 2)
        if 4 < delta <= 8:
            return random.uniform(0.5, 1)
        if 0 < delta <= 4:
            return random.uniform(0.1, 0.4)

        # 开窗后
        after = -delta
        if after <= 4:
            return random.uniform(0.1, 0.4)
        if after <= 8:
            return random.uniform(0.5, 1)

        return random.uniform(0.8, 1.5)

    def _now(self) -> datetime:
        return datetime.now(ZoneInfo(_cfg(self.config, "TZ_NAME", "Asia/Shanghai")))

    def _ensure_login(
        self,
        rt: LegacyRuntime,
        user_key: str,
        force_relogin: bool = False,
        max_mfa_wait_seconds: Optional[float] = None,
        probe_online: bool = False,
        fast_auth: bool = False,
    ) -> None:
        try:
            # probe_online=True 时走 userOnlineDetect 轻量探测：
            # id_token 仍有效（isAlive=true）→ 直接复用本地会话，不重登；
            # 已失效 → get(validate=True) 内部会 invalidate 并返回 None，
            # 由 get_or_login 触发真实重登。这样能大幅减少“无谓重登”的次数。
            rt.manager.get_or_login(
                user_key,
                force_relogin=force_relogin,
                validate=bool(probe_online),
                fast_auth=fast_auth,
            )
            return
        except MFARequiredError as e:
            db = Database(self.config)
            try:
                user = db.load_user_cred(user_key)
                if not user:
                    raise RuntimeError(f"用户 {user_key} 缺少已保存的登录凭证，无法继续短信验证")
                challenge_id = secrets.token_urlsafe(24)
                db.save_pending_mfa_login(
                    challenge_id=challenge_id,
                    purpose="booking_login",
                    username=user_key,
                    password=str(user.get("password") or ""),
                    device_id=e.device_id or str(user.get("device_id") or ""),
                    mfa_state=e.mfa_state,
                    gid=e.gid,
                    phone=e.phone,
                    next_url="/mfa/pending",
                    expire_at=datetime.now() + timedelta(minutes=5),
                    session_state=(e.session_state if isinstance(getattr(e, "session_state", None), dict) else None),
                )
            finally:
                db.close()

            wait_seconds = int(_cfg(self.config, "SMS_MFA_WAIT_SECONDS", 180))
            if max_mfa_wait_seconds is not None:
                wait_seconds = int(max(5, min(wait_seconds, float(max_mfa_wait_seconds))))
            poll_interval = float(_cfg(self.config, "SMS_MFA_POLL_INTERVAL", 2.0))
            logger.warning(
                f"⚠️用户 {user_key} 当前重登需要短信验证码（手机号 {e.phone}），已创建挑战 {challenge_id}，"
                f"等待 SmsForwarder 或网页手动输入（最多 {wait_seconds} 秒）"
            )
            deadline = pytime.time() + max(5, wait_seconds)
            next_progress_log = pytime.time() + 30  # 每 30 秒提示一次进度，避免静默长等
            while pytime.time() < deadline:
                db = Database(self.config)
                try:
                    item = db.get_pending_mfa_login(challenge_id)
                finally:
                    db.close()
                if not item:
                    break
                status = str(item.get("status") or "PENDING").upper()
                if status == "SUCCESS":
                    rt.manager.get_or_login(user_key, force_relogin=False, validate=False)
                    return
                if status == "CANCELLED":
                    raise RuntimeError(
                        f"用户 {user_key} 的短信验证码挑战已被删除。挑战ID={challenge_id}"
                    )
                if pytime.time() >= next_progress_log:
                    next_progress_log = pytime.time() + 30
                    remaining = max(0, deadline - pytime.time())
                    logger.warning(
                        f"⏳用户 {user_key} 仍在等待短信验证码，剩余约 {int(remaining)} 秒"
                        f"（手机号 {e.phone}），可前往 /mfa/pending 手动输入"
                    )
                pytime.sleep(max(0.5, poll_interval))

            raise RuntimeError(
                f"用户 {user_key} 当前重登需要短信验证码（手机号 {e.phone}），已等待 {wait_seconds} 秒仍未完成。"
                f"请等待 SmsForwarder 自动推送，或前往 /mfa/pending 手动输入验证码。挑战ID={challenge_id}"
            )

    def _jump_to_booking_app_checked(
        self,
        rt: LegacyRuntime,
        user_key: str,
        *,
        force: bool = False,
        verify: bool = True,
    ) -> bool:
        """
        兼容新旧 crawler 接口：
        - 新版支持 jump_to_booking_app(user_key, force=..., verify=...)
        - 旧版仅支持 jump_to_booking_app(user_key)
        """
        try:
            return bool(
                rt.manager.jump_to_booking_app(
                    user_key,
                    force=force,
                    verify=verify,
                )
            )
        except TypeError:
            return bool(rt.manager.jump_to_booking_app(user_key))

    def _mark_booking_app_jump_ready(self, user_key: str) -> None:
        reuse_seconds = max(
            0.0, float(_cfg(self.config, "BOOKING_APP_JUMP_REUSE_SECONDS", 20.0))
        )
        if reuse_seconds <= 0:
            return
        with self._app_jump_ready_lock:
            self._app_jump_ready_until[user_key] = self._now() + timedelta(
                seconds=reuse_seconds
            )

    def _clear_booking_app_jump_ready(self, user_key: str) -> None:
        with self._app_jump_ready_lock:
            self._app_jump_ready_until.pop(user_key, None)

    def _can_reuse_recent_booking_app_jump(self, user_key: str) -> bool:
        with self._app_jump_ready_lock:
            ready_until = self._app_jump_ready_until.get(user_key)
        return bool(ready_until and ready_until > self._now())

    def _try_reuse_recent_booking_app_jump(
        self, rt: LegacyRuntime, user_key: str
    ) -> bool:
        if not self._can_reuse_recent_booking_app_jump(user_key):
            return False
        sess = rt.manager.load(user_key, validate=False)
        if sess is None:
            return False
        logger.info(f"✅用户{user_key}复用刚完成的预约应用跳转，跳过重复跳转")
        return True

    def _ensure_booking_app_ready(
        self,
        rt: LegacyRuntime,
        user_key: str,
        *,
        force_relogin: bool = False,
        force_jump: bool = False,
        max_mfa_wait_seconds: Optional[float] = None,
        probe_online: bool = False,
        fast_auth: bool = False,
    ) -> None:
        if force_relogin:
            self._clear_booking_app_jump_ready(user_key)

        if not force_relogin:
            if rt.manager.get(user_key, validate=False) is None:
                rt.manager.load(user_key, validate=False)
            if rt.manager.probe_booking_app_session(user_key):
                logger.info(f"✅用户{user_key}预约应用会话严格校验通过，跳过登录探测与跳转")
                if force_jump:
                    self._mark_booking_app_jump_ready(user_key)
                return

        if (
            force_jump
            and not force_relogin
            and self._try_reuse_recent_booking_app_jump(rt, user_key)
        ):
            return

        lock_name = Database.booking_app_ready_lock_name(user_key)
        lock_timeout = int(_cfg(self.config, "BOOKING_APP_READY_LOCK_TIMEOUT", 25))
        db = Database(self.config)
        locked = False
        try:
            locked = db.acquire_named_lock(lock_name, timeout_seconds=lock_timeout)
            if not locked:
                logger.warning(
                    f"⚠️等待用户{user_key}预约应用预热锁超时，将先重载会话再尝试准备登录态"
                )
                try:
                    sess = rt.manager.load(user_key, validate=False)
                    if (
                        sess is not None
                        and not force_jump
                        and self._jump_to_booking_app_checked(
                            rt, user_key, force=False, verify=True
                        )
                    ):
                        logger.info(f"✅用户{user_key}已复用其他任务写回的预约应用登录态")
                        return
                except Exception as exc:
                    logger.warning(f"⚠️复用用户{user_key}预约应用登录态失败：{exc}")
            else:
                logger.info(f"🔐用户{user_key}预约应用预热锁已获得")

            if (
                force_jump
                and not force_relogin
                and self._try_reuse_recent_booking_app_jump(rt, user_key)
            ):
                return

            self._ensure_booking_app_ready_unlocked(
                rt,
                user_key,
                force_relogin=force_relogin,
                force_jump=force_jump,
                max_mfa_wait_seconds=max_mfa_wait_seconds,
                probe_online=probe_online,
                fast_auth=fast_auth,
            )
            if force_jump:
                self._mark_booking_app_jump_ready(user_key)
        finally:
            if locked:
                db.release_named_lock(lock_name)
            db.close()

    def _ensure_booking_app_ready_unlocked(
        self,
        rt: LegacyRuntime,
        user_key: str,
        *,
        force_relogin: bool = False,
        force_jump: bool = False,
        max_mfa_wait_seconds: Optional[float] = None,
        probe_online: bool = False,
        fast_auth: bool = False,
    ) -> None:
        if not force_relogin and rt.manager.probe_booking_app_session(user_key):
            logger.info(f"✅用户{user_key}预约应用会话已就绪，跳过登录刷新")
            return

        self._ensure_login(
            rt, user_key, force_relogin=force_relogin,
            max_mfa_wait_seconds=max_mfa_wait_seconds,
            probe_online=probe_online,
            fast_auth=fast_auth,
        )

        jump_ok = False
        try:
            logger.info(
                f"🔁用户{user_key}开始预约应用跳转确认："
                f"force_jump={force_jump}, force_relogin={force_relogin}"
            )
            jump_ok = self._jump_to_booking_app_checked(
                rt,
                user_key,
                force=force_jump,
                verify=True,
            )
        except BookingAuthUnavailable:
            raise
        except Exception as exc:
            raise BookingAuthUnavailable(f"预约应用跳转失败（{type(exc).__name__}）") from None

        if jump_ok:
            return

        if rt.manager.get(user_key, validate=True) is not None:
            raise BookingAuthUnavailable("统一认证仍有效，预约应用会话未建立，请检查预约入口")

        logger.warning(
            f"⚠️用户{user_key}统一认证已失效，重新登录后进入预约应用"
        )

        self._ensure_login(
            rt, user_key, force_relogin=True,
            max_mfa_wait_seconds=max_mfa_wait_seconds,
            fast_auth=fast_auth,
        )
        try:
            jump_ok = self._jump_to_booking_app_checked(
                rt,
                user_key,
                force=True,
                verify=True,
            )
        except Exception as exc:
            raise RuntimeError(f"强制重登后进入预约应用异常：{exc}")

        if not jump_ok:
            raise RuntimeError("进入体育场馆预约应用失败，未建立预约子系统登录态")

    def _flatten_order_sync_rows(
        self, user_key: str, orders: Sequence[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        for order in orders or []:
            if not isinstance(order, dict):
                continue
            order_id = str(order.get("orderid") or "").strip()
            if not order_id:
                continue

            user = order.get("user") or {}
            order_details = order.get("orderdetail") or []
            if not isinstance(order_details, list):
                order_details = []

            for index, detail in enumerate(order_details or [None], start=1):
                detail = detail if isinstance(detail, dict) else {}
                detail_item_id = str(detail.get("id") or f"{order_id}:{index}").strip()
                dedup_key = (order_id, detail_item_id)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                service = detail.get("service") or {}
                stock = detail.get("stock") or {}
                stockdetail = detail.get("stockdetail") or {}

                target_day = (
                    _parse_date_safe(stock.get("s_date"))
                    or _parse_date_safe(order.get("stockDate"))
                    or _parse_date_safe(order.get("stockSDate"))
                )

                rows.append(
                    {
                        "user_key": user_key,
                        "order_id": order_id,
                        "order_detail_item_id": detail_item_id,
                        "order_status": _safe_int(order.get("status"), 0),
                        "order_status_text": _order_status_text(order.get("status")),
                        "merchant_name": str(order.get("mercname") or "").strip()
                        or None,
                        "service_id": str(
                            detail.get("serviceid") or service.get("id") or ""
                        ).strip()
                        or None,
                        "service_name": str(
                            service.get("name") or order.get("servicenames") or ""
                        ).strip()
                        or None,
                        "target_day": target_day,
                        "time_no": str(stock.get("time_no") or "").strip() or None,
                        "field_name": str(
                            stockdetail.get("sname")
                            or stockdetail.get("name")
                            or detail.get("display_name")
                            or ""
                        ).strip()
                        or None,
                        "order_created_at": _parse_dt(order.get("createdate")),
                        "order_success_at": _parse_dt(order.get("successdate")),
                        "pay_expire_at": _parse_dt(order.get("payexpdate")),
                        "price": _to_float_or_none(order.get("price")),
                        "detail_price": _to_float_or_none(detail.get("price")),
                        "user_name": str(user.get("name") or "").strip() or None,
                        "user_sno": str(user.get("sno") or "").strip() or None,
                        "stock_id": _safe_int(
                            detail.get("stockid") or stock.get("id") or 0
                        )
                        or None,
                        "stockdetail_id": _safe_int(detail.get("stockdetailid") or stockdetail.get("id") or 0)
                        or None,
                        "raw_order_json": json.dumps(
                            order, ensure_ascii=False, default=_json_default
                        ),
                        "raw_detail_json": json.dumps(
                            detail, ensure_ascii=False, default=_json_default
                        ),
                    }
                )

        return rows

    def sync_user_orders(
        self,
        user_key: str,
        *,
        force_relogin: bool = False,
        page_size: int = 10,
        max_pages: int = 3,
    ) -> Dict[str, Any]:
        all_orders: List[Dict[str, Any]] = []
        flat_rows: List[Dict[str, Any]] = []

        with self.runtime() as rt:
            self._ensure_booking_app_ready(
                rt,
                user_key,
                force_relogin=force_relogin,
                force_jump=True,
                probe_online=True,
            )

            headers = {
                "Accept": "application/json, text/plain, */*",
                "X-Requested-With": _cfg(
                    self.config, "COURT_X_REQUESTED_WITH", "com.supwisdom.xjtu"
                ),
                "Referer": f"{_cfg(self.config, 'XJTU_APP_HOST', 'http://202.117.17.144:8080').rstrip('/')}/web/order/orderlist.html",
            }

            def _fetch_page(session, page: int):
                return session.get(
                    Urls.RESULT_URL.value,
                    params={
                        "page": page,
                        "rows": page_size,
                        "status": "",
                        "iscomment": "",
                        "stockSDate": "",
                        "stockEDate": "",
                    },
                    headers=headers,
                    allow_redirects=True,
                    timeout=(1.0, 5.0),
                )

            def _is_session_lost(response, text: str) -> bool:
                """会话失效检测：searchorder 应返回 JSON 数组；
                若返回登录页 HTML 或认证链重定向，说明预约子系统登录态已失效，
                需要重登重建（否则会天天在固定时刻静默失败）。"""
                final_url = str(getattr(response, "url", "") or "")
                if (
                    "login.xjtu.edu.cn" in final_url
                    or "org.xjtu.edu.cn/openplatform/oauth" in final_url
                ):
                    return True
                head = text.lstrip()[:400].lower()
                return head.startswith("<!doctype html") or "<html" in head[:120]

            session = rt.manager.get(user_key, validate=False)
            if session is None:
                raise RuntimeError(f"用户 {user_key} 没有可用会话，无法同步订单")

            relogin_attempted = False
            for page in range(1, max_pages + 1):
                response = _fetch_page(session, page)
                response.encoding = "utf-8"
                text = str(getattr(response, "text", "") or "")
                if _is_session_lost(response, text):
                    if not relogin_attempted:
                        # 会话已失效：强制重登重建预约应用登录态后重试一次，
                        # 避免"searchorder 返回 HTML 登录页"被当成 JSON 解析失败直接放弃。
                        logger.warning(
                            f"⚠️同步订单时检测到会话失效（返回登录页/认证链重定向），"
                            f"触发强制重登后重试：user={user_key}"
                        )
                        relogin_attempted = True
                        self._ensure_booking_app_ready(
                            rt,
                            user_key,
                            force_relogin=True,
                            force_jump=True,
                        )
                        session = rt.manager.get(user_key, validate=False)
                        if session is None:
                            raise RuntimeError(
                                f"用户 {user_key} 重登后仍没有可用会话，无法同步订单"
                            )
                        response = _fetch_page(session, page)
                        response.encoding = "utf-8"
                        text = str(getattr(response, "text", "") or "")
                        if _is_session_lost(response, text):
                            raise RuntimeError(
                                f"同步订单失败：重登重建预约应用登录态后，searchorder 仍返回登录页/认证链，"
                                f"HTTP={response.status_code}，片段={(text or '')[:120]}"
                            )
                    else:
                        raise RuntimeError(
                            f"同步订单失败：searchorder 返回登录页/认证链（会话失效），"
                            f"重登后仍无法解析，HTTP={response.status_code}，片段={(text or '')[:120]}"
                        )

                try:
                    payload = response.json()
                except Exception as exc:
                    raise RuntimeError(
                        f"同步订单失败：无法解析 searchorder 返回值，HTTP={response.status_code}，片段={(text or '')[:180]}"
                    ) from exc

                if not isinstance(payload, list):
                    raise RuntimeError("同步订单失败：searchorder 接口未返回数组")

                all_orders.extend(payload)
                flat_rows.extend(self._flatten_order_sync_rows(user_key, payload))

                if len(payload) < page_size:
                    break

        db = Database(self.config)
        reconciled: List[Dict[str, Any]] = []
        reconciliation_ok = True
        try:
            saved = db.upsert_user_order_sync_rows(user_key, flat_rows)
            # 幽灵成功校正：订单里存在的场次，若对应任务被判过失败，纠正为 SUCCESS。
            try:
                reconciled = db.reconcile_booked_slots_with_jobs(
                    user_key, window_days=5
                )
            except Exception as exc:
                reconciliation_ok = False
                logger.warning(
                    f"⚠️订单同步后任务状态校正异常（不影响入库）：user={user_key}, error={exc}"
                )
        finally:
            db.close()

        message = f"订单同步完成：读取 {len(all_orders)} 条订单、解析 {len(flat_rows)} 条场次明细"
        if not reconciliation_ok:
            message += "，订单已保存，预约任务关联仍待核对"
        if reconciled:
            message += f"；校正 {len(reconciled)} 个误判任务为成功"
        return {
            "ok": True,
            "orders": len(all_orders),
            "details": len(flat_rows),
            "saved": int(saved or 0),
            "reconciliation_ok": reconciliation_ok,
            "reconciled": len(reconciled),
            "reconciled_jobs": reconciled,
            "message": message,
        }

    def fetch_venues(
        self, user_key: str, force_relogin: bool = False
    ) -> Dict[str, Any]:
        with self.runtime() as rt:
            self._ensure_booking_app_ready(
                rt,
                user_key,
                force_relogin=force_relogin,
                force_jump=False,
                probe_online=True,
            )
            venues = rt.manager.get_courts(
                user_key=user_key, random_choice=False, save=True
            )
            return {
                "ok": bool(venues),
                "count": len(venues or []),
                "message": (
                    f"获取场馆成功，共 {len(venues or [])} 个"
                    if venues
                    else "未获取到场馆数据"
                ),
            }

    @staticmethod
    def _read_slot_ids(venue, day, *, client=requests):
        url = Urls.FIELD_URL.value
        response = client.get(url, params={"serviceid": venue, "s_date": day},
                              timeout=(1, 2), allow_redirects=False)
        if response.status_code in (301, 302, 303, 307, 308):
            # Never forward a session to Location or log its query string.
            location = response.headers.get("Location")
            kind = "missing"
            if isinstance(location, str) and location:
                try:
                    target = urlsplit(urljoin(url, location))
                    if target.hostname in ("login.xjtu.edu.cn", "org.xjtu.edu.cn"):
                        kind = "login"
                    elif target.netloc == urlsplit(url).netloc:
                        kind = "login" if "/login/" in target.path else "same_site"
                    else:
                        kind = "external"
                except ValueError:
                    kind = "invalid"
            return None, f"HTTP_{response.status_code}_{kind}"
        if response.status_code != 200:
            return None, f"HTTP_{response.status_code}"
        try:
            data = response.json()
        except ValueError:
            return None, "invalid_json"
        if not isinstance(data, dict) or str(data.get("result")) != "1":
            return None, "business_error"
        if not isinstance(data.get("object"), list):
            return None, "invalid_structure"
        if not data["object"]:
            return None, "empty_list"
        slots = set()
        for item in data["object"]:
            if not isinstance(item, dict) or not isinstance(item.get("stock"), dict):
                continue
            stock = item["stock"]
            if (str(stock.get("serviceid")) == venue and stock.get("s_date") == day
                    and item.get("id") and item.get("stockid") and item.get("sname") and stock.get("time_no")):
                slots.add((str(item["id"]), str(item["stockid"]), stock["time_no"], item["sname"]))
        return (slots, "ok") if slots else (None, "no_valid_slots")

    def check_frozen_slots(self, payload, diagnostics=None):
        """Read-only preflight. Never write to field_slot or the saved task."""
        candidates = (payload.get("_creation_snapshot") or {}).get("candidates") or []
        if not candidates:
            return "legacy"
        venue, day = str(payload["court_id"]), str(payload["target_day"])
        account = str(payload.get("user_key") or "")
        use_session = bool(account and diagnostics and diagnostics.get("session_check"))
        key = (venue, day, account if use_session else None)
        with self._slot_fetch_locks[hash(key) % len(self._slot_fetch_locks)]:
            now = pytime.monotonic()
            with self._slot_check_lock:
                self._slot_checks = {k:v for k,v in self._slot_checks.items()
                                     if now - v[0] < (180 if v[1] else 3)}
                cached = self._slot_checks.get(key)
            if cached:
                _, slots, reason = cached
            else:
                try:
                    if use_session:
                        # Retry the same read-only endpoint in the owner's existing
                        # session. Do not reauthenticate, persist or share the response.
                        with self.runtime() as rt:
                            session = rt.manager.load(account, validate=False)
                            if session is None:
                                slots, reason = None, "no_session"
                            else:
                                slots, reason = self._read_slot_ids(venue, day, client=session)
                    else:
                        slots, reason = self._read_slot_ids(venue, day)
                except requests.RequestException as error:
                    slots, reason = None, type(error).__name__
                with self._slot_check_lock:
                    self._slot_checks[key] = (pytime.monotonic(), slots, reason)
            if diagnostics is not None:
                diagnostics.update(redirect=reason.startswith("HTTP_30"),
                                   reason=reason, cached=bool(cached), count=len(slots or ()),
                                   elapsed_ms=round((pytime.monotonic()-now)*1000, 1))
        if not slots:
            return "unavailable"
        return "matched" if all(
            str(f.get("target_day")) == day and
            (str(f.get("field_id")), str(f.get("stock_id")), f.get("time_no"), f.get("display_name")) in slots
            for f in candidates) else "mismatch"

    def _slot_verified(self, venue, day, field, stock_id, account=None):
        """A missing preflight is distinct from a positive ID mismatch."""
        for owner in (account, None):
            cached = self._slot_checks.get((str(venue), str(day), owner))
            if cached and cached[1] and pytime.monotonic() - cached[0] < 180:
                return (str(field.field_id), str(stock_id), field.time_no, field.display_name) in cached[1]
        return None

    def fetch_fields_for_day(
        self,
        *,
        user_key: str,
        venue_id: int,
        target_day: str,
        force_relogin: bool = False,
        retry_window_seconds: int = 60,
        min_interval: float = 8.0,
        max_interval: float = 15.0,
        cache_only: bool = False,
    ) -> Dict[str, Any]:
        def _load_cached_rows(rt: LegacyRuntime) -> List[Dict[str, Any]]:
            try:
                return list(
                    rt.field_store.load_all_raw(
                        day=_parse_date(target_day),
                        service_id=int(venue_id),
                    )
                    or []
                )
            except Exception as exc:
                logger.warning(
                    f"⚠️读取数据库场次缓存失败：venue_id={venue_id}, "
                    f"target_day={target_day}, error={exc}"
                )
                return []

        end_time = self._now() + timedelta(seconds=retry_window_seconds)
        with self.runtime() as rt:
            if cache_only:
                cached_rows = _load_cached_rows(rt)
                if cached_rows:
                    return {
                        "ok": True,
                        "count": len(cached_rows),
                        "source": "database_cache",
                        "message": f"已从数据库读取 {len(cached_rows)} 条场次，缓存校验阶段未访问网络",
                    }
                return {
                    "ok": False,
                    "count": 0,
                    "source": "database_cache",
                    "message": "数据库中没有该日期场次缓存，缓存校验阶段未访问网络",
                }

            self._ensure_booking_app_ready(
                rt,
                user_key,
                force_relogin=force_relogin,
                force_jump=False,
                probe_online=True,
            )
            last_count = 0
            while self._now() <= end_time:
                fields = rt.manager.get_fields(
                    user_key,
                    target_day,
                    venue_id,
                    save=True,
                    use_cache=False,
                )
                if fields:
                    last_count = len(fields)
                    return {
                        "ok": True,
                        "count": last_count,
                        "source": "network",
                        "message": f"已获取并写入 {last_count} 条场次",
                    }
                import time as _time

                _time.sleep(
                    min_interval
                    if min_interval == max_interval
                    else max(min_interval, min(max_interval, min_interval + 1.5))
                )
            return {
                "ok": False,
                "count": last_count,
                "message": "预取窗口结束，未获取到场次数据",
            }

    @staticmethod
    def _field_exclusion_key(field: Field, stock_id: Optional[int] = None) -> Any:
        """候选排除键：必须 (field_id, stock_id) 联合唯一。

        同一时段下多个场地可能共享同一个 stock_id（学校的库存池按"时段"
        而非"场地"建池），因此仅用 stock_id 作排除键会把同池的其它场地
        一并排除，导致候选列表被清空、误报"候选场次已全部尝试完毕"。
        """
        fid = getattr(field, "field_id", None)
        if fid is None:
            fid = ""
        sid = stock_id if stock_id is not None else LegacyBookingBridge._field_stock_id(field)
        return (str(fid), int(sid) if sid is not None else 0)

    @staticmethod
    def _field_stock_id(field: Field) -> Optional[int]:
        if field.stock is not None and field.stock.stock_id is not None:
            return int(field.stock.stock_id)

        if field.stock_id is not None:
            return int(field.stock_id)

        return None

    @staticmethod
    def _parse_field_priority(payload: Dict[str, Any]) -> List[int]:
        """
        解析“候选场地优先级”。

        兼容：
        - 3,4,2,1
        - 3，4，2，1
        - 3号场,4号场
        """
        raw = str(payload.get("field_priority") or "").strip()
        if not raw:
            return []

        result: List[int] = []
        seen: set[int] = set()
        for item in raw.replace("，", ",").split(","):
            item = item.strip()
            if not item:
                continue

            m = re.search(r"\d+", item)
            if not m:
                continue

            num = int(m.group())
            if num not in seen:
                result.append(num)
                seen.add(num)

        return result

    @staticmethod
    def _parse_field_ids(payload: Dict[str, Any]) -> List[str]:
        """解析矩阵多选提交的唯一场地 ID 队列。"""
        raw = payload.get("field_ids")
        if isinstance(raw, str):
            items = raw.replace("，", ",").split(",")
        elif isinstance(raw, list):
            items = raw
        else:
            items = [raw]

        result: List[str] = []
        seen: set[str] = set()
        for item in items:
            field_id = str(item or "").strip()
            if field_id and field_id not in seen:
                result.append(field_id)
                seen.add(field_id)
        return result

    @staticmethod
    def _use_priority_as_candidate_set(payload: Dict[str, Any]) -> bool:
        """判断 field_priority 是完整候选集合，还是仅作为排序提示。

        矩阵多选提交时必须把用户勾选的场地作为完整集合；此时未勾选的场地
        不能因为系统默认顺序而追加到队尾。
        """
        return bool(payload.get("field_priority_only"))

    @staticmethod
    def _field_candidate_num(field: Field) -> Optional[int]:
        """
        只从真正可能表示“场地编号”的字段里取编号：
        code_name -> display_name -> num
        不再从 field_id 猜编号，避免主键数字误伤优先级匹配。
        """
        # 部分场馆所有候选的 num 都固定为 1，真正可读的序号在 code_name 里。
        # 因此这里必须先看 code_name，再退回 display_name，最后才用 num。
        for val in (field.code_name, field.display_name):
            m = re.search(r"\d+", str(val or ""))
            if m:
                return int(m.group())

        if field.num is not None:
            try:
                return int(field.num)
            except (TypeError, ValueError):
                pass

        return None

    @staticmethod
    def _has_specific_field_selector(payload: Dict[str, Any]) -> bool:
        """用户是否指定了具体场地。没指定时，允许按候选队列自动切换。"""
        for key in ("field_id", "display_name", "code_name", "num"):
            val = payload.get(key)
            if val is not None and str(val).strip() != "":
                return True

        return False

    def _is_candidate_task(self, payload):
        return (payload.get("task_kind") == "candidate"
                or bool(payload.get("candidate_time_groups"))
                or len(self._parse_field_ids(payload)) > 1
                or bool(payload.get("field_priority_only") and self._parse_field_priority(payload)))

    def _within_selection(self, payload, field):
        """Intersect the frozen queue with explicit IDs and time groups, never expand it."""
        if field.service_id != int(payload["court_id"]) or str(field.day) != str(payload["target_day"]):
            return False
        ids = self._parse_field_ids(payload)
        if ids and field.field_id not in ids:
            return False
        groups = payload.get("candidate_time_groups")
        if groups:
            if not isinstance(groups, list) or not any(
                isinstance(group, dict) and group.get("time_no") == field.time_no
                and field.field_id in self._parse_field_ids(group) for group in groups
            ):
                return False
        elif field.time_no != str(payload["time_no"]).strip():
            return False
        if self._has_specific_field_selector(payload):
            for key, value in (("field_id", field.field_id), ("display_name", field.display_name),
                               ("code_name", field.code_name), ("num", field.num)):
                selected = str(payload.get(key) or "").strip()
                if selected and selected != str(value):
                    return False
        if not ids and not groups and (payload.get("field_priority_only") or self._is_candidate_task(payload)):
            priority = self._parse_field_priority(payload)
            if priority:
                return self._field_candidate_num(field) in priority
            return bool((payload.get("_creation_snapshot") or {}).get("candidates"))
        return True

    def _load_target_fields_from_db(
        self,
        rt: LegacyRuntime,
        payload: Dict[str, Any],
        *,
        excluded_stock_ids: Optional[set[int]] = None,
        execution: bool = False,
    ) -> List[Field]:
        snapshot = payload.get("_creation_snapshot")
        if execution and "_creation_snapshot" in payload:
            if not isinstance(snapshot, dict) or not isinstance(snapshot.get("candidates"), list):
                return []
            fields = []
            seen = set()
            for item in snapshot["candidates"]:
                if not isinstance(item, dict):
                    continue
                if (str(item.get("target_day")) != str(payload["target_day"])
                        or not item.get("field_id") or not item.get("stock_id")
                        or not item.get("time_no")):
                    continue
                field = Field.from_dict({
                    "id": item["field_id"], "stockid": item["stock_id"],
                    "name": item.get("code_name"), "sname": item.get("display_name"),
                    "num": item.get("num"), "status": item.get("field_status"),
                    "stock": {"id": item["stock_id"], "serviceid": payload["court_id"],
                              "s_date": item["target_day"], "time_no": item["time_no"],
                              "status": item.get("stock_status")},
                })
                key = self._field_exclusion_key(field)
                if (self._within_selection(payload, field) and key not in seen
                        and key not in (excluded_stock_ids or set())):
                    fields.append(field)
                    seen.add(key)
            return fields
        # 老任务没有快照：只从本地缓存恢复 ID，不联网、不再按余量剔除。
        raw_rows = rt.field_store.load_all_raw(
            day=_parse_date(payload["target_day"]), service_id=int(payload["court_id"])
        )
        selected = self._select_target_fields_from_rows(
            raw_rows, payload, excluded_stock_ids=excluded_stock_ids, only_available=not execution)
        return [f for f in selected if self._within_selection(payload, f)] if execution else selected

    def _select_target_fields_from_rows(
        self, raw_rows: Sequence[Dict[str, Any]], payload: Dict[str, Any],
        *, excluded_stock_ids: Optional[set[int]] = None, only_available: bool = True,
    ) -> List[Field]:
        target_day = _parse_date(payload["target_day"])
        time_no = str(payload["time_no"]).strip()
        fields = [Field.from_dict(i) for i in raw_rows if isinstance(i, dict)]
        if not fields:
            return []

        raw_groups = payload.get("candidate_time_groups")
        if isinstance(raw_groups, list) and raw_groups:
            selected_fields: List[Field] = []
            selected_keys: set[tuple[str, str]] = set()
            global_field_id_index = {
                value: index for index, value in enumerate(self._parse_field_ids(payload))
            }
            for raw_group in raw_groups:
                if not isinstance(raw_group, dict):
                    continue
                group_time = str(raw_group.get("time_no") or "").strip()
                group_ids = self._parse_field_ids(raw_group)
                if not group_time or not group_ids:
                    continue
                group_candidates = Field.fields_by_time(
                    fields, time_no=group_time, day=target_day, only_available=only_available
                )
                if excluded_stock_ids:
                    group_candidates = [
                        field
                        for field in group_candidates
                        if self._field_exclusion_key(field) not in excluded_stock_ids
                    ]
                field_id_index = {
                    value: index for index, value in enumerate(group_ids)
                }
                group_selected = [
                    field
                    for field in group_candidates
                    if str(field.field_id or "") in field_id_index
                ]
                group_selected.sort(key=lambda field: field_id_index[str(field.field_id or "")])
                for field in group_selected:
                    key = (str(field.field_id or ""), str(field.time_no or ""))
                    if key in selected_keys:
                        continue
                    selected_keys.add(key)
                    selected_fields.append(field)
            if global_field_id_index:
                selected_fields.sort(
                    key=lambda field: global_field_id_index.get(
                        str(field.field_id or ""), len(global_field_id_index)
                    )
                )
            return selected_fields

        candidates = Field.fields_by_time(
            fields, time_no=time_no, day=target_day, only_available=only_available
        )
        if not candidates:
            return []

        excluded_stock_ids = excluded_stock_ids or set()
        if excluded_stock_ids:
            candidates = [
                f
                for f in candidates
                if self._field_exclusion_key(f) not in excluded_stock_ids
            ]

        field_id = (payload.get("field_id") or "").strip() or None
        display_name = (payload.get("display_name") or "").strip() or None
        code_name = (payload.get("code_name") or "").strip() or None
        num = payload.get("num")

        def matched(f: Field) -> bool:
            if field_id is not None and str(f.field_id) != field_id:
                return False

            if display_name is not None and str(f.display_name or "") != display_name:
                return False

            if code_name is not None and str(f.code_name or "") != code_name:
                return False

            if num is not None and str(num).strip() != "":
                try:
                    if int(f.num or -1) != int(num):
                        return False
                except (TypeError, ValueError):
                    return False

            return True

        field_ids = self._parse_field_ids(payload)
        if field_ids:
            field_id_index = {value: idx for idx, value in enumerate(field_ids)}
            selected = [
                f
                for f in candidates
                if str(f.field_id or "") in field_id_index
            ]
            selected.sort(
                key=lambda f: field_id_index[str(f.field_id or "")]
            )
            return selected

        priority = self._parse_field_priority(payload)
        if self._use_priority_as_candidate_set(payload) and not priority:
            return []
        if self._use_priority_as_candidate_set(payload) and priority:
            priority_index = {num: idx for idx, num in enumerate(priority)}
            priority_fields = [
                f
                for f in candidates
                if self._field_candidate_num(f) in priority_index
            ]
            priority_fields.sort(
                key=lambda f: priority_index[self._field_candidate_num(f)]
            )
            return priority_fields

        if self._has_specific_field_selector(payload):
            return [f for f in candidates if matched(f)]

        if priority:
            priority_index = {num: idx for idx, num in enumerate(priority)}

            grouped: Dict[int, List[Field]] = {}
            rest: List[Field] = []

            for f in candidates:
                field_num = self._field_candidate_num(f)
                idx = priority_index.get(field_num)
                if idx is None:
                    rest.append(f)
                else:
                    grouped.setdefault(idx, []).append(f)

            ordered: List[Field] = []
            for idx in range(len(priority)):
                ordered.extend(grouped.get(idx, []))

            ordered.extend(rest)
            candidates = ordered

        return candidates

    def _pick_target_field_from_db(
        self, rt: LegacyRuntime, payload: Dict[str, Any]
    ) -> Optional[Field]:
        """兼容旧调用：仍然只返回第一个候选。新抢场逻辑会使用候选队列。"""
        candidates = self._load_target_fields_from_db(rt, payload)
        return candidates[0] if candidates else None

    def creation_candidates(
        self, rows: Sequence[Dict[str, Any]], payload: Dict[str, Any]
    ) -> List[Field]:
        # 矩阵已传入具体场次时，只解析对应的 JSON，保留用户指定的全局顺序。
        ids = set(self._parse_field_ids(payload))
        raw_rows = [
            FieldStore._to_dict(row.get("raw_json")) for row in rows
            if not ids or "field_id" not in row or str(row["field_id"]) in ids
        ]
        candidates = self._select_target_fields_from_rows(raw_rows, payload)
        return [
            f for f in candidates if f.field_id and self._field_stock_id(f)
            and f.service_id == int(payload["court_id"])
        ]

    def summarize_booking_candidates(self, candidates: Sequence[Field]) -> Dict[str, Any]:
        preview = []
        for field in candidates[:8]:
            preview.append(
                {
                    "field_id": field.field_id,
                    "display_name": field.display_name,
                    "code_name": field.code_name,
                    "num": field.num,
                    "stock_id": self._field_stock_id(field),
                    # 余量信息来自最近一次学校场次同步（服务器返回数据）：
                    # 让用户在创建任务时就对候选竞争情况有预期。
                    "remain": field.remain,
                    "field_status": field.status,
                    "stock_status": (field.stock.status if field.stock else None),
                }
            )

        # 预览只展示前八项，同一库存池的余量只累计一次。
        remaining_by_stock = {self._field_stock_id(f): int(f.remain or 0) for f in candidates}
        total_remain = sum(remaining_by_stock.values())
        available_count = sum(1 for f in candidates if (f.remain or 0) > 0)
        message = (
            f"数据库缓存中找到 {len(candidates)} 个候选场次"
            f"（共余量 {total_remain}，有余量场次 {available_count}/{len(candidates)}）"
            if candidates
            else "数据库缓存中没有找到匹配的候选场次"
        )

        return {
            "ok": bool(candidates),
            "count": len(candidates),
            "source": "database_cache",
            "network_fetch": False,
            "preview": preview,
            "total_remain": total_remain,
            "available_count": available_count,
            "message": message,
        }

    def prewarm_booking_auth(
        self,
        payload: Dict[str, Any],
        *,
        max_mfa_wait_seconds: float = 30.0,
    ) -> Dict[str, Any]:
        """Warm the booking-app session before the critical 08:40 window."""
        user_key = str(payload["user_key"])
        booking_job_id = _safe_int(payload.get("_booking_job_id"), 0) or None
        with self.runtime() as rt:
            self._ensure_booking_app_ready(
                rt,
                user_key,
                force_relogin=False,
                force_jump=True,
                max_mfa_wait_seconds=max_mfa_wait_seconds,
                probe_online=False,
                fast_auth=True,
            )
        return {
            "ok": True,
            "user_key": user_key,
            "booking_job_id": booking_job_id,
            "message": "预约应用会话预热完成",
        }

    def book_payload(
        self, payload: Dict[str, Any], immediate: bool = False
    ) -> Dict[str, Any]:
        payload = dict(payload)
        coordinator_id = _safe_int(payload.get("_booking_job_id")) or id(payload)
        with BOOKING_COORDINATOR.booking_slot(
            str(payload["user_key"]), coordinator_id,
            int(payload["court_id"]), _parse_date(payload["target_day"]), str(payload["time_no"]),
        ) as (stop, _):
            return self._book_registered_payload(payload, immediate, stop, coordinator_id)

    def _book_registered_payload(
        self, payload: Dict[str, Any], immediate: bool, coordinator_stop: threading.Event,
        coordinator_id: int,
    ) -> Dict[str, Any]:
        user_key = str(payload["user_key"])
        court_id = int(payload["court_id"])
        target_day = _parse_date(payload["target_day"])
        advance_day = int(payload["advance_day"])
        open_day = target_day - timedelta(days=advance_day)
        specified_field = self._has_specific_field_selector(payload)
        booking_job_id = _safe_int(payload.get("_booking_job_id"), 0) or None
        strategy_profile = self.analyze_booking_strategy_payload(payload)
        # Enforce the cap before allocating sessions or starting any lane threads.
        configured = _cfg(self.config, "BOOKING_MAX_PARALLEL_SUBMITTERS", MAX_BOOKING_LANES)
        requested = _safe_int(payload.get("parallel_submitters"), 1)
        parallel_submitters = max(1, min(requested, _safe_int(configured, 1), MAX_BOOKING_LANES))

        candidate_task = self._is_candidate_task(payload)
        rolling = (specified_field or candidate_task) and parallel_submitters > 1
        policy = OPENING_POLICY if rolling or candidate_task else LIVE_POLICY

        # 缓存配额可能过期，进行中任务也不等于已下单；由上游明确响应决定终态。

        tz = ZoneInfo(_cfg(self.config, "TZ_NAME", "Asia/Shanghai"))
        now_local = datetime.now(tz)

        loop_lead_seconds = max(
            0.0, float(_cfg(self.config, "BOOKING_LOOP_LEAD_SECONDS", 35.0))
        )
        if immediate:
            # 立即执行用于测试：立刻启动任务，但用模拟开放时间走正式抢场链路。
            immediate_open_delay_seconds = max(
                1.0,
                float(_cfg(self.config, "BOOKING_IMMEDIATE_OPEN_DELAY_SECONDS", 45.0)),
            )
            open_dt = now_local + timedelta(seconds=immediate_open_delay_seconds)
            start_dt = max(
                now_local - timedelta(seconds=1),
                open_dt - timedelta(seconds=loop_lead_seconds),
            )
        else:
            open_dt = datetime.combine(open_day, time(8, 40, 0), tzinfo=tz)
            start_dt = open_dt - timedelta(seconds=loop_lead_seconds)
        end_dt = open_dt + timedelta(milliseconds=policy.window_ms)
        # Wall time determines the scheduled opening. A backward clock step must not
        # extend the submission window indefinitely.
        deadline = pytime.monotonic() + max(0, (end_dt - now_local).total_seconds())

        self._set_runtime_snapshot(
            booking_job_id,
            {
                "active": True,
                "stage": "booting",
                "user_key": user_key,
                "court_id": court_id,
                "target_day": target_day.isoformat(),
                "time_no": str(payload.get("time_no") or ""),
                "immediate": immediate,
                "strategy_profile": strategy_profile.to_dict(),
                "parallel_submitters": parallel_submitters,
                "slot_source_mode": "database_cache_only_during_booking",
                "network_slot_refresh_during_booking": False,
                "attempt": 0,
                "booking_loop_start_at": start_dt.isoformat(),
                "immediate_simulated_open": bool(immediate),
            },
        )

        with self.runtime() as rt:
            rt.manager.clear_captcha_pool(user_key, reset_stats=True)
            try:
                logger.info(
                    "🔧抢场前置准备开始："
                    f"job_id={booking_job_id}, user={user_key}, "
                    f"loop_start={start_dt.isoformat()}, open={open_dt.isoformat()}"
                )
                # 抢场前置的验证码等待上限：绝不能让短信验证码把 8:40 黄金窗口吞掉。
                # 前置最晚必须在开窗前完成，否则提交会错过窗口；因此 MFA 等待最多
                # 容忍到 "loop_lead - 缓冲"，验证码在窗口前到达就继续，没到就快速失败，
                # 把"验证码卡 180 秒拖到 08:42 才失败"变成"开窗前快速暴露，留出重试/人工介入空间"。
                mfa_wait_cap = max(
                    5.0, float(loop_lead_seconds - 10.0)
                ) if not immediate else None
                self._ensure_booking_app_ready(
                    rt,
                    user_key,
                    force_relogin=bool(payload.get("force_relogin")),
                    force_jump=True,
                    max_mfa_wait_seconds=mfa_wait_cap,
                    probe_online=True,
                    fast_auth=True,
                )
                logger.info(
                    f"✅抢场前置准备完成：job_id={booking_job_id}, user={user_key}"
                )
            except Exception as exc:
                final = {
                    "ok": False,
                    "status": "FAILED",
                    "message": f"进入体育场馆预约应用失败：{exc}",
                    "result": None,
                    "attempts": 0,
                    "time_sep": 0.0,
                    "immediate": immediate,
                    "strategy_profile": strategy_profile.to_dict(),
                    "attempt_counters": {"login_expired": 0},
                    "captcha_pool": rt.manager.get_captcha_pool_snapshot(user_key),
                }
                self._set_runtime_snapshot(
                    booking_job_id,
                    {
                        "active": False,
                        "stage": "failed",
                        "attempt": 0,
                        "status": "FAILED",
                        "message": final["message"],
                        "strategy_profile": strategy_profile.to_dict(),
                        "captcha_pool": rt.manager.get_captcha_pool_snapshot(user_key),
                    },
                )
                return final

            # 开放点使用预约机本地时钟。网关时差仅作为诊断信息保留。
            time_sep = 0.0
            time_sync_ok = None
            school_clock_offset = None
            local_open_bias_seconds = max(
                0.0,
                float(_cfg(self.config, "BOOKING_LOCAL_OPEN_BIAS_SECONDS", 3.85)),
            )
            nominal_open_dt = open_dt
            early_send_reference = compute_local_effective_open(
                nominal_open_dt, local_open_bias_seconds,
            )

            def _server_now() -> datetime:
                return datetime.now(tz)

            def _next_submit_retry_wait(now_dt: datetime) -> float:
                elapsed = (now_dt - nominal_open_dt).total_seconds() * 1000
                # 等待所有通道返回后，从最后一个发出的通道起算间隔。
                batch = submission_trace[attempts_before_batch:]
                latest = max(batch, key=lambda entry: entry["dispatch_ms"], default=None)
                wait_ms = policy.retry_delay(elapsed, rounds, random.uniform,
                                                 last_dispatch_ms=latest["dispatch_ms"] if latest else None)
                if latest and now_dt < end_dt:
                    latest["retry_wait_ms"] = round(wait_ms, 1)
                return wait_ms / 1000

            def _update_runtime_snapshot(**extra: Any) -> None:
                snapshot = {
                    "active": True,
                    "user_key": user_key,
                    "court_id": court_id,
                    "target_day": target_day.isoformat(),
                    "time_no": str(payload.get("time_no") or ""),
                    "immediate": immediate,
                    "strategy_profile": strategy_profile.to_dict(),
                    "parallel_submitters": parallel_submitters,
                    "slot_source_mode": "database_cache_only_during_booking",
                    "network_slot_refresh_during_booking": False,
                    "time_control_source": "local_nominal_schedule",
                    "nominal_open_at": nominal_open_dt.isoformat(),
                    "school_clock_measured": False,
                    "time_sep": time_sep,
                    "time_sync_ok": time_sync_ok,
                    "school_clock_offset_ms": (
                        round(school_clock_offset * 1000.0)
                        if school_clock_offset is not None
                        else None
                    ),
                    "captcha_pool": rt.manager.get_captcha_pool_snapshot(user_key),
                }
                snapshot.update(extra)
                self._set_runtime_snapshot(booking_job_id, snapshot)

            attempt = 0
            last_result: Optional[BookingResult] = None
            excluded_stock_ids: set[int] = set()
            candidate_fields: List[Field] = []
            rounds = 0
            data_retry = False
            submission_trace = []
            relogin_done = False
            result_counters: Dict[str, int] = {
                "occupied": 0,
                "login_expired": 0,
                "null_result": 0,
                "captcha_unavailable": 0,
                "unknown": 0,
                "before_open_rejected": 0,
                "captcha_prefetch_error": 0,
                "missing_cached_candidates": 0,
            }
            selected_field_info: Optional[Dict[str, Any]] = None
            captcha_prefill_extra_seconds = float(
                _cfg(self.config, "CAPTCHA_PREFILL_EXTRA_SECONDS", 25.0)
            )
            captcha_prefill_max_lead_seconds = max(
                1.0,
                float(
                    _cfg(
                        self.config,
                        "CAPTCHA_PREFILL_MAX_LEAD_SECONDS",
                        12.0,
                    )
                ),
            )
            captcha_prefill_lead_seconds = min(
                max(
                    1.0,
                    float(strategy_profile.prefetch_lead_seconds)
                    + max(0.0, captcha_prefill_extra_seconds),
                ),
                captcha_prefill_max_lead_seconds,
            )
            early_submit_seconds = max(
                0.0, float(_cfg(self.config, "BOOKING_EARLY_SUBMIT_SECONDS", 5.0))
            )
            effective_submit_lead_seconds = min(
                max(0.0, float(strategy_profile.prefetch_lead_seconds)),
                early_submit_seconds,
            )
            # Preserve the early preparation schedule; limit only the POST lead.
            send_lead = min(local_open_bias_seconds + effective_submit_lead_seconds,
                            policy.lead_ms / 1000)
            submit_start_dt = nominal_open_dt - timedelta(seconds=send_lead)
            captcha_prefill_dt = early_send_reference - timedelta(
                seconds=captcha_prefill_lead_seconds
            )
            logger.info(
                "⏱️预约调度时间基准："
                f"job_id={booking_job_id}, user={user_key}, "
                f"nominal_open={nominal_open_dt.isoformat()}, "
                f"submit_start={submit_start_dt.isoformat()}, "
                f"send_lead_seconds={send_lead:.3f}, "
                "school_clock_measured=False"
            )
            captcha_pool_multiplier = parallel_submitters
            captcha_submit_reserve_per_lane = max(
                0, int(_cfg(self.config, "CAPTCHA_SUBMIT_RESERVE_PER_LANE", 4))
            )
            captcha_low_target = max(
                strategy_profile.captcha_low,
                strategy_profile.captcha_low * captcha_pool_multiplier,
            )
            captcha_high_target = max(
                captcha_low_target,
                (
                    strategy_profile.captcha_high
                    + captcha_submit_reserve_per_lane
                )
                * captcha_pool_multiplier,
            )
            captcha_prefill_done = False
            captcha_prefill_attempts = 0
            next_captcha_prefill_retry_at: Optional[datetime] = None
            attempt_lock = threading.Lock()
            captcha_realtime_refill_enabled = bool(
                _cfg(self.config, "CAPTCHA_REALTIME_REFILL_ENABLED", True)
            )
            captcha_realtime_refill_interval = max(
                0.05,
                float(_cfg(self.config, "CAPTCHA_REALTIME_REFILL_INTERVAL", 0.12)),
            )
            captcha_realtime_refill_trigger_ratio = min(
                1.0,
                max(
                    0.1,
                    float(
                        _cfg(
                            self.config,
                            "CAPTCHA_REALTIME_REFILL_TRIGGER_RATIO",
                            0.6,
                        )
                    ),
                ),
            )
            captcha_realtime_refill_low_target = max(
                captcha_low_target,
                int(captcha_high_target * captcha_realtime_refill_trigger_ratio + 0.999),
            )
            captcha_realtime_refill_batch_size = max(
                parallel_submitters,
                int(_cfg(self.config, "CAPTCHA_REALTIME_REFILL_BATCH_SIZE", 3)),
            )
            captcha_realtime_refill_threads = max(
                1, int(_cfg(self.config, "CAPTCHA_REALTIME_REFILL_THREADS", 2))
            )
            captcha_fill_semaphore = threading.BoundedSemaphore(
                captcha_realtime_refill_threads
            )
            captcha_refill_stop_event = threading.Event()
            captcha_refill_threads: List[threading.Thread] = []
            captcha_refill_start_lock = threading.Lock()
            lane_sessions = BookingLaneSessions(parallel_submitters)

            candidate_fields = self._load_target_fields_from_db(
                rt, payload, excluded_stock_ids=excluded_stock_ids, execution=True
            )
            logger.info(
                "🏸抢场阶段已从数据库缓存加载候选场次："
                f"job_id={booking_job_id}, user={user_key}, court_id={court_id}, "
                f"target_day={target_day.isoformat()}, time_no={payload.get('time_no')}, "
                f"candidates={len(candidate_fields)}, network_slot_refresh=False"
            )

            def _fill_captcha_pool_for_booking(
                stage: str,
                *,
                low_watermark: Optional[int] = None,
                high_watermark: Optional[int] = None,
                skip_if_busy: bool = False,
            ) -> Optional[Dict[str, Any]]:
                low = (
                    captcha_low_target
                    if low_watermark is None
                    else max(0, int(low_watermark))
                )
                high = (
                    captcha_high_target
                    if high_watermark is None
                    else max(low, int(high_watermark))
                )
                fill_lock_acquired = captcha_fill_semaphore.acquire(
                    blocking=not skip_if_busy
                )
                if not fill_lock_acquired:
                    return rt.manager.get_captcha_pool_snapshot(user_key)
                try:
                    before_snapshot = rt.manager.get_captcha_pool_snapshot(user_key)
                    before_pool_size = _safe_int(
                        (before_snapshot or {}).get("pool_size"), 0
                    )
                    prefill_started_at = _server_now()
                    logger.info(
                        "🧩验证码池预取开始："
                        f"job_id={booking_job_id}, user={user_key}, stage={stage}, "
                        f"before_pool={before_pool_size}, low={low}, high={high}, "
                        f"parallel_submitters={parallel_submitters}, "
                        f"max_age={strategy_profile.captcha_max_age_seconds:.1f}s, "
                        f"seconds_to_submit={(submit_start_dt - prefill_started_at).total_seconds():.3f}, "
                        f"seconds_to_open={(open_dt - prefill_started_at).total_seconds():.3f}"
                    )
                    prefill_t0 = pytime.perf_counter()
                    snapshot = rt.manager.fill_captcha_pool(
                        user_key,
                        low_watermark=low,
                        high_watermark=high,
                        max_age_seconds=strategy_profile.captcha_max_age_seconds,
                        clone_session=True,
                    )
                    prefill_elapsed = pytime.perf_counter() - prefill_t0
                    _update_runtime_snapshot(
                        stage=stage,
                        attempt=attempt,
                        captcha_pool=snapshot,
                        captcha_prefill_elapsed_seconds=round(prefill_elapsed, 3),
                    )
                    pool_size = _safe_int((snapshot or {}).get("pool_size"), 0)
                    stats = (snapshot or {}).get("captcha_stats") or {}
                    prefill_finished_at = _server_now()
                    logger.info(
                        "🧩验证码池预取完成："
                        f"job_id={booking_job_id}, user={user_key}, stage={stage}, "
                        f"duration={prefill_elapsed:.3f}s, before_pool={before_pool_size}, "
                        f"pool_size={pool_size}, low={low}, high={high}, "
                        f"parallel_submitters={parallel_submitters}, "
                        f"prefetched={_safe_int(stats.get('prefetched'), 0)}, "
                        f"hit={_safe_int(stats.get('hit'), 0)}, miss={_safe_int(stats.get('miss'), 0)}, "
                        f"seconds_to_submit={(submit_start_dt - prefill_finished_at).total_seconds():.3f}, "
                        f"seconds_to_open={(open_dt - prefill_finished_at).total_seconds():.3f}"
                    )
                    if pool_size < low:
                        logger.warning(
                            f"⚠️验证码池未达到最低水位：job_id={booking_job_id}, "
                            f"user={user_key}, stage={stage}, pool_size={pool_size}, "
                            f"low_watermark={low}"
                        )
                    return snapshot
                except Exception as exc:
                    result_counters["captcha_prefetch_error"] += 1
                    logger.warning(
                        f"⚠️验证码池预取失败：job_id={booking_job_id}, "
                        f"user={user_key}, stage={stage}, error={exc}",
                        exc_info=True,
                    )
                    _update_runtime_snapshot(
                        stage="captcha_pool_failed",
                        attempt=attempt,
                        last_captcha_error=str(exc),
                    )
                    return None
                finally:
                    captcha_fill_semaphore.release()

            def _realtime_captcha_refill_worker(worker_id: int) -> None:
                logger.info(
                    "🧩验证码池实时补充线程启动："
                    f"job_id={booking_job_id}, user={user_key}, "
                    f"worker_id={worker_id}/{captcha_realtime_refill_threads}, "
                    f"trigger_low={captcha_realtime_refill_low_target}, "
                    f"hard_low={captcha_low_target}, high={captcha_high_target}, "
                    f"batch_size={captcha_realtime_refill_batch_size}, "
                    f"interval={captcha_realtime_refill_interval:.3f}s"
                )
                while not captcha_refill_stop_event.is_set():
                    try:
                        snapshot = rt.manager.get_captcha_pool_snapshot(user_key)
                        pool_size = _safe_int((snapshot or {}).get("pool_size"), 0)
                        if pool_size < captcha_realtime_refill_low_target:
                            refill_low = min(
                                captcha_high_target,
                                pool_size + 1,
                            )
                            refill_high = min(
                                captcha_high_target,
                                max(refill_low, pool_size + captcha_realtime_refill_batch_size),
                            )
                            _fill_captcha_pool_for_booking(
                                f"realtime_captcha_refill#{worker_id}",
                                low_watermark=refill_low,
                                high_watermark=refill_high,
                                skip_if_busy=True,
                            )
                    except Exception as exc:
                        result_counters["captcha_prefetch_error"] += 1
                        logger.warning(
                            "⚠️验证码池实时补充异常："
                            f"job_id={booking_job_id}, user={user_key}, error={exc}",
                            exc_info=True,
                        )
                    captcha_refill_stop_event.wait(captcha_realtime_refill_interval)

                logger.info(
                    "🧩验证码池实时补充线程停止："
                    f"job_id={booking_job_id}, user={user_key}, "
                    f"worker_id={worker_id}/{captcha_realtime_refill_threads}"
                )

            def _start_realtime_captcha_refill() -> None:
                if not captcha_realtime_refill_enabled:
                    return
                with captcha_refill_start_lock:
                    captcha_refill_threads[:] = [
                        thread for thread in captcha_refill_threads if thread.is_alive()
                    ]
                    if len(captcha_refill_threads) >= captcha_realtime_refill_threads:
                        return
                    captcha_refill_stop_event.clear()
                    while len(captcha_refill_threads) < captcha_realtime_refill_threads:
                        worker_id = len(captcha_refill_threads) + 1
                        thread = threading.Thread(
                            target=_realtime_captcha_refill_worker,
                            args=(worker_id,),
                            name=f"booking-{booking_job_id}-captcha-refill-{worker_id}",
                            daemon=True,
                        )
                        captcha_refill_threads.append(thread)
                        thread.start()

            def _stop_realtime_captcha_refill() -> None:
                captcha_refill_stop_event.set()
                for thread in list(captcha_refill_threads):
                    if thread.is_alive():
                        thread.join(timeout=1.0)
                captcha_refill_threads.clear()

            def _finish_booking(final: Dict[str, Any]) -> Dict[str, Any]:
                final["submission_trace"] = sorted(submission_trace, key=lambda item: item["attempt"])
                final["rounds"] = rounds
                # 不在提交临界路径采样或等待网络。诊断不可用不能覆盖预约结果。
                try:
                    evidence = rt.manager.clock_observation()
                    if isinstance(evidence, dict):
                        final["http_clock"] = evidence
                except Exception:
                    logger.warning("无可用的 HTTP 时钟观测")
                _stop_realtime_captcha_refill()
                nonlocal heartbeat_db
                if heartbeat_db is not None:
                    try:
                        heartbeat_db.close()
                    except Exception:
                        pass
                    heartbeat_db = None
                return final

            _update_runtime_snapshot(
                stage="ready",
                attempt=0,
                candidate_queue_size=len(candidate_fields),
                excluded_stock_count=len(excluded_stock_ids),
                submit_start_at=submit_start_dt.isoformat(),
                open_at=open_dt.isoformat(),
                captcha_prefill_at=captcha_prefill_dt.isoformat(),
                parallel_submitters=parallel_submitters,
                captcha_low_target=captcha_low_target,
                captcha_high_target=captcha_high_target,
                captcha_submit_reserve_per_lane=captcha_submit_reserve_per_lane,
                captcha_realtime_refill_enabled=captcha_realtime_refill_enabled,
                captcha_realtime_refill_interval=captcha_realtime_refill_interval,
                captcha_realtime_refill_trigger_ratio=captcha_realtime_refill_trigger_ratio,
                captcha_realtime_refill_low_target=captcha_realtime_refill_low_target,
                captcha_realtime_refill_batch_size=captcha_realtime_refill_batch_size,
                captcha_realtime_refill_threads=captcha_realtime_refill_threads,
            )
            logger.info(
                "⏱️抢场提前提交窗口："
                f"job_id={booking_job_id}, submit_start={submit_start_dt.isoformat()}, "
                f"open={open_dt.isoformat()}, captcha_prefill={captcha_prefill_dt.isoformat()}, "
                f"lead_seconds={send_lead}, "
                f"strategy_prefetch_lead={strategy_profile.prefetch_lead_seconds}, "
                f"parallel_submitters={parallel_submitters}, "
                f"captcha_low_target={captcha_low_target}, captcha_high_target={captcha_high_target}, "
                f"captcha_submit_reserve_per_lane={captcha_submit_reserve_per_lane}, "
                f"captcha_realtime_refill_enabled={captcha_realtime_refill_enabled}, "
                f"captcha_realtime_refill_interval={captcha_realtime_refill_interval:.3f}, "
                f"captcha_realtime_refill_low_target={captcha_realtime_refill_low_target}, "
                f"captcha_realtime_refill_batch_size={captcha_realtime_refill_batch_size}, "
                f"captcha_realtime_refill_threads={captcha_realtime_refill_threads}, "
                f"time_control=local_clock, time_sep={time_sep:.3f}, "
                f"immediate_simulated_open={bool(immediate)}"
            )
            if captcha_realtime_refill_enabled and _server_now() >= captcha_prefill_dt:
                _start_realtime_captcha_refill()
                captcha_prefill_done = True
                snapshot = rt.manager.get_captcha_pool_snapshot(user_key)
                pool_size = _safe_int((snapshot or {}).get("pool_size"), 0)
                _update_runtime_snapshot(
                    stage="realtime_captcha_refill_started",
                    attempt=attempt,
                    captcha_pool=snapshot,
                )
                logger.info(
                    "🧩验证码池预取交由实时补充线程："
                    f"job_id={booking_job_id}, user={user_key}, pool_size={pool_size}, "
                    f"trigger_low={captcha_realtime_refill_low_target}, "
                    f"high={captcha_high_target}, "
                    f"batch_size={captcha_realtime_refill_batch_size}, "
                    f"threads={captcha_realtime_refill_threads}, "
                    "submit_thread_wait=False"
                )
            else:
                logger.info(
                    "🧩验证码预取延后到新鲜窗口："
                    f"job_id={booking_job_id}, user={user_key}, "
                    f"prefill_at={captcha_prefill_dt.isoformat()}, "
                    f"max_lead={captcha_prefill_max_lead_seconds:.1f}s"
                )

            heartbeat_interval = max(
                10.0, float(_cfg(self.config, "BOOKING_HEARTBEAT_SECONDS", 20.0))
            )
            last_heartbeat_at: Optional[datetime] = None
            heartbeat_db: Optional[Database] = None

            def _booking_heartbeat() -> None:
                """热抢心跳：长时间重试/换候选/重登期间保持 updated_at 新鲜，
                避免主调度器把仍在正常工作的任务误判为卡死。
                惰性打开一个连接并在整个抢场期间复用，结束时关闭。"""
                nonlocal last_heartbeat_at, heartbeat_db
                now = _server_now()
                if (
                    booking_job_id is None
                    or (
                        last_heartbeat_at is not None
                        and (now - last_heartbeat_at).total_seconds()
                        < heartbeat_interval
                    )
                ):
                    return
                last_heartbeat_at = now
                try:
                    if heartbeat_db is None:
                        heartbeat_db = Database(self.config)
                    heartbeat_db.heartbeat_booking_job(
                        booking_job_id,
                        f"抢场进行中 attempt={attempt}",
                    )
                except Exception:
                    logger.warning(
                        f"⚠️心跳写入失败（忽略，不影响抢场）：job_id={booking_job_id}"
                    )

            try:
                try:
                    lane_sessions.rebuild(rt.manager.get(user_key, validate=False))
                except Exception:
                    logger.exception(
                        f"预约提交连接初始化失败：job_id={booking_job_id}, user={user_key}"
                    )
                    final = {
                        "ok": False, "status": "FAILED",
                        "message": "预约提交连接初始化失败，未发送预约请求",
                        "result": None, "attempts": 0, "time_sep": time_sep,
                        "immediate": immediate, "strategy_profile": strategy_profile.to_dict(),
                        "attempt_counters": dict(result_counters),
                        "captcha_pool": rt.manager.get_captcha_pool_snapshot(user_key),
                    }
                    _update_runtime_snapshot(active=False, stage="failed", status="FAILED",
                                             message=final["message"])
                    return _finish_booking(final)
                while True:
                    now_dt = _server_now()
                    # Keep blocking heartbeat writes outside the final handoff to the transport.
                    if not (-0.25 <= (now_dt - submit_start_dt).total_seconds() <= 0.25):
                        _booking_heartbeat()

                    # 跨 job 协同：兄弟 job 成功（时段重叠）或当日配额耗尽时，
                    # 协调器会 set coordinator_stop，本 job 立即优雅退出，
                    # 不再发出任何注定失败的请求。
                    if coordinator_stop.is_set():
                        logger.info(
                            f"🛑协同停止：job_id={booking_job_id}, user={user_key} "
                            f"因兄弟 job 成功或当日配额耗尽而终止（不发无效请求）"
                        )
                        final = {
                            "ok": False,
                            "status": "FINISHED",
                            "message": "同账号其他任务已成功或当日配额已满，本任务协同停止",
                            "result": asdict(last_result) if last_result else None,
                            "attempts": attempt,
                            "time_sep": time_sep,
                            "immediate": immediate,
                            "strategy_profile": strategy_profile.to_dict(),
                            "attempt_counters": dict(result_counters),
                            "captcha_pool": rt.manager.get_captcha_pool_snapshot(user_key),
                        }
                        self._set_runtime_snapshot(
                            booking_job_id,
                            {
                                "active": False,
                                "stage": "finished",
                                "attempt": attempt,
                                "status": "FINISHED",
                                "message": final["message"],
                            },
                        )
                        return _finish_booking(final)

                    if now_dt < start_dt and pytime.monotonic() < deadline:
                        import time as _time
    
                        _update_runtime_snapshot(
                            stage="waiting_open_window", attempt=attempt
                        )
                        _time.sleep(min((start_dt - now_dt).total_seconds(), 1.0))
                        continue
    
                    if (
                        not captcha_prefill_done
                        and now_dt >= captcha_prefill_dt
                        and (
                            next_captcha_prefill_retry_at is None
                            or now_dt >= next_captcha_prefill_retry_at
                        )
                    ):
                        if captcha_realtime_refill_enabled:
                            # 11-18 复盘：同步取满 60 个验证码耗时约 13s，把主循环
                            # 卡到开窗后 1.5~2.6s 才首发。改为只启动后台补码线程，
                            # 主循环不等待，按 submit_start_dt 准时提交。
                            _start_realtime_captcha_refill()
                            captcha_prefill_done = True
                            logger.info(
                                "🧩验证码池预取交由实时补充线程："
                                f"job_id={booking_job_id}, user={user_key}, "
                                f"trigger_low={captcha_realtime_refill_low_target}, "
                                f"high={captcha_high_target}, "
                                f"threads={captcha_realtime_refill_threads}, "
                                f"seconds_to_submit={(submit_start_dt - now_dt).total_seconds():.3f}, "
                                "submit_thread_wait=False"
                            )
                        else:
                            captcha_prefill_attempts += 1
                            snapshot = _fill_captcha_pool_for_booking(
                                "prefilling_captcha_pool"
                            )
                            pool_size = _safe_int((snapshot or {}).get("pool_size"), 0)
                            captcha_prefill_done = pool_size >= captcha_low_target
                            if not captcha_prefill_done:
                                next_captcha_prefill_retry_at = now_dt + timedelta(seconds=0.6)
                                if captcha_prefill_attempts >= 3:
                                    captcha_prefill_done = True
                            _start_realtime_captcha_refill()
    
                    now_dt = _server_now()
                    if now_dt >= end_dt or pytime.monotonic() >= deadline:
                        status, message = self._booking_status_from_result(last_result)
                        if last_result is None:
                            status, message = "FAILED", "抢场窗口结束，未获得有效结果"
    
                        final = {
                            "ok": status == "SUCCESS",
                            "status": status,
                            "message": message,
                            "result": asdict(last_result) if last_result else None,
                            "attempts": attempt,
                            "time_sep": time_sep,
                            "immediate": immediate,
                            "strategy_profile": strategy_profile.to_dict(),
                            "attempt_counters": dict(result_counters),
                            "captcha_pool": rt.manager.get_captcha_pool_snapshot(user_key),
                        }
                        if selected_field_info:
                            final["selected_field"] = selected_field_info
                        self._set_runtime_snapshot(
                            booking_job_id,
                            {
                                "active": False,
                                "stage": "finished",
                                "attempt": attempt,
                                "status": status,
                                "message": message,
                                "selected_field": selected_field_info,
                                "captcha_pool": rt.manager.get_captcha_pool_snapshot(
                                    user_key
                                ),
                                "strategy_profile": strategy_profile.to_dict(),
                            },
                        )
                        return _finish_booking(final)
    
                    if not candidate_fields:
                        if excluded_stock_ids:
                            result_counters["candidates_exhausted"] = len(excluded_stock_ids)
                            errors = sum(t["response"] == "data_rejected" for t in submission_trace)
                            message = (f"已尝试全部 {len(excluded_stock_ids)} 个候选，共提交 {attempt} 次。"
                                       f"{result_counters['occupied']} 个场次已被预订，收到 {errors} 次数据错误。")
                        else:
                            result_counters["missing_cached_candidates"] += 1
                            message = "未找到符合原选择的场次，未向其他场地提交。"
                        final = {
                            "ok": False,
                            "status": "FAILED",
                            "message": message,
                            "result": asdict(last_result) if last_result else None,
                            "attempts": attempt,
                            "time_sep": time_sep,
                            "immediate": immediate,
                            "strategy_profile": strategy_profile.to_dict(),
                            "attempt_counters": dict(result_counters),
                            "captcha_pool": rt.manager.get_captcha_pool_snapshot(user_key),
                        }
                        logger.warning(
                            f"⚠️{message}：job_id={booking_job_id}, user={user_key}, "
                            f"court_id={court_id}, target_day={target_day.isoformat()}, "
                            f"time_no={payload.get('time_no')}, excluded_stock_count={len(excluded_stock_ids)}"
                        )
                        _update_runtime_snapshot(
                            stage="failed",
                            attempt=attempt,
                            active=False,
                            status="FAILED",
                            message=message,
                            excluded_stock_count=len(excluded_stock_ids),
                            candidate_queue_size=0,
                        )
                        return _finish_booking(final)
    
                    if now_dt < submit_start_dt:
                        import time as _time
    
                        _update_runtime_snapshot(
                            stage="waiting_submit_window",
                            attempt=attempt,
                            candidate_queue_size=len(candidate_fields),
                            excluded_stock_count=len(excluded_stock_ids),
                        )
                        _time.sleep(
                            min(
                                max((submit_start_dt - _server_now()).total_seconds(), 0.0),
                                0.25,
                            )
                        )
                        continue
    
                    target_field = candidate_fields[0]
                    stock_id = self._field_stock_id(target_field)
                    if stock_id is None:
                        candidate_fields.pop(0)
                        continue
    
                    selected_field_info = {
                        "field_id": target_field.field_id,
                        "display_name": target_field.display_name,
                        "code_name": target_field.code_name,
                        "num": target_field.num,
                        "stock_id": stock_id,
                        "time_no": target_field.time_no,
                    }
    
                    _start_realtime_captcha_refill()
    
                    needed_bundles = 1 if data_retry else parallel_submitters
                    pool_before_batch = rt.manager.get_captcha_pool_snapshot(user_key)
                    if _safe_int((pool_before_batch or {}).get("pool_size"), 0) < needed_bundles:
                        if captcha_realtime_refill_enabled:
                            logger.warning(
                                "⚠️提交窗口验证码不足，提交线程不等待补池："
                                f"job_id={booking_job_id}, user={user_key}, "
                                f"pool_size={_safe_int((pool_before_batch or {}).get('pool_size'), 0)}, "
                                f"needed={needed_bundles}, parallel_submitters={parallel_submitters}"
                            )
                        else:
                            _fill_captcha_pool_for_booking(
                                "submit_batch_captcha_topup",
                                low_watermark=needed_bundles,
                                high_watermark=needed_bundles,
                            )
    
                    selected_field_info["submitted_at"] = _server_now().replace(tzinfo=None, microsecond=0).isoformat(" ")
                    submit_stop_event = threading.Event()
                    success_seen = threading.Event()
                    # coordinator_stop 已在主循环前注册(见上)
                    attempts_before_batch = attempt
                    lane_results: List[Dict[str, Any]] = []
                    lane_results_lock = threading.Lock()
    
                    def _submit_once(lane_id: int, lane_round: int):
                        nonlocal attempt
                        if submit_stop_event.is_set() or coordinator_stop.is_set():
                            return

                        bundle = rt.manager.acquire_captcha_bundle(
                            user_key,
                            max_age_seconds=strategy_profile.captcha_max_age_seconds,
                            prefer_newest=True,
                        )
                        if bundle is None:
                            with lane_results_lock:
                                lane_results.append(
                                    {
                                        "lane_id": lane_id,
                                        "result": None,
                                        "message": "缺少可用预取验证码",
                                    }
                                )
                            return
    
                        session_override = lane_sessions.get(lane_id)
                        submit_now_dt = _server_now()
                        delta_ms = (submit_now_dt - nominal_open_dt).total_seconds() * 1000
                        if (submit_stop_event.is_set() or coordinator_stop.is_set()
                                or submit_now_dt < submit_start_dt or pytime.monotonic() >= deadline
                                or not policy.can_send(delta_ms)):
                            rt.manager.release_captcha_bundle(user_key, bundle)
                            return
                        with attempt_lock:
                            if submit_stop_event.is_set() or coordinator_stop.is_set():
                                rt.manager.release_captcha_bundle(user_key, bundle)
                                return
                            attempt += 1
                            lane_attempt = attempt
                        started = pytime.perf_counter()
                        transport = {}
                        pay_timeout = (policy.connect_ms / 1000, policy.read_ms / 1000)
                        try:
                            raw = rt.manager.pay_field(
                                user_key,
                                court_id,
                                target_field.field_id,
                                stock_id,
                                do_jump=False,
                                captcha_bundle=bundle,
                                session_override=session_override,
                                pay_timeout=pay_timeout, transport=transport,
                            )
                        except Exception as exc:
                            # The call crossed the transport boundary. Only a connection timeout
                            # establishes that no request body was sent.
                            kind = "ConnectTimeout" if isinstance(exc, requests.exceptions.ConnectTimeout) else "LostReceipt"
                            raw = BookingResult.from_dict({"result": "0", "message": "__network_error__:" + kind})
                        lane_result = self._normalize_booking_result(raw)
                        if lane_result is None and raw != (None, "100"):
                            lane_result = BookingResult.from_dict({"result": "0", "message": "__network_error__:InvalidReceipt"})
                        original_message = self._result_message(lane_result).rstrip("！!。")
                        if (lane_result is not None and not self._is_terminal_result(lane_result)
                                and not self._is_data_rejection(lane_result)
                                and not self._is_before_booking_window_result(lane_result)
                                and not self._is_login_expired_result(lane_result)
                                and not self._is_network_error_result(lane_result)):
                            reason = {"验证码有误": "VerificationRejected",
                                      "网络有误，请稍后重新预定": "ServerNetworkError"}.get(
                                          original_message, "UnknownReceipt")
                            lane_result = BookingResult.from_dict({"result": "0", "message": "__network_error__:" + reason})
                        lane_message = self._result_message(lane_result)
                        terminal = self._is_terminal_result(lane_result)
                        login = self._is_login_expired_result(lane_result)
                        early = self._is_before_booking_window_result(lane_result)
                        trace = {
                            **transport, "attempt": lane_attempt, "lane": lane_id, "round": lane_round,
                            "field": target_field.display_name, "time_no": target_field.time_no,
                            "field_id": str(target_field.field_id), "stock_id": stock_id,
                            "data_retry": data_retry,
                            "dispatch_ms": round(delta_ms, 2),
                            "duration_ms": round((pytime.perf_counter() - started) * 1000, 2),
                            "response": self._booking_status_from_result(lane_result)[0]
                            if terminal else ("data_rejected" if self._is_data_rejection(lane_result) else
                                              "early" if early else "login" if login else
                                              "connect" if lane_result else "not_sent"),
                        }
                        with attempt_lock:
                            if self._is_occupied_result(lane_result) and not self._is_success_result(lane_result):
                                trace["reason"] = "已被预订"
                            elif original_message in {"验证码有误", "网络有误，请稍后重新预定",
                                                       "同时段已订相同类型场地", "当天预定数量超过限制",
                                                       "数据有误，请重新预定", "未支付"}:
                                trace["reason"] = original_message
                            if self._is_network_error_result(lane_result):
                                trace["error_type"] = lane_message.split(":", 1)[-1][:64]
                            submission_trace.append(trace)
                            if terminal or login:
                                submit_stop_event.set()
                        if trace["response"] == "SUCCESS":
                            success_seen.set()
                            # Stop overlapping work as soon as success arrives. Still drain all
                            # in-flight replies before closing sessions or saving the result.
                            try:
                                BOOKING_COORDINATOR.on_success(user_key, coordinator_id, target_field.time_no)
                            except Exception as exc:
                                logger.warning(f"同账号任务联动失败，保留成功回执：{type(exc).__name__}")
                        return lane_result, lane_message, trace

                    def _submit_lane(lane_id: int) -> None:
                        # One owner per session. Never wait on another lane's response
                        # to launch this lane or to retry a definite pre-send failure.
                        lane_round = rounds + 1
                        due = submit_start_dt
                        if rolling and not rounds:
                            offset = lane_offset_ms(lane_id, send_lead * 1000)
                            due = nominal_open_dt + timedelta(milliseconds=offset)
                        while not (submit_stop_event.is_set() or coordinator_stop.is_set()):
                            remaining = (due - _server_now()).total_seconds()
                            if remaining > 0:
                                if due >= end_dt or pytime.monotonic() >= deadline:
                                    return
                                if submit_stop_event.wait(min(remaining, 0.1)):
                                    return
                                continue
                            item = _submit_once(lane_id, lane_round)
                            if item is None:
                                return
                            reply, message, trace = item
                            if data_retry or not rolling or trace["response"] not in ("early", "connect"):
                                with lane_results_lock:
                                    lane_results.append({"lane_id": lane_id, "result": reply, "message": message})
                                return
                            # Wait until after the initial stagger before recycling a slot.
                            now = _server_now()
                            elapsed = (now - nominal_open_dt).total_seconds() * 1000
                            wait = policy.retry_delay(elapsed, lane_round, random.uniform,
                                                      last_dispatch_ms=trace["dispatch_ms"])
                            due = max(now + timedelta(milliseconds=wait),
                                      nominal_open_dt + timedelta(milliseconds=(parallel_submitters + lane_id - 2) * policy.retry_ms))
                            trace["retry_wait_ms"] = round((due - now).total_seconds() * 1000, 2)
                            if due >= end_dt or pytime.monotonic() >= deadline:
                                with lane_results_lock:
                                    lane_results.append({"lane_id": lane_id, "result": reply, "message": message})
                                return
                            with lane_results_lock:
                                key = "before_open_rejected" if trace["response"] == "early" else "network_error"
                                result_counters[key] = result_counters.get(key, 0) + 1
                            lane_round += 1

                    if data_retry or parallel_submitters <= 1:
                        _submit_lane(1)
                    else:
                        threads = [
                            threading.Thread(
                                target=_submit_lane,
                                args=(lane_id,),
                                name=f"booking-{booking_job_id}-lane-{lane_id}",
                                daemon=True,
                            )
                            for lane_id in range(1, parallel_submitters + 1)
                        ]
                        for thread in threads:
                            thread.start()
                        # Publish a provisional receipt while slow peers drain. Never
                        # finish the job or release sessions before all workers return.
                        announced = False
                        for thread in threads:
                            while thread.is_alive():
                                thread.join(timeout=0.1)
                                if booking_job_id and success_seen.is_set() and not announced and thread.is_alive():
                                    announced = True
                                    try:
                                        if heartbeat_db is None:
                                            heartbeat_db = Database(self.config)
                                        heartbeat_db.heartbeat_booking_job(
                                            booking_job_id, "已收到下单回执，正在汇总，请留意支付状态")
                                    except Exception as error:
                                        logger.warning(f"回执进度更新失败 {type(error).__name__}")
    
                    if not lane_results:
                        result = None
                    else:
                        lane_results.sort(key=self._lane_result_rank)
                        result = lane_results[0].get("result")
    
                        if parallel_submitters > 1:
                            logger.info(
                                "🧵并发提交结果汇总："
                                f"job_id={booking_job_id}, field_id={target_field.field_id}, "
                                f"stock_id={stock_id}, parallel_submitters={parallel_submitters}, "
                                f"results={[{'lane': i.get('lane_id'), 'message': i.get('message')} for i in lane_results]}"
                            )
    
                    if result is None and lane_results:
                        logger.warning(
                            "⚠️本轮提交没有拿到有效预约结果："
                            f"job_id={booking_job_id}, field_id={target_field.field_id}, "
                            f"stock_id={stock_id}, parallel_submitters={parallel_submitters}, "
                            f"results={[{'lane': i.get('lane_id'), 'message': i.get('message')} for i in lane_results]}"
                        )
    
                    if result is None and attempt == attempts_before_batch:
                        # 没有发出 POST（例如暂时缺码）不消耗空回执预算，也不丢弃候选。
                        result_counters["captcha_unavailable"] += 1
                        _update_runtime_snapshot(stage="waiting_captcha", attempt=attempt)
                        pytime.sleep(0.05)
                        continue

                    rounds = max((r["round"] for r in submission_trace[attempts_before_batch:]),
                                 default=rounds + 1)
                    last_result = result
                    result_message = self._result_message(result)
    
                    rejected = self._is_data_rejection(result)
                    if rejected:
                        batch = submission_trace[attempts_before_batch:]
                        verified = self._slot_verified(court_id, target_day, target_field, stock_id, user_key)
                        # Execution candidates from a saved snapshot have already been
                        # intersected with the user's exact field/time selection. An
                        # unavailable preflight is not evidence of changed identifiers.
                        frozen = bool((payload.get("_creation_snapshot") or {}).get("candidates"))
                        eligible = verified or (verified is None and frozen)
                        result_counters["data_rejected"] = result_counters.get("data_rejected", 0) + 1
                        all_rejected = (batch and len(batch) == attempt - attempts_before_batch
                                        and all(t["response"] == "data_rejected" for t in batch))
                        if (not data_retry and eligible and (specified_field or candidate_task)
                                and all_rejected):
                            retry_at = max(nominal_open_dt, _server_now() + timedelta(milliseconds=250))
                            if retry_at < end_dt:
                                data_retry = True
                                batch[-1]["retry_basis"] = "verified" if verified else "snapshot"
                                wait = max(0, (retry_at - _server_now()).total_seconds())
                                batch[-1]["retry_wait_ms"] = round(wait * 1000, 2)
                                pytime.sleep(wait)
                                continue
                        if (candidate_task and not specified_field and all_rejected
                                and (data_retry or not eligible)):
                            excluded_stock_ids.add(self._field_exclusion_key(target_field, stock_id))
                            candidate_fields.pop(0)
                            data_retry = False
                            continue

                    if self._is_login_expired_result(result):
                        result_counters["login_expired"] += 1
                        # 风控视角：抢场中途重登是高风险动作（新会话+立即高频提交）。
                        # USERNOTLOGINYET 偶发可能是网关抖动/并发会话竞争，先用轻量
                        # probe 确认登录态真的失效，再走重登；probe 通过则跳过重登
                        # 直接继续提交，减少不必要的重登暴露。
                        try:
                            _sess = rt.manager.get(user_key, validate=False)
                            _probe_ok = bool(
                                _sess is not None and _sess.probe_booking_app_login()
                            )
                        except Exception:
                            _probe_ok = False
                        if _probe_ok:
                            # Base auth is valid but a lane may carry stale response cookies.
                            # Rebuild isolated sessions only on this recovery path.
                            lane_sessions.rebuild(_sess)
                            logger.info(
                                "🟡收到未登录响应但 probe 校验登录态仍有效"
                                "（疑似网关抖动），跳过重登继续提交："
                                f"job_id={booking_job_id}, user={user_key}"
                            )
                            result_counters["login_expired_false_positive"] = (
                                result_counters.get("login_expired_false_positive", 0) + 1
                            )
                            import time as _time
                            _time.sleep(_next_submit_retry_wait(_server_now()))
                            continue
                        self._clear_booking_app_jump_ready(user_key)
                        if relogin_done:
                            final = {
                                "ok": False,
                                "status": "FAILED",
                                "message": "重登并重建预约应用登录态后，仍返回 USERNOTLOGINYET",
                                "result": asdict(result) if result else None,
                                "attempts": attempt,
                                "time_sep": time_sep,
                                "immediate": immediate,
                                "strategy_profile": strategy_profile.to_dict(),
                                "attempt_counters": dict(result_counters),
                                "captcha_pool": rt.manager.get_captcha_pool_snapshot(
                                    user_key
                                ),
                            }
                            if selected_field_info:
                                final["selected_field"] = selected_field_info
                            self._set_runtime_snapshot(
                                booking_job_id,
                                {
                                    "active": False,
                                    "stage": "failed",
                                    "attempt": attempt,
                                    "status": "FAILED",
                                    "message": final["message"],
                                    "selected_field": selected_field_info,
                                    "captcha_pool": rt.manager.get_captcha_pool_snapshot(
                                        user_key
                                    ),
                                    "strategy_profile": strategy_profile.to_dict(),
                                },
                            )
                            return _finish_booking(final)
    
                        relogin_done = True
    
                        try:
                            _stop_realtime_captcha_refill()
                            lane_sessions.close()
                            # 抢场中途重登：已经进入 8:40 窗口，验证码等待绝不能再拖满 180 秒。
                            # 最多容忍到抢场结束时刻（open+10s），否则直接快速失败，
                            # 避免"重登等验证码"把整个收尾阶段卡死。
                            relogin_mfa_cap = 20.0
                            if not immediate:
                                try:
                                    tz_now = datetime.now(
                                        ZoneInfo(_cfg(self.config, "TZ_NAME", "Asia/Shanghai"))
                                    )
                                    _open_dt = datetime.combine(
                                        tz_now.date(), time(8, 40, 0), tzinfo=tz_now.tzinfo
                                    )
                                    end_dt = _open_dt + timedelta(seconds=10)
                                    remain = (end_dt - tz_now).total_seconds()
                                    relogin_mfa_cap = max(10.0, remain)
                                except Exception:
                                    pass
                            self._ensure_booking_app_ready(
                                rt,
                                user_key,
                                force_relogin=True,
                                force_jump=True,
                                max_mfa_wait_seconds=relogin_mfa_cap,
                                fast_auth=True,
                            )
                            rt.manager.clear_captcha_pool(user_key, reset_stats=True)
                            lane_sessions.rebuild(rt.manager.get(user_key, validate=False))

                            _update_runtime_snapshot(
                                stage="relogin_done",
                                attempt=attempt,
                                last_result_message=result_message,
                            )
                            continue
    
                        except Exception as exc:
                            final = {
                                "ok": False,
                                "status": "FAILED",
                                "message": f"重登并重建预约应用登录态失败：{exc}",
                                "result": asdict(result) if result else None,
                                "attempts": attempt,
                                "time_sep": time_sep,
                                "immediate": immediate,
                                "strategy_profile": strategy_profile.to_dict(),
                                "attempt_counters": dict(result_counters),
                                "captcha_pool": rt.manager.get_captcha_pool_snapshot(
                                    user_key
                                ),
                            }
                            if selected_field_info:
                                final["selected_field"] = selected_field_info
                            self._set_runtime_snapshot(
                                booking_job_id,
                                {
                                    "active": False,
                                    "stage": "failed",
                                    "attempt": attempt,
                                    "status": "FAILED",
                                    "message": final["message"],
                                    "selected_field": selected_field_info,
                                    "captcha_pool": rt.manager.get_captcha_pool_snapshot(
                                        user_key
                                    ),
                                    "strategy_profile": strategy_profile.to_dict(),
                                },
                            )
                            return _finish_booking(final)
    
                    if self._is_before_booking_window_result(result):
                        result_counters["before_open_rejected"] += 1
                        now_for_wait = _server_now()
                        # 学校明确拒绝提前提交时，按名义开放点而不是提前发送点退避。
                        seconds_to_open = (nominal_open_dt - now_for_wait).total_seconds()
                        wait_seconds = _next_submit_retry_wait(now_for_wait)
                        _update_runtime_snapshot(
                            stage="waiting_exact_open_after_early_reject",
                            attempt=attempt,
                            last_result_message=result_message,
                            seconds_to_open=seconds_to_open,
                            next_wait_seconds=wait_seconds,
                        )
                        import time as _time
    
                        if wait_seconds > 0:
                            _time.sleep(wait_seconds)
                        continue
    
                    if self._is_occupied_result(result) and not specified_field and not self._is_success_result(result):
                        result_counters["occupied"] += 1
                        # 2026-10-30 修复：只排除"这个场地的这个池"，
                        # 不能只记 stock_id —— 同一时段多个场地共享一个
                        # stock_id（实测 19:01 的场地1/2/3 都是 475591），
                        # 只记 stock_id 会把另外两个场地一起排除，
                        # 造成"候选场次已全部尝试完毕"的误判。
                        excluded_stock_ids.add(self._field_exclusion_key(target_field, stock_id))
                        candidate_fields.pop(0)
                        data_retry = False
                        _update_runtime_snapshot(
                            stage="switching_candidate",
                            attempt=attempt,
                            last_result_message=result_message,
                            excluded_stock_count=len(excluded_stock_ids),
                        )
                        continue
    
                    if rejected or self._is_terminal_result(result):
                        status, message = self._booking_status_from_result(result)
                        if rejected:
                            status, message = "FINISHED", "数据有误，请重新预定"
                        try:
                            if status != "SUCCESS" and "数量超过限制" in (message or ""):
                                BOOKING_COORDINATOR.on_quota_exhausted(
                                    user_key, court_id, target_day
                                )
                        except Exception as coord_exc:
                            logger.warning(
                                f"⚠️跨job协同钩子异常（不影响本任务收尾）：{coord_exc}"
                            )
                        final = {
                            "ok": status == "SUCCESS",
                            "status": status,
                            "message": message,
                            "result": asdict(result) if result else None,
                            "attempts": attempt,
                            "time_sep": time_sep,
                            "immediate": immediate,
                            "selected_field": selected_field_info,
                            "strategy_profile": strategy_profile.to_dict(),
                            "attempt_counters": dict(result_counters),
                            "captcha_pool": rt.manager.get_captcha_pool_snapshot(user_key),
                        }
                        self._set_runtime_snapshot(
                            booking_job_id,
                            {
                                "active": False,
                                "stage": "finished",
                                "attempt": attempt,
                                "status": status,
                                "message": message,
                                "selected_field": selected_field_info,
                                "captcha_pool": rt.manager.get_captcha_pool_snapshot(
                                    user_key
                                ),
                                "strategy_profile": strategy_profile.to_dict(),
                            },
                        )
                        return _finish_booking(final)
    
                    # Only known pre-send failures reach here. Lost receipts stopped above.
                    counter = "null_result" if result is None else "network_error"
                    result_counters[counter] = result_counters.get(counter, 0) + 1
                    _update_runtime_snapshot(stage="retry_current_candidate", attempt=attempt,
                                             last_result_message=result_message)
                    wait_seconds = _next_submit_retry_wait(_server_now())
                    if wait_seconds > 0:
                        pytime.sleep(wait_seconds)

            finally:
                # 无论循环正常结束还是抛出异常，都确保实时补码线程被停止、
                # 协调器注册被清理，避免异常路径泄漏后台线程/幽灵注册。
                _stop_realtime_captcha_refill()
                lane_sessions.close()
                if heartbeat_db is not None:
                    try:
                        heartbeat_db.close()
                    except Exception:
                        pass
                    heartbeat_db = None
# ---------------------------------------------------------------------------
# Web 调度器：对接 booking_job 表，并真正调用 LegacyBookingBridge
# ---------------------------------------------------------------------------


class BackgroundJobManager:
    def __init__(self, config: Dict[str, Any], bridge: LegacyBookingBridge):
        self.config = dict(config)
        self.bridge = bridge
        self.bridge.bind_config(config)
        self._scheduler_lock_file = None
        self.scheduler = None
        self.scheduler_enabled = self._acquire_scheduler_leadership()
        if not self.scheduler_enabled:
            logger.info("ℹ️当前进程不是调度主进程：后台抢场调度器不在本进程启动。")
            return

        total_workers = int(_cfg(config, "SCHEDULER_WORKERS", 24))
        hot_workers = int(
            _cfg(
                config, "SCHEDULER_HOT_WORKERS", max(4, min(12, total_workers // 2 or 1))
            )
        )
        self.scheduler = BackgroundScheduler(
            timezone=ZoneInfo(_cfg(config, "TZ_NAME", "Asia/Shanghai")),
            executors={
                "default": APSchedulerThreadPoolExecutor(max_workers=total_workers),
                "hot": APSchedulerThreadPoolExecutor(max_workers=hot_workers),
            },
            job_defaults={
                "coalesce": False,
                "max_instances": 1,
                "misfire_grace_time": 3600,
            },
        )
        self.scheduler.start()
        self.scheduler.add_job(self._check_due_payments, trigger="interval", seconds=60,
                               id="payment_deadlines", coalesce=True, max_instances=1)
        self._reschedule_pending_jobs()
        self.scheduler.add_job(
            self._reschedule_pending_jobs,
            trigger="interval",
            seconds=int(_cfg(config, "SCHEDULER_RECONCILE_SECONDS", 15)),
            id="reconcile_pending_booking_jobs",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )

    def _acquire_scheduler_leadership(self) -> bool:
        lock_path = str(
            _cfg(
                self.config,
                "SCHEDULER_LOCK_FILE",
                "/tmp/xjtucourtmaster_scheduler.lock",
            )
        )
        try:
            os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
            lock_file = open(lock_path, "w", encoding="utf-8")
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_file.seek(0)
            lock_file.truncate()
            lock_file.write(f"{os.getpid()}\n")
            lock_file.flush()
            self._scheduler_lock_file = lock_file
            return True
        except BlockingIOError:
            try:
                lock_file.close()
            except Exception:
                pass
            return False
        except Exception as exc:
            logger.warning(f"⚠️获取调度器进程锁失败，将不启动本进程调度器：{exc}")
            return False

    def _scheduler_active(self) -> bool:
        return bool(self.scheduler_enabled and self.scheduler is not None)

    def shutdown(self) -> None:
        try:
            if self.scheduler is not None:
                self.scheduler.shutdown(wait=False)
        except Exception:
            pass
        try:
            if self._scheduler_lock_file is not None:
                fcntl.flock(self._scheduler_lock_file.fileno(), fcntl.LOCK_UN)
                self._scheduler_lock_file.close()
        except Exception:
            pass

    def _db(self) -> Database:
        return Database(self.config)

    def _prepare_job_id(self, booking_job_id: int) -> str:
        return f"prepare_{booking_job_id}"

    def _booking_job_id(self, booking_job_id: int) -> str:
        return f"booking_{booking_job_id}"

    def _auth_warm_job_id(self, booking_job_id: int, lead_seconds: float) -> str:
        return f"auth_warm_{int(lead_seconds)}_{booking_job_id}"

    def _order_sync_job_id(self, booking_job_id: int) -> str:
        return f"order_sync_{booking_job_id}"

    def _auth_warm_leads(self):
        return {
            max(1.0, float(_cfg(self.config, "BOOKING_AUTH_PREWARM_LEAD_SECONDS", 600.0))),
            max(1.0, float(_cfg(self.config, "BOOKING_AUTH_CONFIRM_LEAD_SECONDS", 120.0))),
        }

    def _auth_warm_schedule(
        self, row: Dict[str, Any]
    ) -> List[Tuple[str, datetime, float]]:
        booking_run_at = _parse_dt(row.get("booking_run_at"))
        if not booking_run_at:
            return []
        tz = ZoneInfo(_cfg(self.config, "TZ_NAME", "Asia/Shanghai"))
        if booking_run_at.tzinfo is None:
            booking_run_at = booking_run_at.replace(tzinfo=tz)
        open_dt = datetime.combine(booking_run_at.date(), time(8, 40, 0), tzinfo=tz)
        leads = self._auth_warm_leads()
        return [
            (
                self._auth_warm_job_id(int(row["job_id"]), lead),
                open_dt - timedelta(seconds=lead),
                lead,
            )
            for lead in sorted(leads, reverse=True)
        ]

    def run_booking_auth_warm_job(
        self, booking_job_id: int, lead_seconds: float
    ) -> None:
        db = self._db()
        try:
            row = db.get_booking_job(booking_job_id)
            if not row:
                return
            status_raw = str(row.get("status_raw") or row.get("status") or "").upper()
            if status_raw not in {"SCHEDULED", "PREPARING", "PREPARED", "PREPARE_FAILED"}:
                return
            payload = dict(row.get("payload") or {})
            payload["_booking_job_id"] = int(booking_job_id)
            db.add_job_log(
                booking_job_id,
                "auth_warm",
                "INFO",
                f"开始提前确认预约应用会话：lead={int(lead_seconds)}s",
            )
            self.bridge.prewarm_booking_auth(
                payload,
                max_mfa_wait_seconds=30.0,
            )
            db.add_job_log(
                booking_job_id,
                "auth_warm",
                "INFO",
                f"预约应用会话已就绪：lead={int(lead_seconds)}s",
            )
            if lead_seconds == min(self._auth_warm_leads()) and lead_seconds >= 60:
                try:
                    self._check_slot_snapshot(db, row, booking_job_id, retry=False)
                except Exception as error:
                    logger.warning(f"场次校验异常，保留任务 job_id={booking_job_id} {type(error).__name__}")
        except Exception as exc:
            logger.warning(
                f"⚠️抢场前登录预热失败 job_id={booking_job_id}, "
                f"lead={int(lead_seconds)}s: {exc}"
            )
            try:
                db.add_job_log(
                    booking_job_id,
                    "auth_warm",
                    "WARNING",
                    f"登录预热失败，抢场时继续尝试：{exc}",
                )
            except Exception:
                pass
        finally:
            db.close()

    def _check_slot_snapshot(self, db, row, job_id, *, retry, session_check=False):
        tz = ZoneInfo(_cfg(self.config, "TZ_NAME", "Asia/Shanghai"))
        opening = datetime.combine(_parse_date(row["open_day"]), time(8, 40), tzinfo=tz)
        if (opening - datetime.now(tz)).total_seconds() < 45:
            return
        detail = {"retry": retry, "session_check": session_check}
        check = self.bridge.check_frozen_slots(row.get("payload") or {}, detail)
        detail["check"] = check
        ok = check == "matched"
        db.add_job_log(job_id, "slot_check", "INFO" if ok else "WARNING",
                       "场次编号校验一致" if ok else "场次未能核实，保留原任务及指定场地", detail)
        if (not retry and check == "unavailable" and self._scheduler_active()
                and detail.get("reason") not in {"HTTP_401", "HTTP_403", "HTTP_429"}
                and (opening - datetime.now(tz)).total_seconds() > 55):
            self.scheduler.add_job(self._retry_slot_check, trigger="date",
                                   run_date=datetime.now(tz) + timedelta(seconds=6),
                                   args=[job_id, bool(detail.get("redirect"))],
                                   id=f"slot_recheck_{job_id}", replace_existing=True)

    def _retry_slot_check(self, job_id, session_check=False):
        db = self._db()
        try:
            row = db.get_booking_job(job_id)
            if row and row.get("status_raw") in {"PREPARED", "PREPARE_FAILED", "SCHEDULED", "PREPARING"}:
                self._check_slot_snapshot(db, row, job_id, retry=True, session_check=session_check)
        except Exception as error:
            logger.warning(f"场次复查失败，原任务不变 job_id={job_id} {type(error).__name__}")
        finally:
            db.close()

    def _compute_order_sync_run_at(
        self, row: Optional[Dict[str, Any]] = None
    ) -> datetime:
        tz = ZoneInfo(_cfg(self.config, "TZ_NAME", "Asia/Shanghai"))
        now = datetime.now(tz)
        if (row or {}).get("status_raw") == "AWAITING_ORDER":
            # Use configurable delay to allow upstream order creation latency
            delay_seconds = _order_check_offsets(self.config)[0]
            return now + timedelta(seconds=delay_seconds)
        booking_dt = _parse_dt((row or {}).get("booking_run_at")) or now
        if booking_dt.tzinfo is None:
            booking_dt = booking_dt.replace(tzinfo=tz)
        scheduled = datetime.combine(booking_dt.date(), time(8, 50, 0), tzinfo=tz)
        if scheduled <= now + timedelta(seconds=5):
            scheduled = now + timedelta(seconds=60)
        return scheduled

    def schedule_order_sync_after_booking(
        self, booking_job_id: int, row: Optional[Dict[str, Any]] = None
    ) -> None:
        db = self._db()
        try:
            row = row or db.get_booking_job(booking_job_id)
            if not row:
                return
            run_at = self._compute_order_sync_run_at(row)
            if not self._scheduler_active():
                if row.get("status_raw") == "AWAITING_ORDER":
                    return  # Leader recovers pending confirmations from the database.
                delay = max((run_at - datetime.now(run_at.tzinfo)).total_seconds(), 5.0)
                timer = threading.Timer(delay, self.run_order_sync_job, args=[booking_job_id])
                timer.daemon = True
                timer.start()
                db.add_job_log(
                    booking_job_id,
                    "order_sync",
                    "INFO",
                    f"当前进程不是调度主进程，订单同步已用本进程延迟线程兜底：run_at={run_at}",
                    {"run_at": run_at.isoformat(), "fallback_thread": True},
                )
                return
            self.scheduler.add_job(
                self.run_order_sync_job,
                trigger="date",
                run_date=run_at,
                args=[booking_job_id],
                id=self._order_sync_job_id(booking_job_id),
                replace_existing=True,
            )
            db.add_job_log(
                booking_job_id,
                "order_sync",
                "INFO",
                f"订单同步任务已调度：run_at={run_at}",
                {"run_at": run_at.isoformat()},
            )
        finally:
            db.close()

    def _check_due_payments(self):
        tz = ZoneInfo(_cfg(self.config, "TZ_NAME", "Asia/Shanghai"))
        if time(8, 35) <= datetime.now(tz).time() < time(8, 42):
            return
        db = self._db()
        try:
            users = {}
            for row in db.due_payment_checks():
                users.setdefault(row["user_key"], []).append(row["job_id"])
            for user, ids in users.items():
                payments = {}
                try:
                    synced = self.bridge.sync_user_orders(user_key=user, force_relogin=False)
                    if synced.get("ok"):
                        payments = db.task_payments(user)
                except Exception as exc:
                    logger.warning(f"支付截止复查异常 {type(exc).__name__}")
                for job_id in ids:
                    item = payments.get(job_id) or {}
                    refreshed = bool(item.get("synced_at") and item.get("pay_expire_at")
                                     and item["synced_at"] >= item["pay_expire_at"])
                    db.add_job_log(job_id, "payment_check", "INFO" if refreshed else "WARNING",
                                   "支付截止后已同步订单" if refreshed else "暂未取得截止后的订单状态",
                                   {"order_status": item.get("order_status")})
        finally:
            db.close()

    def run_order_sync_job(self, booking_job_id: int) -> None:
        db = self._db()
        try:
            row = db.get_booking_job(booking_job_id)
            if not row:
                return
            user_key = str(row.get("user_key") or "").strip()
            payload = row.get("payload") or {}
            db.add_job_log(
                booking_job_id,
                "order_check_start" if row.get("status_raw") == "AWAITING_ORDER" else "order_sync",
                "INFO",
                "开始同步 showorderlist 订单记录",
                {"user_key": user_key},
            )
            result = self.bridge.sync_user_orders(
                user_key=user_key,
                force_relogin=bool(payload.get("force_relogin")),
            )
            if not result.get("ok"):
                raise RuntimeError(str(result.get("message") or "订单同步未完成"))
            if row.get("status_raw") == "AWAITING_ORDER":
                if not result.get("reconciliation_ok", True):
                    raise RuntimeError("订单已同步，但关联任务失败，等待下次核对")
                matched = any(str(item.get("job_id")) == str(booking_job_id)
                              for item in result.get("reconciled_jobs", []))
                db.add_job_log(booking_job_id, "order_check_done", "INFO",
                               "已关联本人订单" if matched else "本次同步未新增匹配订单",
                               {"matched": matched, "orders": result.get("orders", 0)})
            db.add_job_log(
                booking_job_id,
                "order_sync",
                "INFO",
                str(result.get("message") or "订单同步完成"),
                result,
            )
        except Exception as exc:
            logger.exception(f"订单同步执行失败 job_id={booking_job_id}: {exc}")
            try:
                db.add_job_log(booking_job_id, "order_sync", "ERROR", str(exc))
            except Exception:
                pass
        finally:
            db.close()

    def _reschedule_pending_jobs(self) -> None:
        if not self._scheduler_active():
            return
        db = self._db()
        try:
            tz = ZoneInfo(_cfg(self.config, "TZ_NAME", "Asia/Shanghai"))
            stale_seconds = max(60, int(_cfg(self.config, "BOOKING_STALE_SECONDS", 300)))
            stale_before = datetime.now(tz).replace(tzinfo=None) - timedelta(
                seconds=stale_seconds
            )
            stale_message = (
                f"抢场任务停留在 BOOKING 超过 {stale_seconds} 秒，已由主调度器自动标记失败"
            )
            db.mark_stale_booking_jobs_failed(stale_before, stale_message)

            now_local = datetime.now(tz).replace(tzinfo=None)
            late_grace_seconds = max(
                1, int(_cfg(self.config, "BOOKING_RESCHEDULE_LATE_GRACE_SECONDS", 60))
            )
            late_before = now_local - timedelta(seconds=late_grace_seconds)
            # Recover read-only confirmations after restart, including delayed upstream orders.
            # Use configurable retry strategy
            max_retries = max(1, int(_cfg(self.config, "ORDER_SYNC_MAX_RETRIES", 5)))
            retry_intervals = _order_check_offsets(self.config)
            max_retries = min(max_retries, len(retry_intervals))

            for pending in db._fetchall(
                """SELECT j.job_id, j.last_booking_at,
                          (SELECT COUNT(*) FROM booking_job_log l WHERE l.job_id=j.job_id
                           AND l.stage IN ('order_check', 'order_check_done')) AS checks
                   FROM booking_job j WHERE j.status='AWAITING_ORDER'""",
            ):
                checks = int(pending["checks"])
                finished = _parse_dt(pending["last_booking_at"])
                if not finished:
                    continue
                job_id = int(pending["job_id"])
                sync_id = self._order_sync_job_id(job_id)
                
                # Give up after max_retries or 30 minutes absolute timeout
                if checks >= max_retries or now_local >= finished + timedelta(minutes=30):
                    message = (
                        f"自动订单核对已结束（{checks}次尝试），尚未确认匹配订单。"
                        "请在'我的场次'页面手动核对官方订单，勿直接视为预约失败。"
                    )
                    if db._execute(
                        "UPDATE booking_job SET status='ORDER_UNCONFIRMED', last_message=%s, "
                        "updated_at=CURRENT_TIMESTAMP WHERE job_id=%s AND status='AWAITING_ORDER'",
                        (message, job_id),
                    ):
                        db.add_job_log(job_id, "order_sync", "WARNING", message)
                    continue
                
                if self.scheduler.get_job(sync_id) is None:
                    delay_seconds = retry_intervals[checks]
                    due = max(now_local, finished + timedelta(seconds=delay_seconds))
                    self.scheduler.add_job(self.run_order_sync_job, trigger="date", run_date=due.replace(tzinfo=tz),
                                           args=[job_id], id=sync_id, replace_existing=True)
            for row in db.list_pending_jobs_for_reschedule():
                booking_job_id = int(row["job_id"])
                status_raw = str(row.get("status") or "").upper()
                if status_raw == "BOOKING":
                    continue
                booking_run_at = _parse_dt(row.get("booking_run_at"))
                open_day = _parse_date_safe(row.get("open_day"))
                window_closed = (now_local > datetime.combine(open_day, time(8, 40, 10))
                                 if open_day else booking_run_at and booking_run_at < late_before)
                if window_closed:
                    db._execute(
                        "UPDATE booking_job SET status='FAILED', last_message=%s, updated_at=CURRENT_TIMESTAMP "
                        "WHERE job_id=%s AND status=%s",
                        ("任务已错过有效抢场窗口", booking_job_id, status_raw),
                    )
                    continue
                booking_missing = (
                    self.scheduler.get_job(self._booking_job_id(booking_job_id))
                    is None
                )
                prepare_missing = (
                    self.scheduler.get_job(self._prepare_job_id(booking_job_id))
                    is None
                )
                now_with_tz = datetime.now(tz)
                auth_warm_missing = any(
                    warm_run_at > now_with_tz
                    and self.scheduler.get_job(warm_job_id) is None
                    for warm_job_id, warm_run_at, _ in self._auth_warm_schedule(row)
                )
                skip_prepare = should_skip_prepare(
                    row.get("prepare_run_at"), row.get("booking_run_at")
                )
                should_prepare = status_raw in {"SCHEDULED", "PREPARING"}
                if booking_missing or (
                    prepare_missing and should_prepare and not skip_prepare
                ) or auth_warm_missing:
                    self.schedule_booking_pair(booking_job_id, row=row, quiet=True)
                    db.add_job_log(
                        booking_job_id,
                        "scheduler",
                        "INFO",
                        "主调度器已自动扫描接管任务："
                        f"booking_missing={booking_missing}, "
                        f"prepare_missing={prepare_missing}, "
                        f"auth_warm_missing={auth_warm_missing}, "
                        f"skip_prepare={skip_prepare}",
                    )
        finally:
            db.close()

    def schedule_booking_pair(
        self,
        booking_job_id: int,
        row: Optional[Dict[str, Any]] = None,
        *,
        quiet: bool = False,
    ) -> None:
        db = self._db()
        try:
            row = row or db.get_booking_job(booking_job_id)
            if not row:
                return
            if not self._scheduler_active():
                db.add_job_log(
                    booking_job_id,
                    "scheduler",
                    "INFO",
                    "当前进程不是调度主进程，任务已写入数据库，主调度器会自动扫描接管",
                )
                return
            prepare_run_at = _parse_dt(row.get("prepare_run_at"))
            booking_run_at = _parse_dt(row.get("booking_run_at"))
            payload = row.get("payload") or {}
            status_raw = str(row.get("status_raw") or row.get("status") or "").upper()
            strategy_profile = self.bridge.analyze_booking_strategy_payload(payload)
            booking_executor = strategy_profile.executor_name
            if not prepare_run_at or not booking_run_at:
                db.add_job_log(
                    booking_job_id,
                    "scheduler",
                    "ERROR",
                    "任务缺少 prepare_run_at 或 booking_run_at",
                )
                return
            skip_prepare = should_skip_prepare(prepare_run_at, booking_run_at)

            should_schedule_prepare = status_raw in {"SCHEDULED", "PREPARING"}

            if skip_prepare or not should_schedule_prepare:
                # 确保旧的 prepare job 被移除
                try:
                    self.scheduler.remove_job(self._prepare_job_id(booking_job_id))
                except JobLookupError:
                    pass

                if not quiet and skip_prepare:
                    db.add_job_log(
                        booking_job_id,
                        "scheduler",
                        "INFO",
                        f"缓存校验时间已推迟到抢场当天（prepare={prepare_run_at}, booking={booking_run_at}），已跳过校验，仅保留抢场任务",
                    )
                elif not quiet:
                    db.add_job_log(
                        booking_job_id,
                        "scheduler",
                        "INFO",
                        f"任务状态为 {status_raw}，不再重复调度缓存校验任务，仅保留抢场任务",
                    )
            else:
                self.scheduler.add_job(
                    self.run_prepare_job,
                    trigger="date",
                    run_date=prepare_run_at,
                    args=[booking_job_id],
                    id=self._prepare_job_id(booking_job_id),
                    replace_existing=True,
                )

            self.scheduler.add_job(
                self.run_booking_job,
                trigger="date",
                run_date=booking_run_at,
                args=[booking_job_id],
                id=self._booking_job_id(booking_job_id),
                replace_existing=True,
                executor=booking_executor,
            )

            tz = ZoneInfo(_cfg(self.config, "TZ_NAME", "Asia/Shanghai"))
            now = datetime.now(tz)
            for warm_job_id, warm_run_at, warm_lead in self._auth_warm_schedule(row):
                if warm_run_at <= now:
                    continue
                self.scheduler.add_job(
                    self.run_booking_auth_warm_job,
                    trigger="date",
                    run_date=warm_run_at,
                    args=[booking_job_id, warm_lead],
                    id=warm_job_id,
                    replace_existing=True,
                )

            if quiet:
                return

            if not skip_prepare:
                db.add_job_log(
                    booking_job_id,
                    "scheduler",
                    "INFO",
                    f"任务已调度：cache_check={prepare_run_at}, booking={booking_run_at}, tier={strategy_profile.tier}, executor={booking_executor}",
                )
            else:
                db.add_job_log(
                    booking_job_id,
                    "scheduler",
                    "INFO",
                    f"抢场任务执行器已选择：tier={strategy_profile.tier}, executor={booking_executor}",
                )
        finally:
            db.close()

    def trigger_booking_now(self, booking_job_id: int) -> None:
        db = self._db()
        try:
            row = db.get_booking_job(booking_job_id)
            if not row:
                raise ValueError(f"任务 {booking_job_id} 不存在")

            status_raw = str(row.get("status_raw") or row.get("status") or "").upper()

            if status_raw in ["BOOKING", "AWAITING_ORDER", "ORDER_UNCONFIRMED", "SUCCESS", "FINISHED", "FAILED", "CANCELLED"]:
                raise ValueError(f"任务当前状态为 {status_raw}，不能立即执行")

            tz = ZoneInfo(_cfg(self.config, "TZ_NAME", "Asia/Shanghai"))
            run_at = datetime.now(tz) + timedelta(seconds=1)

            if not self._scheduler_active():
                worker = threading.Thread(
                    target=self.run_booking_job,
                    args=(booking_job_id, True),
                    daemon=True,
                )
                worker.start()
                db.add_job_log(
                    booking_job_id,
                    "scheduler",
                    "INFO",
                    "当前进程不是调度主进程，已用本进程后台线程启动立即模拟抢场",
                    {
                        "immediate": True,
                        "run_at": run_at.isoformat(),
                        "mode": "simulated_booking",
                    },
                )
                return

            try:
                self.scheduler.remove_job(self._booking_job_id(booking_job_id))
            except JobLookupError:
                pass

            self.scheduler.add_job(
                self.run_booking_job,
                trigger="date",
                run_date=run_at,
                args=[booking_job_id, True],  # True 表示立即模拟正式抢场链路
                id=self._booking_job_id(booking_job_id),
                replace_existing=True,
                executor="hot",
            )

            db.add_job_log(
                booking_job_id,
                "scheduler",
                "INFO",
                f"任务已改为立即模拟抢场，启动时间={run_at}",
                {
                    "immediate": True,
                    "run_at": run_at.isoformat(),
                    "mode": "simulated_booking",
                },
            )
        finally:
            db.close()

    def cancel_booking_pair(self, booking_job_id: int, *, archived: bool = False) -> None:
        if not self._scheduler_active():
            if archived:
                return
            db = self._db()
            try:
                db.add_job_log(
                    booking_job_id,
                    "scheduler",
                    "INFO",
                    "当前进程不是调度主进程，取消状态已写入数据库后主调度器会自动跳过",
                )
            finally:
                db.close()
            return

        for jid in (
            self._prepare_job_id(booking_job_id),
            self._booking_job_id(booking_job_id),
            self._order_sync_job_id(booking_job_id),
            f"slot_recheck_{booking_job_id}",
            *(self._auth_warm_job_id(booking_job_id, lead) for lead in self._auth_warm_leads()),
        ):
            try:
                self.scheduler.remove_job(jid)
            except JobLookupError:
                pass
        if archived:
            return
        db = self._db()
        try:
            db.add_job_log(booking_job_id, "scheduler", "INFO", "任务已从调度器移除")
        finally:
            db.close()

    def run_prepare_job(self, booking_job_id: int) -> None:
        db = self._db()
        try:
            row = db.get_booking_job(booking_job_id)
            if not row:
                return
            status_raw = str(row.get("status_raw") or row.get("status") or "").upper()
            if status_raw not in {"SCHEDULED", "PREPARING"}:
                db.add_job_log(
                    booking_job_id,
                    "prepare",
                    "INFO",
                    f"任务状态为 {status_raw}，跳过重复缓存校验",
                )
                return
            prepare_run_at = row.get("prepare_run_at")
            booking_run_at = row.get("booking_run_at")

            if should_skip_prepare(prepare_run_at, booking_run_at):
                db.add_job_log(
                    booking_job_id,
                    "prepare",
                    "INFO",
                    f"缓存校验时间已推迟到抢场当天，跳过执行：prepare={prepare_run_at}, booking={booking_run_at}",
                )
                return
            if not row:
                return
            payload = row.get("payload") or {}
            if not db._execute(
                "UPDATE booking_job SET status='PREPARING', last_message=%s "
                "WHERE job_id=%s AND status IN ('SCHEDULED', 'PREPARING')",
                ("开始校验数据库缓存场次", booking_job_id),
            ) and status_raw != "PREPARING":
                return
            db.add_job_log(
                booking_job_id,
                "prepare",
                "INFO",
                "开始校验数据库缓存场次，不访问学校网络接口",
                payload,
            )
            result = self.bridge.fetch_fields_for_day(
                user_key=str(payload["user_key"]),
                venue_id=int(payload["court_id"]),
                target_day=str(payload["target_day"]),
                force_relogin=bool(payload.get("force_relogin")),
                cache_only=True,
            )
            if result.get("ok"):
                db.mark_prepare_run(
                    booking_job_id, str(result.get("message") or "缓存校验成功")
                )
                db.add_job_log(
                    booking_job_id,
                    "prepare",
                    "INFO",
                    str(result.get("message") or "缓存校验成功"),
                    result,
                )
            else:
                db.update_booking_job_status(
                    booking_job_id,
                    "PREPARE_FAILED",
                    str(result.get("message") or "缓存校验失败"),
                )
                db.add_job_log(
                    booking_job_id,
                    "prepare",
                    "WARNING",
                    str(result.get("message") or "缓存校验失败"),
                    result,
                )
        except Exception as exc:
            logger.exception(f"缓存校验任务执行失败 job_id={booking_job_id}: {exc}")
            try:
                db.update_booking_job_status(booking_job_id, "PREPARE_FAILED", str(exc))
                db.add_job_log(booking_job_id, "prepare", "ERROR", str(exc))
            except Exception:
                pass
        finally:
            db.close()

    def run_booking_job(self, booking_job_id: int, immediate: bool = False) -> None:
        db = self._db()
        row: Optional[Dict[str, Any]] = None
        claimed = False
        try:
            row = db.get_booking_job(booking_job_id)
            if not row:
                return

            start_message = "开始抢场（立即模拟正式链路）" if immediate else "开始抢场"

            # 原子抢占：只有第一个执行者能把任务从待执行状态切到 BOOKING
            claimed = db.try_start_booking_job(booking_job_id, start_message)
            if not claimed:
                db.add_job_log(
                    booking_job_id,
                    "booking",
                    "WARNING",
                    "检测到任务已被其他执行器启动，本次跳过执行",
                    {"immediate": immediate},
                )
                return

            payload = dict(row.get("payload") or {})
            payload["_booking_job_id"] = int(booking_job_id)
            try:
                db.add_job_log(booking_job_id, "booking", "INFO", start_message,
                               {"payload": payload, "immediate": immediate})
            except Exception:
                logger.exception(f"任务已领取，开始日志写入失败 job_id={booking_job_id}")

            result = self.bridge.book_payload(payload, immediate=immediate)
            status = str(result.get("status") or "FAILED")
            outcome = describe_booking_outcome(result)
            message = outcome["message"]
            result = dict(result, message=message, outcome_code=outcome["code"])
            if status == "AWAITING_ORDER":
                # Write the state and the exact attempted slot together; log storage is optional.
                stored_payload = dict(row["payload"], _submitted_field=result["selected_field"])
                db._execute(
                    "UPDATE booking_job SET status=%s, last_message=%s, payload_json=%s, "
                    "last_booking_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP "
                    "WHERE job_id=%s AND status='BOOKING'",
                    (status, message, json.dumps(stored_payload, ensure_ascii=False), booking_job_id),
                )
                row["status_raw"] = status
            else:
                db.mark_booking_run(booking_job_id, status, message)
            try:
                db.record_booking_slot_profile_outcome(
                    venue_id=int(payload["court_id"]),
                    target_day=str(payload["target_day"]),
                    time_no=str((result.get("selected_field") or {}).get("time_no") or payload["time_no"]),
                    status=status,
                    message=message,
                    attempt_counters=result.get("attempt_counters") or {},
                    immediate=bool(immediate),
                )
            except Exception as exc:
                logger.exception(f"写入场次策略统计失败 job_id={booking_job_id}: {exc}")
            if status == "SUCCESS":
                try:
                    db.save_user_booked_slot_from_job(row, result)
                except Exception as exc:
                    logger.exception(f"写入我的场次失败 job_id={booking_job_id}: {exc}")
                    try:
                        db.add_job_log(
                            booking_job_id,
                            "booking",
                            "WARNING",
                            f"写入我的场次失败：{exc}",
                        )
                    except Exception:
                        pass
            level = (
                "INFO"
                if status == "SUCCESS"
                else ("WARNING" if status in {"FINISHED", "AWAITING_ORDER"} else "ERROR")
            )
            try:
                db.add_job_log(booking_job_id, "booking", level, message, result)
            except Exception:
                logger.exception(f"预约结果已保存，明细日志写入失败 job_id={booking_job_id}")
        except Exception as exc:
            logger.exception(f"抢场任务执行失败 job_id={booking_job_id}: {exc}")
            try:
                if claimed:
                    db.mark_booking_run(booking_job_id, "FAILED", str(exc))
                db.add_job_log(booking_job_id, "booking", "ERROR", str(exc))
            except Exception:
                pass
        finally:
            try:
                if row and claimed:
                    self.schedule_order_sync_after_booking(booking_job_id, row=row)
            except Exception as exc:
                logger.exception(f"调度订单同步失败 job_id={booking_job_id}: {exc}")
                try:
                    db.add_job_log(
                        booking_job_id,
                        "order_sync",
                        "ERROR",
                        f"调度订单同步失败：{exc}",
                    )
                except Exception:
                    pass
            db.close()


def finish_booking_creation(db, manager, job_id, slot_result, summary, parallel_submitters):
    """任务已提交到数据库。日志或即时调度失败时，保留任务供主调度器扫描。"""
    try:
        db.add_job_log(
            job_id, "create", "INFO", "已校验候选场次，执行时使用创建快照",
            {"slot_prepare_result": slot_result, "candidate_summary": summary,
             "network_slot_refresh_during_booking": False, "parallel_submitters": parallel_submitters},
        )
    except Exception:
        logger.exception(f"任务已保存，创建日志写入失败 job_id={job_id}")
    try:
        manager.schedule_booking_pair(job_id)
    except Exception:
        logger.exception(f"任务已保存，等待主调度器扫描接管 job_id={job_id}")


def request_slots_for_day(*args, **kwargs) -> Dict[str, Any]:
    """
    兼容多种调用方式的“请求某天场次”函数。

    支持示例：
        request_slots_for_day(db=g.db, bridge=bridge, user_key="u1", venue_id=101, target_day="2026-03-25")
        request_slots_for_day(g.db, bridge, "u1", 101, "2026-03-25")
        request_slots_for_day(g.db, 101, "2026-03-25", "u1")
        request_slots_for_day(db=g.db, venue_id=101, day="2026-03-25", user_key="u1")
    """
    db = kwargs.get("db")
    bridge = kwargs.get("bridge")
    user_key = kwargs.get("user_key")
    venue_id = kwargs.get("venue_id")
    target_day = (
        kwargs.get("target_day") or kwargs.get("day") or kwargs.get("selected_day")
    )
    force_relogin = bool(kwargs.get("force_relogin", False))
    force_refresh = bool(kwargs.get("force_refresh", False))
    strict_network = bool(kwargs.get("strict_network", False))
    retry_window_seconds = int(kwargs.get("retry_window_seconds", 60))
    min_interval = float(kwargs.get("min_interval", 8.0))
    max_interval = float(kwargs.get("max_interval", 15.0))

    # -------- 兼容位置参数 --------
    # 模式1: (db, bridge, user_key, venue_id, target_day)
    # 模式2: (db, venue_id, target_day, user_key)
    if args:
        if db is None:
            db = args[0]

        if len(args) >= 5 and bridge is None:
            # 认为是 (db, bridge, user_key, venue_id, target_day)
            bridge = args[1]
            if user_key is None:
                user_key = args[2]
            if venue_id is None:
                venue_id = args[3]
            if target_day is None:
                target_day = args[4]

        elif len(args) >= 4:
            # 认为是 (db, venue_id, target_day, user_key)
            if venue_id is None:
                venue_id = args[1]
            if target_day is None:
                target_day = args[2]
            if user_key is None:
                user_key = args[3]

    # bridge 没传就尝试从 Flask app 里拿
    if bridge is None:
        try:
            bridge = current_app.extensions["job_manager"].bridge
        except Exception:
            bridge = None

    if db is None:
        return {
            "ok": False,
            "used_cache": False,
            "fetched": False,
            "count": 0,
            "message": "request_slots_for_day 缺少 db 参数",
            "venue_id": venue_id,
            "target_day": str(target_day or ""),
            "rows": [],
        }

    if venue_id is None:
        return {
            "ok": False,
            "used_cache": False,
            "fetched": False,
            "count": 0,
            "message": "request_slots_for_day 缺少 venue_id 参数",
            "venue_id": None,
            "target_day": str(target_day or ""),
            "rows": [],
        }

    if not target_day:
        target_day = date.today().isoformat()

    day_obj = _parse_date(target_day)
    day_str = day_obj.isoformat()
    venue_id = int(venue_id)

    # 强制联网时无需先读整日缓存，刷新后再读取一次。
    existing_rows = [] if force_refresh and strict_network else db.list_field_rows_for_venue_day(venue_id, day_obj)
    if existing_rows and not force_refresh:
        return {
            "ok": True,
            "used_cache": True,
            "fetched": False,
            "count": len(existing_rows),
            "message": f"已加载数据库缓存中的场次数据，共 {len(existing_rows)} 条",
            "venue_id": venue_id,
            "target_day": day_str,
            "rows": existing_rows,
        }

    # 取时区
    try:
        tz_name = current_app.config.get("TZ_NAME", "Asia/Shanghai")
    except Exception:
        tz_name = "Asia/Shanghai"

    tz = ZoneInfo(tz_name)
    now_dt = datetime.now(tz)
    start_dt = datetime.combine(now_dt.date(), time(8, 40, 0), tzinfo=tz)
    end_dt = datetime.combine(now_dt.date(), time(21, 40, 0), tzinfo=tz)

    # 不在允许窗口
    if not (start_dt <= now_dt <= end_dt):
        if strict_network:
            return {
                "ok": False,
                "used_cache": False,
                "fetched": False,
                "count": 0,
                "message": "当前时段无法实时获取场次（仅支持 08:40–21:40）",
                "venue_id": venue_id,
                "target_day": day_str,
                "rows": [],
            }

        if existing_rows:
            return {
                "ok": True,
                "used_cache": True,
                "fetched": False,
                "count": len(existing_rows),
                "message": f"当前不在可获取场次时间窗口（08:40–21:40），已返回数据库缓存，共 {len(existing_rows)} 条",
                "venue_id": venue_id,
                "target_day": day_str,
                "rows": existing_rows,
            }

        return {
            "ok": False,
            "used_cache": False,
            "fetched": False,
            "count": 0,
            "message": "当前不在可获取场次时间窗口（08:40–21:40），且数据库中无该日缓存",
            "venue_id": venue_id,
            "target_day": day_str,
            "rows": [],
        }

    if bridge is None:
        return {
            "ok": False,
            "used_cache": False,
            "fetched": False,
            "count": len(existing_rows),
            "message": "未找到 bridge，无法真实获取场次",
            "venue_id": venue_id,
            "target_day": day_str,
            "rows": existing_rows,
        }

    if hasattr(bridge, "is_available") and not bridge.is_available():
        return {
            "ok": False,
            "used_cache": False,
            "fetched": False,
            "count": len(existing_rows),
            "message": "legacy 抢场模块不可用，无法真实获取场次",
            "venue_id": venue_id,
            "target_day": day_str,
            "rows": existing_rows,
        }

    # 真正请求旧模块拉取该日场次
    if not hasattr(bridge, "fetch_fields_for_day"):
        return {
            "ok": False,
            "used_cache": False,
            "fetched": False,
            "count": len(existing_rows),
            "message": "bridge 中缺少 fetch_fields_for_day 方法",
            "venue_id": venue_id,
            "target_day": day_str,
            "rows": existing_rows,
        }

    result = bridge.fetch_fields_for_day(
        user_key=str(user_key or ""),
        venue_id=venue_id,
        target_day=day_str,
        force_relogin=force_relogin,
        retry_window_seconds=retry_window_seconds,
        min_interval=min_interval,
        max_interval=max_interval,
    )

    latest_rows = db.list_field_rows_for_venue_day(venue_id, day_obj)

    return {
        "ok": bool(result.get("ok")),
        "used_cache": False,
        "fetched": True,
        "count": len(latest_rows),
        "message": str(
            result.get("message") or ("获取成功" if latest_rows else "未获取到场次数据")
        ),
        "venue_id": venue_id,
        "target_day": day_str,
        "rows": latest_rows,
        "bridge_result": result,
    }


__all__ = [
    "BackgroundJobManager",
    "Database",
    "ExcelBootstrapper",
    "LegacyBookingBridge",
    "SlotState",
    "build_venue_card",
    "compute_booking_open_day",
    "compute_nearest_prepare_datetime",
    "ensure_app_tables",
    "get_distinct_days_for_venue",
    "get_slot_matrix",
    "infer_placeholder_image",
    "load_site_stats",
    "request_slots_for_day",
]
