"""SUPREME worker process entrypoint.

    python -m shard.worker --role host --shard 0 --shards 3
    python -m shard.worker --role ub   --shard 1 --shards 2
    python -m shard.worker --role lead

Each invocation is a full OS process with its own asyncio event loop, its
own database connection and its own IPC endpoint. ``supreme.py`` (the
supervisor) spawns and keeps these alive; nothing here knows about the
others except through the registry and IPC.

Run via ``python -m shard.worker`` (not by file path) so the project root
is importable exactly as it is when ``supreme.py`` imports these modules.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys

logger = logging.getLogger("supreme.worker")


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog="shard.worker", add_help=True)
    p.add_argument("--role", required=True,
                   # "media" is deliberately absent: shard/topology.py never
                   # plans one and shard/roles.py does not define MediaShard,
                   # so accepting it here only produced an ImportError at
                   # worker startup instead of an argument error.
                   choices=["host", "ub", "lead"])
    p.add_argument("--shard", type=int, default=0)
    p.add_argument("--shards", type=int, default=1)
    p.add_argument("--name", default=None,
                   help="registry name (default: <role>-<shard>)")
    p.add_argument("--log-level", default=None)
    return p.parse_args(argv)


def _telethon_exc_registry() -> dict:
    """Map remote exception type names -> local classes.

    ``bot_creator`` catches ``FloodWaitError`` and reads ``.seconds``; if the
    error arrived as an opaque IPC string the wizard would treat a cooldown
    as a hard failure. Registering the classes lets ``ShardClient`` re-raise
    the real thing.
    """
    reg: dict = {}
    try:
        import telethon.errors as te
        for name in dir(te):
            obj = getattr(te, name)
            if isinstance(obj, type) and issubclass(obj, Exception):
                reg[name] = obj
        from telethon.errors.rpcbaseerrors import (RPCError, UnauthorizedError,
                                                   ServerError, BadRequestError,
                                                   TimedOutError)
        for cls in (RPCError, UnauthorizedError, ServerError, BadRequestError,
                    TimedOutError):
            reg[cls.__name__] = cls
    except Exception:
        pass
    try:
        import telegram.error as pe
        for name in dir(pe):
            obj = getattr(pe, name)
            if isinstance(obj, type) and issubclass(obj, Exception):
                reg[name] = obj
    except Exception:
        pass
    # Builtins, so ValueError/KeyError etc. also survive the trip.
    import builtins
    for name in ("ValueError", "TypeError", "KeyError", "RuntimeError",
                 "AttributeError", "OSError", "TimeoutError",
                 "FileNotFoundError", "PermissionError"):
        cls = getattr(builtins, name, None)
        if isinstance(cls, type):
            reg.setdefault(name, cls)
    return reg


async def _run_role(args) -> int:
    import runtime
    from shard import registry
    from shard.topology import plan_from_env

    name = args.name or (args.role if args.role == "lead"
                         else f"{args.role}-{args.shard}")
    runtime.setup_shard_logging(name, level=args.log_level)

    from config import config
    config.validate()
    config.ensure_dirs()

    registry.clear_stale()

    if args.role == "lead":
        return await _run_lead(name, args)

    plan = plan_from_env()
    # The supervisor passes the authoritative shard count on the command
    # line; re-deriving it from the environment here could disagree with
    # what the supervisor computed and leave a tenant owned by nobody.
    shards = max(1, args.shards)
    idx = max(0, args.shard)

    db = runtime.open_shard_db()
    lock = runtime.InstanceLock(name)
    if not lock.acquire():
        logger.error("%s: another worker holds the lock — exiting", name)
        return 1

    stop = asyncio.Event()

    def _request_stop(*_):
        logger.info("%s: shutdown requested", name)
        stop.set()

    for sig in ("SIGTERM", "SIGINT"):
        if hasattr(signal, sig):
            try:
                asyncio.get_running_loop().add_signal_handler(
                    getattr(signal, sig), _request_stop)
            except (NotImplementedError, RuntimeError):
                signal.signal(getattr(signal, sig), _request_stop)

    try:
        if args.role == "host":
            from shard.roles import HostShard
            role = HostShard(idx, shards, plan, db=db)
        elif args.role == "ub":
            from shard.roles import UbShard
            role = UbShard(idx, shards, plan, db=db, notifier=None)
        else:
            logger.error("%s: unknown role", name)
            return 2

        runner = asyncio.create_task(role.run(), name=f"role:{name}")
        waiter = asyncio.create_task(stop.wait(), name="stop-waiter")
        done, pending = await asyncio.wait({runner, waiter},
                                           return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in done:
            exc = task.exception()
            if exc is not None:
                logger.error("%s: role failed: %s: %s", name,
                             type(exc).__name__, exc)
                return 1
        return 0
    finally:
        try:
            db.close()
        except Exception:
            pass
        lock.release()
        runtime.stop_shard_logging()


async def _run_lead(name: str, args) -> int:
    """Management bot + remote proxies to every shard.

    The lead holds no polling bots and no userbot sessions of its own: it is
    the control plane. That keeps its event loop quiet, which is why the
    dashboard and login flows stay responsive no matter how hard the worker
    shards are being driven.
    """
    import runtime
    from shard import registry
    from shard.ipc import ShardClient
    from shard.topology import ShardPlan, plan_from_env, ub_shard_count
    from remote_host import RemoteBotHost
    from remote_manager import RemoteUserbotManager

    plan = plan_from_env()
    ub_count = ub_shard_count()
    exc_registry = _telethon_exc_registry()

    host_names = [f"host-{i}" for i in range(max(1, plan.shard_count))]
    ub_names = [f"ub-{i}" for i in range(max(1, ub_count))]
    expected = host_names + ub_names

    logger.info("%s: waiting for shards %s", name, ", ".join(expected))
    found = await registry.wait_for(expected, timeout=float(
        os.getenv("SUPREME_SHARD_WAIT", "90")))
    missing = [n for n in expected if n not in found]
    if missing:
        logger.warning("%s: shards not up yet: %s — starting anyway, "
                       "they will be picked up when they publish",
                       name, ", ".join(missing))

    host_clients: dict = {}
    for i, sname in enumerate(host_names):
        doc = found.get(sname)
        if doc:
            host_clients[i] = ShardClient(sname, host=doc["host"],
                                          port=int(doc["port"]),
                                          exc_registry=exc_registry)
    ub_clients: dict = {}
    for i, sname in enumerate(ub_names):
        doc = found.get(sname)
        if doc:
            ub_clients[i] = ShardClient(sname, host=doc["host"],
                                        port=int(doc["port"]),
                                        exc_registry=exc_registry)

    db = runtime.open_shard_db()
    host = RemoteBotHost(plan, host_clients)
    manager = RemoteUserbotManager(plan, ub_clients)

    lock = runtime.InstanceLock(name)
    if not lock.acquire():
        logger.error("%s: another lead holds the lock — exiting", name)
        return 1

    from management_bot import ManagementBot
    mgmt = ManagementBot(db=db, manager=manager, host=host)

    # Late-arriving shards: a background task re-reads the registry and
    # attaches clients for any worker that published after we started.
    async def _adopt_late_shards() -> None:
        while True:
            try:
                await asyncio.sleep(5.0)
                current = registry.discover()
                changed = False
                for i, sname in enumerate(host_names):
                    doc = current.get(sname)
                    if not doc:
                        continue
                    existing = host_clients.get(i)
                    if existing is None or existing.port != int(doc["port"]):
                        host_clients[i] = ShardClient(
                            sname, host=doc["host"], port=int(doc["port"]),
                            exc_registry=exc_registry)
                        changed = True
                for i, sname in enumerate(ub_names):
                    doc = current.get(sname)
                    if not doc:
                        continue
                    existing = ub_clients.get(i)
                    if existing is None or existing.port != int(doc["port"]):
                        ub_clients[i] = ShardClient(
                            sname, host=doc["host"], port=int(doc["port"]),
                            exc_registry=exc_registry)
                        changed = True
                if changed:
                    host.set_clients(host_clients)
                    manager.set_clients(ub_clients)
                    logger.info("%s: shard routing table updated "
                                "(%d host, %d ub)", name,
                                len(host_clients), len(ub_clients))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug("late-shard adoption failed: %s", e)

    adopter = asyncio.create_task(_adopt_late_shards(), name="shard-adopter")
    _KEEPALIVE.add(adopter)
    adopter.add_done_callback(_KEEPALIVE.discard)

    try:
        await host.start()
        await manager.start()
        if not os.getenv("SUPREME_SKIP_BOT", "").lower() == "true":
            await mgmt.start()
        else:
            logger.info("SUPREME_SKIP_BOT=true — management bot not started")
        code = await mgmt.wait_until_stopped()
        return int(code or 0)
    finally:
        adopter.cancel()
        try:
            await mgmt.stop()
        except Exception:
            pass
        await host.stop()
        await manager.stop()
        for c in list(host_clients.values()) + list(ub_clients.values()):
            try:
                await c.close()
            except Exception:
                pass
        try:
            db.close()
        except Exception:
            pass
        lock.release()
        runtime.stop_shard_logging()


_KEEPALIVE: set = set()


def main(argv=None) -> int:
    args = parse_args(argv)

    # Imports always resolve from the real project root (this file's parent's
    # parent). The *working directory* is separate: every module here uses
    # relative paths for .env, sessions/, data/ and state/, so cwd decides
    # which deployment a worker belongs to. SUPREME_HOME overrides it, which
    # is what lets the test suite run a full multi-process fleet against a
    # throwaway directory instead of a real one (and its real tokens).
    code_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if code_root not in sys.path:
        sys.path.insert(0, code_root)
    home = os.getenv("SUPREME_HOME") or code_root
    home = os.path.abspath(home)
    if not os.path.isdir(home):
        print(f"[SUPREME] SUPREME_HOME={home} does not exist", file=sys.stderr)
        return 2
    os.chdir(home)

    import runtime
    loop_kind = runtime.install_event_loop_policy()

    # Minimal logging before the role configures it properly, so early
    # failures (bad --role, missing .env) are still visible.
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    logger.info("worker starting: role=%s shard=%d/%d loop=%s pid=%d",
                args.role, args.shard, args.shards, loop_kind, os.getpid())

    try:
        return asyncio.run(_run_role(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
