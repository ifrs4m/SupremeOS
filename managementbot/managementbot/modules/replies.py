"""Reply-raid sets + swipe + replysupreme + watch + lock enforcement.

!reply/!sreply !rr/!srr !flag/!sflag !hrr/!shrr !replygod/!sgod !replykeng/!skeng
!swipe <text> (chat mode) | !swipe (reply = target mode, hotlead) | !stopswipe
!replysupreme/!stopreplysupreme  !watchon/!watchoff  !lock/!unlock
"""
import asyncio
import logging
import random
import re

from telethon import events

from modules.brand_defence import (SAFE_ROASTS, SAFE_WORDS, is_defamatory,
                                   is_safe_line, random_roast)
from modules.helpers import get_target_uid_mention, is_owner_event, pat, run_owner_cmd
from modules.state import LOCK_KEYS
from modules.texts import REPLY_SUPREME_TEXTS, SWIPE_TEXTS, flag_texts, font, fun_texts, h, heart_replies, reply_list, reply_texts

logger = logging.getLogger("supreme.replies")

REPLY_DELAY = 1.5

MEDIA_REPLY_DELAY = 0.8  # seconds between auto media replies in same chat

# compatibility aliases (tests + older imports reference these names)
_is_defamatory = is_defamatory

_ZERO_W = "\u200b"
_CMD_PREFIX_RE = re.compile(r"^([/!.\\\\])([A-Za-z])")


def _mimic_safe(text: str) -> str:
    """Rewrite a command-looking echo so NO engine can parse/execute it —
    userbot (outgoing command handlers) or hosted bots in the same chat —
    while the visible text is identical to a human (zero-width char)."""
    if not text:
        return text
    first = text.lstrip()
    head = text[: len(text) - len(first)]
    m = _CMD_PREFIX_RE.match(first)
    if m:
        # "!copy..." -> "!<zwsp>copy..."  /  "/cmd..." -> "/<zwsp>cmd..."
        return head + first[0] + _ZERO_W + first[1:]
    return text


def _effective_lock(state, chat_id) -> dict:
    """Effective lock for a chat = global (g-prefixed) OR per-chat locks."""
    g = state.global_locked_features
    c = state.locked_features.get(chat_id, {})
    return {k: bool(g.get(k, False) or c.get(k, False)) for k in LOCK_KEYS}


def _lock_should_delete(lf: dict, event, protect_commands: bool = True) -> bool:
    """Lock-enforcer decision. Own commands (!/...) are never deleted
    (protect_commands=True); incoming messages from others are filtered by
    the same features so the lock hits EVERYONE in the chat."""
    if protect_commands and getattr(event, "text", None) and event.text.lstrip().startswith(("!", "/", ".")):
        return False
    if lf["all"]:
        return True
    if lf["links"] and (event.text and ("t.me/" in event.text or "http" in event.text)):
        return True
    from telethon.tl.types import (DocumentAttributeAnimated,
                                   DocumentAttributeAudio,
                                   DocumentAttributeFilename,
                                   DocumentAttributeSticker,
                                   MessageMediaDocument,
                                   MessageMediaPhoto)
    if isinstance(event.media, MessageMediaPhoto):
        if lf["photos"] or lf["allmedia"]:
            return True
    if isinstance(event.media, MessageMediaDocument):
        is_sticker = is_gif = is_audio = False
        fname = ""
        for attr in event.media.document.attributes:
            if isinstance(attr, DocumentAttributeSticker):
                is_sticker = True
            elif isinstance(attr, DocumentAttributeAnimated):
                is_gif = True
            elif isinstance(attr, DocumentAttributeAudio):
                is_audio = True
            elif isinstance(attr, DocumentAttributeFilename):
                fname = attr.file_name or ""
        if lf["stickers"] and is_sticker:
            return True
        if lf["gifs"] and is_gif:
            return True
        if lf["audio"] and is_audio:
            return True
        if lf["files"] and (fname or (not is_sticker and not is_gif)):
            return True
        if lf["allmedia"] and (is_sticker or is_gif or is_audio or fname):
            return True
    if lf["videos"] and event.video:
        return True
    if lf["forwards"] and event.fwd_from:
        return True
    return False


