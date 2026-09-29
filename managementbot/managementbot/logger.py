import logging
import sys
from pathlib import Path

from config import config


class UserContextFilter(logging.Filter):
    """Attach user/chat context to log records via record attrs set by callers."""

    def filter(self, record):
        uid = getattr(record, "user_id", None)
        cid = getattr(record, "chat_id", None)
        parts = []
        if uid is not None:
            parts.append(f"USER:{uid}")
        if cid is not None:
            parts.append(f"CHAT:{cid}")
        record.ctx = (" " + " ".join(parts)) if parts else "-"
        return True


class SafeFormatter(logging.Formatter):
    """Formatter that can never fail on a missing 'ctx' field.

    The UserContextFilter normally injects 'ctx' for contextual logging, but
    third-party records (telethon, python-telegram-bot, ffmpeg probes, ...)
    may reach a handler without passing through that filter. This class
    guarantees a safe default ('-') on EVERY record before formatting, so
    logging never raises KeyError/ValueError or emits a secondary traceback.
    """

    def format(self, record):
        if not hasattr(record, "ctx"):
            record.ctx = "-"
        return super().format(record)


_FORMAT = "%(asctime)s [%(levelname)s]%(ctx)s %(name)s: %(message)s"

_configured = False


def setup_logging():
    global _configured
    if _configured:
        return
    _configured = True

    # Windows consoles default to cp1252 and crash on Unicode (banner, emoji,
    # non-ASCII log lines). Make both streams UTF-8 before anything is printed.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    # Never emit a secondary "--- Logging error ---" traceback from handlers.
    logging.raiseExceptions = False

    root = logging.getLogger()
    root.setLevel(getattr(logging, config.LOG_LEVEL, logging.INFO))
    root.addFilter(UserContextFilter())

    fmt = SafeFormatter(_FORMAT)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)

    log_file = Path(config.LOG_DIR) / "supreme.log"
    try:
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError:
        pass

    # Noisy libs
    for noisy in ("httpx", "httpcore", "telegram._httputils", "telethon.network.mtprotosender",
                  "moviepy", "PIL", "urllib3", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.ERROR)


def get_logger(name: str = "supreme") -> logging.Logger:
    return logging.getLogger(name)


def log_user(logger: logging.Logger, user_id: int, level: str = "info", msg: str = "", *args):
    """Log with USER context attached."""
    fn = getattr(logger, level, logger.info)
    extra = {"user_id": user_id}
    try:
        fn(msg, *args, extra=extra)
    except TypeError:
        fn(msg, *args)
