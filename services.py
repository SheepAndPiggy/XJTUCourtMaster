from __future__ import annotations

import importlib.util
import json
import random
import re
import sys
import threading
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import pymysql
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
from app.data.data import BookingResult, Field, Venue  # type: ignore  # noqa: E402
from app.data.db import FieldStore, VenueStore  # type: ignore  # noqa: E402
from app.scheduler import Court, CourtTaskScheduler  # type: ignore  # noqa: E402
from app.service.crawler import (
    MFARequiredError,
    UserSessionManager,  # type: ignore  # noqa: E402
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


def should_skip_prepare(prepare_run_at: Any, booking_run_at: Any) -> bool:
    p = _parse_dt(prepare_run_at)
    b = _parse_dt(booking_run_at)
    if not p or not b:
        return False
    # 只要预热已经被推迟到抢场当天，或者更晚，就直接跳过
    return p.date() >= b.date()


# ---------------------------------------------------------------------------
# Web 侧数据库访问层
# ---------------------------------------------------------------------------


class Database:
    def __init__(self, config: Dict[str, Any]):
        self.config = dict(config)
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
        try:
            self.conn.ping(reconnect=True)
        except Exception:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = self._connect()

    def close(self) -> None:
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
        try:
            with self.conn.cursor() as cur:
                affected = cur.execute(sql, params or ())
            self.conn.commit()
            return int(affected)
        except Exception:
            try:
                if getattr(self.conn, "open", False):
                    self.conn.rollback()
            except Exception:
                pass
            raise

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
                b.latest_booked_created_at AS latest_booked_created_at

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

            ORDER BY u.username ASC
            """)

        for row in rows:
            row["allowed_enabled"] = bool(int(row.get("allowed_enabled") or 0))
            row["favorite_count"] = int(row.get("favorite_count") or 0)
            row["running_job_count"] = int(row.get("running_job_count") or 0)
            row["total_job_count"] = int(row.get("total_job_count") or 0)
            row["booked_count"] = int(row.get("booked_count") or 0)

        return rows

    def list_users_with_booked_slot_summary(self) -> List[Dict[str, Any]]:
        rows = self._fetchall("""
            SELECT
                s.user_key AS username,
                COALESCE(a.note, '') AS user_note,
                COUNT(*) AS booked_count,
                MAX(s.target_day) AS last_target_day
            FROM user_booked_slot s
            LEFT JOIN allowed_site_user a ON a.username = s.user_key
            GROUP BY s.user_key, a.note
            ORDER BY s.user_key ASC
            """)
        for row in rows:
            row["booked_count"] = int(row.get("booked_count") or 0)
        return rows

    def list_booked_slots_for_admin(
        self,
        *,
        user_keys: Optional[Sequence[str]] = None,
        target_day: Optional[str | date] = None,
    ) -> List[Dict[str, Any]]:
        sql = """
            SELECT s.*, COALESCE(a.note, '') AS user_note
            FROM user_booked_slot s
            LEFT JOIN allowed_site_user a ON a.username = s.user_key
        """
        params: List[Any] = []
        conditions: List[str] = []

        cleaned_users = [str(x).strip() for x in (user_keys or []) if str(x).strip()]
        if cleaned_users:
            placeholders = ", ".join(["%s"] * len(cleaned_users))
            conditions.append(f"s.user_key IN ({placeholders})")
            params.extend(cleaned_users)

        if target_day:
            conditions.append("s.target_day = %s")
            params.append(_parse_date(target_day))

        if conditions:
            sql += " WHERE " + " AND ".join(conditions)

        sql += """
            ORDER BY
                s.user_key ASC,
                s.target_day ASC,
                COALESCE(s.start_at, s.order_created_at, s.created_at) ASC,
                s.time_no ASC,
                s.booked_id ASC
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
                created_at
            FROM booking_job
            WHERE venue_id = %s
              AND target_day = %s
              AND status IN ({placeholders})
            ORDER BY created_at ASC, job_id ASC
        """
        params = [venue_id, day, *ACTIVE_BOOKING_JOB_STATUSES]
        return self._fetchall(sql, tuple(params))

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
    ) -> int:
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
        return out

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
        if row and row.get("payload_json"):
            try:
                row["payload"] = json.loads(row["payload_json"])
            except Exception:
                row["payload"] = {}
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
                job_row["time_no"],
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

    def list_pending_jobs_for_reschedule(self) -> List[Dict[str, Any]]:
        rows = self._fetchall("""
            SELECT * FROM booking_job
            WHERE status IN ('SCHEDULED', 'PREPARED', 'PREPARING', 'BOOKING')
            ORDER BY booking_run_at ASC, job_id ASC
            """)
        for row in rows:
            if row.get("payload_json"):
                try:
                    row["payload"] = json.loads(row["payload_json"])
                except Exception:
                    row["payload"] = {}
        return rows

    def update_booking_job_status(
        self, job_id: int, status: str, message: str = ""
    ) -> None:
        self._execute(
            "UPDATE booking_job SET status = %s, last_message = %s, updated_at = CURRENT_TIMESTAMP WHERE job_id = %s",
            (status, message, job_id),
        )

    def mark_prepare_run(self, job_id: int, message: str = "") -> None:
        self._execute(
            """
            UPDATE booking_job
            SET status = 'PREPARED', last_message = %s, last_prepare_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
            WHERE job_id = %s
            """,
            (message, job_id),
        )

    def mark_booking_run(self, job_id: int, status: str, message: str = "") -> None:
        self._execute(
            """
            UPDATE booking_job
            SET status = %s, last_message = %s, last_booking_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
            WHERE job_id = %s
            """,
            (status, message, job_id),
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

    def delete_booking_job(self, job_id: int, delete_logs: bool = True) -> None:
        try:
            with self.conn.cursor() as cur:
                if delete_logs:
                    cur.execute(
                        "DELETE FROM booking_job_log WHERE job_id = %s", (job_id,)
                    )
                cur.execute("DELETE FROM booking_job WHERE job_id = %s", (job_id,))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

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
                session_state
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
                session_state = VALUES(session_state)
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
            ),
        )

    def get_pending_mfa_login(self, challenge_id: str) -> Optional[Dict[str, Any]]:
        row = self._fetchone(
            """
            SELECT
                challenge_id, purpose, username, password,
                device_id, mfa_state, gid, phone, next_url, expire_at,
                session_state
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

        return row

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
                created_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (challenge_id),
                KEY idx_pending_mfa_expire (expire_at),
                KEY idx_pending_mfa_user (username),
                KEY idx_pending_mfa_purpose (purpose)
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
ACTIVE_BOOKING_JOB_STATUSES = {"SCHEDULED", "PREPARING", "PREPARED", "BOOKING"}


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


def get_slot_matrix(db: Database, venue_id: int, day: str) -> Dict[str, Any]:
    rows = db.list_field_rows_for_venue_day(venue_id, day)
    active_claims = db.list_active_booking_claims(venue_id, day)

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
                state = SlotState.BLUE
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
        }

    def _field_sort_key(x: str):
        m = re.search(r"(\\d+)", x or "")
        return int(m.group(1)) if m else 9999

    field_labels.sort(key=_field_sort_key)

    return {
        "has_data": len(rows) > 0,
        "time_labels": time_labels,
        "field_labels": field_labels,
        "cell_map": cell_map,
        "rows": rows,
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
        self.manager = UserSessionManager(
            credict_store=self.cred_store,
            store=self.session_store,
            venue_store=self.venue_store,
            field_store=self.field_store,
            default_ttl_seconds=3600,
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
# legacy 抢场桥接：真正调用旧模块进行拉场次/抢场
# ---------------------------------------------------------------------------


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
    }

    def __init__(self, base_dir: Path | str, config: Optional[Dict[str, Any]] = None):
        self.base_dir = Path(base_dir)
        self.config: Dict[str, Any] = dict(config or {})
        self._bind_lock = threading.Lock()

    def bind_config(self, config: Dict[str, Any]) -> None:
        with self._bind_lock:
            self.config = dict(config)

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

        if self._is_success_result(result):
            return True

        msg = self._result_message(result)
        if not msg:
            return False

        normalized_terminal = {
            self._normalize_message(i) for i in self.TERMINAL_MESSAGES
        }
        if msg in normalized_terminal:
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

        if self._is_success_result(result):
            return "SUCCESS", msg

        if self._is_terminal_result(result):
            return "FINISHED", msg

        return "FAILED", msg

    def _next_booking_wait_seconds(self, now_dt: datetime, open_dt: datetime) -> float:
        """
        核心策略：
        - 开窗前后 4 秒最密
        - 前后 8 秒次密
        """
        delta = (open_dt - now_dt).total_seconds()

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
        self, rt: LegacyRuntime, user_key: str, force_relogin: bool = False
    ) -> None:
        try:
            rt.manager.get_or_login(
                user_key, force_relogin=force_relogin, validate=False
            )
        except MFARequiredError as e:
            raise RuntimeError(
                f"用户 {user_key} 当前重登需要短信验证码（手机号 {e.phone}），后台任务无法自动完成"
            )

    def fetch_venues(
        self, user_key: str, force_relogin: bool = False
    ) -> Dict[str, Any]:
        with self.runtime() as rt:
            self._ensure_login(rt, user_key, force_relogin=force_relogin)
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
    ) -> Dict[str, Any]:
        end_time = self._now() + timedelta(seconds=retry_window_seconds)
        with self.runtime() as rt:
            self._ensure_login(rt, user_key, force_relogin=force_relogin)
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
    def _field_candidate_num(field: Field) -> Optional[int]:
        """
        只从真正可能表示“场地编号”的字段里取编号：
        num -> display_name -> code_name
        不再从 field_id 猜编号，避免主键数字误伤优先级匹配。
        """
        if field.num is not None:
            try:
                return int(field.num)
            except (TypeError, ValueError):
                pass

        for val in (field.display_name, field.code_name):
            m = re.search(r"\d+", str(val or ""))
            if m:
                return int(m.group())

        return None

    @staticmethod
    def _has_specific_field_selector(payload: Dict[str, Any]) -> bool:
        """用户是否指定了具体场地。没指定时，允许按候选队列自动切换。"""
        for key in ("field_id", "display_name", "code_name", "num"):
            val = payload.get(key)
            if val is not None and str(val).strip() != "":
                return True

        return False

    def _load_target_fields_from_db(
        self,
        rt: LegacyRuntime,
        payload: Dict[str, Any],
        *,
        excluded_stock_ids: Optional[set[int]] = None,
    ) -> List[Field]:
        target_day = _parse_date(payload["target_day"])
        court_id = int(payload["court_id"])
        time_no = str(payload["time_no"]).strip()

        raw_rows = rt.field_store.load_all_raw(day=target_day, service_id=court_id)
        fields = [Field.from_dict(i) for i in raw_rows if isinstance(i, dict)]
        if not fields:
            return []

        candidates = Field.fields_by_time(
            fields, time_no=time_no, day=target_day, only_available=True
        )
        if not candidates:
            return []

        excluded_stock_ids = excluded_stock_ids or set()
        if excluded_stock_ids:
            candidates = [
                f
                for f in candidates
                if self._field_stock_id(f) not in excluded_stock_ids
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

        if self._has_specific_field_selector(payload):
            return [f for f in candidates if matched(f)]

        priority = self._parse_field_priority(payload)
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

    def _refresh_fields_once(
        self,
        rt: LegacyRuntime,
        *,
        user_key: str,
        court_id: int,
        target_day: date,
    ) -> int:
        fields = rt.manager.get_fields(
            user_key,
            target_day.isoformat(),
            court_id,
            save=True,
            use_cache=False,
        )
        return len(fields or [])

    def book_payload(
        self, payload: Dict[str, Any], immediate: bool = False
    ) -> Dict[str, Any]:
        user_key = str(payload["user_key"])
        court_id = int(payload["court_id"])
        target_day = _parse_date(payload["target_day"])
        advance_day = int(payload["advance_day"])
        open_day = target_day - timedelta(days=advance_day)
        specified_field = self._has_specific_field_selector(payload)

        tz = ZoneInfo(_cfg(self.config, "TZ_NAME", "Asia/Shanghai"))
        now_local = datetime.now(tz)

        if immediate:
            # 立即执行模式：不等开放时间，直接开始打请求
            start_dt = now_local - timedelta(seconds=1)
            open_dt = now_local - timedelta(seconds=1)
            end_dt = now_local + timedelta(seconds=30)
        else:
            start_dt = datetime.combine(open_day, time(8, 39, 52), tzinfo=tz)
            open_dt = datetime.combine(open_day, time(8, 40, 0), tzinfo=tz)
            end_dt = datetime.combine(open_day, time(8, 40, 10), tzinfo=tz)

        with self.runtime() as rt:
            self._ensure_login(
                rt, user_key, force_relogin=bool(payload.get("force_relogin"))
            )

            # 获取当前会话，并尝试读取学校服务器与本机的时间差
            time_sep = 0.0
            try:
                sess = rt.manager.get(user_key, validate=False)
                if sess is not None:
                    sep = sess.get_time_sep()
                    if sep is not None:
                        time_sep = float(sep)
            except Exception:
                time_sep = 0.0

            def _server_now() -> datetime:
                # 用“本机时间 + 时间差”来近似学校服务器时间
                return datetime.now(tz) + timedelta(seconds=time_sep)

            # 抢场前先跳转一次体育场馆应用，避免每次 pay_field 都重复跳转。
            # pay_field 仍保留 do_jump=True 的默认值，其他旧调用不受影响。
            try:
                rt.manager.jump_to_booking_app(user_key)
            except Exception:
                # 不在这里直接失败：后续接口如果返回 USERNOTLOGINYET，会触发重登兜底。
                pass

            attempt = 0
            last_result: Optional[BookingResult] = None
            excluded_stock_ids: set[int] = set()
            candidate_fields: List[Field] = []
            # 某个候选场地如果返回“非终止、非占用、非登录过期”的未知结果，
            # 不要无限卡死，但也不要因为一次验证码/网络异常就直接跳过。
            unknown_retry_count: Dict[int, int] = {}
            field_refresh_done = False
            relogin_done = False

            while True:
                now_dt = _server_now()

                if now_dt < start_dt:
                    import time as _time

                    _time.sleep(min((start_dt - now_dt).total_seconds(), 1.0))
                    continue

                if now_dt > end_dt:
                    status, message = self._booking_status_from_result(last_result)
                    if last_result is None:
                        status, message = "FAILED", "抢场窗口结束，未获得有效结果"

                    return {
                        "ok": status == "SUCCESS",
                        "status": status,
                        "message": message,
                        "result": asdict(last_result) if last_result else None,
                        "attempts": attempt,
                        "time_sep": time_sep,
                        "immediate": immediate,
                    }

                if not candidate_fields:
                    candidate_fields = self._load_target_fields_from_db(
                        rt, payload, excluded_stock_ids=excluded_stock_ids
                    )

                if not candidate_fields:
                    # 预取可能过早执行而失败：正式开窗附近允许强制刷新一次场次。
                    # 只刷新一次，避免把“拿场次”也变成高频请求。
                    should_refresh = immediate or now_dt >= open_dt - timedelta(
                        seconds=3
                    )
                    if should_refresh and not field_refresh_done:
                        field_refresh_done = True
                        try:
                            self._refresh_fields_once(
                                rt,
                                user_key=user_key,
                                court_id=court_id,
                                target_day=target_day,
                            )
                        except Exception:
                            pass

                        candidate_fields = self._load_target_fields_from_db(
                            rt, payload, excluded_stock_ids=excluded_stock_ids
                        )

                if not candidate_fields:
                    import time as _time

                    _time.sleep(self._next_booking_wait_seconds(now_dt, open_dt))
                    continue

                # 先“查看”队首候选，不要一上来 pop。
                # 只有在确认该场地已被占用/不可用时，才从候选队列移除；
                # 如果是验证码失败、网络异常或未识别返回，应保留当前候选，避免误跳到下一个场地。
                target_field = candidate_fields[0]
                stock_id = self._field_stock_id(target_field)
                if stock_id is None:
                    candidate_fields.pop(0)
                    continue

                attempt += 1
                raw = rt.manager.pay_field(
                    user_key,
                    court_id,
                    target_field.field_id,
                    stock_id,
                    do_jump=False,
                )
                result = self._normalize_booking_result(raw)
                last_result = result

                if self._is_login_expired_result(result):
                    if relogin_done:
                        return {
                            "ok": False,
                            "status": "FAILED",
                            "message": "重登后仍返回 USERNOTLOGINYET",
                            "result": asdict(result) if result else None,
                            "attempts": attempt,
                            "time_sep": time_sep,
                            "immediate": immediate,
                        }

                    relogin_done = True

                    try:
                        self._ensure_login(rt, user_key, force_relogin=True)
                        rt.manager.jump_to_booking_app(user_key)

                        # 强制重登后重新取一次时间差，避免会话变化后偏差失准
                        try:
                            sess = rt.manager.get(user_key, validate=False)
                            if sess is not None:
                                sep = sess.get_time_sep()
                                if sep is not None:
                                    time_sep = float(sep)
                        except Exception:
                            pass

                        # 这次失败来自登录态，不代表该场地不可用；当前候选未从队列移除，直接重试。
                        continue

                    except Exception as exc:
                        return {
                            "ok": False,
                            "status": "FAILED",
                            "message": f"重登失败：{exc}",
                            "result": asdict(result) if result else None,
                            "attempts": attempt,
                            "time_sep": time_sep,
                            "immediate": immediate,
                        }

                if self._is_occupied_result(result) and not specified_field:
                    # 没有指定具体场地时，某一片场地被占用不应终止任务，直接切换候选队列。
                    excluded_stock_ids.add(stock_id)
                    candidate_fields.pop(0)
                    continue

                if self._is_terminal_result(result):
                    status, message = self._booking_status_from_result(result)
                    return {
                        "ok": status == "SUCCESS",
                        "status": status,
                        "message": message,
                        "result": asdict(result) if result else None,
                        "attempts": attempt,
                        "time_sep": time_sep,
                        "immediate": immediate,
                        "selected_field": {
                            "field_id": target_field.field_id,
                            "display_name": target_field.display_name,
                            "code_name": target_field.code_name,
                            "num": target_field.num,
                            "stock_id": stock_id,
                        },
                    }

                if result is None:
                    # 验证码失败、网络异常或 JSON 解析失败，不代表当前场地不可用，保留队首重试。
                    import time as _time

                    _time.sleep(self._next_booking_wait_seconds(_server_now(), open_dt))
                    continue

                # 走到这里说明接口有返回，但既不是成功/待支付，也不是明确占用。
                # 非锁定场地模式下，为避免被单个异常文案卡死，对同一 stock 最多保留重试 1 次，
                # 再切到下一个候选。锁定具体场地时则持续重试到窗口结束。
                unknown_retry_count[stock_id] = unknown_retry_count.get(stock_id, 0) + 1
                if not specified_field and unknown_retry_count[stock_id] > 1:
                    candidate_fields.pop(0)

                import time as _time

                _time.sleep(self._next_booking_wait_seconds(_server_now(), open_dt))


# ---------------------------------------------------------------------------
# Web 调度器：对接 booking_job 表，并真正调用 LegacyBookingBridge
# ---------------------------------------------------------------------------


class BackgroundJobManager:
    def __init__(self, config: Dict[str, Any], bridge: LegacyBookingBridge):
        self.config = dict(config)
        self.bridge = bridge
        self.bridge.bind_config(config)
        self.scheduler = BackgroundScheduler(
            timezone=ZoneInfo(_cfg(config, "TZ_NAME", "Asia/Shanghai")),
            executors={
                "default": APSchedulerThreadPoolExecutor(
                    max_workers=int(_cfg(config, "SCHEDULER_WORKERS", 12))
                )
            },
            job_defaults={
                "coalesce": False,
                "max_instances": 1,
                "misfire_grace_time": 3600,
            },
        )
        self.scheduler.start()
        self._reschedule_pending_jobs()

    def shutdown(self) -> None:
        try:
            self.scheduler.shutdown(wait=False)
        except Exception:
            pass

    def _db(self) -> Database:
        return Database(self.config)

    def _prepare_job_id(self, booking_job_id: int) -> str:
        return f"prepare_{booking_job_id}"

    def _booking_job_id(self, booking_job_id: int) -> str:
        return f"booking_{booking_job_id}"

    def _reschedule_pending_jobs(self) -> None:
        db = self._db()
        try:
            for row in db.list_pending_jobs_for_reschedule():
                self.schedule_booking_pair(int(row["job_id"]), row=row)
        finally:
            db.close()

    def schedule_booking_pair(
        self, booking_job_id: int, row: Optional[Dict[str, Any]] = None
    ) -> None:
        db = self._db()
        try:
            row = row or db.get_booking_job(booking_job_id)
            if not row:
                return
            prepare_run_at = _parse_dt(row.get("prepare_run_at"))
            booking_run_at = _parse_dt(row.get("booking_run_at"))
            if not prepare_run_at or not booking_run_at:
                db.add_job_log(
                    booking_job_id,
                    "scheduler",
                    "ERROR",
                    "任务缺少 prepare_run_at 或 booking_run_at",
                )
                return
            skip_prepare = should_skip_prepare(prepare_run_at, booking_run_at)

            if skip_prepare:
                # 确保旧的 prepare job 被移除
                try:
                    self.scheduler.remove_job(self._prepare_job_id(booking_job_id))
                except JobLookupError:
                    pass

                db.add_job_log(
                    booking_job_id,
                    "scheduler",
                    "INFO",
                    f"最近预热时间已推迟到抢场当天（prepare={prepare_run_at}, booking={booking_run_at}），已跳过预热，仅保留抢场任务",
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
            )

            if not skip_prepare:
                db.add_job_log(
                    booking_job_id,
                    "scheduler",
                    "INFO",
                    f"任务已调度：prepare={prepare_run_at}, booking={booking_run_at}",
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

            if status_raw in ["SUCCESS", "FINISHED", "FAILED", "CANCELLED"]:
                raise ValueError(f"任务当前状态为 {status_raw}，不能立即执行")

            try:
                self.scheduler.remove_job(self._booking_job_id(booking_job_id))
            except JobLookupError:
                pass

            tz = ZoneInfo(_cfg(self.config, "TZ_NAME", "Asia/Shanghai"))
            run_at = datetime.now(tz) + timedelta(seconds=1)

            self.scheduler.add_job(
                self.run_booking_job,
                trigger="date",
                run_date=run_at,
                args=[booking_job_id, True],  # 关键：True 表示立即执行
                id=self._booking_job_id(booking_job_id),
                replace_existing=True,
            )

            db.add_job_log(
                booking_job_id,
                "scheduler",
                "INFO",
                f"任务已改为立即执行，新的 booking_run_at={run_at}",
                {"immediate": True, "run_at": run_at.isoformat()},
            )
        finally:
            db.close()

    def cancel_booking_pair(self, booking_job_id: int) -> None:
        for jid in (
            self._prepare_job_id(booking_job_id),
            self._booking_job_id(booking_job_id),
        ):
            try:
                self.scheduler.remove_job(jid)
            except JobLookupError:
                pass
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
            prepare_run_at = row.get("prepare_run_at")
            booking_run_at = row.get("booking_run_at")

            if should_skip_prepare(prepare_run_at, booking_run_at):
                db.add_job_log(
                    booking_job_id,
                    "prepare",
                    "INFO",
                    f"预热时间已推迟到抢场当天，跳过执行：prepare={prepare_run_at}, booking={booking_run_at}",
                )
                return
            if not row:
                return
            payload = row.get("payload") or {}
            db.update_booking_job_status(booking_job_id, "PREPARING", "开始预取场次")
            db.add_job_log(booking_job_id, "prepare", "INFO", "开始预取场次", payload)
            result = self.bridge.fetch_fields_for_day(
                user_key=str(payload["user_key"]),
                venue_id=int(payload["court_id"]),
                target_day=str(payload["target_day"]),
                force_relogin=bool(payload.get("force_relogin")),
            )
            if result.get("ok"):
                db.mark_prepare_run(
                    booking_job_id, str(result.get("message") or "预取成功")
                )
                db.add_job_log(
                    booking_job_id,
                    "prepare",
                    "INFO",
                    str(result.get("message") or "预取成功"),
                    result,
                )
            else:
                db.update_booking_job_status(
                    booking_job_id,
                    "PREPARE_FAILED",
                    str(result.get("message") or "预取失败"),
                )
                db.add_job_log(
                    booking_job_id,
                    "prepare",
                    "WARNING",
                    str(result.get("message") or "预取失败"),
                    result,
                )
        except Exception as exc:
            logger.exception(f"预取任务执行失败 job_id={booking_job_id}: {exc}")
            try:
                db.update_booking_job_status(booking_job_id, "PREPARE_FAILED", str(exc))
                db.add_job_log(booking_job_id, "prepare", "ERROR", str(exc))
            except Exception:
                pass
        finally:
            db.close()

    def run_booking_job(self, booking_job_id: int, immediate: bool = False) -> None:
        db = self._db()
        try:
            row = db.get_booking_job(booking_job_id)
            if not row:
                return

            start_message = "开始抢场（立即执行）" if immediate else "开始抢场"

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

            payload = row.get("payload") or {}
            db.add_job_log(
                booking_job_id,
                "booking",
                "INFO",
                start_message,
                {"payload": payload, "immediate": immediate},
            )

            result = self.bridge.book_payload(payload, immediate=immediate)
            status = str(result.get("status") or "FAILED")
            message = str(result.get("message") or "抢场结束")
            db.mark_booking_run(booking_job_id, status, message)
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
                else ("WARNING" if status == "FINISHED" else "ERROR")
            )
            db.add_job_log(booking_job_id, "booking", level, message, result)
        except Exception as exc:
            logger.exception(f"抢场任务执行失败 job_id={booking_job_id}: {exc}")
            try:
                db.mark_booking_run(booking_job_id, "FAILED", str(exc))
                db.add_job_log(booking_job_id, "booking", "ERROR", str(exc))
            except Exception:
                pass
        finally:
            db.close()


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

    # 先查数据库缓存
    existing_rows = db.list_field_rows_for_venue_day(venue_id, day_obj)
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
