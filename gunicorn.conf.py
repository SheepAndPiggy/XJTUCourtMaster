import os

bind = os.getenv(
    "GUNICORN_BIND", f"{os.getenv('APP_HOST', '0.0.0.0')}:{os.getenv('PORT', '5000')}"
)
workers = int(os.getenv("GUNICORN_WORKERS", os.getenv("WEB_CONCURRENCY", "25")))
timeout = int(os.getenv("GUNICORN_TIMEOUT", "120"))

accesslog = os.getenv("GUNICORN_ACCESSLOG", "-")
errorlog = os.getenv("GUNICORN_ERRORLOG", "-")
capture_output = os.getenv("GUNICORN_CAPTURE_OUTPUT", "true").lower() in {
    "1",
    "true",
    "yes",
    "on",
}

proc_name = os.getenv("GUNICORN_PROC_NAME", "xjtucourtmaster")