async def _set_target(event, store: set, msg: str, inst=None):
    uid = await get_target_uid_mention(event)
    if not uid:
        await event.respond(f"❌ {msg} Reply to a user or mention them.")
        return False
    store.add(uid)
    if inst is not None:
        try:
            inst.state.save()
        except Exception:
            pass
    return True


async def cmd_reply(inst, event):
    if not await _set_target(event, inst.state.reply_users, "Reply to a message with `!reply`", inst):
        return
    reply = await event.get_reply_message()
    uid = getattr(reply, "sender_id", None) if reply else None
    await event.respond(f"🔥 REPLY ON for `{uid}`")


async def cmd_sreply(inst, event):
    inst.state.reply_users.clear()
    inst.state.save()
    await event.respond("🛑 REPLY OFF")


async def cmd_rr(inst, event):
    if not event.is_reply:
        await event.respond("❌ Reply to a message with `!rr`")
        return
    uid = (await event.get_reply_message()).sender_id
    inst.state.rr_users.add(uid)
    inst.state.RR_ACTIVE[event.chat_id] = uid
    inst.state.save()
    await event.respond(f"⚡ RR ON for `{uid}` + 🤣")


async def cmd_srr(inst, event):
    inst.state.rr_users.clear()
    inst.state.RR_ACTIVE.pop(event.chat_id, None)
    inst.state.save()
    await event.respond("🛑 RR OFF")


async def cmd_flag(inst, event):
    if not event.is_reply:
        await event.respond("❌ Reply to a message with `!flag`")
        return
    uid = (await event.get_reply_message()).sender_id
    inst.state.flag_users.add(uid)
    inst.state.save()
    await event.respond(f"🚩 FLAG ON for `{uid}`")


async def cmd_sflag(inst, event):
    inst.state.flag_users.clear()
    inst.state.save()
    await event.respond("🛑 FLAG OFF")


async def cmd_hrr(inst, event):
    if not event.is_reply:
        await event.respond("❌ Reply to a message with `!hrr`")
        return
    uid = (await event.get_reply_message()).sender_id
    inst.state.hrr_users.add(uid)
    inst.state.save()
    await event.respond(f"💜 HEART REPLY ON for `{uid}`")


async def cmd_shrr(inst, event):
    inst.state.hrr_users.clear()
    inst.state.save()
    await event.respond("🛑 HEART REPLY OFF")


async def cmd_replygod(inst, event):
    if not event.is_reply:
        await event.respond("❌ Reply to a message with `!replygod`")
        return
    uid = (await event.get_reply_message()).sender_id
    inst.state.replygod_users.add(uid)
    inst.state.save()
    await event.respond(f"💥 REPLYGOD ON for `{uid}`")


async def cmd_sgod(inst, event):
    inst.state.replygod_users.clear()
    inst.state.save()
    await event.respond("🛑 REPLYGOD OFF")


async def cmd_replykeng(inst, event):
    parts = event.text.strip().split()
    if len(parts) < 3 or not event.is_reply:
        await event.respond("❌ Usage: `!replykeng <text> <count>` (reply to target)")
        return
    try:
        count = int(parts[-1])
    except ValueError:
        await event.respond("❌ Count must be a number")
        return
    text = " ".join(parts[1:-1])
    if not text:
        await event.respond("❌ Text cannot be empty")
        return
    reply = await event.get_reply_message()
    if reply is None or reply.sender_id is None:
        await event.respond("❌ Could not target the replied message's sender.")
        return
    uid = reply.sender_id
    inst.state.replykeng_users[uid] = {"text": text, "count": count}
    inst.state.save()
    await event.respond(f"☄️ REPLY KENG on `{uid}` ({count} times)")


