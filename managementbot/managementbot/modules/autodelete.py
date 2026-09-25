"""!sabchup / !bhok / !chup / !bol / !safe + auto-delete handler (ub-v2)."""
import asyncio
import logging

from telethon import events

from modules.helpers import is_owner_event, pat, run_owner_cmd
from modules.texts import font, h

logger = logging.getLogger("supreme.autodelete")


async def sabchup(inst, event):
    chat_id = event.chat_id
    try:
        perms = await inst.client.get_permissions(chat_id, "me")
        has_perm = bool(perms and perms.delete_messages)
    except Exception:
        has_perm = False
    if not has_perm:
        await event.respond("❌ I need admin rights in this chat!")
        return
    inst.state.auto_delete_chats[chat_id] = True
    inst.state.save()
    await event.respond("🗑️ SAB CHUP!\n⚡ Messages (yours included) are deleted instantly\n🔒 Safe users and bots stay protected")


async def bhok(inst, event):
    chat_id = event.chat_id
    if chat_id in inst.state.auto_delete_chats:
        inst.state.auto_delete_chats[chat_id] = False
        inst.state.save()
    await event.respond("✅ BHOK! (Everyone can talk again)")


async def chup(inst, event):
    if not event.is_reply:
        await event.respond("❌ Reply to user's message with `!chup`")
        return
    chat_id = event.chat_id
    reply = await event.get_reply_message()
    user_id = reply.sender_id
    username = None
    try:
        sender = await reply.get_sender()
        username = sender.username
    except Exception:
        pass
    inst.state.add_delete_target(chat_id, user_id, username)
    try:
        await inst.client.edit_permissions(chat_id, user_id, send_messages=False)
    except Exception:
        pass
    await event.respond("🤐 CHUP! User muted + auto-delete ON.\n(Unmute with a reply to `!bol`)")


async def bol(inst, event):
    if not event.is_reply:
        await event.respond("❌ Reply to user's message with `!bol`")
        return
    chat_id = event.chat_id
    reply = await event.get_reply_message()
    user_id = reply.sender_id
    username = None
    try:
        sender = await reply.get_sender()
        username = sender.username
    except Exception:
        pass
    inst.state.remove_delete_target(chat_id, user_id, username)
    try:
        await inst.client.edit_permissions(chat_id, user_id, send_messages=True)
    except Exception:
        pass
    await event.respond("🗣️ BOL! User unmuted.")


async def safe(inst, event):
    args = event.text.strip().split()[1:]
    if not args and not event.is_reply:
        if not inst.state.safe_users:
            await event.respond("🛡️ Safe list empty\nUse: `!safe @user`")
        else:
            await event.respond(f"🛡️ Safe users: {len(inst.state.safe_users)}")
        return
    if event.is_reply:
        reply = await event.get_reply_message()
        username = None
        try:
            sender = await reply.get_sender()
            username = sender.username
        except Exception:
            pass
        inst.state.add_safe(reply.sender_id, username)
        await event.respond("✅ Protected user")
        return
    for arg in args:
        username = arg.lstrip("@")
        try:
            user = await inst.client.get_entity(username)
            inst.state.add_safe(user.id, username)
        except Exception:
            pass
    await event.respond(f"✅ Protected {len(args)} users")


async def gchup(inst, event):
    if not event.is_reply:
        await event.respond("❌ Reply to user's message with `!gchup`")
        return
    chat_id = event.chat_id
    reply = await event.get_reply_message()
    user_id = reply.sender_id
    username = None
    try:
        sender = await reply.get_sender()
        username = sender.username
    except Exception:
        pass
    inst.state.add_global_delete_target(user_id, username)
    try:
        await inst.client.edit_permissions(chat_id, user_id, send_messages=False)
    except Exception:
        pass
    await event.respond("🤐 GCHUP! Auto-delete ON in every chat + mute attempted.\n(Turn off with a reply to `!gbol`)")


async def gbol(inst, event):
    if not event.is_reply:
        await event.respond("❌ Reply to user's message with `!gbol`")
        return
    chat_id = event.chat_id
    reply = await event.get_reply_message()
    user_id = reply.sender_id
    username = None
    try:
        sender = await reply.get_sender()
        username = sender.username
    except Exception:
        pass
    inst.state.remove_global_delete_target(user_id, username)
    try:
        await inst.client.edit_permissions(chat_id, user_id, send_messages=True)
    except Exception:
        pass
    await event.respond("🗣️ GBOL! User is safe in every chat now.")


async def gsabchup(inst, event):
    inst.state.global_auto_delete = True
    inst.state.save()
    await event.respond("🗑️ GSAB CHUP!\n⚡ HAR chat ke sabke messages (aapke bhi) instant delete\n🔒 Safe users aur bot safe hain")


async def gbhok(inst, event):
    inst.state.global_auto_delete = False
    inst.state.save()
    await event.respond("✅ GBHOK! Global auto-delete OFF.")


async def _auto_delete_handler(inst, event):
    chat_id = event.chat_id
    if event.out:
        if inst.state.auto_delete_chats.get(chat_id, False) or inst.state.global_auto_delete:
            if event.text and event.text.lstrip().startswith(("!", "/", ".")):
                return
            try:
                await asyncio.sleep(inst.state.delete_delay)
                await event.delete()
            except Exception:
                pass
        return
    try:
        sender = await event.get_sender()
    except Exception:
        return
    if sender is None:
        return
    sender_id = sender.id
    username = sender.username if hasattr(sender, "username") else None

    if inst.state.should_delete(chat_id, sender_id, username):
        try:
            await event.delete()
        except Exception:
            pass
        return

    if inst.state.auto_delete_chats.get(chat_id, False) or inst.state.global_auto_delete:
        if getattr(sender, "bot", False):
            return
        if inst.state.is_safe(sender_id, username):
            return
        try:
            await asyncio.sleep(inst.state.delete_delay)
            await event.delete()
        except Exception:
            pass


async def register(inst):
    client = inst.client

    async def _h(pattern, func):
        @client.on(events.NewMessage(outgoing=True, pattern=pattern))
        async def _w(event):
            if not is_owner_event(event, inst.owner_id):
                return
            await run_owner_cmd(inst, event, func)

    await _h(pat("sabchup"), sabchup)
    await _h(pat("bhok"), bhok)
    await _h(pat("chup"), chup)
    await _h(pat("bol"), bol)
    await _h(pat("safe"), safe)
    await _h(pat("gsabchup"), gsabchup)
    await _h(pat("gbhok"), gbhok)
    await _h(pat("gchup"), gchup)
    await _h(pat("gbol"), gbol)

    @client.on(events.NewMessage())
    async def _del_handler(event):
        await _auto_delete_handler(inst, event)
