"""Spam systems (merged): !spam/!stopspam (infinite), !spm/!rspm/!supremespam/!slidespam
+ stop variants + !delaync/!delayspm/!delayrspm + !stopall.

All loops run through the per-instance TaskManager keyed by (chat_id, feature)
so they can never duplicate and are cancelled on disconnect. FloodWait is
respected (sleep + resume), never bypassed.
"""
import asyncio
import logging
import random
import time

from telethon import events
from telethon.errors import FloodWaitError

from modules.helpers import is_owner_event, parse_delay_suffix, pat, run_owner_cmd, sleep_handle_flood
from modules.texts import NCEMO_EMOJIS, RAID_TEXTS

logger = logging.getLogger("supreme.automation")

SPAM_COUNT = 100000  # effectively unlimited; loops run until !stop* is used


async def _loop_error(inst, chat_id, exc):
    try:
        await inst.client.send_message(
            chat_id,
            f"❌ Loop error — {str(exc)[:120]}\n"
            "Check that I can send messages in this chat.")
    except Exception:
        pass


def _is_flood(e):
    return isinstance(e, FloodWaitError) or getattr(e, "seconds", None) or \
        "flood" in str(e).lower()


async def _report_done(inst, chat_id, feature, sent, count, t0, floods):
    secs = time.monotonic() - t0
    try:
        await inst.client.send_message(
            chat_id,
            f"✅ {feature.upper()} done: {sent}/{count} in {secs:.1f}s"
            + (f" ({floods} floodwait)" if floods else ""))
    except Exception:
        pass


async def _spm_task(inst, chat_id, text, count, delay):
    sent, floods, t0 = 0, 0, time.monotonic()
    try:
        while sent < count:
            try:
                await inst.client.send_message(chat_id, text, link_preview=False)
                sent += 1
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if _is_flood(e):
                    floods += 1
                    await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
                else:
                    await _loop_error(inst, chat_id, e)
                    break
    except asyncio.CancelledError:
        raise
    finally:
        if sent:
            await _report_done(inst, chat_id, "spm", sent, count, t0, floods)


async def _rspm_task(inst, chat_id, name, count, delay):
    sent, floods, t0 = 0, 0, time.monotonic()
    try:
        while sent < count:
            try:
                chunk = f"{name} {random.choice(RAID_TEXTS)} {random.choice(NCEMO_EMOJIS)}\n\n\n\n\n\n\n\n\n\n"
                msg_text = ""
                while len(msg_text) + len(chunk) < 4000:
                    msg_text += chunk
                await inst.client.send_message(chat_id, msg_text or chunk[:3900])
                sent += 1
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if _is_flood(e):
                    floods += 1
                    await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
                else:
                    await _loop_error(inst, chat_id, e)
                    break
    except asyncio.CancelledError:
        raise
    finally:
        if sent:
            await _report_done(inst, chat_id, "rspm", sent, count, t0, floods)


async def _supremespam_task(inst, chat_id, text, count, delay):
    content_len = len(text) * 2
    msg_text = text + ("\n" * max(0, 4000 - content_len)) + text if content_len < 4000 else text[:4000]
    sent, floods, t0 = 0, 0, time.monotonic()
    try:
        while sent < count:
            try:
                await inst.client.send_message(chat_id, msg_text)
                sent += 1
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if _is_flood(e):
                    floods += 1
                    await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
                else:
                    await _loop_error(inst, chat_id, e)
                    break
    except asyncio.CancelledError:
        raise
    finally:
        if sent:
            await _report_done(inst, chat_id, "supremespam", sent, count, t0, floods)


async def _slidespam_task(inst, chat_id, msg_id, text, count, delay):
    sent, floods, t0 = 0, 0, time.monotonic()
    reply_to = msg_id
    try:
        while sent < count:
            try:
                try:
                    await inst.client.send_message(chat_id, text, reply_to=reply_to)
                except Exception as e:
                    if not _is_flood(e) and reply_to is not None:
                        reply_to = None  # target deleted — degrade gracefully
                        continue
                    raise
                sent += 1
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if _is_flood(e):
                    floods += 1
                    await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
                else:
                    await _loop_error(inst, chat_id, e)
                    break
    except asyncio.CancelledError:
        raise
    finally:
        if sent:
            await _report_done(inst, chat_id, "slidespam", sent, count, t0, floods)


