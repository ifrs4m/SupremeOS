"""Basic info/status commands: !ping !stats !help + h! per-command usage."""
import logging
import re
import time

from telethon import events
from telethon.tl import functions as _fn

from modules.cmdusage import public_command_categories, usage_for
from modules.helpers import (METRICS, bump_metric, is_owner_event, pat,
                             quote_block, run_owner_cmd, strip_md)

logger = logging.getLogger("supreme.info")

START_TIME = time.time()


async def cmd_ping(inst, event):
    """Real network RTT (raw MTProto ping) + message round-trip + machine info.
    The transport RTT is what actually reflects your server <-> Telegram
    latency; the message RTT adds Telegram send/ack. If you have NC/spam loops
    running, expect a spike here — that's normal fair-share, not a fault."""
    from config import config
    parts = []
    # 1) raw transport RTT via PingDelayDisconnect (no message involved).
    try:
        t0 = time.monotonic()
        await inst.client(_fn.PingDelayDisconnectRequest(
            ping_id=int(t0 * 1e6) & 0xFFFFFFFF, disconnect_delay=15))
        parts.append(f"🛰 Net: `{(time.monotonic() - t0) * 1000:.0f}ms`")
    except Exception as e:
        logger.debug("ping net fail %s", e)
    # 2) full message send+edit round-trip (what the old ping showed).
    t0 = time.monotonic()
    msg = await event.respond("🏓 Pong!")
    dt = (time.monotonic() - t0) * 1000
    parts.append(f"• send: `{dt:.0f}ms`")
    # 3) machine load — the real reason ping feels slow.
    try:
        import os
        if hasattr(os, "getloadavg"):
            load = ",".join(f"{x:.2f}" for x in os.getloadavg())
            parts.append(f"• load: `{load}`")
    except Exception:
        pass
    try:
        active = inst.tasks.count() if hasattr(getattr(inst, "tasks", None), "count") else 0
        if active:
            parts.append(f"• loops: `{active}`")
    except Exception:
        pass
    try:
        sess = getattr(getattr(inst, "client", None), "session", None)
        dcid = getattr(sess, "dc_id", None)
        if dcid:
            region = {1: "Miami 🇺🇸", 2: "Amsterdam 🇳🇱", 3: "Miami 🇺🇸",
                      4: "Amsterdam 🇳🇱", 5: "Singapore 🇸🇬"}.get(
                          dcid, f"DC{dcid}")
            parts.append(f"• DC{dcid}: {region}")
    except Exception:
        pass
    tail = " | ".join(parts)
    try:
        await msg.edit(f"🏓 Pong! SUPREME v{config.PLATFORM_VERSION}\n"
                       f"{tail}")
    except Exception:
        pass


async def cmd_stats(inst, event):
    from config import config
    try:
        me = await inst.client.get_me()
    except Exception:
        me = None
    uptime = int(time.time() - START_TIME)
    hh, rem = divmod(uptime, 3600)
    mm, ss = divmod(rem, 60)
    active = inst.tasks.count()
    lines = [
        "📊 **STATS**",
        f"⚡ SUPREME v{config.PLATFORM_VERSION}",
        f"👤 User: {me.first_name if me else '?'}",
        f"🕐 Uptime: {hh}h {mm}m {ss}s",
        f"⚙️ Active loops: {active}",
        f"📁 Saved bots: {len(inst.state.saved_bots or [])}",
        f"🛡️ Safe users: {len(inst.state.safe_users)}",
        f"🔁 Reconnects: {getattr(inst, 'reconnects', 0)}",
        f"⌨️ Commands: {METRICS.get('commands', 0)}"
        f" | Flags: {METRICS.get('flags', 0)}",
        f"📡 Broadcast msgs: {METRICS.get('broadcast_msgs', 0)}",
        f"🌊 FloodWaits handled: {METRICS.get('floodwaits', 0)}",
    ]
    await event.respond(quote_block("\n".join(strip_md(l) for l in lines)),
                        parse_mode="HTML")


async def cmd_help(inst, event):
    category_emojis = {
        "Core & Status": "📊",
        "Fonts": "🔤",
        "Name Change / NC": "✏️",
        "Spam": "⚡",
        "Replies & Automation": "💬",
        "Reactions": "🎭",
        "Moderation": "🛡️",
        "Profile, Groups & Locks": "👤",
        "AI, Translation & Stickers": "🤖",
        "Photos, Media & Utilities": "🖼️",
        "Bot & Admin Controls": "🎛️",
        "Other Commands": "🧰",
    }
    header = [
        "🦢 **SUPREME USERBOT — ALL COMMANDS**",
        "Prefixes: `!` `/` `.` · Usage: `h!cmd`",
        "",
    ]
    category_blocks = []
    for title, commands in public_command_categories():
        block = [f"{category_emojis.get(title, '📌')} **{title}**"]
        for index in range(0, len(commands), 3):
            rendered = []
            for name in commands[index:index + 3]:
                if name in {"tr", "st"}:
                    rendered.append(f"`!{name}`/`/{name}`")
                else:
                    rendered.append(f"`!{name}`")
            block.append("      ".join(rendered))
        category_blocks.append(block)

    notes = [
        "📝 **NOTES**",
        "• `-r` reply · `-u` userbot · `-b` hosted · `-d` delete · `-q` DM",
        "• `-t 30s/5m/1h` delete · `!!command` broadcast",
        "• `!tr <lang>` reply-translate · `!st` reply-sticker",
        "• `!stopall` stops tasks in this chat.",
    ]
    # Keep one Telegram message, but quote each category independently so the
    # list is visually separated instead of appearing as one giant block.
    sections = [quote_block("\n".join(strip_md(l) for l in header))]
    sections.extend(
        quote_block("\n".join(strip_md(l) for l in block))
        for block in category_blocks
    )
    sections.append(quote_block("\n".join(strip_md(l) for l in notes)))
    await event.respond("\n".join(sections), parse_mode="HTML")


async def cmd_usage(inst, event):
    """h!<cmd> / h/<cmd> / h.<cmd> — show that command's usage."""
    msg = getattr(event, "message", None)
    text = (getattr(msg, "text", "") or "") if msg is not None else ""
    if not text:
        text = getattr(event, "raw_text", "") or getattr(event, "text", "") or ""
    m = re.match(r"^h[!./]\s*([a-z0-9_]+)", text.strip(), re.I)
    if not m:
        await event.respond("ᴜꜱᴀɢᴇ : `h!<cmd>` (ya `h/<cmd>` / `h.<cmd>`)")
        return
    await event.respond(usage_for(m.group(1)))


async def register(inst):
    client = inst.client

    async def _h(pattern, func):
        @client.on(events.NewMessage(outgoing=True, pattern=pattern))
        async def _w(event):
            if not is_owner_event(event, inst.owner_id):
                return
            await run_owner_cmd(inst, event, func)

    for name, func in [("ping", cmd_ping), ("stats", cmd_stats), ("help", cmd_help)]:
        await _h(pat(name), func)

    # h!cmd / h.cmd / h/cmd — per-command usage for the whole bot
    @client.on(events.NewMessage(
        outgoing=True,
        pattern=re.compile(r"^h[!./]\s*([a-z0-9_]+)", re.IGNORECASE)))
    async def _w_usage(event):
        if not is_owner_event(event, inst.owner_id):
            return
        await run_owner_cmd(inst, event, cmd_usage)
