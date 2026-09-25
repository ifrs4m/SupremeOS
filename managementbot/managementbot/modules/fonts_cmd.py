"""User-selectable font system for the userbot (owner-scoped).

Commands:
    !fontsetup        — list all 10 fonts with live samples
    !font<N>          — set font N (1..10) for this account
    !ft <N> <text>    — convert <text> to font N, reply converted text only
    !fontrestore      — back to default (no font)
    !fonton <N>       — every non-command msg you type gets edited instantly
                         into font N (DM/group). !fontoff disables it.

The active font (per account) is applied inside ``patch_client_font``, a
lightweight wrapper on client.send_message AND client.edit_message, so
EVERY outgoing message is fonted — fresh sends, loop spam, and the in-place
confirmations / !help / status / UI outputs the command system edits — without
callers changing anything.
"""
import asyncio
import contextvars
import re

from telethon import events

from modules import fonts as F
from modules.helpers import (_track_bg, is_owner_event, parse_duration_ms,
                             pat, pat_args, run_owner_cmd)

_NO_FONT = contextvars.ContextVar("supreme_no_font", default=0)


class _no_font_ctx:
    def __enter__(self):
        self._token = _NO_FONT.set(_NO_FONT.get() + 1)

    def __exit__(self, *exc):
        _NO_FONT.reset(self._token)


def _fontable(inst, text, kwargs):
    """Convert outgoing text to the owner's active font.

    Returns ``(text, kwargs)``. HTML-marked messages are flattened (tags
    stripped + entities unescaped) so the styled font still displays instead
    of throwing a parse error; entity-based sends (tagall etc.) are left
    untouched so their offsets stay valid.
    """
    if not isinstance(text, str):
        return text, kwargs
    if kwargs.get("entities") is not None:
        return text, kwargs
    kwargs = dict(kwargs)
    from modules.helpers import clean_ui_text
    text = clean_ui_text(text)
    if kwargs.get("parse_mode") is None and (
            "**" in text or "__" in text or "~~" in text):
        from modules.helpers import render_md
        text = render_md(text)
        kwargs["parse_mode"] = "md"
    if _NO_FONT.get():
        return text, kwargs
    try:
        fid = inst.state.get_font(inst.owner_id) if inst.state else 0
    except Exception:
        fid = 0
    if not fid:
        return text, kwargs
    pm = kwargs.get("parse_mode")
    if pm is not None and "html" in str(pm).lower():
        import html as _html
        import re as _re
        plain = _html.unescape(_re.sub(r"<[^>]*>", "", text))
        kwargs = dict(kwargs)
        kwargs.pop("parse_mode", None)
        kwargs.pop("entities", None)
        return F.convert_text(plain, fid), kwargs
    return F.convert_text(text, fid), kwargs


def _mark_sent(inst, m):
    try:
        mid = getattr(m, "id", None)
        if mid is not None:
            own = getattr(inst, "_own_sent", None)
            if own is None:
                own = inst._own_sent = set()
            own.add(mid)
            if len(own) > 500:
                inst._own_sent = set(list(own)[-500:])
    except Exception:
        pass


def _wrap_font_method(client, inst, attr):
    """Wrap one client method (send_message / edit_message) so its text is
    rendered in the owner's font. Idempotent per method."""
    orig = getattr(client, attr, None)
    if orig is None:
        return None
    if getattr(orig, "_supreme_font_wrapped", False):
        return getattr(client, "_supreme_raw_send", orig)
    if attr == "send_message":
        async def wrapper(entity, text="", **kwargs):
            _text, _kwargs = _fontable(inst, text, kwargs)
            m = await orig(entity, _text, **_kwargs)
            _mark_sent(inst, m)
            return m
    else:
        async def wrapper(entity, message, text="", **kwargs):
            _text, _kwargs = _fontable(inst, text, kwargs)
            m = await orig(entity, message, _text, **_kwargs)
            _mark_sent(inst, m)
            return m
    wrapper._supreme_font_wrapped = True
    setattr(client, attr, wrapper)
    return orig


def patch_client_font(client, inst):
    """Wrap client.send_message AND client.edit_message so every outgoing
    message — fresh sends, loop spam, AND the in-place confirmations the
    command system sends (❌/ℹ️ acks, !help, status, UI feedback) — is
    rendered in the owner's font. `_supreme_raw_send` stays available for
    sends that must bypass the font (entity-based tagall, broadcast)."""
    orig_send = _wrap_font_method(client, inst, "send_message")
    _wrap_font_method(client, inst, "edit_message")
    if orig_send is not None:
        client._supreme_raw_send = orig_send


def _extract_font_id(raw) -> int:
    m = re.search(r"font(\d+)", (raw or "").lower())
    if not m:
        return 0
    try:
        return int(m.group(1))
    except ValueError:
        return 0


