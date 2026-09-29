"""Performance regression audit — every metric in its OWN process.

The first version of this ran all metrics in one process and produced four
false regressions. Cause: logging setup in this codebase starts a
QueueListener background thread, and once it exists it contends with every
later measurement in the same process. Database writes appeared 89% slower and
hosted-command dispatch 13% slower; re-measured in isolation both were
identical or faster.

So each metric below is measured in a fresh interpreter, best of N runs, and
only then compared. Copy this file verbatim into both trees.

Usage:  python perf_audit.py            # full sweep
        python perf_audit.py --quick    # fewer repeats
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
QUICK = "--quick" in sys.argv

# (key, repeats, n, body) — body runs inside the child, in the child's cwd.
METRICS = [
    ("log.plain", 5, 2000, """
import tempfile as _tf, os as _os
from config import config as _cfg
_cfg.LOG_DIR = _os.path.join(_tf.mkdtemp(), "logs")
_os.makedirs(_cfg.LOG_DIR, exist_ok=True)
from logger import setup_logging, get_logger
setup_logging(); log = get_logger("audit")
def fn(): log.info("audit message")
"""),
    ("log.with_user_ctx", 5, 2000, """
import tempfile as _tf, os as _os
from config import config as _cfg
_cfg.LOG_DIR = _os.path.join(_tf.mkdtemp(), "logs")
_os.makedirs(_cfg.LOG_DIR, exist_ok=True)
from logger import setup_logging, get_logger
setup_logging(); log = get_logger("audit")
def fn(): log.info("audit message", extra={"user_id": 4242, "chat_id": -100999})
"""),
    ("log.exception", 5, 2000, """
import tempfile as _tf, os as _os
from config import config as _cfg
_cfg.LOG_DIR = _os.path.join(_tf.mkdtemp(), "logs")
_os.makedirs(_cfg.LOG_DIR, exist_ok=True)
from logger import setup_logging, get_logger
setup_logging(); log = get_logger("audit")
def fn(): log.error("failed")
"""),
    ("db.write", 7, 1500, """
from database import Database
import tempfile, os
db = Database(path=os.path.join(tempfile.mkdtemp(), "a.db"))
if hasattr(db, "upsert_user"): db.upsert_user(1000, "u")
def fn():
    with db._lock, db._conn:
        db._conn.execute("UPDATE users SET username=? WHERE telegram_id=?", ("y", 1000))
"""),
    ("db.read", 7, 3000, """
from database import Database
import tempfile, os
db = Database(path=os.path.join(tempfile.mkdtemp(), "a.db"))
if hasattr(db, "upsert_user"): db.upsert_user(1000, "u")
def fn():
    with db._lock:
        db._conn.execute("SELECT * FROM users WHERE telegram_id=?", (1000,)).fetchone()
"""),
    ("db.write_realistic_50k", 5, 1200, """
from database import Database
import tempfile, os
db = Database(path=os.path.join(tempfile.mkdtemp(), "a.db"))
if hasattr(db, "upsert_user"):
    pad = "x" * 200
    for i in range(50000): db.upsert_user(1000 + i, "u%d" % i)
def fn():
    with db._lock, db._conn:
        db._conn.execute("UPDATE users SET username=? WHERE telegram_id=?", ("y", 1000))
"""),
    ("tiers.tier", 7, 5000, """
from database import Database
import tiers, tempfile, os
db = Database(path=os.path.join(tempfile.mkdtemp(), "a.db"))
if hasattr(db, "upsert_user"): db.upsert_user(555000, "bench")
def fn(): tiers.tier(db, 555000)
"""),
    ("tiers.has_active_service", 7, 5000, """
from database import Database
import tiers, tempfile, os
db = Database(path=os.path.join(tempfile.mkdtemp(), "a.db"))
if hasattr(db, "upsert_user"): db.upsert_user(555000, "bench")
def fn(): tiers.has_active_service(db, 555000)
"""),
    ("dash.no_flags", 5, 500, """
import asyncio, datetime
from telegram import Chat, Message, Update, User
from telegram.ext import CallbackContext
from hosted_bots import app as hosted_app, core
OWNER, CHAT = 111, -1001234567890
core.BOT_OWNERS[5001] = OWNER
async def cb(u, c): return None
wrapped = hosted_app._dash(cb)
class RecBot:
    id = 5001
    async def send_message(self, *a, **k): return None
class App:
    def __init__(s, b):
        s.bot = b; s.bot_data = {"hosted_commands_open": True}
        s.chat_data = {}; s.user_data = {}
        s.update_queue = None; s.job_queue = None; s.persistence = None
def make(text):
    msg = Message(message_id=1, date=datetime.datetime.now(),
                  chat=Chat(id=CHAT, type="supergroup"),
                  from_user=User(id=OWNER, first_name="o", is_bot=False), text=text)
    msg.set_bot(RecBot())
    ctx = CallbackContext(application=App(msg.get_bot()), chat_id=CHAT, user_id=OWNER)
    ctx.args = text.split()[1:]
    return Update(update_id=1, message=msg), ctx
def fn(): asyncio.run(wrapped(*make("!ping")))
"""),
    ("dash.raw_flag", 5, 500, """
import asyncio, datetime
from telegram import Chat, Message, Update, User
from telegram.ext import CallbackContext
from hosted_bots import app as hosted_app, core
OWNER, CHAT = 111, -1001234567890
core.BOT_OWNERS[5001] = OWNER
async def cb(u, c): return None
wrapped = hosted_app._dash(cb)
class RecBot:
    id = 5001
    async def send_message(self, *a, **k): return None
    async def delete_message(self, *a, **k): return True
