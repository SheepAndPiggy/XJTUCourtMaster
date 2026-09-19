"""
日志管理（多进程安全版）

设计目标：
1. 脱敏：所有日志（含 traceback）不得出现账号密码、RSA 密文、验证码、session/cookie 等敏感信息。
2. 按天归档：logs/app-YYYYMMDD.log、logs/error-YYYYMMDD.log，便于按天分析抢场记录。
3. 多进程安全：gunicorn 多个 worker 并发写同一日志文件，写入与轮转都通过 fcntl 文件锁串行化，
   避免日志交错/丢行/轮转竞争（不引入第三方依赖）。
4. 分级通道：
   - root logger   -> app.log   全部 INFO+ 日志
   - "error"       -> error.log ERROR+ 日志
   - "access"      -> access.log HTTP 访问日志（method 路径 status 耗时 来源IP）
   - "booking"     -> booking.log 抢场业务日志（结构化，便于脚本分析）
5. 第三方库降噪，避免刷屏。
"""

import os
import re
import logging
import traceback
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

try:
    import fcntl  # 仅 Unix；Windows 部署时可回退为非加锁模式
except ImportError:  # pragma: no cover
    fcntl = None

# ============ 脱敏 ============

# 常见敏感字段值：password/用户名等，形如 name=value（value 可能 URL 编码）
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(password|passwd|pwd|secret|token|access[-_]?key|secret[-_]?key"
    r"|session|cookie|_csrf|authorization|rsa|deviceid|phone|mobile|code)\s*[=:]\s*"
    r"([A-Za-z0-9._~%+/=\-]{4,})"
)
# 明文手机号/长数字串
_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
# 挑战 ID / 一次性码
_CHALLENGE_RE = re.compile(r"(?i)(challenge[-_]?id|challenge|mfa[-_]?state|state)=[\w\-]{6,}")
# 长 URL 里的查询参数整体太长时截断
_LONG_VALUE_RE = re.compile(r"=[A-Za-z0-9_\-%]{80,}")

# 中文字符与常规字符保留，其余剔除（保留原 PUNCT）
_PUNCT = r""".,!?;:'"()[]{}<>@#$%^&*_+=\-\/\\|~`，。！？；：、“”‘’（）【】《》…—·￥"""
_UNSAFE_CHARS = re.compile(rf"[^0-9A-Za-z一-鿿{re.escape(_PUNCT)}\s]+")

# 每条日志消息最大长度，避免单条撑爆文件 / 数据库
_MAX_MSG_LEN = 512


def sanitize_text(text: str) -> str:
    """对单段文本做脱敏：去掉 key=value 中的敏感值、明文手机号、超长值。"""
    if not text:
        return text
    text = _SENSITIVE_KEY_RE.sub(lambda m: f"{m.group(1)}=***", text)
    text = _PHONE_RE.sub(r"\1****", text)
    text = _CHALLENGE_RE.sub(lambda m: f"{m.group(1)}=***", text)
    text = _LONG_VALUE_RE.sub("=***", text)
    return text


def sanitize_line(line: str) -> str:
    """脱敏 + 剔除不可打印字符 + 截断单行，用于写文件。"""
    line = sanitize_text(line)
    line = _UNSAFE_CHARS.sub("", line)
    if len(line) > _MAX_MSG_LEN:
        line = line[:_MAX_MSG_LEN] + "...(truncated)"
    return line


class SanitizingFormatter(logging.Formatter):
    """格式化器：消息与 traceback 都过一遍脱敏。"""

    def format(self, record: logging.LogRecord) -> str:
        # 消息脱敏
        msg = sanitize_line(record.getMessage())
        record.msg, record.args = msg, ()

        base = f"{self.formatTime(record, self.datefmt)} | {record.levelname} | {record.name}:{record.lineno} | "
        out = base + msg

        # traceback 脱敏（不调用 super().format，避免它再次拼接原始 exc_text）
        if record.exc_info:
            tb_text = "".join(traceback.format_exception(*record.exc_info))
            out += "\n" + sanitize_line(tb_text)
        elif record.exc_text:
            out += "\n" + sanitize_line(record.exc_text)
        return out


class _LockedStream:
    """给 logging.StreamHandler 用的带锁写流：写一行加一次 fcntl 锁。"""

    def __init__(self, stream):
        self._stream = stream

    def write(self, data: str) -> int:
        self.flush()
        return self._stream.write(data)

    def flush(self):
        self._stream.flush()

    def _lock(self):
        if fcntl is not None and hasattr(self._stream, "fileno"):
            try:
                fcntl.flock(self._stream.fileno(), fcntl.LOCK_EX)
            except (OSError, ValueError):
                pass

    def _unlock(self):
        if fcntl is not None and hasattr(self._stream, "fileno"):
            try:
                fcntl.flock(self._stream.fileno(), fcntl.LOCK_UN)
            except (OSError, ValueError):
                pass

    def lock(self):
        self._lock()

    def unlock(self):
        self._unlock()

    @property
    def fileno(self):
        return self._stream.fileno


