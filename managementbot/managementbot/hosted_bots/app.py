"""Build one tenant-hosted PTB Application (bbt.build_app port)."""
import asyncio
import re as _re
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, PrefixHandler, filters)

from config import config
from hosted_bots import commands_misc, commands_nc, commands_spam, commands_fonts, core

_PREFIXES = ["!", ".", "?", "b!"]  # plus "/" via CommandHandler — b! is the
                                   # platform-owner alias (mirrors userbot s!);
                                   # a bot belonging to the sender is never a
                                   # b! target (own bot never triggers)

_DUR_RE = _re.compile(r"^\s*(\d+)\s*(s|m|min|h|hr|hour|d)?", _re.I)
_COMMAND_RE = _re.compile(r"^\s*(?:[/!.?]|b!)\s*([A-Za-z][A-Za-z0-9_]*)\b",
                           _re.I)


def _command_enabled(context):
    return context.bot_data.get("hosted_commands_open", True)


def _control_command(text):
    match = _COMMAND_RE.match(text or "")
    return match and match.group(1).lower() in {"open", "close"}


def _dur_s(text):
    m = _DUR_RE.match(str(text or ""))
    if not m:
        return 30
    n = int(m.group(1))
    unit = (m.group(2) or "s").lower()
    if unit in ("m", "min"):
        return n * 60
    if unit in ("h", "hr", "hour"):
        return n * 3600
    if unit == "d":
        return n * 86400
    return n


def _parse_hosted_flags(text):
    tokens = text.split()
    out, flags = [], {"delete": False, "quiet": False, "raw": False,
                      "t_s": 0, "userbot_only": False, "hosted_only": False}
    i = 0
    while i < len(tokens):
        t = tokens[i].lower()
        if t in ("-u", "-user"):
            flags["userbot_only"] = True; i += 1; continue
        if t in ("-b", "-hosted"):
            flags["hosted_only"] = True; i += 1; continue
        if t in ("-d", "-delete"):
            flags["delete"] = True; i += 1; continue
        if t == "-q":
            flags["quiet"] = True; i += 1; continue
        if t == "-r":
            flags["raw"] = True; flags["delete"] = True; i += 1; continue
        if t == "-t" and i + 1 < len(tokens):
            flags["t_s"] = _dur_s(tokens[i + 1]); i += 2; continue
        if t.startswith("-t") and len(t) > 2:
            flags["t_s"] = _dur_s(t[2:]); i += 1; continue
        out.append(tokens[i]); i += 1
    return " ".join(out), flags


def _strip_flag_args(args):
    out, i = [], 0
    skip_next = set()
    while i < len(args):
        if i in skip_next:
            i += 1; continue
        a = args[i].lower()
        if a in ("-u", "-user", "-b", "-hosted"):
            i += 1; continue
        if a in ("-d", "-delete", "-q", "-r"):
            i += 1; continue
        if a in ("-t",) and i + 1 < len(args):
            skip_next.add(i + 1); i += 2; continue
        if a.startswith("-t") and len(a) > 2:
            i += 1; continue
        out.append(args[i]); i += 1
    return out


class _SilentMsg:
    """Proxy that swallows ALL reply output (for -r)."""
    def __init__(self, real=None): self._m = real
    def __getattr__(self, i): return getattr(self._m, i)
    async def reply_text(self, *a, **k): return self
    async def reply(self, *a, **k): return self
    async def edit(self, *a, **k): return self
    async def edit_text(self, *a, **k): return self
    async def delete(self, *a, **k): return self


class _DMMsg:
    """Proxy that redirects replies to owner DM (for -q)."""
    def __init__(self, real, bot, uid):
        self._m = real; self._bot = bot; self._uid = uid
    def __getattr__(self, i): return getattr(self._m, i)
    async def reply_text(self, text="", *a, **k):
        try:
            return await self._bot.send_message(self._uid, text, **k)
        except Exception:
            return _SilentMsg()
    async def reply(self, *a, **k):
        return await self.reply_text(*a, **k)
    async def edit(self, *a, **k): return _SilentMsg()
    async def edit_text(self, *a, **k): return _SilentMsg()


