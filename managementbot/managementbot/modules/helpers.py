"""Shared helpers for feature modules."""
import asyncio
import re

from telethon.errors import FloodWaitError

PREFIX = r"(?:\!|/|\.)"

# lightweight runtime metrics (per process) — surfaced via !stats
METRICS = {"commands": 0, "floodwaits": 0, "broadcast_msgs": 0, "flags": 0}

# tracked fire-and-forget tasks (timed deletions) — cancelled on shutdown
_BG_TASKS: set = set()
_UI_NOTE_RE = re.compile(
    r"\s*\((?:reply(?:\s+with)?|reply/@user|reply media|DM only|premium|"
    r"optional|numbered variant[^)]*|same command|turn off[^)]*|"
    r"everyone[^)]*|live \+ stored history[^)]*|source:[^)]*)\)",
    re.IGNORECASE)


def clean_ui_text(text: str) -> str:
    """Remove explanatory parentheticals from command confirmations/help."""
    return _UI_NOTE_RE.sub("", str(text or ""))


def _track_bg(coro):
    """Track a background coroutine so it can be cancelled on shutdown."""
    t = asyncio.ensure_future(coro)
    _BG_TASKS.add(t)
    t.add_done_callback(_BG_TASKS.discard)
    return t


def cancel_bg_tasks():
    """Cancel all tracked background tasks (call on shutdown)."""
    for t in list(_BG_TASKS):
        t.cancel()
    _BG_TASKS.clear()


def bump_metric(key, n=1):
    try:
        METRICS[key] = METRICS.get(key, 0) + n
    except Exception:
        pass


def pat(name: str, args: str = "") -> str:
    """Build a Telethon pattern matching !, / and . prefixes."""
    if args:
        return re.compile(PREFIX + name + args, re.IGNORECASE)
    return re.compile(PREFIX + name + r"(?![A-Za-z0-9_])", re.IGNORECASE)


def pat_args(name: str, arg_pattern: str = r"(?:\s+(.+))?") -> re.Pattern:
    return re.compile(PREFIX + name + r"(?!\w)" + arg_pattern, re.IGNORECASE)


def is_owner_event(event, owner_id: int) -> bool:
    return event.out or event.sender_id == owner_id


def html_escape(text: str) -> str:
    from xml.sax.saxutils import escape as _esc
    return _esc(text, {'"': "&quot;", "'": "&#39;"})


def quote_block(text: str) -> str:
    """Wrap text in a Telegram quote/blockquote block (render with
    parse_mode='HTML'). HTML-escapes the content so it is always safe."""
    return "<blockquote>" + html_escape(text) + "</blockquote>"


def strip_md(text: str) -> str:
    """Remove common Markdown-ish markers (**..**, `..`, _.._) so a command
    list renders cleanly inside an HTML blockquote."""
    import re
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    t = re.sub(r"`([^`]+)`", r"\1", t)
    t = re.sub(r"(?<!\w)_([^_]+)_(?!\w)", r"\1", t)
    return t


_MD_TRIPLE_RE = re.compile(r"\*\*\*(.+?)\*\*\*")


def render_md(text: str) -> str:
    """Transpile user-UI markdown into Telethon-compatible markdown.

    Telethon renders `**bold**`, `__italic__`, `` `code` ``, ~~strike~~
    and `[label](url)`, but NOT `_italic_` (stays literal) nor
    `***bold italic***` (leaves a stray `*`). Map them so the UI actually
    renders instead of showing raw markers:
        _x_      -> __x__          (italic)
        ***x***  -> __**x**__      (bold + italic)
    Word-boundary guards keep snake_case identifiers (user_id) intact.
    """
    t = clean_ui_text(text)
    t = _MD_TRIPLE_RE.sub(r"__**\1**__", t)
    t = re.sub(r"(?<!\w)_([^_\n]+)_(?!\w)", r"__\1__", t)
    return t


async def get_target_from_event(client, event, owner_id: int):
    """Reply-first user resolution (hotlead style): reply -> sender, else arg entity."""
    if event.is_reply:
        reply = await event.get_reply_message()
        return await reply.get_sender()
    parts = event.message.text.split()
    if len(parts) >= 2:
        try:
            return await client.get_entity(int(parts[1]))
        except Exception:
            try:
                return await client.get_entity(parts[1])
            except Exception:
                return None
    return None


