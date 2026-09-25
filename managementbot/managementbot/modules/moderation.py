"""Moderation: !kick !kickall !ban !unban !mute !unmute !warn !del !chud !purge
!selfpurge !delme !tagall !rules !leave."""
import asyncio
import logging
from datetime import datetime, timedelta

from telethon import events
from telethon.errors import FloodWaitError
from telethon.tl.functions.channels import EditAdminRequest
from telethon.tl.functions.channels import LeaveChannelRequest
from telethon.tl.functions.messages import DeleteChatUserRequest
from telethon.tl.types import ChatAdminRights, MessageEntityMentionName

from modules.helpers import (get_target_from_event, is_owner_event,
                             parse_delay_suffix, pat,
                             pat_args, run_owner_cmd, sleep_handle_flood)
from modules.texts import font3

logger = logging.getLogger("supreme.moderation")


async def _perm_check(inst, event):
    try:
        perms = await inst.client.get_permissions(event.chat_id, "me")
        return perms
    except Exception:
        return None


async def cmd_ban(inst, event):
    user = await get_target_from_event(inst.client, event, inst.owner_id)
    if not user:
        await event.respond("❌ Reply to a message or pass user id.")
        return
    try:
        await inst.client.edit_permissions(event.chat_id, user.id, view_messages=False)
        await event.respond("✅ User banned.")
    except Exception as e:
        await event.respond(f"❌ Failed: {e}")


async def cmd_unban(inst, event):
    user = await get_target_from_event(inst.client, event, inst.owner_id)
    if not user:
        await event.respond("❌ Reply to a message or pass user id.")
        return
    try:
        await inst.client.edit_permissions(event.chat_id, user.id, view_messages=True)
        await event.respond("✅ User unbanned.")
    except Exception as e:
        await event.respond(f"❌ Failed: {e}")


async def cmd_mute(inst, event):
    user = await get_target_from_event(inst.client, event, inst.owner_id)
    if not user:
        await event.respond("❌ Reply to a message or pass user id.")
        return
    try:
        await inst.client.edit_permissions(event.chat_id, user.id, send_messages=False)
        await event.respond("✅ User muted.")
    except Exception as e:
        await event.respond(f"❌ Failed: {e}")


async def cmd_unmute(inst, event):
    user = await get_target_from_event(inst.client, event, inst.owner_id)
    if not user:
        await event.respond("❌ Reply to a message or pass user id.")
        return
    try:
        await inst.client.edit_permissions(event.chat_id, user.id, send_messages=True)
        await event.respond("✅ User unmuted.")
    except Exception as e:
        await event.respond(f"❌ Failed: {e}")


async def cmd_promote(inst, event):
    user = await get_target_from_event(inst.client, event, inst.owner_id)
    if not user:
        await event.respond("❌ Reply to a message or pass user id.")
        return
    try:
        rights = ChatAdminRights(
            change_info=True, delete_messages=True, ban_users=True,
            invite_users=True, pin_messages=True, manage_call=True,
            manage_topics=True)
        await inst.client(EditAdminRequest(
            channel=event.chat_id, user_id=user, admin_rights=rights,
            rank="admin"))
        await event.respond("✅ User promoted to admin.")
    except Exception as e:
        await event.respond(f"❌ Failed: {e}")


async def cmd_demote(inst, event):
    user = await get_target_from_event(inst.client, event, inst.owner_id)
    if not user:
        await event.respond("❌ Reply to a message or pass user id.")
        return
    try:
        await inst.client(EditAdminRequest(
            channel=event.chat_id, user_id=user,
            admin_rights=ChatAdminRights(), rank=""))
        await event.respond("✅ User demoted.")
    except Exception as e:
        await event.respond(f"❌ Failed: {e}")


