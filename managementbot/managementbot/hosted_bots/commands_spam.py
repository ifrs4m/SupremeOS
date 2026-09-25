"""Spam / slide / raid / photos commands for hosted bots."""
import asyncio

from telegram import Update
from telegram.ext import ContextTypes

from hosted_bots import core, loops
from hosted_bots.command_helpers import parse_delay_suffix
from hosted_bots.commands_nc import guard_operator


async def _tier_gate(owner_id, update) -> bool:
    if core.tenant_premium(owner_id):
        return True
    try:
        await update.message.reply_text(
            "💎 ᴘʀᴇᴍɪᴜᴍ ғᴇᴀᴛᴜʀᴇ — ᴜᴘɢʀᴀᴅᴇ ʀᴇϙᴜɪʀᴇᴅ")
    except Exception:
        pass
    return False


def _spam_cmd(feature, loop_fn, label, premium=False):
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await guard_operator(update, context):
            return
        owner = core.owner_for_context(context)
        if premium and not await _tier_gate(owner, update):
            return
        if not context.args:
            return await update.message.reply_text(
                f"❌ ᴜsᴀɢᴇ: /{label} <ᴛᴇxᴛ>")
        text, delay = parse_delay_suffix(" ".join(context.args))
        if not text:
            return await update.message.reply_text(
                f"❌ ᴜsᴀɢᴇ: /{label} <ᴛᴇxᴛ>")
        chat_id = update.effective_chat.id
        
        core.start_multi(owner, feature, chat_id, loop_fn, text, delay or 0.0)
        core.set_meta(owner, chat_id, feature, loop_fn.__name__, text)
        core.save_active(owner)
        await update.message.reply_text(
            "╭——🔥 ᴛᴇᴀᴍ ꜱᴜᴘʀᴇᴍᴇ "
            f"{label.upper()} ᴀᴄᴛɪᴠᴇ 🔥——╮\n"
            f"📝 ᴛᴇxᴛ : {text}\n"
            "🤖 ʙᴏᴛꜱ : ᴀʟʟ ʏᴏᴜʀ ʙᴏᴛꜱ\n"
            f"🛑 /{'stopslide' if feature == 'slide' else 'stopspam'} ꜱᴛᴏᴘ\n"
            "╰⚡ ᴛᴇᴀᴍ ꜱᴜᴘʀᴇᴍᴇ ☣️——╯")
    return handler


spam1 = _spam_cmd("spam", loops.spam1_loop, "spam1")
spam2 = _spam_cmd("spam", loops.spam2_loop, "spam2")
spam3 = _spam_cmd("spam", loops.spam3_loop, "spam3")
spam4 = _spam_cmd("spam", loops.spam4_loop, "spam4")
raidspam = _spam_cmd("raid", loops.raid_spam_loop, "raidspam")


