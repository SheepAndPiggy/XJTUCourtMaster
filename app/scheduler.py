"""
爬虫的调度模块
"""

import json
import random
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from json import JSONDecodeError
from typing import Iterable, List, Optional, Union
from zoneinfo import ZoneInfo

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from requests import RequestException

from app import logger_set_up
from app.config.env import env_str

from .config.sys_config import Urls
from .data.data import BookingResult, Field, Venue
from .service.crawler import UserSessionManager

logger = logger_set_up(__name__)


def _ensure_date(v: Union[str, date]) -> date:
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v).strip())


@dataclass(frozen=True, slots=True)
class Court:
    """
    抢场配置对象

    用户只需要重点提供：
    - user_key
    - court_id
    - target_day
    - time_no
    - 可选的场地筛选条件

    advance_day：
    - 若不填，则优先从 Venue.advance_day 自动读取
    """

    user_key: str
    court_id: int
    target_day: Union[str, date]
    time_no: str

    # 优先自动解析；手动填则覆盖
    advance_day: Optional[int] = None

    # 可选场地筛选
    field_id: Optional[str] = None
    display_name: Optional[str] = None
    code_name: Optional[str] = None
    num: Optional[int] = None

    # 行为参数
    force_relogin: bool = False
    only_available: bool = True
    save_fields: bool = True

    # Field 预取任务参数
    prepare_retry_window_seconds: int = 60
    prepare_min_interval: float = 8.0
    prepare_max_interval: float = 15.0

    # 抢场窗口：默认 08:39:50 ~ 08:40:10
    booking_start_time: time = time(8, 39, 50)
    booking_end_time: time = time(8, 40, 10)

    @property
    def target_date(self) -> date:
        return _ensure_date(self.target_day)

    def brief(self) -> str:
        return (
            f"user={self.user_key}, court_id={self.court_id}, "
            f"target_day={self.target_date.isoformat()}, time_no={self.time_no}, "
            f"field_id={self.field_id}, display_name={self.display_name}, "
            f"code_name={self.code_name}, num={self.num}"
        )