async def cmd_kick(inst, event):
    user = await get_target_from_event(inst.client, event, inst.owner_id)
    if not user:
        await event.respond("❌ Reply to user's message with `!kick`")
        return
    try:
        perms = await _perm_check(inst, event)
        if perms is None or not perms.is_admin or not perms.ban_users:
            await event.respond("❌ I need admin rights with ban permission!")
            return
        await inst.client.kick_participant(event.chat_id, user.id)
        try:
            await inst.client.edit_permissions(event.chat_id, user.id, view_messages=True)
        except Exception:
            pass
        await event.respond(f"👢 Kicked: {getattr(user, 'first_name', user.id)}")
    except Exception as e:
        await event.respond(f"❌ Error: {str(e)[:100]}")


async def cmd_kickall(inst, event):
    status = await event.respond("🔍 Scanning for non-admin users...")
    try:
        my_perms = await inst.client.get_permissions(event.chat_id, "me")
        if not my_perms.is_admin or not my_perms.ban_users:
            await status.edit("❌ I need admin rights with ban permission!")
            return
        participants = await inst.client.get_participants(event.chat_id)
        me = await inst.client.get_me()
        admins, non_admins = [], []
        for p in participants:
            if p.id == me.id:
                continue
            try:
                perms = await inst.client.get_permissions(event.chat_id, p.id)
                (admins if perms.is_admin else non_admins).append(p)
            except Exception:
                non_admins.append(p)
        await status.edit(f"🔍 Kicking {len(non_admins)} non-admin users...")
        kicked = 0
        for user in non_admins[:50]:
            try:
                await inst.client.kick_participant(event.chat_id, user.id)
                kicked += 1
                await asyncio.sleep(0.5)
            except FloodWaitError as e:
                await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
            except Exception:
                pass
        await status.edit(f"✅ Kicked {kicked} non-admin users\n👑 Admins: {len(admins)} protected")
    except Exception as e:
        try:
            await status.edit(f"❌ Error: {str(e)[:100]}")
        except Exception:
            pass


async def cmd_warn(inst, event):
    user = await get_target_from_event(inst.client, event, inst.owner_id)
    if not user:
        await event.respond("❌ Reply to a message.")
        return
    uid = user.id
    key = (event.chat_id, uid)
    inst.state.warns[key] = inst.state.warns.get(key, 0) + 1
    warns = inst.state.warns[key]
    await event.respond(f"⚠️ Warning {warns} for user {uid}")
    if warns >= 3:
        await inst.client.edit_permissions(event.chat_id, uid, view_messages=False)
        await event.respond("⛔ User banned after 3 warnings.")


async def cmd_del(inst, event):
    """Merged !del: delete replied message + command msg (hotlead) AND the target
    user's last-hour messages (ub-v2)."""
    if not event.is_reply:
        await event.respond("❌ Reply to a user's message with `!del`")
        return
    chat_id = event.chat_id
    reply = await event.get_reply_message()
    if reply is None:
        await event.respond("❌ Reply message not found.")
        return
    if getattr(event, "is_group", False) or getattr(event, "is_channel", False):
        try:
            perms = await inst.client.get_permissions(chat_id, "me")
            if not perms.delete_messages:
                await event.respond("❌ I need delete permission in this chat.")
                return
        except Exception:
            await event.respond("❌ Could not verify delete permission.")
            return
    target_user = reply.sender_id
    if target_user is None:
        await event.respond("❌ Cannot determine the sender of that message.")
        return
    deleted = 0
    try:
        await reply.delete()
        deleted += 1
    except Exception:
        pass
    try:
        from datetime import timezone
        one_hour_ago_aware = datetime.now(timezone.utc) - timedelta(hours=1)
        one_hour_ago_naive = datetime.now() - timedelta(hours=1)
        messages = await inst.client.get_messages(
            chat_id, from_user=target_user, limit=200)
        for msg in messages:
            d = getattr(msg, "date", None)
            if d is not None:
                try:
                    if d.tzinfo is not None:
                        if d < one_hour_ago_aware:
                            break
                    else:
                        if d < one_hour_ago_naive:
                            break
                except Exception:
                    pass
            try:
                await msg.delete()
                deleted += 1
                await asyncio.sleep(0.05)
            except FloodWaitError as e:
                await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
            except Exception:
                pass
    except Exception:
        pass
    try:
        await event.delete()
    except Exception:
        pass
    await event.respond(f"🗑️ Deleted {deleted} messages (reply + target's last hour).")


