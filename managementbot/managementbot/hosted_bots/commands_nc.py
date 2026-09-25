"""NC-family command handlers for hosted bots (tenanted via core)."""
import asyncio
import logging
from datetime import datetime

from telegram import Update
from telegram.ext import ContextTypes

from hosted_bots import core, loops
from hosted_bots.command_helpers import parse_delay_suffix
from hosted_bots.patterns import (ANIMAL_EMOJIS, CAR_EMOJIS, FOOD_EMOJIS,
                                   GAME_EMOJIS, HAND_EMOJIS, HUMAN_EMOJIS,
                                   KISS_EMOJIS, LOOP_EMOJIS, MOON_EMOJIS,
                                   SYMBOL_LIST, TOOL_EMOJIS,
                                   BENGALI_PATTERNS, BIHARI_PATTERNS,
                                   CHINESE_PATTERNS, ENGLISH_PATTERNS,
                                   HINDINC_PATTERNS, URDU_PATTERNS)

logger = logging.getLogger("supreme.hosted.cmds")


async def guard_operator(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    owner = core.owner_for_context(context)
    if owner is None:
        return False
    if user is None:
        return False
    if not core.is_tenant_operator(user.id, owner):
        return False
    return True


def _locked(update, context) -> bool:
    return context.bot_data.get("gcnclock", False)


def _nc_allowed(update, context) -> bool:
    if _locked(update, context):
        return False
    return True


async def _ack(update, title, text, note="🛑 /stopnc ꜰᴏʀ ꜱᴛᴏᴘ"):
    try:
        await update.message.reply_text(
            f"╭——🔥 {title} 🔥——╮\n"
            f"🩸 ᴛᴇxᴛ : {text}\n"
            f"🤖 ʙᴏᴛꜱ : ᴀʟʟ ʏᴏᴜʀ ʙᴏᴛꜱ\n"
            f"{note}\n"
            "ℹ️ Use /ncstatus to view progress and /stopnc to stop.\n"
            "╰⚡ ᴛᴇᴀᴍ ꜱᴜᴘʀᴇᴍᴇ ☣️——╯")
    except Exception:
        pass


def nc_command(feature, loop_fn, title, usage="/{cmd} <text>"):
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await guard_operator(update, context):
            return
        if not _nc_allowed(update, context):
            return await update.message.reply_text("🔒 ɢᴄ ɴᴄ ʟᴏᴄᴋ ᴀᴄᴛɪᴠᴇ.")
        skip_text = feature in ("ncheart", "timenc", "ncflag", "dotzkeng",
                                "flowernc", "namenc")
        if not context.args and not skip_text:
            return await update.message.reply_text(f"✅ ᴜsᴀɢᴇ: {usage}")
        if skip_text:
            text = " ".join(context.args) or "ᴛᴇʀɪ ᴍᴀᴀ"
        else:
            text = " ".join(context.args)
        text, delay = parse_delay_suffix(text)
        chat_id = update.effective_chat.id
        owner = core.owner_for_context(context)
        
        # Each hosted bot gets its own loop.  start_multi is duplicate-safe
        # because Telegram delivers this same group update to every bot.
        core.start_multi(owner, "nc", chat_id, loop_fn, text, delay or 0.0)
        fn_name = getattr(loop_fn, "__name__", None) or getattr(
            getattr(loop_fn, "func", loop_fn), "__name__", None)
        core.set_meta(owner, chat_id, "nc", fn_name, text)
        core.save_active(owner)
        await _ack(update, title.upper(), text)
        try:
            await update.message.delete()
        except Exception:
            pass
    return handler


async def stopnc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    core.cancel_tasks(owner, "nc", chat_id)
    core.pop_meta(owner, chat_id)
    core.save_active(owner)
    await update.message.reply_text("🛑 ɴᴄ sᴛᴏᴘᴘᴇᴅ ᴏɴ ᴀʟʟ ʏᴏᴜʀ ʙᴏᴛs.")


async def ncstatus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show current NC worker status for this chat."""
    if not await guard_operator(update, context):
        return
    owner = core.owner_for_context(context)
    chat_id = update.effective_chat.id
    info = core.get_nc_status(owner, chat_id)
    if not info:
        return await update.message.reply_text("ℹ️ No active NC worker in this chat.")
    frames = info.get('frames', 0)
    index = info.get('index', 0) or 0
    fn = info.get('fn') or ''
    text = info.get('text') or ''
    last = info.get('last_activity')
    last_str = f" last activity: {round((datetime.now().timestamp() - last), 1)}s ago" if last else ''
    await update.message.reply_text(
        f"⚡ NC status: running\n" 
        f"fn: {fn}\n"
        f"frames: {frames}\n"
        f"current index: {index}\n"
        f"text: {text}\n"
        f"{last_str}\n"
        f"Use /stopnc to stop.")


# ---------------------------------------------------------------------- #
# language NC
# ---------------------------------------------------------------------- #
hindinc = nc_command("hindinc", loops.make_generic_loop(HINDINC_PATTERNS),
                     "ʜɪɴᴅɪ ɴᴄ", "/hindinc <text>")
urdunc = nc_command("urdunc", loops.make_generic_loop(URDU_PATTERNS),
                    "ᴜʀᴅᴜ ɴᴄ", "/urdunc <text>")
bengalnc = nc_command("bengalnc", loops.make_generic_loop(BENGALI_PATTERNS),
                      "ʙᴇɴɢᴀʟ ɴᴄ", "/bengalnc <text>")
biharinc = nc_command("biharinc", loops.make_generic_loop(BIHARI_PATTERNS),
                      "ʙɪʜᴀʀɪ ɴᴄ", "/biharinc <text>")
chinesenc = nc_command("chinesenc", loops.make_generic_loop(CHINESE_PATTERNS),
                       "ᴄʜɪɴᴇsᴇ ɴᴄ", "/chinesenc <text>")
engnc = nc_command("engnc", loops.make_generic_loop(ENGLISH_PATTERNS),
                   "ᴇɴɢʟɪsʜ ɴᴄ", "/engnc <text>")

# ---------------------------------------------------------------------- #
# pattern emoji NC
# ---------------------------------------------------------------------- #
emonc = nc_command("emonc", loops.nc_emoji_loop, "ᴇᴍᴏᴊɪ ɴᴄ", "/emonc <text>")
nc1 = nc_command("nc1", loops.nc1_loop, "ɴᴄ1", "/nc1 <text>")
nc2 = nc_command("nc2", loops.nc2_loop, "ɴᴄ2", "/nc2 <text>")
nc3 = nc_command("nc3", loops.nc3_loop, "ɴᴄ3", "/nc3 <text>")
nc4 = nc_command("nc4", loops.nc4_loop, "ɴᴄ4", "/nc4 <text>")
nc5 = nc_command("nc5", loops.nc5_loop, "ɴᴄ5", "/nc5 <text>")
knc = nc_command("knc", loops.knc_loop, "ᴋɴᴄ", "/knc <text>")
anc = nc_command("anc", loops.anc_loop, "ᴀɴᴄ", "/anc <text>")
fnc = nc_command("fnc", loops.fnc_loop, "ғɴᴄ", "/fnc <text>")

# ---------------------------------------------------------------------- #
# NC mode 2
# ---------------------------------------------------------------------- #
ncheart = nc_command("ncheart", loops.ncheart_loop,
                     "ʀᴀɴɢʙᴇʀᴀɴɢɪ ɴᴄ", "/ncheart")
ncflag = nc_command("ncflag", loops.ncflag_loop,
                    "ɴᴄ ғʟᴀɢ", "/ncflag")
dotzkeng = nc_command("dotzkeng", loops.dotzkeng_loop,
                      "ᴅᴏᴛᴢᴋᴇɴɢ", "/dotzkeng")
timenc = nc_command("timenc", loops.timenc_loop,
                    "ᴛɪᴍᴇ ɴᴄ", "/timenc")
flowernc = nc_command("flowernc", loops.flowernc_loop,
                      "ғʟᴏᴡᴇʀ ɴᴄ", "/flowernc")
namenc = nc_command("namenc", loops.namenc_loop,
                    "ɴᴀᴍᴇ ɴᴄ", "/namenc")
nccurly = nc_command("nccurly", loops.wizard_loop, "ᴄᴜʀʟʏ ɴᴄ", "/nccurly <text>")
wizard = nc_command("wizard", loops.wizard_loop, "ᴡɪᴢᴀʀᴅ", "/wizard <text>")
whitenc = nc_command("whitenc", loops.white_loop, "ᴡʜɪᴛᴇ ɴᴄ", "/whitenc <text>")
blacknc = nc_command("blacknc", loops.black_loop, "ʙʟᴀᴄᴋ ɴᴄ", "/blacknc <text>")
flagemo = nc_command("flagemo", loops.flag_loop, "ғʟᴀɢ ᴇᴍᴏ", "/flagemo <text>")
firenc = nc_command("firenc", loops.fire_loop, "ғɪʀᴇ ɴᴄ", "/firenc <text>")
hotnc = nc_command("hotnc", loops.fire_loop, "ʜᴏᴛ ɴᴄ", "/hotnc <text>")
waternc = nc_command("waternc", loops.water_loop, "ᴡᴀᴛᴇʀ ɴᴄ", "/waternc <text>")
lavanc = nc_command("lavanc", loops.lava_loop, "ʟᴀᴠᴀ ɴᴄ", "/lavanc <text>")
hellnc = nc_command("hellnc", loops.hell_loop, "ʜᴇʟʟ ɴᴄ", "/hellnc <text>")
symbolnc = nc_command("symbolnc", loops.make_wrap_loop(SYMBOL_LIST),
                      "sʏᴍʙᴏʟ ɴᴄ", "/symbolnc <text>")
flagncnc = nc_command("flagncnc", loops.make_emoji_loop(
    "⊱🩵⊰{text}⊱🩵⊰", ["🩵"]), "ғʟᴀɢ ɴᴄ", "/flagncnc <text>")
gamenc = nc_command("gamenc", loops.make_wrap_loop(GAME_EMOJIS),
                    "ɢᴀᴍᴇ ɴᴄ", "/gamenc <text>")
toolnc = nc_command("toolnc", loops.make_wrap_loop(TOOL_EMOJIS),
                    "ᴛᴏᴏʟ ɴᴄ", "/toolnc <text>")
loopnc = nc_command("loopnc", loops.make_wrap_loop(LOOP_EMOJIS),
                    "ʟᴏᴏᴘ ɴᴄ", "/loopnc <text>")
carnc = nc_command("carnc", loops.make_wrap_loop(CAR_EMOJIS),
                   "ᴄᴀʀ ɴᴄ", "/carnc <text>")
handnc = nc_command("handnc", loops.make_wrap_loop(HAND_EMOJIS),
                    "ʜᴀɴᴅ ɴᴄ", "/handnc <text>")
humannc = nc_command("humannc", loops.make_wrap_loop(HUMAN_EMOJIS),
                     "ʜᴜᴍᴀɴ ɴᴄ", "/humannc <text>")
moonnc = nc_command("moonnc", loops.make_wrap_loop(MOON_EMOJIS),
                    "ᴍᴏᴏɴ ɴᴄ", "/moonnc <text>")
kissnc = nc_command("kissnc", loops.make_wrap_loop(KISS_EMOJIS),
                    "ᴋɪss ɴᴄ", "/kissnc <text>")
foodnc = nc_command("foodnc", loops.make_wrap_loop(FOOD_EMOJIS),
                    "ғᴏᴏᴅ ɴᴄ", "/foodnc <text>")
animalnc = nc_command("animalnc", loops.make_wrap_loop(ANIMAL_EMOJIS),
                      "ᴀɴɪᴍᴀʟ ɴᴄ", "/animalnc <text>")

# ---------------------------------------------------------------------- #
# goodncraid: cycles goodncraid texts on ALL tenant bots
# ---------------------------------------------------------------------- #
async def goodncraid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not _nc_allowed(update, context):
        return await update.message.reply_text("🔒 ɢᴄ ɴᴄ ʟᴏᴄᴋ ᴀᴄᴛɪᴠᴇ.")
    chat_id = update.effective_chat.id
    owner = core.owner_for_context(context)
    from hosted_bots.patterns import GOODNCRAID_TEXTS
    core.set_meta(owner, chat_id, "nc", "goodncraid_loop", "ꜱᴜᴘʀᴇᴍᴇ")
    core.start_multi(owner, "nc", chat_id, loops.make_wrap_loop(GOODNCRAID_TEXTS),
                     "ꜱᴜᴘʀᴇᴍᴇ")
    core.save_active(owner)
    await _ack(update, "ɢᴏᴏᴅ ɴᴄ ʀᴀɪᴅ", "ꜱᴜᴘʀᴇᴍᴇ")
    try:
        await update.message.delete()
    except Exception:
        pass


# ---------------------------------------------------------------------- #
# mync: custom NC with per-frame patterns from 1..10
# ---------------------------------------------------------------------- #
async def mync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_operator(update, context):
        return
    if not _nc_allowed(update, context):
        return await update.message.reply_text("🔒 ɢᴄ ɴᴄ ʟᴏᴄᴋ ᴀᴄᴛɪᴠᴇ.")
    chat_id = update.effective_chat.id
    owner = core.owner_for_context(context)
    cores = list(core.tenant_bots(owner))
    if not cores:
        return await update.message.reply_text("❌ ɴᴏ ʙᴏᴛs.")
    cfg = update.message.reply_to_message
    text = " ".join(context.args) or (cfg.text or "ᴛᴇʀɪ ᴍᴀᴀ" if cfg else "ᴛᴇʀɪ ᴍᴀᴀ")
    text, delay = parse_delay_suffix(text)
    from hosted_bots.patterns import CUSTOM_NC_FRAMES
    frames = [f.format(text=text) for f in CUSTOM_NC_FRAMES]
    core.set_meta(owner, chat_id, "nc", "nc_master_loop", text)
    core.start_multi(owner, "nc", chat_id, loops.nc_master_loop, frames,
                     delay or 0.0)
    core.save_active(owner)
    await _ack(update, "ᴍʏ ɴᴄ", text)
    try:
        await update.message.delete()
    except Exception:
        pass