def _ev_text(event) -> str:
    msg = getattr(event, "message", None)
    if msg is not None and getattr(msg, "text", None) is not None:
        return msg.text
    return getattr(event, "text", "") or ""


async def _cmd_fontsetup(inst, event):
    lines = ["🎨 ꜰᴏɴᴛ ꜱʏꜱᴛᴇᴍ — 10 ꜰᴏɴᴛꜱ",
             "ᴛᴀᴘ ᴘᴇʀ ꜰᴏɴᴛ 괄ᴋ ʜᴏ ᴊᴀʏᴇɢᴀ:"]
    for fid, name, sample in F.get_font_list():
        lines.append(f"\n`{fid}. {name}`\n{sample}")
    lines.append("\n`!font<number>` ᴘᴇʀ ꜱᴇᴛ ᴋᴀʀᴏ")
    lines.append("`!ft <no> <text>` ꜱᴇ ᴋᴏɪ ʙʜɪ ᴛᴇxᴛ ᴄᴏɴᴠᴇʀᴛ ᴋᴀʀᴏ")
    lines.append("`!fontrestore` ꜱᴇ ᴅᴇꜰᴀᴜʟᴛ ᴘᴇʀ ᴡᴀᴘꜱ ᴊᴀᴏ")
    lines.append("`!fonton <1-10>` — har non-command msg instantly us font me edit")
    lines.append("`!fontoff` — band karo")
    with _no_font_ctx():
        await event.respond("\n".join(lines))


async def _cmd_setfont(inst, event):
    raw = _ev_text(event)
    fid = _extract_font_id(raw)
    if not F.is_valid_font(fid):
        return await event.respond("❌ ꜰᴏɴᴛ ʀᴀɴɢᴇ : 1-10")
    inst.state.set_font(inst.owner_id, fid)
    name = F.get_font_name(fid)
    sample = F.convert_text("Team Supreme", fid)
    with _no_font_ctx():
        await event.respond(
            f"✅ ꜰᴏɴᴛ : `{name}` ꜱᴇᴛ\n"
            f"ᴀʙ ꜱᴀʀɪ ᴍꜱɢꜱ ɪꜱ ꜰᴏɴᴛ ᴍᴇ ɴᴋʜᴇʟᴇɴɢɪ:\n{sample}")


async def _cmd_ft(inst, event):
    raw = (_ev_text(event) or "").split()
    if len(raw) < 3:
        return await event.respond("ᴜꜱᴀɢᴇ : `!ft <1-10> <text>`")
    try:
        fid = int(raw[1])
    except ValueError:
        return await event.respond("❌ ꜰᴏɴᴛ ʀᴀɴɢᴇ : 1-10")
    if not F.is_valid_font(fid):
        return await event.respond("❌ ꜰᴏɴᴛ ʀᴀɴɢᴇ : 1-10")
    text = " ".join(raw[2:])
    with _no_font_ctx():
        await event.respond(F.convert_text(text, fid))


async def _cmd_fontrestore(inst, event):
    inst.state.set_font(inst.owner_id, 0)
    with _no_font_ctx():
        await event.respond("♻️ ꜰᴏɴᴛ ʀᴇꜱᴛᴏʀᴇᴅ ᴛᴏ ᴅᴇꜰᴀᴜʟᴛ")


# ---------------------------------------------------------------------- #
# !fonton <N> / !fontoff — instant edit of every non-command outgoing msg
# ---------------------------------------------------------------------- #
async def _cmd_fonton(inst, event):
    raw = (_ev_text(event) or "").split()
    if len(raw) < 2:
        return await event.respond("ᴜꜱᴀɢᴇ : `!fonton <1-10>`")
    try:
        fid = int(raw[1])
    except ValueError:
        return await event.respond("❌ ꜰᴏɴᴛ ʀᴀɴɢᴇ : 1-10")
    if not F.is_valid_font(fid):
        return await event.respond("❌ ꜰᴏɴᴛ ʀᴀɴɢᴇ : 1-10")
    inst.state.set_autofont(inst.owner_id, fid)
    name = F.get_font_name(fid)
    sample = F.convert_text("Team Supreme", fid)
    with _no_font_ctx():
        await event.respond(
            f"✅ ᴀᴜᴛᴏꜰᴏɴᴛ ᴏɴ : `{name}`\n"
            f"ᴀʙ ʜᴀʀ ɴᴏɴ-ᴄᴏᴍᴍᴀɴᴅ ᴍꜱɢ (dm/gc) ɪꜱ ꜰᴏɴᴛ ᴍᴇ ᴇᴅɪᴛ ʜᴏɢɪ:\n"
            f"{sample}\n`!fontoff` ꜱᴇ ʙᴀɴᴅ.")


