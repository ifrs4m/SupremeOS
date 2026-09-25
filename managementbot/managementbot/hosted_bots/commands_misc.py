"""Misc commands for hosted bots: moderation, delete, react, gc, god, AI.

All state is keyed by (owner_id, chat_id) so tenants never cross.
"""
import asyncio
import logging
import os
import random
import io
import textwrap
from datetime import datetime

import telegram
from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ChatType
from telegram.ext import ContextTypes

# Main inline buttons are blue (primary) by default; explicit styles win.
_IKB_ORIG = InlineKeyboardButton


def _ikb_primary(*args, **kwargs):
    kwargs.setdefault("style", "primary")
    return _IKB_ORIG(*args, **kwargs)


InlineKeyboardButton = _ikb_primary

from config import config
from hosted_bots import core, loops
from hosted_bots.command_helpers import parse_delay_suffix
from hosted_bots.commands_nc import guard_operator
from hosted_bots.patterns import SLIDE2_MESSAGES, BOT_SELF_REACT_EMOJIS
from modules.brand_defence import is_defamatory, is_safe_line, random_roast

logger = logging.getLogger("supreme.hosted.misc")

# tenant-scoped registries: {owner_id: {chat_id: ...}}
BLOCKNC = {}          # chat -> protected name
AUTODEL = {}          # chat -> {user_id: True}
WARNINGS = {}         # chat -> {user_id: count}
WARN_LIMIT = {}       # chat -> limit
REACT_ALL = {}        # chat -> True
REACT_USER = {}       # chat -> {user_id: msg_count}
AUTOREPLY = {}        # chat -> {user_id: True}
AUTOREPLY_IDX = {}    # chat -> {user_id: idx}
GOD_MODE = {}         # owner -> {bot_id: task}


