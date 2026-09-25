"""Fast reply utilities shared by connected userbots."""
import asyncio
import os
import tempfile
import textwrap

from telethon import events
from telethon.tl.types import DocumentAttributeSticker, InputStickerSetEmpty

from modules.helpers import is_owner_event, pat, run_owner_cmd


def _render_text(path: str, text: str):
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.load_default()
    lines = textwrap.wrap(text.strip(), width=28)[:8] or [" "]
    widths = [ImageDraw.Draw(Image.new("RGB", (1, 1))).textbbox(
        (0, 0), line, font=font)[2] for line in lines]
    width = min(512, max(256, max(widths, default=256) + 48))
    height = max(256, len(lines) * 32 + 48)
    image = Image.new("RGBA", (width, height), (24, 24, 32, 255))
    draw = ImageDraw.Draw(image)
    y = (height - len(lines) * 32) // 2
    for line in lines:
        box = draw.textbbox((0, 0), line, font=font)
        draw.text(((width - (box[2] - box[0])) // 2, y),
                  line, fill=(255, 255, 255, 255), font=font)
        y += 32
    image.save(path, "WEBP", lossless=True, method=6)


async def _make_sticker(inst, reply):
    with tempfile.NamedTemporaryFile(
            prefix="supreme_sticker_", suffix=".webp",
            dir=inst.temp_dir, delete=False) as f:
        path = f.name
    try:
        if getattr(reply, "photo", None):
            source = await reply.download_media(file=path)
            if source:
                await asyncio.to_thread(_convert_webp, source, path)
            else:
                return None
        else:
            text = (getattr(reply, "raw_text", None)
                    or getattr(reply, "text", None) or "").strip()
            if not text:
                return None
            await asyncio.to_thread(_render_text, path, text)
        return path
    except Exception:
        try:
            os.remove(path)
        except OSError:
            pass
        return None


def _convert_webp(source, target):
    from PIL import Image
    image = Image.open(source).convert("RGBA")
    image.thumbnail((512, 512))
    image.save(target, "WEBP", lossless=True, method=6)


async def register(inst):
    client = inst.client

    async def cmd_st(inst_, event):
        if not event.is_reply:
            return await event.respond("❌ Reply to a text or photo message.")
        reply = await event.get_reply_message()
        path = await _make_sticker(inst_, reply)
        if not path:
            return await event.respond("❌ This message cannot be converted.")
        try:
            await client.send_file(
                event.chat_id, path, reply_to=event.id, force_document=False,
                attributes=[DocumentAttributeSticker(
                    alt="✨", stickerset=InputStickerSetEmpty())])
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    @client.on(events.NewMessage(outgoing=True, pattern=pat("st")))
    async def _st(event):
        if is_owner_event(event, inst.owner_id):
            await run_owner_cmd(inst, event, cmd_st)