async def cmd_skeng(inst, event):
    if not event.is_reply:
        await event.respond("❌ Reply to the user to stop")
        return
    uid = (await event.get_reply_message()).sender_id
    if uid in inst.state.replykeng_users:
        del inst.state.replykeng_users[uid]
        inst.state.save()
        await event.respond(f"🛑 Stopped KENG reply for `{uid}`")
    else:
        await event.respond("❌ No active KENG reply for this user")


async def cmd_stopreplykeng_all(inst, event):
    inst.state.replykeng_users.clear()
    inst.state.save()
    await event.respond("🛑 All REPLY KENG stopped.")


# ---------- media reply pool: !addmreply / !mreply / !smreply ----------
async def cmd_addmreply(inst, event):
    """!addmreply <name> — reply to a photo/sticker/video/gif to save it to *name* pool."""
    args = event.text.strip().split(None, 1)
    if len(args) < 2 or not event.is_reply:
        await event.respond("Usage: reply to media → `!addmreply <name>`")
        return
    name = args[1].strip().lower()
    if not name:
        await event.respond("❌ Give the pool a name.")
        return
    reply = await event.get_reply_message()
    if not getattr(reply, "media", None):
        await event.respond("❌ Reply to a photo/sticker/video/gif/file.")
        return
    ext = ""
    if getattr(reply, "video", None):
        ext = ".mp4"
    elif getattr(reply, "sticker", None):
        ext = ".webp"
    else:
        ext = ".jpg"
    pool_dir = inst.temp_dir / "mreply_pools"
    try:
        pool_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pool_dir = inst.temp_dir
    path = pool_dir / f"{name}_{len(inst.state.media_pool.get(name, []))}{ext}"
    try:
        downloaded = await inst.client.download_media(reply, file=str(path))
    except Exception as e:
        await event.respond(f"❌ Download failed: {str(e)[:80]}")
        return
    if not downloaded:
        await event.respond("❌ Download returned empty.")
        return
    inst.state.media_pool.setdefault(name, []).append(str(downloaded))
    inst.state.save()
    await event.respond(
        f"📸 `{name}` pool +1 item (total **{len(inst.state.media_pool[name])}**).")


async def cmd_mreply(inst, event):
    """!mreply <name> — target or watch mode for auto-media replies.

    Modes:
      !mreply <name>                    — WATCH mode: reply to every msg with random media from *name*
      !mreply <name> <reply | @mention> — TARGET mode: reply only to that user with *name* pool
      !mreply                           — STATUS: list pools + active watches
    """
    args = event.text.strip().split(None, 1)
    name = (args[1].strip().lower() if len(args) > 1 else "")
    if not name:
        pools = inst.state.media_pool
        watch = inst.state.media_watch
        targets = inst.state.mreply_users
        if not pools:
            await event.respond("📸 No media pools yet — `!addmreply <name>` (reply to media)")
            return
        text = "📸 **MEDIA REPLY POOLS**\n"
        text += "\n".join(f"`{n}` — {len(v)} items" for n, v in pools.items())
        if watch:
            text += "\n\n**Watch (chat-wide):**\n" + "\n".join(
                f"  chat `{k}` → `{v}`" for k, v in watch.items())
        if targets:
            text += "\n\n**Targets:**\n" + "\n".join(
                f"  user `{u}` → `{inst.state.mreply_pool.get(u, '?')}`"
                for u in list(targets)[:10])
        await event.respond(text)
        return
    if name not in inst.state.media_pool:
        await event.respond(f"❌ No pool named `{name}` — `!addmreply` first.")
        return
    uid = await get_target_uid_mention(event)
    if uid:
        inst.state.mreply_users.add(uid)
        inst.state.mreply_pool[uid] = name
        inst.state.save()
        await event.respond(f"📸 MEDIA REPLY target `{uid}` → pool `{name}`")
        return
    inst.state.media_watch[event.chat_id] = name
    inst.state.save()
    await event.respond(f"📸 MEDIA REPLY WATCH ON for `{name}` in this chat — `!smreply` to stop.")


