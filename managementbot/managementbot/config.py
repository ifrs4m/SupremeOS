import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent


def _int(name: str, default: int = 0) -> int:
    try:
        return int(os.getenv(name, str(default)) or str(default))
    except ValueError:
        return default


def _float(name: str, default: float = 0.0) -> float:
    try:
        return float(os.getenv(name, str(default)) or str(default))
    except ValueError:
        return default


def _list(name: str) -> list:
    raw = os.getenv(name, "")
    return [x.strip() for x in raw.split(",") if x.strip()]


class Config:
    """Application-level configuration. NEVER put per-user runtime state here."""

    # Version marker — shown in !ping/!stats/help so you can tell which
    # process is responding (old code vs this deployment).
    PLATFORM_VERSION: str = "2.0.0"

    # Management bot (Team Supreme lead bot)
    BOT_TOKEN: str = os.getenv("BOT_TOKEN", "")

    # Owners / sudo
    OWNER_ID: int = _int("OWNER_ID")
    OWNER_IDS: list = _list("OWNER_IDS") or ([str(OWNER_ID)] if OWNER_ID else [])

    # Default Telegram API credentials (fallback when user does not supply own)
    DEFAULT_API_ID: int = _int("DEFAULT_API_ID")
    DEFAULT_API_HASH: str = os.getenv("DEFAULT_API_HASH", "")

    # Local Bot API server (official telegram-bot-api binary — MTProto path,
    # no api.telegram.org/Cloudflare). Set LOCAL_BOTAPI=1 and optionally
    # BOTAPI_PORT to route all bots through it. The server must already be
    # running (see botapi/run_botapi.ps1). When 0, api.telegram.org is used.
    LOCAL_BOTAPI: int = _int("LOCAL_BOTAPI", 0)
    BOTAPI_PORT: int = _int("BOTAPI_PORT", 8081)

    # Paths
    DATABASE_PATH: str = os.getenv("DATABASE_PATH", "data/supreme.db")
    SESSIONS_DIR: str = os.getenv("SESSIONS_DIR", "sessions")
    TEMP_DIR: str = os.getenv("TEMP_DIR", "temp")
    LOG_DIR: str = os.getenv("LOG_DIR", "logs")

    # Saved bots list used by !add / !removebots (per-user override possible)
    SAVED_BOTS: list = _list("SAVED_BOTS")

    # Behaviour
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()
    # Song backend quality: 320 (full, big file, slower upload) | 160 | 96.
    SONG_QUALITY: str = os.getenv("SONG_QUALITY", "320")
    FLOOD_SLEEP_THRESHOLD: int = _int("FLOOD_SLEEP_THRESHOLD", 60)
    # Bots created per /clone run (BotFather wizard via the user's own userbot)
    BOT_CLONE_MAX: int = _int("BOT_CLONE_MAX", 10)
    RECONNECT_BACKOFF_BASE: float = _float("RECONNECT_BACKOFF_BASE", 2.0)
    RECONNECT_BACKOFF_MAX: float = _float("RECONNECT_BACKOFF_MAX", 60.0)

    FFMPEG_DIR: str = os.getenv("FFMPEG_DIR", "ffmpeg")
    # Full path to the ffmpeg executable (takes precedence over PATH/FFMPEG_DIR)
    FFMPEG_PATH: str = os.getenv("FFMPEG_PATH", "")

    # Headless/testing: start manager + supervisor without the management bot.
    SUPREME_SKIP_BOT: bool = os.getenv("SUPREME_SKIP_BOT", "false").lower() == "true"

    # ---- tiers (free trial / premium) ----
    TRIAL_DAYS: int = _int("TRIAL_DAYS", 7)
    PREMIUM_DAYS: int = _int("PREMIUM_DAYS", 60)
    TRIAL_MAX_BOTS: int = _int("TRIAL_MAX_BOTS", 2)
    PREMIUM_MAX_BOTS: int = _int("PREMIUM_MAX_BOTS", 20)
    TRIAL_RESET_DAYS: int = _int("TRIAL_RESET_DAYS", 90)

    # ---- Supreme network (coordination) ----
    # Telegram user IDs of the official Team Supreme bots (e.g. the
    # Cloudflare Workers AI bot). Coordination runs for Premium users only.
    SUPREME_NETWORK_IDS: list = _list("SUPREME_NETWORK_IDS") or ["8901105925"]
    SUPREME_AI_BOT_USERNAME: str = os.getenv("SUPREME_AI_BOT_USERNAME", "Teamsupreme_bot")

    # Worker verification (for connection prompt when bots join groups)
    WORKER_VERIFY_URL: str = os.getenv("WORKER_VERIFY_URL", "")
    WORKER_VERIFY_TOKEN: str = os.getenv("WORKER_VERIFY_TOKEN", "")

    def ensure_dirs(self):
        for d in (self.DATABASE_PATH.rsplit("/", 1)[0] if "/" in self.DATABASE_PATH else "data",
                  self.SESSIONS_DIR, self.TEMP_DIR, self.LOG_DIR, self.FFMPEG_DIR):
            Path(d).mkdir(parents=True, exist_ok=True)

    def validate(self):
        if not self.BOT_TOKEN:
            raise RuntimeError(
                "BOT_TOKEN missing. The management bot is required — put its token in .env"
            )
        if not self.OWNER_ID:
            raise RuntimeError("OWNER_ID missing. Put the owner telegram ID in .env")


config = Config()
