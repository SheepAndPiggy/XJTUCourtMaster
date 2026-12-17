import os
import secrets
from pathlib import Path
from typing import Any, Optional

# Maximum simultaneous booking requests per task, across all retry rounds.
MAX_BOOKING_LANES = 3
DEFAULT_BASE_DIR = Path(__file__).resolve().parents[2]
_ENV_FILE_VALUES: Optional[dict[str, str]] = None


def _load_env_file(base_path: Path) -> dict[str, str]:
    global _ENV_FILE_VALUES
    if _ENV_FILE_VALUES is not None:
        return _ENV_FILE_VALUES

    values: dict[str, str] = {}
    env_file = base_path / ".env"
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    _ENV_FILE_VALUES = values
    return values


def env_str(name: str, default: Optional[str] = None) -> Optional[str]:
    value = _ENV_FILE_VALUES.get(name) if _ENV_FILE_VALUES is not None else None
    if value is None:
        value = os.getenv(name)
    if value is None:
        return default
    value = value.strip()
    return value if value != "" else default


def env_int(name: str, default: int) -> int:
    value = env_str(name)
    if value is None:
        return int(default)
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"环境变量 {name} 必须是整数，当前值={value!r}") from exc


def env_float(name: str, default: float) -> float:
    value = env_str(name)
    if value is None:
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"环境变量 {name} 必须是数字，当前值={value!r}") from exc


def env_bool(name: str, default: bool = False) -> bool:
    value = env_str(name)
    if value is None:
        return bool(default)
    return value.lower() in {"1", "true", "yes", "y", "on"}


def env_path(name: str, default: str | Path) -> str:
    raw = env_str(name, str(default))
    return str(Path(raw).expanduser())


def _load_or_create_secret(secret_file: Path) -> str:
    """读取持久化的随机密钥；不存在则生成并落盘，保证重启后 session 不失效。

    仅当管理员未显式配置 SECRET_KEY 时使用，避免使用可预测的静态默认值。
    """
    try:
        if secret_file.exists():
            value = secret_file.read_text(encoding="utf-8").strip()
            if value:
                return value
        value = secrets.token_hex(32)
        secret_file.parent.mkdir(parents=True, exist_ok=True)
        secret_file.write_text(value + "\n", encoding="utf-8")
        try:
            secret_file.chmod(0o600)
        except OSError:
            pass
        return value
    except OSError:
        # 磁盘不可写时退化为随机密钥（每次启动更换，可接受）
        return secrets.token_hex(32)


