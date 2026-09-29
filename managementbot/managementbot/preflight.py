#!/usr/bin/env python3
"""SUPREME-UB deployment preflight check.

Verifies everything needed to boot before the real process starts:
  .env / config validity, all module imports, command wiring (every
  registration resolves to a real method, every callback is dispatched),
  database access, ffmpeg detection, directory layout, cryptg, and the
  shard topology including the token-partition invariant.

Exit code 0 = ready to deploy, 1 = fix the reported issues. Warnings do not
affect the exit code; they are static-analysis observations worth a look.
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)

FAIL = []
WARN = []
OK = []


def check(name, ok, detail=""):
    """Hard gate: a failure here means the deploy must not proceed."""
    (OK if ok else FAIL).append(f"{name}{' - ' + detail if detail else ''}")
    return ok


def warn(name, ok, detail=""):
    """Soft signal: worth reading, not worth blocking a deploy over.

    Static-analysis style checks belong here. A false positive in a hard gate
    is worse than no gate at all — it trains operators to ignore preflight, or
    to start the bot by bypassing it, which is how a real failure gets past.
    """
    (OK if ok else WARN).append(f"{name}{' - ' + detail if detail else ''}")
    return ok


def main():
    check("python", sys.version_info >= (3, 10), sys.version.split()[0])

    # ---- .env / config ------------------------------------------------
    check(".env exists", os.path.isfile(".env"))
    from config import config
    check("config.validate()", _try(config.validate), "BOT_TOKEN + OWNER_ID set and valid")

    # ---- module imports ----------------------------------------------
    for mod in ("database", "ffmpeg", "logger", "management_bot",
                "security", "session_manager", "task_manager",
                "userbot_manager", "supreme"):
        check(f"import {mod}", _try(lambda m=mod: __import__(m)))

    # ---- directory layout ---------------------------------------------
    from session_manager import ensure_dirs
    check("ensure_dirs()", _try(ensure_dirs))

    # ---- database ------------------------------------------------------
    from database import Database
    db = None
    db_ok = _try(lambda: (Database(), "open ok"))
    check("database open", db_ok)
    if db_ok:
        try:
            db = Database()
            check("accounts table query", db.ping())
        finally:
            if db is not None:
                db.close()

    # ---- ffmpeg --------------------------------------------------------
    from ffmpeg import ffmpeg_available, ffmpeg_executable
    check("ffmpeg available", _try(ffmpeg_available))
    if ffmpeg_available():
        check("ffmpeg binary", _try(ffmpeg_executable), ffmpeg_executable() or "n/a")

    # ---- command wiring (every registered command must resolve) ----------
    # Verified by introspection, not by name-matching. The old version assumed
    # a command "mirror" is handled by "_cmd_mirror"; the codebase aliases
    # freely (mirror -> _cmd_host, auditlog -> _cmd_audit, cases ->
    # _cmd_support_cases), so that assumption produced four permanent false
    # failures that blocked ./start.sh on a healthy tree. What actually has to
    # hold is narrower and checkable exactly: the method each registration
    # points at must exist on the class.
    import management_bot as mb
    src = open(mb.__file__, encoding="utf-8").read()
    cls = mb.ManagementBot

    slash = re.findall(r'CommandHandler\(\s*"(\w+)"\s*,\s*self\.(\w+)', src)
    missing_slash = sorted({f"/{c}->{m}" for c, m in slash
                            if not hasattr(cls, m)})
    check("all /commands resolve to a method", not missing_slash,
          f"{len(slash)} registered; broken: " + ", ".join(missing_slash))

    bang = dict(mb._BANG_COMMANDS)
    missing_bang = sorted(f"!{c}->{m}" for c, m in bang.items()
                          if not hasattr(cls, m))
    check("all !commands resolve to a method", not missing_bang,
          f"{len(bang)} registered; broken: " + ", ".join(missing_bang))

    # Every defined _cmd_* should be reachable; an unreachable one is dead
    # code or a registration that was dropped. Reported as a warning because
    # some are invoked from callbacks rather than registered as commands
    # (e.g. _cmd_mybots_panel), which is legitimate.
    defined = set(re.findall(r"(?:async )?def (_cmd_\w+)\(", src))
    referenced = {m for _, m in slash} | set(bang.values())
    invoked = set(re.findall(r"self\.(_cmd_\w+)\(", src))
    orphaned = sorted(defined - referenced - invoked)
    warn("unreachable _cmd_ handlers", not orphaned,
         ", ".join(orphaned))

    # Callbacks: a literal emitted by callback_data must also appear somewhere
    # else in the module, i.e. in the dispatcher. This tolerates every
    # dispatch style actually used (data == "x", data in ("a","b"),
    # data.startswith("p:")) instead of matching only the first.
    cb_made = set(re.findall(r'callback_data="(\w+)"', src))
    cb_made |= {m.split(":", 1)[0]
                for m in re.findall(r'callback_data=f"(\w+):', src)}
    # Delete every creation site, then whatever is left mentioning the token
    # must be a dispatch site. Counting raw occurrences instead flagged 35
    # perfectly wired buttons, because they are dispatched as
    # data.startswith("mng:") while created as callback_data=f"mng:{ref}".
    dispatch_src = re.sub(r'callback_data=(?:f?"[^"]*")', '', src)
    unhandled = sorted(t for t in cb_made
                       if f'"{t}"' not in dispatch_src
                       and f'"{t}:' not in dispatch_src)
    check("all callbacks dispatched", not unhandled,
          f"{len(cb_made)} emitted; unhandled: " + ", ".join(unhandled))

    check("no legacy /hints in replies", "Send /" not in src and "Use /" not in src)

    # ---- crypto acceleration (userbot upload latency) -------------------
    # Without cryptg, Telethon falls back to pure-Python pyaes and AES-IGE
    # runs ON the event loop thread: measured 1023ms for a 500KB photo and
    # ~17.8s for a 9MB song, versus 0.66ms / 16.2ms with cryptg. This is the
    # single largest latency source in the fleet, so a missing cryptg is a
    # hard failure rather than a warning.
    check("cryptg installed", _try(lambda: __import__("cryptg")),
          "pip install cryptg — otherwise uploads block the event loop for seconds")

    # ---- HTTP version (Bot API client) ----------------------------------
    check("HTTP_VERSION valid", config.HTTP_VERSION in ("1.1", "2"),
          f"HTTP_VERSION={config.HTTP_VERSION!r}")

    # ---- sharding -------------------------------------------------------
    for mod in ("runtime", "remote_host", "remote_manager", "bot_hosting",
                "shard", "shard.ipc", "shard.topology", "shard.registry",
                "shard.roles", "shard.supervisor", "shard.worker"):
        check(f"import {mod}", _try(lambda m=mod: __import__(m, fromlist=["*"])))

    # The worker must accept exactly the roles the topology can emit. A role
    # in --choices with no class behind it fails at worker startup, after the
    # supervisor has already forked, which shows up as a restart loop.
    from shard.topology import (ShardPlan, default_shard_counts,
                                discover_host_tokens, tokens_for_shard)
    host_n, ub_n = default_shard_counts()
    check("shard counts sane", host_n >= 1 and ub_n >= 1,
          f"{host_n} host + {ub_n} ub + 1 lead = {host_n + ub_n + 1} processes")

    plan = ShardPlan(shard_count=host_n)
    check("shard plan builds", _try(lambda: plan.describe()), plan.describe())
    check("every owner maps in range", all(
        0 <= plan.shard_for(o) < host_n for o in (1, 999, 2 ** 40, -7)))

    # Partition invariant: every hosted token must land on exactly one shard.
    # A token on no shard means that bot never polls (silently offline); a
    # token on two shards means duplicate updates and double replies. Both are
    # invisible at runtime, so they are checked here.
    default_owner = int(getattr(config, "OWNER_ID", 0) or 0)
    tokens, owners = discover_host_tokens(default_owner)
    seen, dupes = {}, []
    for idx in range(host_n):
        for tok in tokens_for_shard(tokens, owners, plan, idx, default_owner):
            if tok in seen:
                dupes.append(tok)
            seen[tok] = idx
    check("no token assigned to 2 shards", not dupes,
          "duplicated: " + ", ".join(sorted(dupes)[:3]))
    check("every token assigned to a shard", set(seen) == set(tokens),
          f"{len(tokens) - len(seen)} of {len(tokens)} token(s) unassigned")

    # The registry is how the lead finds its shards; if its directory is not
    # writable every shard publishes nowhere and the fleet looks dead.
    from shard import registry
    check("registry dir writable", _try(lambda: os.makedirs(
        registry.REGISTRY_DIR, exist_ok=True)), registry.REGISTRY_DIR)

    # Views in the lead reach hosted state through self.host. Both host
    # implementations must expose the same accessors or single-process and
    # sharded mode silently disagree (this is exactly how the tenant dashboard
    # came to report "0 active loops" while NC was running).
    from bot_hosting import BotHostManager
    from remote_host import RemoteBotHost
    surface = ("tenant_task_summary", "tenant_bot_count", "tenant_ids",
               "tenant_bot_list", "status_lines", "find_bot", "clone_bot",
               "unhost_bot", "start_all", "stop_all", "is_token_hosted")
    missing = [n for n in surface
               if not (hasattr(BotHostManager, n) and hasattr(RemoteBotHost, n))]
    check("host accessor parity", not missing,
          "missing on one of BotHostManager/RemoteBotHost: " + ", ".join(missing))

    # ---- test suite ----------------------------------------------------
    import unittest
    from tests import (test_commands, test_connect_flow, test_logging,
                       test_multi_user, test_sharding, test_hosted_flags,
                       test_nc_worker, test_ai_session,
                       test_mgmt_host_routing, test_database_multiprocess,
                       test_duplicate_host, test_token_redaction,
                       test_nc_streams)
    modules = (test_commands, test_connect_flow, test_logging, test_multi_user,
               test_sharding, test_hosted_flags, test_nc_worker, test_ai_session,
               test_mgmt_host_routing, test_database_multiprocess,
               test_duplicate_host, test_token_redaction, test_nc_streams)
    runner = unittest.TextTestRunner(stream=open(os.devnull, "w"), verbosity=0)
    suite = unittest.TestSuite(
        unittest.defaultTestLoader.loadTestsFromModule(m) for m in modules)
    result = runner.run(suite)
    check("test suite", result.wasSuccessful(),
          f"{result.testsRun} tests, {len(result.failures) + len(result.errors)} failures")

    # ---- summary --------------------------------------------------------
    print(f"PREFLIGHT: {len(OK)} ok, {len(WARN)} warning(s), {len(FAIL)} failed")
    for msg in OK:
        print(f"  [OK]   {msg}")
    for msg in WARN:
        print(f"  [WARN] {msg}")
    for msg in FAIL:
        print(f"  [FAIL] {msg}")
    return 0 if not FAIL else 1


def _try(fn):
    try:
        fn()
        return True
    except Exception as e:
        return False


if __name__ == "__main__":
    sys.exit(main())