async def _cmd_fontoff(inst, event):
    inst.state.set_autofont(inst.owner_id, 0)
    with _no_font_ctx():
        await event.respond("✅ ᴀᴜᴛᴏꜰᴏɴᴛ ᴏꜰꜰ")


def _parse_msg_flags(text):
    """Trailing flags on a plain (non-command) message. Returns
    (clean_text, flags). `-d`/`-r` delete the msg, `-t <dur>` schedules
    auto-delete, `-q` just silences (no-op for a plain message)."""
    toks = (text or "").split()
    flags = {"delete": False, "silent": False, "t_ms": 0}
    while toks:
        t = toks[-1].lower()
        if t in ("-d", "-delete"):
            flags["delete"] = True
            toks.pop()
            continue
        if t == "-r":
            flags["delete"] = True
            flags["silent"] = True
            toks.pop()
            continue
        if t == "-q":
            flags["silent"] = True
            toks.pop()
            continue
        if t == "-t" and len(toks) >= 2:
            flags["t_ms"] = parse_duration_ms(toks[-1])
            toks.pop()
            toks.pop()
            continue
        break
    return " ".join(toks), flags


async def _msg_event_delete(m, ms):
    try:
        await asyncio.sleep(ms / 1000)
        await m.delete()
    except Exception:
        pass


async def _autofont_apply(inst, event):
    """Edit non-command outgoing messages into the owner's auto-font
    instantly (!fonton N ONLY — your own typed msgs stay normal until
    !fonton is turned on; plain !fontN only font-ises the userbot's own
    outputs). Also honors plain-message flags: -d/-r (delete), -t <dur>
    (auto-delete after time)."""
    if not is_owner_event(event, inst.owner_id):
        return
    if _NO_FONT.get():
        return
    fid = inst.state.get_autofont(inst.owner_id) if inst.state else 0
    if not fid:
        return
    text = _ev_text(event)
    if not text or text[0] in ("!", "/", "."):
        return
    try:
        msg = getattr(event, "message", None)
        mid = getattr(msg, "id", None) or getattr(event, "id", None)
        own = getattr(inst, "_own_sent", None)
        if own and mid in own:
            return
    except Exception:
        pass
    clean, mfl = _parse_msg_flags(text)
    base = F.convert_text(clean, fid) if clean else clean
    if mfl["delete"]:
        try:
            await event.delete()
        except Exception:
            pass
        return
    if mfl["t_ms"]:
        with _no_font_ctx():
            try:
                await event.edit(base)
            except Exception:
                pass
        m = getattr(event, "message", None) or event
        _track_bg(_msg_event_delete(m, mfl["t_ms"]))
        return
    if mfl["silent"]:
        if clean != text:
            with _no_font_ctx():
                try:
                    await event.edit(clean)
                except Exception:
                    pass
        return
    if base != text:
        with _no_font_ctx():
            try:
                await event.edit(base)
            except Exception:
                pass


async def register(inst):
    client = inst.client

    @client.on(events.NewMessage(outgoing=True, pattern=pat("fontsetup")))
    async def _w_fs(event):
        if not is_owner_event(event, inst.owner_id):
            return
        await run_owner_cmd(inst, event, _cmd_fontsetup)

    @client.on(events.NewMessage(outgoing=True, pattern=pat_args("ft")))
    async def _w_ft(event):
        if not is_owner_event(event, inst.owner_id):
            return
        await run_owner_cmd(inst, event, _cmd_ft)

    @client.on(events.NewMessage(outgoing=True, pattern=pat("font", r"(\d+)")))
    async def _w_set(event):
        if not is_owner_event(event, inst.owner_id):
            return
        await run_owner_cmd(inst, event, _cmd_setfont)

    @client.on(events.NewMessage(outgoing=True, pattern=pat("fontrestore")))
    async def _w_restore(event):
        if not is_owner_event(event, inst.owner_id):
            return
        await run_owner_cmd(inst, event, _cmd_fontrestore)

    @client.on(events.NewMessage(outgoing=True, pattern=pat_args("fonton")))
    async def _w_fonton(event):
        if not is_owner_event(event, inst.owner_id):
            return
        await run_owner_cmd(inst, event, _cmd_fonton)

    @client.on(events.NewMessage(outgoing=True, pattern=pat("fontoff")))
    async def _w_fontoff(event):
        if not is_owner_event(event, inst.owner_id):
            return
        await run_owner_cmd(inst, event, _cmd_fontoff)

    # !fonton auto-convert: every non-command outgoing message edited instantly
    @client.on(events.NewMessage(outgoing=True))
    async def _w_autofont(event):
        try:
            await _autofont_apply(inst, event)
        except Exception:
            pass