"""Tenant runtime for hosted bots.

Every hosted bot belongs to exactly ONE tenant (the Telegram user who
provided its token). All task state (NC loops, spam, raids, reactions,
delete tracks, ...) is partitioned per tenant so nobody can touch another
tenant's running loops — full isolation per owner_id.

    BOT_OWNERS : bot_id -> owner_id
    TENANT_BOTS: owner_id -> [Bot, ...]     (that owner's own bots)
    TENANT_TASKS: owner_id -> feature -> chat_id -> [Task, ...]
"""
import asyncio
import contextvars
import json
import os
from datetime import datetime

from telegram.error import NetworkError, RetryAfter, TimedOut

from config import config
from logger import get_logger

logger = get_logger("supreme.hosted")

BOT_OWNERS: dict = {}          # bot_id -> owner_id
TENANT_BOTS: dict = {}         # owner_id -> [Bot, ...]
TENANT_TASKS: dict = {}        # owner_id -> {feature: {chat_id: [Task]}}
PLATFORM_SUDO: set = set()     # loaded from sudo_users.json (platform wide)
SUDO_FILE = "sudo_users.json"

TENANT_FONTS = {}          # owner_id -> {user_id: font_id} (per-user fonts)
TENANT_FONT_ALL = {}       # owner_id -> font_id (all-bots font, !fontall)
BOT_SENT_MESSAGES = {}     # owner_id -> chat_id -> recent bot message ids

NC_SEMAPHORE = None            # global concurrency cap, init in build_app
START_TIME = datetime.now()

GLOBAL_DELAY = 0.0             # optional artificial delay between messages
TENANT_DELAYS = {}             # owner_id -> artificial delay
_CURRENT_OWNER = contextvars.ContextVar("supreme_host_owner", default=None)

DB = None                      # host manager wires the shared Database here

FEATURES = ("nc", "spam", "slide", "raid", "react", "photo", "gc",
            "delete", "pic", "god", "pfp")


def set_semaphore(sem: asyncio.Semaphore):
    global NC_SEMAPHORE
    NC_SEMAPHORE = sem


def load_sudo():
    global PLATFORM_SUDO
    try:
        if os.path.exists(SUDO_FILE):
            with open(SUDO_FILE, encoding="utf-8") as f:
                PLATFORM_SUDO = set(int(x) for x in json.load(f)
                                    if str(x).lstrip("-").isdigit())
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        PLATFORM_SUDO = set()


def save_sudo():
    try:
        with open(SUDO_FILE, "w", encoding="utf-8") as f:
            json.dump(sorted(PLATFORM_SUDO), f)
    except OSError:
        pass


# ---------------------------------------------------------------------- #
# tenant plumbing
# ---------------------------------------------------------------------- #
def safe_bot_id(bot):
    try:
        return bot.id
    except (AttributeError, RuntimeError):
        return None


def safe_bot_username(bot):
    try:
        return bot.username
    except (AttributeError, RuntimeError):
        return None


def safe_bot_token(bot):
    try:
        return bot.token
    except (AttributeError, RuntimeError):
        return None


def context_bot_id(context):
    try:
        return context.bot.id
    except (AttributeError, RuntimeError):
        return None


def owner_for_context(context):
    """Tenant owner of the bot that received this update (None for lead)."""
    bot_id = context_bot_id(context)
    return BOT_OWNERS.get(bot_id)


def tenant_bots(owner_id) -> list:
    return list(TENANT_BOTS.get(owner_id, []))


def all_owned_bots() -> list:
    """Flattened list of every tenant's hosted bots (deduped by id)."""
    out = []
    seen = set()
    for bots in TENANT_BOTS.values():
        for b in bots:
            bid = safe_bot_id(b)
            if bid is None or bid in seen:
                continue
            seen.add(bid)
            out.append(b)
    return out


def tenant_bot_count(owner_id) -> int:
    return len(TENANT_BOTS.get(owner_id, []))


def track_bot_message(owner_id, chat_id, message_id, limit=2000):
    if message_id is None:
        return
    chats = BOT_SENT_MESSAGES.setdefault(owner_id, {})
    ids = chats.setdefault(chat_id, [])
    ids.append(message_id)
    if len(ids) > limit:
        del ids[:-limit]


def tracked_bot_messages(owner_id, chat_id, limit=None):
    ids = list(BOT_SENT_MESSAGES.get(owner_id, {}).get(chat_id, []))
    return ids[-limit:] if limit else ids


