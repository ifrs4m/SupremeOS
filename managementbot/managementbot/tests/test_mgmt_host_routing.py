"""Owner/tenant views must read hosted state through self.host, not core.

Under sharding the hosted bots run in host-shard processes. The lead process
(control plane) imports ``hosted_bots.core`` too, but its dicts are empty —
nothing is hosted there. Every view that read ``core`` directly therefore
reported a healthy fleet as idle:

  * ``_user_diag_text`` / ``_user_tasks_text``  — owner diagnostics
  * ``_gcdeploy_bot_count``                     — deploy-code user picker
  * the tenant's own "YOUR HOSTED BOTS" dashboard

The worst case was a tenant whose NC was renaming at full speed while their
dashboard said "0 active loops", which reads as "the platform is broken".

Each test here empties ``hosted_bots.core`` to simulate the lead process and
then asserts the view still shows the real state served by ``self.host``. With
the old direct reads these all fail.

Run:  python -m unittest tests.test_mgmt_host_routing -v
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("BOT_TOKEN", "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
os.environ.setdefault("OWNER_ID", "111")

import management_bot as mb           # noqa: E402
from hosted_bots import core          # noqa: E402

TENANT = 4242
CHAT = -100999

# What the host shard actually reports via its snapshot / IPC.
SHARD_TASKS = [("nc", CHAT, 1), ("spam", CHAT + 1, 3)]
SHARD_BOTS = 4


class StubHost:
    """Stands in for RemoteBotHost: the only source of truth in the lead."""

    def __init__(self, tasks=SHARD_TASKS, bot_count=SHARD_BOTS,
                 tenant_ids=(TENANT,)):
        self._tasks = tasks
        self._bot_count = bot_count
        self._tenant_ids = list(tenant_ids)
        self.calls = []

    def tenant_task_summary(self, owner_id):
        self.calls.append(("tasks", owner_id))
        return list(self._tasks) if int(owner_id) == TENANT else []

    def tenant_bot_count(self, owner_id):
        self.calls.append(("count", owner_id))
        return self._bot_count if int(owner_id) in self._tenant_ids else 0

    def tenant_ids(self):
        return list(self._tenant_ids)

    def tenant_bot_list(self, owner_id):
        if int(owner_id) != TENANT:
            return []
        return [{"id": 7000 + i, "username": f"bot{i}", "running": i % 2 == 0}
                for i in range(self._bot_count)]


class StubInstance:
    class _Tasks:
        def __init__(self, keys):
            self._keys = keys

        def active_keys(self):
            return list(self._keys)

    def __init__(self, keys=((CHAT, "nc"),)):
        self.tasks = StubInstance._Tasks(keys)


class StubManager:
    def __init__(self, instances=None, statuses=None):
        self._instances = instances or {}
        self._statuses = statuses or {}

    def get_instance(self, uid):
        return self._instances.get(uid)

    def get_status(self, uid):
        return self._statuses.get(uid, {"status": "online", "uptime": 65,
                                        "reconnects": 0})

    def list_instances(self):
        return list(self._instances.values())


class _View:
    """Just enough of a ManagementBot for the unbound view methods.

    ``_hosted_task_summary`` is borrowed from the real class rather than
    re-implemented here — the point of these tests is to exercise the
    production routing, and a stubbed copy would keep passing after the real
    one regressed.
    """

    _hosted_task_summary = mb.ManagementBot._hosted_task_summary

    def __init__(self, host=None, manager=None):
        self.host = host if host is not None else StubHost()
        self.manager = manager if manager is not None else StubManager(
            instances={TENANT: StubInstance()})


class LeadProcessIsEmptyTest(unittest.TestCase):
    """Guard the premise every test below depends on."""

    def setUp(self):
        self._saved_tasks = dict(core.TENANT_TASKS)
        self._saved_bots = dict(core.TENANT_BOTS)
        # Simulate the lead process: nothing hosted locally.
        core.TENANT_TASKS.clear()
        core.TENANT_BOTS.clear()

    def tearDown(self):
        core.TENANT_TASKS.clear()
        core.TENANT_BOTS.clear()
        core.TENANT_TASKS.update(self._saved_tasks)
        core.TENANT_BOTS.update(self._saved_bots)

    def test_local_core_really_is_empty(self):
        self.assertEqual(core.tenant_task_summary(TENANT), [],
                         "precondition: the lead must have no local tasks, "
                         "otherwise these tests prove nothing")

    def test_diag_shows_shard_tasks(self):
        view = _View()
        text = mb.ManagementBot._user_diag_text(view, TENANT)
        self.assertNotIn("Hosted tasks: `0`", text,
                         f"diagnostics reported an idle fleet:\n{text}")
        self.assertIn(f"Hosted tasks: `{len(SHARD_TASKS)}`", text)
        self.assertIn("nc", text)
        self.assertIn(str(CHAT), text)

    def test_tasks_view_lists_shard_loops(self):
        view = _View()
        text = mb.ManagementBot._user_tasks_text(view, TENANT)
        self.assertNotIn("No active tasks", text,
                         f"task view reported nothing running:\n{text}")
        self.assertIn("Hosted", text)
        self.assertIn("nc", text)
        self.assertIn("spam", text)

    def test_tasks_view_shows_userbot_and_hosted_together(self):
        view = _View()
        text = mb.ManagementBot._user_tasks_text(view, TENANT)
        self.assertIn("Userbot", text)
        self.assertIn("Hosted", text)

    def test_gcdeploy_counts_come_from_the_host(self):
        view = _View()
        count = mb.ManagementBot._gcdeploy_bot_count(view, TENANT)
        self.assertEqual(count, SHARD_BOTS,
                         "deploy-code picker would list nobody to deploy to")

    def test_gcdeploy_fleet_wide_count_sums_tenants(self):
        """owner_id 0 means the whole fleet; all_owned_bots() was the direct
        core read that returned 0 in the lead."""
        host = StubHost(bot_count=3, tenant_ids=(1, 2, 3))
        view = _View(host=host)
        self.assertEqual(mb.ManagementBot._gcdeploy_bot_count(view, 0), 9)

    def test_gcdeploy_unknown_owner_is_zero(self):
        view = _View()
        self.assertEqual(mb.ManagementBot._gcdeploy_bot_count(view, 999999), 0)

    def test_helper_tolerates_a_broken_host(self):
        """Diagnostics must degrade to empty, never raise into the callback."""
        class Broken:
            def tenant_task_summary(self, owner_id):
                raise RuntimeError("shard unreachable")

        view = _View(host=Broken())
        self.assertEqual(mb.ManagementBot._hosted_task_summary(view, TENANT), [])

    def test_helper_normalises_row_shapes(self):
        """Shard snapshots arrive as lists (JSON), local reads as tuples."""
        class Mixed:
            def tenant_task_summary(self, owner_id):
                return [["nc", CHAT, 1], ("spam", CHAT, 2), "garbage",
                        ["short"]]

        view = _View(host=Mixed())
        out = mb.ManagementBot._hosted_task_summary(view, TENANT)
        self.assertEqual(out, [("nc", CHAT, 1), ("spam", CHAT, 2)],
                         "malformed rows must be dropped, not crash the view")


class SingleProcessParityTest(unittest.TestCase):
    """The same views must work when host is a real BotHostManager."""

    def test_bot_host_manager_exposes_tenant_task_summary(self):
        from bot_hosting import BotHostManager
        self.assertTrue(hasattr(BotHostManager, "tenant_task_summary"),
                        "single-process mode needs the same accessor as "
                        "RemoteBotHost or self.host routing breaks")

    def test_both_hosts_agree_on_the_accessor_surface(self):
        from bot_hosting import BotHostManager
        from remote_host import RemoteBotHost
        for name in ("tenant_task_summary", "tenant_bot_count", "tenant_ids",
                     "tenant_bot_list", "status_lines", "find_bot"):
            self.assertTrue(hasattr(BotHostManager, name), f"missing {name}")
            self.assertTrue(hasattr(RemoteBotHost, name), f"missing {name}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
