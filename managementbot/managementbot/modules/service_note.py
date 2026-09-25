"""Telegram service notifications reader (chat id 777000).

Har connected userbot account ke liye "Telegram" service notifications
(login codes, security alerts, etc.) LIVE capture hote hain aur per-account
ring buffer (data/service_notes/<owner_id>.json) me persist hote hain.

Management bot ke admin panel me bhi, owner-only button manager bot ke
through kisi bhi account ke LAST messages (network se LIVE 5 + persisted
history) nikal sakta hai.

KoI message here kabHI log nahi hota — only file + owner-only view.
"""
import json
import threading
from datetime import datetime
from pathlib import Path

from telethon import events

from config import config
from logger import get_logger

logger = get_logger("supreme.svcnote")

SERVICE_USER = 777000
MAX_KEEP = 50

# Tests override this to a temp dir.
STORE_DIR: str | None = None

_store_lock = threading.RLock()
_LIVE_LISTENERS: dict[int, list] = {}  # owner_id -> [callback(owner_id, entry)]


def add_live_listener(owner_id: int, callback):
    """Register a listener for live 777000 messages on one account.
    callback(owner_id, entry_dict) will be awaited for every new message."""
    lst = _LIVE_LISTENERS.setdefault(owner_id, [])
    if callback not in lst:
        lst.append(callback)


def remove_live_listener(owner_id: int, callback):
    """Unregister a live listener (no-op if already removed)."""
    try:
        lst = _LIVE_LISTENERS.get(owner_id, [])
        if callback in lst:
            lst.remove(callback)
    except Exception:
        pass


def _store_base() -> Path:
    if STORE_DIR:
        return Path(STORE_DIR)
    return Path(config.DATABASE_PATH).parent / "service_notes"


def _store_path(owner_id: int) -> Path:
    return _store_base() / f"{owner_id}.json"


def _msg_dict(m) -> dict:
    """Normalise one Telethon message into a small persisted dict."""
    date = getattr(m, "date", None)
    ts = int(date.timestamp()) if date else 0
    text = getattr(m, "message", None) or getattr(m, "text", "") or ""
    if not isinstance(text, str):
        text = str(text)
    return {
        "id": int(getattr(m, "id", 0) or 0),
        "ts": ts,
        "date": datetime.fromtimestamp(ts).strftime("%d %b %H:%M") if ts else "",
        "text": text.strip()[:4096],
        "kind": "text" if text.strip() else "media",
    }


def read_persisted(owner_id: int) -> list:
    """Newest-first list of captured service messages ({} on none)."""
    with _store_lock:
        try:
            with open(_store_path(owner_id), encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except Exception:
            return []


def persist(owner_id: int, entries: list):
    """Merge new entries (deduped by message id), keep MAX_KEEP, newest first."""
    if not entries:
        return
    with _store_lock:
        path = _store_path(owner_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = []
        seen, merged = set(), []
        for e in list(entries) + list(data):
            mid = e.get("id")
            if mid and mid in seen:
                continue
            if mid:
                seen.add(mid)
            merged.append(e)
        merged.sort(key=lambda e: e.get("ts", 0), reverse=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(merged[:MAX_KEEP], f, ensure_ascii=False)
        tmp.replace(path)


async def fetch_recent(inst, limit: int = 5) -> list:
    """LIVE fetch of the last `limit` messages (777000) for this account.
    Defaults to 5. Never raises for the caller — returns [] on any
    network/peer hiccup (persisted history still shows)."""
    client = getattr(inst, "client", None)
    if client is None:
        return []
    try:
        msgs = await client.get_messages(SERVICE_USER, limit=max(1, limit))
        return [_msg_dict(m) for m in msgs]
    except Exception as e:
        logger.debug("USER:%s live service fetch failed: %s",
                     getattr(inst, "owner_id", "?"), str(e)[:120])
        return []


async def register(inst):
    """Wire one account: prime the store with recent history, then capture
    every new service message LIVE."""
    try:
        recent = await fetch_recent(inst, limit=10)
        if recent:
            persist(inst.owner_id, recent)
    except Exception as e:
        logger.debug("USER:%s service prefill failed: %s",
                     inst.owner_id, str(e)[:120])

    @inst.client.on(events.NewMessage(from_users=SERVICE_USER))
    async def _svc(e):
        try:
            entry = _msg_dict(e.message)
            persist(inst.owner_id, [entry])
            for cb in list(_LIVE_LISTENERS.get(inst.owner_id, [])):
                try:
                    await cb(inst.owner_id, entry)
                except Exception:
                    pass
        except Exception as ex:
            logger.debug("USER:%s service note capture failed: %s",
                         inst.owner_id, str(ex)[:120])