class CourtTaskScheduler:
    """
    新版调度器

    任务模型：
    1. prepare_field_task:
       在“距离当前最近的可访问时间”执行，把 target_day 的 Field 拉到数据库

    2. booking_task:
       在 open_day = target_day - advance_day 的 08:40 前后执行
       只读数据库，不再拉取 Field

    3. cleanup_task:
       每天定时清理过期 field_slot
    """

    TERMINAL_MESSAGES = {
        "未支付",
        "已被预定",
        "已预定",
        "已被预约",
        "已预约",
        "已被他人预定",
        "已被他人预约",
    }

    def __init__(
        self,
        manager: UserSessionManager,
        *,
        tz_name: str = env_str("TZ_NAME", "Asia/Shanghai"),
        cleanup_hour: int = 0,
        cleanup_minute: int = 5,
        cleanup_second: int = 0,
    ):
        self.manager = manager
        self.tz = ZoneInfo(tz_name)
        self.scheduler = BlockingScheduler(timezone=self.tz)

        self.cleanup_hour = cleanup_hour
        self.cleanup_minute = cleanup_minute
        self.cleanup_second = cleanup_second

    # ----------------------------
    # 基础工具
    # ----------------------------
    @staticmethod
    def _normalize(v: Optional[str]) -> str:
        return (v or "").strip()

    def _combine_dt(self, d: date, t: time) -> datetime:
        return datetime.combine(d, t, tzinfo=self.tz)

    def _today(self) -> date:
        return datetime.now(self.tz).date()

    def _now(self) -> datetime:
        return datetime.now(self.tz)

    # ----------------------------
    # Venue / advance_day 解析
    # ----------------------------
    def _load_venue_from_db(self, court_id: int) -> Optional[Venue]:
        try:
            row = self.manager._venue_store.load(int(court_id), with_raw=True)
            if not row:
                return None
            raw = row.get("raw")
            if isinstance(raw, dict):
                return Venue.from_dict(raw)
        except Exception as e:
            logger.warning(f"⚠️从数据库读取场馆 {court_id} 失败：{e}")
        return None

    def _load_venue_from_network(self, user_key: str, court_id: int) -> Optional[Venue]:
        try:
            self.manager.get_or_login(user_key, force_relogin=False, validate=False)
            venues = self.manager.get_courts(
                user_key=user_key, random_choice=False, save=True
            )
            if not venues:
                return None
            for v in venues:
                if str(v.venue_id) == str(court_id):
                    return v
        except Exception as e:
            logger.warning(f"⚠️从网络获取场馆 {court_id} 失败：{e}")
        return None

    def _resolve_venue(self, court: Court) -> Optional[Venue]:
        venue = self._load_venue_from_db(court.court_id)
        if venue is not None:
            return venue
        return self._load_venue_from_network(court.user_key, court.court_id)

    def _resolve_advance_day(self, court: Court) -> int:
        if court.advance_day is not None:
            return int(court.advance_day)

        venue = self._resolve_venue(court)
        if venue is None:
            raise ValueError(
                f"无法解析 court_id={court.court_id} 对应的场馆信息，也就无法确定 advance_day。"
            )
        if venue.advance_day is None:
            raise ValueError(
                f"场馆 {court.court_id} 的 advance_day 为空，请手动在 Court 中指定。"
            )
        return int(venue.advance_day)

    def _open_day(self, court: Court) -> date:
        return court.target_date - timedelta(days=self._resolve_advance_day(court))

    # ----------------------------
    # 最近可访问 Field 的时间
    # ----------------------------
    def _next_prepare_time(self, now_dt: Optional[datetime] = None) -> datetime:
        """
        返回距离当前最近的、允许访问 Field 的执行时间。
        规则：
        - 当前在 08:40-21:40 之间：5 秒后执行
        - 当前早于 08:40：今天 08:40:05 执行
        - 当前晚于 21:40：明天 08:40:05 执行
        """
        now_dt = now_dt or self._now()
        day = now_dt.date()

        start_dt = self._combine_dt(day, time(8, 40, 5))
        end_dt = self._combine_dt(day, time(21, 40, 0))

        if start_dt <= now_dt <= end_dt:
            return now_dt + timedelta(seconds=5)

        if now_dt < start_dt:
            return start_dt

        return self._combine_dt(day + timedelta(days=1), time(8, 40, 5))

    # ----------------------------
    # 数据库读取 / 选场
    # ----------------------------
    def _load_fields_from_db(self, target_day: date, court_id: int) -> List[Field]:
        try:
            raw_rows = self.manager._field_store.load_all_raw(
                day=target_day,
                service_id=int(court_id),
            )
        except Exception as e:
            logger.warning(f"⚠️读取 Field 数据库失败：{e}")
            return []

        return [Field.from_dict(i) for i in raw_rows if isinstance(i, dict)]

    def _match_field(self, f: Field, court: Court) -> bool:
        if court.field_id is not None and self._normalize(
            f.field_id
        ) != self._normalize(court.field_id):
            return False
        if court.display_name is not None and self._normalize(
            f.display_name
        ) != self._normalize(court.display_name):
            return False
        if court.code_name is not None and self._normalize(
            f.code_name
        ) != self._normalize(court.code_name):
            return False
        if court.num is not None and f.num != court.num:
            return False
        return True

    def _pick_target_field_from_db(self, court: Court) -> Optional[Field]:
        fields = self._load_fields_from_db(court.target_date, court.court_id)
        if not fields:
            return None

        candidates = Field.fields_by_time(
            fields,
            time_no=court.time_no,
            day=court.target_date,
            only_available=court.only_available,
        )
        if not candidates:
            return None

        matched = [f for f in candidates if self._match_field(f, court)]
        if matched:
            return matched[0]

        has_explicit_selector = any(
            x is not None
            for x in (court.field_id, court.display_name, court.code_name, court.num)
        )
        if not has_explicit_selector:
            return candidates[0]

        return None

    # ----------------------------
    # 抢场重试间隔
    # ----------------------------
    def _next_booking_wait_seconds(self, now_dt: datetime, open_dt: datetime) -> float:
        """
        核心策略：
        - 开窗前后 4 秒最密
        - 前后 8 秒次密
        - 20 秒内保持补抢价值
        """
        delta = (open_dt - now_dt).total_seconds()

        # 开窗前
        if delta > 20:
            return random.uniform(2.0, 4.0)
        if 12 < delta <= 20:
            return random.uniform(0.8, 1.5)
        if 8 < delta <= 12:
            return random.uniform(0.25, 0.5)
        if 4 < delta <= 8:
            return random.uniform(0.10, 0.22)
        if 0 < delta <= 4:
            return random.uniform(0.04, 0.10)

        # 开窗后
        after = -delta
        if after <= 4:
            return random.uniform(0.04, 0.10)
        if after <= 8:
            return random.uniform(0.08, 0.18)
        if after <= 20:
            return random.uniform(0.18, 0.40)
        if after <= 40:
            return random.uniform(0.40, 0.80)
        return random.uniform(0.8, 1.5)

    def _is_terminal_result(self, result: Optional[BookingResult]) -> bool:
        if result is None:
            return False

        if str(result.result) == "1":
            return True

        message = (result.message or "").strip()
        if not message:
            return False

        if message in self.TERMINAL_MESSAGES:
            return True

        if "未支付" in message:
            return True
        if "已被预订" in message:
            return False

        return False

    # ----------------------------
    # 任务 1：Field 预取
    # ----------------------------
    def prepare_field_task(self, court: Court) -> None:
        """
        在最近可访问的时间执行：
        - 登录
        - 强制网络获取 target_day 的 Field
        - 刷到数据库
        """
        logger.info(
            f"🔥开始执行 Field 预取任务：court_id={court.court_id}, "
            f"target_day={court.target_date.isoformat()}, time_no={court.time_no}"
        )

        try:
            self.manager.get_or_login(
                court.user_key,
                force_relogin=court.force_relogin,
                validate=False,
            )
        except Exception as e:
            logger.exception(f"❌Field 预取前登录失败：{e}")
            return

        end_dt = self._now() + timedelta(seconds=court.prepare_retry_window_seconds)
        got_any = False

        while self._now() <= end_dt:
            try:
                fields = self.manager.get_fields(
                    court.user_key, court.target_date, court.court_id
                )
                if fields:
                    got_any = True
                    logger.info(
                        f"✅Field 预取成功：court_id={court.court_id}, "
                        f"target_day={court.target_date.isoformat()}, count={len(fields)}"
                    )
                    return
                else:
                    logger.warning(
                        f"⚠️Field 预取未拿到数据：court_id={court.court_id}, "
                        f"target_day={court.target_date.isoformat()}"
                    )
            except Exception as e:
                logger.warning(f"⚠️Field 预取异常：{e}")

            from time import sleep

            sleep(
                random.uniform(court.prepare_min_interval, court.prepare_max_interval)
            )

        if not got_any:
            logger.warning(
                f"⚠️Field 预取窗口结束，仍未拿到数据：court_id={court.court_id}, "
                f"target_day={court.target_date.isoformat()}"
            )

    # ----------------------------
    # 任务 2：抢场
    # ----------------------------
    def booking_task(self, court: Court) -> Optional[BookingResult]:
        """
        抢场任务：
        - 不再请求 Field 接口
        - 只从数据库读取目标 Field
        - 在 08:40 前后短窗口内循环尝试
        """
        open_day = self._open_day(court)
        start_dt = self._combine_dt(open_day, court.booking_start_time)
        end_dt = self._combine_dt(open_day, court.booking_end_time)
        open_dt = self._combine_dt(open_day, time(8, 40, 0))

        logger.info(
            f"🎯开始执行抢场任务：court_id={court.court_id}, "
            f"target_day={court.target_date.isoformat()}, time_no={court.time_no}, "
            f"open_day={open_day.isoformat()}"
        )

        try:
            self.manager.get_or_login(
                court.user_key,
                force_relogin=court.force_relogin,
                validate=False,
            )
        except Exception as e:
            logger.exception(f"❌抢场前登录失败：{e}")
            return None

        attempt = 0
        last_result: Optional[BookingResult] = None

        while True:
            now_dt = self._now()

            if now_dt < start_dt:
                from time import sleep

                sleep(min((start_dt - now_dt).total_seconds(), 1.0))
                continue

            if now_dt > end_dt:
                logger.warning(
                    f"⏹️抢场窗口结束，停止重试：court_id={court.court_id}, "
                    f"target_day={court.target_date.isoformat()}, time_no={court.time_no}"
                )
                return last_result

            target_field = self._pick_target_field_from_db(court)
            if target_field is None:
                logger.warning(
                    f"⚠️数据库中尚无可用目标场次：court_id={court.court_id}, "
                    f"target_day={court.target_date.isoformat()}, time_no={court.time_no}"
                )
                from time import sleep

                sleep(self._next_booking_wait_seconds(now_dt, open_dt))
                continue

            if target_field.stock is None or target_field.stock.stock_id is None:
                logger.warning(
                    f"⚠️目标场次缺少 stock_id，暂不提交：field_id={target_field.field_id}"
                )
                from time import sleep

                sleep(self._next_booking_wait_seconds(now_dt, open_dt))
                continue

            attempt += 1
            logger.info(
                f"🏸开始第 {attempt} 次提交预约：court_id={court.court_id}, "
                f"field_id={target_field.field_id}, stock_id={target_field.stock.stock_id}, "
                f"time_no={target_field.time_no}"
            )

            try:
                result = self.manager.pay_field(
                    court.user_key,
                    court.court_id,
                    target_field.field_id,
                    target_field.stock.stock_id,
                )
                last_result = result
            except Exception as e:
                logger.warning(f"⚠️预约提交异常，本轮继续重试：{e}")
                result = None
                last_result = None

            if self._is_terminal_result(result):
                message = (result.message if result else None) or "UNKNOWN"
                logger.info(
                    f"✅抢场任务终止：court_id={court.court_id}, "
                    f"target_day={court.target_date.isoformat()}, time_no={court.time_no}, "
                    f"message={message}"
                )
                return result

            if (
                result is not None
                and (result.message or "").strip() == "USERNOTLOGINYET"
            ):
                try:
                    self.manager.get_or_login(
                        court.user_key,
                        force_relogin=True,
                        validate=False,
                    )
                except Exception as e:
                    logger.warning(f"⚠️重登失败，本轮继续等待：{e}")

            from time import sleep

            sleep(self._next_booking_wait_seconds(self._now(), open_dt))

    # ----------------------------
    # 任务 3：清库
    # ----------------------------
    def cleanup_field_db_once(self) -> int:
        try:
            deleted = self.manager._field_store.delete_expired()
            logger.info(f"🧹清理过期 field 数据完成，删除 {deleted} 条。")
            return int(deleted)
        except Exception as e:
            logger.exception(f"❌清理 field 数据库失败：{e}")
            return 0

    # ----------------------------
    # 注册任务
    # ----------------------------
    def add_court_jobs(self, court: Court, *, replace_existing: bool = True) -> None:
        open_day = self._open_day(court)

        prepare_dt = self._next_prepare_time()
        booking_dt = self._combine_dt(open_day, court.booking_start_time)

        prepare_job_id = (
            f"prepare_{court.user_key}_{court.court_id}_"
            f"{court.target_date.isoformat()}_{court.time_no.replace(':', '-')}"
        )
        booking_job_id = (
            f"booking_{court.user_key}_{court.court_id}_"
            f"{court.target_date.isoformat()}_{court.time_no.replace(':', '-')}"
        )

        self.scheduler.add_job(
            self.prepare_field_task,
            trigger=DateTrigger(run_date=prepare_dt, timezone=self.tz),
            args=[court],
            id=prepare_job_id,
            replace_existing=replace_existing,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=60,
        )
        logger.info(
            f"🔥已添加 Field 预取任务：{prepare_job_id} -> {prepare_dt.isoformat()}"
        )

        self.scheduler.add_job(
            self.booking_task,
            trigger=DateTrigger(run_date=booking_dt, timezone=self.tz),
            args=[court],
            id=booking_job_id,
            replace_existing=replace_existing,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=60,
        )
        logger.info(f"⏰已添加抢场任务：{booking_job_id} -> {booking_dt.isoformat()}")

    def add_daily_cleanup_job(
        self,
        *,
        hour: Optional[int] = None,
        minute: Optional[int] = None,
        second: Optional[int] = None,
        job_id: str = "daily_field_cleanup",
        replace_existing: bool = True,
    ) -> None:
        hour = self.cleanup_hour if hour is None else hour
        minute = self.cleanup_minute if minute is None else minute
        second = self.cleanup_second if second is None else second

        self.scheduler.add_job(
            self.cleanup_field_db_once,
            trigger=CronTrigger(
                hour=hour,
                minute=minute,
                second=second,
                timezone=self.tz,
            ),
            id=job_id,
            replace_existing=replace_existing,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=120,
        )
        logger.info(
            f"🧹已添加数据库清理任务：{job_id} -> 每天 {hour:02d}:{minute:02d}:{second:02d}"
        )

    def add_all_jobs(self, courts: Iterable[Court]) -> None:
        for court in courts:
            self.add_court_jobs(court)
        self.add_daily_cleanup_job()

    # ----------------------------
    # 生命周期
    # ----------------------------
    def start(self) -> None:
        logger.info("🚀定时任务调度器启动。")
        self.scheduler.start()

    def shutdown(self, wait: bool = True) -> None:
        logger.info("🛑定时任务调度器关闭。")
        self.scheduler.shutdown(wait=wait)

    def print_jobs(self) -> None:
        jobs = self.scheduler.get_jobs()
        if not jobs:
            logger.info("ℹ️当前没有已注册任务。")
            return

        for job in jobs:
            next_time = getattr(job, "next_run_time", None)
            if next_time is None:
                next_time = getattr(job, "next_fire_time", None)
            if next_time is None:
                next_time = getattr(job, "scheduled_fire_time", None)

            logger.info(
                f"📌job_id={getattr(job, 'id', '?')}, "
                f"next_time={next_time}, job_type={type(job).__name__}"
            )
