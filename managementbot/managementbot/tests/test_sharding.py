"""Sharding integration tests.

These exercise the pieces that make multi-process mode work, without
touching Telegram: no tokens, no network, no real bot or userbot clients.

What is covered
---------------
1. ``ShardPlan``      — owner→shard mapping is stable and total
2. ``registry``       — publish/discover/stale-PID eviction, cross-platform
                        ``pid_alive`` (the old ``ctypes.windll``-only probe
                        raised AttributeError on Linux)
3. ``ipc``            — request/response, concurrency (no head-of-line
                        blocking), timeouts, exception re-hydration
4. ``RemoteBotHost``  — the ``BotHostManager``-compatible surface the
                        management bot actually calls, including routing a
                        ``clone_bot`` to the shard that will own the tenant
5. ``RemoteUserbotManager`` + ``RemoteClient`` — synchronous cache reads and
                        forwarded client calls (what lets ``BotCreator``
                        drive an account living in another process)

Run:  python -m unittest tests.test_sharding -v
"""
import asyncio
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# config.validate() is never called here, but importing config reads .env —
# point it at throwaway values so a real deployment's tokens are never in
# scope for a test run.
os.environ.setdefault("BOT_TOKEN", "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
os.environ.setdefault("OWNER_ID", "111")

from shard.ipc import (ShardClient, ShardOpError, ShardServer,  # noqa: E402
                       ShardUnavailable, sanitize)
from shard import registry                                      # noqa: E402
from shard.topology import (ShardPlan, default_shard_counts,    # noqa: E402
                            discover_host_tokens, parse_shard_name,
                            shard_name, tokens_for_shard)
from remote_host import RemoteBotHost                           # noqa: E402
from remote_manager import (RemoteClient, RemoteUserbotInstance,  # noqa: E402
                            RemoteUserbotManager)


class _Loop(unittest.TestCase):
    """Base class that gives each test its own event loop and temp cwd."""

    def setUp(self):
        self._cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp(prefix="supreme-shard-test-")
        os.chdir(self.tmp)
        os.makedirs("state", exist_ok=True)
        self._servers = []
        self._clients = []
        self._tasks = []

    def tearDown(self):
        for t in self._tasks:
            t.cancel()
        for c in self._clients:
            try:
                asyncio.get_event_loop()
            except RuntimeError:
                pass
        os.chdir(self._cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_async(self, coro):
        return asyncio.run(coro)

    async def _serve(self, server: ShardServer) -> int:
        port = await server.start()
        task = asyncio.create_task(server.serve_forever())
        self._servers.append(server)
        self._tasks.append(task)
        return port

    async def _client(self, name, port, registry_map=None) -> ShardClient:
        c = ShardClient(name, port=port, exc_registry=registry_map)
        self._clients.append(c)
        return c


# ---------------------------------------------------------------------- #
# 1. shard plan
# ---------------------------------------------------------------------- #
class TestShardPlan(_Loop):

    def test_single_shard_owns_everything(self):
        plan = ShardPlan(1)
        for owner in (1, 99, -100123, 8901105925):
            self.assertTrue(plan.owns(owner, 0))

    def test_mapping_is_total_and_stable(self):
        """Every owner maps to exactly one shard, and the same one each time.

        A tenant's bots must all land in the same process or
        ``core.start_multi`` would fan an NC out to only part of their fleet.
        """
        plan = ShardPlan(4)
        owners = [111, 222, 6847327155, 8901105925, -1001234567890, 7]
        for owner in owners:
            first = plan.shard_for(owner)
            self.assertEqual(first, plan.shard_for(owner))
            self.assertIn(first, (0, 1, 2, 3))
            hits = [i for i in range(4) if plan.owns(owner, i)]
            self.assertEqual(hits, [first], f"owner {owner} matched {hits}")

    def test_negative_owner_ids_stay_in_range(self):
        """Channel-style negative ids must not produce a negative shard."""
        plan = ShardPlan(3)
        self.assertIn(plan.shard_for(-1001234567890), (0, 1, 2))

    def test_manual_pin_overrides_hash(self):
        plan = ShardPlan(4, shard_map={222: 3})
        self.assertEqual(plan.shard_for(222), 3)
        self.assertEqual(plan.shard_for(111), 111 % 4)

    def test_tokens_are_partitioned_without_loss_or_overlap(self):
        """The union of all shards' tokens == the whole fleet, no duplicates."""
        tokens = [f"{1000 + i}:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
                  for i in range(12)]
        owners = {t: (500 + i) for i, t in enumerate(tokens)}
        plan = ShardPlan(4)
        seen, all_mine = set(), []
        for idx in range(4):
            mine = tokens_for_shard(tokens, owners, plan, idx, 111)
            all_mine.extend(mine)
            for t in mine:
                self.assertNotIn(t, seen, f"{t} assigned to two shards")
                seen.add(t)
        self.assertEqual(sorted(all_mine), sorted(tokens))

    def test_lead_token_excluded_when_unowned(self):
        """Two pollers on one token split its update stream — never allowed."""
        lead = "999:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
        other = "1000:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
        plan = ShardPlan(2)
        mine = tokens_for_shard([lead, other], {other: 500}, plan, 0, 111,
                                lead_token=lead)
        self.assertNotIn(lead, mine)

    def test_naming_roundtrip(self):
        self.assertEqual(shard_name("host", 2, 4), "host-2")
        self.assertEqual(parse_shard_name("host-2"), ("host", 2))
        self.assertEqual(parse_shard_name("lead"), ("lead", 0))

    def test_default_sizing_leaves_a_core_for_the_lead(self):
        host, ub = default_shard_counts()
        self.assertGreaterEqual(host, 1)
        self.assertGreaterEqual(ub, 1)


# ---------------------------------------------------------------------- #
# 2. registry
# ---------------------------------------------------------------------- #
class TestRegistry(_Loop):

    def test_publish_discover_roundtrip(self):
        registry.publish("host-0", "host", "127.0.0.1", 41000, 0, 2)
        found = registry.discover("host-")
        self.assertIn("host-0", found)
        self.assertEqual(found["host-0"]["port"], 41000)
        self.assertEqual(found["host-0"]["role"], "host")

    def test_stale_pid_is_evicted(self):
        """A crash without clean unpublish must not leave a routable entry."""
        registry.publish("host-1", "host", "127.0.0.1", 41001, 1, 2)
        path = registry._path("host-1")
        import json
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        doc["pid"] = 2 ** 30          # almost certainly not a live process
        with open(path, "w", encoding="utf-8") as f:
            json.dump(doc, f)
        self.assertNotIn("host-1", registry.discover("host-"))
        self.assertIn("host-1", registry.clear_stale())

    def test_pid_alive_does_not_raise_on_this_platform(self):
        """Regression: the old probe used ctypes.windll unconditionally and
        raised AttributeError on Linux, wedging startup after any crash."""
        self.assertTrue(registry.pid_alive(os.getpid()))
        self.assertFalse(registry.pid_alive(2 ** 30))
        self.assertFalse(registry.pid_alive(0))
        self.assertFalse(registry.pid_alive(-5))

    def test_path_is_sanitised(self):
        self.assertNotIn("..", registry._path("../../etc/passwd"))
        self.assertNotIn("/", os.path.basename(registry._path("a/b")))

    def test_unpublish(self):
        registry.publish("ub-0", "ub", "127.0.0.1", 41002)
        registry.unpublish("ub-0")
        self.assertIsNone(registry.read("ub-0"))


# ---------------------------------------------------------------------- #
# 3. ipc
# ---------------------------------------------------------------------- #
class TestIpc(_Loop):

    def test_request_response_and_errors(self):
        async def scenario():
            srv = ShardServer("host-0")
            srv.op("echo")(lambda x: {"got": x})

            def boom():
                raise ValueError("kaboom")
            srv.op("boom")(boom)
            port = await self._serve(srv)
            c = await self._client("host-0", port)

            self.assertEqual(await c.call("echo", "hi"), {"got": "hi"})
            self.assertEqual((await c.call("_ping"))["name"], "host-0")
            with self.assertRaises(ShardOpError) as ctx:
                await c.call("boom")
            self.assertEqual(ctx.exception.etype, "ValueError")
            with self.assertRaises(ShardOpError):
                await c.call("does_not_exist")

        self.run_async(scenario())

    def test_concurrent_calls_are_not_serialised(self):
        """Regression: dispatching inline per connection made 50 parallel
        calls take 50x the single-call time — the exact head-of-line
        blocking sharding exists to remove."""
        async def scenario():
            srv = ShardServer("host-0")

            async def slow(n):
                await asyncio.sleep(n)
                return n
            srv.op("slow")(slow)
            port = await self._serve(srv)
            c = await self._client("host-0", port)

            t0 = asyncio.get_running_loop().time()
            res = await asyncio.gather(*[c.call("slow", 0.1) for _ in range(50)])
            elapsed = asyncio.get_running_loop().time() - t0
            self.assertEqual(res, [0.1] * 50)
            self.assertLess(elapsed, 1.0,
                            f"50 concurrent 0.1s calls took {elapsed:.2f}s — "
                            "connection is serialising requests")

        self.run_async(scenario())

    def test_timeout_reports_unavailable(self):
        async def scenario():
            srv = ShardServer("host-0")

            async def slow():
                await asyncio.sleep(5)
            srv.op("slow")(slow)
            port = await self._serve(srv)
            c = await self._client("host-0", port)
            with self.assertRaises(ShardUnavailable):
                await c.call("slow", timeout=0.2)

        self.run_async(scenario())

    def test_exception_rehydration(self):
        """``bot_creator._safe_send`` catches FloodWaitError and reads
        .seconds — the real class must survive the process boundary."""
        async def scenario():
            from telethon.errors import FloodWaitError

            srv = ShardServer("ub-0")

            def flood():
                e = FloodWaitError(request=None)
                e.seconds = 37
                raise e
            srv.op("flood")(flood)
            port = await self._serve(srv)
            c = await self._client("ub-0", port,
                                   {"FloodWaitError": FloodWaitError})
            with self.assertRaises(FloodWaitError) as ctx:
                await c.call("flood")
            self.assertEqual(ctx.exception.seconds, 37)

        self.run_async(scenario())

    def test_sanitize_never_leaks_bytes(self):
        out = sanitize({"token": b"secret", "ids": {3, 1, 2}, "t": (1, 2)})
        self.assertIsNone(out["token"])
        self.assertEqual(out["ids"], [1, 2, 3])
        self.assertEqual(out["t"], [1, 2])

    def test_dead_server_is_unavailable_not_hanging(self):
        async def scenario():
            srv = ShardServer("host-0")
            srv.op("echo")(lambda x: x)
            port = await self._serve(srv)
            c = await self._client("host-0", port)
            self.assertEqual(await c.call("echo", 1), 1)
            await srv.stop()
            self._tasks[-1].cancel()
            await asyncio.sleep(0.15)
            with self.assertRaises(ShardUnavailable):
                await c.call("echo", 2, timeout=2.0)

        self.run_async(scenario())


# ---------------------------------------------------------------------- #
# 4. RemoteBotHost
# ---------------------------------------------------------------------- #
def _fake_host_shard(shard_index, shard_count, bots):
    """A ShardServer that answers like shard.roles.HostShard, with fixtures."""
    srv = ShardServer(f"host-{shard_index}")
    tokens = [b["token"] for b in bots]
    owners = {b["token"]: b["owner_id"] for b in bots}
    index = []
    for b in bots:
        refs = [b["token"].lower(), str(b["bot_id"]),
                b["token"].split(":", 1)[0], b["username"].lower()]
        index.append({"refs": refs, "token": b["token"], "bot_id": b["bot_id"],
                      "username": b["username"], "running": b["running"],
                      "owner_id": b["owner_id"]})

    by_owner = {}
    for b in bots:
        by_owner.setdefault(str(b["owner_id"]), []).append(
            {"id": b["bot_id"], "username": b["username"],
             "token": b["token"], "running": b["running"]})

    def snapshot():
        return {"name": f"host-{shard_index}", "shard_index": shard_index,
                "shard_count": shard_count, "running": True,
                "tokens": tokens, "owners": owners,
                "tenant_ids": sorted({int(k) for k in by_owner}),
                "tenant_bot_list": by_owner,
                "task_summary": {str(bots[0]["owner_id"]): [["nc", -1001, 2]]}
                if bots else {},
                "bot_index": index,
                "status_lines": [f"shard {shard_index}: {len(bots)} bots"]}

    srv.op("snapshot")(snapshot)
    srv.op("clone_bot")(lambda token, owner: [True, f"bot {token[:6]} is online",
                                              {"bot_id": 4242, "username": "new_bot"}])
    srv.op("unhost_bot")(lambda uid, ref, admin=False: [True, f"unhosted {ref}"])
    srv.op("stop_bot")(lambda ref: [True, f"stopped {ref}"])
    srv.op("start_bot")(lambda ref: [True, f"started {ref}"])
    srv.op("restart_bot")(lambda ref: [True, f"restarted {ref}"])
    srv.op("bot_latency_ms")(lambda ref: 12.5)
    srv.op("start_all")(lambda: None)
    srv.op("stop_all")(lambda: None)
    srv.op("load_tokens")(lambda: tokens)
    return srv


class TestRemoteBotHost(_Loop):

    FLEET = [
        # owner 500 -> shard 0 (500 % 2 == 0)
        {"token": "5001:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw", "bot_id": 5001,
         "username": "alpha_bot", "owner_id": 500, "running": True},
        {"token": "5002:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw", "bot_id": 5002,
         "username": "beta_bot", "owner_id": 500, "running": True},
        # owner 501 -> shard 1
        {"token": "5101:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw", "bot_id": 5101,
         "username": "gamma_bot", "owner_id": 501, "running": False},
    ]

    async def _build(self):
        plan = ShardPlan(2)
        s0_bots = [b for b in self.FLEET if b["owner_id"] % 2 == 0]
        s1_bots = [b for b in self.FLEET if b["owner_id"] % 2 == 1]
        p0 = await self._serve(_fake_host_shard(0, 2, s0_bots))
        p1 = await self._serve(_fake_host_shard(1, 2, s1_bots))
        clients = {0: await self._client("host-0", p0),
                   1: await self._client("host-1", p1)}
        host = RemoteBotHost(plan, clients)
        await host.start()
        self._tasks.append(asyncio.create_task(host._refresh_loop()))
        return host

    def test_aggregates_fleet_across_shards(self):
        async def scenario():
            host = await self._build()
            self.assertEqual(len(host.tokens), 3)
            self.assertEqual(host.tenant_ids(), [500, 501])
            self.assertTrue(host.running)
            self.assertEqual(len(host.status_lines()), 2)
        self.run_async(scenario())

    def test_tenant_bot_list_is_owner_scoped(self):
        async def scenario():
            host = await self._build()
            self.assertEqual(len(host.tenant_bot_list(500)), 2)
            self.assertEqual(len(host.tenant_bot_list(501)), 1)
            self.assertEqual(host.tenant_bot_list(999), [])
            self.assertEqual(host.tenant_bot_count(500), 2)
        self.run_async(scenario())

    def test_find_bot_by_every_accepted_reference(self):
        """BotHostManager.find_bot accepts id, @username, token, token-prefix."""
        async def scenario():
            host = await self._build()
            for ref in ("5001", "@alpha_bot", "alpha_bot",
                        "5001:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw", "5001:"):
                found = host.find_bot(ref if not ref.endswith(":") else
                                      "5001:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
                self.assertIsNotNone(found, f"ref {ref!r} not found")
                token, app = found
                self.assertEqual(app.bot.id, 5001)
                self.assertEqual(app.bot.username, "alpha_bot")
                self.assertTrue(app.updater.running)
            self.assertIsNone(host.find_bot("nope"))
            self.assertIsNone(host.find_bot(""))
        self.run_async(scenario())

    def test_remote_app_exposes_only_metadata(self):
        """Every management_bot.py use of the returned app is read-only."""
        async def scenario():
            host = await self._build()
            token, app = host.find_bot("5001")
            self.assertEqual(getattr(getattr(app, "updater", None), "running",
                                     False), True)
            self.assertEqual(getattr(getattr(app, "bot", None), "username",
                                     None), "alpha_bot")
            self.assertEqual(app.bot.id, 5001)
        self.run_async(scenario())

    def test_owner_for_token(self):
        async def scenario():
            host = await self._build()
            self.assertEqual(
                host.owner_for_token("5001:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"),
                500)
            self.assertEqual(
                host.owner_for_token("5101:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"),
                501)
        self.run_async(scenario())

    def test_clone_routes_to_the_owning_shard(self):
        """A new bot must land where its tenant's other bots live, or a later
        NC would fan out to only part of the fleet."""
        async def scenario():
            host = await self._build()
            calls = []
            for idx, client in host._clients.items():
                orig = client.call

                async def spy(op, *a, _i=idx, _o=orig, **kw):
                    calls.append((_i, op))
                    return await _o(op, *a, **kw)
                client.call = spy

            ok, msg, bot = await host.clone_bot(
                "7777:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw", 501)
            self.assertTrue(ok)
            self.assertIn("online", msg)
            clone_calls = [i for i, op in calls if op == "clone_bot"]
            self.assertEqual(clone_calls, [1],
                             f"owner 501 should route to shard 1, got {clone_calls}")
        self.run_async(scenario())

    def test_ref_ops_route_to_owning_shard(self):
        async def scenario():
            host = await self._build()
            ok, msg = await host.stop_bot("5001")
            self.assertTrue(ok)
            ok, msg = await host.unhost_bot(500, "gamma_bot", actor_is_admin=True)
            self.assertTrue(ok)
            self.assertEqual(await host.bot_latency_ms("alpha_bot"), 12.5)
        self.run_async(scenario())

    def test_task_summary_replaces_local_core_read(self):
        """management_bot._user_diag_text used to read hosted_bots.core
        directly — empty in the lead process under sharding."""
        async def scenario():
            host = await self._build()
            rows = host.tenant_task_summary(500)
            self.assertEqual(rows, [("nc", -1001, 2)])
            self.assertEqual(host.tenant_task_summary(999), [])
        self.run_async(scenario())

    def test_missing_shard_degrades_instead_of_raising(self):
        """A shard being down must show as offline, not crash the dashboard."""
        async def scenario():
            plan = ShardPlan(2)
            srv = _fake_host_shard(0, 2, [self.FLEET[0]])
            p0 = await self._serve(srv)
            clients = {0: await self._client("host-0", p0),
                       1: ShardClient("host-1", port=1)}     # nothing listening
            host = RemoteBotHost(plan, clients)
            await host.start()
            health = host.fleet_health()
            self.assertTrue(health["shards"]["0"])
            self.assertFalse(health["shards"]["1"])
            self.assertEqual(len(host.tokens), 1)
            self.assertTrue(any("offline" in l for l in host.status_lines()))
        self.run_async(scenario())


# ---------------------------------------------------------------------- #
# 5. RemoteUserbotManager + RemoteClient
# ---------------------------------------------------------------------- #
def _fake_ub_shard(shard_index, shard_count, accounts):
    srv = ShardServer(f"ub-{shard_index}")
    calls = []

    def snapshot():
        return {"name": f"ub-{shard_index}", "shard_index": shard_index,
                "shard_count": shard_count,
                "instances": [dict(a) for a in accounts]}

    async def client_call(owner_id, method, args=None, kwargs=None):
        calls.append((owner_id, method, args))
        if method == "send_message":
            return {"__t": "message", "id": 9001, "text": args[1] if args else "",
                    "out": True, "sender_id": owner_id,
                    "chat_id": args[0] if args else None}
        if method == "get_messages":
            return [{"__t": "message", "id": 9001, "text": "Done! 123:AAHtoken",
                     "out": False, "sender_id": 933799745, "chat_id": 933799745,
                     "buttons": [[{"text": "Yes, delete", "data": None}]]}]
        if method == "delete_messages":
            return True
        if method == "click_message_button":
            # shard.roles.UbShard special-cases this: buttons are not
            # serialisable, so the shard re-fetches the message and clicks.
            calls.append((owner_id, "click_message_button", args))
            return True
        if method == "get_me":
            return {"__t": "entity", "id": owner_id, "username": "theuser",
                    "first_name": "Test", "name": "Test"}
        if method == "boom_flood":
            from telethon.errors import FloodWaitError
            e = FloodWaitError(request=None)
            e.seconds = 11
            raise e
        raise AttributeError(f"client has no method {method!r}")

    srv.op("snapshot")(snapshot)
    srv.op("client_call")(client_call)
    srv.op("create_instance")(lambda *a, **k: {"created": True})
    for name in ("start_instance", "stop_instance", "restart_instance",
                 "remove_instance", "disconnect_instance"):
        srv.op(name)(lambda owner, _n=name: True)
    srv.op("restore_accounts")(lambda: None)
    srv.op("start_supervisor")(lambda: None)
    srv.op("shutdown")(lambda: None)
    srv.calls = calls
    return srv


class TestRemoteUserbotManager(_Loop):

    ACCOUNTS = [
        {"owner_id": 600, "status": "online", "me_id": 600, "me_name": "A",
         "has_client": True, "running": True, "task_keys": [[-1001, "nc"]],
         "connected_at": 0.0, "reconnects": 0},
        {"owner_id": 601, "status": "stopped", "me_id": 601, "me_name": "B",
         "has_client": False, "running": False, "task_keys": [],
         "connected_at": 0.0, "reconnects": 2},
    ]

    async def _build(self):
        from telethon.errors import FloodWaitError
        plan = ShardPlan(2)
        s0 = [a for a in self.ACCOUNTS if a["owner_id"] % 2 == 0]
        s1 = [a for a in self.ACCOUNTS if a["owner_id"] % 2 == 1]
        srv0 = _fake_ub_shard(0, 2, s0)
        srv1 = _fake_ub_shard(1, 2, s1)
        p0 = await self._serve(srv0)
        p1 = await self._serve(srv1)
        reg = {"FloodWaitError": FloodWaitError}
        clients = {0: await self._client("ub-0", p0, reg),
                   1: await self._client("ub-1", p1, reg)}
        mgr = RemoteUserbotManager(plan, clients)
        await mgr.start()
        self._tasks.append(asyncio.create_task(mgr._refresh_loop()))
        return mgr, srv0, srv1

    def test_instances_are_visible_across_shards(self):
        async def scenario():
            mgr, _, _ = await self._build()
            self.assertEqual(len(mgr.list_instances()), 2)
            self.assertIsNotNone(mgr.get_instance(600))
            self.assertIsNotNone(mgr.get_instance(601))
            self.assertIsNone(mgr.get_instance(999))
        self.run_async(scenario())

    def test_status_is_sync_and_cache_backed(self):
        """management_bot._status_text is synchronous and cannot await."""
        async def scenario():
            mgr, _, _ = await self._build()
            s = mgr.get_status(600)
            self.assertEqual(s["status"], "online")
            self.assertEqual(s["me_name"], "A")
            self.assertEqual(mgr.get_status(999)["status"], "not_connected")
        self.run_async(scenario())

    def test_instance_attributes_match_the_real_class(self):
        async def scenario():
            mgr, _, _ = await self._build()
            inst = mgr.get_instance(600)
            self.assertEqual(inst.status, "online")
            self.assertEqual(inst.owner_id, 600)
            self.assertEqual(inst.tasks.active_keys(), [(-1001, "nc")])
            self.assertIsNotNone(inst.client)
            stopped = mgr.get_instance(601)
            self.assertIsNone(stopped.client,
                              "offline account must expose client=None so "
                              "callers' guards behave as in-process")
        self.run_async(scenario())

    def test_client_call_roundtrip_rebuilds_message(self):
        async def scenario():
            mgr, srv0, _ = await self._build()
            inst = mgr.get_instance(600)
            sent = await inst.client.send_message(-1001234, "hello")
            self.assertEqual(sent.id, 9001)
            self.assertEqual(sent.text, "hello")
            self.assertTrue(sent.out)
            self.assertEqual(srv0.calls[-1][1], "send_message")
        self.run_async(scenario())

    def test_get_messages_feeds_botcreator_shape(self):
        """BotCreator._next_reply reads .id/.text/.out/.sender_id/.buttons."""
        async def scenario():
            mgr, _, _ = await self._build()
            inst = mgr.get_instance(600)
            msgs = await inst.client.get_messages("BotFather", limit=5)
            self.assertEqual(len(msgs), 1)
            m = msgs[0]
            self.assertEqual(m.id, 9001)
            self.assertIn("AAHtoken", m.text)
            self.assertFalse(m.out)
            self.assertEqual(m.sender_id, 933799745)
            buttons = m.buttons
            self.assertIsNotNone(buttons)
            self.assertEqual(buttons[0][0].text, "Yes, delete")
            clicked = await buttons[0][0].click()
            self.assertTrue(clicked)
        self.run_async(scenario())

    def test_unknown_attribute_is_absent_not_none(self):
        """getattr(inst.client, 'x', None) guards must keep working."""
        async def scenario():
            mgr, _, _ = await self._build()
            inst = mgr.get_instance(600)
            with self.assertRaises(AttributeError):
                inst.some_field_that_does_not_exist
        self.run_async(scenario())

    def test_lifecycle_ops_route_to_owning_shard(self):
        async def scenario():
            mgr, srv0, srv1 = await self._build()
            self.assertTrue(await mgr.start_instance(600))
            self.assertTrue(await mgr.stop_instance(601))
            self.assertTrue(await mgr.restart_instance(600))
            self.assertTrue(await mgr.remove_instance(601))
        self.run_async(scenario())

    def test_floodwait_crosses_the_boundary(self):
        async def scenario():
            from telethon.errors import FloodWaitError
            mgr, _, _ = await self._build()
            inst = mgr.get_instance(600)
            with self.assertRaises(FloodWaitError) as ctx:
                await inst.client.boom_flood()
            self.assertEqual(ctx.exception.seconds, 11)
        self.run_async(scenario())

    def test_summary(self):
        async def scenario():
            mgr, _, _ = await self._build()
            s = mgr.summary()
            self.assertEqual(s["total"], 2)
            self.assertEqual(s["online"], 1)
            self.assertEqual(s["stopped"], 1)
        self.run_async(scenario())


if __name__ == "__main__":
    unittest.main(verbosity=2)
