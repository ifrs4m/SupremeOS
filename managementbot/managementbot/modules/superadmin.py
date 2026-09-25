"""Secret super-owner prefix ``s!``.

A platform owner can run ANY command on OTHER userbots without being that
account's owner, by prefixing the command with ``s!``:

  * Private chat:    ``s!cmd ...``  -> runs on the OTHER party's userbot
  * Group + @mention:``s!cmd ... @user`` -> runs only on that user's userbot
  * Group, no tag:   ``s!cmd ...``  -> runs on EVERY userbot present in the group

Security: the command only executes when the SENDER is a platform owner
(tiers.is_platform_owner). Non-owners can never trigger ``s!``.

Mechanics: a catch-all handler is registered on every userbot client.
Each instance independently decides IF it is the intended target; when it is,
the message text is rewritten ``s!cmd`` -> ``!cmd`` and the matching command
function runs against that instance (forced event.out=True so the receiving
bot sees it as its own owner's command, bypassing ownership checks).
"""
import inspect
import logging
import re

from telethon import events

from modules.helpers import run_owner_cmd

logger = logging.getLogger("supreme.superadmin")

SUPER_RE = re.compile(r"^s!([a-zA-Z0-9_]+)(.*)$", re.DOTALL)

# Built lazily: command-name -> coroutine(inst, event).
_COMMAND_FUNCS: dict = {}


async def cmd_msg(inst, event):
    """Send text from whichever userbot(s) the s! targeting selected."""
    raw = (getattr(event, "text", "") or "").strip()
    parts = raw.split(None, 1)
    if len(parts) < 2:
        return
    text = parts[1].strip()
    # An @mention is the s! selector, not part of the outgoing message.
    text = re.sub(r"(?<!\w)@[A-Za-z0-9_]{4,}", "", text).strip()
    if not text:
        return
    message = getattr(event, "message", None)
    reply_to = getattr(message, "reply_to_msg_id", None)
    try:
        await inst.client.send_message(
            event.chat_id, text, reply_to=reply_to)
    except TypeError:
        # Test doubles and older Telethon versions may not accept a null
        # reply_to; sending without it preserves the core command behavior.
        await inst.client.send_message(event.chat_id, text)


def _load_modules():
    from modules import (automation, autodelete, groups, info, insta,
                         moderation, ncs, profile, reactions, replies, reports,
                         service_note)
    return [automation, autodelete, groups, info, insta, moderation, ncs,
            profile, reactions, replies, reports, service_note]


def _callable_with(func, inst, event):
    """True if func can be invoked as func(inst, event) — i.e. no more than
    two required positional params (helpers like cmd_delay/cmd_start_loop
    need extra args and must NOT appear in the registry)."""
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    required = 0
    for p in sig.parameters.values():
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                      inspect.Parameter.POSITIONAL_OR_KEYWORD,
                      inspect.Parameter.KEYWORD_ONLY):
            if p.default is inspect.Parameter.empty:
                required += 1
    return required <= 2


def _build_registry():
    if _COMMAND_FUNCS:
        return _COMMAND_FUNCS
    for mod in _load_modules():
        for name, obj in vars(mod).items():
            if name.startswith("cmd_") and inspect.iscoroutinefunction(obj):
                if _callable_with(obj, None, None):
                    _COMMAND_FUNCS.setdefault(name[4:].lower(), obj)
    _COMMAND_FUNCS.setdefault("msg", cmd_msg)
    # Aliases that are lambda-wrapped (or re-named) in their specific module.
    try:
        from modules import automation, reactions, replies
        _COMMAND_FUNCS.update({
            "lock": lambda i, e: replies.cmd_lock(i, e, True, "chat"),
            "unlock": lambda i, e: replies.cmd_lock(i, e, False, "chat"),
            "glock": lambda i, e: replies.cmd_lock(i, e, True, "global"),
            "gunlock": lambda i, e: replies.cmd_lock(i, e, False, "global"),
            "stopreply": replies.cmd_sreply,
            "stoprr": replies.cmd_srr,
            "stopflag": replies.cmd_sflag,
            "stophrr": replies.cmd_shrr,
            "stopreplygod": replies.cmd_sgod,
            "stopwatch": replies.cmd_watchoff,
            "stopspm": lambda i, e: automation.cmd_stop_generic(i, e, "spm", "SPM"),
            "stoprspm": lambda i, e: automation.cmd_stop_generic(i, e, "rspm", "RSPM"),
            "stopsupremespam": lambda i, e: automation.cmd_stop_generic(
                i, e, "supremespam", "SUPREMESPAM"),
            "stopslidespam": lambda i, e: automation.cmd_stop_generic(
                i, e, "slidespam", "Slide Spam"),
            "stopmediaspam": lambda i, e: automation.cmd_stop_generic(
                i, e, "mediaspam", "MediaSpam"),
            "delayspm": lambda i, e: automation.cmd_delay(i, e, "spm"),
            "delayrspm": lambda i, e: automation.cmd_delay(i, e, "rspm"),
            "delaync": lambda i, e: automation.cmd_delay(i, e, "nc"),
            "stopreact": reactions.cmd_reactoff,
        })
    except Exception as e:
        logger.warning("superadmin alias load failed: %s", e)
    return _COMMAND_FUNCS


def command_registry() -> dict:
    """Public access to the s! command registry (for tests/introspection)."""
    return _build_registry()


def is_super_command(text) -> bool:
    """Does this message carry the secret s! prefix?"""
    return bool(text) and bool(SUPER_RE.match(text or ""))


