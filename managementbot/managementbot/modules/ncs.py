"""NC (name-change) loops: !opnc/!stopopnc !ncemo/!stopncemo !snc(snc1-6)/!stopsnc
!osnc/!stoposnc !supremenc/!stopsupremenc !spmnc/!stopspmnc !kengnc/!stopnc !delaync.

hotlead bot-side loops (title loops) merged with hotlead embedded NC commands and
ub-v2 !kengnc. Loops are tasks keyed by (chat_id, feature).
"""
import asyncio
import logging
import random
import time

from telethon import events
from telethon.errors import FloodWaitError

from modules.helpers import edit_title, is_owner_event, is_flood, parse_delay_suffix, pat, pat_args, run_owner_cmd, sleep_handle_flood
from modules.texts import (NCEMO_EMOJIS, OS_TEMPLATES, RAID_TEXTS,
                           SNC_EMOJIS, SPMNC_LONG, SPMNC_SMALL, SUPREMENC_TEMPLATES,
                           KENG_EMOJIS)

logger = logging.getLogger("supreme.ncs")

SNC_SYMBOLS = {"snc": "𒐫", "snc1": "﷽", "snc2": "꧅", "snc3": "ဪ", "snc4": "ௌ", "snc5": "𒈙", "snc6": "⸻"}


async def _safe_set_title(client, chat_id, title, chat=None):
    await edit_title(client, chat_id, title[:128], chat)


async def _loop_error(inst, chat_id, exc):
    try:
        await inst.client.send_message(
            chat_id,
            f"❌ Loop error — {str(exc)[:120]}\n"
            "Check that I am admin with 'change info' permission in this chat.")
    except Exception:
        pass


async def _title_loop(inst, chat_id, base, mode, feature, delay):
    i = 0
    try:
        while inst.tasks.is_running(chat_id, feature):
            try:
                if mode == "raid":
                    text = f"{base} {RAID_TEXTS[i % len(RAID_TEXTS)]}"
                else:
                    text = f"{base} {NCEMO_EMOJIS[i % len(NCEMO_EMOJIS)]}"
                await _safe_set_title(inst.client, chat_id, text[:128])
            except FloodWaitError as e:
                await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
            except Exception as e:
                if i == 0:
                    await _loop_error(inst, chat_id, e)
                await asyncio.sleep(delay)
            i += 1
            await asyncio.sleep(delay)
    except asyncio.CancelledError:
        raise


async def _snc_loop(inst, chat_id, base_text, symbol, delay):
    i = 0
    try:
        while inst.tasks.is_running(chat_id, "snc"):
            try:
                emoji = SNC_EMOJIS[i % len(SNC_EMOJIS)]
                pattern = f"{symbol}{symbol}{symbol}{emoji}"
                title = base_text
                while len(title) + len(pattern) <= 128:
                    title += pattern
                await _safe_set_title(inst.client, chat_id, title)
            except FloodWaitError as e:
                await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
            except Exception as e:
                if i == 0:
                    await _loop_error(inst, chat_id, e)
                await asyncio.sleep(delay)
            i += 1
            await asyncio.sleep(delay)
    except asyncio.CancelledError:
        raise


