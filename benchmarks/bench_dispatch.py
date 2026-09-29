"""Benchmark: cost of PTB's per-update handler scan for the SUPREME hosted-bot
app layout (89 commands x 2 handlers each = CommandHandler + PrefixHandler),
vs. a consolidated single-PrefixHandler layout.

Runs fully offline: no network, no polling. We only exercise
Application.process_update() -> the dispatch/matching path, which is exactly
the CPU work that happens on the single event loop for EVERY incoming
Telegram message on EVERY bot.
"""
import asyncio
import statistics
import time

from telegram import Chat, Message, Update, User
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          MessageHandler, PrefixHandler, filters)

FAKE_TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
PREFIXES = ["!", ".", "?", "b!"]

# The real command list pulled from hosted_bots/app.py (89 _reg calls)
COMMANDS = (
    ["hindinc", "urdunc", "bengalnc", "biharinc", "chinesenc", "engnc",
     "emonc", "nc1", "nc2", "nc3", "nc4", "nc5", "knc", "anc", "fnc",
     "ncheart", "ncflag", "dotzkeng", "nccurly", "timenc", "flowernc",
     "namenc", "wizard", "whitenc", "blacknc", "flagemo", "firenc", "hotnc",
     "waternc", "lavanc", "hellnc", "symbolnc", "flagncnc", "gamenc",
     "toolnc", "loopnc", "carnc", "handnc", "humannc", "moonnc", "kissnc",
     "foodnc", "animalnc", "goodncraid", "mync",
     "slide1", "slide2", "slide3", "spam1", "spam2", "spam3", "spam4",
     "raidspam", "stopraidspam", "myspam", "picspam", "stoppicspam",
     "savephoto", "savepic", "savegc", "savegcpic", "startphoto",
     "stopphoto", "clearphotos", "listphotos", "clearphoto", "listphoto",
     "clearpics", "listpics", "gc", "stopgc", "rep",
     "stopnc", "ncstatus", "stopspam", "stopslide", "stopall", "delme",
     "ban", "unban", "mute", "unmute", "warn", "warnings", "clearwarns",
     "setwarnlimit", "kick", "promote", "demote", "admin",
     "del", "purge", "purgeoff", "deleteallhistory",
     "stopdeleteallhistory", "deluser", "stopdeluser", "delall", "stopdelall",
     "blocknc", "stopblocknc", "ai", "clearai", "open", "close", "delay",
     "hi", "tr", "st", "fontsetup", "fontall", "ft", "fontrestore",
     "addsudo", "delsudo", "sudos", "checkadmin", "connectos", "leaveall",
     "autoreply", "stopautoreply", "react", "stopreact", "reactall",
     "stopreactall", "reactuser", "stopreactuser", "reactdebug", "ping",
     "botstatus", "godmode", "stopgodmode", "pfpswipe", "uptime", "stats",
     "gcnclock", "gcncunlock", "bye", "help", "start"]
    + [f"savepic{i}" for i in range(1, 11)]
    + [f"savegc{i}" for i in range(1, 11)]
)


async def _noop(update, context):
    return None


def build_current() -> Application:
    """Exactly what hosted_bots/app.py does today."""
    app = Application.builder().token(FAKE_TOKEN).build()
    for cmd in COMMANDS:
        app.add_handler(CommandHandler(cmd, _noop))
        app.add_handler(PrefixHandler(PREFIXES, cmd, _noop))
    for pat in (r"^connectos:", r"^reconnectos:", r"^reconnectos_bot:", r"^font:"):
        app.add_handler(CallbackQueryHandler(_noop, pattern=pat))
    app.add_handler(MessageHandler(filters.Regex(r"^h[!./?]\s*\w+"), _noop))
    app.add_handler(MessageHandler(filters.ALL, _noop))
    return app


def build_consolidated() -> Application:
    """One PrefixHandler covering every prefix incl. '/' -> 1 entry per cmd."""
    app = Application.builder().token(FAKE_TOKEN).build()
    for cmd in COMMANDS:
        app.add_handler(PrefixHandler(PREFIXES + ["/"], cmd, _noop))
    for pat in (r"^connectos:", r"^reconnectos:", r"^reconnectos_bot:", r"^font:"):
        app.add_handler(CallbackQueryHandler(_noop, pattern=pat))
    app.add_handler(MessageHandler(filters.Regex(r"^h[!./?]\s*\w+"), _noop))
    app.add_handler(MessageHandler(filters.ALL, _noop))
    return app


def make_update(text: str) -> Update:
    user = User(id=111, first_name="t", is_bot=False)
    chat = Chat(id=-1001234567890, type="supergroup", title="grp")
    msg = Message(message_id=1, date=None, chat=chat, from_user=user, text=text)
    return Update(update_id=1, message=msg)


def dispatch_scan(app, update):
    """Replicates PTB Application.process_update()'s MATCHING loop exactly
    (telegram/ext/_application.py: iterate handlers, check_update, break on
    first match) minus the coroutine dispatch, so it runs offline.
    Returns (microseconds, handlers_scanned)."""
    t0 = time.perf_counter()
    scanned = 0
    for handlers in [v.copy() for v in app.handlers.values()]:
        for handler in handlers:
            scanned += 1
            check = handler.check_update(update)
            if check is None or check is False:
                continue
            break  # "Only a max of 1 handler per group is handled"
    return (time.perf_counter() - t0) * 1e6, scanned


def bench(app, text, n=2000):
    upd = make_update(text)
    for _ in range(200):
        dispatch_scan(app, upd)
    samples, scanned = [], 0
    for _ in range(n):
        us, scanned = dispatch_scan(app, upd)
        samples.append(us)
    return samples


def report(label, samples):
    p50 = statistics.median(samples)
    p99 = sorted(samples)[int(len(samples) * 0.99) - 1]
    print(f"  {label:<46} p50={p50:8.1f} us   p99={p99:8.1f} us")
    return p50


async def main():
    cur = build_current()
    con = build_consolidated()
    n_handlers_cur = sum(len(v) for v in cur.handlers.values())
    n_handlers_con = sum(len(v) for v in con.handlers.values())
    print(f"\nCURRENT layout  : {n_handlers_cur} handler entries in group 0")
    print(f"CONSOLIDATED    : {n_handlers_con} handler entries in group 0")
    print(f"COMMANDS        : {len(COMMANDS)} unique\n")

    for text, label in (
        ("hello bhai kaise ho sab log yahan", "plain chat message (worst case: scans ALL)"),
        ("!ping", "command 'ping' (matched late in list)"),
        ("/help", "command 'help' (last in list)"),
    ):
        print(f"UPDATE: {label}")
        a = report("current  (Cmd+Prefix double-registered)", bench(cur, text))
        b = report("consolidated (single PrefixHandler)", bench(con, text))
        print(f"  -> speedup {a / b:.2f}x\n")

    # ---- what this means at fleet scale ----
    print("\n--- fleet math (single-threaded event loop) ---")
    base = statistics.median(bench(cur, "hello bhai kaise ho sab"))
    for bots in (1, 18, 19, 40):
        print(f"  {bots:>3} bots, 10 group msgs/sec total -> "
              f"{bots * 10 * base / 1000:.2f} ms/sec of pure dispatch CPU "
              f"({bots * 10 * base / 1e6 * 100:.3f}% of one core)")
    base_c = statistics.median(bench(con, "hello bhai kaise ho sab"))
    print(f"\n  per-message dispatch: current={base:.1f}us  consolidated={base_c:.1f}us")


if __name__ == "__main__":
    asyncio.run(main())