def is_platform_owner(db, user_id) -> bool:
    try:
        import tiers
        if user_id is None:
            return False
        return tiers.is_platform_owner(db, user_id)
    except Exception:
        return False


def _me(inst):
    """The Telegram account id behind this instance."""
    return getattr(inst, "me_id", 0) or getattr(inst, "owner_id", 0)


def _mention_ids(event):
    ids = set()
    for ent in (getattr(event, "entities", None) or []):
        uid = getattr(ent, "user_id", None)
        if uid:
            ids.add(uid)
    return ids


def _text_mentions(text):
    """@username -> [username] tokens from the raw command text."""
    if not text:
        return []
    return re.findall(r"@([a-zA-Z0-9_]{4,})", text)


def _me(inst):
    """The Telegram account id behind this instance."""
    return getattr(inst, "me_id", 0) or getattr(inst, "owner_id", 0)


async def _targets_me(inst, event) -> bool:
    """Is THIS userbot the intended target for the s! command?"""
    # Explicit mention entity (text-mention for known users) -> check id.
    ids = _mention_ids(event)
    me = _me(inst)
    if ids:
        return me in ids
    # Plain @username in the text -> resolve via THIS bot's client and compare.
    try:
        for username in _text_mentions(getattr(event, "text", "") or ""):
            ent = await inst.client.get_entity(username)
            if getattr(ent, "id", None) == me:
                return True
    except Exception:
        pass
    return False


def _should_run_here(inst, event) -> bool:
    """Synchronous fast-path targeting (kept for tests)."""
    # Only the account that typed the s! command never runs it (its own
    # outgoing event). Every OTHER userbot present is a valid target —
    # they may or may not belong to a platform owner; s! runs on all.
    if getattr(event, "out", False):
        return False
    if getattr(event, "is_private", False):
        return True  # DM: only the receiver bot runs (the "opposite" party's userbot).
    # group / channel
    ids = _mention_ids(event)
    if ids:
        return _me(inst) in ids
    return True  # no mention -> every OTHER userbot present runs it.


async def _should_run_here_async(inst, event) -> bool:
    """Async targeting used by the real handler (resolves @username too)."""
    # Only the account that typed the s! command never runs it (its own
    # outgoing event). Every OTHER userbot present is a valid target —
    # they may or may not belong to a platform owner; s! runs on all.
    if getattr(event, "out", False):
        return False
    if getattr(event, "is_private", False):
        return True
    ids = _mention_ids(event)
    me = _me(inst)
    if ids:
        return me in ids
    try:
        for username in _text_mentions(getattr(event, "text", "") or ""):
            ent = await inst.client.get_entity(username)
            if getattr(ent, "id", None) == me:
                return True
    except Exception:
        pass
    return not ids  # no text-mention either -> every OTHER bot in the group runs.


class _SuperMsg:
    def __init__(self, msg, text):
        self._msg = msg
        self._txt = text

    def __getattr__(self, item):
        if item in ("_msg", "_txt"):
            return None
        return getattr(self._msg, item)

    @property
    def text(self):
        return self._txt

    @property
    def raw_text(self):
        return self._txt


class _SuperEvent:
    """Event view for s! dispatch: text/raw_text rewritten with a normal
    prefix, out forced True (acts as the receiving bot's own owner), message
    proxied with rewritten text. Everything else delegates to the real event."""

    def __init__(self, event, new_text):
        self._ev = event
        self._txt = new_text

    def __getattr__(self, item):
        return getattr(self._ev, item)

    @property
    def text(self):
        return self._txt

    @property
    def raw_text(self):
        return self._txt

    @property
    def out(self):
        return True

    @property
    def message(self):
        return _SuperMsg(getattr(self._ev, "message", None), self._txt)

    async def respond(self, *a, **k):
        return await self._ev.respond(*a, **k)

    async def reply(self, *a, **k):
        return await self._ev.reply(*a, **k)

    async def delete(self, *a, **k):
        return await self._ev.delete(*a, **k)


async def _dispatch(inst, event):
    text = ""
    try:
        text = getattr(event, "text", "") or ""
    except Exception:
        return
    m = SUPER_RE.match(text)
    if not m:
        return
    name = m.group(1).lower()
    if name not in _build_registry():
        return

    sender_id = getattr(event, "sender_id", None)
    db = getattr(inst, "db", None)
    if not is_platform_owner(db, sender_id):
        return
    try:
        if not await _should_run_here_async(inst, event):
            return
    except Exception as e:
        logger.debug("superadmin targeting err: %s", e)
        return

    func = _build_registry()[name]
    new_text = "!" + text[2:]
    try:
        # Route through the full owner-command pipeline (flags -d -q -t -b,
        # !!broadcast) in REPLY mode: the command message belongs to the
        # PLATFORM OWNER's account, which this target userbot cannot
        # edit-in-place — so always send a brand-new reply, and surface
        # dispatch failures instead of dropping them silently.
        await run_owner_cmd(inst, _SuperEvent(event, new_text), func,
                            reply_mode=True)
    except Exception as e:
        logger.warning("USER:%s s!%s failed: %s", getattr(inst, "owner_id", "?"), name, e)


async def register(inst):
    client = inst.client

    @client.on(events.NewMessage(pattern=SUPER_RE))
    async def _super_handler(event):
        try:
            await _dispatch(inst, event)
        except Exception as e:
            logger.debug("superadmin handler err: %s", e)