class _TimedMsg:
    """Proxy that captures replies and schedules auto-deletion (for -t)."""
    def __init__(self, real, secs):
        self._m = real; self._s = secs; self._sent = []
    def __getattr__(self, i): return getattr(self._m, i)
    async def reply_text(self, *a, **k):
        m = await self._m.reply_text(*a, **k)
        if m is not None:
            self._sent.append(m)
        return m
    async def reply(self, *a, **k):
        return await self.reply_text(*a, **k)
    async def edit(self, *a, **k): return await self._m.edit(*a, **k) if hasattr(self._m, 'edit') else _SilentMsg()
    async def edit_text(self, *a, **k): return await self._m.edit_text(*a, **k) if hasattr(self._m, 'edit_text') else _SilentMsg()
    async def delete(self, *a, **k): return await self._m.delete(*a, **k) if hasattr(self._m, 'delete') else _SilentMsg()

    def _schedule(self):
        async def _do():
            try:
                await asyncio.sleep(self._s)
            except asyncio.CancelledError:
                return
            await asyncio.gather(
                *(m.delete() for m in list(self._sent)),
                return_exceptions=True)
        try:
            asyncio.create_task(_do())
        except RuntimeError:
            # no running event loop — nothing to schedule (best-effort)
            pass


def _has_hosted_flags(flags):
    return any((flags["delete"], flags["quiet"], flags["raw"],
                flags["t_s"], flags["userbot_only"], flags["hosted_only"]))


def _dash(cb):
    """Full flag wrapper for hosted bots: -u (userbot-only → skip here),
    -b (hosted-only → run), -q (silent), -r (silent+delete),
    -t <dur> (timed delete), -d (delete msg on send). Combinable."""
    async def wrapper(update, context):
        msg = getattr(update, "effective_message", None)
        text = (getattr(msg, "text", "") or "").strip() if msg is not None else ""
        if not _command_enabled(context) and not _control_command(text):
            return
        if not text:
            return await cb(update, context)
        # b! is the hosted-bot broadcast/control prefix.  The same Telegram
        # update reaches every bot, so do not reject it merely because the
        # sender owns the tenant; core.start_multi de-duplicates the copies.
        clean, f = _parse_hosted_flags(text)
        # userbot-only marker: hosted bot ignores the command entirely.
        if f["userbot_only"]:
            return
        if not _has_hosted_flags(f):
            return await cb(update, context)
        try:
            if getattr(context, "args", None):
                context.args = _strip_flag_args(context.args)
        except Exception:
            pass
        try:
            msg.text = clean
        except Exception:
            pass
        if f["delete"]:
            try:
                await msg.delete()
            except Exception:
                pass
        timed_proxy = None
        if f["raw"] or f["quiet"]:
            try:
                update.message = _SilentMsg(msg)
            except Exception:
                pass
        elif f["t_s"]:
            try:
                timed_proxy = _TimedMsg(msg, f["t_s"])
                update.message = timed_proxy
            except Exception:
                pass
        result = await cb(update, context)
        if timed_proxy is not None:
            timed_proxy._schedule()
        return result
    return wrapper


def _reg(app, cmd: str, cb):
    wrapped = _dash(cb)
    app.add_handler(CommandHandler(cmd, wrapped))
    app.add_handler(PrefixHandler(_PREFIXES, cmd, wrapped))