async def get_target_uid_mention(event):
    """Reply user id or text_mention entity (hotlead bot-side style)."""
    if event.is_reply:
        reply = await event.get_reply_message()
        return reply.sender_id
    for ent in (event.entities or []):
        if getattr(ent, "user_id", None):
            return ent.user_id
    return None


def is_group_chat(chat) -> bool:
    return getattr(chat, "megagroup", False) or getattr(chat, "broadcast", False)


async def edit_title(client, chat_id, title, chat=None):
    from telethon.tl.functions.channels import EditTitleRequest
    from telethon.tl.functions.messages import EditChatTitleRequest
    if chat is None:
        chat = await client.get_entity(chat_id)
    if getattr(chat, "megagroup", False) or getattr(chat, "broadcast", False):
        await client(EditTitleRequest(channel=chat.id, title=title))
    else:
        await client(EditChatTitleRequest(chat_id=chat.id, title=title))


async def sleep_handle_flood(exc, logger, ctx=""):
    """Respect Telegram's flood-wait so short waits are honored (avoiding
    ban escalation), but never long-block NC/spam: waits are capped at
    config.FLOOD_SLEEP_THRESHOLD (default 60s).
    """
    bump_metric("floodwaits")
    try:
        wait = int(getattr(exc, "seconds", getattr(exc, "retry_after", 5)))
    except Exception:
        wait = 5
    if wait <= 0:
        wait = 5
    try:
        from config import config
        cap = max(1, int(config.FLOOD_SLEEP_THRESHOLD))
    except Exception:
        cap = 60
    actual = min(wait, cap)
    logger.warning("%s FloodWait: waiting %ss (wait=%ss, capped)",
                   ctx, actual, wait)
    await asyncio.sleep(actual)


def is_flood(exc) -> bool:
    return isinstance(exc, FloodWaitError)


def sanitize_for_log(text: str) -> str:
    from security import sanitize
    return sanitize(text)


# ---------------------------------------------------------------------- #
# command flags:  !cmd args -u -b -q -t 30s -r -d   |   !!cmd = broadcast
#   -u         : userbot-only (hosted bots ignore)
#   -b         : hosted-only (userbot ignores)
#   -q         : silent execution — no response/confirmation output
#   -t <timing>: userbot only — msg auto-deletes after time (30s/40min/1h)
#   -r         : no response at all + msg deleted on send
#   -d         : msg (cmd or not) deletes as soon as sent
#   !!cmd      : broadcast — har group me command execute
# ---------------------------------------------------------------------- #
import re as _re

_DUR_RE = _re.compile(r"^\s*(\d+)\s*(s|m|min|h|hr|hour|d)?", _re.I)


def parse_duration_ms(text, default_ms=30000):
    m = _DUR_RE.match(str(text or ""))
    if not m:
        return default_ms
    n = int(m.group(1))
    unit = (m.group(2) or "s").lower()
    if unit in ("m", "min"):
        return n * 60000
    if unit in ("h", "hr", "hour"):
        return n * 3600000
    if unit == "d":
        return n * 86400000
    return n * 1000


def _parse_flag_tokens(tokens):
    """Walk tokens, pull out flags. Returns (clean_tokens, flags)."""
    out, flags = [], {"delete": False, "quiet": False, "raw": False,
                      "t_ms": 0, "userbot_only": False, "hosted_only": False,
                      "broadcast": False}
    i = 0
    while i < len(tokens):
        t = tokens[i].lower()
        if t in ("-u", "-user"):
            flags["userbot_only"] = True
            i += 1
            continue
        if t in ("-b", "-hosted"):
            flags["hosted_only"] = True
            i += 1
            continue
        if t in ("-d", "-delete"):
            flags["delete"] = True
            i += 1
            continue
        if t == "-q":
            flags["quiet"] = True
            i += 1
            continue
        if t == "-r":
            flags["raw"] = True
            flags["delete"] = True
            i += 1
            continue
        if t == "-t" and i + 1 < len(tokens):
            flags["t_ms"] = parse_duration_ms(tokens[i + 1])
            i += 2
            continue
        if t.startswith("-t") and len(t) > 2:
            flags["t_ms"] = parse_duration_ms(t[2:])
            i += 1
            continue
        out.append(tokens[i])
        i += 1
    return out, flags