def _sticker_webp(text: str):
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.load_default()
    lines = textwrap.wrap((text or "").strip(), width=42)[:16] or [" "]
    padding_x, padding_y = 28, 24
    line_gap = 8
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    widths = [probe.textbbox((0, 0), line, font=font)[2] for line in lines]
    line_height = max(probe.textbbox((0, 0), line, font=font)[3]
                      for line in lines)
    width = min(512, max(96, max(widths) + padding_x * 2))
    height = min(512, max(64, len(lines) * line_height
                           + max(0, len(lines) - 1) * line_gap
                           + padding_y * 2))
    canvas = Image.new("RGBA", (width, height), (24, 24, 32, 0))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((0, 0, width - 1, height - 1), radius=18,
                           fill=(38, 38, 50, 255))
    total = len(lines) * line_height + max(0, len(lines) - 1) * line_gap
    y = (height - total) // 2
    for line in lines:
        box = draw.textbbox((0, 0), line, font=font)
        draw.text(((width - box[2] + box[0]) // 2, y), line,
                  fill="white", font=font)
        y += line_height + line_gap
    out = io.BytesIO()
    out.name = "supreme.webp"
    canvas.save(out, "WEBP", lossless=True, method=6)
    out.seek(0)
    return out


def _photo_webp(source):
    from PIL import Image
    image = Image.open(source).convert("RGBA")
    image.thumbnail((512, 512))
    out = io.BytesIO()
    out.name = "supreme.webp"
    image.save(out, "WEBP", lossless=True, method=6)
    out.seek(0)
    return out


async def translate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    reply = update.message.reply_to_message
    if reply is None or not (reply.text or "").strip():
        return await update.message.reply_text(
            "❌ Reply to a text message.\nUsage: /tr english | /tr hinglish | /tr hindi")
    lang = " ".join(context.args).strip() or "english"
    from hosted_bots import ai as ai_mod
    result = await ai_mod.gemini_ask([{
        "role": "user",
        "parts": [{"text": (
            f"Translate the text below naturally into {lang}. Preserve "
            "meaning, tone and formatting. Output only the translation.\n\n"
            f"{reply.text[:6000]}")}],
    }])
    await update.message.reply_text(f"🌐 {result}")


async def sticker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    reply = update.message.reply_to_message
    if reply is None or (not (reply.text or "").strip() and not reply.photo):
        return await update.message.reply_text(
            "❌ Reply to a text or photo message to create an instant sticker.")
    try:
        if reply.photo:
            photo = await context.bot.get_file(reply.photo[-1].file_id)
            raw = io.BytesIO()
            await photo.download_to_memory(raw)
            raw.seek(0)
            sticker_file = await asyncio.to_thread(_photo_webp, raw)
        else:
            sticker_file = await asyncio.to_thread(
                _sticker_webp, reply.text[:500])
        await update.message.reply_sticker(sticker=sticker_file)
    except Exception as exc:
        logger.debug("sticker render failed: %s", exc)
        await update.message.reply_text("❌ Sticker conversion failed.")


async def open_commands(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    context.bot_data["hosted_commands_open"] = True
    await update.message.reply_text(
        "✅ Hosted bot commands are now enabled in this bot.")


async def close_commands(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    context.bot_data["hosted_commands_open"] = False
    await update.message.reply_text(
        "🛑 Hosted bot commands are now disabled. Use /open to enable them.")


def _scope(owner, chat_id):
    return f"{owner}:{chat_id}"


def is_group(update) -> bool:
    return update.effective_chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)


def _target_user(update, context):
    if update.message.reply_to_message and update.message.reply_to_message.from_user:
        u = update.message.reply_to_message.from_user
        return u.id, u.first_name or str(u.id)
    if context.args:
        try:
            return int(context.args[0]), str(context.args[0])
        except ValueError:
            return None, None
    return None, None


# ---------------------------------------------------------------------- #
# REPORT — reply to a message to report the sender via the userbot
# accounts (native MTProto). Bot-API @SpamBot forwarding alone does NOT
# create a real report, so we drive the connected userbots instead.
# ---------------------------------------------------------------------- #
SPAMBOT = "@SpamBot"


async def _userbot_report_target(uid: int) -> int:
    """File a native MTProto peer report on every connected userbot."""
    ok = 0
    try:
        from telethon.errors import FloodWaitError
        from telethon.tl.functions.account import ReportPeerRequest
        from telethon.tl.types import InputReportReasonSpam, InputPeerUser
        from userbot_manager import INSTANCES
    except Exception:
        return 0
    for inst in list(INSTANCES.values()):
        if getattr(inst, "status", "") != "online":
            continue
        client = getattr(inst, "client", None)
        if client is None:
            continue
        try:
            if not client.is_connected():
                continue
            ent = await client.get_entity(int(uid))
            if ent is None:
                continue
            inp = InputPeerUser(ent.id, ent.access_hash) \
                if getattr(ent, "access_hash", None) else ent
            await client(ReportPeerRequest(
                peer=inp, reason=InputReportReasonSpam(), message=""))
            ok += 1
        except FloodWaitError:
            continue
        except Exception as e:
            logger.debug("userbot report %s: %s", uid,
                         getattr(e, "message", e))
        await asyncio.sleep(0.1)
    return ok


async def rep(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    reply = update.message.reply_to_message
    if reply is None or getattr(reply, "from_user", None) is None:
        return await update.message.reply_text(
            "ᴜꜱᴀɢᴇ: ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴍᴇꜱꜱᴀɢᴇ ᴡɪᴛʜ /rep")
    uid = reply.from_user.id
    # Weak Bot-API attempt (best-effort, often ignored):
    bot_ok = 0
    try:
        await context.bot.forward_message(
            chat_id=SPAMBOT, from_chat_id=update.effective_chat.id,
            message_id=reply.message_id)
        bot_ok = 1
    except Exception:
        pass
    # Real report via the userbot accounts:
    u_ok = await _userbot_report_target(uid)
    await update.message.reply_text(
        f"🛡 ʀᴇᴘᴏʀᴛ → ᴜꜱᴇʀ #{uid}\n"
        f"👤 ᴜꜱᴇʀʙᴏᴛꜱ: {u_ok}\n"
        f"🤖 ʙᴏᴛ ꜰᴏʀᴡᴀʀᴅ: {bot_ok}")


# ---------------------------------------------------------------------- #
# DELETE HISTORY / DELUSER / DELALL
# ---------------------------------------------------------------------- #
async def deleteallhistory(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not is_group(update):
        return await update.message.reply_text("ɢʀᴏᴜᴘꜱ ᴏɴʟʏ!")
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    start_msg_id = update.message.message_id
    core.cancel_tasks(owner, "delete", chat_id)
    bots = core.tenant_bots(owner)
    tasks = [asyncio.create_task(
        loops.delete_history_loop(b, chat_id,
                                  start_msg_id - (i * 100)))
        for i, b in enumerate(bots)]
    core.start_tasks(owner, "delete", chat_id, tasks)
    core.save_active(owner)
    await update.message.reply_text(
        "🗑️ ᴅᴇʟᴇᴛᴇ ᴀʟʟ ʜɪꜱᴛᴏʀʏ ʟᴏᴏᴘ ꜱᴛᴀʀᴛᴇᴅ! "
        "ʙᴏᴛ ᴍᴜꜱᴛ ʙᴇ ᴀᴅᴍɪɴ ᴡɪᴛʜ ᴅᴇʟᴇᴛᴇ ᴍᴇꜱꜱᴀɢᴇꜱ ᴘᴇʀᴍɪꜱꜱɪᴏɴ.")


async def stopdeleteallhistory(update: Update,
                               context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    core.cancel_tasks(owner, "delete", update.effective_chat.id)
    core.save_active(owner)
    await update.message.reply_text("🛑 ᴅᴇʟᴇᴛᴇ ᴀʟʟ ʜɪꜱᴛᴏʀʏ ꜱᴛᴏᴘᴘᴇᴅ!")


async def deluser(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not is_group(update):
        return await update.message.reply_text("ɢʀᴏᴜᴘꜱ ᴏɴʟʏ!")
    user_id, user_name = _target_user(update, context)
    if not user_id:
        return await update.message.reply_text(
            "ᴜꜱᴀɢᴇ: /deluser (ʀᴇᴘʟʏ) ᴏʀ /deluser <ᴜꜱᴇʀ_ɪᴅ>")
    owner = core.owner_for_context(context)
    if core.protected_target(owner, user_id):
        return await update.message.reply_text("⛔ ᴘʀᴏᴛᴇᴄᴛᴇᴅ ᴛᴀʀɢᴇᴛ")
    chat_id = update.effective_chat.id
    start_msg_id = update.message.message_id
    core.cancel_tasks(owner, "delete", chat_id)
    bots = core.tenant_bots(owner)
    tasks = [asyncio.create_task(
        loops.delete_history_loop(b, chat_id,
                                  start_msg_id - (i * 100)))
        for i, b in enumerate(bots)]
    core.start_tasks(owner, "delete", chat_id, tasks)
    AUTODEL.setdefault(owner, {}).setdefault(chat_id, {})[user_id] = True
    await update.message.reply_text(
        f"🎯 ᴅᴇʟ ᴜꜱᴇʀ ꜱᴛᴀʀᴛᴇᴅ ᴏɴ {user_name}!\n"
        "🗑️ ʟᴏᴏᴘɪɴɢ ᴛʜʀᴏᴜɢʜ ᴀʟʟ ᴘᴀꜱᴛ ᴍᴇꜱꜱᴀɢᴇꜱ!\n"
        "⚡ ᴀʟꜱᴏ ᴀᴜᴛᴏ-ᴅᴇʟᴇᴛɪɴɢ ᴇᴠᴇʀʏ ɴᴇᴡ ᴍᴇꜱꜱᴀɢᴇ!")


async def stopdeluser(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    core.cancel_tasks(owner, "delete", chat_id)
    user_id, _ = _target_user(update, context)
    if user_id:
        AUTODEL.get(owner, {}).get(chat_id, {}).pop(user_id, None)
    await update.message.reply_text("🛑 ᴅᴇʟ ᴜꜱᴇʀ ꜱᴛᴏᴘᴘᴇᴅ!")


async def delall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not is_group(update):
        return await update.message.reply_text("ɢʀᴏᴜᴘꜱ ᴏɴʟʏ!")
    if not context.args:
        return await update.message.reply_text("ᴜꜱᴀɢᴇ: /delall <ᴛᴀʀɢᴇᴛ ɴᴀᴍᴇ>")
    text = " ".join(context.args)
    text, delay = parse_delay_suffix(text)
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    
    # Check if delete or nc is already running
    if core.is_feature_active(owner, "delete", chat_id):
        return await update.message.reply_text(
            "⚠️ DELETE ᴀʟʀᴇᴀᴅʏ ʀᴜɴɴɪɴɢ!\n"
            "🛑 ᴜsᴇ /stopdelall ꜰɪʀsᴛ, ᴛʜᴇɴ ʀᴇᴛʀʏ."
        )
    if core.is_feature_active(owner, "nc", chat_id):
        return await update.message.reply_text(
            "⚠️ NC ᴀʟʀᴇᴀᴅʏ ʀᴜɴɴɪɴɢ!\n"
            "🛑 ᴜsᴇ /stopdelall ꜰɪʀsᴛ, ᴛʜᴇɴ ʀᴇᴛʀʏ."
        )
    
    start_msg_id = update.message.message_id
    core.cancel_tasks(owner, "delete", chat_id)
    core.cancel_tasks(owner, "nc", chat_id)
    bots = core.tenant_bots(owner)
    tasks = [asyncio.create_task(
        loops.delete_history_loop(b, chat_id,
                                  start_msg_id - (i * 100)))
        for i, b in enumerate(bots)]
    core.start_tasks(owner, "delete", chat_id, tasks)
    core.start_multi(owner, "nc", chat_id, loops.namenc_loop, text,
                     delay or 0.0)
    core.save_active(owner)
    await update.message.reply_text(
        f"🔥 ᴅᴇʟᴀʟʟ ꜱᴛᴀʀᴛᴇᴅ!\n"
        "🗑️ ᴅᴇʟᴇᴛᴇ ʟᴏᴏᴘ + ⚡ ɴᴄ ʟᴏᴏᴘ ʀᴜɴɴɪɴɢ!\n"
        f"🎯 ᴛᴀʀɢᴇᴛ: {text}")


async def stopdelall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    core.cancel_tasks(owner, "delete", chat_id)
    core.cancel_tasks(owner, "nc", chat_id)
    core.save_active(owner)
    await update.message.reply_text("🛑 ᴅᴇʟᴀʟʟ ꜱᴛᴏᴘᴘᴇᴅ!")


# ---------------------------------------------------------------------- #
# BLOCKNC (name-lock the group; anyone changing title gets banned)
# ---------------------------------------------------------------------- #
async def blocknc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not is_group(update):
        return await update.message.reply_text("ɢʀᴏᴜᴘꜱ ᴏɴʟʏ!")
    if not context.args:
        return await update.message.reply_text(
            "ᴜꜱᴀɢᴇ: /blocknc <ᴘʀᴏᴛᴇᴄᴛᴇᴅ ɢʀᴏᴜᴘ ɴᴀᴍᴇ>")
    name = " ".join(context.args)
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    BLOCKNC.setdefault(owner, {})[chat_id] = name
    try:
        await context.bot.set_chat_title(chat_id=chat_id, title=name)
        await update.message.reply_text(
            f"🔒 ʙʟᴏᴄᴋ ɴᴄ ᴇɴᴀʙʟᴇᴅ!\n📛 ɢʀᴏᴜᴘ ɴᴀᴍᴇ ʟᴏᴄᴋᴇᴅ ᴛᴏ: {name}\n\n"
            "ᴀɴʏᴏɴᴇ ᴡʜᴏ ᴄʜᴀɴɢᴇꜱ ᴛʜᴇ ɴᴀᴍᴇ ᴡɪʟʟ ʙᴇ ɪɴꜱᴛᴀɴᴛʟʏ "
            "ʙᴀɴɴᴇᴅ ᴀɴᴅ ɴᴀᴍᴇ ʀᴇꜱᴛᴏʀᴇᴅ!")
    except Exception as e:
        await update.message.reply_text(
            f"🔒 ʙʟᴏᴄᴋ ɴᴄ ᴇɴᴀʙʟᴇᴅ — ɴᴀᴍᴇ ʟᴏᴄᴋᴇᴅ ᴛᴏ: {name}\n"
            f"⚠️ ᴄᴏᴜʟᴅ ɴᴏᴛ ꜱᴇᴛ ᴛɪᴛʟᴇ ʀɪɢʜᴛ ɴᴏᴡ: {e}")


async def stopblocknc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    if BLOCKNC.get(owner, {}).pop(chat_id, None):
        await update.message.reply_text(
            "🔓 ʙʟᴏᴄᴋ ɴᴄ ᴅɪꜱᴀʙʟᴇᴅ — ɢʀᴏᴜᴘ ɴᴀᴍᴇ ɪꜱ ɴᴏᴡ ꜰʀᴇᴇ "
            "ᴛᴏ ᴄʜᴀɴɢᴇ!")
    else:
        await update.message.reply_text("ʙʟᴏᴄᴋ ɴᴄ ɪꜱ ɴᴏᴛ ᴀᴄᴛɪᴠᴇ ɪɴ ᴛʜɪꜱ ᴄʜᴀᴛ.")


# ---------------------------------------------------------------------- #
# MODERATION: BAN / UNBAN / MUTE / UNMUTE
# ---------------------------------------------------------------------- #
async def ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not is_group(update):
        return await update.message.reply_text("ɢʀᴏᴜᴘꜱ ᴏɴʟʏ!")
    user_id, _ = _target_user(update, context)
    if not user_id:
        return await update.message.reply_text(
            "ᴜꜱᴀɢᴇ: /ban (ʀᴇᴘʟʏ) ᴏʀ /ban <ᴜꜱᴇʀ_ɪᴅ>")
    owner = core.owner_for_context(context)
    if core.protected_target(owner, user_id):
        return await update.message.reply_text("⛔ ᴘʀᴏᴛᴇᴄᴛᴇᴅ ᴛᴀʀɢᴇᴛ")
    try:
        await context.bot.ban_chat_member(chat_id=update.effective_chat.id,
                                          user_id=user_id)
        await update.message.reply_text(f"🔨 ᴜꜱᴇʀ {user_id} ʙᴀɴɴᴇᴅ!")
    except Exception as e:
        await update.message.reply_text(f"❌ ꜰᴀɪʟᴇᴅ ᴛᴏ ʙᴀɴ: {e}")


async def unban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not is_group(update):
        return await update.message.reply_text("ɢʀᴏᴜᴘꜱ ᴏɴʟʏ!")
    user_id, _ = _target_user(update, context)
    if not user_id:
        return await update.message.reply_text(
            "ᴜꜱᴀɢᴇ: /unban (ʀᴇᴘʟʏ) ᴏʀ /unban <ᴜꜱᴇʀ_ɪᴅ>")
    try:
        await context.bot.unban_chat_member(chat_id=update.effective_chat.id,
                                            user_id=user_id,
                                            only_if_banned=True)
        await update.message.reply_text(f"✅ ᴜꜱᴇʀ {user_id} ᴜɴʙᴀɴɴᴇᴅ!")
    except Exception as e:
        await update.message.reply_text(f"❌ ꜰᴀɪʟᴇᴅ ᴛᴏ ᴜɴʙᴀɴ: {e}")


async def mute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not is_group(update):
        return await update.message.reply_text("ɢʀᴏᴜᴘꜱ ᴏɴʟʏ!")
    user_id, _ = _target_user(update, context)
    if not user_id:
        return await update.message.reply_text(
            "ᴜꜱᴀɢᴇ: /mute (ʀᴇᴘʟʏ) ᴏʀ /mute <ᴜꜱᴇʀ_ɪᴅ>")
    owner = core.owner_for_context(context)
    if core.protected_target(owner, user_id):
        return await update.message.reply_text("⛔ ᴘʀᴏᴛᴇᴄᴛᴇᴅ ᴛᴀʀɢᴇᴛ")
    try:
        await context.bot.restrict_chat_member(
            chat_id=update.effective_chat.id, user_id=user_id,
            permissions=ChatPermissions(
                can_send_messages=False, can_send_audios=False,
                can_send_documents=False, can_send_photos=False,
                can_send_videos=False, can_send_polls=False,
                can_send_other_messages=False,
                can_add_web_page_previews=False))
        await update.message.reply_text(f"🔇 ᴜꜱᴇʀ {user_id} ᴍᴜᴛᴇᴅ!")
    except Exception as e:
        await update.message.reply_text(f"❌ ꜰᴀɪʟᴇᴅ ᴛᴏ ᴍᴜᴛᴇ: {e}")


async def unmute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not is_group(update):
        return await update.message.reply_text("ɢʀᴏᴜᴘꜱ ᴏɴʟʏ!")
    user_id, _ = _target_user(update, context)
    if not user_id:
        return await update.message.reply_text(
            "ᴜꜱᴀɢᴇ: /unmute (ʀᴇᴘʟʏ) ᴏʀ /unmute <ᴜꜱᴇʀ_ɪᴅ>")
    try:
        await context.bot.restrict_chat_member(
            chat_id=update.effective_chat.id, user_id=user_id,
            permissions=ChatPermissions(
                can_send_messages=True, can_send_audios=True,
                can_send_documents=True, can_send_photos=True,
                can_send_videos=True, can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True))
        await update.message.reply_text(f"🔊 ᴜꜱᴇʀ {user_id} ᴜɴᴍᴜᴛᴇᴅ!")
    except Exception as e:
        await update.message.reply_text(f"❌ ꜰᴀɪʟᴇᴅ ᴛᴏ ᴜɴᴍᴜᴛᴇ: {e}")


async def kick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Kick a user from the group (they can rejoin; not a ban)."""
    if not await guard_operator(update, context):
        return
    if not is_group(update):
        return await update.message.reply_text("ɢʀᴏᴜᴘꜱ ᴏɴʟʏ!")
    user_id, _ = _target_user(update, context)
    if not user_id:
        return await update.message.reply_text(
            "ᴜꜱᴀɢᴇ: /kick (ʀᴇᴘʟʏ) ᴏʀ /kick <ᴜꜱᴇʀ_ɪᴅ>")
    owner = core.owner_for_context(context)
    if core.protected_target(owner, user_id):
        return await update.message.reply_text("⛔ ᴘʀᴏᴛᴇᴄᴛᴇᴅ ᴛᴀʀɢᴇᴛ")
    try:
        await context.bot.ban_chat_member(
            chat_id=update.effective_chat.id, user_id=user_id)
        await context.bot.unban_chat_member(
            chat_id=update.effective_chat.id, user_id=user_id,
            only_if_banned=True)
        await update.message.reply_text(f"👢 ᴜꜱᴇʀ {user_id} ᴋɪᴄᴋᴇᴅ!")
    except Exception as e:
        await update.message.reply_text(f"❌ ꜰᴀɪʟᴇᴅ ᴛᴏ ᴋɪᴄᴋ: {e}")


async def promote(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Promote a user to admin."""
    if not await guard_operator(update, context):
        return
    if not is_group(update):
        return await update.message.reply_text("ɢʀᴏᴜᴘꜱ ᴏɴʟʏ!")
    user_id, _ = _target_user(update, context)
    if not user_id:
        return await update.message.reply_text(
            "ᴜꜱᴀɢᴇ: /promote (ʀᴇᴘʟʏ) ᴏʀ /promote <ᴜꜱᴇʀ_ɪᴅ>")
    owner = core.owner_for_context(context)
    if core.protected_target(owner, user_id):
        return await update.message.reply_text("⛔ ᴘʀᴏᴛᴇᴄᴛᴇᴅ ᴛᴀʀɢᴇᴛ")
    try:
        await context.bot.promote_chat_member(
            chat_id=update.effective_chat.id, user_id=user_id,
            can_change_info=True, can_delete_messages=True,
            can_restrict_members=True, can_invite_users=True,
            can_pin_messages=True, can_promote_members=False,
            can_manage_video_chats=True)
        await update.message.reply_text(f"👑 ᴜꜱᴇʀ {user_id} ᴘʀᴏᴍᴏᴛᴇᴅ!")
    except Exception as e:
        await update.message.reply_text(f"❌ ꜰᴀɪʟᴇᴅ ᴛᴏ ᴘʀᴏᴍᴏᴛᴇ: {e}")


async def demote(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Demote an admin back to member."""
    if not await guard_operator(update, context):
        return
    if not is_group(update):
        return await update.message.reply_text("ɢʀᴏᴜᴘꜱ ᴏɴʟʏ!")
    user_id, _ = _target_user(update, context)
    if not user_id:
        return await update.message.reply_text(
            "ᴜꜱᴀɢᴇ: /demote (ʀᴇᴘʟʏ) ᴏʀ /demote <ᴜꜱᴇʀ_ɪᴅ>")
    owner = core.owner_for_context(context)
    if core.protected_target(owner, user_id):
        return await update.message.reply_text("⛔ ᴘʀᴏᴛᴇᴄᴛᴇᴅ ᴛᴀʀɢᴇᴛ")
    try:
        await context.bot.promote_chat_member(
            chat_id=update.effective_chat.id, user_id=user_id,
            can_change_info=False, can_delete_messages=False,
            can_restrict_members=False, can_invite_users=False,
            can_pin_messages=False, can_promote_members=False,
            can_manage_video_chats=False)
        await update.message.reply_text(f"🎗️ ᴜꜱᴇʀ {user_id} ᴅᴇᴍᴏᴛᴇᴅ!")
    except Exception as e:
        await update.message.reply_text(f"❌ ꜰᴀɪʟᴇᴅ ᴛᴏ ᴅᴇᴍᴏᴛᴇ: {e}")


# ---------------------------------------------------------------------- #
# WARN SYSTEM
# ---------------------------------------------------------------------- #
async def warn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not is_group(update):
        return await update.message.reply_text("ɢʀᴏᴜᴘꜱ ᴏɴʟʏ!")
    user_id, user_name = _target_user(update, context)
    if not user_id:
        return await update.message.reply_text(
            "ᴜꜱᴀɢᴇ: /warn (ʀᴇᴘʟʏ) ᴏʀ /warn <ᴜꜱᴇʀ_ɪᴅ>")
    owner = core.owner_for_context(context)
    if core.protected_target(owner, user_id):
        return await update.message.reply_text("⛔ ᴘʀᴏᴛᴇᴄᴛᴇᴅ ᴛᴀʀɢᴇᴛ")
    chat_id = update.effective_chat.id
    key = _scope(owner, chat_id)
    WARNINGS.setdefault(key, {}).setdefault(user_id, 0)
    WARNINGS[key][user_id] += 1
    count = WARNINGS[key][user_id]
    limit = WARN_LIMIT.get(key, 3)
    reply = f"⚠️ ᴡᴀʀɴɪɴɢ {user_name}!\nᴄᴏᴜɴᴛ: {count}/{limit}"
    await update.message.reply_text(reply)
    if count >= limit:
        try:
            await context.bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
            WARNINGS[key].pop(user_id, None)
            await update.message.reply_text(
                f"🔨 {user_name} ʙᴀɴɴᴇᴅ ᴀꜰᴛᴇʀ {limit} ᴡᴀʀɴɪɴɢꜱ!")
        except Exception as e:
            await update.message.reply_text(f"❌ ꜰᴀɪʟᴇᴅ ᴛᴏ ʙᴀɴ: {e}")


async def warnings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    key = _scope(owner, update.effective_chat.id)
    data = WARNINGS.get(key, {})
    if not data:
        return await update.message.reply_text("ɴᴏ ᴡᴀʀɴɪɴɢꜱ ʀᴇᴄᴏʀᴅᴇᴅ.")
    text = "\n".join(f"👤 {uid}: {c} ᴡᴀʀɴꜱ" for uid, c in data.items())
    await update.message.reply_text(f"📋 ᴡᴀʀɴɪɴɢꜱ:\n{text}")


async def clearwarns(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    key = _scope(owner, update.effective_chat.id)
    WARNINGS.pop(key, None)
    await update.message.reply_text("✅ ᴀʟʟ ᴡᴀʀɴɪɴɢꜱ ᴄʟᴇᴀʀᴇᴅ!")


async def setwarnlimit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not context.args:
        return await update.message.reply_text("ᴜꜱᴀɢᴇ: /setwarnlimit <ɴᴜᴍʙᴇʀ>")
    try:
        limit = max(1, int(context.args[0]))
    except ValueError:
        return await update.message.reply_text("ɪɴᴠᴀʟɪᴅ ɴᴜᴍʙᴇʀ!")
    owner = core.owner_for_context(context)
    key = _scope(owner, update.effective_chat.id)
    WARN_LIMIT[key] = limit
    await update.message.reply_text(f"✅ ᴡᴀʀɴ ʟɪᴍɪᴛ ꜱᴇᴛ ᴛᴏ {limit}")


# ---------------------------------------------------------------------- #
# DEL / PURGE
# ---------------------------------------------------------------------- #
async def del_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    reply = update.message.reply_to_message
    if reply is None:
        return await update.message.reply_text("ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴍᴇꜱꜱᴀɢᴇ!")
    try:
        # Telegram permits deleting the exchanged messages in a private
        # chat; group/channel deletion remains subject to bot permissions.
        await context.bot.delete_message(
            chat_id=update.effective_chat.id, message_id=reply.message_id)
        await update.message.delete()
    except telegram.error.Forbidden:
        await update.message.reply_text(
            "❌ Bot ko is chat me messages delete karne ki permission nahi hai.")
    except telegram.error.BadRequest as exc:
        await update.message.reply_text(
            f"❌ Delete nahi hua: {str(exc)[:120]}")
    except Exception as exc:
        logger.debug("hosted del failed: %s", exc)
        await update.message.reply_text("❌ Delete failed. Try again.")


async def delme(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Delete this bot's recent messages in the current chat.

    Bot API does not expose a history query, so the host tracks the bot's own
    sent message IDs and deletes only those.
    """
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    if owner is None:
        return await update.message.reply_text("❌ Bot owner not found.")
    limit = 1000
    if context.args:
        try:
            limit = max(1, min(int(context.args[0]), 1000))
        except ValueError:
            return await update.message.reply_text(
                "❌ Usage: /delme [count] — no count means all recent bot messages.")
    chat_id = update.effective_chat.id
    tracked = core.tracked_bot_messages(owner, chat_id, limit)
    deleted = 0
    for message_id in reversed(tracked):
        try:
            await context.bot.delete_message(chat_id, message_id)
            deleted += 1
            if deleted >= limit:
                break
        except Exception:
            continue
    try:
        await update.message.delete()
    except Exception:
        pass
    await update.message.reply_text(f"✅ Deleted {deleted} bot messages.")


async def purge(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    reply = update.message.reply_to_message
    if reply is None:
        return await update.message.reply_text("ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴍᴇꜱꜱᴀɢᴇ!")
    chat_id = update.effective_chat.id
    start = reply.message_id
    end = update.message.message_id
    deleted = 0
    for mid in range(start, end + 1):
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=mid)
            deleted += 1
            await asyncio.sleep(0)
        except Exception:
            continue
    try:
        await update.message.reply_text(f"🧹 ᴘᴜʀɢᴇᴅ {deleted} ᴍᴇꜱꜱᴀɢᴇꜱ")
    except Exception:
        pass


async def purgeoff(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    await update.message.reply_text("🛑 ᴘᴜʀɢᴇ ᴏꜰꜰ")


# ---------------------------------------------------------------------- #
# REACT
# ---------------------------------------------------------------------- #
from hosted_bots.patterns import REACT_EMOJIS_ALL

def _validate_emoji(emoji: str) -> bool:
    """Check if emoji is in allowed list (handles variation selectors)."""
    from hosted_bots.loops import _sanitize_react_emoji
    # Sanitize both input and allowed list for comparison
    sanitized = _sanitize_react_emoji(emoji)
    all_emojis = set([_sanitize_react_emoji(e) for e in (REACT_EMOJIS_ALL + BOT_SELF_REACT_EMOJIS)])
    # Also allow common variants
    return sanitized in all_emojis or emoji in all_emojis or len(emoji) <= 5

async def react(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    reply = update.message.reply_to_message
    if reply is None:
        return await update.message.reply_text("ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴍᴇꜱꜱᴀɢᴇ!")
    
    # Get emoji from args or use default
    emoji = context.args[0] if context.args else "🔥"
    if not _validate_emoji(emoji):
        return await update.message.reply_text(f"❌ Invalid emoji. Use one of: {' '.join(BOT_SELF_REACT_EMOJIS[:10])}...")
    
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    
    # Check if react is already running
    if core.is_feature_active(owner, "react", chat_id):
        return await update.message.reply_text(
            "⚠️ REACT ᴀʟʀᴇᴀᴅʏ ʀᴜɴɴɪɴɢ!\n"
            "🛑 ᴜsᴇ /stopreact ꜰɪʀsᴛ, ᴛʜᴇɴ ʀᴇᴛʀʏ."
        )
    
    core.cancel_tasks(owner, "react", chat_id)
    core.start_multi(owner, "react", chat_id, loops.react_loop,
                     reply.message_id, emoji)
    await update.message.reply_text(f"⚡ ʀᴇᴀᴄᴛ ʟᴏᴏᴘ ᴀᴄᴛɪᴠᴇ ᴡɪᴛʜ {emoji}! /stopreact ᴛᴏ ꜱᴛᴏᴘ")


async def stopreact(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    core.cancel_tasks(owner, "react", update.effective_chat.id)
    await update.message.reply_text("🛑 ʀᴇᴀᴄᴛ ꜱᴛᴏᴘᴘᴇᴅ.")


async def reactall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    emoji = context.args[0] if context.args else "🔥"
    if not _validate_emoji(emoji):
        return await update.message.reply_text(f"❌ Invalid emoji. Use one of: {' '.join(BOT_SELF_REACT_EMOJIS[:10])}...")
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    REACT_ALL.setdefault(owner, {})[chat_id] = emoji
    await update.message.reply_text(f"⚡ ʀᴇᴀᴄᴛ ᴀʟʟ ᴏɴ ᴡɪᴛʜ {emoji}!")


async def stopreactall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    REACT_ALL.get(owner, {}).pop(update.effective_chat.id, None)
    await update.message.reply_text("🛑 ʀᴇᴀᴄᴛ ᴀʟʟ ᴏꜰꜰ.")


async def reactuser(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    user_id, _ = _target_user(update, context)
    if not user_id:
        return await update.message.reply_text(
            "ᴜꜱᴀɢᴇ: /reactuser (ʀᴇᴘʟʏ) <ᴇᴍᴏᴊɪ> ᴏʀ /reactuser <ᴜꜱᴇʀ_ɪᴅ> <ᴇᴍᴏᴊɪ>")
    
    # Get emoji from args (last arg if reply, second arg if user_id provided)
    emoji = context.args[-1] if context.args else "🔥"
    if not _validate_emoji(emoji):
        return await update.message.reply_text(f"❌ Invalid emoji. Use one of: {' '.join(BOT_SELF_REACT_EMOJIS[:10])}...")
    
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    # Store user_id as INT to match message.from_user.id
    REACT_USER.setdefault(owner, {}).setdefault(chat_id, {})[int(user_id)] = emoji
    await update.message.reply_text(f"⚡ ʀᴇᴀᴄᴛ ᴜꜱᴇʀ {user_id} ᴏɴ ᴡɪᴛʜ {emoji}!")


async def stopreactuser(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    user_id, _ = _target_user(update, context)
    if user_id:
        REACT_USER.get(owner, {}).get(chat_id, {}).pop(user_id, None)
    else:
        REACT_USER.get(owner, {}).pop(chat_id, None)
    await update.message.reply_text("🛑 ʀᴇᴀᴄᴛ ᴜꜱᴇʀ ꜱᴛᴏᴘᴘᴇᴅ.")


async def reactdebug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    import json
    state = {
        "REACT_ALL": REACT_ALL.get(owner, {}).get(chat_id, {}),
        "REACT_USER": REACT_USER.get(owner, {}).get(chat_id, {}),
        "chat_id": chat_id,
        "owner": owner,
        "bots": [b.id for b in core.tenant_bots(owner)]
    }
    await update.message.reply_text(f"🔍 React Debug:\n```json\n{json.dumps(state, indent=2, default=str)}\n```", parse_mode="Markdown")


# ---------------------------------------------------------------------- #
# GC / PHOTOS
# ---------------------------------------------------------------------- #
async def gc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    # Check if there are saved photos or files
    has_photos = bool(core.photos_for(owner, chat_id))
    has_files = any(os.path.exists(f"gc_image_{i}.png") for i in range(1, 11))
    if not has_photos and not has_files:
        return await update.message.reply_text("❌ No saved pics! Reply to a photo with /savephoto or /savepic to save, then /gc")
    core.cancel_tasks(owner, "gc", chat_id)
    core.start_multi(owner, "gc", chat_id, loops.gc_photo_loop, owner)
    await update.message.reply_text("🖼️ ɢᴄ ʟᴏᴏᴘ ᴀᴄᴛɪᴠᴇ! /stopgc ꜱᴛᴏᴘ")


async def stopgc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    core.cancel_tasks(owner, "gc", update.effective_chat.id)
    await update.message.reply_text("🛑 ɢᴄ ʟᴏᴏᴘ ꜱᴛᴏᴘᴘᴇᴅ.")


async def savephoto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    reply = update.message.reply_to_message
    if reply is None or not (reply.photo or reply.document):
        return await update.message.reply_text(
            "ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴘʜᴏᴛᴏ ᴛᴏ ꜱᴀᴠᴇ ɪᴛ ғᴏʀ ʟᴏᴏᴘ")
    photo = reply.photo[-1] if reply.photo else None
    file_id = photo.file_id if photo else reply.document.file_id
    owner = core.owner_for_context(context)
    core.save_photo(owner, update.effective_chat.id, file_id)
    await update.message.reply_text("💾 ᴘʜᴏᴛᴏ ꜱᴀᴠᴇᴅ.")


async def startphoto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    if not core.photos_for(owner, chat_id):
        return await update.message.reply_text("ɴᴏ ꜱᴀᴠᴇᴅ ᴘʜᴏᴛᴏꜱ!")
    core.cancel_tasks(owner, "photo", chat_id)
    core.start_multi(owner, "photo", chat_id, loops.photo_loop, owner)
    await update.message.reply_text("📸 ᴘʜᴏᴛᴏ ʟᴏᴏᴘ ᴀᴄᴛɪᴠᴇ!")


async def stopphoto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    core.cancel_tasks(owner, "photo", update.effective_chat.id)
    await update.message.reply_text("🛑 ᴘʜᴏᴛᴏ ʟᴏᴏᴘ ꜱᴛᴏᴘᴘᴇᴅ.")


async def clearphotos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    core.clear_photos(owner, update.effective_chat.id)
    await update.message.reply_text("🗑️ ᴘʜᴏᴛᴏꜱ ᴄʟᴇᴀʀᴇᴅ.")


async def listphotos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    photos = core.photos_for(owner, update.effective_chat.id)
    await update.message.reply_text(
        f"📸 ꜱᴀᴠᴇᴅ ᴘʜᴏᴛᴏꜱ: {len(photos)}")


# ---------------------------------------------------------------------- #
# GOD MODE / PFP SWIPE / GC NC LOCK
# ---------------------------------------------------------------------- #
async def godmode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    tasks = []
    for bot in core.tenant_bots(owner):
        t = asyncio.create_task(loops.god_keepalive_loop(bot))
        tasks.append(t)
    GOD_MODE[owner] = tasks
    # register in the central registry so /stopall, the watchdog and
    # tenant_task_summary all see (and can cancel) these tasks.
    core.start_tasks(owner, "god", chat_id, tasks)
    await update.message.reply_text("⚡ ɢᴏᴅ ᴍᴏᴅᴇ ᴏɴ — ᴀʟʟ ʙᴏᴛꜱ ᴋᴇᴘᴛ ᴀʟɪᴠᴇ!")


async def stopgodmode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    for t in GOD_MODE.pop(owner, []):
        if not t.done():
            t.cancel()
    await update.message.reply_text("🛑 ɢᴏᴅ ᴍᴏᴅᴇ ᴏꜰꜰ.")


async def pfpswipe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    if not core.photos_for(owner, chat_id):
        return await update.message.reply_text("❌ No saved pics! Reply to a photo with /savepic first.")
    core.cancel_tasks(owner, "gc", chat_id)
    core.start_multi(owner, "gc", chat_id, loops.pfpswipe_loop, owner)
    await update.message.reply_text("🌀 ᴘꜰᴘ ꜱᴡɪᴘᴇ ᴀᴄᴛɪᴠᴇ!")


async def gcnclock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    context.bot_data["gcnclock"] = True
    await update.message.reply_text("🔒 ɢᴄ ɴᴄ ʟᴏᴄᴋ ᴇɴᴀʙʟᴇᴅ.")


async def gcncunlock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    context.bot_data["gcnclock"] = False
    await update.message.reply_text("🔓 ɢᴄ ɴᴄ ʟᴏᴄᴋ ᴅɪꜱᴀʙʟᴇᴅ.")


# ---------------------------------------------------------------------- #
# AUTOREPLY (slide2 reply spam on target user's messages)
# ---------------------------------------------------------------------- #
async def autoreply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    reply = update.message.reply_to_message
    if reply is None or reply.from_user is None:
        return await update.message.reply_text(
            "❌ ʀᴇᴘʟʏ ᴛʜᴇ ᴍᴇꜱꜱᴀɢᴇ ᴏꜰ ᴀɴʏ ᴜꜱᴇʀ:\n📌 /autoreply\n"
            "⚡ ᴛʜᴇɴ ᴇᴠᴇʀʏ ʙᴏᴛ ᴡɪʟʟ ʀᴇᴘʟʏ ᴡɪᴛʜ ꜱʟɪᴅᴇ2 ᴛᴏ ᴛᴀʀɢᴇᴛ ᴜꜱᴇʀ!")
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    uid = reply.from_user.id
    uname = reply.from_user.first_name or str(uid)
    AUTOREPLY.setdefault(owner, {}).setdefault(chat_id, {})[uid] = True
    AUTOREPLY_IDX.setdefault(owner, {}).setdefault(chat_id, {})[uid] = 0
    await update.message.reply_text(
        f"🎯 ᴛᴀʀɢᴇᴛ: {uname} (ɪᴅ: {uid})\n"
        "💬 ᴡʜᴇɴᴇᴠᴇʀ ᴜꜱᴇʀ ᴡɪʟʟ ᴍᴇꜱꜱᴀɢᴇ - ʙᴏᴛꜱ ᴡɪʟʟ "
        "ʀᴇᴘʟʏ ᴡɪᴛʜ ꜱʟɪᴅᴇ2!\n🛑 ꜰᴏʀ ꜱᴛᴏᴘ: /stopautoreply\n"
        "⚡ ᴛᴇᴀᴍ ꜱᴜᴘʀᴇᴍᴇ ☣️")


async def stopautoreply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    if update.message.reply_to_message:
        rfrom = update.message.reply_to_message.from_user
        if not rfrom:
            return await update.message.reply_text("❌ Can't target that message (channel/anonymous).")
        uid = rfrom.id
        uname = (rfrom.first_name or str(uid))
        AUTOREPLY.get(owner, {}).get(chat_id, {}).pop(uid, None)
        AUTOREPLY_IDX.get(owner, {}).get(chat_id, {}).pop(uid, None)
        return await update.message.reply_text(
            f"✅ ᴀᴜᴛᴏʀᴇᴘʟʏ ᴅɪꜱᴀʙʟᴇᴅ: {uname}")
    AUTOREPLY.get(owner, {}).pop(chat_id, None)
    AUTOREPLY_IDX.get(owner, {}).pop(chat_id, None)
    await update.message.reply_text("🛑 ᴀʟʟ ᴀᴜᴛᴏʀᴇᴘʟʏ ᴅɪꜱᴀʙʟᴇᴅ.")


# ---------------------------------------------------------------------- #
# AI
# ---------------------------------------------------------------------- #
async def ai(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not context.args and not (update.message.reply_to_message
                                 and update.message.reply_to_message.text):
        return await update.message.reply_text("❌ /ai <ǫᴜᴇꜱᴛɪᴏɴ>")
    user = update.effective_user
    uid = user.id
    from hosted_bots import ai as ai_mod
    # LRU cap — evict oldest when full
    if len(ai_mod.AI_HISTORY) > ai_mod._AI_HIST_MAX:
        for old_uid in list(ai_mod.AI_HISTORY.keys())[:ai_mod._AI_HIST_MAX // 4]:
            ai_mod.AI_HISTORY.pop(old_uid, None)
    history = ai_mod.AI_HISTORY.setdefault(
        uid, [{"role": "user", "parts": [{"text": "hi"}]}])
    query = " ".join(context.args)
    if not query and update.message.reply_to_message:
        query = update.message.reply_to_message.text
    history.append({"role": "user", "parts": [{"text": query}]})
    await context.bot.send_chat_action(chat_id=update.effective_chat.id,
                                       action=ChatAction.TYPING)
    reply = await ai_mod.gemini_ask(history)
    history.append({"role": "model", "parts": [{"text": reply}]})
    if len(history) > 20:
        ai_mod.AI_HISTORY[uid] = history[-12:]
    await update.message.reply_text(reply)


async def clearai(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    from hosted_bots import ai as ai_mod
    ai_mod.AI_HISTORY.pop(update.effective_user.id, None)
    await update.message.reply_text("🧠 AI ʜɪꜱᴛᴏʀʏ ᴄʟᴇᴀʀᴇᴅ.")


# ---------------------------------------------------------------------- #
# CONTROL / STATUS
# ---------------------------------------------------------------------- #
async def stopall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    core.cancel_all_chat(owner, chat_id)
    core.save_active(owner)
    await update.message.reply_text("🛑 ᴀʟʟ ʟᴏᴏᴘꜱ ꜱᴛᴏᴘᴘᴇᴅ ɪɴ ᴛʜɪꜱ ᴄʜᴀᴛ.")


async def ping(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    t0 = datetime.now()
    msg = await update.message.reply_text("🏓 ᴘɪɴɢ...")
    ms = (datetime.now() - t0).total_seconds() * 1000
    await msg.edit_text(f"🏓 ᴘᴏɴɢ! {ms:.0f} ᴍꜱ")


async def uptime(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    delta = datetime.now() - core.START_TIME
    days, rem = divmod(int(delta.total_seconds()), 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    await update.message.reply_text(
        f"⏱️ ᴜᴘᴛɪᴍᴇ: {days}ᴅ {hours}ʜ {mins}ᴍ {secs}ꜱ")


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    summary = core.tenant_task_summary(owner)
    lines = []
    for feature, chat_id, count in summary:
        lines.append(f"• {feature} → chat {chat_id} ({count} bot{'s' if count > 1 else ''})")
    if not lines:
        lines = ["ɴᴏ ᴀᴄᴛɪᴠᴇ ʟᴏᴏᴘꜱ"]
    bots = len(core.tenant_bots(owner))
    await update.message.reply_text(
        f"📊 ʙᴏᴛꜱ: {bots}\n🔁 ᴀᴄᴛɪᴠᴇ ʟᴏᴏᴘꜱ:\n" + "\n".join(lines))


async def hi(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = update.effective_user.first_name or ""
    await update.message.reply_text(f"ʜɪ {name} ⚡ ᴛᴇᴀᴍ ꜱᴜᴘʀᴇᴍᴇ ☣️")


async def bye(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    try:
        await update.message.reply_text("👋 ʙʏᴇ!")
        await context.bot.leave_chat(update.effective_chat.id)
    except Exception:
        pass


HELP_TEXT = (
    "╭──🔥 ʜᴇʟᴘ — ᴛᴇᴀᴍ ꜱᴜᴘʀᴇᴍᴇ ☣️ 🔥──╮\n"
    "💡 ᴀʟʟ ᴄᴏᴍᴍᴀɴᴅꜱ ᴡᴏʀᴋ ᴡɪᴛʜ  /  .  !  ?\n"
    "   ᴇx: /nc1 ʜᴇʟʟᴏ  =  !nc1 ʜᴇʟʟᴏ  =  .nc1 ʜᴇʟʟᴏ\n"
    "\n"
    "┌─ 🎭 ɴᴄ ᴄᴏʀᴇ ───────────\n"
    "│  /nc1  /nc2  /nc3  /nc4  /nc5\n"
    "│  /knc  /anc  /fnc  /emonc\n"
    "│  └ ᴜꜱᴀɢᴇ: /nc1 <ᴛᴇxᴛ>\n"
    "├─ 🌍 ʟᴀɴɢ ɴᴄ ───────────\n"
    "│  /hindinc  /urdunc  /engnc\n"
    "│  /bengalnc  /biharinc  /chinesenc\n"
    "├─ ✨ ɴᴄ ᴠᴀʀɪᴀɴᴛꜱ (30) ───\n"
    "│  /ncheart  /ncflag  /dotzkeng  /nccurly\n"
    "│  /timenc  /flowernc  /namenc  /wizard\n"
    "│  /whitenc  /blacknc  /flagemo  /firenc\n"
    "│  /hotnc  /waternc  /lavanc  /hellnc\n"
    "│  /symbolnc  /flagncnc  /gamenc  /toolnc\n"
    "│  /loopnc  /carnc  /handnc  /humannc\n"
    "│  /moonnc  /kissnc  /foodnc  /animalnc\n"
    "│  /goodncraid  /mync\n"
    "├─ 💣 ꜱᴘᴀᴍ ─────────────\n"
    "│  /spam1  /spam2  /spam3  /spam4\n"
    "│  /myspam  /raidspam  /stopraidspam\n"
    "│  /picspam  /stoppicspam\n"
    "├─ 🌀 ꜱʟɪᴅᴇ ─────────────\n"
    "│  /slide1  /slide2  /slide3  /stopslide  (ᴘʀᴇᴍɪᴜᴍ)\n"
    "├─ 🗑️ ᴅᴇʟᴇᴛᴇ ───────────\n"
    "│  /del  /purge  /purgeoff\n"
    "│  /deleteallhistory  /stopdeleteallhistory\n"
    "│  /deluser  /stopdeluser\n"
    "│  /delall  /stopdelall\n"
    "├─ 🔨 ᴍᴏᴅᴇʀᴀᴛɪᴏɴ ───────\n"
    "│  /ban  /unban  /mute  /unmute\n"
    "│  /warn  /warnings  /clearwarns  /setwarnlimit\n"
    "├─ 🔒 ᴘʀᴏᴛᴇᴄᴛɪᴏɴ ───────\n"
    "│  /blocknc  /stopblocknc\n"
    "│  /gcnclock  /gcncunlock\n"
    "├─ ⚡ ʀᴇᴀᴄᴛ ─────────────\n"
    "│  /react  /stopreact  (ʀᴇᴘʟʏ ᴛᴏ ᴍꜱɢ)\n"
    "│  /reactall  /stopreactall\n"
    "│  /reactuser  /stopreactuser\n"
    "├─ 🖼️ ᴍᴇᴅɪᴀ / ɢᴄ ───────\n"
    "│  /gc  /stopgc  /pfpswipe\n"
    "│  /savephoto  /startphoto  /stopphoto\n"
    "│  /clearphotos  /listphotos\n"
    "├─ ⚡ ᴍɪꜱᴄ ─────────────\n"
    "│  /godmode  /stopgodmode\n"
    "│  /autoreply  /stopautoreply  (ʀᴇᴘʟʏ ᴛᴏ ᴜꜱᴇʀ)\n"
    "│  /ai  /clearai  /delay  /hi  /bye  /tr  /st\n"
    "│  /open  /close  (ᴇɴᴀʙʟᴇ / ᴅɪꜱᴀʙʟᴇ ᴄᴏᴍᴍᴀɴᴅꜱ)\n"
    "├─ 🛑 ꜱᴛᴏᴘ ─────────────\n"
    "│  /stopnc  /stopspam  /stopall\n"
    "├─ 📊 ᴛᴏᴏʟꜱ ─────────────\n"
    "│  /ping  /botstatus  /uptime  /stats\n"
    "│  /help  /start\n"
    "├─ 👑 ᴀᴅᴍɪɴ ─────────────\n"
    "│  /admin  /checkadmin  /leaveall\n"
    "└────────────────────────\n"
    "╰⚡ ᴛᴇᴀᴍ ꜱᴜᴘʀᴇᴍᴇ ☣️——╯"
)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not context.args:
        return await update.message.reply_text(HELP_TEXT)
    name = context.args[0].lstrip("!./?@").lower()
    from modules.cmdusage import usage_for
    await update.message.reply_text(usage_for(name))


async def cmd_usage(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """h!cmd / h.cmd / h/cmd / h?cmd — show that command's usage."""
    import re as _re
    if not await guard_operator(update, context):
        return
    msg = getattr(update, "effective_message", None)
    text = (getattr(msg, "text", "") or "").strip() if msg is not None else ""
    m = _re.match(r"^h[!./?]\s*([a-z0-9_]+)", text, _re.I)
    if not m:
        return
    from modules.cmdusage import usage_for
    await update.message.reply_text(usage_for(m.group(1)))


async def botstatus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    bots = core.tenant_bots(owner) if owner else []
    await update.message.reply_text(
        f"🤖 ʙᴏᴛꜱ ᴏɴʟɪɴᴇ: {len(bots)}")


async def delay(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    if owner is None:
        return await update.message.reply_text("❌ Bot owner not found.")
    if not context.args:
        return await update.message.reply_text(
            f"ᴅᴇʟᴀʏ: {core.TENANT_DELAYS.get(owner, 0.0)}s")
    try:
        core.TENANT_DELAYS[owner] = max(0.0, float(context.args[0]))
        await update.message.reply_text(
            f"✅ ᴅᴇʟᴀʏ ꜱᴇᴛ ᴛᴏ {core.TENANT_DELAYS[owner]}s")
    except ValueError:
        await update.message.reply_text("ɪɴᴠᴀʟɪᴅ ɴᴜᴍʙᴇʀ")


# ---------------------------------------------------------------------- #
# SUDO / ADMIN
# ---------------------------------------------------------------------- #
async def addsudo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    # platform-global state — platform owner only, never tenant owners
    if update.effective_user.id != config.OWNER_ID:
        return await update.message.reply_text("👑 ᴘʟᴀᴛꜰᴏʀᴍ ᴏᴡɴᴇʀ ᴏɴʟʏ.")
    if not context.args:
        return await update.message.reply_text("ᴜꜱᴀɢᴇ: /addsudo <ɪᴅ>")
    try:
        uid = int(context.args[0])
    except ValueError:
        return await update.message.reply_text("ɪɴᴠᴀʟɪᴅ ɪᴅ")
    core.PLATFORM_SUDO.add(uid)
    core.save_sudo()
    await update.message.reply_text(f"✅ ꜱᴜᴅᴏ ᴀᴅᴅᴇᴅ: {uid}")


async def delsudo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if update.effective_user.id != config.OWNER_ID:
        return await update.message.reply_text("👑 ᴘʟᴀᴛꜰᴏʀᴍ ᴏᴡɴᴇʀ ᴏɴʟʏ.")
    if not context.args:
        return await update.message.reply_text("ᴜꜱᴀɢᴇ: /delsudo <ɪᴅ>")
    try:
        uid = int(context.args[0])
    except ValueError:
        return await update.message.reply_text("ɪɴᴠᴀʟɪᴅ ɪᴅ")
    core.PLATFORM_SUDO.discard(uid)
    core.save_sudo()
    await update.message.reply_text(f"🗑️ ꜱᴜᴅᴏ ʀᴇᴍᴏᴠᴇᴅ: {uid}")


async def sudos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    core.load_sudo()
    await update.message.reply_text(
        "👑 ꜱᴜᴅᴏ: " + (", ".join(map(str, sorted(core.PLATFORM_SUDO)))
                        or "ɴᴏɴᴇ"))


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not is_group(update):
        return await update.message.reply_text("ɢʀᴏᴜᴘꜱ ᴏɴʟʏ!")
    user_id, _ = _target_user(update, context)
    if not user_id:
        return await update.message.reply_text(
            "ᴜꜱᴀɢᴇ: /admin (ʀᴇᴘʟʏ) ᴏʀ /admin <ᴜꜱᴇʀ_ɪᴅ>")
    try:
        await context.bot.promote_chat_member(
            chat_id=update.effective_chat.id, user_id=user_id,
            can_change_info=True, can_delete_messages=True,
            can_restrict_members=True, can_invite_users=True,
            can_pin_messages=True, can_promote_members=False,
            can_manage_video_chats=True)
        await update.message.reply_text(f"👑 ᴜꜱᴇʀ {user_id} ᴀᴅᴍɪɴ!")
    except Exception as e:
        await update.message.reply_text(f"❌ ꜰᴀɪʟᴇᴅ: {e}")


async def checkadmin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    me = await context.bot.get_me()
    try:
        member = await context.bot.get_chat_member(update.effective_chat.id,
                                                   me.id)
        status = member.status
    except Exception as e:
        status = f"❌ {e}"
    await update.message.reply_text(f"🔍 ᴍʏ ꜱᴛᴀᴛᴜꜱ: {status}")


async def connectos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_group(update):
        return await update.message.reply_text("❌ ᴛʜɪꜱ ᴄᴏᴍᴍᴀɴᴅ ᴏɴʟʏ ᴡᴏʀᴋꜱ ɪɴ ɢʀᴏᴜᴘꜱ!")
    
    # Permission check: only bot owner or platform sudo can use
    from . import core
    owner = core.owner_for_context(context)
    clicker = update.effective_user.id
    if owner is None or not core.is_tenant_operator(clicker, owner):
        return
    
    import os
    import httpx
    from config import config
    chat = update.effective_chat
    worker_username = getattr(config, 'SUPREME_AI_BOT_USERNAME', 'Teamsupreme_bot').lstrip('@')
    # Robust worker presence check: try numeric ID first (PTB get_chat_member needs int), fallback to username
    worker_id = None
    try:
        ids = getattr(config, 'SUPREME_NETWORK_IDS', []) or []
        if ids:
            worker_id = int(str(ids[0]).strip())
    except Exception:
        worker_id = None
    if worker_id is None:
        try:
            _chat = await context.bot.get_chat(f"@{worker_username}")
            worker_id = _chat.id
        except Exception:
            worker_id = None
    if worker_id is not None:
        try:
            m = await context.bot.get_chat_member(chat.id, worker_id)
            if str(m.status) in ("left", "kicked"):
                return await update.message.reply_text(f"❌ ɴᴏᴛ ᴄᴏɴɴᴇᴄᴛᴇᴅ\n @{worker_username} ɪꜱ ɴᴏᴛ ɪɴ ᴛʜɪꜱ ɢʀᴏᴜᴘ!")
        except Exception:
            pass  # don't fail the whole command if check fails — proceed to API check
    worker_url = getattr(config, 'WORKER_VERIFY_URL', None) or os.getenv('WORKER_VERIFY_URL', '')
    worker_token = getattr(config, 'WORKER_VERIFY_TOKEN', None) or os.getenv('WORKER_VERIFY_TOKEN', '')
    if not worker_url or not worker_token:
        return await update.message.reply_text(f"⚠️ @{worker_username} ɪꜱ ᴘʀᴇꜱᴇɴᴛ\nʙᴜᴛ ᴡᴏʀᴋᴇʀ ᴀᴘɪ ɴᴏᴛ ᴄᴏɴꜰɪɢᴜʀᴇᴅ!")
    try:
        # Use replace to avoid double /api — verify-join -> connectos
        url = worker_url.replace('verify-join', 'connectos').rstrip('/')
        async with httpx.AsyncClient(timeout=5, follow_redirects=True) as c:
            r = await c.get(url, params={'group_id': str(chat.id)}, headers={'X-Supreme-Token': worker_token})
            if r.status_code == 200:
                d = r.json()
                if d.get('connected'):
                    ts = d.get('connected_at', 0)
                    from datetime import datetime
                    dt = datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S') if ts else 'Unknown'
                    kb = [[
                        InlineKeyboardButton("🔄 Reconnect Userbot", callback_data=f"reconnectos:{chat.id}"),
                        InlineKeyboardButton("🔄 Reconnect Bot", callback_data=f"reconnectos_bot:{chat.id}")
                    ]]
                    return await update.message.reply_text(
                        f"✅ ᴄᴏɴɴᴇᴄᴛᴇᴅ\n group: {chat.title or chat.id}\n worker: @{worker_username}\n since: {dt}\n\n"
                        f"Use buttons below to re-verify a specific userbot or bot:",
                        reply_markup=InlineKeyboardMarkup(kb)
                    )
                kb = [[InlineKeyboardButton("✅ Connect Now", callback_data=f"connectos:{chat.id}")]]
                return await update.message.reply_text(f"⏳ ᴡᴏʀᴋᴇʀ ᴘʀᴇꜱᴇɴᴛ, ɴᴏᴛ ᴄᴏɴɴᴇᴄᴛᴇᴅ\n @{worker_username} ɪꜱ ɪɴ ɢʀᴏᴜᴘ ʙᴜᴛ ɴᴏᴛ ᴠᴇʀɪꜰɪᴇᴅ!\nTap Connect to verify in background.", reply_markup=InlineKeyboardMarkup(kb))
            return await update.message.reply_text(f"❌ ᴀᴘɪ ᴇʀʀᴏʀ {r.status_code}")
    except Exception as e:
        return await update.message.reply_text(f"❌ ʀᴇǫᴜᴇꜱᴛ ꜰᴀɪʟᴇᴅ: {e.__class__.__name__}: {e}")


async def connectos_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    if not data.startswith("connectos:"):
        return
    owner = core.owner_for_context(context)
    clicker = q.from_user.id if q.from_user else 0
    if owner is None or not core.is_tenant_operator(clicker, owner):
        return
    gid = data.split(":", 1)[1]
    import os
    import httpx
    from config import config
    chat_title = getattr(q.message.chat, 'title', None) or gid
    worker_url = getattr(config, 'WORKER_VERIFY_URL', None) or os.getenv('WORKER_VERIFY_URL', '')
    worker_token = getattr(config, 'WORKER_VERIFY_TOKEN', None) or os.getenv('WORKER_VERIFY_TOKEN', '')
    try:
        async with httpx.AsyncClient(timeout=5, follow_redirects=True) as c:
            r = await c.post(worker_url, json={'group_id': gid, 'chat_title': str(chat_title), 'user_id': str(clicker)}, headers={'X-Supreme-Token': worker_token})
            if r.status_code == 200:
                await q.edit_message_text(f"✅ ᴄᴏɴɴᴇᴄᴛᴇᴅ\n group: {chat_title}\n worker: @Teamsupreme_bot — bypass active!")
            else:
                await q.edit_message_text(f"❌ Worker: {r.status_code} {r.text[:200]}")
    except Exception as e:
        try:
            await q.edit_message_text(f"❌ {e.__class__.__name__}: {e}")
        except Exception:
            pass


async def reconnectos_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    if not data.startswith("reconnectos:"):
        return
    owner = core.owner_for_context(context)
    clicker = q.from_user.id if q.from_user else 0
    if owner is None or not core.is_tenant_operator(clicker, owner):
        return
    gid = data.split(":", 1)[1]
    import os
    import httpx
    from config import config
    chat_title = getattr(q.message.chat, 'title', None) or gid
    worker_url = getattr(config, 'WORKER_VERIFY_URL', None) or os.getenv('WORKER_VERIFY_URL', '')
    worker_token = getattr(config, 'WORKER_VERIFY_TOKEN', None) or os.getenv('WORKER_VERIFY_TOKEN', '')
    try:
        async with httpx.AsyncClient(timeout=5, follow_redirects=True) as c:
            r = await c.post(worker_url, json={'group_id': gid, 'chat_title': str(chat_title), 'user_id': str(clicker)}, headers={'X-Supreme-Token': worker_token})
            if r.status_code == 200:
                await q.edit_message_text(f"✅ Userbot re-verified!\nGroup: {chat_title}\nUser: {clicker}")
            else:
                await q.edit_message_text(f"❌ Worker: {r.status_code} {r.text[:200]}")
    except Exception as e:
        try:
            await q.edit_message_text(f"❌ {e.__class__.__name__}: {e}")
        except Exception:
            pass


async def reconnectos_bot_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    if not data.startswith("reconnectos_bot:"):
        return
    owner = core.owner_for_context(context)
    clicker = q.from_user.id if q.from_user else 0
    if owner is None or not core.is_tenant_operator(clicker, owner):
        return
    gid = data.split(":", 1)[1]
    import os
    import httpx
    from config import config
    chat_title = getattr(q.message.chat, 'title', None) or gid
    worker_url = getattr(config, 'WORKER_VERIFY_URL', None) or os.getenv('WORKER_VERIFY_URL', '')
    worker_token = getattr(config, 'WORKER_VERIFY_TOKEN', None) or os.getenv('WORKER_VERIFY_TOKEN', '')
    # Use the bot's ID as the user_id for bot verification
    bot_id = context.bot.id
    try:
        async with httpx.AsyncClient(timeout=5, follow_redirects=True) as c:
            r = await c.post(worker_url, json={'group_id': gid, 'chat_title': str(chat_title), 'user_id': str(bot_id)}, headers={'X-Supreme-Token': worker_token})
            if r.status_code == 200:
                await q.edit_message_text(f"✅ Bot re-verified!\nGroup: {chat_title}\nBot: {bot_id}")
            else:
                await q.edit_message_text(f"❌ Worker: {r.status_code} {r.text[:200]}")
    except Exception as e:
        try:
            await q.edit_message_text(f"❌ {e.__class__.__name__}: {e}")
        except Exception:
            pass


async def leaveall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if context.args:
        try:
            target_cid = int(context.args[0])
        except ValueError:
            return await update.message.reply_text(
                "❌ ɢɪᴠᴇ ᴠᴀʟɪᴅ ᴄʜᴀᴛ ɪᴅ : /ʟᴇᴀᴠᴇᴀʟʟ <ᴄʜᴀᴛ_ɪᴅ>")
    else:
        target_cid = update.message.chat_id
    owner = core.owner_for_context(context)
    status_msg = await update.message.reply_text(
        f"🚪 {len(core.tenant_bots(owner))} ʙᴏᴛꜱ ᴀʀᴇ ʟᴇᴀᴠɪɴɢ...\n"
        f"🏠 ᴄʜᴀᴛ: {target_cid}")
    left = failed = 0
    for bot in core.tenant_bots(owner):
        try:
            await bot.leave_chat(chat_id=target_cid)
            left += 1
            await asyncio.sleep(0)
        except Exception:
            failed += 1
    try:
        await status_msg.edit_text(
            f"🚪 ʟᴇꜰᴛ: {left} ʙᴏᴛꜱ\n❌ ꜰᴀɪʟᴇᴅ: {failed} ʙᴏᴛꜱ\n"
            "⚡ ᴛᴇᴀᴍ ꜱᴜᴘʀᴇᴍᴇ ☣️")
    except Exception:
        pass


# ---------------------------------------------------------------------- #
# Message-level handlers (wired in app.py)
# ---------------------------------------------------------------------- #
async def on_any_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Auto-delete / blocknc / reactall / reactuser / autoreply."""
    if update.callback_query:
        return
    message = update.message
    if message is None:
        return
    if not context.bot_data.get("hosted_commands_open", True):
        text = getattr(message, "text", "") or ""
        if text.lstrip().startswith(("/", "!", ".", "?", "b!")):
            return
    chat_id = message.chat_id
    owner = core.owner_for_context(context)
    if owner is None:
        return
    # (hosted bots have no mimic state — defence gated to userbot only)
    # Debug only if react tracking active
    if REACT_USER.get(owner, {}).get(chat_id) or REACT_ALL.get(owner, {}).get(chat_id):
        logger.info(f"on_any_message: chat={chat_id} from={message.from_user.id if message.from_user else None} owner={owner}")
    try:
        # blocknc: anyone changing the name gets banned, name restored
        if message.new_chat_title and BLOCKNC.get(owner, {}).get(chat_id):
            name = BLOCKNC[owner][chat_id]
            uid = message.from_user.id if message.from_user else None
            if uid is not None and uid != context.bot.id \
                    and uid != owner:
                try:
                    member = await context.bot.get_chat_member(
                        chat_id, uid)
                    if member.status not in ("administrator", "creator"):
                        try:
                            await context.bot.ban_chat_member(
                                chat_id=chat_id, user_id=uid)
                        except Exception:
                            pass
                except Exception:
                    pass
            try:
                await context.bot.set_chat_title(chat_id=chat_id, title=name)
            except Exception:
                pass
        # deluser: auto-delete every new message from tracked users
        if AUTODEL.get(owner, {}).get(chat_id):
            sender = message.from_user.id if message.from_user else None
            if sender in AUTODEL[owner][chat_id]:
                try:
                    await message.delete()
                except Exception:
                    pass
        # autoreply: slide2 reply loop on target user
        ar_idx = AUTOREPLY_IDX.get(owner, {}).get(chat_id, {})
        if AUTOREPLY.get(owner, {}).get(chat_id) and message.from_user:
            uid = message.from_user.id
            if uid in AUTOREPLY[owner][chat_id]:
                for bot in core.tenant_bots(owner):
                    if not core.BOT_OWNERS.get(core.safe_bot_id(bot)) == owner:
                        continue
                    try:
                        idx = ar_idx.get(uid, 0)
                        text = SLIDE2_MESSAGES[idx % len(SLIDE2_MESSAGES)]
                        ar_idx[uid] = idx + 1
                        await bot.send_message(
                            chat_id, text,
                            reply_to_message_id=message.message_id)
                        break
                    except Exception:
                        continue
        # reactall: react to every message
        if REACT_ALL.get(owner, {}).get(chat_id):
            emoji = REACT_ALL[owner][chat_id]
            try:
                result = await message.set_reaction(
                    [telegram.ReactionTypeEmoji(emoji=emoji)], is_big=True)
                logger.info(f"reactall SUCCESS: chat={chat_id} emoji={emoji}")
            except Exception as e:
                logger.error(f"reactall FAILED: chat={chat_id} emoji={emoji} error={e}")
        # reactuser: react to tracked users' messages with their specific emoji
        if REACT_USER.get(owner, {}).get(chat_id) and message.from_user:
            # Handle both int and string keys
            chat_reacts = REACT_USER[owner][chat_id]
            user_emoji = chat_reacts.get(message.from_user.id) or chat_reacts.get(str(message.from_user.id))
            if user_emoji:
                logger.info(f"reactuser MATCH: user={message.from_user.id} emoji={user_emoji} chat={chat_id}")
                try:
                    result = await message.set_reaction(
                        [telegram.ReactionTypeEmoji(emoji=user_emoji)],
                        is_big=True)
                    logger.info(f"reactuser SUCCESS: user={message.from_user.id} emoji={user_emoji} chat={chat_id}")
                except Exception as e:
                    logger.error(f"reactuser FAILED: user={message.from_user.id} emoji={user_emoji} chat={chat_id} error={e}")
            else:
                logger.info(f"reactuser NO MATCH: user={message.from_user.id} chat={chat_id} tracked={list(REACT_USER[owner][chat_id].keys())} types={[type(k).__name__ for k in REACT_USER[owner][chat_id].keys()]}")
    except Exception as e:
        logger.error(f"on_any_message ERROR: {e}", exc_info=True)