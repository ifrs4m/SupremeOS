"""Tier system: Free Trial / Premium / None.

Free Trial (TRIAL_DAYS, once per 90-day cycle):
    - 7 days of limited access (fewer hosted bots, isolated mode).
    - The user opts in via the management bot ("Activate Free Trial").
    - One trial per 90-day cycle; the cycle resets automatically.
Premium (PREMIUM_DAYS per activation):
    - Full access. Activated with an owner-issued activation code
      (!actcode <userid>) or granted directly by an owner.
    - Owners: config OWNER_IDS + dynamic owners added via !owneradd.

Everywhere else in the codebase asks `tier(db, uid)` or
`has_active_service(db, uid)` — never reads columns directly.
"""
import math
from datetime import datetime, timedelta

from config import config

TRIAL_DAYS = max(1, int(getattr(config, "TRIAL_DAYS", 0) or 7))
PREMIUM_DAYS = max(1, int(getattr(config, "PREMIUM_DAYS", 0) or 60))
TRIAL_RESET_DAYS = max(30, int(getattr(config, "TRIAL_RESET_DAYS", 0) or 90))

TIER_PREMIUM = "premium"
TIER_TRIAL = "trial"
TIER_NONE = "none"

# Per-user hosted-bot limits by tier.
BOT_LIMIT_TRIAL = max(1, int(getattr(config, "TRIAL_MAX_BOTS", 0) or 2))
BOT_LIMIT_PREMIUM = max(1, int(getattr(config, "PREMIUM_MAX_BOTS", 0) or 20))

# Referral rewards (link-based). While on the FREE TRIAL each referral adds
# +12h of trial time; while PREMIUM every 2 referrals add +1 day of premium.
REFERRAL_TRIAL_BONUS_SECONDS = max(1, int(getattr(config, "REFERRAL_TRIAL_HOURS", 0) or 12)) * 3600
REFERRAL_PREMIUM_PAIR = max(1, int(getattr(config, "REFERRAL_PREMIUM_PAIR", 0) or 2))
REFERRAL_PREMIUM_PAIR_SECONDS = max(1, int(getattr(config, "REFERRAL_PREMIUM_PAIR_HOURS", 0) or 24)) * 3600


def _now():
    return datetime.now().replace(microsecond=0)


def _parse_until(iso: str):
    try:
        return datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        return None


def premium_until(db, uid: int):
    return _parse_until(db.premium_until(uid))


def is_owner(uid: int) -> bool:
    return uid == config.OWNER_ID or uid in (int(x) for x in config.OWNER_IDS
                                             if str(x).lstrip("-").isdigit())


def is_dynamic_owner(db, uid: int) -> bool:
    return db is not None and db.is_dynamic_owner(uid)


def is_platform_owner(db, uid: int) -> bool:
    """Config owners OR dynamically added owners (!owneradd)."""
    return is_owner(uid) or is_dynamic_owner(db, uid)


def owner_ids(db, uid: int = None) -> list:
    """All owners: config owners + dynamically added ones (db)."""
    ids = {config.OWNER_ID} | {int(x) for x in config.OWNER_IDS
                               if str(x).lstrip("-").isdigit()}
    if db is not None:
        ids |= {int(r["telegram_id"]) for r in db.all_owners()}
    return sorted(ids)


def is_dynamic_owner(db, uid: int) -> bool:
    return db is not None and db.is_dynamic_owner(uid)


def trial_end(db, uid: int):
    started = db.trial_started_at(uid)
    start = _parse_until(started)
    if start is None:
        return None
    bonus = 0
    try:
        bonus = int(db.trial_bonus_seconds(uid) or 0)
    except Exception:
        bonus = 0
    return start + timedelta(days=TRIAL_DAYS, seconds=bonus)


def tier(db, uid: int) -> str:
    """'premium' | 'trial' | 'none'. Owners are always premium."""
    if is_platform_owner(db, uid):
        return TIER_PREMIUM
    until = premium_until(db, uid)
    if until and until > _now():
        return TIER_PREMIUM
    end = trial_end(db, uid)
    if end and end > _now():
        return TIER_TRIAL
    return TIER_NONE