async def stopraidspam(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    core.cancel_tasks(owner, "raid", chat_id)
    core.pop_meta(owner, chat_id)
    core.save_active(owner)
    await update.message.reply_text("🛑 ʀᴀɪᴅ sᴘᴀᴍ sᴛᴏᴘᴘᴇᴅ.")


async def stopspam(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    for f in ("spam", "slide", "raid", "pic"):
        core.cancel_tasks(owner, f, chat_id)
    core.pop_meta(owner, chat_id)
    core.save_active(owner)
    await update.message.reply_text("🛑 ᴀʟʟ sᴘᴀᴍ ᴛʏᴘᴇs sᴛᴏᴘᴘᴇᴅ.")


async def myspam(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    reply = update.message.reply_to_message
    if reply is None or not reply.text:
        return await update.message.reply_text(
            "❌ ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴍᴇssᴀɢᴇ ᴛᴏ sᴘᴀᴍ ɪᴛs ᴛᴇxᴛ")
    chat_id = update.effective_chat.id
    
    text = reply.text
    text, delay = parse_delay_suffix(text)
    core.start_multi(owner, "spam", chat_id, loops.single_spam_loop, text,
                     delay or 0.0)
    core.set_meta(owner, chat_id, "spam", "single_spam_loop", text)
    core.save_active(owner)
    await update.message.reply_text("⚡ ᴍʏ sᴘᴀᴍ ᴀᴄᴛɪᴠᴇ.")


def _reply_media(update, allowed_types):
    reply = update.message.reply_to_message
    if reply is None:
        return None
    for t in allowed_types:
        obj = getattr(reply, t, None)
        if obj:
            return obj
    return None


async def picspam(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    photo = _reply_media(update, ("photo",))
    if photo is None and context.args:
        photo = context.args[0]
    if photo is None:
        return await update.message.reply_text(
            "❌ ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴘʜᴏᴛᴏ ᴏʀ ᴘᴀss file_id")
    file_id = photo.file_id if hasattr(photo, "file_id") else photo
    chat_id = update.effective_chat.id
    
    core.start_multi(owner, "pic", chat_id, loops.pic_spam_loop, file_id)
    core.save_active(owner)
    await update.message.reply_text("📸 ᴘɪᴄ sᴘᴀᴍ ᴀᴄᴛɪᴠᴇ.")


async def stoppicspam(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    core.cancel_tasks(owner, "pic", update.effective_chat.id)
    core.save_active(owner)
    await update.message.reply_text("🛑 ᴘɪᴄ sᴘᴀᴍ sᴛᴏᴘᴘᴇᴅ.")


# ---------------------------------------------------------------------- #
# slides (reply-based; premium)
# ---------------------------------------------------------------------- #
async def slide1(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    if not await _tier_gate(owner, update):
        return
    reply = update.message.reply_to_message
    if reply is None:
        return await update.message.reply_text(
            "❌ ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴍᴇssᴀɢᴇ ᴛᴏ ꜱᴛᴀʀᴛ ꜱʟɪᴅᴇ1")
    chat_id = update.effective_chat.id
    
    core.start_multi(owner, "slide", chat_id, loops.slide1_loop,
                     reply.message_id)
    core.save_active(owner)
    await update.message.reply_text(
        "╭——🌀 ꜱʟɪᴅᴇ1 ᴀᴄᴛɪᴠᴇ 🌀——╮\n"
        "🛑 /stopslide ꜰᴏʀ ꜱᴛᴏᴘ\n╰⚡ ᴛᴇᴀᴍ ꜱᴜᴘʀᴇᴍᴇ ☣️——╯")


async def slide2(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    if not await _tier_gate(owner, update):
        return
    reply = update.message.reply_to_message
    if reply is None:
        return await update.message.reply_text(
            "❌ ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴍᴇssᴀɢᴇ ᴛᴏ ꜱᴛᴀʀᴛ ꜱʟɪᴅᴇ2")
    chat_id = update.effective_chat.id
    
    core.start_multi(owner, "slide", chat_id, loops.slide2_loop,
                     reply.message_id)
    core.save_active(owner)
    await update.message.reply_text(
        "╭——💫 ꜱʟɪᴅᴇ2 ᴀᴄᴛɪᴠᴇ 💫——╮\n"
        "🛑 /stopslide ꜰᴏʀ ꜱᴛᴏᴘ\n╰⚡ ᴛᴇᴀᴍ ꜱᴜᴘʀᴇᴍᴇ ☣️——╯")


async def slide3(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    if not await _tier_gate(owner, update):
        return
    reply = update.message.reply_to_message
    if reply is None:
        return await update.message.reply_text(
            "❌ ʀᴇᴘʟʏ ᴛᴏ ᴀ ᴍᴇssᴀɢᴇ ᴛᴏ ꜱᴛᴀʀᴛ ꜱʟɪᴅᴇ3")
    text = " ".join(context.args)
    text, delay = parse_delay_suffix(text)
    chat_id = update.effective_chat.id
    
    core.start_multi(owner, "slide", chat_id, loops.slide3_loop,
                     reply.message_id, text, delay or 0.0)
    core.save_active(owner)
    await update.message.reply_text(
        "╭——🌟 ꜱʟɪᴅᴇ3 ᴀᴄᴛɪᴠᴇ 🌟——╮\n"
        "🛑 /stopslide ꜰᴏʀ ꜱᴛᴏᴘ\n╰⚡ ᴛᴇᴀᴍ ꜱᴜᴘʀᴇᴍᴇ ☣️——╯")


async def stopslide(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    core.cancel_tasks(owner, "slide", update.effective_chat.id)
    core.save_active(owner)
    await update.message.reply_text("🛑 ꜱʟɪᴅᴇ ꜱᴛᴏᴘᴘᴇᴅ.")