def register_bot(bot, owner_id: int):
    """Called by BotHostManager after polling starts."""
    bot_id = safe_bot_id(bot)
    if bot_id:
        BOT_OWNERS[bot_id] = owner_id
        bots = TENANT_BOTS.setdefault(owner_id, [])
        if not any(safe_bot_id(existing) == bot_id for existing in bots):
            bots.append(bot)
        # patch bot.send_message so outgoing text is fonted for this tenant
        try:
            from hosted_bots.commands_fonts import patch_bot_font
            patch_bot_font(bot, owner_id)
        except Exception:
            pass


def unregister_bot(bot):
    bot_id = safe_bot_id(bot)
    if bot_id:
        BOT_OWNERS.pop(bot_id, None)
        for owner_id, bots in list(TENANT_BOTS.items()):
            TENANT_BOTS[owner_id] = [b for b in bots
                                     if safe_bot_id(b) != bot_id]
            if not TENANT_BOTS[owner_id]:
                TENANT_TASKS.pop(owner_id, None)


def is_platform_operator(uid: int) -> bool:
    return uid == config.OWNER_ID or uid in PLATFORM_SUDO


def is_tenant_operator(uid: int, owner_id) -> bool:
    """True when the user may drive this tenant's bots: the tenant themself
    or a platform operator (platform-wide access, mirroring the ``s!``
    super-owner semantics of the userbot)."""
    return uid == owner_id or is_platform_operator(uid)


# ---------------------------------------------------------------------- #
# task registry (per tenant)
# ---------------------------------------------------------------------- #
def _features(owner_id) -> dict:
    return TENANT_TASKS.setdefault(owner_id, {})


def _feature_dict(owner_id, feature: str) -> dict:
    return _features(owner_id).setdefault(feature, {})


def cancel_tasks(owner_id, feature: str, chat_id):
    """Cancel every task of one feature in one chat for this tenant."""
    item = _feature_dict(owner_id, feature).pop(chat_id, None)
    if item is None:
        # also ensure NC worker entry cleanup
        if feature == "nc":
            _get_nc_workers_for(owner_id).pop(chat_id, None)
        return
    tasks = item if isinstance(item, list) else [item]
    for t in tasks:
        if not t.done():
            t.cancel()
    # also cleanup nc worker slot if present
    if feature == "nc":
        _get_nc_workers_for(owner_id).pop(chat_id, None)


def cancel_all_chat(owner_id, chat_id):
    for feature in FEATURES:
        cancel_tasks(owner_id, feature, chat_id)
    pop_meta(owner_id, chat_id)


def _cancel_task_list(task_list):
    for task in task_list:
        if task is not None and not task.done():
            task.cancel()


def start_tasks(owner_id, feature: str, chat_id, tasks: list):
    chat_tasks = _feature_dict(owner_id, feature)
    old = chat_tasks.pop(chat_id, None)
    if old is not None:
        _cancel_task_list(old if isinstance(old, list) else [old])
    task_list = list(tasks)
    chat_tasks[chat_id] = task_list
    return task_list


def start_multi(owner_id, feature: str, chat_id, loop_fn, *args):
    """Start loop_fn(bot, chat_id, *args) for EVERY bot of the tenant."""
    bots = tenant_bots(owner_id)
    if not bots:
        return []
    # A Telegram group update is delivered to every hosted bot.  The first
    # bot that handles it starts the tenant's workers; the other copies of
    # the same update must not cancel and recreate those workers.
    existing = _feature_dict(owner_id, feature).get(chat_id)
    if existing is not None:
        active = [t for t in (existing if isinstance(existing, list)
                              else [existing]) if not t.done()]
        if active:
            return active
    token = _CURRENT_OWNER.set(owner_id)
    try:
        tasks = [asyncio.create_task(loop_fn(b, chat_id, *args)) for b in bots]
    finally:
        _CURRENT_OWNER.reset(token)
    start_tasks(owner_id, feature, chat_id, tasks)
    return tasks


def is_feature_active(owner_id, feature: str, chat_id) -> bool:
    """Check if a feature is currently running in a chat."""
    item = _feature_dict(owner_id, feature).get(chat_id)
    if item is None:
        return False
    tasks = item if isinstance(item, list) else [item]
    alive = [t for t in tasks if not t.done()]
    return len(alive) > 0


