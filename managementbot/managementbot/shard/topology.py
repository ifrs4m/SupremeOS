"""Shard topology — who owns what, and which process runs it.

The one hard constraint
-----------------------
**Every bot belonging to one tenant must live in the SAME shard.**

``hosted_bots/core.py`` keeps all task state in per-process dicts keyed by
``owner_id`` (``BOT_OWNERS`` / ``TENANT_BOTS`` / ``TENANT_TASKS``), and
``core.start_multi()`` fans a command out by iterating
``tenant_bots(owner_id)`` and creating local ``asyncio`` tasks. If a
tenant's bots were split across two processes, ``start_multi`` would only
see the local half and an NC started from bot A would silently run on a
subset of the tenant's bots.

So the shard key is ``owner_id``, never the bot token. That also keeps
``core.restore_active(owner_id)`` correct, since the persisted loop state
lives in ``state/active_<owner_id>.json`` and must be restored by the
process that will actually run those loops.

Balancing
---------
``owner_id % shard_count`` is used by default: deterministic, stable across
restarts, needs no coordination and no persisted assignment table. Its weak
spot is a single tenant owning most of the fleet (they'd all land on one
shard). ``SUPREME_SHARD_MAP`` lets you pin specific owners to specific
shards to rebalance by hand without touching code.
"""
from __future__ import annotations

import json
import os
import re
from typing import Dict, List, Optional, Tuple

TOKEN_RE = re.compile(r"^\d{5,12}:[A-Za-z0-9_-]{35}$")

EXTRA_BOTS_FILE = "extra_bots.txt"
CLONED_BOTS_FILE = "cloned_bots.json"


def looks_like_token(text: str) -> bool:
    """True when a pasted message is exactly a Telegram bot token."""
    return bool(TOKEN_RE.fullmatch((text or "").strip()))


# ---------------------------------------------------------------------- #
# shard plan
# ---------------------------------------------------------------------- #
class ShardPlan:
    """Decides which shard index a given owner belongs to."""

    def __init__(self, shard_count: int = 1, shard_map: Optional[Dict[int, int]] = None):
        self.shard_count = max(1, int(shard_count))
        self.shard_map = dict(shard_map or {})

    def shard_for(self, owner_id) -> int:
        """Shard index owning ``owner_id`` (stable across restarts)."""
        try:
            oid = int(owner_id)
        except (TypeError, ValueError):
            return 0
        if oid in self.shard_map:
            return self.shard_map[oid] % self.shard_count
        # Python's % on a negative int returns a non-negative result for a
        # positive modulus, so negative owner ids stay in range.
        return oid % self.shard_count

    def owns(self, owner_id, shard_index: int) -> bool:
        return self.shard_count <= 1 or self.shard_for(owner_id) == shard_index

    def filter_owners(self, owner_ids, shard_index: int) -> List[int]:
        return [o for o in owner_ids if self.owns(o, shard_index)]

    def describe(self) -> str:
        base = f"{self.shard_count} shard(s)"
        if self.shard_map:
            pinned = ", ".join(f"{k}->{v}" for k, v in sorted(self.shard_map.items()))
            return f"{base}, pinned: {pinned}"
        return base


def plan_from_env() -> ShardPlan:
    """Build the shard plan from environment config.

    ``SUPREME_SHARD_COUNT``  number of hosted-bot shards   (default 1)
    ``SUPREME_UB_SHARDS``    number of userbot shards      (default = above)
    ``SUPREME_SHARD_MAP``    "owner:shard,owner:shard,..." manual rebalance
    """
    count = _env_int("SUPREME_SHARD_COUNT", 1)
    raw = os.getenv("SUPREME_SHARD_MAP", "")
    shard_map: Dict[int, int] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        owner, _, idx = part.partition(":")
        try:
            shard_map[int(owner.strip())] = int(idx.strip())
        except ValueError:
            continue
    return ShardPlan(count, shard_map)


