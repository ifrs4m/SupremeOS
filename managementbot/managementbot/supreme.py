#!/usr/bin/env python3
"""SUPREME-UB entry point — process supervisor.

    py supreme.py                 (Windows)
    python3 supreme.py            (Linux / Azure)

Two topologies
--------------
**sharded** (default, ``SUPREME_MODE=auto`` or ``sharded``)::

    supreme.py  (supervisor — spawns, monitors, restarts; no Telegram work)
      ├─ shard.worker --role host --shard 0..N-1   polling bots, 1 loop each
      ├─ shard.worker --role ub   --shard 0..M-1   MTProto accounts
      └─ shard.worker --role lead                  management bot + proxies

Each process has its own asyncio event loop and therefore its own core.
That is the whole point: Python runs bytecode on one thread at a time, so
the old single-process layout could only ever use ~1 of an 8-vCPU VM, and
any CPU-heavy work (MTProto AES on an upload, HPACK framing on a Bot API
call) blocked every other bot's reply until it finished.

**single** (``SUPREME_MODE=single``) runs the original in-process topology
— management bot, hosted bots and userbots all on one loop. Kept for
debugging and for small deployments; it is what the code did before
sharding, byte for byte.

Shard sizing is automatic (see ``shard.topology.default_shard_counts``) and
overridable with ``SUPREME_SHARD_COUNT`` / ``SUPREME_UB_SHARDS``.

Environment
-----------
    SUPREME_MODE            auto | sharded | single     (default auto)
    SUPREME_SHARD_COUNT     hosted-bot processes        (default: sized to CPU)
    SUPREME_UB_SHARDS       userbot processes           (default: sized to CPU)
    SUPREME_SHARD_MAP       "owner:shard,..." manual rebalance
    SUPREME_SKIP_BOT        true -> lead runs without the management bot
    SUPREME_SHARD_WAIT      seconds the lead waits for shards (default 90)
"""
import logging
import os
import sys
import time

# Anchor every relative path (sessions/, data/, .env, state/, logs/) to the
# project root, no matter which directory the script is launched from.
os.chdir(os.path.dirname(os.path.abspath(__file__)))
if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import config                              # noqa: E402
from shard import registry                             # noqa: E402
from shard.topology import default_shard_counts        # noqa: E402

logger = logging.getLogger("supreme.main")


def banner():
    lines = [
        "███████╗██╗   ██╗██████╗ ██████╗ ███████╗███╗   ███╗███████╗",
        "██╔════╝██║   ██║██╔══██╗██╔══██╗██╔════╝████╗ ████║██╔════╝",
        "███████╗██║   ██║██████╔╝██████╔╝█████╗  ██╔████╔██║█████╗  ",
        "╚════██║██║   ██║██╔═══╝ ██╔══██╗██╔══╝  ██║╚██╝╚██║██╔══╝  ",
        "███████║██████╔╝██║     ██║  ██║███████╗██║ ╚═╝ ██║███████╗",
        "╚══════╝ ╚═════╝ ╚═╝     ╚═╝  ╚═╝╚══════╝╚═╝     ╚═╝╚══════╝",
    ]
    for line in lines:
        print(f"\033[96m{line}\033[0m")
    print("\033[93mMulti-user userbot platform — one bot, many accounts\033[0m\n")


# ---------------------------------------------------------------------- #
# mode resolution
# ---------------------------------------------------------------------- #
def resolve_mode() -> str:
    """``sharded`` or ``single``.

    ``auto`` picks sharded unless the operator pinned every shard count to
    1, in which case spawning 3 processes to do what 1 can is pure overhead.
    """
    mode = (os.getenv("SUPREME_MODE", "auto") or "auto").strip().lower()
    if mode in ("sharded", "shard", "multi"):
        return "sharded"
    if mode in ("single", "legacy", "inprocess", "in-process"):
        return "single"

    host = os.getenv("SUPREME_SHARD_COUNT")
    ub = os.getenv("SUPREME_UB_SHARDS")
    if host is not None or ub is not None:
        try:
            if int(host or 1) <= 1 and int(ub or 1) <= 1:
                return "single"
        except ValueError:
            pass
    return "sharded"


def apply_default_sizing() -> tuple:
    """Export computed shard counts so children see the same numbers.

    Workers read the environment (for ``SUPREME_SHARD_MAP`` and the plan),
    and the lead derives its routing table from the same values. Computing
    once here and exporting removes any chance of the supervisor and a
    worker disagreeing about how many shards exist — which would silently
    strand a tenant on a shard nobody polls.
    """
    host_default, ub_default = default_shard_counts()
    host = int(os.getenv("SUPREME_SHARD_COUNT") or host_default)
    ub = int(os.getenv("SUPREME_UB_SHARDS") or ub_default)
    host, ub = max(1, host), max(1, ub)
    os.environ["SUPREME_SHARD_COUNT"] = str(host)
    os.environ["SUPREME_UB_SHARDS"] = str(ub)
    return host, ub


