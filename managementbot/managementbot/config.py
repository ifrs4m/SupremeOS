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

    # ---- HTTP transport ----
    # "1.1" or "2". PTB implements HTTP/2 through the pure-Python h2/hpack
    # stack, which measured 265 us of CPU per Bot API call against 4.4 us for
    # HTTP/1.1 (~60x) — all of it charged to the single thread that owns the
    # event loop. HTTP/2 only pays off when many requests multiplex over ONE
    # connection; here every bot has its own httpx client, so the
    # multiplexing benefit never materialises and only the HPACK tax remains.
    # Override with SUPREME_HTTP_VERSION=2 to A/B it on your own hardware
    # (botapi/probe.py measures the difference).
    HTTP_VERSION: str = os.getenv("SUPREME_HTTP_VERSION", "1.1").strip() or "1.1"
    # Sockets per Application (i.e. per hosted bot).
    #
    # These were briefly lowered to 8/4 on the reasoning that a bot issues
    # "one long-poll plus a handful of calls at a time". That reasoning was
    # wrong for this platform and the change was a throughput regression: a
    # single bot routinely has many loops in flight *simultaneously* — NC
    # renaming one chat while spam1..spam4, raid, photo and react loops run in
    # others, plus live replies to users. Every one of those is an independent
    # task awaiting the Bot API, and httpx queues any call beyond the pool
    # size. A pool of 8 therefore capped a busy bot at 8 concurrent requests
    # and silently serialised the rest, which is exactly the "NC feels slow"
    # symptom.
    #
    # Restored to the previous 32/16. Cost is bounded and small: sockets plus
    # httpx state, no extra memory per idle connection worth worrying about on
    # a 32 GB VM, and HTTP/1.1 (the default above) makes each connection ~60x
    # cheaper in CPU than HTTP/2 was, so a larger pool is now affordable where
    # it previously was not. Raise further with SUPREME_CONNECTION_POOL_SIZE if
    # a tenant runs more concurrent loops than this.
    CONNECTION_POOL_SIZE: int = _int("SUPREME_CONNECTION_POOL_SIZE", 32)
    GET_UPDATES_POOL_SIZE: int = _int("SUPREME_GET_UPDATES_POOL_SIZE", 16)

    # Concurrent setChatTitle streams per bot, per NC chat.
    #
    # One loop per bot issues one rename at a time and then waits out the
    # round trip, so that bot's ceiling is 1/RTT renames per second no matter
    # how fast the CPU or the fleet is. At a realistic 50-150ms Bot API round
    # trip that is roughly 7-20 renames/sec per bot, and nothing in the code
    # can raise it - the loop is idle, waiting on the network.
    #
    # Firing several renames concurrently does raise it, because the waits
    # overlap: K streams gives ~K/RTT. Titles are position-independent (each
    # stream pulls the next frame from a shared counter), so the chat still
    # cycles the full frame list, just faster.
    #
    # Applied ONLY when the tenant has not configured a delay. An operator who
    # sets delay=1s is asking for one rename per second and getting K would
    # silently multiply their intent; at delay=0 they are asking for maximum
    # speed, which is what this delivers. Telegram's own 429/RetryAfter is
    # still honoured per stream, so back-pressure from Telegram caps it.
    NC_STREAMS: int = max(1, _int("SUPREME_NC_STREAMS", 4))

    # ---- deliberately NOT cached: tier lookups ----
    # A TTL cache on tiers.tier() was considered and rejected on measurement.
    # tier() costs 10.9us for 3 SQLite reads (WAL + 64MB page cache + mmap).
    # For scale: one HTTP/2 API call was 265us and the pyaes upload path was
    # ~1,023,000us — both fixed elsewhere. Caching would save microseconds and
    # buy a real correctness bug in exchange: a user who activates Premium or
    # redeems a code would keep seeing "none" until the TTL expired, unless
    # every present and future mutation site remembered to invalidate. That is
    # a bad trade. Do not re-add this without a measurement that changes it.

    # ---- process sharding (see shard/ and supreme.py) ----
    # auto | sharded | single. 0 means "derive from SUPREME_MODE".
    SHARD_COUNT: int = _int("SUPREME_SHARD_COUNT", 0)
    UB_SHARDS: int = _int("SUPREME_UB_SHARDS", 0)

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
