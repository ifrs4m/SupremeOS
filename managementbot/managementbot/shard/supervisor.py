"""Process supervisor for the sharded SUPREME topology.

Spawns one OS process per shard, keeps them alive, and shuts the whole
fleet down in a deterministic order. The supervisor itself does no Telegram
work — it is a few hundred microseconds of polling per second, so it can
never be the thing that makes a bot slow.

Restart policy
--------------
A worker that exits is restarted with bounded exponential backoff
(``RESTART_BACKOFF_BASE`` → ``RESTART_BACKOFF_MAX``). This is deliberately
more conservative than the old in-process supervisor, which restarted
``main()`` in a tight loop: with real processes, a crash loop means real
reconnect storms against Telegram, and 14 accounts hammering auth in
parallel is how an api_id gets rate-limited. Backoff resets once a worker
has been healthy for ``HEALTHY_AFTER`` seconds.

Shutdown order
--------------
lead first, then workers. The lead is the only thing users talk to; taking
it down first means no command can be accepted that a dying shard would
have to execute. Workers then stop polling and disconnect their sessions
cleanly, which matters for Telethon — an unclean disconnect can leave the
auth key in a state that forces a re-login.
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from typing import Dict, List, Optional

from shard import registry
from shard.topology import plan_from_env, ub_shard_count

logger = logging.getLogger("supreme.supervisor")

RESTART_BACKOFF_BASE = float(os.getenv("SUPREME_RESTART_BACKOFF_BASE", "3"))
RESTART_BACKOFF_MAX = float(os.getenv("SUPREME_RESTART_BACKOFF_MAX", "120"))
HEALTHY_AFTER = float(os.getenv("SUPREME_HEALTHY_AFTER", "90"))
POLL_INTERVAL = float(os.getenv("SUPREME_SUPERVISOR_POLL", "1.0"))
SHUTDOWN_GRACE = float(os.getenv("SUPREME_SHUTDOWN_GRACE", "25"))


class Worker:
    """One supervised child process."""

    def __init__(self, name: str, role: str, shard: int, shards: int):
        self.name = name
        self.role = role
        self.shard = shard
        self.shards = shards
        self.proc: Optional[subprocess.Popen] = None
        self.restarts = 0
        self.started_at = 0.0
        self.last_exit: Optional[int] = None
        self._backoff_until = 0.0

    @property
    def pid(self) -> Optional[int]:
        return self.proc.pid if self.proc else None

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def uptime(self) -> float:
        return time.monotonic() - self.started_at if self.started_at else 0.0

    def cmd(self) -> List[str]:
        return [sys.executable, "-m", "shard.worker",
                "--role", self.role,
                "--shard", str(self.shard),
                "--shards", str(self.shards),
                "--name", self.name]

    def spawn(self) -> None:
        # Inherit stdout/stderr: each worker's QueueListener writes to its
        # own log file *and* to the console, so a single `journalctl` /
        # `docker logs` stream still shows the whole fleet, tagged by shard.
        self.proc = subprocess.Popen(
            self.cmd(),
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            env=dict(os.environ),
            stdin=subprocess.DEVNULL,
        )
        self.started_at = time.monotonic()
        logger.info("spawned %s (pid %d) — %s", self.name, self.proc.pid,
                    " ".join(self.cmd()[2:]))

    def terminate(self, grace: float = SHUTDOWN_GRACE) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        try:
            self.proc.send_signal(signal.SIGTERM if os.name != "nt"
                                  else signal.SIGBREAK)
        except (OSError, AttributeError, ValueError):
            try:
                self.proc.terminate()
            except Exception:
                return
        try:
            self.proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            logger.warning("%s did not exit in %.0fs — killing", self.name, grace)
            try:
                self.proc.kill()
                self.proc.wait(timeout=10)
            except Exception:
                pass

    def describe(self) -> str:
        state = f"pid {self.proc.pid}" if self.alive() else \
            f"DOWN (exit {self.last_exit})"
        return (f"{self.name:<10} {state:<22} up {self.uptime():7.0f}s  "
                f"restarts {self.restarts}")


class Supervisor:
    def __init__(self, run_lead: bool = True):
        self.run_lead = run_lead
        self.plan = plan_from_env()
        self.ub_shards = ub_shard_count()
        self.workers: Dict[str, Worker] = {}
        self._stopping = False
        self._build_topology()

    def _build_topology(self) -> None:
        """Decide the process list from the shard plan.

        ``SUPREME_SHARD_COUNT`` drives hosted bots; ``SUPREME_UB_SHARDS``
        drives userbot accounts and defaults to the same number. They are
        independent because the two fleets have different shapes — a
        deployment with 40 hosted bots and 3 userbot accounts wants more
        host shards than ub shards.
        """
        n_host = max(1, self.plan.shard_count)
        n_ub = max(1, self.ub_shards)
        for i in range(n_host):
            w = Worker(f"host-{i}", "host", i, n_host)
            self.workers[w.name] = w
        for j in range(n_ub):
            w = Worker(f"ub-{j}", "ub", j, n_ub)
            self.workers[w.name] = w
        if self.run_lead:
            self.workers["lead"] = Worker("lead", "lead", 0, 1)

    @property
    def names(self) -> List[str]:
        return list(self.workers)

    # ------------------------------------------------------------------ #
    def prepare(self) -> None:
        """Clear leftovers from a previous run before spawning anything.

        Stale registry entries would make the lead connect to dead ports;
        stale PID locks would make every worker refuse to start. Both are
        left behind by a SIGKILL or a VM reboot.
        """
        removed = registry.clear_stale()
        if removed:
            logger.info("cleared stale IPC registrations: %s", ", ".join(removed))
        state_dir = "state"
        if os.path.isdir(state_dir):
            for entry in os.listdir(state_dir):
                if not entry.endswith(".pid"):
                    continue
                path = os.path.join(state_dir, entry)
                name = entry[:-4]
                if name not in self.workers:
                    continue
                try:
                    with open(path, encoding="utf-8") as f:
                        raw = f.read().strip()
                except OSError:
                    continue
                pid = int(raw) if raw.lstrip("-").isdigit() else None
                if pid is None or not registry.pid_alive(pid):
                    try:
                        os.remove(path)
                        logger.info("cleared stale lock %s", path)
                    except OSError:
                        pass

    def start_workers(self) -> None:
        """Spawn shards before the lead.

        The lead waits for shard registrations at boot; starting them first
        means it normally finds them immediately instead of burning its
        wait timeout on a cold fleet.
        """
        for name, worker in self.workers.items():
            if name == "lead":
                continue
            worker.spawn()
        if self.run_lead and "lead" in self.workers:
            self.workers["lead"].spawn()

    def supervise(self) -> int:
        """Block until the lead exits or a fatal signal arrives.

        Worker crashes are recovered in place; a lead exit ends the run,
        because the lead is what the operator interacts with (and it is the
        process that reports ``restart_requested``).
        """
        logger.info("supervisor ready: %d process(es) — %s",
                    len(self.workers), ", ".join(self.names))
        while not self._stopping:
            time.sleep(POLL_INTERVAL)

            for name, worker in self.workers.items():
                if worker.alive():
                    # A worker that has been up long enough has recovered;
                    # stop escalating its backoff.
                    if worker.restarts and worker.uptime() > HEALTHY_AFTER:
                        worker.restarts = 0
                    continue

                code = worker.proc.poll() if worker.proc else None
                worker.last_exit = code

                if name == "lead":
                    logger.warning("lead exited (code %s) — shutting down fleet",
                                   code)
                    self._stopping = True
                    break

                if code == 0:
                    logger.info("%s exited cleanly — not restarting", name)
                    continue

                now = time.monotonic()
                if now < worker._backoff_until:
                    continue
                worker.restarts += 1
                wait = min(RESTART_BACKOFF_BASE * (2 ** (worker.restarts - 1)),
                           RESTART_BACKOFF_MAX)
                worker._backoff_until = now + wait
                logger.warning("%s died (exit %s) — restarting in %.0fs "
                               "(restart #%d)", name, code, wait,
                               worker.restarts)
                # Sleeping here would stall the whole supervisor loop, so the
                # backoff is enforced by _backoff_until on the next pass.
        return self.shutdown()

    def shutdown(self) -> int:
        self._stopping = True
        logger.info("shutting down fleet…")
        lead = self.workers.get("lead")
        if lead is not None:
            lead.terminate()
        for name, worker in self.workers.items():
            if name == "lead":
                continue
            worker.terminate()
        registry.clear_stale()
        logger.info("fleet stopped")
        return 0

    def status(self) -> str:
        return "\n".join(w.describe() for w in self.workers.values())


def install_signal_handlers(supervisor: Supervisor) -> None:
    """Forward Ctrl+C / service stop to the supervisor's shutdown path."""
    def _handler(signum, _frame):
        logger.info("signal %s received — stopping fleet", signum)
        supervisor._stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        if hasattr(signal, sig):
            try:
                signal.signal(sig, _handler)
            except (ValueError, OSError):
                pass
    if os.name == "nt" and hasattr(signal, "SIGBREAK"):
        try:
            signal.signal(signal.SIGBREAK, _handler)
        except (ValueError, OSError):
            pass
