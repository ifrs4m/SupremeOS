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
    """Configure logging for single-process mode.

    This delegates to ``runtime.setup_shard_logging`` rather than configuring
    handlers here, for two reasons:

    1. **Non-blocking writes.** ``logging.FileHandler`` writes synchronously on
       whatever thread logs — in single-process mode that is the event loop
       thread, so a slow disk stalls every bot reply. The runtime path puts a
       ``QueueHandler`` on the loop and drains it on a listener thread.
    2. **No drift.** Two independent copies of the root-logging setup is how
       ``ctx`` handling and the noisy-library levels quietly diverged before.
       One code path means single mode and sharded mode behave identically,
       which also makes a sharding bug reproducible without the supervisor.
    """
    global _configured
    if _configured:
        return
    _configured = True

    import runtime
    runtime.setup_shard_logging("main")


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