# ---------------------------------------------------------------------- #
# sharded topology
# ---------------------------------------------------------------------- #
def run_sharded() -> int:
    from runtime import InstanceLock, setup_shard_logging
    from shard.supervisor import Supervisor, install_signal_handlers

    n_host, n_ub = apply_default_sizing()
    setup_shard_logging("supervisor")

    lock = InstanceLock("supervisor")
    if not lock.acquire():
        print("[SUPREME] A supervisor is already running. Stop it first.")
        return 1

    sup = Supervisor(run_lead=not _skip_bot())
    try:
        logger.info("topology: %d host shard(s) + %d userbot shard(s) + %s",
                    n_host, n_ub, "lead" if sup.run_lead else "no lead")
        logger.info("shard plan: %s", sup.plan.describe())
        sup.prepare()
        sup.start_workers()
        return sup.supervise()
    except KeyboardInterrupt:
        print("\nBye.")
        return 0
    finally:
        sup.shutdown()
        lock.release()


def _skip_bot() -> bool:
    return (os.getenv("SUPREME_SKIP_BOT", "") or "").strip().lower() == "true"


# ---------------------------------------------------------------------- #
# single-process topology (the pre-sharding behaviour)
# ---------------------------------------------------------------------- #
async def main() -> int:
    """Run the whole platform in one process on one event loop.

    Retained for debugging and small deployments. Everything here is the
    original flow: database -> userbot manager -> management bot ->
    supervisor loop -> hosted bots.
    """
    import asyncio

    import runtime
    from database import Database
    from ffmpeg import ffmpeg_available
    from logger import setup_logging
    from management_bot import ManagementBot
    from session_manager import ensure_dirs
    from userbot_manager import UserbotManager
    from bot_hosting import BotHostManager

    setup_logging()
    runtime.install_event_loop_policy()
    config.validate()
    ensure_dirs()
    config.ensure_dirs()
    banner()

    ffmpeg_available()          # init once; shared by every instance

    db = Database()
    runtime.apply_multiprocess_pragmas(db._conn)

    manager = UserbotManager(db)
    host = BotHostManager(db=db)
    mgmt = ManagementBot(db=db, manager=manager, host=host)
    manager.set_notifier(mgmt.notify)

    await manager.restore_accounts()
    if _skip_bot():
        logger.info("SUPREME_SKIP_BOT=true — management bot not started "
                    "(headless mode)")
    else:
        await mgmt.start()
    await manager.start_supervisor()

    await host.start_all()      # tenant-hosted polling bots

    logger.info("SUPREME online (single process) — %d accounts managed, "
                "%d hosted bots", len(manager.instances), len(host.apps))
    try:
        code = await mgmt.wait_until_stopped()
    finally:
        await host.stop_all()
        await mgmt.stop()
        await manager.shutdown()
        # The AI path keeps one shared aiohttp session per process; closing it
        # here is what stops aiohttp logging "Unclosed client session" on the
        # way out.
        try:
            from hosted_bots.ai import close_ai_session
            await close_ai_session()
        except Exception as e:
            logger.debug("AI session close failed: %s", e)
        db.close()
        logger.info("SUPREME shut down cleanly")
    return 1 if getattr(mgmt, "restart_requested", False) else int(code or 0)


def run_single() -> int:
    """Single-process entry with the original crash-restart supervisor."""
    import asyncio

    from runtime import InstanceLock, setup_shard_logging
    setup_shard_logging("single")
    banner()

    lock = InstanceLock("supreme")
    if not lock.acquire():
        print("[SUPREME] Already running. Stop that instance first, "
              "then start again.")
        return 1

    attempt = 0
    try:
        while True:
            code = 0
            try:
                code = asyncio.run(main()) or 0
            except KeyboardInterrupt:
                print("\nBye.")
                break
            except SystemExit as e:
                if e.code in (0, None):
                    break
                logger.exception("Exited with code %s", e.code)
                code = e.code if isinstance(e.code, int) else 1
            except Exception as e:
                logger.exception("Fatal error: %s", e)
                code = 1
            if code in (0, None):
                break                       # clean shutdown (Ctrl+C / stop)
            attempt += 1
            backoff = min(5 * attempt, 60)
            logger.warning("Restarting in %ds (attempt %d)", backoff, attempt)
            time.sleep(backoff)
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    config.validate()
    mode = resolve_mode()
    if mode == "single":
        sys.exit(run_single())
    sys.exit(run_sharded())