async def cmd_chud(inst, event):
    m = event.pattern_match
    count = int(m.group(1)) if m and m.group(1) else 0
    count = min(count, 1000)
    if count < 1:
        await event.respond("❌ Count must be positive.")
        return
    chat_id = event.chat_id
    me = await inst.client.get_me()
    try:
        perms = await inst.client.get_permissions(chat_id, "me")
        if not perms.delete_messages:
            await event.respond("❌ I need delete permission in this chat.")
            return
    except Exception:
        pass
    try:
        messages = await inst.client.get_messages(chat_id, limit=count * 2 + 50)
    except Exception as e:
        await event.respond(f"❌ Failed to fetch messages: {str(e)[:100]}")
        return
    non_bot = [msg for msg in messages if msg.sender_id != me.id]
    if not non_bot:
        await event.respond("✅ No messages from other users found to delete.")
        return
    deleted = 0
    for msg in non_bot[:count]:
        try:
            await msg.delete()
            deleted += 1
            await asyncio.sleep(0.1)
        except Exception:
            pass
    await event.respond(f"🗑️ Deleted {deleted} messages from others (excluding my own).")


async def cmd_purge(inst, event):
    if not event.is_reply:
        await event.respond("❌ Reply to a message.")
        return
    reply = await event.get_reply_message()
    user = await reply.get_sender()
    count = 0
    try:
        async for msg in inst.client.iter_messages(event.chat_id, from_user=user.id):
            try:
                await msg.delete()
                count += 1
                if count >= 200:
                    break
                await asyncio.sleep(0.15)
            except FloodWaitError as e:
                await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
            except Exception:
                pass
    except FloodWaitError as e:
        await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
    except Exception:
        pass
    await event.respond(f"✅ Purged {count} messages.")


async def cmd_selfpurge(inst, event):
    count = 0
    try:
        async for msg in inst.client.iter_messages(event.chat_id, from_user="me"):
            try:
                await msg.delete()
                count += 1
                if count >= 200:
                    break
                await asyncio.sleep(0.15)
            except FloodWaitError as e:
                await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
            except Exception:
                pass
    except FloodWaitError as e:
        await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
    except Exception:
        pass
    await event.respond(f"✅ Deleted {count} of my messages.")


async def cmd_delme(inst, event):
    """!delme [chat_id] — delete ALL of my messages in current chat, or the
    given chat/group/DM id (e.g. !delme -1001234567890)."""
    raw = (event.message.text or "").split(maxsplit=1)
    target = event.chat_id
    title = "this chat"
    try:
        ent = await inst.client.get_entity(target)
        title = getattr(ent, "title", None) or getattr(ent, "first_name", None) or str(target)
    except Exception:
        pass
    count = None
    if len(raw) >= 2:
        args = raw[1].strip().split()
        if args[0].lower() in ("--chat", "-c") and len(args) >= 2:
            try:
                target = int(args[1])
            except ValueError:
                await event.respond(font3(
                    "❌ Invalid chat id. Usage: !delme --chat <chat_id>"))
                return
            try:
                ent = await inst.client.get_entity(target)
                title = (getattr(ent, "title", None)
                          or getattr(ent, "first_name", None) or str(target))
            except Exception:
                title = str(target)
        elif args[0].isdigit():
            count = max(1, min(int(args[0]), 1000))
        else:
            await event.respond(font3(
                "❌ Invalid value. Use !delme [count] or !delme --chat <chat_id>."))
            return
    # delete the !delme command message itself
    try:
        await event.message.delete()
    except Exception:
        pass
    status = await event.respond(f"🧹 {font3('Deleting all my messages from')} **{title}** ...")
    me_id = inst.owner_id
    try:
        me = await inst.client.get_me()
        me_id = me.id
    except Exception:
        pass
    deleted = 0

    async def _wipe(filtered):
        nonlocal deleted
        kwargs = {"limit": count or 2000}
        if filtered:
            kwargs["from_user"] = me_id
        async for msg in inst.client.iter_messages(target, **kwargs):
            if not filtered and not (getattr(msg, "out", False) or msg.sender_id == me_id):
                continue
            try:
                await msg.delete()
                deleted += 1
                if deleted >= (count or 1000):
                    break
                if deleted % 20 == 0:
                    try:
                        await status.edit(f"🧹 {font3('Deleted')} {deleted} ...")
                    except Exception:
                        pass
                await asyncio.sleep(0.1)
            except FloodWaitError as e:
                await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
            except Exception:
                pass

    try:
        await _wipe(True)
        if deleted == 0:
            await _wipe(False)
    except FloodWaitError as e:
        await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
    except Exception as e:
        logger.warning("delme failed for USER:%s: %s", inst.owner_id, e)
    done_text = f"✅ {font3('Deleted')} {deleted} {font3('of my messages from')} **{title}**."
    try:
        await status.edit(done_text)
    except Exception:
        try:
            status = await event.respond(done_text)
        except Exception:
            return
    # auto-remove the report after 5 seconds
    await asyncio.sleep(5)
    try:
        await status.delete()
    except Exception:
        pass