async def _osnc_loop(inst, chat_id, name, delay):
    i = 0
    try:
        while inst.tasks.is_running(chat_id, "osnc"):
            try:
                template = random.choice(OS_TEMPLATES)
                base = template["text"].replace("NAME", name)
                emoji_block = template["emoji"]
                pad_len = max(1, (128 - len(base) - 2) // len(emoji_block))
                gap = " " * random.randint(1, 3)
                title = (base + gap + (emoji_block * pad_len))[:128]
                await _safe_set_title(inst.client, chat_id, title)
            except FloodWaitError as e:
                await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
            except Exception as e:
                if i == 0:
                    await _loop_error(inst, chat_id, e)
                await asyncio.sleep(delay)
            i += 1
            await asyncio.sleep(delay)
    except asyncio.CancelledError:
        raise


async def _supremenc_loop(inst, chat_id, name, delay):
    i = 0
    try:
        while inst.tasks.is_running(chat_id, "supremenc"):
            try:
                base = random.choice(SUPREMENC_TEMPLATES).replace("NAME", name)
                c1 = "✘" if random.random() > 0.5 else "─"
                c2 = "✘" if random.random() > 0.5 else "─"
                pattern = f"─────── {c1} ▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬ ────────{c2}─────❗"
                await _safe_set_title(inst.client, chat_id, (base + pattern)[:128])
            except FloodWaitError as e:
                await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
            except Exception as e:
                if i == 0:
                    await _loop_error(inst, chat_id, e)
                await asyncio.sleep(delay)
            i += 1
            await asyncio.sleep(delay)
    except asyncio.CancelledError:
        raise


async def _spmnc_loop(inst, chat_id, name, delay):
    last_msg_time = 0
    i = 0
    try:
        while inst.tasks.is_running(chat_id, "spmnc"):
            try:
                long_raw = random.choice(SPMNC_LONG).replace("NAME", name)
                small_raw = random.choice(SPMNC_SMALL).replace("NAME", name)
                random_emoji = random.choice(NCEMO_EMOJIS)
                title = f"{random_emoji} {small_raw} {random_emoji}"[:128]
                await _safe_set_title(inst.client, chat_id, title)
                await asyncio.sleep(0)
                if time.time() - last_msg_time > 7.0:
                    try:
                        await inst.client.send_message(chat_id, long_raw)
                        last_msg_time = time.time()
                    except Exception:
                        pass
            except FloodWaitError as e:
                await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
            except Exception as e:
                if i == 0:
                    await _loop_error(inst, chat_id, e)
                await asyncio.sleep(delay)
            i += 1
            await asyncio.sleep(delay)
    except asyncio.CancelledError:
        raise


async def _kengnc_loop(inst, chat_id, base_name, delay):
    i = 0
    try:
        while inst.state.nc_active.get(chat_id, False):
            try:
                left = random.choice(KENG_EMOJIS)
                right = random.choice(KENG_EMOJIS)
                final_name = f"{left} {base_name} {right}"
                await _safe_set_title(inst.client, chat_id, final_name)
                await asyncio.sleep(delay)
            except FloodWaitError as e:
                await sleep_handle_flood(e, logger, f"USER:{inst.owner_id}")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if i == 0:
                    await _loop_error(inst, chat_id, e)
                await asyncio.sleep(delay)
            i += 1
    except asyncio.CancelledError:
        raise


async def cmd_start_loop(inst, event, feature, coro_builder, s2_cmd=None):
    args = event.text.strip().split(None, 1)
    if len(args) < 2:
        await event.respond(f"❌ Usage: `!{feature} <text>`")
        return
    text, override = parse_delay_suffix(args[1])
    if not text:
        await event.respond(f"❌ Usage: `!{feature} <text>`")
        return
    chat_id = event.chat_id
    delay = override if override is not None else inst.state.delays.get("nc", 0.1)
    inst.tasks.start(coro_builder(chat_id, text, delay), chat_id, feature)
    note = f" (delay {delay}s)" if override is not None else ""
    await event.respond(f"✅ {feature.upper()} loop started.{note}")


async def cmd_snc(inst, event):
    parts = event.text.strip().split(None, 1)
    if len(parts) < 2:
        await event.respond(f"Usage: !snc/snc1/snc2... <text>")
        return
    cmd_name = event.text.strip().split()[0].lstrip("!/").lower()
    text, override = parse_delay_suffix(parts[1])
    if not text:
        await event.respond(f"Usage: !snc/snc1/snc2... <text>")
        return
    symbol = SNC_SYMBOLS.get(cmd_name, "𒐫")
    chat_id = event.chat_id
    delay = override if override is not None else inst.state.delays.get("nc", 0.1)
    inst.tasks.start(_snc_loop(inst, chat_id, text, symbol, delay), chat_id, "snc")
    note = f" (delay {delay}s)" if override is not None else ""
    await event.respond(f"✅ {cmd_name.upper()} Loop started.{note}")


async def cmd_kengnc(inst, event):
    args = event.text.strip().split(None, 1)
    if len(args) < 2:
        await event.respond("❌ Usage: `!kengnc new group name`")
        return
    name, override = parse_delay_suffix(args[1])
    if not name:
        await event.respond("❌ Usage: `!kengnc new group name`")
        return
    chat_id = event.chat_id
    delay = override if override is not None else inst.state.delays.get("nc", 0.1)
    inst.state.nc_active[chat_id] = True
    inst.tasks.start(_kengnc_loop(inst, chat_id, name, delay), chat_id, "kengnc")
    note = f" (delay {delay}s)" if override is not None else ""
    await event.respond(f"✅ Auto rename started: `{name}`{note}")


async def cmd_stopnc(inst, event):
    """Universal NC stop — sab NC loops (opnc/ncemo/osnc/supremenc/spmnc/snc/kengnc) rokta hai."""
    chat_id = event.chat_id
    nc_features = ["opnc", "ncemo", "osnc", "supremenc", "spmnc", "snc", "kengnc"]
    stopped = []
    for feat in nc_features:
        if inst.tasks.is_running(chat_id, feat):
            inst.tasks.cancel(chat_id, feat)
            stopped.append(feat)
    # also clear state flags
    inst.state.nc_active[chat_id] = False
    if stopped:
        await event.respond(f"✅ NC stopped: {', '.join(stopped)}")
    else:
        await event.respond("❌ No active name changer found in this chat.")


async def cmd_stop_generic(inst, event, feature, label):
    inst.tasks.cancel(event.chat_id, feature)
    await event.respond(f"✅ {label} stopped.")


async def register(inst):
    client = inst.client

    async def _h(pattern, func):
        @client.on(events.NewMessage(outgoing=True, pattern=pattern))
        async def _w(event):
            if not is_owner_event(event, inst.owner_id):
                return
            await run_owner_cmd(inst, event, func)

    for name, feature, label in [
        ("opnc", "opnc", "opnc"),
        ("ncemo", "ncemo", "NCEMO"),
        ("osnc", "osnc", "OSNC"),
        ("supremenc", "supremenc", "SUPREMENC"),
        ("spmnc", "spmnc", "SPMNC"),
    ]:
        def builder(feature=feature):
            def build(chat_id, text, delay):
                if feature == "opnc":
                    return _title_loop(inst, chat_id, text, "raid", feature, delay)
                if feature == "ncemo":
                    return _title_loop(inst, chat_id, text, "emoji", feature, delay)
                if feature == "osnc":
                    return _osnc_loop(inst, chat_id, text, delay)
                if feature == "supremenc":
                    return _supremenc_loop(inst, chat_id, text, delay)
                return _spmnc_loop(inst, chat_id, text, delay)
            return build
        await _h(pat(name), lambda i, e, f=feature: cmd_start_loop(i, e, f, builder(f)))

    await _h(pat_args(r"snc\d?"), cmd_snc)
    await _h(pat("kengnc"), cmd_kengnc)
    await _h(pat("stopnc"), cmd_stopnc)

    for name, feature, label in [
        ("stopopnc", "opnc", "opnc"),
        ("stopncemo", "ncemo", "NCEMO"),
        ("stopsnc", "snc", "SNC variants"),
        ("stoposnc", "osnc", "OSNC"),
        ("stopsupremenc", "supremenc", "SUPREMENC"),
        ("stopspmnc", "spmnc", "SPMNC"),
    ]:
        await _h(pat(name), lambda i, e, f=feature, l=label: cmd_stop_generic(i, e, f, l))

    from modules.automation import cmd_delay
    await _h(pat("delaync"), lambda i, e: cmd_delay(i, e, "nc"))