def parse_cmd_text(raw):
    """Full-text flag parser. Returns (clean_text, flags)."""
    text = (raw or "").strip()
    flags = {"delete": False, "quiet": False, "raw": False,
             "t_ms": 0, "userbot_only": False, "hosted_only": False,
             "broadcast": False}
    if not text:
        return text, flags
    if text.startswith("!!"):
        flags["broadcast"] = True
        text = "!" + text[2:].lstrip()
    toks, flags2 = _parse_flag_tokens(text.split())
    for k, v in flags2.items():
        if v and k in flags:
            flags[k] = v
    return " ".join(toks), flags


def _has_flags(flags):
    return any((flags["delete"], flags["quiet"], flags["raw"],
                flags["t_ms"], flags["userbot_only"], flags["hosted_only"]))


_DELAY_SUFFIX_RE = _re.compile(r"(?i)\bdelay\s*[:=]?\s*([0-9]*\.?[0-9]+)\s*$")


def parse_delay_suffix(text):
    """Per-run delay override: any loop command may end with `delay 0.2`
    (or `delay=0.2`). Returns (clean_text, delay_seconds_or_None).
    The stored default delay is left untouched."""
    if not text:
        return text or "", None
    m = _DELAY_SUFFIX_RE.search(text)
    if not m:
        return text, None
    try:
        delay = max(0.0, float(m.group(1)))
    except (TypeError, ValueError):
        return text, None
    return text[:m.start()].rstrip(), delay


class _FlagMsg:
    """View of the outgoing message with flags stripped from text."""

    def __init__(self, msg, new_text):
        self._m = msg
        self._txt = new_text

    def __getattr__(self, item):
        return getattr(self._m, item)

    @property
    def text(self):
        return self._txt

    @property
    def raw_text(self):
        return self._txt


class _FlagEvent:
    """Event view with patched text + flag-aware respond/reply:
    -q/-r suppress all output (silent execution); -t tracks sent msgs for
    scheduled deletion; everything else passes through."""

    def __init__(self, event, new_text, flags, edit_mode=False):
        self._ev = event
        self._txt = new_text
        self._fl = flags
        self._edt = bool(edit_mode)
        self.sent = []

    def __getattr__(self, item):
        return getattr(self._ev, item)

    @property
    def text(self):
        return self._txt

    @property
    def raw_text(self):
        return self._txt

    @property
    def message(self):
        return _FlagMsg(self._ev.message, self._txt)

    async def respond(self, *a, **k):
        if self._fl.get("quiet") or self._fl.get("raw"):
            return None
        if self._edt:
            m = await _edit_or_send(self._ev, *a, **k)
        else:
            if a and isinstance(a[0], str) and "parse_mode" not in k \
                    and "entities" not in k:
                a = (render_md(a[0]), *a[1:])
            m = await self._ev.respond(*a, **k)
        if m is not None:
            self.sent.append(m)
        return m

    async def reply(self, *a, **k):
        return await self.respond(*a, **k)


async def _edit_or_send(event, *a, **k):
    """Edit the command message in place; fall back to a new reply if the
    command message was already deleted (e.g. -d flag or self-delete)."""
    if a and isinstance(a[0], str) and "parse_mode" not in k \
            and "entities" not in k:
        a = (render_md(a[0]), *a[1:])
    try:
        return await event.edit(*a, **k)
    except Exception:
        try:
            return await event.respond(*a, **k)
        except Exception:
            return None


class _EditEvent:
    """Event view whose respond()/reply() EDIT the original command message
    instead of sending a new message (the user's requested behavior: any
    `!cmd` confirmation rewrites the command message in place). Falls back to
    a new reply if the command message can no longer be edited."""

    def __init__(self, event):
        self._ev = event

    def __getattr__(self, item):
        return getattr(self._ev, item)

    @property
    def text(self):
        return getattr(self._ev.message, "text", "")

    @property
    def raw_text(self):
        return getattr(self._ev.message, "text", "")

    async def respond(self, *a, **k):
        return await _edit_or_send(self._ev, *a, **k)

    async def reply(self, *a, **k):
        return await _edit_or_send(self._ev, *a, **k)