def tenant_task_summary(owner_id) -> list:
    """Active features per chat for one tenant (status display)."""
    out = []
    for feature, chats in _features(owner_id).items():
        for chat_id, item in chats.items():
            tasks = item if isinstance(item, list) else [item]
            alive = [t for t in tasks if not t.done()]
            if alive:
                out.append((feature, chat_id, len(alive)))
    return out


# ---------------------------------------------------------------------- #
# watchdog (memory hygiene across ALL tenants)
# ---------------------------------------------------------------------- #
async def watchdog_loop():
    while True:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise
        for owner_id in list(TENANT_TASKS.keys()):
            for feature in list(_features(owner_id).keys()):
                for chat_id in list(_feature_dict(owner_id, feature).keys()):
                    item = _feature_dict(owner_id, feature).get(chat_id)
                    if item is None:
                        continue
                    tasks = item if isinstance(item, list) else [item]
                    alive = [t for t in tasks if not t.done()]
                    if alive:
                        _feature_dict(owner_id, feature)[chat_id] = alive
                    else:
                        cancel_tasks(owner_id, feature, chat_id)


# ---------------------------------------------------------------------- #
# shared action helpers (flood-safe)
# ---------------------------------------------------------------------- #
def _sleep_gate():
    # Kept for compatibility with older loop callers; tenant-aware loops use
    # tenant_delay() below.
    owner_id = _CURRENT_OWNER.get()
    if owner_id is not None:
        return tenant_delay(owner_id)
    if GLOBAL_DELAY:
        return GLOBAL_DELAY
    return 0


def tenant_delay(owner_id) -> float:
    return max(0.0, float(TENANT_DELAYS.get(owner_id, 0.0) or 0.0))


async def flood_safe(coro_factory, retry_delay: float = None, pace=None,
                     log=None):
    """Call an awaitable factory, handling flood/timed out/network errors
    the same way every loop does. Flood waits are honored up to a cap
    (rate-aware backoff) so short waits aren't immediately retried — but a
    long flood never freezes a loop forever.

    ``pace`` overrides the post-success cooperative yield. Passing an explicit
    value matters because the caller used to sleep *again* after this returned,
    which silently multiplied any configured delay (see ``_nc_worker``).

    Returns True on success, False on a handled failure.
    """
    try:
        await coro_factory()
        await asyncio.sleep(_sleep_gate() if pace is None else pace)
        return True
    except asyncio.CancelledError:
        raise
    except RetryAfter as e:
        await asyncio.sleep(_flood_wait(e))
        return False
    except (TimedOut, NetworkError):
        await asyncio.sleep(0)
        return False
    except Exception as e:
        # Previously swallowed with a bare `return False`. That is how a
        # permanently failing NC worker (bot demoted, chat deleted, bad title)
        # looked identical to a healthy one: no log line, no status change,
        # just no progress. Surface it instead.
        if log is not None:
            log.info("flood_safe handled error: %s: %s", type(e).__name__, e)
        await asyncio.sleep(0)
        return False


def _flood_wait(exc) -> float:
    """Bounded delay for a Telegram flood-wait: honor the requested wait up
    to config.FLOOD_SLEEP_THRESHOLD (rate-aware backoff) so short floods are
    actually waited out instead of immediately hammered again."""
    cap = int(getattr(config, "FLOOD_SLEEP_THRESHOLD", 0) or 60)
    cap = max(1, cap)
    try:
        wait = float(getattr(exc, "retry_after",
                             getattr(exc, "seconds", 0))) or 0
    except (TypeError, ValueError):
        wait = 0
    if wait <= 0:
        return 0
    return min(wait, cap)


def protected_target(owner_id, target_id) -> bool:
    """Supreme-network protection (premium tenants only)."""
    if DB is None or target_id is None:
        return False
    import coordination
    return coordination.is_protected(DB, owner_id, target_id)


def tenant_premium(owner_id) -> bool:
    if DB is None:
        return True
    import tiers
    return tiers.is_premium(DB, owner_id)


# ---------------------------------------------------------------------- #
# per-owner photo store (savephoto / startphoto)
# ---------------------------------------------------------------------- #
PHOTOS_FILE = "tenant_photos.json"
_PHOTOS: dict = {}          # owner_id(str) -> {chat_id(str): [file_id]}
_photos_loaded = False


def _load_photos():
    global _PHOTOS, _photos_loaded
    if _photos_loaded:
        return
    try:
        try:
            if os.path.exists(PHOTOS_FILE):
                with open(PHOTOS_FILE, encoding="utf-8") as f:
                    data = json.load(f)
        except (OSError, ValueError, json.JSONDecodeError):
            data = None
        _PHOTOS = data if isinstance(data, dict) else {}
    finally:
        _photos_loaded = True