def is_premium(db, uid: int) -> bool:
    return tier(db, uid) == TIER_PREMIUM


def is_trial(db, uid: int) -> bool:
    return tier(db, uid) == TIER_TRIAL


def has_active_service(db, uid: int) -> bool:
    """Trial OR premium: the user may host right now."""
    return tier(db, uid) in (TIER_PREMIUM, TIER_TRIAL)


def bot_limit(db, uid: int) -> int:
    """Max hosted bots this user may run."""
    return BOT_LIMIT_PREMIUM if is_premium(db, uid) else BOT_LIMIT_TRIAL


def trial_days_left(db, uid: int):
    end = trial_end(db, uid)
    if end is None:
        return None
    import math
    return max(0, math.ceil((end - _now()).total_seconds() / 86400))


# ---------------------------------------------------------------------- #
# trial opt-in + 90-day cycle
# ---------------------------------------------------------------------- #
def trial_started(db, uid: int):
    return _parse_until(db.trial_started_at(uid))


def trial_cycle_locked(db, uid: int) -> bool:
    """True while a started trial is inside the 90-day reset window —
    even after it expired. A new trial only becomes possible again once
    the reset window has fully passed."""
    start = trial_started(db, uid)
    if start is None:
        return False
    return _now() - start < timedelta(days=TRIAL_RESET_DAYS)


def trial_reusable_at(db, uid: int):
    """When the next free trial becomes available (or None if never used)."""
    start = trial_started(db, uid)
    if start is None:
        return _now()
    return start + timedelta(days=TRIAL_RESET_DAYS)


def activate_trial(db, uid: int) -> tuple:
    """Opt-in free trial: 7 days, once per 90-day cycle.

    Returns (ok: bool, message: str).
    """
    if is_platform_owner(db, uid):
        return False, "Owners already have full access."
    if tier(db, uid) == TIER_PREMIUM:
        return False, "You already have Premium — no trial needed."
    if tier(db, uid) == TIER_TRIAL:
        left = trial_days_left(db, uid)
        return False, (f"Your free trial is already active ({left}d remaining).")
    if db.start_trial(uid, reset_days=TRIAL_RESET_DAYS):
        return True, (f"Your 7-day free trial has started! "
                      f"Enjoy it — it runs out on {trial_end(db, uid):%d %b %Y}.")
    return False, ("Your free trial was already used in this cycle. "
                   "It becomes available again every 3 months.")


# ---------------------------------------------------------------------- #
# premium activation codes
# ---------------------------------------------------------------------- #
CODE_RE_PATTERN = r"SUPREME-[0-9A-F]{6}-[0-9A-F]{6}"


def activate_code(db, uid: int, code: str) -> tuple:
    """Redeem an owner-issued activation code (single use, bound to uid).

    Returns (ok: bool, message: str).
    """
    if is_platform_owner(db, uid):
        return False, "Owners already have full access."
    code = (code or "").strip().upper()
    row = db.lookup_code(code)
    if row is None:
        return False, ("Invalid activation code. Check the code you received "
                       "from your owner and try again.")
    if row["used_by"] is not None:
        return False, "This activation code has already been used."
    if int(row["target_user_id"]) != uid:
        return False, ("This activation code was issued for a different "
                       "Telegram account.")
    if not db.consume_code(code, uid):
        return False, "This activation code has already been used."
    until = grant_premium(db, uid, PREMIUM_DAYS)
    end = _parse_until(until)
    return True, (f"⭐ Premium activated! Your access runs until "
                  f"{end:%d %b %Y} — enjoy all Premium features.")


def premium_days_left(db, uid: int):
    until = premium_until(db, uid)
    if until is None:
        return None
    # ceil so up to ~24h remaining still shows "1d left" instead of "0d".
    return max(0, math.ceil((until - _now()).total_seconds() / 86400))


