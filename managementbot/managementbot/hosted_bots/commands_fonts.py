"""Font system for hosted bots.

Commands:
    !fontsetup        — inline keyboard: tap a font to set it (per user)
    !fontall <N>      — set font N for ALL of the tenant's hosted bots
    !ft <N> <text>    — convert <text> to font N and reply (text only)
    !fontrestore      — back to default (no font)

Per-user fonts are stored in core.TENANT_FONTS, the tenant-wide font in
core.TENANT_FONT_ALL. Every bot.send_message for that tenant is patched to
render text in the resolved font.
"""
import asyncio
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from hosted_bots import core
from modules.fonts import get_font_list, convert_text, is_valid_font

logger = logging.getLogger("supreme.hosted.fonts")

# When set, the send patch must NOT convert text (font command UX stays
# readable + samples are already converted). Module-global is fine because
# every send goes through the same event loop.
_NO_FONT = {"active": 0}


class _no_font_ctx:
    def __enter__(self):
        _NO_FONT["active"] += 1

    def __exit__(self, *exc):
        _NO_FONT["active"] -= 1


def resolve_font(owner_id: int, chat_id) -> int:
    """Font for a tenant's bot sending into a chat."""
    try:
        uid = int(chat_id)
    except (TypeError, ValueError):
        uid = 0
    if owner_id in core.TENANT_FONT_ALL and core.TENANT_FONT_ALL[owner_id]:
        return core.TENANT_FONT_ALL[owner_id]
    per_user = core.TENANT_FONTS.get(owner_id, {})
    if uid in per_user:
        return per_user[uid]
    return 0


def patch_bot_font(bot, owner_id: int):
    """Wrap this bot's send_message so every outgoing text is fonted for the
    tenant. Called from core.register_bot (once per bot)."""
    try:
        orig = bot.send_message
    except Exception:
        return
    if getattr(orig, "_font_wrapped", False):
        return

    async def send_message(chat_id, text=None, **kwargs):
        if isinstance(text, str) and not _NO_FONT["active"]:
            text = convert_text(text, resolve_font(owner_id, chat_id))
        result = await orig(chat_id, text, **kwargs)
        try:
            core.track_bot_message(owner_id, chat_id, result.message_id)
        except Exception:
            pass
        return result

    send_message._font_wrapped = True
    bot.send_message = send_message


def _font_keyboard():
    rows, row = [], []
    for fid, name, sample in get_font_list():
        label = sample  # up to 10 chars rendered in each font
        row.append(InlineKeyboardButton(label, callback_data=f"font:{fid}"))
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


async def fontsetup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_font_operator(update, context):
        return
    try:
        with _no_font_ctx():
            await update.message.reply_text(
                "🎨 ᴄʜᴏᴏꜱᴇ ʏᴏᴜʀ ꜰᴏɴᴛ\n"
                "👇 ᴛᴀᴘ ᴛʜᴇ ʙᴜᴛᴛᴏɴ ᴡʜᴏꜱᴇ ꜱᴛʏʟᴇ ʏᴏᴜ ʟɪᴋᴇ",
                reply_markup=_font_keyboard(),
                parse_mode="HTML")
    except Exception:
        pass


async def font_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    owner = core.owner_for_context(context)
    user = query.from_user
    try:
        fid = int(query.data.split(":", 1)[1])
    except (ValueError, IndexError):
        fid = 0
    if owner is None or user is None or not core.is_tenant_operator(user.id, owner):
        try:
            await query.answer("ꜱᴇᴛᴜᴘ ꜱᴇᴛ! ❌ ɴᴏᴛ ʏᴏᴜʀ ʙᴏᴛ", show_alert=True)
        except Exception:
            pass
        return
    if is_valid_font(fid):
        core.TENANT_FONTS.setdefault(owner, {})[user.id] = fid
        name = core_tenant_font_name(fid)
        try:
            await query.answer(f"✅ ꜰᴏɴᴛ ꜱᴇᴛ : {name}", show_alert=False)
            await query.edit_message_text(
                f"✅ ꜰᴏɴᴛ ꜱᴇᴛ : {name}\n{convert_text('Team Supreme', fid)}")
        except Exception:
            pass
    else:
        try:
            await query.answer("ɪɴᴠᴀʟɪᴅ ꜰᴏɴᴛ", show_alert=True)
        except Exception:
            pass


async def fontall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_font_operator(update, context):
        return
    if not context.args:
        fid = core.TENANT_FONT_ALL.get(core.owner_for_context(context), 0)
        name = core_tenant_font_name(fid)
        return await update.message.reply_text(
            f"🎨 ᴀʟʟ ʙᴏᴛ ꜰᴏɴᴛ : {name}\n"
            "ᴜꜱᴀɢᴇ : !fontall <1-10>")
    try:
        fid = int(context.args[0])
    except ValueError:
        return await update.message.reply_text("ɪɴᴠᴀʟɪᴅ ɴᴜᴍʙᴇʀ")
    if not is_valid_font(fid):
        return await update.message.reply_text("ꜰᴏɴᴛ ʀᴀɴɢᴇ : 1-10")
    owner = core.owner_for_context(context)
    core.TENANT_FONT_ALL[owner] = fid
    name = core_tenant_font_name(fid)
    with _no_font_ctx():
        await update.message.reply_text(
            f"✅ ᴀʟʟ ʙᴏᴛꜱ ꜰᴏɴᴛ ꜱᴇᴛ : {name}\n"
            f"{convert_text('Team Supreme', fid)}")


async def ft(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """!ft <N> <text> — reply with the converted text ONLY."""
    if not await guard_font_operator(update, context):
        return
    if len(context.args) < 2:
        return await update.message.reply_text("ᴜꜱᴀɢᴇ : !ft <1-10> <ᴛᴇxᴛ>")
    try:
        fid = int(context.args[0])
    except ValueError:
        return await update.message.reply_text("ɪɴᴠᴀʟɪᴅ ɴᴜᴍʙᴇʀ")
    if not is_valid_font(fid):
        return await update.message.reply_text("ꜰᴏɴᴛ ʀᴀɴɢᴇ : 1-10")
    text = " ".join(context.args[1:])
    converted = convert_text(text, fid)
    with _no_font_ctx():
        await update.message.reply_text(converted)


async def fontrestore(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard_font_operator(update, context):
        return
    owner = core.owner_for_context(context)
    user = update.effective_user
    if owner in core.TENANT_FONTS:
        core.TENANT_FONTS[owner].pop(user.id, None)
    core.TENANT_FONT_ALL.pop(owner, None)
    with _no_font_ctx():
        await update.message.reply_text("♻️ ꜰᴏɴᴛ ʀᴇꜱᴛᴏʀᴇᴅ ᴛᴏ ᴅᴇꜰᴀᴜʟᴛ")


async def guard_font_operator(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from hosted_bots.commands_nc import guard_operator
    return await guard_operator(update, context)


def core_tenant_font_name(fid) -> str:
    from modules.fonts import get_font_name
    return get_font_name(fid or 0)