def ub_shard_count() -> int:
    return max(1, _env_int("SUPREME_UB_SHARDS", _env_int("SUPREME_SHARD_COUNT", 1)))


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------- #
# hosted-bot token discovery
# ---------------------------------------------------------------------- #
def discover_host_tokens(default_owner_id: int) -> Tuple[List[str], Dict[str, int]]:
    """All hosted-bot tokens plus the token -> owner_id map.

    Mirrors ``BotHostManager.load_tokens()`` exactly (env ``BOT_TOKENS``,
    then ``extra_bots.txt``, then ``cloned_bots.json``), so sharded and
    single-process modes see an identical fleet. Kept here as a free
    function so the supervisor can compute the shard plan *before* any
    worker imports telegram libraries.

    Returns (tokens_in_discovery_order, owners_by_token). Tokens with no
    explicit owner belong to ``default_owner_id``.
    """
    tokens: List[str] = []
    owners: Dict[str, int] = {}

    for raw in os.environ.get("BOT_TOKENS", "").split(","):
        t = raw.strip()
        if t and t not in tokens:
            tokens.append(t)

    if os.path.exists(EXTRA_BOTS_FILE):
        try:
            with open(EXTRA_BOTS_FILE, encoding="utf-8") as f:
                for line in f:
                    t = line.strip()
                    if t and t not in tokens:
                        tokens.append(t)
        except OSError:
            pass

    if os.path.exists(CLONED_BOTS_FILE):
        try:
            with open(CLONED_BOTS_FILE, encoding="utf-8") as f:
                data = json.load(f)
            for record in data.get("bots", []):
                token = str(record.get("token", "")).strip()
                try:
                    owner_id = int(record.get("owner_id", 0))
                except (TypeError, ValueError):
                    owner_id = 0
                if token and owner_id:
                    if token not in tokens:
                        tokens.append(token)
                    owners[token] = owner_id
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass

    return tokens, owners


def tokens_for_shard(tokens: List[str], owners: Dict[str, int],
                     plan: ShardPlan, shard_index: int,
                     default_owner_id: int,
                     lead_token: str = "") -> List[str]:
    """Subset of ``tokens`` this shard should poll.

    The management bot's own token is excluded unless ``cloned_bots.json``
    explicitly assigns it an owner — the lead process already polls it, and
    two pollers on one token split the update stream between them, which
    silently breaks login flows.
    """
    out: List[str] = []
    for token in tokens:
        if lead_token and token == lead_token and token not in owners:
            continue
        owner = owners.get(token, default_owner_id)
        if plan.owns(owner, shard_index):
            out.append(token)
    return out


# ---------------------------------------------------------------------- #
# userbot account discovery
# ---------------------------------------------------------------------- #
def accounts_for_shard(db, plan: ShardPlan, shard_index: int) -> List[dict]:
    """Account rows this userbot shard should restore.

    Reads the same ``db.all_accounts()`` the unsharded
    ``UserbotManager.restore_accounts()`` does, then filters by the shard
    plan. Done here (not inside the manager) so the manager class stays
    untouched and its unit tests keep passing.
    """
    try:
        rows = db.all_accounts()
    except Exception:
        return []
    out = []
    for row in rows or []:
        try:
            owner_id = row["owner_id"]
        except (KeyError, TypeError, IndexError):
            continue
        if plan.owns(owner_id, shard_index):
            out.append(dict(row))
    return out


def owner_ids_for_shard(db, plan: ShardPlan, shard_index: int) -> List[int]:
    return [int(a["owner_id"]) for a in accounts_for_shard(db, plan, shard_index)
            if str(a.get("owner_id", "")).lstrip("-").isdigit()]


# ---------------------------------------------------------------------- #
# naming
# ---------------------------------------------------------------------- #
def shard_name(role: str, index: int = 0, count: int = 1) -> str:
    """Stable process/registry name, e.g. ``host-0``, ``ub-1``, ``lead``."""
    if count <= 1 and role in ("host", "ub"):
        return f"{role}-0"
    return f"{role}-{index}"


def parse_shard_name(name: str) -> Tuple[str, int]:
    role, _, idx = name.rpartition("-")
    if not role:
        return name, 0
    try:
        return role, int(idx)
    except ValueError:
        return name, 0


# ---------------------------------------------------------------------- #
# default sizing
# ---------------------------------------------------------------------- #
def default_shard_counts() -> Tuple[int, int]:
    """Sensible shard counts for this machine when nothing is configured.

    The platform is bound by *cores*, not RAM: every process needs roughly
    one core to stay responsive, and the lead process needs one too. So we
    leave a core for the lead and for the OS, and split the rest between
    the two fleets — weighted toward hosted bots, because a tenant's NC
    command fans out across all of their bots at once and that fan-out is
    what saturates a shard.

    8 vCPU  -> 4 host shards + 2 ub shards + lead  = 7 processes
    4 vCPU  -> 2 host shards + 1 ub shard  + lead  = 4 processes
    2 vCPU  -> 1 host shard  + 1 ub shard  + lead  = 3 processes
    """
    try:
        cpus = len(os.sched_getaffinity(0))     # cgroup/container aware
    except AttributeError:
        cpus = os.cpu_count() or 2
    budget = max(1, cpus - 1)                   # reserve one for the lead + OS
    # Hosted bots get the larger share: an NC command fans out across every
    # bot a tenant owns *simultaneously*, so one tenant can saturate a shard
    # on its own. Userbot accounts are mostly idle long-lived MTProto
    # connections whose heavy moments (uploads) are handled by cryptg, which
    # releases the GIL and so parallelises even inside one process.
    host = max(1, min(6, budget * 2 // 3))
    ub = max(1, min(3, budget // 3))
    return host, ub