async def cmd_smreply(inst, event):
    """!smreply [reply/@user] — clear target / watch for this chat."""
    uid = await get_target_uid_mention(event)
    if uid and uid in inst.state.mreply_users:
        inst.state.mreply_users.discard(uid)
        inst.state.mreply_pool.pop(uid, None)
        inst.state.save()
        await event.respond(f"📸 Media reply stopped for target `{uid}`.")
        return
    if event.chat_id in inst.state.media_watch:
        inst.state.media_watch.pop(event.chat_id, None)
        inst.state.save()
        await event.respond("📸 Media reply WATCH OFF.")
        return
    await event.respond("ℹ️ No media reply active here. Use `!mreply <name>` to set.")


# ---------- swipe (merged: chat-mode + hotlead target-mode) ----------
async def cmd_swipe(inst, event):
    args = event.text.strip().split(None, 1)
    if len(args) < 2:
        # hotlead mode: reply/mention target
        uid = await get_target_uid_mention(event)
        if not uid:
            await event.respond(f"{h()} {font('Usage: !swipe <text>')} or reply to a target to swipe them")
            return
        inst.state.swipe_targets.add(uid)
        inst.state.save()
        await event.respond(f"{h()} {font('Swipe Mode ON for this target.')}")
        return
    chat_id = event.chat_id
    if chat_id in getattr(inst.state, "stopped_chats", set()):
        return
    inst.state.swipe_active[chat_id] = args[1]
    inst.state.save()
    await event.respond(f"🔍 SWIPE ON: {args[1]}")


async def cmd_stopswipe(inst, event):
    uid = await get_target_uid_mention(event)
    if event.chat_id in inst.state.swipe_active:
        del inst.state.swipe_active[event.chat_id]
        inst.state.save()
        await event.respond("✅ SWIPE OFF")
        return
    if uid:
        inst.state.swipe_targets.discard(uid)
        inst.state.save()
        await event.respond(f"{h()} {font('Swipe Mode stopped.')}")
        return
    await event.respond(f"{h()} {font('Reply to a user or mention them.')}")


# ---------- replysupreme (merged: target set + one-shot reply) ----------
async def cmd_replysupreme(inst, event):
    uid = await get_target_uid_mention(event)
    if uid:
        inst.state.replysupreme_targets.add(uid)
        inst.state.save()
    if event.is_reply:
        reply = await event.get_reply_message()
        await event.reply(random.choice(REPLY_SUPREME_TEXTS))
    if uid:
        await event.respond(f"{h()} {font('replysupreme enabled.')}")


async def cmd_stopreplysupreme(inst, event):
    uid = await get_target_uid_mention(event)
    if not uid:
        await event.respond(f"{h()} {font('Reply to a user or mention them.')}")
        return
    inst.state.replysupreme_targets.discard(uid)
    inst.state.save()
    await event.respond(f"{h()} {font('replysupreme disabled.')}")


# ---------- watch ----------
async def cmd_watchon(inst, event):
    if not event.is_reply:
        await event.respond("❌ Reply to a message to watch.")
        return
    user = await (await event.get_reply_message()).get_sender()
    inst.state.watch_target = user.id
    inst.state.save()
    await event.respond(f"👁️ Watch mode ON for user {user.id}")


async def cmd_watchoff(inst, event):
    inst.state.watch_target = None
    inst.state.save()
    await event.respond("🚫 Watch mode OFF")


# ---------- lock / unlock ----------
async def cmd_lock(inst, event, on: bool, scope: str = "chat"):
    parts = event.text.strip().split(None, 1)
    prefix = "!g" if scope == "global" else "!"
    cmdname = "lock" if on else "unlock"
    if len(parts) < 2:
        await event.respond(f"❌ Usage: `{prefix}{cmdname} <feature|all>`")
        return
    feature = parts[1].lower().strip()
    if feature in LOCK_KEYS:
        if scope == "global":
            inst.state.global_locked_features[feature] = on
        else:
            inst.state.locked_features.setdefault(event.chat_id, {})[feature] = on
        extra = " (ALL chats)" if scope == "global" else ""
        await event.respond(f"{'🔒 Locked' if on else '🔓 Unlocked'}: {feature}{extra}")
    elif feature == "all":
        if scope == "global":
            for k in LOCK_KEYS:
                inst.state.global_locked_features[k] = on
        else:
            inst.state.locked_features.setdefault(event.chat_id, {})
            for k in LOCK_KEYS:
                inst.state.locked_features[event.chat_id][k] = on
        extra = " (ALL chats)" if scope == "global" else ""
        await event.respond(
            f"{'🔒' if on else '🔓'} All features {'locked' if on else 'unlocked'}{extra}.")
    else:
        await event.respond("❌ Invalid lock target.")


