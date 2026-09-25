"""Gemini AI for hosted bots (multi-key rotation, aiohttp + requests fallback)."""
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


def _next_gemini_key():
    global _gemini_key_idx
    key = GEMINI_API_KEYS[_gemini_key_idx % len(GEMINI_API_KEYS)]
    _gemini_key_idx += 1
    return key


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
    try:
        import aiohttp
        connector = aiohttp.TCPConnector(limit=10, ttl_dns_cache=300)
        async with aiohttp.ClientSession(connector=connector) as session:
            for _ in range(len(GEMINI_API_KEYS)):
                key = _next_gemini_key()
                try:
                    async with session.post(
                        GEMINI_URL, params={"key": key}, json=payload,
                        timeout=aiohttp.ClientTimeout(total=30)
                    ) as resp:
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
                    continue
    except ImportError:
        pass
    except Exception as e:
        last_err = str(e)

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