async def _tagall_error(inst, chat_id, exc):
    try:
        await inst.client.send_message(
            chat_id,
            f"❌ TAGALL error — {str(exc)[:120]}\n"
            "Check that I can send messages here.")
    except Exception:
        pass


async def _clean_name(first_name) -> str:
    fname = (first_name or "User")
    fname = " ".join(str(fname).replace("\r", " ").replace("\n", " ").split())
    return fname or "User"


async def _tagall_send(inst, chat_id, text, users):
    """Send a chunk that REALLY mentions the users.

    ``[Name](tg://user?id=..)`` render as a plain text-link and Telethon's
    markdown leaves ``_`` / ``*`` in user names as literal characters — so a
    tag that "writes every name but tags nobody". Instead attach real
    ``MessageEntityMentionName`` entities (proper mention highlight + the
    user actually gets tagged). Sent through the RAW send so the font
    wrapper cannot shift entity offsets.
    """
    buf = ""
    if text and text.strip():
        buf = text.rstrip() + "\n"
    ents = []
    for u in users:
        name = await _clean_name(u.first_name)
        o = len(buf)
        buf += name + "\n"
        ents.append(MessageEntityMentionName(o, len(name),
                                             user_id=getattr(u, "id", 0)))
    send_fn = getattr(inst.client, "_supreme_raw_send", None)
    if send_fn is None:
        send_fn = inst.client.send_message
    await send_fn(chat_id, buf, entities=ents, parse_mode=None,
                  link_preview=False)


async def _tagall_task(inst, chat_id, text, delay):
    """!tagall [text] — continuously tag every participant (~6 per message)."""
    my_token = object()
    inst.state.tagall_tokens[chat_id] = my_token
    first_err = True
    try:
        while inst.state.tagall_tokens.get(chat_id) is my_token:
            try:
                me = await inst.client.get_me()
                me_id = me.id
            except Exception:
                me_id = inst.owner_id
            members = []
            try:
                async for user in inst.client.iter_participants(chat_id):
                    if getattr(user, "id", None) == me_id:
                        continue
                    members.append(user)
            except asyncio.CancelledError:
                raise
            except FloodWaitError as e:
                await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
                continue
            except Exception as e:
                if first_err:
                    await _tagall_error(inst, chat_id, e)
                    first_err = False
                break
            if not members:
                await asyncio.sleep(delay * 2)
                continue
            try:
                for i in range(0, len(members), 6):
                    await _tagall_send(inst, chat_id, text,
                                       members[i:i + 6])
                    await asyncio.sleep(delay)
                await asyncio.sleep(delay * 2)  # breathe between cycles
            except asyncio.CancelledError:
                raise
            except FloodWaitError as e:
                await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
            except Exception as e:
                if first_err:
                    await _tagall_error(inst, chat_id, e)
                    first_err = False
    finally:
        if inst.state.tagall_tokens.get(chat_id) is my_token:
            inst.state.tagall_tokens.pop(chat_id, None)


