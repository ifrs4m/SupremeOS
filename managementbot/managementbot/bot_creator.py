"""BotFather-driven bot creation through a connected USER account.

Telegram ONLY allows creating bots from a USER (MTProto / Telethon) session —
the plain Bot API cannot create bots. So /clone drives @BotFather using the
REQUESTER's own online userbot account (never the owner's).

Everything here is stateless on disk: a fresh BotCreator wraps a TelegramClient
for one run. Tokens are returned to the caller (never logged here).
"""
import asyncio
import logging
import random
import re
import time

from telethon.errors import FloodWaitError

logger = logging.getLogger("supreme.botcreator")

BOTFATHER = "@BotFather"
_BOTFATHER_ID = 93372553

TOKEN_RE = re.compile(r"\b(\d{5,12}:[A-Za-z0-9_-]{35})\b")
_INVALID_USERNAME = re.compile(r"[^a-z0-9_]+")
_FLOOD_RE = re.compile(r"in\s+(\d+)\s+seconds", re.IGNORECASE)


def _flood_seconds(text: str):
    """Seconds quoted in BotFather's 'too many attempts' message, or None."""
    m = _FLOOD_RE.search(text or "")
    return int(m.group(1)) if m else None


async def _flood_sleep(text: str, on_cooldown=None) -> bool:
    """Handle BotFather's plain "too many attempts" cooldown. True = slept.

    Short cooldowns are slept off. A long cooldown means the account hit its
    daily bot-creation ceiling, so we raise instead of parking the wizard.
    """
    secs = _flood_seconds(text)
    if not secs:
        return False
    if secs > 120:
        raise BotsLimitReached(
            f"BotFather cooldown {secs}s — creation limit crossed; "
            f"~{secs // 60} min; retry after the cooldown elapses.")
    wait = secs + 3
    logger.warning("BotFather rate-limit: pausing %.0fs", wait)
    if on_cooldown:
        await _safe_on_cooldown(on_cooldown, wait)
    await asyncio.sleep(wait)
    return True


def _is_name_prompt(low: str) -> bool:
    """True when BotFather is asking for the bot's display name."""
    return any(k in low for k in ("alright", "choose a name", "call it",
                                  "send me a name", "please choose a name"))


def _is_username_prompt(low: str) -> bool:
    """True when BotFather is asking for the bot's username."""
    return "username" in low


class BotCreatorError(Exception):
    """Generic @BotFather failure (sanitized, human-readable message)."""


class UsernameTaken(BotCreatorError):
    """The requested bot username is already in use."""


class BotsLimitReached(BotCreatorError):
    """The account hit Telegram's bot-creation limit."""


class NotBotOwner(BotCreatorError):
    """@BotFather says someone else owns the bot we tried to delete."""


async def _safe_send(client, chat, text, on_cooldown=None):
    """Send one message to BotFather with FloodWait handling.

    Telegram axis-level FloodWait is respected only when short; a long
    cooldown means the account hit Telegram's hard bot-creation limit, so we
    fail fast (instead of parking the wizard for minutes) and let the caller
    surface a clear "limit reached — retry later" message.
    """
    while True:
        try:
            return await client.send_message(chat, text)
        except FloodWaitError as e:
            wait = int(getattr(e, "seconds", 0) or 2)
            if wait > 120:   # account hit Telegram's creation/FloodWait ceiling
                raise BotsLimitReached(
                    f"Telegram FloodWait {wait}s — bot-creation limit crossed "
                    f"on this account; retry after ~{wait // 60} min.")
            logger.warning("BotFather flood: waiting %.0fs", wait)
            if on_cooldown:
                await _safe_on_cooldown(on_cooldown, wait)
            await asyncio.sleep(wait + 1)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            raise BotCreatorError(f"could not message BotFather: {type(e).__name__}") from e


async def _safe_on_cooldown(on_cooldown, wait):
    """Fire the cooldown notification guardedly (never lets send errors crash)."""
    try:
        await on_cooldown(wait)
    except Exception:
        logger.warning("cooldown notification failed", exc_info=True)