def tier_banner(db, uid: int) -> str:
    """Short badge line used in the management bot UI."""
    t = tier(db, uid)
    if t == TIER_PREMIUM:
        left = premium_days_left(db, uid)
        return (f"⭐ Premium — {left}d left" if left is not None
                else "⭐ Premium")
    if t == TIER_TRIAL:
        left = trial_days_left(db, uid)
        return f"🟢 Free Trial — {left}d left" if left is not None else "🟢 Free Trial"
    return "⚪ No active plan"


def grant_premium(db, uid: int, days: int = None) -> str:
    """Owner command: grant/refresh premium starting NOW."""
    days = PREMIUM_DAYS if days is None else max(1, int(days))
    until = (_now() + timedelta(days=days)).isoformat()
    db.set_premium_until(uid, until)
    return until


def revoke_premium(db, uid: int):
    db.set_premium_until(uid, None)


# ---------------------------------------------------------------------- #
# referral rewards (link-based)
# ---------------------------------------------------------------------- #
def credit_referral(db, uid: int) -> dict:
    """Credit the referrer for ONE unique referred user.

    Owner  -> no reward (owners already have everything).
    Trial  -> +12h of trial time (trial_end grows).
    Premium-> every 2 referrals = +1 day premium (batched, stacks).

    Returns {'credited': 'owner'|'trial'|'premium'|'trial_none'|'premium_none'|'none',
             'note': str, 'total': int, 'newcomer': str}
    """
    if is_platform_owner(db, uid):
        total = db.bump_referral_total(uid)
        return {"credited": "owner", "note": "(owner — no reward needed)",
                "total": total, "newcomer": ""}
    total = db.bump_referral_total(uid)
    t = tier(db, uid)

    if t == TIER_TRIAL:
        db.add_trial_bonus(uid, REFERRAL_TRIAL_BONUS_SECONDS)
        end = trial_end(db, uid)
        left = trial_days_left(db, uid)
        days = max(0, math.ceil((end - _now()).total_seconds() / 86400)) if end else 0
        note = (f"🎉 Referral count: {total}.\n"
                f"🟢 +12h trial bonus added → trial now ends "
                f"{end:%d %b %Y} (~{left}d left).")
        return {"credited": "trial", "note": note, "total": total,
                "newcomer": f"You joined via their referral link — the referrer got +12h trial bonus!"}

    if t == TIER_PREMIUM:
        pending = int(db.premium_ref_pending(uid)) + 1
        db.set_premium_ref_pending(uid, pending)
        end_left = premium_days_left(db, uid)
        if pending >= REFERRAL_PREMIUM_PAIR:
            db.set_premium_ref_pending(uid, pending - REFERRAL_PREMIUM_PAIR)
            db.extend_premium(uid, REFERRAL_PREMIUM_PAIR_SECONDS)
            now_left = premium_days_left(db, uid)
            note = (f"🎉 Referral count: {total}. Every {REFERRAL_PREMIUM_PAIR} referrals "
                    f"=> +1 day premium. 🫱 {pending} credited → reward claimed!\n"
                    f"⭐ Premium extended → {now_left}d left.")
            return {"credited": "premium", "note": note, "total": total,
                    "newcomer": "You joined via their referral link — the referrer got a premium boost!"}
        need = REFERRAL_PREMIUM_PAIR - pending
        note = (f"🎉 Referral count: {total}. Every {REFERRAL_PREMIUM_PAIR} referrals "
                f"=> +1 day premium. 🫱 {pending}/{REFERRAL_PREMIUM_PAIR} — {need} more "
                f"for +1 day (current window: {end_left}d).")
        return {"credited": "premium", "note": note, "total": total,
                "newcomer": "You joined via their referral link — the referrer is stacking a reward!"}

    note = (f"🎉 Referral count: {total}. Your \"{t}\" plan doesn't unlock a reward yet — "
            f"activate the free trial or premium first, and this referral still counts!")
    return {"credited": "none", "note": note, "total": total,
            "newcomer": "You joined via their referral link — thanks!"}