async def cmd_tagall(inst, event):
    args = event.text.strip().split(None, 1)
    text, override = parse_delay_suffix(args[1] if len(args) > 1 else "")
    delay = override if override is not None else inst.state.delays.get("tagall", 1.0)
    inst.tasks.start(_tagall_task(inst, event.chat_id, text, delay),
                     event.chat_id, "tagall")
    note = f" (text: {text[:40]})" if text else ""
    d_note = f" (delay {delay}s)" if override is not None else ""
    await event.respond(f"📢 TAGALL ON in this chat{note}{d_note} — `!stoptagall` to stop.")


async def cmd_stoptagall(inst, event):
    inst.state.tagall_tokens.pop(event.chat_id, None)
    inst.tasks.cancel(event.chat_id, "tagall")
    await event.respond("✅ TAGALL OFF")


# ---------------------------------------------------------------------- #
# DM locks: !dmlock / !dmunlock — auto-delete locked message types from a user
# ---------------------------------------------------------------------- #
DM_TYPE_KEYS = ["text", "photo", "video", "gif", "sticker", "voice",
                "audio", "file", "link"]


async def _dm_detect(event) -> list:
    """Return which DM types an incoming event matches."""
    hits = []
    media = getattr(event, "media", None)
    text = event.text or ""
    if media is not None:
        from telethon.tl.types import (DocumentAttributeAnimated,
                                       DocumentAttributeAudio,
                                       DocumentAttributeFilename,
                                       DocumentAttributeSticker,
                                       MessageMediaDocument,
                                       MessageMediaPhoto)
        if isinstance(media, MessageMediaPhoto):
            hits.append("photo")
        elif isinstance(media, MessageMediaDocument):
            sticker = gif_ = audio = voice = False
            fname = ""
            for attr in getattr(media.document, "attributes", []) or []:
                if isinstance(attr, DocumentAttributeSticker):
                    sticker = True
                elif isinstance(attr, DocumentAttributeAnimated):
                    gif_ = True
                elif isinstance(attr, DocumentAttributeAudio):
                    audio = True
                    if getattr(attr, "voice", False):
                        voice = True
                elif isinstance(attr, DocumentAttributeFilename):
                    fname = attr.file_name or ""
            if sticker:
                hits.append("sticker")
            if gif_:
                hits.append("gif")
            if audio:
                hits.append("audio")
            if voice:
                hits.append("voice")
            if fname and not sticker and not gif_ and not audio:
                hits.append("file")
            if not sticker and not gif_ and not audio and not fname:
                hits.append("file")
        if getattr(event, "video", None):
            hits.append("video")
    if text:
        if "http://" in text or "https://" in text or "t.me/" in text:
            hits.append("link")
        if media is None:
            hits.append("text")
    return hits


def _dm_key(chat_id: int, uid: int) -> str:
    return f"{chat_id}_{uid}"


async def cmd_dmlock(inst, event):
    args = event.text.strip().split(None, 2)
    if len(args) < 2:
        await event.respond("Usage: `!dmlock <type,...|all>` (reply/mention the user)\n"
                            "Types: " + ", ".join(DM_TYPE_KEYS) + " — or `all`")
        return
    types = [t.strip().lower() for t in args[1].split(",") if t.strip()]
    if types == ["all"]:
        types = list(DM_TYPE_KEYS)
    bad = [t for t in types if t not in DM_TYPE_KEYS]
    if bad:
        await event.respond(f"❌ Unknown type(s): {', '.join(bad)}.\n"
                            "Allowed: " + ", ".join(DM_TYPE_KEYS))
        return
    user = await get_target_from_event(inst.client, event, inst.owner_id)
    if not user:
        await event.respond("❌ Reply to the user's message or @mention them.")
        return
    key = _dm_key(event.chat_id, user.id)
    lst = inst.state.dmlocks.setdefault(key, [])
    for t in types:
        if t not in lst:
            lst.append(t)
    inst.state.save()
    await event.respond(f"🔒 DM LOCK on `{user.id}`: `{', '.join(lst)}`")