async def cmd_mimic(inst, event):
    """!mimic  -> toggle echo-back in the current chat.
    DM:         on = echo every incoming message/sticker in that DM.
    Group:      !mimic (reply/@tag a user) = echo that user's messages/stickers
                back; toggling off if the same user is already mimicked.
    Re-send !mimic (or !stopmimic) to turn it off."""
    chat_id = event.chat_id
    if event.is_private:
        state = inst.state
        was = state.mimic_dm.get(chat_id, False)
        state.mimic_dm[chat_id] = not was
        state.save()
        await event.respond("🔁 `!mimic` " + ("ON" if not was else "OFF")
                            + " in this DM (echoing everything).")
        return

    uid = await get_target_uid_mention(event)
    state = inst.state
    if uid is None:
        if state.mimic.get(chat_id):
            del state.mimic[chat_id]
            state.save()
            await event.respond("🔁 `!mimic` OFF in this chat.")
        else:
            await event.respond(
                "❗ Reply to the message of the user you want to mimic "
                "with `!mimic`, or use @tag.")
        return

    if state.mimic.get(chat_id) == uid:
        del state.mimic[chat_id]
        state.save()
        await event.respond("🔁 `!mimic` OFF (target removed).")
    else:
        state.mimic[chat_id] = uid
        state.save()
        await event.respond("🔁 `!mimic` ON — this user's text, stickers, "
                            "photos, videos and gifs will be repeated.")


async def cmd_stopmimic(inst, event):
    """!stopmimic -> turn mimic OFF in the current chat (DM or group)."""
    chat_id = event.chat_id
    state = inst.state
    changed = False
    if state.mimic_dm.get(chat_id):
        del state.mimic_dm[chat_id]
        changed = True
    if state.mimic.get(chat_id):
        del state.mimic[chat_id]
        changed = True
    if changed:
        state.save()
        await event.respond("🔁 `!mimic` OFF.")
    else:
        await event.respond("ℹ️ `!mimic` is not ON in this chat.")



async def _mimic_echo(inst, event, defence=False):
    """Echo the incoming message back with the SAME content.
    Text / emoji -> reply same text. Sticker -> resend the SAME sticker.
    Photo / video / gif / file -> re-send through its stored Telegram file-id
    (zero disk storage, instant re-send) with the caption echoed mirror-safe.
    Reply targets the message that triggered the handler when possible.

    defence=True  -> the mirrored line was defamatory against a safe word,
                     so reply with a random roast instead of echoing it.
    Command-looking echoes are made inert (.copy/!cmd...) so the userbot
    replies (mimic) but never EXECUTES the command as its own."""
    try:
        sticker = event.sticker
        if sticker is not None:
            await inst.client.send_file(
                event.chat_id, sticker, reply_to=event.id, silent=True)
            return
        if defence:
            await event.reply(random.choice(SAFE_ROASTS))
            return
        text = event.raw_text
        if getattr(event, "media", None) is not None:
            # photo / video / gif / voice / files: re-send the SAME media by
            # its file-id — no download, no re-upload from disk (instant).
            await inst.client.send_file(
                event.chat_id, event.media,
                caption=_mimic_safe(text) if text else None,
                reply_to=event.id, silent=True)
            return
        if text:
            sent = await event.reply(_mimic_safe(text))
            if sent is not None and getattr(sent, "id", None) is not None:
                ids = getattr(inst, "_mimic_echo_ids", None)
                if ids is None:
                    ids = set()
                    inst._mimic_echo_ids = ids
                ids.add(sent.id)
    except Exception as e:
        logger.debug("mimic echo err %s", e)


