"""Portable loop functions for hosted bots (multi-tenant safe).

Faithful port of bbt.py's NC/spam/slide/photo/react loop internals.
Every loop takes (bot, chat_id, ...) — isolation lives in core.
"""
import asyncio
import io
import itertools
import logging
import os
import random

import telegram
from telegram.error import NetworkError, RetryAfter, TimedOut

from config import config
from hosted_bots import core
from hosted_bots.patterns import (BLACK_EMOJIS, EMOJI_NC_EMOJIS,
                                   EMOJI_NC_PATTERN, FIRE_EMOJIS,
                                   FLAG_EMOJIS, GOODNCRAID_TEXTS,
                                   HELL_EMOJIS, LAVA_EMOJIS, NC1_EMOJIS,
                                   NC1_PATTERN, NC2_EMOJIS, NC2_PATTERN,
                                   NC3_EMOJIS, NC3_PATTERN, NC4_EMOJIS,
                                   NC4_PATTERN, NC5_EMOJIS, NC5_PATTERN,
                                   ANC_EMOJIS, ANC_PATTERN, KNC_EMOJIS,
                                   KNC_PATTERN, FNC_EMOJIS, FNC_PATTERN,
                                   REACT_EMOJIS_ALL, WATER_EMOJIS,
                                   WHITE_EMOJIS, WIZARD_EMOJIS)


# ---------------------------------------------------------------------- #
# title builders (pre-format, bbt._build_nc_titles)
# ---------------------------------------------------------------------- #
def build_nc_titles(patterns, text):
    out = []
    for p in patterns:
        if "{text}" in p:
            out.append(p.format(text=text))
        elif "{target}" in p:
            out.append(p.format(target=text))
        else:
            out.append(f"{p} {text} {p}")
    return out


def build_pattern_emoji_titles(pattern, text, emoji_list):
    text = str(text or "")
    # Reserve room so the VARYING {emoji} always survives _trim_title truncation,
    # even for very long user text (else all titles become identical).
    max_emoji = max(len(str(e)) for e in emoji_list) if emoji_list else 0
    base = len(pattern.replace("{text}", "").replace("{emoji}", ""))
    budget = 128 - base - max_emoji - 1
    if 0 <= budget < len(text):
        text = text[:budget]
    return [pattern.format(text=text, emoji=e) for e in emoji_list]


# Telegram group title limit is 128 chars; truncate to keep it valid for any pattern + user text
def _trim_title(s: str) -> str:
    s = str(s or "")
    if len(s) > 128:
        return s[:128]
    return s


# Fatal loop errors — group gone / no permission: spinning just burns API quota
_FATAL_MSGS = ("chat not found", "bot was kicked", "kicked from",
               "not a member", "have no rights", "no rights to send",
               "chat_write_forbidden", "not enough rights")


def _is_fatal_loop_err(e):
    msg = str(e).lower()
    return any(m in msg for m in _FATAL_MSGS)


# ---------------------------------------------------------------------- #
# NC master loop (MAX SPEED — zero artificial pause, never stops)
# ---------------------------------------------------------------------- #
def _error_backoff(consecutive_errors: int) -> float:
    """Failure-only wait for NC/spam loops: 0.5s doubling to a 30s ceiling.

    Deliberately NOT applied to the success path — that stays at whatever speed
    Telegram accepts, with no floor and no throttle. This exists only so a loop
    whose every call is failing does not spin at full API rate (which burns CPU
    in the shard and gets the bot rate-limited or banned), and so the operator
    gets a log line explaining why it slowed down.

    ``consecutive_errors`` is reset by the caller on the first success, so a
    loop that recovers immediately returns to zero-delay pacing.
    """
    if consecutive_errors <= 0:
        return 0.0
    return min(30.0, 0.5 * (2 ** min(consecutive_errors - 1, 6)))