async def _mediaspam_task(inst, chat_id, media, caption, count, delay):
    sent, floods, t0 = 0, 0, time.monotonic()
    try:
        while sent < count:
            try:
                if caption:
                    await inst.client.send_file(chat_id, media, caption=caption[:1000])
                else:
                    await inst.client.send_file(chat_id, media)
                sent += 1
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if _is_flood(e):
                    floods += 1
                    await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
                else:
                    await _loop_error(inst, chat_id, e)
                    break
    except asyncio.CancelledError:
        raise
    finally:
        if sent:
            await _report_done(inst, chat_id, "mediaspam", sent, count, t0, floods)


async def _infinite_spam_task(inst, chat_id, text):
    first_err = True
    my_token = object()
    inst.state.spam_tokens[chat_id] = my_token
    try:
        while chat_id in inst.state.spam_active and \
                inst.state.spam_tokens.get(chat_id) is my_token:
            try:
                await inst.client.send_message(chat_id, text)
                await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if _is_flood(e):
                    await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
                elif first_err:
                    await _loop_error(inst, chat_id, e)
                    first_err = False
                else:
                    logger.debug("spam loop err %s", e)
    finally:
        # only clear the flag if WE are still the owning run (restart-race guard)
        if inst.state.spam_tokens.get(chat_id) is my_token:
            inst.state.spam_active.pop(chat_id, None)
            inst.state.spam_tokens.pop(chat_id, None)


async def cmd_spam(inst, event):
    args = event.text.strip().split(None, 1)
    if len(args) < 2:
        await event.respond("Usage: `!spam <text>`")
        return
    chat_id = event.chat_id
    inst.state.spam_active[chat_id] = args[1]
    inst.tasks.start(_infinite_spam_task(inst, chat_id, args[1]), chat_id, "spam")
    await event.respond(f"📢 SPAM ON: {args[1]}")


async def cmd_stopspam(inst, event):
    inst.state.spam_active.pop(event.chat_id, None)
    inst.tasks.cancel(event.chat_id, "spam")
    await event.respond("✅ SPAM OFF")


async def cmd_spm(inst, event, feature="spm"):
    args = event.text.strip().split(None, 1)
    if len(args) < 2:
        await event.respond(f"Usage: `!{feature} <text>`")
        return
    text, over = parse_delay_suffix(args[1])
    if not text:
        await event.respond(f"Usage: `!{feature} <text>`")
        return
    chat_id = event.chat_id
    delay = over if over is not None else inst.state.delays["spm"]
    inst.tasks.start(_spm_task(inst, chat_id, text, SPAM_COUNT, delay), chat_id, feature)
    note = f" (delay {delay}s)" if over is not None else ""
    await event.respond(f"✅ {feature.upper()} started{note}.")


async def cmd_rspm(inst, event):
    args = event.text.strip().split(None, 1)
    if len(args) < 2:
        await event.respond("Usage: `!rspm <name>`")
        return
    name, over = parse_delay_suffix(args[1])
    if not name:
        await event.respond("Usage: `!rspm <name>`")
        return
    delay = over if over is not None else inst.state.delays["rspm"]
    inst.tasks.start(
        _rspm_task(inst, event.chat_id, name, SPAM_COUNT, delay),
        event.chat_id, "rspm")
    note = f" (delay {delay}s)" if over is not None else ""
    await event.respond(f"✅ RSPM started{note}.")


async def cmd_supremespam(inst, event):
    args = event.text.strip().split(None, 1)
    if len(args) < 2:
        await event.respond("Usage: `!supremespam <text>`")
        return
    text, over = parse_delay_suffix(args[1])
    if not text:
        await event.respond("Usage: `!supremespam <text>`")
        return
    delay = over if over is not None else inst.state.delays["supremespam"]
    inst.tasks.start(
        _supremespam_task(inst, event.chat_id, text, SPAM_COUNT, delay),
        event.chat_id, "supremespam")
    note = f" (delay {delay}s)" if over is not None else ""
    await event.respond(f"✅ SupremeSpam started{note}.")


async def cmd_slidespam(inst, event):
    if not event.is_reply:
        await event.respond("❌ Reply to a message.")
        return
    args = event.text.strip().split(None, 1)
    text, over = parse_delay_suffix(args[1] if len(args) > 1 else "")
    if not text:
        text = inst.state.copy_buffers.get("slide")
    if not text:
        await event.respond("Usage: `!slidespam <text>` — reply to a message\n"
                            "Or preload text with `!copytext slide` first.")
        return
    delay = over if over is not None else inst.state.delays["spm"]
    reply = await event.get_reply_message()
    inst.tasks.start(
        _slidespam_task(inst, event.chat_id, reply.id, text, SPAM_COUNT, delay),
        event.chat_id, "slidespam")
    note = f" (delay {delay}s)" if over is not None else ""
    await event.respond(f"✅ SlideSpam started{note}.")


