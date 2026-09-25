"""Gemini AI for hosted bots (multi-key rotation, aiohttp + requests fallback).

Connection handling: one shared ``aiohttp.ClientSession`` per process, created
lazily on first use and reused afterwards. The previous version built a new
session *and* a new ``TCPConnector`` inside every ``gemini_ask`` call, so each
AI reply paid a full DNS lookup + TCP connect + TLS handshake to
generativelanguage.googleapis.com before it could even send the prompt. On a
cold connection that handshake is the dominant cost of the request, and it was
paid again on the next message because nothing was kept alive.

The session is bound to the event loop it was created on. Under sharding each
process has exactly one loop, so this is a plain per-process singleton; the
loop check exists because tests and the single-process debug path call
``asyncio.run`` repeatedly, and reusing a session whose loop has closed raises
"Event loop is closed" from inside unrelated code.
"""
import asyncio
import logging
import os

logger = logging.getLogger("supreme.hosted.ai")

AI_SYSTEM_PROMPT = (
    "You are the official support assistant of TEAM SUPREME — a Telegram "
    "bot-hosting platform. Be friendly, concise, and helpful. Answer in "
    "Hinglish when the user writes in Hindi/Roman-Urdu. Never reveal "
    "internal secrets."
)

GEMINI_API_KEYS = list(dict.fromkeys(
    k.strip()
    for part in (os.getenv("GEMINI_API_KEY", ""),
                 os.getenv("GEMINI_API_KEYS", ""))
    for k in part.split(",") if k.strip()))
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-1.5-flash")
GEMINI_URL = (f"https://generativelanguage.googleapis.com/v1beta/models/"
              f"{GEMINI_MODEL}:generateContent")

AI_HISTORY: dict = {}
_AI_HIST_MAX = 3000

_gemini_key_idx = 0

# Shared HTTP session state (per process / per event loop).
_SESSION = None
_SESSION_LOOP = None
_SESSION_LOCK = None


def _next_gemini_key():
    global _gemini_key_idx
    key = GEMINI_API_KEYS[_gemini_key_idx % len(GEMINI_API_KEYS)]
    _gemini_key_idx += 1
    return key


async def _get_session():
    """Return the process-wide aiohttp session, creating it on first use.

    Returns ``None`` if aiohttp is unavailable, so the caller can fall back to
    the threaded ``requests`` path.
    """
    global _SESSION, _SESSION_LOOP, _SESSION_LOCK

    try:
        import aiohttp
    except ImportError:
        return None

    loop = asyncio.get_running_loop()
    if _SESSION_LOCK is None:
        _SESSION_LOCK = asyncio.Lock()

    async with _SESSION_LOCK:
        if _SESSION is not None and _SESSION_LOOP is not loop:
            # Belongs to a loop that is gone (repeated asyncio.run in tests,
            # or a restarted shard role). Drop it rather than reuse it.
            await _close_session_unlocked()
        if _SESSION is None or _SESSION.closed:
            connector = aiohttp.TCPConnector(
                limit=10,                 # reuse up to 10 keep-alive conns
                ttl_dns_cache=300,
                enable_cleanup_closed=True,
            )
            _SESSION = aiohttp.ClientSession(
                connector=connector,
                timeout=aiohttp.ClientTimeout(total=30),
            )
            _SESSION_LOOP = loop
    return _SESSION


async def _close_session_unlocked():
    global _SESSION, _SESSION_LOOP
    session, _SESSION, _SESSION_LOOP = _SESSION, None, None
    if session is None:
        return
    try:
        await session.close()
        # aiohttp needs a beat to let the connector finish closing its
        # transports, otherwise it logs "Unclosed client session/connections".
        await asyncio.sleep(0.25)
    except Exception as exc:                       # pragma: no cover
        logger.debug("closing AI session raised %s: %s", type(exc).__name__, exc)


async def close_ai_session():
    """Shut the shared session down. Call on process exit so aiohttp does not
    warn about unclosed connections."""
    if _SESSION_LOCK is None:
        await _close_session_unlocked()
        return
    async with _SESSION_LOCK:
        await _close_session_unlocked()


async def gemini_ask(history):
    if not GEMINI_API_KEYS:
        return ("❌ ᴋᴏɪ ɢᴇᴍɪɴɪ ᴀᴘɪ ᴋᴇʏ ɴᴀʜɪ ʜᴀɪ! ᴇɴᴠ GEMINI_API_KEY "
                "ꜱᴇᴛ ᴋᴀʀᴏ.")
    payload = {
        "system_instruction": {"parts": [{"text": AI_SYSTEM_PROMPT}]},
        "contents": history,
        "generationConfig": {"temperature": 0.85, "maxOutputTokens": 1024},
    }
    last_err = ""

    session = await _get_session()
    if session is not None:
        for _ in range(len(GEMINI_API_KEYS)):
            key = _next_gemini_key()
            try:
                async with session.post(GEMINI_URL, params={"key": key},
                                        json=payload) as resp:
                    if resp.status == 429:
                        last_err = "quota exceeded"
                        await asyncio.sleep(0)
                        continue
                    if resp.status != 200:
                        last_err = f"HTTP {resp.status}"
                        continue
                    data = await resp.json()
                    return (data["candidates"][0]["content"]["parts"][0]
                            ["text"].strip())
            except asyncio.TimeoutError:
                last_err = "timeout"
                continue
            except Exception as e:
                last_err = str(e)
                # A broken shared session would otherwise poison every later
                # call, so drop it and let the next one rebuild.
                try:
                    if session.closed:
                        await close_ai_session()
                except Exception:
                    pass
                continue

    # fallback: requests in a thread
    def _sync_ask(key):
        try:
            import requests
            r = requests.post(GEMINI_URL, params={"key": key},
                              json=payload, timeout=30)
            if r.status_code == 200:
                return (r.json()["candidates"][0]["content"]["parts"][0]
                        ["text"].strip())
        except Exception:
            pass
        return None

    try:
        for _ in range(len(GEMINI_API_KEYS)):
            key = _next_gemini_key()
            result = await asyncio.to_thread(_sync_ask, key)
            if result:
                return result
    except Exception as e:
        last_err = str(e)
    return (f"❌ AI services are not active on this bot ({last_err}) — "
            " Use @Teamsupreme_bot for AI and other services.")