async def _nc_stream(bot, chat_id, titles, n, pace, counter, tag="nc"):
    """One rename stream. Pulls frame indices from a shared counter so several
    streams running against the same chat still cycle the whole title list
    without duplicating frames or needing to coordinate.

    Never raises: every failure mode is handled and backed off locally, so a
    gather() over several streams only ever ends by cancellation.
    """
    errors = 0
    while True:
        try:
            title = titles[next(counter) % n]
            await bot.set_chat_title(chat_id, title)
            errors = 0
            # Always yield once per rename. With pace set this is the
            # operator's delay; at pace=0 it is asyncio.sleep(0), measured to
            # cost nothing against a real Bot API round trip (1559.8 vs
            # 1559.0 renames/sec for a 20-bot tenant at 50ms) while
            # guaranteeing a stream can never monopolise the loop. PTB's
            # set_chat_title always awaits HTTP today, so this is belt and
            # braces — but a future call path that returned without awaiting
            # would otherwise spin and freeze every tenant on the shard.
            await asyncio.sleep(pace)
        except asyncio.CancelledError:
            break
        except RetryAfter as e:
            # Telegram's own back-pressure. Honoring it is not throttling — it
            # is the difference between a 429 and a temporarily limited bot.
            await asyncio.sleep(core._flood_wait(e))
            _log(tag, f"flood chat={chat_id} rate-aware wait")
        except (TimedOut, NetworkError):
            errors += 1
            await asyncio.sleep(_error_backoff(errors))
        except Exception as e:
            # A permanent failure (bot demoted, chat deleted, title rejected)
            # used to spin here at full speed: no log line, no slowdown, just
            # an account burning API calls until Telegram limited it. Back off
            # on failure only — a healthy stream never reaches this branch.
            errors += 1
            if errors in (1, 5, 25) or errors % 100 == 0:
                _log(tag, f"chat={chat_id} failing {errors}x in a row: "
                          f"{type(e).__name__}: {e}")
            await asyncio.sleep(_error_backoff(errors))


async def nc_master_loop(bot, chat_id, titles, delay=0.0, streams=None):
    """Cycle ``titles`` onto a chat as fast as Telegram accepts.

    Two changes make this materially faster than one sequential loop:

    1. No redundant yield on the success path. ``await set_chat_title(...)``
       already suspends on network I/O, so the unconditional
       ``asyncio.sleep(delay)`` this used to do was a second event-loop
       round-trip per rename. At delay=0 it is now skipped entirely.

    2. Concurrent streams. A single loop issues one rename and then waits out
       the round trip, so its ceiling is 1/RTT regardless of how fast the CPU
       or fleet is — at a realistic 50-150ms Bot API round trip that is only
       ~7-20 renames/sec per bot, and the loop is idle the whole time. Running
       ``config.NC_STREAMS`` of them overlaps those waits and multiplies
       throughput by roughly that factor.

    Streams are used ONLY when delay is 0. An operator who sets delay=1s is
    asking for one rename per second; multiplying that by K would silently
    override their intent. delay=0 means "as fast as possible", which is what
    this delivers. Each stream still honors Telegram's RetryAfter, so
    server-side back-pressure caps the rate — this is not a client throttle.
    """
    # pre-trim all titles once (saves repeated slicing + handles long user text)
    titles = [_trim_title(t) for t in titles]
    n = len(titles)
    if n == 0:
        return
    pace = delay if delay and delay > 0 else 0.0

    if pace:
        k = 1
    else:
        try:
            k = int(streams if streams is not None
                    else getattr(config, "NC_STREAMS", 1))
        except (TypeError, ValueError):
            k = 1
        k = max(1, k)

    counter = itertools.count(0)
    if k == 1:
        await _nc_stream(bot, chat_id, titles, n, pace, counter)
        return
    # gather without return_exceptions: _nc_stream swallows everything except
    # CancelledError, so the only way this ends is the task being cancelled,
    # which gather propagates to every stream and then re-raises. That keeps
    # core.cancel_tasks() working exactly as before.
    await asyncio.gather(*[
        _nc_stream(bot, chat_id, titles, n, pace, counter,
                   tag=f"nc{s}") for s in range(k)])


def _log(tag: str, msg: str):
    try:
        logging.getLogger("supreme.hosted.loops").info(f"[{tag}] {msg}")
    except Exception:
        pass


async def generic_nc_loop(bot, chat_id, text, items, delay=0.0):
    await nc_master_loop(bot, chat_id, build_nc_titles(items, text), delay=delay)


# ---------------------------------------------------------------------- #
# factories
# ---------------------------------------------------------------------- #
def _named(fn, name):
    """Give factory-built closures their registry name — set_meta persists
    fn.__name__, and core.restore_active looks it up in NC_LOOP_REGISTRY."""
    fn.__name__ = name
    return fn


def make_emoji_loop(pattern, emojis):
    def frames_for(text):
        return build_pattern_emoji_titles(pattern, text, emojis)
    async def loop(bot, chat_id, text, delay=0.0):
        await nc_master_loop(
            bot, chat_id, frames_for(text), delay=delay)
    loop._frames_for = frames_for
    return loop


