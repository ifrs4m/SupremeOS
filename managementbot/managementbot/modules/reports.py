"""Mass report:
    !rep <user|@channel>      — every hosted bot reports the target
    !rep -a <user|@channel>   — every hosted bot + every userbot account

(Userbot-ignore marker: any `!cmd -u` makes the account's userbot skip the
command entirely — hosted bots still run it. So `!rep -a` is how you include
userbots; `-u` means "userbot, ignore this".)

Best-effort by design:
  * Hosted bots (Bot API) have no native report call — they forward the
    target's message into @SpamBot (the only Bot-API report channel).
    So bot-reporting needs a REPLY to a message from the target AND the bot
    must be a member of the source chat.
  * Userbots use the native MTProto peer report
    (account.ReportPeerRequest, reason=spam) — works for user OR channel
    without a message, but only if the account can see the target.
Target: reply to a message, or pass @username / numeric id.
"""
import asyncio
import logging

from telethon import events
from telethon.errors import FloodWaitError
from telethon.tl.functions.account import ReportPeerRequest
from telethon.tl.types import InputReportReasonSpam, InputPeerUser, InputPeerChannel

from modules.helpers import is_owner_event, pat_args, run_owner_cmd

logger = logging.getLogger("supreme.reports")

SPAMBOT = "@SpamBot"
ALL_FLAGS = ("-a", "--all", "-all")


async def _resolve_target(inst, event):
    """Reply-first: reply -> target sender + the message to forward.
    Else arg '@username' / id. Returns (entity, reply_message_or_None)."""
    if getattr(event, "is_reply", False):
        try:
            reply = await event.get_reply_message()
            return await reply.get_sender(), reply
        except Exception:
            return None, None

    tokens = (getattr(event.message, "text", "") or "").split()
    target_tokens = [t for t in tokens[1:] if t.lower() not in ALL_FLAGS]
    if not target_tokens:
        return None, None
    raw = target_tokens[0]
    try:
        return await inst.client.get_entity(int(raw)), None
    except Exception:
        try:
            return await inst.client.get_entity(raw), None
        except Exception:
            return None, None


def _build_input_peer(entity):
    """Convert a User/Channel entity to InputPeer for ReportPeerRequest."""
    try:
        if hasattr(entity, "access_hash"):
            if hasattr(entity, "first_name"):  # User
                return InputPeerUser(entity.id, entity.access_hash)
            if hasattr(entity, "title"):  # Channel
                return InputPeerChannel(entity.id, entity.access_hash)
    except Exception:
        pass
    return entity  # fallback: let Telethon try to convert


async def _bots_report(bots, chat_id, msg_id):
    """Forward one of the target's messages into @SpamBot from every bot."""
    ok = 0
    for b in bots:
        try:
            await b.forward_message(
                chat_id=SPAMBOT, from_chat_id=chat_id, message_id=msg_id)
            ok += 1
        except Exception as e:
            logger.debug("hosted bot %s forward failed: %s",
                         getattr(b, "id", "?"), e)
        await asyncio.sleep(0.05)
    return ok


async def _userbot_report(client, entity, username=None):
    """Native MTProto peer report (account.ReportPeerRequest, reason=spam).

    Builds InputPeer from the entity's id+access_hash so it works across
    different Telethon clients (each has its own cache).
    """
    inp = _build_input_peer(entity)

    try:
        await client(ReportPeerRequest(
            peer=inp, reason=InputReportReasonSpam(), message=""))
        return True
    except FloodWaitError as e:
        try:
            wait = float(e.seconds)
        except (TypeError, ValueError):
            wait = 5.0
        logger.warning("report FloodWait on %s: sleeping %ss",
                       getattr(client, "_me", None), wait)
        await asyncio.sleep(min(wait, 300) + 1)
        return False
    except Exception as e:
        logger.warning("report failed on %s: %s: %s",
                       getattr(client, "_me", None),
                       type(e).__name__, e)
        return False


def _all_hosted_bots():
    from hosted_bots import core as hb
    seen, bots = set(), []
    for _, blist in list(hb.TENANT_BOTS.items()):
        for b in blist:
            try:
                bid = b.id
            except Exception:
                bid = id(b)
            if bid in seen:
                continue
            seen.add(bid)
            bots.append(b)
    return bots


def _online_userbots():
    try:
        from userbot_manager import INSTANCES
    except Exception:
        return
    for inst in list(INSTANCES.values()):
        if getattr(inst, "status", "") != "online":
            continue
        client = getattr(inst, "client", None)
        if client is None:
            continue
        try:
            if not client.is_connected():
                continue
        except Exception:
            continue
        yield client


async def _cmd_rep(inst, event):
    raw = getattr(event.message, "text", "") or ""
    all_mode = any(t.lower() in ALL_FLAGS for t in raw.split())

    target, reply = await _resolve_target(inst, event)
    if target is None:
        await event.respond(
            "⚠️ Reply to the target's message or send @username / id.")
        return

    label = (getattr(target, "username", None)
             or getattr(target, "title", None)
             or f"#{getattr(target, 'id', '')}")

    target_username = getattr(target, "username", None)

    bots = _all_hosted_bots()
    bot_ok = 0
    if reply is not None:
        bot_ok = await _bots_report(bots, reply.chat_id, reply.id)

    lines = [f"🛡 Report → {label}",
             f"🤖 Hosted bots: {bot_ok}/{len(bots)}"]
    if reply is None:
        lines.append("   (bot-report requires a reply; "
                     "direct reports work via userbot only)")

    if all_mode:
        u_ok = u_tot = 0
        for client in _online_userbots():
            u_tot += 1
            if await _userbot_report(client, target, target_username):
                u_ok += 1
            await asyncio.sleep(0.1)
        lines.append(f"👤 Userbots: {u_ok}/{u_tot}")

    await event.respond("\n".join(lines))


async def register(inst):
    client = inst.client

    @client.on(events.NewMessage(outgoing=True, pattern=pat_args("rep")))
    async def _w(event):
        if not is_owner_event(event, inst.owner_id):
            return
        await run_owner_cmd(inst, event, _cmd_rep)