async def cmd_mediaspam(inst, event):
    """Reply to koi bhi media (photo/sticker/video/gif/document) + !mediaspam [count] [caption]."""
    if not event.is_reply:
        await event.respond("Usage: reply to media → `!mediaspam [count] [caption]`")
        return
    reply = await event.get_reply_message()
    if not getattr(reply, "media", None):
        await event.respond("❌ Reply to a photo/sticker/video/gif/file.")
        return
    args = (event.text or "").strip().split(None, 1)
    argstr = args[1] if len(args) > 1 else ""
    argstr, over = parse_delay_suffix(argstr)
    parts = argstr.split(None, 1)
    count = SPAM_COUNT
    caption = ""
    if parts and parts[0].isdigit():
        count = max(1, int(parts[0]))
        caption = parts[1] if len(parts) > 1 else ""
    elif argstr:
        caption = argstr
    delay = over if over is not None else inst.state.delays["spm"]
    inst.tasks.start(
        _mediaspam_task(inst, event.chat_id, reply.media, caption, count, delay),
        event.chat_id, "mediaspam")
    cap_note = f" | caption: {caption[:40]}" if caption else ""
    d_note = f" (delay {delay}s)" if over is not None else ""
    await event.respond(f"✅ MediaSpam started ({count}x{cap_note}){d_note}.")


async def cmd_stop_generic(inst, event, feature, label):
    inst.tasks.cancel(event.chat_id, feature)
    await event.respond(f"✅ {label} stopped.")


async def cmd_delay(inst, event, key):
    args = event.text.strip().split(None, 1)
    if len(args) < 2:
        await event.respond(f"{key.upper()} interval: {inst.state.delays[key]}s")
        return
    try:
        inst.state.delays[key] = max(0.1, float(args[1]))
        inst.state.save()
        await event.respond(f"{key.upper()} delay set to {inst.state.delays[key]}s")
    except ValueError:
        await event.respond("❌ Invalid number.")


async def cmd_stopall(inst, event):
    chat_id = event.chat_id
    for feature in (
        "spam", "cspam", "emoloop", "mixloop", "tagall",
        "gcname", "gcpfp", "lockname", "lockpfp",
    ):
        inst.tasks.cancel(chat_id, feature)
    inst.state.stopped_chats.add(chat_id)
    for mapping in (
        inst.state.spam_active, inst.state.nc_active, inst.state.swipe_active,
        inst.state.mimic, inst.state.mimic_dm, inst.state.react_enabled,
        inst.state.auto_delete_chats, inst.state.media_watch,
        inst.state.gc_names, inst.state.gcpfp_history,
        inst.state.lock_gc_name, inst.state.lock_gc_pfp,
    ):
        mapping.pop(chat_id, None)
    inst.state.RR_ACTIVE.pop(chat_id, None)
    inst.state.locked_features.pop(chat_id, None)
    inst.state.delete_target_users.pop(chat_id, None)
    inst.state.delete_target_usernames.pop(chat_id, None)
    inst.state.react_emoji.pop(chat_id, None)
    inst.state.last_reply_ts.pop(chat_id, None)
    inst.state.save()
    await event.respond("🛑 All processes stopped in this chat.")