async def cmd_dmunlock(inst, event):
    args = event.text.strip().split(None, 2)
    user = await get_target_from_event(inst.client, event, inst.owner_id)
    if user is None:
        prefix = str(event.chat_id) + "_"
        keys = [k for k in inst.state.dmlocks if k.startswith(prefix)]
        for k in keys:
            inst.state.dmlocks.pop(k, None)
        inst.state.save()
        await event.respond(f"🔓 Unlocked {len(keys)} user lock(s) in this chat."
                            if keys else "ℹ️ No DM locks in this chat.")
        return
    key = _dm_key(event.chat_id, user.id)
    if key not in inst.state.dmlocks:
        await event.respond(f"ℹ️ No DM locks on user `{user.id}`.")
        return
    if len(args) < 2:
        del inst.state.dmlocks[key]
        inst.state.save()
        await event.respond(f"🔓 All locks removed for user `{user.id}`.")
        return
    types = [t.strip().lower() for t in args[1].split(",") if t.strip()]
    lst = inst.state.dmlocks[key]
    for t in types:
        if t in lst:
            lst.remove(t)
    if not lst:
        del inst.state.dmlocks[key]
    inst.state.save()
    await event.respond(f"🔓 Unlocked `{', '.join(types)}` for user `{user.id}`.")


async def cmd_rules(inst, event):
    await event.reply("📜 Group Rules:\n1. No spamming\n2. No offensive content\n3. Respect all members.")


async def cmd_leave(inst, event):
    if not (event.is_group or event.is_channel):
        await event.respond("❌ Only works in groups/channels")
        return
    chat = await event.get_chat()
    title = getattr(chat, "title", "this chat")
    try:
        await event.respond(f"👋 Leaving {title}...")
        if event.is_channel:
            await inst.client(LeaveChannelRequest(event.chat_id))
        else:
            me = await inst.client.get_me()
            await inst.client(DeleteChatUserRequest(event.chat_id, me.id))
    except Exception as e:
        await event.respond(f"❌ Failed: {str(e)}")


async def register(inst):
    client = inst.client

    async def _h(pattern, func):
        @client.on(events.NewMessage(outgoing=True, pattern=pattern))
        async def _w(event):
            if not is_owner_event(event, inst.owner_id):
                return
            await run_owner_cmd(inst, event, func)

    for name, func in [
        ("ban", cmd_ban), ("unban", cmd_unban), ("mute", cmd_mute), ("unmute", cmd_unmute),
        ("kick", cmd_kick), ("kickall", cmd_kickall), ("warn", cmd_warn), ("del", cmd_del),
        ("promote", cmd_promote), ("demote", cmd_demote),
        ("purge", cmd_purge), ("selfpurge", cmd_selfpurge), ("delme", cmd_delme),
        ("tagall", cmd_tagall), ("stoptagall", cmd_stoptagall),
        ("dmlock", cmd_dmlock), ("dmunlock", cmd_dmunlock),
        ("rules", cmd_rules), ("leave", cmd_leave),
    ]:
        await _h(pat(name), func)

    @client.on(events.NewMessage())
    async def _dm_lock_enforcer(event):
        """DM lock: delete a locked user's matching message types automatically."""
        if event.out:
            return
        try:
            key = _dm_key(event.chat_id, event.sender_id)
            types = inst.state.dmlocks.get(key)
            if types:
                hits = await _dm_detect(event)
                if any(t in types for t in hits):
                    await event.delete()
        except Exception:
            pass

    @client.on(events.NewMessage(outgoing=True, pattern=pat_args("chud", r"\s*(\d+)")))
    async def _chud(event):
        if not is_owner_event(event, inst.owner_id):
            return
        await run_owner_cmd(inst, event, cmd_chud)
