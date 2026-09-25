"""!react (chat auto-react / one-shot) + !reacton/!reactoff/!listreact (target auto-react).

Merged semantics:
  !react              -> status
  !react <emoji> (reply) -> react to that message once
  !react on|off       -> toggle chat auto-react on own messages
  !react <emoji>      -> set chat emoji + enable
  !reactoff (reply)   -> disable target auto-react (hotlead)
  !reactoff           -> disable chat auto-react (ub-v2)
  !reacton <emoji> (reply/mention) -> target auto-react
  !listreact          -> list target auto-reacts
"""
import logging

from telethon import events
from telethon.errors import FloodWaitError
from telethon.tl.functions.messages import SendReactionRequest
from telethon.tl.types import ReactionEmoji

from modules.helpers import (get_target_uid_mention, is_owner_event, pat,
                             pat_args, run_owner_cmd)
from modules.texts import font, h

logger = logging.getLogger("supreme.reactions")


async def _react_msg(client, chat_id, msg_id, emoji):
    try:
        await client(SendReactionRequest(
            peer=chat_id, msg_id=msg_id, reaction=[ReactionEmoji(emoticon=emoji)]))
    except FloodWaitError as e:
        from modules.helpers import sleep_handle_flood
        await sleep_handle_flood(e, logger, f"REACT:{chat_id}")


async def cmd_react(inst, event):
    args = event.text.strip().split()
    chat_id = event.chat_id
    is_reply = event.is_reply

    if len(args) == 1 and not is_reply:
        emoji = inst.state.react_emoji.get(chat_id, "None")
        status = "✅ ON" if inst.state.react_enabled.get(chat_id, False) else "❌ OFF"
        await event.respond(
            f"📊 Reaction status: {status}\nEmoji: {emoji}\n\n"
            "Use `!react <emoji>` to set, `!react on/off` to toggle, "
            "`!reacton <emoji>` to auto-react to the replied user.")
        return

    if is_reply:
        if len(args) < 2:
            await event.respond("❌ Reply with `!react <emoji>` to react to that message.")
            return
        emoji = args[1]
        try:
            reply = await event.get_reply_message()
            await _react_msg(inst.client, chat_id, reply.id, emoji)
            await event.delete()
        except Exception as e:
            await event.respond(f"❌ Failed to react: {str(e)[:100]}")
        return

    option = args[1].lower()
    if option == "on":
        if chat_id not in inst.state.react_emoji or not inst.state.react_emoji[chat_id]:
            inst.state.react_emoji[chat_id] = "🔥"
        inst.state.react_enabled[chat_id] = True
        inst.state.save()
        await event.respond(f"✅ Auto-reaction ON with `{inst.state.react_emoji[chat_id]}`")
        return
    if option == "off":
        inst.state.react_enabled[chat_id] = False
        inst.state.save()
        await event.respond("✅ Auto-reaction OFF")
        return
    emoji = option
    inst.state.react_emoji[chat_id] = emoji
    inst.state.react_enabled[chat_id] = True
    inst.state.save()
    await event.respond(f"✅ Auto-reaction set to `{emoji}` and turned ON")


async def cmd_reactoff(inst, event):
    uid = await get_target_uid_mention(event)
    if uid:
        if str(uid) in inst.state.react_targets:
            del inst.state.react_targets[str(uid)]
            inst.state.save()
            await event.respond(f"{h()} {font('Auto-reaction disabled.')}")
        else:
            await event.respond(f"{h()} {font('No auto-reaction for this user.')}")
        return
    inst.state.react_enabled[event.chat_id] = False
    inst.state.save()
    await event.respond("✅ Reaction OFF")


async def cmd_reacton(inst, event):
    uid = await get_target_uid_mention(event)
    if not uid:
        await event.respond(f"{h()} {font('Reply to a user or mention them.')}")
        return
    args = event.text.strip().split()[1:]
    if not args:
        await event.respond(f"{h()} {font('Usage: !reacton <emoji> (reply to user)')}")
        return
    emoji = args[0]
    inst.state.react_targets[str(uid)] = emoji
    inst.state.save()
    await event.respond(
        f"{h()} {font('Auto-reaction enabled!')}\n"
        f"{font('User ID:')} `{uid}`\n{font('Emoji:')} {emoji}", parse_mode="Markdown")


async def cmd_listreact(inst, event):
    if not inst.state.react_targets:
        await event.respond(f"{h()} {font('No auto-react targets.')}")
        return
    lines = [f"{h()} {font('Auto-React Targets:')}\n"]
    for uid, cfg in inst.state.react_targets.items():
        lines.append(f"• `{uid}` ➜ {cfg}")
    await event.respond("\n".join(lines), parse_mode="Markdown")


async def _auto_react_own(inst, event):
    chat_id = event.chat_id
    if not event.text:
        return
    if inst.state.react_enabled.get(chat_id, False) and not event.text.startswith(("!", "/", ".")):
        emoji = inst.state.react_emoji.get(chat_id, "🔥")
        try:
            await _react_msg(inst.client, chat_id, event.id, emoji)
        except Exception as e:
            logger.debug("react own err %s", e)


async def _target_react(inst, event):
    if event.out:
        return
    cfg = inst.state.react_targets.get(str(event.sender_id))
    if not cfg:
        return
    emoji = cfg if isinstance(cfg, str) else cfg.get("emoji", "🤣")
    try:
        await _react_msg(inst.client, event.chat_id, event.id, emoji)
    except Exception as e:
        logger.debug("target react err %s", e)


async def register(inst):
    client = inst.client

    async def _h(pattern, func):
        @client.on(events.NewMessage(outgoing=True, pattern=pattern))
        async def _w(event):
            if not is_owner_event(event, inst.owner_id):
                return
            await run_owner_cmd(inst, event, func)

    await _h(pat_args("react", r"(?:\s+(.+))?"), cmd_react)
    await _h(pat("reactoff"), cmd_reactoff)
    await _h(pat("stopreact"), cmd_reactoff)  # alias
    await _h(pat_args("reacton", r"(?:\s+(.+))?"), cmd_reacton)
    await _h(pat("listreact"), cmd_listreact)

    @client.on(events.NewMessage(outgoing=True))
    async def _own(event):
        await _auto_react_own(inst, event)

    @client.on(events.NewMessage())
    async def _tgt(event):
        await _target_react(inst, event)