def make_wrap_loop(items, mode="both"):
    """mode both: 'e text e' | mode suffix: 'e text'."""
    def frames_for(text):
        if mode == "suffix":
            return [f"{e} {text}" for e in items]
        return [f"{e} {text} {e}" for e in items]
    async def loop(bot, chat_id, text, delay=0.0):
        await nc_master_loop(bot, chat_id, frames_for(text), delay=delay)
    loop._frames_for = frames_for
    return loop


def make_generic_loop(patterns):
    def frames_for(text):
        return build_nc_titles(patterns, text)
    async def loop(bot, chat_id, text, delay=0.0):
        await generic_nc_loop(bot, chat_id, text, patterns, delay=delay)
    loop._frames_for = frames_for
    return loop


# prebuilt pattern-emoji loops ------------------------------------------ #
nc_emoji_loop = _named(make_emoji_loop(EMOJI_NC_PATTERN, EMOJI_NC_EMOJIS), "nc_emoji_loop")
nc1_loop = _named(make_emoji_loop(NC1_PATTERN, NC1_EMOJIS), "nc1_loop")
nc2_loop = _named(make_emoji_loop(NC2_PATTERN, NC2_EMOJIS), "nc2_loop")
nc3_loop = _named(make_emoji_loop(NC3_PATTERN, NC3_EMOJIS), "nc3_loop")
nc4_loop = _named(make_emoji_loop(NC4_PATTERN, NC4_EMOJIS), "nc4_loop")
nc5_loop = _named(make_emoji_loop(NC5_PATTERN, NC5_EMOJIS), "nc5_loop")
knc_loop = _named(make_emoji_loop(KNC_PATTERN, KNC_EMOJIS), "knc_loop")
anc_loop = _named(make_emoji_loop(ANC_PATTERN, ANC_EMOJIS), "anc_loop")
fnc_loop = _named(make_emoji_loop(FNC_PATTERN, FNC_EMOJIS), "fnc_loop")

# language NC loops ----------------------------------------------------- #
from hosted_bots.patterns import (BENGALI_PATTERNS, BIHARI_PATTERNS,  # noqa: E402
                                   CHINESE_PATTERNS, ENGLISH_PATTERNS,
                                   HINDINC_PATTERNS, URDU_PATTERNS)
hindinc_loop = _named(make_generic_loop(HINDINC_PATTERNS), "hindinc_loop")
urdunc_loop = _named(make_generic_loop(URDU_PATTERNS), "urdunc_loop")
bengalnc_loop = _named(make_generic_loop(BENGALI_PATTERNS), "bengalnc_loop")
biharinc_loop = _named(make_generic_loop(BIHARI_PATTERNS), "biharinc_loop")
chinesenc_loop = _named(make_generic_loop(CHINESE_PATTERNS), "chinesenc_loop")
engnc_loop = _named(make_generic_loop(ENGLISH_PATTERNS), "engnc_loop")

# fixed-message NC loops (ncheart, ncflag, dotzkeng, nccurly, timenc,
# flowernc, namenc) ------------------------------------------------------ #
from hosted_bots.patterns import (NC_heart_MESSAGES, NC_FLAG_MESSAGES,  # noqa: E402
                                   DOTZKENG_MESSAGES, NC_WEB_MESSAGES,
                                   TIME_NC_MESSAGES, FLOWER_NC_MESSAGES,
                                   NAME_CHANGE_MESSAGES)
ncheart_loop = _named(make_generic_loop(NC_heart_MESSAGES), "ncheart_loop")
ncflag_loop = _named(make_generic_loop(NC_FLAG_MESSAGES), "ncflag_loop")
dotzkeng_loop = _named(make_generic_loop(DOTZKENG_MESSAGES), "dotzkeng_loop")
nccurly_loop = _named(make_generic_loop(NC_WEB_MESSAGES), "nccurly_loop")
timenc_loop = _named(make_generic_loop(TIME_NC_MESSAGES), "timenc_loop")
flowernc_loop = _named(make_generic_loop(FLOWER_NC_MESSAGES), "flowernc_loop")
namenc_loop = _named(make_generic_loop(NAME_CHANGE_MESSAGES), "namenc_loop")

