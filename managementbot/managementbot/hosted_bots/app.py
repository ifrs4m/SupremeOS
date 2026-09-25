"""Build one tenant-hosted PTB Application (bbt.build_app port)."""
import asyncio
import contextvars
import logging
import re as _re
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, PrefixHandler, filters)

from config import config
from hosted_bots import commands_misc, commands_nc, commands_spam, commands_fonts, core

_PREFIXES = ["!", ".", "?", "b!"]  # plus "/" via CommandHandler — b! is the
                                   # platform-owner alias (mirrors userbot s!);
                                   # a bot belonging to the sender is never a
                                   # b! target (own bot never triggers)

logger = logging.getLogger("supreme.hosted.app")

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


class _NullMessage:
    """Stand-in returned when output is suppressed.

    Commands routinely chain ``msg = await message.reply_text(...)`` and then
    ``await msg.edit_text(...)`` / ``msg.delete()``. Under ``-r`` nothing was
    actually sent, so every one of those follow-ups must be a no-op rather
    than an AttributeError — otherwise suppressing output would crash the
    command that was asked to be quiet.
    """
    __slots__ = ("message_id", "chat_id", "text")

    def __init__(self):
        self.message_id = None
        self.chat_id = None
        self.text = ""

    async def edit_text(self, *a, **k): return self
    async def edit_caption(self, *a, **k): return self
    async def edit(self, *a, **k): return self
    async def edit_reply_markup(self, *a, **k): return self
    async def delete(self, *a, **k): return self
    async def reply_text(self, *a, **k): return self
    async def reply_photo(self, *a, **k): return self
    async def reply(self, *a, **k): return self
    async def set_reaction(self, *a, **k): return True
    async def pin(self, *a, **k): return True
    async def forward(self, *a, **k): return self


# asyncio keeps only a weak reference to a task, so a scheduled deletion with
# no strong owner can be garbage collected before it fires — the message then
# simply never gets deleted, with no error anywhere. Holding them here until
# they complete is what makes `-t` reliable.
_PENDING_DELETES: set = set()


class _OutputBot:
    """Intercepts every reply a command produces, to implement -q / -r / -t.

    Why this and not a proxy Message
    --------------------------------
    PTB v20+ puts ``Message`` and ``Update`` behind ``__slots__`` and raises
    ``AttributeError`` on any attribute write. The previous implementation did::

        msg.text = clean                    # raises
        update.message = _SilentMsg(msg)    # raises

    both inside ``try: ... except Exception: pass``, so ``-q``/``-r``/``-t``
    silently did nothing at all (verified against python-telegram-bot 22.8).

    ``TelegramObject.set_bot()`` *is* a supported mutation point, and
    ``Message.reply_text`` / ``reply_photo`` / ``edit_text`` / ``delete`` all
    dispatch through ``self._bot``. Installing a proxy bot therefore captures
    every outgoing reply without changing a single command's code.

    Modes
    -----
    ``silent``  (-r)  swallow output entirely, return _NullMessage
    ``dm``      (-q)  redirect text output to the tenant owner's DM
    ``timed``   (-t)  deliver normally, capture the sent messages, delete
                      them after the requested delay
    """

    def __init__(self, real, mode: str, dm_uid=None, delay: float = 0.0,
                 chat_id=None):
        self._real = real
        self.mode = mode
        self.dm_uid = dm_uid
        self.delay = float(delay or 0.0)
        self.chat_id = chat_id
        self.sent = []

    def __getattr__(self, name):
        attr = getattr(self._real, name)
        # Wrap every send_* so photo/sticker/document/audio replies honour
        # the mode too — not just send_message.
        if name.startswith("send_") and callable(attr):
            return self._wrap(name, attr)
        return attr

    def _wrap(self, name, fn):
        async def call(*args, **kwargs):
            if self.mode == "silent":
                return _NullMessage()
            if self.mode == "dm":
                if self.dm_uid is None:
                    return _NullMessage()
                # Redirecting to a DM means re-anchoring the send: the target
                # becomes the owner and the group's reply_to/thread context no
                # longer applies. Those keys must be *removed*, not just
                # overridden — passing chat_id both positionally and in kwargs
                # raises TypeError("got multiple values for argument"), which
                # an earlier version of this did, silently, inside the except
                # below.
                _DROP = ("chat_id", "text", "caption", "reply_to_message_id",
                         "reply_parameters", "message_thread_id",
                         "disable_notification")
                clean = {k: v for k, v in kwargs.items() if k not in _DROP}
                body = (kwargs.get("text") or kwargs.get("caption")
                        or (args[1] if len(args) > 1 else None)
                        or f"[{name}]")
                try:
                    return await self._real.send_message(self.dm_uid, body,
                                                         **clean)
                except Exception as e:
                    # Never swallow silently: a -q that quietly stops working
                    # is exactly the failure mode this class replaced.
                    logger.debug("-q redirect to owner %s failed: %s: %s",
                                 self.dm_uid, type(e).__name__, e)
                    return _NullMessage()
            result = await fn(*args, **kwargs)
            if result is not None and self.mode == "timed":
                self.sent.append(result)
            return result
        return call

    def schedule_cleanup(self):
        """Delete everything captured under -t once the delay has elapsed."""
        if self.mode != "timed" or self.delay <= 0:
            return
        targets = list(self.sent)
        if not targets:
            return

        async def _do():
            try:
                await asyncio.sleep(self.delay)
            except asyncio.CancelledError:
                return
            await asyncio.gather(*(m.delete() for m in targets),
                                 return_exceptions=True)

        try:
            task = asyncio.get_running_loop().create_task(_do())
        except RuntimeError:
            return                    # no loop — nothing can be scheduled
        _PENDING_DELETES.add(task)
        task.add_done_callback(_PENDING_DELETES.discard)