def _save_photos():
    if not isinstance(_PHOTOS, dict):
        return
    try:
        with open(PHOTOS_FILE, "w", encoding="utf-8") as f:
            json.dump(_PHOTOS, f)
    except OSError:
        pass


def save_photo(owner_id, chat_id, file_id):
    _load_photos()
    key = str(owner_id)
    _PHOTOS.setdefault(key, {}).setdefault(str(chat_id), [])
    if file_id not in _PHOTOS[key][str(chat_id)]:
        _PHOTOS[key][str(chat_id)].append(file_id)
    _save_photos()


def photos_for(owner_id, chat_id) -> list:
    _load_photos()
    key = str(owner_id)
    if key not in _PHOTOS:
        return []
    return list(_PHOTOS.get(key, {}).get(str(chat_id), []))


def clear_photos(owner_id, chat_id=None):
    _load_photos()
    key = str(owner_id)
    if key not in _PHOTOS:
        return
    if chat_id is None:
        _PHOTOS.pop(key, None)
    else:
        _PHOTOS.get(key, {}).pop(str(chat_id), None)
    _save_photos()


# ---------------------------------------------------------------------- #
# active-task persistence (bbt-style: save fn name + text per chat)
# ---------------------------------------------------------------------- #
NC_LOOP_REGISTRY = {}  # fn name -> coroutine (filled by loops import chain)
META = {}              # (owner_id, chat_id) -> {"feature","fn","text"}

# per-chat NC workers: owner_id -> chat_id -> worker info dict
_NC_WORKERS = {}


def _get_nc_workers_for(owner_id):
    return _NC_WORKERS.setdefault(owner_id, {})


async def _nc_worker(owner_id, chat_id, frames, delay=0.0):
    """Worker that cycles frames and applies them to every tenant bot.

    Frames is a list of title strings. The worker updates its metadata dict so
    a status command can display progress to users.

    Pacing: exactly ONE cooperative yield per API call, and by default that
    yield is zero — NC runs at whatever speed Telegram accepts, with no
    artificial ceiling. The previous version slept three times per title
    change (once inside ``flood_safe``, once per bot, once per frame), so any
    delay an operator configured was silently applied 3x, and even at delay=0
    it burned three event-loop round-trips per rename.

    The only thing that slows this loop down is *failure*. A worker whose bot
    was demoted or whose chat was deleted used to spin at full API speed
    forever, which is the fastest way to lose an account to flood control. The
    backoff below fires solely on consecutive failures and resets to zero on
    the first success, so it never throttles a healthy worker.
    """
    log = get_logger("supreme.hosted.ncworker")
    i = 0
    failures = 0
    workers = _get_nc_workers_for(owner_id)
    meta = workers.get(chat_id) or {}

    def pace():
        # Single authoritative pacing value for this owner/worker.
        return delay or tenant_delay(owner_id)

    try:
        while True:
            if not frames:
                await asyncio.sleep(pace() or 1.0)
                continue
            title = frames[i % len(frames)]
            # update progress index in the worker metadata
            try:
                meta['index'] = i
                meta['last_activity'] = datetime.now().timestamp()
            except Exception:
                pass
            bots = tenant_bots(owner_id)
            if not bots:
                # No bots to act on. This is an idle wait, not pacing, so it
                # must not be zero — otherwise the worker hot-spins a full
                # core while the tenant has nothing hosted.
                await asyncio.sleep(max(pace(), 1.0))
                continue

            ok_any = False
            for b in bots:
                async def _set(bot=b):
                    await bot.set_chat_title(chat_id, title)
                if await flood_safe(_set, pace=pace(), log=log):
                    ok_any = True

            if ok_any:
                failures = 0
            else:
                failures += 1
                # Bounded exponential backoff, failure-only: 1s -> 60s cap.
                backoff = min(60.0, 2 ** min(failures, 6))
                if failures in (1, 5, 20) or failures % 60 == 0:
                    log.info("nc worker owner=%s chat=%s failing (%d in a row); "
                             "backing off %.1fs. Check bot admin rights / "
                             "title length.", owner_id, chat_id, failures,
                             backoff)
                try:
                    meta['errors'] = failures
                    meta['last_error'] = datetime.now().timestamp()
                except Exception:
                    pass
                await asyncio.sleep(backoff)
                continue

            i += 1
    except asyncio.CancelledError:
        log.info("nc worker cancelled owner=%s chat=%s", owner_id, chat_id)
        # cleanup worker entry
        try:
            _get_nc_workers_for(owner_id).pop(chat_id, None)
        except Exception:
            pass
        raise


