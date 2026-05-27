"""
日志管理
"""

import re
import logging
import logging.config
from logging.handlers import RotatingFileHandler
from pathlib import Path


class SanitizingFormatter(logging.Formatter):
    PUNCT = r""".,!?;:'"()[]{}<>@#$%^&*_+=\-\/\\|~`，。！？；：、“”‘’（）【】《》…—·￥"""
    pattern = re.compile(rf"[^0-9A-Za-z\u4e00-\u9fff{re.escape(PUNCT)}\s]+")

    def format(self, record: logging.LogRecord) -> str:
        msg = record.getMessage()

        msg = re.sub(self.pattern, "", msg)
        if len(msg) > 200:
            msg = msg[:200] + "...(truncated)"

        # 临时替换 record.msg/args，避免影响其它 handler
        original_msg, original_args = record.msg, record.args
        record.msg, record.args = msg, ()
        try:
            return super().format(record)
        finally:
            record.msg, record.args = original_msg, original_args


class SuppressSchedulerMissedRunFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not record.name.startswith("apscheduler."):
            return True
        message = record.getMessage()
        return not (
            message.startswith("Run time of job ")
            and " was missed by " in message
        )


def setup_logging(log_dir: str = "logs", level: str = "INFO") -> None:
    Path(log_dir).mkdir(parents=True, exist_ok=True)

    # 统一格式：时间、等级、模块、行号、消息
    fmt = "%(asctime)s | %(levelname)s | %(name)s:%(lineno)d | %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"

    root = logging.getLogger()
    root.setLevel(level)

    # 清理重复 handler（防止重复初始化时日志重复输出）
    if root.handlers:
        root.handlers.clear()

    # 日志文件使用自定义的模板
    formatter = SanitizingFormatter(fmt=fmt, datefmt=datefmt)
    suppress_missed_runs = SuppressSchedulerMissedRunFilter()

    # 控制台
    console = logging.StreamHandler()
    console.setLevel(level)
    console.setFormatter(logging.Formatter(fmt=fmt, datefmt=datefmt))
    console.addFilter(suppress_missed_runs)

    # 文件轮转：app.log
    app_file = RotatingFileHandler(
        filename=str(Path(log_dir) / "app.log"),
        maxBytes=10 * 1024 * 1024,   # 10MB
        backupCount=5,
        encoding="utf-8",
    )
    app_file.setLevel(level)
    app_file.setFormatter(formatter)
    app_file.addFilter(suppress_missed_runs)

    # 错误日志单独落盘：error.log
    err_file = RotatingFileHandler(
        filename=str(Path(log_dir) / "error.log"),
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    err_file.setLevel("ERROR")
    err_file.setFormatter(formatter)
    err_file.addFilter(suppress_missed_runs)

    root.addHandler(console)
    root.addHandler(app_file)
    root.addHandler(err_file)

    # 第三方库降噪
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