def _has_hosted_flags(flags):
    return any((flags["delete"], flags["quiet"], flags["raw"],
                flags["t_s"], flags["userbot_only"], flags["hosted_only"]))


#: Cleaned command text (flags stripped) for the update currently being
#: handled. Hosted commands overwhelmingly read ``context.args`` — which
#: ``_dash`` strips successfully — but anything that needs the raw text
#: without ``-q``/``-r``/``-t`` tokens can read it from here instead of
#: trying (and failing) to assign to the immutable ``Message.text``.
HOSTED_CLEAN_TEXT = contextvars.ContextVar("supreme_hosted_clean_text",
                                           default=None)


def clean_text(update) -> str:
    """Command text with hosted flags removed, falling back to the original."""
    value = HOSTED_CLEAN_TEXT.get()
    if value is not None:
        return value
    msg = getattr(update, "effective_message", None)
    return (getattr(msg, "text", "") or "") if msg is not None else ""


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

        # context.args IS mutable (CallbackContext declares __dict__), so
        # flag-stripped arguments reach the command normally.
        try:
            if getattr(context, "args", None):
                context.args = _strip_flag_args(context.args)
        except Exception:
            pass

        real_bot = None
        try:
            real_bot = msg.get_bot()
        except Exception:
            real_bot = getattr(context, "bot", None)

        if f["delete"]:
            try:
                await msg.delete()
            except Exception:
                pass

        proxy = None
        if real_bot is not None and (f["raw"] or f["quiet"] or f["t_s"]):
            if f["raw"]:
                mode = "silent"
            elif f["quiet"]:
                mode = "dm"
            else:
                mode = "timed"
            proxy = _OutputBot(real_bot, mode,
                               dm_uid=core.owner_for_context(context),
                               delay=f["t_s"],
                               chat_id=getattr(msg, "chat_id", None))
            try:
                msg.set_bot(proxy)
            except Exception:
                # set_bot is the supported mutation point, but if a future PTB
                # locks it down we must still run the command — just without
                # the output flag rather than swallowing it silently again.
                logger.debug("could not install output proxy for %s", mode)
                proxy = None

        token = HOSTED_CLEAN_TEXT.set(clean)
        try:
            return await cb(update, context)
        finally:
            HOSTED_CLEAN_TEXT.reset(token)
            if proxy is not None:
                proxy.schedule_cleanup()
                try:
                    msg.set_bot(real_bot)
                except Exception:
                    pass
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
    #
    # HTTP version is configurable (config.HTTP_VERSION, default "1.1").
    # The previous hardcoded "2" assumed HTTP/2 was faster; measured on the
    # actual codec it is ~60x MORE CPU per Bot API call, because httpx
    # implements HTTP/2 in pure Python (h2/hpack) and HPACK alone costs
    # ~150 us against ~4 us for HTTP/1.1 header handling. That CPU is spent
    # on the event-loop thread, i.e. it directly delays every other bot's
    # reply. HTTP/2's real advantage — multiplexing many requests over one
    # connection — does not apply here, since each bot owns its own httpx
    # client. Set SUPREME_HTTP_VERSION=2 to switch back and A/B it.
    _hv = str(config.HTTP_VERSION or "1.1")
    _b = Application.builder().token(token)
    if config.LOCAL_BOTAPI:
        _b = (_b.base_url(f"http://127.0.0.1:{config.BOTAPI_PORT}/bot")
                .base_file_url(f"http://127.0.0.1:{config.BOTAPI_PORT}/file/bot")
                .local_mode(True))
    app = (_b.http_version(_hv)
           .get_updates_http_version(_hv)
           .connection_pool_size(config.CONNECTION_POOL_SIZE)
           .get_updates_connection_pool_size(config.GET_UPDATES_POOL_SIZE)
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
    # NOTE: "admin" is deliberately NOT re-registered here — the Moderation
    # loop above already registers it. Registering the same command twice
    # adds two more dead entries to the group-0 handler scan that every
    # incoming message walks before reaching the catch-all.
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