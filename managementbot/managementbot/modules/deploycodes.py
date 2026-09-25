"""GC Deploy — one-time codes that let a userbot deploy another user's hosted bots.

``target_owner == 0`` means EVERY hosted bot on the platform (all tenants).
Only the universal owner generates codes. The target user is never notified.
Module-level dict is shared across the single-process architecture
(supreme.py).
"""
import secrets
import string
import time

# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------
CODE_TTL = 6 * 3600           # 6 hours
CODE_MAX_USES = 10            # reusable within TTL for multiple group deploys

# code -> {"owner_id": int, "created": float, "expires": float,
#          "uses": int, "max_uses": int, "revoked": bool}
DEPLOY_CODES: dict = {}


def _make_code(length: int = 8) -> str:
    """Generate a short, readable uppercase code (no ambiguous chars)."""
    alphabet = string.ascii_uppercase.replace("O", "").replace("I", "") \
                .replace("L", "") + string.digits.replace("0", "").replace("1", "")
    return "".join(secrets.choice(alphabet) for _ in range(length))


def generate_deploy_code(target_owner: int, ttl: int | None = None,
                         max_uses: int | None = None, note: str = "") -> str:
    """Create a new deploy code for ``target_owner``'s hosted bots."""
    ttl = ttl or CODE_TTL
    max_uses = max_uses if max_uses is not None else CODE_MAX_USES
    code = _make_code()
    DEPLOY_CODES[code] = {
        "owner_id": target_owner,
        "created": time.time(),
        "expires": time.time() + ttl,
        "uses": 0,
        "max_uses": max_uses,
        "revoked": False,
        "note": note,
    }
    return code


def lookup_deploy_code(code: str) -> dict | None:
    """Return the entry for ``code`` or None if invalid / expired / revoked."""
    entry = DEPLOY_CODES.get(code.upper().strip())
    if entry is None:
        return None
    if entry["revoked"]:
        return None
    if time.time() > entry["expires"]:
        DEPLOY_CODES.pop(code.upper().strip(), None)
        return None
    return entry


def consume_deploy_code(code: str) -> dict | None:
    """Mark a code as used (increment counter). Returns entry or None."""
    code = code.upper().strip()
    entry = DEPLOY_CODES.get(code)
    if entry is None or entry["revoked"]:
        return None
    if time.time() > entry["expires"]:
        DEPLOY_CODES.pop(code, None)
        return None
    entry["uses"] += 1
    # auto-revoke after max uses
    if entry["uses"] >= entry["max_uses"]:
        entry["revoked"] = True
    return entry


def revoke_deploy_code(code: str) -> bool:
    """Revoke a code immediately. Returns True if found."""
    entry = DEPLOY_CODES.pop(code.upper().strip(), None)
    if entry:
        return True
    return False


def active_deploy_codes() -> list:
    """Return list of (code, entry) for all non-expired, non-revoked codes."""
    now = time.time()
    out = []
    for code, entry in list(DEPLOY_CODES.items()):
        if entry["revoked"] or now > entry["expires"]:
            DEPLOY_CODES.pop(code, None)
            continue
        out.append((code, entry))
    return sorted(out, key=lambda x: x[1]["created"], reverse=True)