def start_nc(owner_id, chat_id, frames, fn_name=None, text=None, delay=0.0):
    """Start or replace the per-owner:chat NC worker using provided frames.
    Cancels any existing NC worker for this owner/chat and stores the task in
    TENANT_TASKS under feature 'nc' for compatibility with existing stop commands.
    """
    workers = _get_nc_workers_for(owner_id)
    old = workers.pop(chat_id, None)
    if old is not None:
        # old may be either a task or a dict containing task info
        old_task = old.get('task') if isinstance(old, dict) else old
        if old_task is not None and not old_task.done():
            old_task.cancel()
    token = _CURRENT_OWNER.set(owner_id)
    try:
        task = asyncio.create_task(
            _nc_worker(owner_id, chat_id, list(frames), delay))
    finally:
        _CURRENT_OWNER.reset(token)
    workers[chat_id] = {'task': task, 'frames': list(frames), 'index': 0,
                         'fn': fn_name, 'text': text or '', 'delay': delay}
    # also register in TENANT_TASKS so existing stop commands still work
    start_tasks(owner_id, "nc", chat_id, [task])
    if fn_name:
        set_meta(owner_id, chat_id, "nc", fn_name, text or "")
    return task


def set_meta(owner_id, chat_id, feature: str, fn_name: str, text: str):
    if fn_name:
        META[(owner_id, chat_id)] = {"feature": feature, "fn": fn_name,
                                     "text": text}


def pop_meta(owner_id, chat_id):
    META.pop((owner_id, chat_id), None)


def get_nc_status(owner_id, chat_id):
    """Return status dict for NC worker for owner/chat or None."""
    try:
        w = _get_nc_workers_for(owner_id).get(chat_id)
        if not w:
            return None
        status = {
            'running': (w.get('task').done() is False) if isinstance(w, dict) else True,
            'frames': len(w.get('frames')) if isinstance(w, dict) else 0,
            'index': w.get('index') if isinstance(w, dict) else 0,
            'fn': w.get('fn') if isinstance(w, dict) else None,
            'text': w.get('text') if isinstance(w, dict) else None,
            'last_activity': w.get('last_activity') if isinstance(w, dict) else None,
        }
        return status
    except Exception:
        return None


def save_active(owner_id):
    """Persist running loop fns per chat for one tenant."""
    state = active_state(owner_id)
    fresh = {"nc": {}, "spam": {}}
    for feature, chats in _features(owner_id).items():
        if feature not in fresh:
            continue
        for chat_id, item in chats.items():
            tasks = item if isinstance(item, list) else [item]
            if any(not t.done() for t in tasks):
                meta = META.get((owner_id, chat_id), {})
                fresh[feature][str(chat_id)] = {
                    "fn": meta.get("fn", ""),
                    "text": meta.get("text", ""),
                }
    for k in ("nc", "spam"):
        state[k] = fresh[k]
    path = os.path.join("state", f"active_{owner_id}.json")
    try:
        os.makedirs("state", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except OSError:
        pass


def active_state(owner_id) -> dict:
    path = os.path.join("state", f"active_{owner_id}.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or {}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def restore_active(owner_id):
    """Recreate persisted loops after reboot (called by host manager)."""
    restored = 0
    for feature, chats in active_state(owner_id).items():
        if feature not in ("nc", "spam"):
            continue
        for chat_id, meta in chats.items():
            try:
                chat_id = int(chat_id)
            except (TypeError, ValueError):
                continue
            meta = meta if isinstance(meta, dict) else {}
            fn_name = meta.get("fn")
            text = meta.get("text", "")
            if fn_name and fn_name in NC_LOOP_REGISTRY:
                fn = NC_LOOP_REGISTRY[fn_name]
                tasks = [asyncio.create_task(fn(b, chat_id, text))
                         for b in tenant_bots(owner_id)]
                start_tasks(owner_id, feature, chat_id, tasks)
                set_meta(owner_id, chat_id, feature, fn_name, text)
                restored += 1
    if restored:
        logger.info("restored %d active task groups for owner %s",
                    restored, owner_id)
    return restored