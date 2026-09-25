"""Tier system tests: trial one-time only, premium expiry, limits."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tiers
from database import Database


class TierTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self._tmp, "test_tiers.db"))

    def tearDown(self):
        self.db.close()
        import shutil
        shutil.rmtree(self._tmp, ignore_errors=True)

    # ------------------------------------------------------------------ #
    def test_trial_one_time_only(self):
        uid = 9001
        self.assertEqual(tiers.tier(self.db, uid), tiers.TIER_NONE)
        self.assertTrue(self.db.start_trial(uid))
        self.assertEqual(tiers.tier(self.db, uid), tiers.TIER_TRIAL)
        self.assertFalse(self.db.start_trial(uid), "trial must be one-time")
        self.assertFalse(tiers.is_premium(self.db, uid))
        self.assertTrue(tiers.is_trial(self.db, uid))
        left = tiers.trial_days_left(self.db, uid)
        self.assertEqual(left, tiers.TRIAL_DAYS)

    def test_trial_never_resets(self):
        uid = 9002
        self.db.start_trial(uid)
        # Even if the trial expired, start_trial must refuse to re-activate.
        self.assertFalse(self.db.start_trial(uid))

    def test_premium_grant_and_expiry(self):
        uid = 9003
        until = tiers.grant_premium(self.db, uid, days=60)
        self.assertEqual(tiers.tier(self.db, uid), tiers.TIER_PREMIUM)
        self.assertEqual(tiers.premium_days_left(self.db, uid), 60)
        # Simulate expiry by back-dating the window.
        self.db.set_premium_until(uid, "2000-01-01T00:00:00")
        self.assertEqual(tiers.tier(self.db, uid), tiers.TIER_NONE,
                         "expired premium must drop to none")
        self.assertFalse(tiers.has_active_service(self.db, uid))

    def test_renewal_refreshes_window(self):
        uid = 9004
        tiers.grant_premium(self.db, uid, days=10)
        tiers.grant_premium(self.db, uid, days=60)
        self.assertEqual(tiers.premium_days_left(self.db, uid), 60,
                         "renewal overrides the old window")

    def test_revoke_premium(self):
        uid = 9005
        tiers.grant_premium(self.db, uid)
        tiers.revoke_premium(self.db, uid)
        self.assertEqual(tiers.tier(self.db, uid), tiers.TIER_NONE)

    def test_bot_limits(self):
        uid = 9006
        self.db.start_trial(uid)
        self.assertEqual(tiers.bot_limit(self.db, uid), 2)
        tiers.grant_premium(self.db, uid)
        self.assertEqual(tiers.bot_limit(self.db, uid), 20)

    def test_trial_expired_locks_everything(self):
        uid = 9007
        self.db.start_trial(uid)
        self.assertTrue(tiers.has_active_service(self.db, uid))
        # Back-date trial start 8 days ago -> expired trial.
        self.db._lock.acquire()
        try:
            self.db._conn.execute(
                "UPDATE users SET trial_started_at=datetime('now','-8 days') "
                "WHERE telegram_id=?", (uid,))
        finally:
            self.db._lock.release()
        self.assertEqual(tiers.trial_days_left(self.db, uid), 0)
        self.assertEqual(tiers.tier(self.db, uid), tiers.TIER_NONE,
                         "expired trial -> no active service")
        self.assertFalse(tiers.has_active_service(self.db, uid))

    def test_trial_cycle_lock_after_expiry(self):
        uid = 9010
        self.db.start_trial(uid)
        # Expired (8 days ago) but still inside the 90-day window: locked.
        self.db._lock.acquire()
        try:
            self.db._conn.execute(
                "UPDATE users SET trial_started_at=datetime('now','-8 days') "
                "WHERE telegram_id=?", (uid,))
        finally:
            self.db._lock.release()
        self.assertTrue(tiers.trial_cycle_locked(self.db, uid))
        self.assertFalse(self.db.start_trial(uid),
                         "trial must not restart inside the cycle")

    def test_trial_resets_after_cycle(self):
        uid = 9011
        self.assertTrue(self.db.start_trial(uid))
        # Back-date 91 days -> the 90-day cycle has passed -> fresh trial.
        self.db._lock.acquire()
        try:
            self.db._conn.execute(
                "UPDATE users SET trial_started_at=datetime('now','-91 days') "
                "WHERE telegram_id=?", (uid,))
        finally:
            self.db._lock.release()
        self.assertTrue(self.db.start_trial(uid),
                        "a new trial must be possible after 3 months")

    def test_activation_code_flow(self):
        uid = 9012
        code = self.db.create_activation_code(uid, created_by=777)
        self.assertIsNotNone(self.db.lookup_code(code))
        ok, msg = tiers.activate_code(self.db, uid, code)
        self.assertTrue(ok, msg)
        self.assertEqual(tiers.tier(self.db, uid), tiers.TIER_PREMIUM)
        # second use must fail
        ok2, _ = tiers.activate_code(self.db, uid, code)
        self.assertFalse(ok2)

    def test_activation_code_is_user_bound(self):
        uid, other = 9013, 9014
        code = self.db.create_activation_code(uid, created_by=777)
        ok, _ = tiers.activate_code(self.db, other, code)
        self.assertFalse(ok, "code must not work for another account")
        self.assertEqual(tiers.tier(self.db, other), tiers.TIER_NONE)

    def test_invalid_code_rejected(self):
        ok, _ = tiers.activate_code(self.db, 9015, "SUPREME-000000-000000")
        self.assertFalse(ok)

    def test_premium_grant_survives_reopen(self):
        """set_premium_until must COMMIT: grants lost on restart = broken
        activation codes (code consumed, premium never applied)."""
        uid = 9017
        until = tiers.grant_premium(self.db, uid, days=60)
        self.db.close()
        self.db = Database(os.path.join(self._tmp, "test_tiers.db"))
        self.assertEqual(self.db.premium_until(uid), until,
                         "grant must persist after re-opening the DB")
        self.assertEqual(tiers.tier(self.db, uid), tiers.TIER_PREMIUM)

    def test_dynamic_owner_is_premium(self):
        uid = 9016
        self.assertEqual(tiers.tier(self.db, uid), tiers.TIER_NONE)
        self.db.add_owner(uid)
        self.assertEqual(tiers.tier(self.db, uid), tiers.TIER_PREMIUM,
                         "dynamic owners (!owneradd) get full access")

    # ------------------------------------------------------------------ #
    # referral reward system
    # ------------------------------------------------------------------ #
    def test_trial_referral_adds_bonus(self):
        referrer = 9020
        referred = 9021
        self.db.start_trial(referrer)
        before = tiers.trial_end(self.db, referrer)
        ok = self.db.record_referral(referrer, referred)
        self.assertTrue(ok)
        res = tiers.credit_referral(self.db, referrer)
        self.assertEqual(res["credited"], "trial")
        after = tiers.trial_end(self.db, referrer)
        diff = (after - before).total_seconds()
        self.assertEqual(diff, tiers.REFERRAL_TRIAL_BONUS_SECONDS,
                         "trial bonus must match REFERRAL_TRIAL_BONUS_SECONDS")

    def test_trial_referral_total_increases(self):
        referrer = 9022
        self.db.start_trial(referrer)
        self.db.record_referral(referrer, 9023)
        tiers.credit_referral(self.db, referrer)
        self.db.record_referral(referrer, 9024)
        tiers.credit_referral(self.db, referrer)
        self.assertEqual(self.db.referral_total(referrer), 2)

    def test_premium_referral_pending_and_credit(self):
        referrer = 9030
        tiers.grant_premium(self.db, referrer, days=60)
        left_before = tiers.premium_days_left(self.db, referrer)
        self.db.record_referral(referrer, 9031)
        res1 = tiers.credit_referral(self.db, referrer)
        self.assertEqual(self.db.premium_ref_pending(referrer), 1)
        left_after1 = tiers.premium_days_left(self.db, referrer)
        self.assertEqual(left_after1, left_before, "single ref must not extend yet")
        self.db.record_referral(referrer, 9032)
        res2 = tiers.credit_referral(self.db, referrer)
        self.assertEqual(self.db.premium_ref_pending(referrer), 0)
        left_after2 = tiers.premium_days_left(self.db, referrer)
        self.assertEqual(left_after2, left_before + 1,
                         "2 refs must add +1 day premium")

    def test_owner_no_reward(self):
        owner = 9040
        self.db.add_owner(owner)
        self.db.record_referral(owner, 9041)
        res = tiers.credit_referral(self.db, owner)
        self.assertEqual(res["credited"], "owner")
        self.assertEqual(self.db.referral_total(owner), 1)

    def test_self_referral_rejected(self):
        uid = 9050
        ok = self.db.record_referral(uid, uid)
        self.assertFalse(ok, "self-referral must be rejected")

    def test_duplicate_referral_rejected(self):
        referrer = 9060
        referred = 9061
        self.assertTrue(self.db.record_referral(referrer, referred))
        self.assertFalse(self.db.record_referral(referrer, referred),
                         "second claim on same user must be rejected")
        self.assertEqual(self.db.referral_count(referrer), 1)

    def test_duplicate_referral_not_deducted(self):
        referrer = 9070
        referred = 9071
        self.db.start_trial(referrer)
        before = tiers.trial_end(self.db, referrer)
        self.db.record_referral(referrer, referred)
        tiers.credit_referral(self.db, referrer)
        # fake the duplicate
        self.assertFalse(self.db.record_referral(referrer, referred))
        after = tiers.trial_end(self.db, referrer)
        self.assertEqual(after, before + __import__('datetime').timedelta(seconds=tiers.REFERRAL_TRIAL_BONUS_SECONDS),
                         "bonus must not be applied twice")


if __name__ == "__main__":
    unittest.main()