def _mimic_active(inst, event, sender) -> bool:
    """STRICT mimic scope: mimic fires ONLY in the exact chat where it was
    enabled, and — in group mode — ONLY on the exact target user.

    DM mode    -> mimic_dm[chat_id]  (that private chat only)
    Group mode -> mimic[chat_id] == sender  (that chat + that user only)
    Everything else is ignored: other users, other chats, never fire."""
    if event.is_private:
        return bool(inst.state.mimic_dm.get(event.chat_id))
    return inst.state.mimic.get(event.chat_id) == sender


async def _reply_loop(inst, event):
    """Incoming auto-replies: media pool + reply-sets + swipe + replysupreme
    + RR + watch + safe-word defence."""
    if event.out:
        return
    sender = event.sender_id
    if not sender:
        return
    chat_id = event.chat_id

    # -- media pool: auto-send random media (watch or target mode) --
    try:
        pool_name = inst.state.media_watch.get(chat_id)
        if sender in inst.state.mreply_users:
            pool_name = inst.state.mreply_pool.get(sender, pool_name)
        if pool_name:
            pool = inst.state.media_pool.get(pool_name)
            if pool:
                import time as _time_mod
                now = _time_mod.monotonic()
                last = inst.state.last_reply_ts.get(chat_id, 0.0)
                if now - last >= MEDIA_REPLY_DELAY:
                    media = random.choice(pool)
                    try:
                        await inst.client.send_file(chat_id, media,
                                                    reply_to=event.id, silent=True)
                        inst.state.last_reply_ts[chat_id] = now
                    except Exception:
                        pass
    except Exception as e:
        logger.debug("media reply err %s", e)

    # -- safe-word defence: STRICT — fires only when mimic is ON for this
    #    exact chat & sender (never for anyone else), AND the message is a
    #    protected safe word + an insult.  Mimic off => no defence.  -------
    if is_safe_line(event.raw_text or ""):
        if _mimic_active(inst, event, sender) and \
                _is_defamatory(event.raw_text or ""):
            await _mimic_echo(inst, event, defence=True)
            return

    try:
        if sender in inst.state.reply_users:
            await event.reply(random.choice(reply_list))
        elif sender in inst.state.replygod_users:
            await event.reply(random.choice(reply_texts))
        elif sender in inst.state.rr_users:
            await event.reply(random.choice(fun_texts))
        elif sender in inst.state.flag_users:
            await event.reply(random.choice(flag_texts))
        elif sender in inst.state.hrr_users:
            await event.reply(random.choice(heart_replies))
        elif sender in inst.state.replykeng_users:
            data = inst.state.replykeng_users[sender]
            if data["count"] > 0:
                await event.reply(data["text"])
                data["count"] -= 1
                if data["count"] == 0:
                    del inst.state.replykeng_users[sender]
                inst.state.save()   # persist count so a restart doesn't reset it
    except Exception as e:
        logger.debug("reply loop err %s", e)

    try:
        # !mimic: echo back the SAME content (text/emoji) or the SAME sticker.
        #   STRICT scope: only the exact chat where mimic was enabled, and in
        #   group mode only the exact target user (see _mimic_active).
        if _mimic_active(inst, event, sender):
            await _mimic_echo(inst, event)
    except Exception as e:
        logger.debug("mimic err %s", e)

    try:
        if chat_id in inst.state.RR_ACTIVE and sender == inst.state.RR_ACTIVE[chat_id]:
            from telethon.tl.functions.messages import SendReactionRequest
            from telethon.tl.types import ReactionEmoji
            await inst.client(SendReactionRequest(
                peer=chat_id, msg_id=event.id,
                reaction=[ReactionEmoji(emoticon="🤣")]))
    except Exception:
        pass

    try:
        if sender in inst.state.swipe_targets:
            fname = (await event.get_sender()).first_name or "User"
            mention = f"[{fname}](tg://user?id={sender})"
            await event.reply(f"{mention} {random.choice(SWIPE_TEXTS)}")
    except Exception:
        pass

    try:
        swipe_text = inst.state.swipe_active.get(chat_id)
        if swipe_text:
            await event.reply(swipe_text)
    except Exception:
        pass

    try:
        if sender in inst.state.replysupreme_targets:
            await event.reply(random.choice(REPLY_SUPREME_TEXTS))
    except Exception:
        pass

    try:
        if inst.state.watch_target and sender == inst.state.watch_target:
            await event.reply("🔥 Watch mode triggered!")
    except Exception:
        pass