# emoji wrap loops ------------------------------------------------------- #
white_loop = _named(make_wrap_loop(WHITE_EMOJIS), "white_loop")          # 'e text e'
black_loop = _named(make_wrap_loop(BLACK_EMOJIS, "suffix"), "black_loop")  # 'e text'
flag_loop = _named(make_wrap_loop(FLAG_EMOJIS, "suffix"), "flag_loop")
fire_loop = _named(make_wrap_loop(FIRE_EMOJIS), "fire_loop")
hot_loop = _named(make_wrap_loop(FIRE_EMOJIS), "hot_loop")
water_loop = _named(make_wrap_loop(WATER_EMOJIS), "water_loop")
lava_loop = _named(make_wrap_loop(LAVA_EMOJIS), "lava_loop")
hell_loop = _named(make_wrap_loop(HELL_EMOJIS), "hell_loop")


def make_emoji_nc_loop(emoji_list):
    return make_wrap_loop(emoji_list)


def make_goodncraid_loop():
    def frames_for(text):
        return [f"{text}{t}" for t in GOODNCRAID_TEXTS]
    async def loop(bot, chat_id, text, delay=0.0):
        await nc_master_loop(bot, chat_id, frames_for(text), delay=delay)
    loop._frames_for = frames_for
    return loop


goodncraid_loop = _named(make_goodncraid_loop(), "goodncraid_loop")


# ---------------------------------------------------------------------- #
# wizard NC (random emoji framing)
# ---------------------------------------------------------------------- #
async def wizard_loop(bot, chat_id, text, delay=0.0):
    wiz = WIZARD_EMOJIS
    while True:
        try:
            e1, e2 = random.sample(wiz, 2)
            title = _trim_title(f"{e1} {text} {e2}")
            await bot.set_chat_title(chat_id, title)
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            break
        except RetryAfter as e:
            _log("wizard", f"flood chat={chat_id} continue")
            await asyncio.sleep(core._flood_wait(e))
        except (TimedOut, NetworkError):
            await asyncio.sleep(delay)
        except Exception:
            await asyncio.sleep(delay)


# ---------------------------------------------------------------------- #
# SPAM / SLIDE master loop
# ---------------------------------------------------------------------- #
async def spam_master_loop(bot, chat_id, msg_src, reply_to=None, delay=0.0):
    """msg_src: str (const) | list (cycle) | callable(i)->str."""
    if isinstance(msg_src, str):
        mode, text, cycle, n = "const", msg_src, None, 0
    elif isinstance(msg_src, list):
        mode, text, cycle, n = "cycle", None, msg_src, len(msg_src)
    else:
        mode, text, cycle, n = "call", None, None, 0
    i = 0
    consec_err = 0
    while True:
        try:
            if mode == "call":
                txt = msg_src(i)
            elif mode == "const":
                txt = text
            else:
                txt = cycle[i % n]
            async def _send():
                if reply_to:
                    await bot.send_message(chat_id, txt,
                                           reply_to_message_id=reply_to)
                else:
                    await bot.send_message(chat_id, txt)
            await _send()
            i += 1
            consec_err = 0
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            break
        except RetryAfter as e:
            await asyncio.sleep(core._flood_wait(e))
        except (TimedOut, NetworkError):
            await asyncio.sleep(delay)
        except Exception as e:
            if _is_fatal_loop_err(e):
                break
            i += 1
            consec_err += 1
            if consec_err >= 50:  # persistently failing — stop burning quota
                break
            await asyncio.sleep(delay)


# ---------------------------------------------------------------------- #
# slide loops
# ---------------------------------------------------------------------- #
from hosted_bots.patterns import (SLIDE1_MESSAGES, SLIDE2_MESSAGES,  # noqa: E402
                                   SLIDE3_PATTERN, SPAM1_PATTERN,
                                   SPAM2_PATTERN, SPAM3_PATTERN,
                                   SPAM4_PATTERN, RAID_TEXTS)


async def slide1_loop(bot, chat_id, target_msg_id, delay=0.0):
    await spam_master_loop(bot, chat_id, SLIDE1_MESSAGES,
                           reply_to=target_msg_id, delay=delay)


async def slide2_loop(bot, chat_id, target_msg_id, delay=0.0):
    await spam_master_loop(bot, chat_id, SLIDE2_MESSAGES,
                           reply_to=target_msg_id, delay=delay)


async def slide3_loop(bot, chat_id, target_msg_id, text, delay=0.0):
    await spam_master_loop(bot, chat_id, SLIDE3_PATTERN.format(text=text),
                           reply_to=target_msg_id, delay=delay)