# ---------------------------------------------------------------------- #
# !cspam / !stopcspam — looping art/text spam (multiline = matrix)
# ---------------------------------------------------------------------- #
async def _cspam_task(inst, chat_id, text, delay):
    lines = [ln.rstrip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        lines = [text or " "]
    my_token = object()
    inst.state.cspam_tokens[chat_id] = my_token
    first_err = True
    i = 0
    try:
        while inst.state.cspam_tokens.get(chat_id) is my_token:
            try:
                await inst.client.send_message(chat_id, lines[i % len(lines)])
                i += 1
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if _is_flood(e):
                    await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
                elif first_err:
                    await _loop_error(inst, chat_id, e)
                    first_err = False
                else:
                    break
    finally:
        if inst.state.cspam_tokens.get(chat_id) is my_token:
            inst.state.cspam_tokens.pop(chat_id, None)


async def cmd_cspam(inst, event):
    args = event.text.strip().split(None, 1)
    text = args[1] if len(args) > 1 else inst.state.copy_buffers.get("raid", "")
    if not text:
        await event.respond("Usage: `!cspam <multiline art/text>`\n"
                            "Or preload it once: `!copytext raid` on a message → then `!cspam`.")
        return
    text, over = parse_delay_suffix(text)
    delay = over if over is not None else inst.state.delays["cspam"]
    inst.tasks.start(
        _cspam_task(inst, event.chat_id, text, delay),
        event.chat_id, "cspam")
    note = f" (delay {delay}s)" if over is not None else ""
    await event.respond(f"🌀 CSPAM ON — `!stopcspam` to stop.{note}")


async def cmd_stopcspam(inst, event):
    inst.state.cspam_tokens.pop(event.chat_id, None)
    inst.tasks.cancel(event.chat_id, "cspam")
    await event.respond("✅ CSPAM OFF")


# ---------------------------------------------------------------------- #
# !emoloop / !stopemoloop — text spam + rotating random emojis
# ---------------------------------------------------------------------- #
async def _emoloop_task(inst, chat_id, text, delay):
    my_token = object()
    inst.state.emoloop_tokens[chat_id] = my_token
    first_err = True
    try:
        while inst.state.emoloop_tokens.get(chat_id) is my_token:
            try:
                await inst.client.send_message(
                    chat_id, f"{text} {random.choice(NCEMO_EMOJIS)}")
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if _is_flood(e):
                    await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
                elif first_err:
                    await _loop_error(inst, chat_id, e)
                    first_err = False
                else:
                    break
    finally:
        if inst.state.emoloop_tokens.get(chat_id) is my_token:
            inst.state.emoloop_tokens.pop(chat_id, None)


async def cmd_emoloop(inst, event):
    args = event.text.strip().split(None, 1)
    text = args[1] if len(args) > 1 else inst.state.copy_buffers.get("reply", "")
    if not text:
        await event.respond("Usage: `!emoloop <text>`\n"
                            "Or preload it once: `!copytext reply` on a message → then `!emoloop`.")
        return
    text, over = parse_delay_suffix(text)
    delay = over if over is not None else inst.state.delays["emoloop"]
    inst.tasks.start(
        _emoloop_task(inst, event.chat_id, text, delay),
        event.chat_id, "emoloop")
    note = f" (delay {delay}s)" if over is not None else ""
    await event.respond(f"🌀 EMO LOOP ON — `!stopemoloop` to stop.{note}")


async def cmd_stopemoloop(inst, event):
    inst.state.emoloop_tokens.pop(event.chat_id, None)
    inst.tasks.cancel(event.chat_id, "emoloop")
    await event.respond("✅ EMO LOOP OFF")


# ---------------------------------------------------------------------- #
# mix presets: !addmix / !mixlist / !clearmix / !mixloop / !stopmix
# ---------------------------------------------------------------------- #
async def cmd_addmix(inst, event):
    args = event.text.strip().split(None, 2)
    if len(args) < 2:
        await event.respond("Usage: `!addmix <name> [text]` — or reply to a message to save its text.")
        return
    name = args[1].strip().lower()
    if not name:
        await event.respond("❌ Give the mix a name.")
        return
    text = args[2] if len(args) > 2 else ""
    if not text and event.is_reply:
        reply = await event.get_reply_message()
        text = (getattr(reply, "text", "") or "")
    if not text:
        await event.respond("❌ Give text or reply to a message.")
        return
    inst.state.mixes.setdefault(name, []).append(text[:1000])
    inst.state.save()
    await event.respond(f"📝 `{name}` +1 line (total **{len(inst.state.mixes[name])}**).")


async def cmd_mixlist(inst, event):
    args = event.text.strip().split(None, 1)
    name = args[1].strip().lower() if len(args) > 1 else ""
    if name:
        lines = inst.state.mixes.get(name)
        if not lines:
            await event.respond(f"❌ No mix named `{name}`.")
            return
        prev = "\n".join(f"{i+1}. {l[:60]}" for i, l in enumerate(lines[-5:]))
        text = f"🎼 MIX **{name}** — {len(lines)} lines"
        if prev:
            text += "\n\nLatest:\n" + prev
    else:
        mixes = inst.state.mixes
        if not mixes:
            await event.respond("🎼 No mixes saved yet — `!addmix <name> <text>`.")
            return
        text = ("🎼 **MIX LIST** — `!mixloop <name>` to run\n"
                + "\n".join(f"`{n}` — {len(v)} lines" for n, v in mixes.items()))
    await event.respond(text)


async def cmd_clearmix(inst, event):
    args = event.text.strip().split(None, 1)
    name = args[1].strip().lower() if len(args) > 1 else ""
    if name:
        removed = inst.state.mixes.pop(name, None)
        inst.state.save()
        await event.respond(f"🗑️ Mix `{name}` removed." if removed
                            else f"❌ No mix named `{name}`.")
    else:
        inst.state.mixes.clear()
        inst.state.save()
        await event.respond("🗑️ All mixes cleared.")


async def _mixloop_task(inst, chat_id, name, delay):
    my_token = object()
    inst.state.mix_tokens[chat_id] = my_token
    first_err = True
    try:
        while inst.state.mix_tokens.get(chat_id) is my_token:
            lines = inst.state.mixes.get(name)
            if not lines:
                break
            try:
                await inst.client.send_message(chat_id, random.choice(lines))
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if _is_flood(e):
                    await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
                elif first_err:
                    await _loop_error(inst, chat_id, e)
                    first_err = False
                else:
                    break
    finally:
        if inst.state.mix_tokens.get(chat_id) is my_token:
            inst.state.mix_tokens.pop(chat_id, None)


async def cmd_mixloop(inst, event):
    args = event.text.strip().split(None, 1)
    if len(args) < 2:
        await event.respond("Usage: `!mixloop <name>`")
        return
    name, over = parse_delay_suffix(args[1].strip().lower())
    if name not in inst.state.mixes:
        await event.respond(f"❌ No mix named `{name}` — `!addmix` first.")
        return
    delay = over if over is not None else inst.state.delays["mix"]
    inst.tasks.start(
        _mixloop_task(inst, event.chat_id, name, delay),
        event.chat_id, "mixloop")
    await event.respond(f"🌀 MIXLOOP ON: `{name}` — `!stopmix` to stop.")


async def cmd_stopmix(inst, event):
    inst.state.mix_tokens.pop(event.chat_id, None)
    inst.tasks.cancel(event.chat_id, "mixloop")
    await event.respond("✅ MIX OFF")


# ---------------------------------------------------------------------- #
# !copytext slide|reply|raid — load buffers from a replied message
#   slide -> !!slidespam default text
#   reply -> !!emoloop default text
#   raid  -> !!cspam default text
# ---------------------------------------------------------------------- #
async def cmd_copytext(inst, event):
    args = event.text.strip().split(None, 1)
    if len(args) < 2:
        await event.respond("Usage: `!copytext slide|reply|raid` — reply to a "
                            "message to load its text into that buffer.")
        return
    buf = args[1].strip().lower()
    if buf not in ("slide", "reply", "raid"):
        await event.respond("❌ Buffer must be one of: `slide`, `reply`, `raid`.")
        return
    if not event.is_reply:
        await event.respond("❌ Reply to the message whose text you want to copy.")
        return
    reply = await event.get_reply_message()
    text = (getattr(reply, "text", "") or "")
    if not text:
        await event.respond("❌ That message has no text.")
        return
    inst.state.copy_buffers[buf] = text
    inst.state.save()
    await event.respond(f"📥 Copied **{len(text)}** chars into **{buf}** buffer.")


async def register(inst):
    client = inst.client

    async def _h(pattern, func):
        @client.on(events.NewMessage(outgoing=True, pattern=pattern))
        async def _w(event):
            if not is_owner_event(event, inst.owner_id):
                return
            await run_owner_cmd(inst, event, func)

    for name, func in [
        ("spam", cmd_spam), ("stopspam", cmd_stopspam),
        ("spm", cmd_spm), ("rspm", cmd_rspm), ("supremespam", cmd_supremespam),
        ("slidespam", cmd_slidespam), ("mediaspam", cmd_mediaspam),
        ("cspam", cmd_cspam), ("stopcspam", cmd_stopcspam),
        ("emoloop", cmd_emoloop), ("stopemoloop", cmd_stopemoloop),
        ("addmix", cmd_addmix), ("mixlist", cmd_mixlist), ("clearmix", cmd_clearmix),
        ("mixloop", cmd_mixloop), ("stopmix", cmd_stopmix),
        ("copytext", cmd_copytext),
        ("stopspm", lambda i, e: cmd_stop_generic(i, e, "spm", "SPM")),
        ("stoprspm", lambda i, e: cmd_stop_generic(i, e, "rspm", "RSPM")),
        ("stopsupremespam", lambda i, e: cmd_stop_generic(i, e, "supremespam", "SUPREMESPAM")),
        ("stopslidespam", lambda i, e: cmd_stop_generic(i, e, "slidespam", "Slide Spam")),
        ("stopmediaspam", lambda i, e: cmd_stop_generic(i, e, "mediaspam", "MediaSpam")),
        ("delayspm", lambda i, e: cmd_delay(i, e, "spm")),
        ("delayrspm", lambda i, e: cmd_delay(i, e, "rspm")),
        ("stopall", cmd_stopall),
    ]:
        await _h(pat(name), func)