def parse_cmd_flags(event):
    """Detect flags on an outgoing command. Returns (event_or_view, flags)."""
    msg = getattr(event, "message", None)
    raw = (getattr(msg, "text", "") or "") if msg is not None else ""
    clean, flags = parse_cmd_text(raw)
    if clean != raw.strip() or _has_flags(flags):
        return _FlagEvent(event, clean, flags), flags
    return event, flags


async def _broadcast_cmd(inst, inner_cmd):
    """Send inner_cmd (auto -d appended) to every group/megagroup dialog."""
    sent = 0
    try:
        async for d in inst.client.iter_dialogs():
            megagroup = (getattr(d, "is_channel", False)
                         and getattr(getattr(d, "entity", None), "megagroup", False))
            if getattr(d, "is_group", False) or megagroup:
                try:
                    await inst.client.send_message(d.id, inner_cmd + " -d")
                    sent += 1
                except Exception:
                    pass
                await asyncio.sleep(0.3)
                if sent >= 100:
                    break
    except Exception:
        pass
    return sent


async def run_owner_cmd(inst, event, func, *, reply_mode: bool = False):
    """Shared runner for every owner command: parses all flags (-d -q -t -u
    -b -r !!broadcast), applies them, then dispatches to func(inst, event).

    Global `-u` / `-user` = userbot-only (userbot runs, hosted bots skip the
    command — the flag is consumed here). `-b` / `-hosted` = hosted-only
    (userbot skips, hosted bots run it).

    reply_mode=True : never edit-in-place. Used by cross-account drivers
    (s! / b! super commands) where the command message belongs to ANOTHER
    account that this userbot cannot edit — so we always send the response
    as a brand-new message and surface dispatch failures instead of dropping
    them silently.
    """
    msg = getattr(event, "message", None)
    raw = (getattr(msg, "text", "") or "") if msg is not None else ""

    # Mimic echoes must NEVER execute as commands: the account only replies
    # (echoes are already made inert by _mimic_safe, this is the backstop).
    try:
        ids = getattr(inst, "_mimic_echo_ids", None)
        if ids and getattr(msg, "id", None) in ids:
            return
    except Exception:
        pass

    clean, flags = parse_cmd_text(raw)
    # A command in a chat is an explicit restart/interaction after !stopall.
    # Clear only that chat's runtime gate; other chats remain stopped.
    if getattr(event, "chat_id", None) is not None:
        stopped = getattr(inst.state, "stopped_chats", None)
        if stopped is not None:
            stopped.discard(event.chat_id)

    # hosted-only marker (-b): the userbot skips, hosted bots run it.
    if flags["hosted_only"]:
        return

    if flags["broadcast"]:
        try:
            await event.delete()
        except Exception:
            pass
        count = await _broadcast_cmd(inst, clean)
        bump_metric("broadcast_msgs", count)
        note = f"📡 Broadcast: {count} groups me execute"
        try:
            target = "me" if flags["quiet"] else event.chat_id
            await inst.client.send_message(target, note)
        except Exception:
            pass
        return

    if flags["delete"]:
        bump_metric("flags")
        try:
            await event.delete()
        except Exception:
            pass

    if not _has_flags(flags):
        bump_metric("commands")
        if reply_mode:
            # Cross-account (s!/b!) driver: never edit-in-place. The command
            # message belongs to the platform owner's account, which this
            # userbot cannot edit — always send a brand-new reply message.
            await func(inst, event)
            return
        # Edit-in-place: rewrite the command message with the response instead
        # of sending a brand-new reply message.
        await func(inst, _EditEvent(event))
        return

    ev2 = _FlagEvent(event, clean, flags, edit_mode=not reply_mode and not flags["delete"])
    try:
        await func(inst, ev2)
    finally:
        if flags["t_ms"]:
            targets = list(ev2.sent)
            src = getattr(event, "message", None) or event
            if src is not None:
                targets.append(src)
            secs = flags["t_ms"] / 1000
            for m in list(targets):
                async def _del(mm=m, secs=secs):
                    try:
                        await asyncio.sleep(secs)
                        await mm.delete()
                    except Exception:
                        pass
                _track_bg(_del())
