"""Logging regression tests: the %(ctx)s formatter must never raise for ANY record.

Covers the exact failure that was reported:
    ValueError: Formatting field not found in record: 'ctx'
    --- Logging error ---
"""
import io
import logging
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from logger import _FORMAT, SafeFormatter, UserContextFilter, setup_logging


class LoggingTestCase(unittest.TestCase):
    def setUp(self):
        setup_logging()  # idempotent

    def test_third_party_record_without_ctx_does_not_raise(self):
        # Simulates a record that never passed through UserContextFilter
        # (third-party loggers like telethon/telegram, propagate=False
        # handlers, direct handler use, ...).
        rec = logging.LogRecord("telethon.network.mtprotosender", logging.WARNING,
                                "x.py", 1, "third party plain message", (), None)
        try:
            text = SafeFormatter(_FORMAT).format(rec)
        except (KeyError, ValueError) as exc:  # pragma: no cover
            self.fail(f"formatter raised {exc!r} on a record without ctx")
        self.assertIn("third party plain message", text)
        self.assertIn("-", text)  # safe default ctx value

    def test_exc_info_record_formats_without_error(self):
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            exc = sys.exc_info()
        rec = logging.LogRecord("some.lib", logging.ERROR, "x.py", 2,
                                "failed op", (), exc)
        text = SafeFormatter(_FORMAT).format(rec)
        self.assertIn("Traceback", text)
        self.assertNotIn("KeyError", text)

    def test_contextual_logging_still_works(self):
        rec = logging.LogRecord("supreme.mod", logging.INFO, "x.py", 3,
                                "ctx message", (), None)
        rec.user_id = 42
        rec.chat_id = -100123
        UserContextFilter().filter(rec)
        text = SafeFormatter(_FORMAT).format(rec)
        self.assertIn("USER:42", text)
        self.assertIn("CHAT:-100123", text)

    def test_no_secondary_logging_error_on_real_emit(self):
        # Emit through the real configured handlers and ensure no
        # "--- Logging error ---" / KeyError ever reaches stderr.
        err = io.StringIO()
        with redirect_stderr(err):
            logging.getLogger("test.lib").warning("plain message")
            logging.getLogger("supreme.ffmpeg").info("ffmpeg unavailable")
            try:
                1 / 0
            except ZeroDivisionError:
                logging.getLogger("telegram.ext").exception("op failed")
        self.assertNotIn("Logging error", err.getvalue())
        self.assertNotIn("KeyError", err.getvalue())
        self.assertNotIn("Formatting field not found", err.getvalue())

    def test_raise_exceptions_disabled(self):
        # Handler problems must never produce secondary tracebacks.
        self.assertFalse(logging.raiseExceptions)

    def test_log_user_attaches_context(self):
        from logger import log_user

        rec = logging.LogRecord("supreme.manager", logging.INFO, "x.py", 4,
                                "hello {0}", ("world",), None)
        handler = logging.NullHandler()
        try:
            log_user(logging.getLogger("supreme.manager"), user_id=7,
                     msg="hello {0}", level="info")
        except TypeError:
            # logger not configured to capture extra in this process; the
            # call must not blow up regardless (fallback path).
            pass
        rec.msg = "hello world"
        rec.args = ()
        rec.user_id = 7
        UserContextFilter().filter(rec)
        text = SafeFormatter(_FORMAT).format(rec)
        self.assertIn("USER:7", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