async def register(inst):
    client = inst.client

    async def _cmd(pattern, func):
        @client.on(events.NewMessage(outgoing=True, pattern=pattern))
        async def _h(event):
            if not is_owner_event(event, inst.owner_id):
                return
            await run_owner_cmd(inst, event, func)

    for name, func in [
        ("reply", cmd_reply), ("sreply", cmd_sreply), ("stopreply", cmd_sreply),
        ("rr", cmd_rr), ("srr", cmd_srr), ("stoprr", cmd_srr),
        ("flag", cmd_flag), ("sflag", cmd_sflag), ("stopflag", cmd_sflag),
        ("hrr", cmd_hrr), ("shrr", cmd_shrr), ("stophrr", cmd_shrr),
        ("replygod", cmd_replygod), ("sgod", cmd_sgod), ("stopreplygod", cmd_sgod),
        ("replykeng", cmd_replykeng), ("skeng", cmd_skeng),
        ("stopreplykeng", cmd_stopreplykeng_all),
        ("addmreply", cmd_addmreply), ("mreply", cmd_mreply), ("smreply", cmd_smreply),
        ("swipe", cmd_swipe), ("stopswipe", cmd_stopswipe),
        ("replysupreme", cmd_replysupreme), ("stopreplysupreme", cmd_stopreplysupreme),
        ("watchon", cmd_watchon), ("watchoff", cmd_watchoff),
        ("stopwatch", cmd_watchoff),  # alias
        ("mimic", cmd_mimic), ("stopmimic", cmd_stopmimic),
    ]:
        await _cmd(pat(name), func)

    await _cmd(pat("lock"), lambda i, e: cmd_lock(i, e, True, "chat"))
    await _cmd(pat("unlock"), lambda i, e: cmd_lock(i, e, False, "chat"))
    await _cmd(pat("glock"), lambda i, e: cmd_lock(i, e, True, "global"))
    await _cmd(pat("gunlock"), lambda i, e: cmd_lock(i, e, False, "global"))

    @client.on(events.NewMessage())
    async def _reply_handler(event):
        await _reply_loop(inst, event)

    @client.on(events.NewMessage(outgoing=True))
    async def _lock_enforcer(event):
        """hotlead embedded: delete own outgoing content when locked.
        Commands (!/... and /...) are never deleted — they must always work,
        even while every other feature is locked."""
        try:
            if _lock_should_delete(_effective_lock(inst.state, event.chat_id),
                                   event):
                await event.delete()
        except Exception:
            pass

    @client.on(events.NewMessage())
    async def _lock_incoming(event):
        """Lock applies to EVERYONE: delete others' messages too (same
        features). Own commands stay safe via the outgoing enforcer."""
        if event.out:
            return
        try:
            if _lock_should_delete(_effective_lock(inst.state, event.chat_id),
                                   event, protect_commands=False):
                await event.delete()
        except Exception:
            pass

    @client.on(events.MessageEdited())
    async def _edit_enforcer(event):
        """Delete edited messages from OTHERS when edit locks are on.
        The owner's own edits are never touched (outgoing)."""
        if event.out:
            return
        lf = _effective_lock(inst.state, event.chat_id)
        try:
            if lf["edittext"] and not event.media:
                await event.delete()
            elif lf["editmedia"] and event.media:
                await event.delete()
        except Exception:
            pass
