"""Every token the platform will host must also be redacted from logs.

``security.sanitize`` is applied at 40+ log sites before an error message is
written. Its token pattern used to require ``\\d{6,12}`` bot ids while every
acceptance path (``bot_hosting.TOKEN_RE``, ``shard/topology.TOKEN_RE``,
``bot_creator.TOKEN_RE``) allows ``\\d{5,12}``. So a token with a 5-digit bot
id could be hosted and then leak into supreme.log in full — a committed log is
a committed credential, and a bot token is full control of that bot.

The property that must hold is one-directional: redaction has to be *more*
permissive than validation. This test states it against the real regexes
rather than a hardcoded list, so adding a new acceptance path that widens the
id range fails here instead of leaking.

Run:  python -m unittest tests.test_token_redaction -v
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("BOT_TOKEN", "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
os.environ.setdefault("OWNER_ID", "111")

import security                                    # noqa: E402
from bot_creator import TOKEN_RE as CREATE_RE      # noqa: E402
from bot_hosting import TOKEN_RE as HOST_RE        # noqa: E402
from shard.topology import TOKEN_RE as SHARD_RE    # noqa: E402

SECRET = ("Ab_-1" * 8)[:35]      # 35 chars, the length every regex requires


def _hostable(token: str) -> bool:
    return bool(HOST_RE.fullmatch(token)
                or SHARD_RE.fullmatch(token)
                or CREATE_RE.search(token))


class RedactionCoversAcceptanceTest(unittest.TestCase):

    def test_every_hostable_id_length_is_redacted(self):
        leaked = []
        for digits in range(1, 16):
            token = "1" * digits + ":" + SECRET
            if _hostable(token) and security.sanitize(token) == token:
                leaked.append((digits, token))
        self.assertEqual(leaked, [],
                         f"hostable tokens that sanitize() would leave in the "
                         f"log: {[d for d, _ in leaked]} digits")

    def test_five_digit_bot_id_is_redacted(self):
        """The specific shape that used to slip through."""
        token = "12345:" + SECRET
        self.assertTrue(_hostable(token),
                        "precondition: a 5-digit id must be hostable, "
                        "otherwise this test proves nothing")
        self.assertEqual(security.sanitize(token), "<REDACTED_TOKEN>")

    def test_redaction_survives_embedding_in_a_log_line(self):
        line = f"clone failed for 1234567:{SECRET} while starting polling"
        out = security.sanitize(line)
        self.assertNotIn(SECRET, out)
        self.assertIn("<REDACTED_TOKEN>", out)
        self.assertIn("clone failed for", out, "surrounding text must survive")

    def test_token_in_an_exception_message_is_redacted(self):
        """The real call shape: sanitize(str(e))."""
        try:
            raise RuntimeError(f"Unauthorized for 12345:{SECRET}")
        except RuntimeError as exc:
            out = security.sanitize(str(exc))
        self.assertNotIn(SECRET, out)

    def test_redaction_is_strictly_more_permissive_than_validation(self):
        """The invariant, stated directly: nothing any acceptance regex takes
        may escape the redactor."""
        accepted = ["1" * d + ":" + SECRET for d in range(5, 13)]
        self.assertTrue(accepted, "expected some accepted shapes")
        for token in accepted:
            self.assertTrue(_hostable(token), token)
            self.assertNotEqual(security.sanitize(token), token,
                                f"accepted but not redacted: {token}")

    def test_ordinary_numbers_are_not_over_redacted(self):
        """Widening the token pattern must not start eating normal text —
        an over-eager redactor destroys the diagnostics it is protecting."""
        for text in ("took 12345 ms", "chat 12345: hello", "v1.2.3",
                     "user 99999999 joined", "12:34:56 elapsed"):
            self.assertEqual(security.sanitize(text), text,
                             f"over-redacted: {text!r}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
