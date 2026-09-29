import re

from config import config

# Redaction must be MORE permissive than validation, never less. The hosting
# paths (bot_hosting.TOKEN_RE, shard/topology.TOKEN_RE, bot_creator.TOKEN_RE)
# all accept \d{5,12} bot ids; this used to require \d{6,12}, so a token whose
# bot id happened to be 5 digits was accepted for hosting but silently NOT
# redacted — it would land in supreme.log in full. The lower bound is now 4
# and there is no upper bound, so any future bot-id length stays covered.
_TOKEN_RE = re.compile(r"\d{4,}:[A-Za-z0-9_-]{20,}")
_HASH_RE = re.compile(r"[a-f0-9]{32}")
_PHONE_RE = re.compile(r"\+?\d{10,15}")
_SESSION_RE = re.compile(r"(?i)(otp|password|code|session|token|hash)\s*[=:]\s*\S+")


def is_owner(user_id: int) -> bool:
    if user_id == config.OWNER_ID:
        return True
    # OWNER_IDS may hold strings from env; normalise for a reliable int match.
    return any(user_id == int(x) for x in config.OWNER_IDS
               if str(x).lstrip("-").isdigit())


def sanitize(text: str) -> str:
    """Redact bot tokens, api hashes, phone numbers and secrets for logs."""
    if not text:
        return text
    text = _TOKEN_RE.sub("<REDACTED_TOKEN>", text)
    text = _HASH_RE.sub("<REDACTED_HASH>", text)
    text = _PHONE_RE.sub("<REDACTED_PHONE>", text)
    text = _SESSION_RE.sub(r"\1 <REDACTED>", text)
    return text


def is_sudo(db, user_id: int) -> bool:
    if is_owner(user_id):
        return True
    return db.is_sudo(user_id)


def can_use_bot(db, user_id: int) -> tuple:
    """Returns (allowed, reason)."""
    if is_owner(user_id):
        return True, ""
    if db.is_restricted(user_id):
        return False, "restricted"
    return True, ""


def redact_api_hash(api_hash: str) -> str:
    return "<REDACTED>" if api_hash else ""


def mask_phone(phone: str) -> str:
    """Mask a phone number, keeping the prefix and last 2 digits visible."""
    if not phone:
        return ""
    digits = phone.strip()
    if len(digits) <= 4:
        return "*" * len(digits)
    return digits[:2] + "*" * (len(digits) - 4) + digits[-2:]


def mask_api_id(api_id) -> str:
    """Mask an API id, keeping only the last 4 digits visible."""
    s = str(api_id or 0)
    if len(s) <= 4:
        return s
    return "*" * (len(s) - 4) + s[-4:]


def fmt_duration(seconds) -> str:
    """Human-readable duration: 2h 5m / 5m 3s / 42s."""
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"