def build_app(token: str):
    """Build the full hosted-bot app for a single token.

    Control-plane commands (addtoken/clone/startall) intentionally stay on
    the management bot — secondary hosted bots only run attack + moderation.
    All user commands work with / . ! ? prefixes.
    """
    # Slow/throttled networks: default 5s PTB timeouts fail constantly.
    # Speed: HTTP/2 + concurrent updates shave host/updates round trips.
    _b = Application.builder().token(token)
    if config.LOCAL_BOTAPI:
        _b = (_b.base_url(f"http://127.0.0.1:{config.BOTAPI_PORT}/bot")
                .base_file_url(f"http://127.0.0.1:{config.BOTAPI_PORT}/file/bot")
                .local_mode(True))
    app = (_b.http_version("2")
           .get_updates_http_version("2")
           .connection_pool_size(32)
           .get_updates_connection_pool_size(16)
           .concurrent_updates(True)
           .connect_timeout(30).read_timeout(30).write_timeout(30)
           .pool_timeout(30)
           .get_updates_connect_timeout(30).get_updates_read_timeout(30)
           .get_updates_write_timeout(30).get_updates_pool_timeout(30)
           .build())
    app.bot_data["gcnclock"] = False
    app.bot_data["hosted_commands_open"] = True

    # Language NC
    for name in ("hindinc", "urdunc", "bengalnc", "biharinc", "chinesenc",
                 "engnc"):
        _reg(app, name, getattr(commands_nc, name))

    # NC mode 1
    for name in ("emonc", "nc1", "nc2", "nc3", "nc4", "nc5", "knc", "anc",
                 "fnc"):
        _reg(app, name, getattr(commands_nc, name))

    # NC mode 2
    for name in ("ncheart", "ncflag", "dotzkeng", "nccurly", "timenc",
                 "flowernc", "namenc", "wizard", "whitenc", "blacknc",
                 "flagemo", "firenc", "hotnc", "waternc", "lavanc", "hellnc",
                 "symbolnc", "flagncnc", "gamenc", "toolnc", "loopnc",
                 "carnc", "handnc", "humannc", "moonnc", "kissnc", "foodnc",
                 "animalnc"):
        _reg(app, name, getattr(commands_nc, name))

    _reg(app, "goodncraid", commands_nc.goodncraid)
    _reg(app, "mync", commands_nc.mync)

    # Slider
    _reg(app, "slide1", commands_spam.slide1)
    _reg(app, "slide2", commands_spam.slide2)
    _reg(app, "slide3", commands_spam.slide3)

    # Spam & Raid
    for name in ("spam1", "spam2", "spam3", "spam4"):
        _reg(app, name, getattr(commands_spam, name))
    _reg(app, "raidspam", commands_spam.raidspam)
    _reg(app, "stopraidspam", commands_spam.stopraidspam)
    _reg(app, "myspam", commands_spam.myspam)
    _reg(app, "picspam", commands_spam.picspam)
    _reg(app, "stoppicspam", commands_spam.stoppicspam)

    # Photo / GC
    _reg(app, "savephoto", commands_misc.savephoto)
    _reg(app, "savepic", commands_misc.savephoto)
    _reg(app, "savegc", commands_misc.savephoto)
    _reg(app, "savegcpic", commands_misc.savephoto)
    for i in range(1, 11):
        _reg(app, f"savepic{i}", commands_misc.savephoto)
        _reg(app, f"savegc{i}", commands_misc.savephoto)
    _reg(app, "startphoto", commands_misc.startphoto)
    _reg(app, "stopphoto", commands_misc.stopphoto)
    _reg(app, "clearphotos", commands_misc.clearphotos)
    _reg(app, "listphotos", commands_misc.listphotos)
    _reg(app, "clearphoto", commands_misc.clearphotos)
    _reg(app, "listphoto", commands_misc.listphotos)
    _reg(app, "clearpics", commands_misc.clearphotos)
    _reg(app, "listpics", commands_misc.listphotos)
    _reg(app, "gc", commands_misc.gc)
    _reg(app, "stopgc", commands_misc.stopgc)
    _reg(app, "rep", commands_misc.rep)

    # Stop commands
    _reg(app, "stopnc", commands_nc.stopnc)
    _reg(app, "ncstatus", commands_nc.ncstatus)
    _reg(app, "stopspam", commands_spam.stopspam)
    _reg(app, "stopslide", commands_spam.stopslide)
    _reg(app, "stopall", commands_misc.stopall)
    _reg(app, "delme", commands_misc.delme)

    # Moderation
    for name in ("ban", "unban", "mute", "unmute", "warn", "warnings",
                 "clearwarns", "clearwarn", "setwarnlimit"):
        fn = getattr(commands_misc, "clearwarns" if name == "clearwarn"
                     else name)
        _reg(app, name, fn)
    for name in ("kick", "promote", "demote", "admin"):
        if name == "admin":
            fn = getattr(commands_misc, "admin")
        else:
            fn = getattr(commands_misc, name)
        _reg(app, name, fn)
    _reg(app, "del", commands_misc.del_cmd)
    _reg(app, "purge", commands_misc.purge)
    _reg(app, "purgeoff", commands_misc.purgeoff)
    _reg(app, "deleteallhistory", commands_misc.deleteallhistory)
    _reg(app, "stopdeleteallhistory", commands_misc.stopdeleteallhistory)
    _reg(app, "deluser", commands_misc.deluser)
    _reg(app, "stopdeluser", commands_misc.stopdeluser)
    _reg(app, "delall", commands_misc.delall)
    _reg(app, "stopdelall", commands_misc.stopdelall)
    _reg(app, "blocknc", commands_misc.blocknc)
    _reg(app, "stopblocknc", commands_misc.stopblocknc)

    # AI
    _reg(app, "ai", commands_misc.ai)
    _reg(app, "clearai", commands_misc.clearai)

    # Control
    _reg(app, "open", commands_misc.open_commands)
    _reg(app, "close", commands_misc.close_commands)
    _reg(app, "delay", commands_misc.delay)
    _reg(app, "hi", commands_misc.hi)
    _reg(app, "tr", commands_misc.translate)
    _reg(app, "st", commands_misc.sticker)

    # Fonts
    _reg(app, "fontsetup", commands_fonts.fontsetup)
    _reg(app, "fontall", commands_fonts.fontall)
    _reg(app, "ft", commands_fonts.ft)
    _reg(app, "fontrestore", commands_fonts.fontrestore)

    # Sudo management
    for name in ("addsudo", "delsudo", "sudos"):
        _reg(app, name, getattr(commands_misc, name))

    # Admin management
    _reg(app, "admin", commands_misc.admin)
    _reg(app, "checkadmin", commands_misc.checkadmin)
    _reg(app, "connectos", commands_misc.connectos)
    _reg(app, "leaveall", commands_misc.leaveall)
    _reg(app, "autoreply", commands_misc.autoreply)
    _reg(app, "stopautoreply", commands_misc.stopautoreply)

    # React
    _reg(app, "react", commands_misc.react)
    _reg(app, "stopreact", commands_misc.stopreact)
    _reg(app, "reactall", commands_misc.reactall)
    _reg(app, "stopreactall", commands_misc.stopreactall)
    _reg(app, "reactuser", commands_misc.reactuser)
    _reg(app, "stopreactuser", commands_misc.stopreactuser)
    _reg(app, "reactdebug", commands_misc.reactdebug)

    # Ping / Status / God Mode / PfpSwipe
    _reg(app, "ping", commands_misc.ping)
    _reg(app, "botstatus", commands_misc.botstatus)
    _reg(app, "godmode", commands_misc.godmode)
    _reg(app, "stopgodmode", commands_misc.stopgodmode)
    _reg(app, "pfpswipe", commands_misc.pfpswipe)

    # Uptime & Stats
    _reg(app, "uptime", commands_misc.uptime)
    _reg(app, "stats", commands_misc.stats)

    # GC NC Lock
    _reg(app, "gcnclock", commands_misc.gcnclock)
    _reg(app, "gcncunlock", commands_misc.gcncunlock)

    # Leave
    _reg(app, "bye", commands_misc.bye)

    # Help
    _reg(app, "help", commands_misc.help_cmd)
    _reg(app, "start", commands_misc.help_cmd)

    # ConnectOS callback
    app.add_handler(CallbackQueryHandler(commands_misc.connectos_callback, pattern=r"^connectos:"))
    app.add_handler(CallbackQueryHandler(commands_misc.reconnectos_callback, pattern=r"^reconnectos:"))
    app.add_handler(CallbackQueryHandler(commands_misc.reconnectos_bot_callback, pattern=r"^reconnectos_bot:"))
    app.add_handler(CallbackQueryHandler(commands_fonts.font_callback, pattern=r"^font:"))

    # h!cmd / h.cmd / h/cmd / h?cmd — per-command usage (before the catch-all)
    app.add_handler(MessageHandler(
        filters.Regex(r"^h[!./?]\s*\w+"),
        commands_misc.cmd_usage))

    # Auto-delete / blocknc / reactall / autoreply (must be last)
    app.add_handler(MessageHandler(
        filters.ALL, commands_misc.on_any_message))

    return app