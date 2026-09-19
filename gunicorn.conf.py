import os
from pathlib import Path

bind = os.getenv(
    "GUNICORN_BIND", f"{os.getenv('APP_HOST', '0.0.0.0')}:{os.getenv('PORT', '5000')}"
)
workers = int(os.getenv("GUNICORN_WORKERS", os.getenv("WEB_CONCURRENCY", "25")))
timeout = int(os.getenv("GUNICORN_TIMEOUT", "120"))

# 访问日志/错误日志落盘到 logs/ 目录（进程启动时创建）
_log_dir = Path(os.getenv("LOG_DIR", "logs"))
_log_dir.mkdir(parents=True, exist_ok=True)

accesslog = os.getenv("GUNICORN_ACCESSLOG", str(_log_dir / "gunicorn-access.log"))
errorlog = os.getenv("GUNICORN_ERRORLOG", str(_log_dir / "gunicorn-error.log"))
access_log_format = os.getenv(
    "GUNICORN_ACCESS_LOG_FORMAT",
    '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" %(L)s',
)
capture_output = os.getenv("GUNICORN_CAPTURE_OUTPUT", "true").lower() in {
    "1",
    "true",
    "yes",
    "on",
}

proc_name = os.getenv("GUNICORN_PROC_NAME", "xjtucourtmaster")