# ---------------------------------------------------------------------- #
# spam loops
# ---------------------------------------------------------------------- #
async def spam1_loop(bot, chat_id, text, delay=0.0):
    await spam_master_loop(bot, chat_id, SPAM1_PATTERN.format(text=text), delay=delay)


async def spam2_loop(bot, chat_id, text, delay=0.0):
    await spam_master_loop(bot, chat_id, SPAM2_PATTERN.format(text=text), delay=delay)


async def spam3_loop(bot, chat_id, text, delay=0.0):
    await spam_master_loop(bot, chat_id, SPAM3_PATTERN.format(text=text), delay=delay)


async def spam4_loop(bot, chat_id, text, delay=0.0):
    await spam_master_loop(bot, chat_id, SPAM4_PATTERN.format(text=text), delay=delay)


async def raid_spam_loop(bot, chat_id, text, delay=0.0):
    await spam_master_loop(bot, chat_id, build_nc_titles(RAID_TEXTS, text), delay=delay)


async def single_spam_loop(bot, chat_id, text, delay=0.0):
    await spam_master_loop(bot, chat_id, text, delay=delay)


async def pic_spam_loop(bot, chat_id, file_id):
    while True:
        try:
            await bot.send_photo(chat_id, photo=file_id)
        except asyncio.CancelledError:
            break
        except RetryAfter as e:
            await asyncio.sleep(core._flood_wait(e))
        except (TimedOut, NetworkError):
            await asyncio.sleep(0)
        except Exception:
            await asyncio.sleep(0)


# ---------------------------------------------------------------------- #
# photo loops
# ---------------------------------------------------------------------- #
async def photo_loop(bot, chat_id, owner_id):
    while True:
        try:
            store = core.photos_for(owner_id, chat_id)
            if not store:
                await asyncio.sleep(0)
                continue
            file_id = random.choice(store)
            photo_file = await bot.get_file(file_id)
            buf = io.BytesIO()
            await photo_file.download_to_memory(buf)
            buf.seek(0)
            await bot.set_chat_photo(chat_id=chat_id, photo=buf)
        except asyncio.CancelledError:
            break
        except RetryAfter as e:
            await asyncio.sleep(core._flood_wait(e))
        except Exception:
            await asyncio.sleep(0)


async def gc_photo_loop(bot, chat_id, owner_id=None):
    # Try per-chat saved photos first (via /savephoto or /savepic)
    def _load_slots():
        result = []
        for i in range(1, 11):
            p = f"gc_image_{i}.png"
            if os.path.exists(p):
                with open(p, "rb") as f:
                    result.append(f.read())
        return result

    # Check for saved photos in tenant store
    saved_ids = []
    if owner_id is not None:
        try:
            saved_ids = core.photos_for(owner_id, chat_id)
        except Exception:
            saved_ids = []
    
    # If no saved photos and no files, nothing to do
    slot_cache = _load_slots()
    if not saved_ids and not slot_cache:
        return
    
    idx = 0
    cycle = 0
    while True:
        try:
            cycle += 1
            if cycle >= 500:
                cycle = 0
                if saved_ids and owner_id is not None:
                    try:
                        new_ids = core.photos_for(owner_id, chat_id)
                        if new_ids:
                            saved_ids = new_ids
                    except Exception:
                        pass
                new_slots = _load_slots()
                if new_slots:
                    slot_cache = new_slots
            
            # Prefer saved file_ids over files
            if saved_ids:
                file_id = saved_ids[idx % len(saved_ids)]
                try:
                    photo_file = await bot.get_file(file_id)
                    buf = io.BytesIO()
                    await photo_file.download_to_memory(buf)
                    buf.seek(0)
                    await bot.set_chat_photo(chat_id=chat_id, photo=buf)
                except Exception:
                    # Fallback to file if download fails
                    if slot_cache:
                        await bot.set_chat_photo(
                            chat_id=chat_id, photo=io.BytesIO(
                                slot_cache[idx % len(slot_cache)]))
            else:
                await bot.set_chat_photo(
                    chat_id=chat_id, photo=io.BytesIO(
                        slot_cache[idx % len(slot_cache)]))
            idx += 1
        except asyncio.CancelledError:
            break
        except RetryAfter as e:
            await asyncio.sleep(core._flood_wait(e))
        except (TimedOut, NetworkError):
            await asyncio.sleep(0)
        except Exception:
            idx += 1
            await asyncio.sleep(0)


