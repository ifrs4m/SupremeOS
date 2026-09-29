"""Shard endpoint registry — how the lead finds each worker's IPC port.

Each worker binds ``127.0.0.1:<ephemeral port>`` and publishes where it
landed. The lead reads the registry to build its routing table.

Why one file per shard instead of one shared registry file
----------------------------------------------------------
A single JSON registry means every worker does read-modify-write on the
same path at the same moment during boot (all shards start concurrently).
Without a cross-platform file lock that races: two workers read the same
base document, each merges only its own entry, last writer wins and one
shard silently disappears from the registry — the lead then reports that
bot as permanently offline.

One file per shard has no contention at all, needs no locking, and a stale
entry is trivially detectable (the recorded PID is gone).
"""
from __future__ import annotations

import json
import os
import time
from typing import Dict, List, Optional

REGISTRY_DIR = os.path.join("state", "ipc")


def _path(name: str) -> str:
    # Names come from shard_name() ("host-0", "ub-1", "lead") — but never
    # trust that, a stray "/" or ".." here would escape the registry dir.
    safe = "".join(c for c in name if c.isalnum() or c in "-_")
    return os.path.join(REGISTRY_DIR, f"{safe}.json")


def publish(name: str, role: str, host: str, port: int, shard_index: int = 0,
            shard_count: int = 1, extra: Optional[dict] = None) -> str:
    """Atomically announce this shard's IPC endpoint. Returns the file path."""
    os.makedirs(REGISTRY_DIR, exist_ok=True)
    doc = {
        "version": 1,
        "name": name,
        "role": role,
        "pid": os.getpid(),
        "host": host,
        "port": int(port),
        "shard_index": int(shard_index),
        "shard_count": int(shard_count),
        "published_at": time.time(),
        "boot_id": _BOOT_ID,
    }
    if extra:
        doc.update(extra)
    path = _path(name)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)          # atomic on both POSIX and Windows
    return path


def unpublish(name: str) -> None:
    try:
        os.remove(_path(name))
    except OSError:
        pass


def read(name: str) -> Optional[dict]:
    try:
        with open(_path(name), encoding="utf-8") as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def discover(role_prefix: str = "") -> Dict[str, dict]:
    """Every currently-published shard, optionally filtered by role prefix."""
    out: Dict[str, dict] = {}
    if not os.path.isdir(REGISTRY_DIR):
        return out
    for entry in sorted(os.listdir(REGISTRY_DIR)):
        if not entry.endswith(".json"):
            continue
        name = entry[:-5]
        if role_prefix and not name.startswith(role_prefix):
            continue
        doc = read(name)
        if doc and _is_fresh(doc):
            out[name] = doc
    return out


def _is_fresh(doc: dict) -> bool:
    """Drop entries whose process is gone (crash without clean unpublish).

    Without this the lead would keep trying to reach a dead port and every
    control-plane call would burn its full connect timeout.
    """
    pid = doc.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    return pid_alive(pid)


def pid_alive(pid: int) -> bool:
    """Cross-platform process-existence probe.

    ``os.kill(pid, 0)`` is broken on Windows and ``ctypes.windll`` does not
    exist on POSIX, so each platform needs its own branch. The previous
    implementation used ``ctypes.windll`` unconditionally, which raised
    ``AttributeError`` on the Azure Linux VM whenever a stale PID file was
    present — i.e. after any unclean shutdown the bot could never start.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            ERROR_ACCESS_DENIED = 5
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if handle:
                k32.CloseHandle(handle)
                return True
            return k32.GetLastError() == ERROR_ACCESS_DENIED
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True               # exists, owned by another user
    except OSError:
        return False
    return True


def clear_stale() -> List[str]:
    """Remove registry entries for dead processes. Returns names removed."""
    removed = []
    if not os.path.isdir(REGISTRY_DIR):
        return removed
    for entry in sorted(os.listdir(REGISTRY_DIR)):
        if not entry.endswith(".json"):
            continue
        name = entry[:-5]
        doc = read(name)
        if doc is None or not _is_fresh(doc):
            unpublish(name)
            removed.append(name)
    return removed


def clear_all() -> None:
    if not os.path.isdir(REGISTRY_DIR):
        return
    for entry in os.listdir(REGISTRY_DIR):
        if entry.endswith(".json"):
            unpublish(entry[:-5])


async def wait_for(expected: List[str], timeout: float = 60.0,
                   poll: float = 0.25) -> Dict[str, dict]:
    """Block until every expected shard has published (or timeout).

    Returns whatever was found — a partial result is still useful, since
    the lead can serve the tenants whose shard did come up and report the
    rest as offline rather than refusing to start at all.
    """
    import asyncio
    deadline = time.monotonic() + timeout
    found: Dict[str, dict] = {}
    while time.monotonic() < deadline:
        found = {name: doc for name, doc in discover().items()
                 if name in expected}
        if all(name in found for name in expected):
            return found
        await asyncio.sleep(poll)
    return found


# One per process: lets the lead distinguish "entry from this boot" from
# "entry a previous incarnation left behind on the same PID after reuse".
_BOOT_ID = f"{os.getpid()}-{int(time.time())}"