def build_app_config(base_dir: str | Path | None = None) -> dict[str, Any]:
    base_path = Path(base_dir or DEFAULT_BASE_DIR).resolve()
    _load_env_file(base_path)
    data_dir = base_path / "data"

    xjtu_login_host = env_str("XJTU_LOGIN_HOST", "https://login.xjtu.edu.cn")
    xjtu_org_host = env_str("XJTU_ORG_HOST", "https://org.xjtu.edu.cn")
    xjtu_app_host = env_str("XJTU_APP_HOST", "http://202.117.17.144:8080")

    return {
        "SECRET_KEY": env_str("SECRET_KEY")
        or _load_or_create_secret(data_dir / ".secret_key"),
        "ADMIN_USERNAME": env_str("ADMIN_USERNAME", "admin"),
        "ADMIN_PASSWORD": env_str("ADMIN_PASSWORD", "admin"),
        "TZ_NAME": env_str("TZ_NAME", "Asia/Shanghai"),
        "DB_HOST": env_str("DB_HOST", "127.0.0.1"),
        "DB_PORT": env_int("DB_PORT", 3306),
        "DB_USER": env_str("DB_USER", "root"),
        "DB_PASSWORD": env_str("DB_PASSWORD", "admin"),
        "DB_NAME": env_str("DB_NAME", "xjtu_court_credict"),
        "AUTO_IMPORT_XLSX": env_bool("AUTO_IMPORT_XLSX", False),
        "VENUE_XLSX": env_path("VENUE_XLSX", data_dir / "venue.xlsx"),
        "FIELD_XLSX": env_path("FIELD_XLSX", data_dir / "field.xlsx"),
        "SCHEDULER_WORKERS": env_int("SCHEDULER_WORKERS", 24),
        "SCHEDULER_HOT_WORKERS": env_int("SCHEDULER_HOT_WORKERS", 12),
        "BOOKING_BOOT_LEAD_SECONDS": env_float("BOOKING_BOOT_LEAD_SECONDS", 45.0),
        "BOOKING_LOOP_LEAD_SECONDS": env_float("BOOKING_LOOP_LEAD_SECONDS", 55.0),
        "BOOKING_AUTH_PREWARM_LEAD_SECONDS": env_float(
            "BOOKING_AUTH_PREWARM_LEAD_SECONDS", 600.0
        ),
        "BOOKING_AUTH_CONFIRM_LEAD_SECONDS": env_float(
            "BOOKING_AUTH_CONFIRM_LEAD_SECONDS", 120.0
        ),
        "BOOKING_IMMEDIATE_OPEN_DELAY_SECONDS": env_float(
            "BOOKING_IMMEDIATE_OPEN_DELAY_SECONDS", 45.0
        ),
        "BOOKING_APP_JUMP_REUSE_SECONDS": env_float(
            "BOOKING_APP_JUMP_REUSE_SECONDS", 20.0
        ),
        "BOOKING_EARLY_SUBMIT_SECONDS": env_float("BOOKING_EARLY_SUBMIT_SECONDS", 5.0),
        "BOOKING_LOCAL_OPEN_BIAS_SECONDS": env_float(
            "BOOKING_LOCAL_OPEN_BIAS_SECONDS", 3.85
        ),
        "BOOKING_MAX_PARALLEL_SUBMITTERS": max(1, min(
            MAX_BOOKING_LANES, env_int("BOOKING_MAX_PARALLEL_SUBMITTERS", MAX_BOOKING_LANES)
        )),
        "BOOKING_TIME_SYNC_SAMPLES": env_int("BOOKING_TIME_SYNC_SAMPLES", 3),
        "BOOKING_APP_READY_LOCK_TIMEOUT": env_int("BOOKING_APP_READY_LOCK_TIMEOUT", 25),
        "BOOKING_STALE_SECONDS": env_int("BOOKING_STALE_SECONDS", 300),
        "APP_HOST": env_str("APP_HOST", "0.0.0.0"),
        "PORT": env_int("PORT", 5000),
        "FLASK_DEBUG": env_bool("FLASK_DEBUG", False),
        "XJTU_LOGIN_HOST": xjtu_login_host,
        "XJTU_ORG_HOST": xjtu_org_host,
        "XJTU_APP_HOST": xjtu_app_host,
        "XJTU_IMAGE_PREFIX": env_str(
            "XJTU_IMAGE_PREFIX",
            f"{xjtu_app_host.rstrip('/')}/web/upload/image",
        ),
        "XJTU_PUBLIC_KEY_PATH": env_path(
            "XJTU_PUBLIC_KEY_PATH",
            data_dir / "public_key.txt",
        ),
        "CAPTCHA_DB_PATH": env_path(
            "CAPTCHA_DB_PATH",
            data_dir / "captchas.data",
        ),
        "CAPTCHA_FETCH_WORKERS": env_int("CAPTCHA_FETCH_WORKERS", 8),
        "CAPTCHA_LOW_HOT": env_int("CAPTCHA_LOW_HOT", 6),
        "CAPTCHA_HIGH_HOT": env_int("CAPTCHA_HIGH_HOT", 10),
        "CAPTCHA_LOW_WARM": env_int("CAPTCHA_LOW_WARM", 3),
        "CAPTCHA_HIGH_WARM": env_int("CAPTCHA_HIGH_WARM", 5),
        "CAPTCHA_LOW_NORMAL": env_int("CAPTCHA_LOW_NORMAL", 3),
        "CAPTCHA_HIGH_NORMAL": env_int("CAPTCHA_HIGH_NORMAL", 4),
        "CAPTCHA_MAX_AGE_HOT": env_float("CAPTCHA_MAX_AGE_HOT", 60.0),
        "CAPTCHA_MAX_AGE_WARM": env_float("CAPTCHA_MAX_AGE_WARM", 45.0),
        "CAPTCHA_MAX_AGE_NORMAL": env_float("CAPTCHA_MAX_AGE_NORMAL", 45.0),
        "CAPTCHA_SUBMIT_RESERVE_PER_LANE": env_int("CAPTCHA_SUBMIT_RESERVE_PER_LANE", 10),
        "CAPTCHA_REALTIME_REFILL_ENABLED": env_bool("CAPTCHA_REALTIME_REFILL_ENABLED", True),
        "CAPTCHA_REALTIME_REFILL_INTERVAL": env_float("CAPTCHA_REALTIME_REFILL_INTERVAL", 0.12),
        "CAPTCHA_REALTIME_REFILL_TRIGGER_RATIO": env_float("CAPTCHA_REALTIME_REFILL_TRIGGER_RATIO", 0.6),
        "CAPTCHA_REALTIME_REFILL_BATCH_SIZE": env_int("CAPTCHA_REALTIME_REFILL_BATCH_SIZE", 3),
        "CAPTCHA_REALTIME_REFILL_THREADS": env_int("CAPTCHA_REALTIME_REFILL_THREADS", 2),
        "BOOKING_HOT_LEAD_SECONDS": env_float("BOOKING_HOT_LEAD_SECONDS", 9.0),
        "BOOKING_WARM_LEAD_SECONDS": env_float("BOOKING_WARM_LEAD_SECONDS", 8.0),
        "BOOKING_NORMAL_LEAD_SECONDS": env_float("BOOKING_NORMAL_LEAD_SECONDS", 7.0),
        "CAPTCHA_PREFILL_EXTRA_SECONDS": env_float("CAPTCHA_PREFILL_EXTRA_SECONDS", 35.0),
        "CAPTCHA_PREFILL_MAX_LEAD_SECONDS": env_float(
            "CAPTCHA_PREFILL_MAX_LEAD_SECONDS", 12.0
        ),
        "BOOKING_LOGIN_CONNECT_TIMEOUT": env_float(
            "BOOKING_LOGIN_CONNECT_TIMEOUT", 2.5
        ),
        "BOOKING_LOGIN_READ_TIMEOUT": env_float("BOOKING_LOGIN_READ_TIMEOUT", 5.0),
        "COURT_CLIENT_USER_AGENT": env_str(
            "COURT_CLIENT_USER_AGENT",
            "Dalvik/2.1.0 (Linux; U; Android 13; Pixel 7 Build/TQ3A.230805.001)",
        ),
        "COURT_DEFAULT_TIMEOUT": env_float("COURT_DEFAULT_TIMEOUT", 10.0),
        "COURT_PAY_CONNECT_TIMEOUT": env_float("COURT_PAY_CONNECT_TIMEOUT", 0.5),
        "COURT_PAY_READ_TIMEOUT": env_float("COURT_PAY_READ_TIMEOUT", 0.5),
        "COURT_REQUEST_RETRIES": env_int("COURT_REQUEST_RETRIES", 5),
        "COURT_REQUEST_BACKOFF": env_float("COURT_REQUEST_BACKOFF", 0.3),
        "COURT_VERIFY_SSL": env_bool("COURT_VERIFY_SSL", True),
        "COURT_CLIENT_APP_ID": env_str("COURT_CLIENT_APP_ID", "com.supwisdom.xjtu"),
        "COURT_BOOKING_APP_ID": env_int("COURT_BOOKING_APP_ID", 1659),
        "COURT_X_REQUESTED_WITH": env_str(
            "COURT_X_REQUESTED_WITH",
            env_str("COURT_CLIENT_APP_ID", "com.supwisdom.xjtu"),
        ),
        "COURT_REDIRECT_URI": env_str(
            "COURT_REDIRECT_URI",
            f"{xjtu_app_host.rstrip('/')}/web/cas/oauth2url.html",
        ),
        "COURT_PAY_TOKEN_SUFFIX": env_str(
            "COURT_PAY_TOKEN_SUFFIX",
            "synjoneshttp://202.117.17.144:8071",
        ),
        "SMS_FORWARDER_SECRET": env_str("SMS_FORWARDER_SECRET", None),
        "SMS_MFA_WAIT_SECONDS": env_int("SMS_MFA_WAIT_SECONDS", 180),
        "SMS_MFA_POLL_INTERVAL": env_float("SMS_MFA_POLL_INTERVAL", 2.0),
    }
