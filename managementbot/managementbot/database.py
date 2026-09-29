import json
import sqlite3
import threading
from pathlib import Path

from config import config


class Database:
    """SQLite persistence shared by every process.

    One connection guarded by a lock per process; with sharding there are now
    several processes on the same file, so the connection is configured for
    that up front (see ``runtime.apply_multiprocess_pragmas``). Previously the
    caller had to remember to apply those pragmas after constructing this —
    any code path that forgot got ``database is locked`` instead of a wait,
    which is a failure that only shows up under concurrent writes.
    """

    def __init__(self, path: str = None):
        self.path = Path(path or config.DATABASE_PATH)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # Imported lazily: runtime imports Database inside a helper, so a
        # module-level import here would be a cycle.
        try:
            from runtime import apply_multiprocess_pragmas
            apply_multiprocess_pragmas(self._conn)
        except Exception:
            # Fall back to the two pragmas that matter most for correctness;
            # never let a tuning failure stop the bot from starting.
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=8000")
        self._init_schema()

    def _init_schema(self):
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY,
                    telegram_id INTEGER UNIQUE,
                    username TEXT DEFAULT '',
                    first_name TEXT DEFAULT '',
                    is_sudo INTEGER DEFAULT 0,
                    is_restricted INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS accounts (
                    owner_id INTEGER PRIMARY KEY,
                    api_id INTEGER DEFAULT 0,
                    api_hash TEXT DEFAULT '',
                    phone TEXT DEFAULT '',
                    session_file TEXT DEFAULT '',
                    status TEXT DEFAULT 'stopped',
                    me_id INTEGER DEFAULT 0,
                    me_name TEXT DEFAULT '',
                    twofa TEXT DEFAULT '',
                    created_at TEXT DEFAULT (datetime('now')),
                    last_seen TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS settings (
                    owner_id INTEGER PRIMARY KEY,
                    data TEXT DEFAULT '{}',
                    updated_at TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS bot_starts (
                    user_id INTEGER PRIMARY KEY,
                    first_started_at TEXT DEFAULT (datetime('now')),
                    last_started_at TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS activation_codes (
                    code TEXT PRIMARY KEY,
                    target_user_id INTEGER NOT NULL,
                    created_by INTEGER NOT NULL,
                    created_at TEXT DEFAULT (datetime('now')),
                    used_by INTEGER DEFAULT NULL,
                    used_at TEXT DEFAULT NULL
                );

                CREATE TABLE IF NOT EXISTS owners (
                    telegram_id INTEGER PRIMARY KEY,
                    added_by INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS inbox_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'ask',
                    category TEXT NOT NULL DEFAULT 'other',
                    priority TEXT NOT NULL DEFAULT 'normal',
                    message TEXT NOT NULL DEFAULT '',
                    context TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'open',
                    escalated INTEGER NOT NULL DEFAULT 0,
                    assigned INTEGER DEFAULT NULL,
                    replies TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT DEFAULT (datetime('now')),
                    updated_at TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS referrals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    referrer_id INTEGER NOT NULL,
                    referred_id INTEGER UNIQUE NOT NULL,
                    created_at TEXT DEFAULT (datetime('now'))
                );

                CREATE INDEX IF NOT EXISTS idx_inbox_user
                    ON inbox_entries(user_id);
                CREATE INDEX IF NOT EXISTS idx_inbox_status_created
                    ON inbox_entries(status, created_at);
                CREATE INDEX IF NOT EXISTS idx_inbox_assigned
                    ON inbox_entries(assigned);
                """
            )
            # migrations (existing DBs get the columns lazily)
            try:
                self._conn.execute("ALTER TABLE users ADD COLUMN is_premium INTEGER DEFAULT 0")
            except Exception:
                pass
            try:
                self._conn.execute(
                    "ALTER TABLE users ADD COLUMN trial_started_at TEXT DEFAULT NULL")
            except Exception:
                pass
            try:
                self._conn.execute(
                    "ALTER TABLE users ADD COLUMN premium_until TEXT DEFAULT NULL")
            except Exception:
                pass
            try:
                self._conn.execute(
                    "ALTER TABLE users ADD COLUMN referral_total INTEGER DEFAULT 0")
            except Exception:
                pass
            try:
                self._conn.execute(
                    "ALTER TABLE users ADD COLUMN premium_ref_pending INTEGER DEFAULT 0")
            except Exception:
                pass
            try:
                self._conn.execute(
                    "ALTER TABLE users ADD COLUMN trial_bonus_seconds INTEGER DEFAULT 0")
            except Exception:
                pass
            try:
                self._conn.execute(
                    "ALTER TABLE accounts ADD COLUMN twofa TEXT DEFAULT ''")
            except Exception:
                pass

    def close(self):
        with self._lock:
            self._conn.close()

    def ping(self) -> bool:
        """Cheap health probe: perform a real read against the schema."""
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master "
                    "WHERE type='table' AND name='users'").fetchone()
            return bool(row and row[0])
        except Exception:
            return False

    # ---------- users / permissions ----------
    def upsert_user(self, telegram_id: int, username: str = "", first_name: str = ""):
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO users (telegram_id, username, first_name) VALUES (?,?,?) "
                "ON CONFLICT(telegram_id) DO UPDATE SET username=excluded.username, "
                "first_name=excluded.first_name",
                (telegram_id, username or "", first_name or ""),
            )

    def is_sudo(self, telegram_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT is_sudo FROM users WHERE telegram_id=?", (telegram_id,)
            ).fetchone()
        return bool(row and row["is_sudo"])

    def set_sudo(self, telegram_id: int, on: bool):
        self.upsert_user(telegram_id)
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE users SET is_sudo=? WHERE telegram_id=?", (1 if on else 0, telegram_id)
            )

    def sudo_list(self) -> list:
        with self._lock:
            rows = self._conn.execute("SELECT telegram_id FROM users WHERE is_sudo=1").fetchall()
        return [r["telegram_id"] for r in rows]

    def is_restricted(self, telegram_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT is_restricted FROM users WHERE telegram_id=?", (telegram_id,)
            ).fetchone()
        return bool(row and row["is_restricted"])

    def is_premium(self, telegram_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT is_premium, premium_until FROM users WHERE telegram_id=?",
                (telegram_id,)
            ).fetchone()
        if not row:
            return False
        if row["premium_until"]:
            from datetime import datetime
            try:
                if datetime.fromisoformat(row["premium_until"]) > datetime.now():
                    return True
                # An explicit expiry is authoritative. Do not resurrect an
                # expired subscription from the legacy boolean column.
                return False
            except ValueError:
                return bool(row["is_premium"])
        return bool(row["is_premium"])

    def set_premium(self, telegram_id: int, on: bool):
        self.upsert_user(telegram_id)
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE users SET is_premium=? WHERE telegram_id=?",
                (1 if on else 0, telegram_id),
            )

    def premium_list(self) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT telegram_id FROM users WHERE is_premium=1"
            ).fetchall()
        return [r["telegram_id"] for r in rows]

    # ---------- tiers (free trial / premium expiry) ----------
    def get_tier_state(self, telegram_id: int) -> dict:
        self.upsert_user(telegram_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT trial_started_at, premium_until, is_premium "
                "FROM users WHERE telegram_id=?",
                (telegram_id,),
            ).fetchone()
        return {
            "trial_started_at": row["trial_started_at"] if row else None,
            "premium_until": row["premium_until"] if row else None,
            "is_premium": bool(row and row["is_premium"]),
        }

    def start_trial(self, telegram_id: int, reset_days: int = 90) -> bool:
        """Start a free trial.

        One trial per 90-day cycle (reset_days): a trial that started less
        than ``reset_days`` ago — even after it expired — blocks a new one.
        """
        from datetime import datetime, timedelta
        self.upsert_user(telegram_id)
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT trial_started_at FROM users WHERE telegram_id=?",
                (telegram_id,),
            ).fetchone()
            started = row["trial_started_at"] if row else None
            if started:
                try:
                    start = datetime.fromisoformat(started)
                    if datetime.now() - start < timedelta(days=reset_days):
                        return False
                except ValueError:
                    return False
            now_iso = datetime.now().replace(microsecond=0).isoformat()
            self._conn.execute(
                "UPDATE users SET trial_started_at=? WHERE telegram_id=?",
                (now_iso, telegram_id),
            )
            return True

    def trial_started_at(self, telegram_id: int):
        with self._lock:
            row = self._conn.execute(
                "SELECT trial_started_at FROM users WHERE telegram_id=?",
                (telegram_id,),
            ).fetchone()
        return row["trial_started_at"] if row else None

    def set_premium_until(self, telegram_id: int, until_iso: str = None):
        """Give/refresh premium access: premium_until = now + PREMIUM_DAYS.
        until_iso=None clears any active premium window."""
        self.upsert_user(telegram_id)
        with self._lock, self._conn:
            if until_iso:
                self._conn.execute(
                    "UPDATE users SET is_premium=1, premium_until=? WHERE telegram_id=?",
                    (until_iso, telegram_id),
                )
            else:
                self._conn.execute(
                    "UPDATE users SET is_premium=0, premium_until=NULL WHERE telegram_id=?",
                    (telegram_id,),
                )

    def premium_until(self, telegram_id: int):
        with self._lock:
            row = self._conn.execute(
                "SELECT premium_until FROM users WHERE telegram_id=?",
                (telegram_id,),
            ).fetchone()
        return row["premium_until"] if row else None

    def set_restricted(self, telegram_id: int, on: bool):
        self.upsert_user(telegram_id)
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE users SET is_restricted=? WHERE telegram_id=?",
                (1 if on else 0, telegram_id),
            )

    def restricted_list(self) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT telegram_id FROM users WHERE is_restricted=1"
            ).fetchall()
        return [r["telegram_id"] for r in rows]

    # ---------- activation codes (owner-issued premium keys) ----------
    def create_activation_code(self, target_user_id: int, created_by: int) -> str:
        """Generate a unique single-use premium activation code bound to a user."""
        import secrets
        while True:
            code = (f"SUPREME-{secrets.token_hex(3).upper()}-"
                    f"{secrets.token_hex(3).upper()}")
            with self._lock:
                exists = self._conn.execute(
                    "SELECT 1 FROM activation_codes WHERE code=?", (code,)
                ).fetchone()
            if not exists:
                break
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO activation_codes (code, target_user_id, created_by) "
                "VALUES (?,?,?)",
                (code, target_user_id, created_by),
            )
        return code

    def lookup_code(self, code: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM activation_codes WHERE code=?", (code,)
            ).fetchone()
        return row

    def consume_code(self, code: str, used_by: int) -> bool:
        """Atomically mark a code used. Returns False when already used."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE activation_codes SET used_by=?, used_at=datetime('now') "
                "WHERE code=? AND used_by IS NULL",
                (used_by, code),
            )
            return cur.rowcount > 0

    def codes_for_user(self, target_user_id: int) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM activation_codes WHERE target_user_id=? "
                "ORDER BY created_at DESC",
                (target_user_id,),
            ).fetchall()
        return rows

    # ---------- dynamic owners (added by other owners via !owneradd) ----------
    def add_owner(self, telegram_id: int, added_by: int = 0) -> bool:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO owners (telegram_id, added_by) VALUES (?,?)",
                (telegram_id, added_by),
            )
            cur = self._conn.execute(
                "SELECT changes() AS n"
            )
            return cur.fetchone()["n"] > 0

    def remove_owner(self, telegram_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM owners WHERE telegram_id=?", (telegram_id,)
            )
            return cur.rowcount > 0

    def is_dynamic_owner(self, telegram_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM owners WHERE telegram_id=?", (telegram_id,)
            ).fetchone()
        return bool(row)

    def all_owners(self) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM owners ORDER BY created_at"
            ).fetchall()
        return rows

    # ---------- accounts ----------
    def save_account(self, owner_id: int, api_id: int, api_hash: str, phone: str,
                     session_file: str, status: str = "created", me_id: int = 0,
                     me_name: str = "", twofa: str = ""):
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO accounts (owner_id, api_id, api_hash, phone, session_file, status, me_id, me_name, twofa) "
                "VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(owner_id) DO UPDATE SET api_id=excluded.api_id, api_hash=excluded.api_hash, "
                "phone=excluded.phone, session_file=excluded.session_file, status=excluded.status, "
                "me_id=excluded.me_id, me_name=excluded.me_name, twofa=excluded.twofa, last_seen=datetime('now')",
                (owner_id, api_id, api_hash, phone, session_file, status, me_id, me_name, twofa or ""),
            )

    def get_account(self, owner_id: int):
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM accounts WHERE owner_id=?", (owner_id,)
            ).fetchone()

    def all_accounts(self) -> list:
        with self._lock:
            return self._conn.execute("SELECT * FROM accounts").fetchall()

    def update_account_status(self, owner_id: int, status: str, me_id: int = None, me_name: str = None):
        sets = ["status=?"]
        args = [status]
        if me_id is not None:
            sets.append("me_id=?")
            args.append(me_id)
        if me_name is not None:
            sets.append("me_name=?")
            args.append(me_name)
        args.append(owner_id)
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE accounts SET {', '.join(sets)}, last_seen=datetime('now') WHERE owner_id=?",
                args,
            )

    def delete_account(self, owner_id: int):
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM accounts WHERE owner_id=?", (owner_id,))
            self._conn.execute("DELETE FROM settings WHERE owner_id=?", (owner_id,))

    # ---------- per-user settings blob ----------
    def get_settings(self, owner_id: int) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM settings WHERE owner_id=?", (owner_id,)
            ).fetchone()
        if not row:
            return {}
        try:
            return json.loads(row["data"])
        except (json.JSONDecodeError, TypeError):
            return {}

    def save_settings(self, owner_id: int, data: dict):
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO settings (owner_id, data, updated_at) VALUES (?,?,datetime('now')) "
                "ON CONFLICT(owner_id) DO UPDATE SET data=excluded.data, updated_at=datetime('now')",
                (owner_id, json.dumps(data, ensure_ascii=False)),
            )

    # ---------- audit log ----------
    def audit(self, actor_id: int, action: str, target: str = "",
              detail: dict = None):
        """Record one audit event for an admin/sensitive action."""
        try:
            detail = detail or {}
            with self._lock, self._conn:
                self._conn.execute(
                    "INSERT INTO audit_log (actor_id, action, target, detail) "
                    "VALUES (?,?,?,?)",
                    (actor_id, action, target,
                     json.dumps(detail, ensure_ascii=False)),
                )
        except Exception:
            pass

    def audit_log(self, limit: int = 30):
        """Return the most recent audit events, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
        return rows

    # ---------- referrals ----------
    def record_referral(self, referrer_id: int, referred_id: int) -> bool:
        """Link one unique join to its referrer. Returns False if the referred
        user was already claimed at least once (or referrer == referred)."""
        if referrer_id == referred_id:
            return False
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO referrals (referrer_id, referred_id) "
                "VALUES (?,?)",
                (referrer_id, referred_id),
            )
            return cur.rowcount > 0

    def has_referral(self, referred_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM referrals WHERE referred_id=?", (referred_id,)
            ).fetchone()
        return bool(row)

    def referral_count(self, referrer_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM referrals WHERE referrer_id=?",
                (referrer_id,),
            ).fetchone()
        return row["n"] if row else 0

    def referral_rows(self, referrer_id: int, limit: int = 25) -> list:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM referrals WHERE referrer_id=? "
                "ORDER BY id DESC LIMIT ?",
                (referrer_id, int(limit)),
            ).fetchall()

    def referral_total(self, telegram_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT referral_total FROM users WHERE telegram_id=?",
                (telegram_id,),
            ).fetchone()
        return row["referral_total"] if row else 0

    def bump_referral_total(self, telegram_id: int, n: int = 1) -> int:
        self.upsert_user(telegram_id)
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE users SET referral_total=referral_total+? "
                "WHERE telegram_id=?",
                (int(n), telegram_id),
            )
            row = self._conn.execute(
                "SELECT referral_total FROM users WHERE telegram_id=?",
                (telegram_id,),
            ).fetchone()
        return row["referral_total"] if row else int(n)

    # -- trial-time bonus (referrals while on the free trial) --
    def add_trial_bonus(self, telegram_id: int, seconds: int):
        self.upsert_user(telegram_id)
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE users SET trial_bonus_seconds=trial_bonus_seconds+? "
                "WHERE telegram_id=?",
                (int(seconds), telegram_id),
            )

    def trial_bonus_seconds(self, telegram_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT trial_bonus_seconds FROM users WHERE telegram_id=?",
                (telegram_id,),
            ).fetchone()
        return row["trial_bonus_seconds"] if row else 0

    def set_trial_bonus(self, telegram_id: int, seconds: int):
        self.upsert_user(telegram_id)
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE users SET trial_bonus_seconds=? WHERE telegram_id=?",
                (int(seconds), telegram_id),
            )

    # -- premium credit pool (referrals while premium: 2 refs -> +1 day) --
    def premium_ref_pending(self, telegram_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT premium_ref_pending FROM users WHERE telegram_id=?",
                (telegram_id,),
            ).fetchone()
        return row["premium_ref_pending"] if row else 0

    def set_premium_ref_pending(self, telegram_id: int, n: int):
        self.upsert_user(telegram_id)
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE users SET premium_ref_pending=? WHERE telegram_id=?",
                (int(n), telegram_id),
            )

    def extend_premium(self, telegram_id: int, seconds: int):
        """Stack extra time on top of the current premium window (from now if
        the window already expired)."""
        from datetime import datetime, timedelta
        self.upsert_user(telegram_id)
        now = datetime.now()
        until = self.premium_until(telegram_id)
        base = now
        if until:
            try:
                base = max(now, datetime.fromisoformat(until))
            except ValueError:
                base = now
        new_until = base + timedelta(seconds=int(seconds))
        self.set_premium_until(telegram_id, new_until.replace(microsecond=0).isoformat())

    # ---------- bot starts (who opened/started the bot) ----------
    def record_start(self, user_id: int):
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO bot_starts (user_id, last_started_at) VALUES (?, datetime('now')) "
                "ON CONFLICT(user_id) DO UPDATE SET last_started_at=datetime('now')",
                (user_id,),
            )

    def count_starts(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM bot_starts").fetchone()
        return row["n"] if row else 0

    def all_starts(self) -> list:
        """All users who started the bot, newest first, with profile info."""
        with self._lock:
            return self._conn.execute(
                "SELECT bs.*, u.username, u.first_name, u.is_premium, "
                "u.premium_until, u.is_restricted, u.is_sudo "
                "FROM bot_starts bs LEFT JOIN users u "
                "ON u.telegram_id = bs.user_id "
                "ORDER BY bs.first_started_at DESC"
            ).fetchall()

    def all_user_ids(self) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT telegram_id FROM users ORDER BY telegram_id"
            ).fetchall()
        return [r["telegram_id"] for r in rows]

    # ---------- support tickets (inbox) ----------
    def create_ticket(self, user_id: int, kind: str, category: str,
                      priority: str, message: str, context: dict) -> int:
        """Insert a new open ticket, return its id."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO inbox_entries (user_id, kind, category, "
                "priority, message, context) VALUES (?,?,?,?,?,?)",
                (user_id, kind, category, priority, message,
                 json.dumps(context, ensure_ascii=False)),
            )
            return cur.lastrowid

    def get_ticket(self, ticket_id: int):
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM inbox_entries WHERE id=?", (ticket_id,)
            ).fetchone()

    def open_ticket_for_user(self, user_id: int):
        """Return the user's oldest still-open ticket (dedupe spam)."""
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM inbox_entries WHERE user_id=? AND status='open' "
                "ORDER BY id LIMIT 1", (user_id,)
            ).fetchone()

    def open_ticket_for_user_kind(self, user_id: int, kind: str):
        """Return the user's oldest still-open ticket of a given kind."""
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM inbox_entries WHERE user_id=? AND kind=? "
                "AND status='open' ORDER BY id LIMIT 1",
                (user_id, kind),
            ).fetchone()

    def _ticket_filters_sql(self, filters: dict = None):
        """WHERE clause + args for ticket queries (status open + filters).

        Supported filters: priority, unassigned (True), assigned (owner id).
        """
        f = filters or {}
        where = ["status='open'"]
        args = []
        if f.get("priority"):
            where.append("priority=?")
            args.append(f["priority"])
        if f.get("user_id"):
            where.append("user_id=?")
            args.append(f["user_id"])
        if f.get("unassigned"):
            where.append("assigned IS NULL")
        if f.get("assigned"):
            where.append("assigned=?")
            args.append(f["assigned"])
        return " AND ".join(where), args

    def open_tickets(self, limit=None, offset=0, filters=None) -> list:
        """Open tickets, priority-first (urgent > high > normal) then id.

        No args -> every open ticket (backwards compatible).
        """
        where, args = self._ticket_filters_sql(filters)
        sql = ("SELECT * FROM inbox_entries WHERE " + where
               + " ORDER BY CASE priority WHEN 'urgent' THEN 0 "
               + "WHEN 'high' THEN 1 ELSE 2 END, id")
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            args += [int(limit), int(offset)]
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def count_open_tickets(self, filters=None) -> int:
        where, args = self._ticket_filters_sql(filters)
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM inbox_entries WHERE " + where,
                args).fetchone()
        return row["n"] if row else 0

    def count_user_tickets(self, user_id: int) -> int:
        """Total tickets a user ever opened (open or closed)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM inbox_entries WHERE user_id=?",
                (user_id,)).fetchone()
        return row["n"] if row else 0

    def user_tickets(self, user_id: int) -> list:
        """All tickets for a user, newest first."""
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM inbox_entries WHERE user_id=? ORDER BY id DESC",
                (user_id,)).fetchall()

    def append_ticket_reply(self, ticket_id: int, by_id: int, text: str):
        from datetime import datetime
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT replies FROM inbox_entries WHERE id=?", (ticket_id,)
            ).fetchone()
            replies = []
            if row and row["replies"]:
                try:
                    replies = json.loads(row["replies"])
                except (json.JSONDecodeError, TypeError):
                    replies = []
            replies.append({
                "by": by_id,
                "text": text,
                "at": datetime.utcnow().isoformat(timespec="seconds"),
            })
            self._conn.execute(
                "UPDATE inbox_entries SET replies=?, updated_at=datetime('now') "
                "WHERE id=?",
                (json.dumps(replies, ensure_ascii=False), ticket_id),
            )

    def assign_ticket(self, ticket_id: int, owner_id: int):
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE inbox_entries SET assigned=?, "
                "updated_at=datetime('now') WHERE id=?",
                (owner_id, ticket_id),
            )

    def set_ticket_priority(self, ticket_id: int, priority: str):
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE inbox_entries SET priority=?, "
                "updated_at=datetime('now') WHERE id=?",
                (priority, ticket_id),
            )

    def mark_ticket_escalated(self, ticket_id: int):
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE inbox_entries SET escalated=1, "
                "updated_at=datetime('now') WHERE id=?",
                (ticket_id,),
            )

    def close_ticket(self, ticket_id: int, by_id: int):
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE inbox_entries SET status='closed', "
                "assigned=COALESCE(assigned, ?), updated_at=datetime('now') "
                "WHERE id=?",
                (by_id, ticket_id),
            )

    def unresponded_tickets(self, hours: float) -> list:
        """Open, never-escalated tickets with no replies, untouched for
        ``hours`` — candidates for SLA escalation."""
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM inbox_entries WHERE status='open' "
                "AND escalated=0 AND replies='[]' "
                "AND created_at <= datetime('now', ?)",
                (f"-{int(hours)} hours",),
            ).fetchall()