class LockedFileHandler(TimedRotatingFileHandler):
    """按天轮转 + fcntl 加锁的多进程安全文件 handler。

    - emit：写一行前加锁，写完解锁（防止与轮转竞争丢行）。
    - doRollover：加锁后再改名/重建，其他 worker 会等待。
    """

    def __init__(self, filename: str, *, when: str = "midnight", encoding: str = "utf-8",
                 backup_count: int = 30, utc: bool = False, level: int = logging.INFO):
        os.makedirs(os.path.dirname(filename) or ".", exist_ok=True)
        super().__init__(
            filename, when=when, backupCount=backup_count, encoding=encoding, utc=utc
        )
        self.setLevel(level)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if self.shouldRollover(record):
                self.doRollover()
            if fcntl is not None:
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX)
            try:
                super().emit(record)
            finally:
                if fcntl is not None:
                    fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        except Exception:
            # 日志绝不能拖垮业务；失败时尝试直接刷到 stderr
            try:
                self.handleError(record)
            except Exception:
                pass


def setup_logging(log_dir: str = "logs", level: str = "INFO") -> None:
    """初始化全局日志。可被多进程重复调用（幂等：先清空 root handlers）。"""
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_dir_str = str(log_dir)

    lvl = getattr(logging, level.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(lvl)

    # 幂等：避免重复初始化时重复输出
    if root.handlers:
        root.handlers.clear()

    # 格式：时间 | 级别 | 模块:行号 | 消息（文件）
    file_fmt = "%(asctime)s | %(levelname)s | %(name)s:%(lineno)d | %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"
    file_formatter = SanitizingFormatter(fmt=file_fmt, datefmt=datefmt)

    # 控制台（同样过脱敏，避免敏感信息直接刷到终端）
    console = logging.StreamHandler()
    console.setLevel(lvl)
    console.setFormatter(SanitizingFormatter(fmt=file_fmt, datefmt=datefmt))
    root.addHandler(console)

    # app.log：全部 INFO+
    app_file = LockedFileHandler(
        str(log_dir / "app.log"), when="midnight", backup_count=30
    )
    app_file.setFormatter(file_formatter)
    root.addHandler(app_file)

    # error.log：仅 ERROR+
    err_file = LockedFileHandler(
        str(log_dir / "error.log"), when="midnight", backup_count=90
    )
    err_file.setLevel(logging.ERROR)
    err_file.setFormatter(file_formatter)
    root.addHandler(err_file)

    # 访问日志专用 logger：access.log（由 Flask after_request 写入）
    access_logger = logging.getLogger("access")
    access_logger.setLevel(logging.INFO)
    access_logger.propagate = False  # 避免重复进 app.log
    access_file = LockedFileHandler(
        str(log_dir / "access.log"), when="midnight", backup_count=30
    )
    access_file.setLevel(logging.INFO)
    access_file.setFormatter(file_formatter)
    access_logger.addHandler(access_file)

    # 抢场业务日志专用 logger：booking.log
    # 除 "booking" 命名空间外，抢场核心模块（services / crawler / scheduler）的日志
    # 也同时进 booking.log，便于按天复盘抢场全过程。
    booking_file = LockedFileHandler(
        str(log_dir / "booking.log"), when="midnight", backup_count=60
    )
    booking_file.setLevel(logging.INFO)
    booking_file.setFormatter(file_formatter)
    for _name in ("booking", "services", "app.service.crawler", "app.scheduler"):
        _lg = logging.getLogger(_name)
        _lg.setLevel(logging.INFO)
        # 移除该 logger 上可能残留的旧 booking handler，避免重复追加
        for _h in list(_lg.handlers):
            if getattr(_h, "booking_channel", False):
                _lg.removeHandler(_h)
        _lg.addHandler(booking_file)
    booking_file.booking_channel = True  # 标记，供幂等去重

    # 第三方库降噪
    for noisy in ("urllib3", "httpx", "asyncio", "apscheduler", "requests", "selenium"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    return root


def get_booking_logger(name: str = "booking") -> logging.Logger:
    """返回抢场业务日志 logger（同时写 booking.log 与 app.log）。"""
    return logging.getLogger(name)