pfpswipe_loop = gc_photo_loop


# ---------------------------------------------------------------------- #
# delete history / deluser
# ---------------------------------------------------------------------- #
async def delete_history_loop(bot, chat_id, start_msg_id):
    msg_id = start_msg_id
    not_found_streak = 0
    while True:
        if msg_id < 1:
            break
        try:
            await bot.delete_message(chat_id=chat_id, message_id=msg_id)
            msg_id -= 1
            not_found_streak = 0
        except asyncio.CancelledError:
            break
        except RetryAfter as e:
            await asyncio.sleep(core._flood_wait(e))
        except (TimedOut, NetworkError):
            await asyncio.sleep(0)
        except Exception as e:
            # gone past the start of usable history — bail out so the loop
            # doesn't spin on invalid/negative message ids forever.
            if "not found" in str(e).lower():
                not_found_streak += 1
                if not_found_streak >= 3:
                    break
            msg_id -= 1
            await asyncio.sleep(0)


# NOTE: no user-history delete loop here — the Bot API cannot fetch chat
# history, so per-user delete is handled by delete_history_loop callers.


# ---------------------------------------------------------------------- #
# reactions — cycles through allowed Telegram reactions (sanitized)
# ---------------------------------------------------------------------- #
def _sanitize_react_emoji(e: str) -> str:
    # Telegram requires FE0F for some hearts; normalize common cases
    if e == "❤":
        return "❤️"
    if e == "❤\u200d🔥":
        return "❤️\u200d🔥"
    return e

_REACT_SANITIZED = [_sanitize_react_emoji(e) for e in REACT_EMOJIS_ALL]

async def react_loop(bot, chat_id, msg_id, emoji="🔥"):
    while True:
        try:
            await bot.set_message_reaction(
                chat_id=chat_id, message_id=msg_id,
                reaction=[telegram.ReactionTypeEmoji(emoji=emoji)],
                is_big=True)
        except asyncio.CancelledError:
            break
        except RetryAfter as e:
            await asyncio.sleep(core._flood_wait(e))
        except (TimedOut, NetworkError):
            await asyncio.sleep(0)
        except Exception:
            # invalid emoji or message gone — keep looping
            await asyncio.sleep(0)


# ---------------------------------------------------------------------- #
# god mode keepalive
# ---------------------------------------------------------------------- #
async def god_keepalive_loop(bot):
    while True:
        try:
            await bot.get_me()
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(5)


# ---------------------------------------------------------------------- #
# loop registry (auto-restore + status)
# ---------------------------------------------------------------------- #
core.NC_LOOP_REGISTRY.update({
    'hindinc_loop': hindinc_loop, 'urdunc_loop': urdunc_loop,
    'bengalnc_loop': bengalnc_loop, 'biharinc_loop': biharinc_loop,
    'chinesenc_loop': chinesenc_loop, 'engnc_loop': engnc_loop,
    'nc_emoji_loop': nc_emoji_loop, 'nc1_loop': nc1_loop,
    'nc2_loop': nc2_loop, 'nc3_loop': nc3_loop,
    'nc4_loop': nc4_loop, 'nc5_loop': nc5_loop,
    'knc_loop': knc_loop, 'anc_loop': anc_loop,
    'fnc_loop': fnc_loop, 'ncheart_loop': ncheart_loop,
    'ncflag_loop': ncflag_loop, 'dotzkeng_loop': dotzkeng_loop,
    'nccurly_loop': nccurly_loop, 'timenc_loop': timenc_loop,
    'flowernc_loop': flowernc_loop, 'namenc_loop': namenc_loop,
    'wizard_loop': wizard_loop, 'white_loop': white_loop,
    'black_loop': black_loop, 'flag_loop': flag_loop,
    'fire_loop': fire_loop, 'hot_loop': hot_loop,
    'water_loop': water_loop, 'lava_loop': lava_loop,
    'hell_loop': hell_loop, 'goodncraid_loop': goodncraid_loop,
    'nc_master_loop': nc_master_loop,
    'spam1_loop': spam1_loop, 'spam2_loop': spam2_loop,
    'spam3_loop': spam3_loop, 'spam4_loop': spam4_loop,
    'raid_spam_loop': raid_spam_loop, 'single_spam_loop': single_spam_loop,
    'slide1_loop': slide1_loop, 'slide2_loop': slide2_loop,
    'slide3_loop': slide3_loop,
})