class App:
    def __init__(s, b):
        s.bot = b; s.bot_data = {"hosted_commands_open": True}
        s.chat_data = {}; s.user_data = {}
        s.update_queue = None; s.job_queue = None; s.persistence = None
def make(text):
    msg = Message(message_id=1, date=datetime.datetime.now(),
                  chat=Chat(id=CHAT, type="supergroup"),
                  from_user=User(id=OWNER, first_name="o", is_bot=False), text=text)
    msg.set_bot(RecBot())
    ctx = CallbackContext(application=App(msg.get_bot()), chat_id=CHAT, user_id=OWNER)
    ctx.args = text.split()[1:]
    return Update(update_id=1, message=msg), ctx
def fn(): asyncio.run(wrapped(*make("!ping -r")))
"""),
    ("dash.asyncio_run_baseline", 5, 500, """
import asyncio
async def noop(): return None
def fn(): asyncio.run(noop())
"""),
    ("flags.parse", 7, 5000, """
from hosted_bots import app as hosted_app
def fn(): hosted_app._parse_hosted_flags("!nc1 -q -t 5s hello")
"""),
    ("ai.session_get", 5, 300, """
import asyncio
from hosted_bots import ai
def fn(): asyncio.run(ai._get_session())
"""),
    ("nc.renames_per_sec", 3, 1, """
import asyncio, time
from hosted_bots import core
OWNER, CHAT = 4242, -100999
class Bot:
    def __init__(self): self.id = 7001; self.n = 0
    async def set_chat_title(self, chat_id, title, **kw):
        await asyncio.sleep(0.002); self.n += 1
async def run():
    b = Bot(); core.TENANT_BOTS[OWNER] = [b]; core.TENANT_DELAYS[OWNER] = 0.0
    t = asyncio.create_task(core._nc_worker(OWNER, CHAT, ["A", "B", "C"], 0.0))
    t0 = time.perf_counter(); await asyncio.sleep(1.0); el = time.perf_counter() - t0
    t.cancel()
    try: await t
    except asyncio.CancelledError: pass
    return b.n / el
_value = asyncio.run(run())
"""),
    ("startup.import_ms", 3, 1, """
_value = None
"""),
]

CHILD = """
import os, sys, time
HERE = {here!r}
sys.path.insert(0, HERE); os.chdir(HERE)
os.environ.setdefault("BOT_TOKEN", "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
os.environ.setdefault("OWNER_ID", "111")
{body}
def _emit(v):
    # Marker, not "last line of stdout": this tree's logging runs through a
    # QueueListener on a background thread that can still be draining records
    # after the measurement is printed, so the last line is not reliably the
    # result. Stop the listener and flush first, then emit a tagged line.
    # chr(10) rather than a backslash-n escape: this template is itself a
    # Python string, and an escape here would be expanded one level too early
    # and land in the child as a raw newline inside a string literal.
    try:
        import logging
        try:
            import runtime
            if getattr(runtime, "_LISTENER", None) is not None:
                runtime.stop_shard_logging()
        except Exception:
            pass
        for h in logging.getLogger().handlers:
            try: h.flush()
            except Exception: pass
    except Exception:
        pass
    sys.stdout.write("__RESULT__" + repr(v) + chr(10))
    sys.stdout.flush()

if "_value" in dir():
    _emit(_value); sys.exit(0)
best = float("inf")
for _ in range({reps}):
    t0 = time.perf_counter()
    for _ in range({n}):
        fn()
    best = min(best, (time.perf_counter() - t0) / {n} * 1e6)
_emit(best)
"""

IMPORT_CHILD = (
    "import os,sys,time;"
    "HERE={here!r};os.chdir(HERE);sys.path.insert(0,HERE);"
    "os.environ.setdefault('BOT_TOKEN','1:A');os.environ.setdefault('OWNER_ID','111');"
    "t=time.perf_counter();"
    "import management_bot, bot_hosting, userbot_manager, database, tiers, hosted_bots.app;"
    "print('__RESULT__'+repr((time.perf_counter()-t)*1000))"
)


def run_child(code):
    p = subprocess.run([sys.executable, "-c", code], capture_output=True,
                       text=True, cwd=HERE)
    if p.returncode != 0:
        return None, (p.stderr or "").strip().splitlines()[-1:] or ["?"]
    for line in p.stdout.splitlines():
        if line.startswith("__RESULT__"):
            return line[len("__RESULT__"):], None
    return None, (p.stderr or "no __RESULT__ marker").strip().splitlines()[-1:]


def collect():
    out = {}
    for key, reps, n, body in METRICS:
        reps = 2 if QUICK else reps
        n = max(50, n // 4) if QUICK else n
        if key == "startup.import_ms":
            vals = []
            for _ in range(3):
                v, err = run_child(IMPORT_CHILD.format(here=HERE))
                if v is None:
                    break
                vals.append(float(v))
            out[key] = min(vals) if vals else None
            continue
        if key == "nc.renames_per_sec":
            vals = []
            for _ in range(reps):
                v, err = run_child(CHILD.format(here=HERE, body=body,
                                                reps=reps, n=n))
                if v is None:
                    out[key] = None
                    break
                vals.append(float(v))
            out[key] = max(vals) if vals else None
            continue
        vals = []
        for _ in range(3):
            v, err = run_child(CHILD.format(here=HERE, body=body,
                                            reps=reps, n=n))
            if v is None:
                out[key] = None
                print(f"  !! {key}: child failed: {err}", file=sys.stderr)
                break
            vals.append(float(v))
        else:
            out[key] = min(vals)
    return out


if __name__ == "__main__":
    label = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else "tree"
    res = collect()
    print(json.dumps({"label": label, "results": res}))
