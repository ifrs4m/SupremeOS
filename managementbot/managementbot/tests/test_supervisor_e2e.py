"""End-to-end supervisor test: real processes, real IPC, no Telegram.

This spawns actual ``shard.worker`` OS processes (host shards + a userbot
shard), waits for them to publish their IPC endpoints, connects the same
``RemoteBotHost`` / ``RemoteUserbotManager`` proxies the lead uses, and then
shuts the fleet down.

It deliberately runs against a **throwaway SUPREME_HOME** containing a dummy
``.env`` and no bot tokens, so:

* no real credentials from a deployment are ever in scope, and
* nothing contacts Telegram — with an empty fleet
  ``BotHostManager.start_all`` returns before building any Application, and
  ``UserbotManager.restore_accounts`` finds no accounts to connect.

What this proves that the unit tests cannot: the processes actually start,
the registry handshake works across a real process boundary, the lead's
proxies resolve live endpoints, a dead shard is detected, and SIGTERM shuts
everything down cleanly (which matters for Telethon — an unclean disconnect
can force a re-login).

Run:  python -m unittest tests.test_supervisor_e2e -v
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

DUMMY_TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
BOOT_TIMEOUT = float(os.getenv("SUPREME_TEST_BOOT_TIMEOUT", "60"))


class SupervisorE2E(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="supreme-e2e-")
        self.home = self.tmp
        for d in ("data", "sessions", "state", "logs", "temp"):
            os.makedirs(os.path.join(self.home, d), exist_ok=True)
        with open(os.path.join(self.home, ".env"), "w", encoding="utf-8") as f:
            f.write(f"BOT_TOKEN={DUMMY_TOKEN}\nOWNER_ID=111\n"
                    f"DEFAULT_API_ID=1\nDEFAULT_API_HASH=dummy\n"
                    f"LOG_LEVEL=INFO\n")
        # An explicitly empty fleet: no tokens means no Application is ever
        # built and no network call is made.
        with open(os.path.join(self.home, "cloned_bots.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"bots": []}, f)
        self.procs = []
        self._env = dict(os.environ)
        self._env["SUPREME_HOME"] = self.home
        self._env["SUPREME_SHARD_COUNT"] = "2"
        self._env["SUPREME_UB_SHARDS"] = "1"
        self._env["SUPREME_IPC_HOST"] = "127.0.0.1"

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                try:
                    p.send_signal(signal.SIGTERM if os.name != "nt"
                                  else signal.SIGBREAK)
                    p.wait(timeout=15)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------------ #
    def _spawn(self, role, shard=0, shards=1):
        name = role if role == "lead" else f"{role}-{shard}"
        p = subprocess.Popen(
            [sys.executable, "-m", "shard.worker", "--role", role,
             "--shard", str(shard), "--shards", str(shards), "--name", name],
            cwd=ROOT, env=self._env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, text=True)
        self.procs.append(p)
        return p

    def _registry_path(self, name):
        return os.path.join(self.home, "state", "ipc", f"{name}.json")

    def _wait_published(self, names, timeout=None):
        deadline = time.monotonic() + (timeout or BOOT_TIMEOUT)
        found = {}
        while time.monotonic() < deadline:
            for n in names:
                if n in found:
                    continue
                path = self._registry_path(n)
                if os.path.exists(path):
                    try:
                        with open(path, encoding="utf-8") as f:
                            doc = json.load(f)
                    except (OSError, ValueError):
                        continue
                    if isinstance(doc, dict) and doc.get("port"):
                        found[n] = doc
            if len(found) == len(names):
                return found
            for p in self.procs:
                if p.poll() is not None:
                    out = p.stdout.read() if p.stdout else ""
                    self.fail(f"worker exited early (code {p.returncode}):\n{out}")
            time.sleep(0.25)
        return found

    # ------------------------------------------------------------------ #
    def test_fleet_boots_publishes_and_serves_ipc(self):
        names = ["host-0", "host-1", "ub-0"]
        for role, shard, shards in (("host", 0, 2), ("host", 1, 2), ("ub", 0, 1)):
            self._spawn(role, shard, shards)

        found = self._wait_published(names)
        self.assertEqual(sorted(found), sorted(names),
                         f"only {sorted(found)} published within {BOOT_TIMEOUT}s")

        for name, doc in found.items():
            self.assertEqual(doc["host"], "127.0.0.1",
                             "IPC must never bind a routable interface")
            self.assertIsInstance(doc["port"], int)
            self.assertGreater(doc["pid"], 0)
            self.assertEqual(doc["name"], name)

        # The published PID must be the real child, and it must be alive.
        pids = {p.pid for p in self.procs}
        for name, doc in found.items():
            self.assertIn(doc["pid"], pids,
                          f"{name} published a PID that is not a child we spawned")

        # Real IPC round trip against a live worker process.
        import asyncio
        from shard.ipc import ShardClient
        from remote_host import RemoteBotHost
        from shard.topology import ShardPlan

        async def probe():
            out = {}
            for name, doc in found.items():
                c = ShardClient(name, host=doc["host"], port=doc["port"])
                try:
                    out[name] = await c.call("_ping", timeout=10)
                finally:
                    await c.close()
            return out

        pings = asyncio.run(probe())
        for name in names:
            self.assertEqual(pings[name]["name"], name)
            self.assertEqual(pings[name]["pid"], found[name]["pid"])

        # The lead's proxy must build a fleet view from live shards.
        async def proxy_check():
            plan = ShardPlan(2)
            clients = {int(n.split("-")[1]): ShardClient(n, host=d["host"],
                                                         port=d["port"])
                       for n, d in found.items() if n.startswith("host-")}
            host = RemoteBotHost(plan, clients)
            await host.start()
            try:
                return host.fleet_health(), host.tokens, host.status_lines()
            finally:
                for c in clients.values():
                    await c.close()

        health, tokens, lines = asyncio.run(proxy_check())
        self.assertTrue(health["shards"]["0"], "host-0 should be reachable")
        self.assertTrue(health["shards"]["1"], "host-1 should be reachable")
        self.assertEqual(tokens, [], "fixture fleet is deliberately empty")
        self.assertEqual(len(lines), 2,
                         "each host shard reports itself even with an empty "
                         "fleet, so the lead can tell 'up but idle' from "
                         f"'missing'; got {lines}")

    def test_dead_worker_is_detected_and_evicted_from_registry(self):
        p = self._spawn("host", 0, 1)
        found = self._wait_published(["host-0"])
        self.assertIn("host-0", found)

        p.send_signal(signal.SIGTERM if os.name != "nt" else signal.SIGBREAK)
        try:
            p.wait(timeout=30)
        except subprocess.TimeoutExpired:
            p.kill()
            self.fail("host-0 did not exit after SIGTERM within 30s")

        # Either the worker unpublished on its way out, or the registry's
        # stale-PID eviction removes it. Both are acceptable; a routable
        # entry for a dead process is not.
        from shard import registry
        registry_path = self._registry_path("host-0")
        if os.path.exists(registry_path):
            with open(registry_path, encoding="utf-8") as f:
                doc = json.load(f)
            self.assertFalse(registry.pid_alive(doc["pid"]),
                             "registry still points at a live PID after SIGTERM")
        self.assertNotIn("host-0", registry.discover("host-"))

    def test_pid_lock_prevents_two_workers_on_one_shard(self):
        """Two processes polling the same tokens would split the update
        stream between them, silently breaking commands."""
        self._spawn("host", 0, 1)
        self._wait_published(["host-0"])

        second = subprocess.Popen(
            [sys.executable, "-m", "shard.worker", "--role", "host",
             "--shard", "0", "--shards", "1", "--name", "host-0"],
            cwd=ROOT, env=self._env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True)
        self.procs.append(second)
        try:
            code = second.wait(timeout=45)
        except subprocess.TimeoutExpired:
            second.kill()
            self.fail("second worker on the same shard did not refuse to start")
        self.assertNotEqual(code, 0,
                            "a second worker on an already-locked shard must exit "
                            "non-zero")
        out = second.stdout.read() if second.stdout else ""
        self.assertIn("lock", out.lower(),
                      f"expected a lock refusal message, got:\n{out}")

    def test_supervisor_builds_expected_topology(self):
        from shard.supervisor import Supervisor
        self._env_backup = dict(os.environ)
        os.environ["SUPREME_SHARD_COUNT"] = "3"
        os.environ["SUPREME_UB_SHARDS"] = "2"
        try:
            sup = Supervisor(run_lead=True)
            self.assertEqual(sorted(sup.names),
                             ["host-0", "host-1", "host-2", "lead", "ub-0", "ub-1"])
            self.assertEqual(sup.workers["host-1"].cmd()[3:10],
                             ["--role", "host", "--shard", "1",
                              "--shards", "3", "--name"])
            text = sup.status()
            self.assertIn("host-0", text)
            self.assertIn("DOWN", text)      # nothing spawned yet
        finally:
            os.environ.clear()
            os.environ.update(self._env_backup)


if __name__ == "__main__":
    unittest.main(verbosity=2)