def normalize_username(raw) -> str:
    """Auto-fix a (possibly sloppy) bot username to a valid Telegram one.

    Lowercases, strips, replaces every invalid character with `_`, guarantees
    a leading letter and the trailing `bot` suffix, and truncates to 32 chars
    WITHOUT ever losing the `bot` ending.
    """
    s = (raw or "").strip().lstrip("@").lower()
    s = _INVALID_USERNAME.sub("_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    if not s:
        s = "supremebot"
    if not s[0].isalpha():
        s = "b" + s
    if not s.endswith("bot"):
        s += "bot"
    if len(s) > 32:
        head = s[:29].rstrip("_")
        s = (head + "bot")[:32]
    if len(s) < 5:
        s = ("u" * (5 - len(s))) + s
    return s


def build_bot_usernames(base: str, count: int, style: str,
                        letter: str = "") -> list:
    """Build the full username plan for a base-mode run.

    The FIRST bot always keeps the base name untouched; the rest get a
    suffix per style: numbers (base1...), letters (basea...b...c) or a
    single repeating letter (basex...basexx...basexxx).
    """
    count = max(1, int(count))
    base = normalize_username(base)
    stem = base[:-3] if base.endswith("bot") else base
    out = [base]
    for i in range(1, count):
        if style == "letters":
            suffix = chr(96 + i)
        elif style == "repeat":
            suffix = (letter or "x") * i
        else:  # numbers
            suffix = str(i)
        out.append(normalize_username(f"{stem}{suffix}"))
    return out


def display_name_for(base: str, index: int, total: int) -> str:
    """A readable @BotFather bot name derived from the base/stem."""
    stem = base[:-3] if base.endswith("bot") else base
    pretty = " ".join(w.capitalize() for w in stem.replace("_", " ").split()
                      if w) or "Supreme Bot"
    return pretty if total <= 1 else f"{pretty} #{index + 1}"


class BotCreator:
    """Drive @BotFather with one userbot client to create N bots.

    Flow per bot: /newbot -> send name -> send username -> extract token.
    Success is signalled purely by the presence of a bot token in the reply,
    so it works regardless of the account's Telegram language.
    """

    def __init__(self, client, chat=BOTFATHER, reply_timeout=20.0,
                 on_cooldown=None):
        self.client = client
        self.chat = chat
        self.reply_timeout = reply_timeout
        self.on_cooldown = on_cooldown

    async def _peek_latest(self) -> int:
        msgs = await self.client.get_messages(self.chat, limit=1)
        return msgs[0].id if msgs else 0

    async def _next_reply(self, anchor: int, timeout: float = None):
        """Return the first BotFather message newer than `anchor`."""
        limit = timeout if timeout is not None else self.reply_timeout
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            msgs = await self.client.get_messages(self.chat, limit=5)
            for m in msgs:
                if getattr(m, "out", False):
                    continue
                if anchor and m.id <= anchor:
                    continue
                if getattr(m, "sender_id", None) in (None, _BOTFATHER_ID):
                    return m
            await asyncio.sleep(0.8 + random.uniform(0, 0.5))
        raise BotCreatorError("BotFather reply timeout")

    async def create_bot(self, name: str, username: str) -> str:
        """Create one bot. Returns its token (never logged).

        BotFather rate-limits creation with a plain message: "Sorry, too many
        attempts. Please try again in N seconds." (NOT a Telethon FloodWait).
        We parse N, sleep it off and restart the whole /newbot dance, and we
        verify each intermediate prompt so a desynced flow can never poison
        later bots.
        """
        for attempt in range(6):
            anchor = await self._peek_latest()
            await _safe_send(self.client, self.chat, "/newbot",
                             on_cooldown=self.on_cooldown)
            r1 = await self._next_reply(anchor)
            t1 = (r1.text or "").lower()
            if await _flood_sleep(t1, on_cooldown=self.on_cooldown):
                continue            # cooldown over → fresh /newbot
            if not _is_name_prompt(t1):
                await asyncio.sleep(4.0)   # stray manual/help → restart flow
                continue

            await _safe_send(self.client, self.chat, name,
                             on_cooldown=self.on_cooldown)
            anchor = r1.id
            r2 = await self._next_reply(anchor)
            t2 = (r2.text or "").lower()
            if await _flood_sleep(t2, on_cooldown=self.on_cooldown):
                continue
            if not _is_username_prompt(t2):
                await asyncio.sleep(4.0)   # name got dropped → restart flow
                continue

            await _safe_send(self.client, self.chat, username,
                             on_cooldown=self.on_cooldown)
            anchor = r2.id
            final = await self._next_reply(anchor)
            return self._extract(final, username)
        raise BotCreatorError("BotFather flow stuck (repeated rate-limit)")

    def _extract(self, final, username: str) -> str:
        text = final.text or ""
        m = TOKEN_RE.search(text)
        if m:
            return m.group(1)
        low = text.lower()
        if "limit" in low or "no right to create" in low:
            raise BotsLimitReached("Telegram bot-creation limit reached on "
                                   "this account")
        if any(k in low for k in ("taken", "sorry", "available", "invalid",
                                  "can't", "cannot")):
            raise UsernameTaken(username)
        raise BotCreatorError(f"BotFather: {text[:120]!r}")


def confirm_phrase(text: str) -> str:
    """The exact confirmation sentence @BotFather wants for /deletebot.

    BotFather quotes it inside the prompt ("Send 'Yes, delete it.' to
    confirm.") — pull it out verbatim; fall back to the canonical phrase.
    """
    for pat in (r"[“\"']([Yy]es[^“\"']*?delete[^“\"']*?)[”\"']",
                r"[“\"']([Yy]es[^“\"']*?sure[^“\"']*?)[”\"']"):
        m = re.search(pat, text or "")
        if m:
            return m.group(1).strip()
    return "Yes, I am totally sure."


class BotDeleter:
    """Permanently delete a bot through @BotFather using a USER session.

    Same hard constraint as creation: only the account that OWNS the bot can
    delete it. Used with the bot owner's own online userbot.
    """

    def __init__(self, client, chat=BOTFATHER, reply_timeout=20.0):
        self.client = client
        self.chat = chat
        self.reply_timeout = reply_timeout

    async def _peek_latest(self) -> int:
        msgs = await self.client.get_messages(self.chat, limit=1)
        return msgs[0].id if msgs else 0

    async def _next_reply(self, anchor: int, timeout: float = None):
        """Return the first BotFather message newer than `anchor`."""
        limit = timeout if timeout is not None else self.reply_timeout
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            msgs = await self.client.get_messages(self.chat, limit=5)
            for m in msgs:
                if getattr(m, "out", False):
                    continue
                if anchor and m.id <= anchor:
                    continue
                if getattr(m, "sender_id", None) in (None, _BOTFATHER_ID):
                    return m
            await asyncio.sleep(0.8 + random.uniform(0, 0.5))
        raise BotCreatorError("BotFather reply timeout")

    async def delete_bot(self, username: str) -> bool:
        username = (username or "").lstrip("@")
        anchor = await self._peek_latest()
        await _safe_send(self.client, self.chat, "/deletebot")
        pick = await self._next_reply(anchor)
        anchor = pick.id
        await _safe_send(self.client, self.chat, "@" + username)
        conf = await self._next_reply(anchor)
        text = conf.text or ""
        low = text.lower()
        if any(k in low for k in ("different owner", "not the owner",
                                  "can't delete", "cannot delete",
                                  "no right to delete")):
            raise NotBotOwner(username)
        # Prefer the inline confirmation button when BotFather shows one.
        if getattr(conf, "buttons", None):
            for row in conf.buttons:
                for btn in row:
                    label = (btn.text or "").lower()
                    if any(w in label for w in ("yes", "sure", "delete")):
                        try:
                            await btn.click()
                            return True
                        except Exception as e:
                            logger.warning("delete button click failed: %s",
                                           type(e).__name__)
                        break
                else:
                    continue
                break
        # Fall back to the typed confirmation sentence.
        await _safe_send(self.client, self.chat, confirm_phrase(text))
        try:
            final = await self._next_reply(conf.id, timeout=12.0)
        except BotCreatorError:
            return True   # BotFather edits in place: no new message = done
        f_low = (final.text or "").lower()
        if any(k in f_low for k in ("sorry", "can't", "cannot",
                                    "different owner")):
            raise BotCreatorError("delete confirmation was not accepted")
        return True