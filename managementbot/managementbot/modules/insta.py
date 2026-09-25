"""Auto Instagram reel/post -> video conversion (!instalink).

The account owner sends an Instagram link:
  - in DMs:        it is converted instantly (default ON). Text written
                   AFTER the link becomes the video caption.
  - in groups:     converted only when `-c` is appended after the link.
                   Text after `-c` becomes the caption (optional).

Only the OWNER's own outgoing messages ever trigger a conversion — other
users' messages, forwards from strangers and hosted bots are never touched.

How it works: yt-dlp (the industry-standard extractor, actively updated)
resolves the direct mp4 URL from Instagram's public CDN — no API key and no
login needed for public posts. Once a video has been sent, its Telegram
file-id is captured and the raw file is deleted a short while after —
later requests for the SAME reel go out instantly over the file-id (zero
disk, zero re-download), exactly like the big public downloader bots.
`!instalink clear` empties the cache + file-ids.

Requirement: `pip install yt-dlp` on the host (see requirements.txt).
Config: `!instalink on` / `!instalink off` / `!instalink` (status).
"""
import asyncio
import base64
import json
import logging
import os
import re
import time

from telethon import events
from telethon.errors import FloodWaitError
from telethon.tl import types as _tl

from modules.helpers import (is_owner_event, pat, run_owner_cmd,
                             sleep_handle_flood)
from tiers import is_premium

logger = logging.getLogger("supreme.insta")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# instagram.com / instagr.am  ->  reel/reels/p/tv/stories/<shortcode>
IG_RE = re.compile(
    r"https?://(?:www\.|m\.|mobile\.)?(?:instagram\.com|instagr\.am)/"
    r"(?:share/)?(reels?|p|tv|stories)/([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)

_CAP_MD_LINK = re.compile(r"\[([^\]]*)\]\(\s*https?://\S+\)", re.IGNORECASE)
_CAP_RAW_URL = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
# URL query leftovers (`?stkn=...`, `?igsh=...`, `?utm_source=...`) that survive
# URL-stripping — phones sometimes split long links so the query arrives as its
# own space-separated token. Only key=value tokens are eaten (a caption like
# "? yaar" or "?!" is never touched).
_CAP_QUERY_TOK = re.compile(r"\?[^\s=]*=[^\s]*")
_CAP_DANGLE = re.compile(r"\]\(|\[\]")
GROUP_MARKER = "-c"
COOLDOWN_SECS = 20.0   # per-chat throttle for free users only (premium: unlimited)
MAX_DOWNLOAD_BYTES = 120 * 1024 * 1024  # hard cap per reel (Telegram upload limit)
DEP_MISSING = "no_ytdlp"


def _clean_caption(raw: str) -> str:
    """Make caption text-only: `[text](url)` keeps just the display text, any
    other URL/token is dropped, stray `](...)` remnants removed, whitespace
    collapsed, max 1024 chars."""
    if not raw:
        return ""
    raw = _CAP_MD_LINK.sub(r"\1", raw)
    raw = _CAP_RAW_URL.sub(" ", raw)
    raw = _CAP_QUERY_TOK.sub(" ", raw)
    raw = _CAP_DANGLE.sub(" ", raw)
    return " ".join(raw.split())[:1024]


# ---------------------------------------------------------------------- #
# pure helpers (unit tested)
# ---------------------------------------------------------------------- #
def _url_query_end(text: str, start: int) -> int:
    """Index right after the URL that ``start`` was cut at: consume any
    trailing slashes plus a query string glued to it (``.../reel/AbC/?stkn=x``
    or ``.../reel/AbC?igsh=...``). Query params belong to the LINK — they must
    never leak into the caption."""
    i = start
    n = len(text)
    while i < n and text[i] in "/\\":
        i += 1
    if i < n and text[i] == "?":
        i += 1
        while i < n and text[i] not in " \t\r\n\u00a0":
            i += 1
    return i


def extract_url(text: str):
    m = IG_RE.search(text or "")
    if not m:
        return None
    return text[m.start(): _url_query_end(text, m.end())].rstrip("/\\")


def extract_shortcode(text: str):
    m = IG_RE.search(text or "")
    return m.group(2) if m else None


def extract_kind(text: str):
    m = IG_RE.search(text or "")
    return m.group(1) if m else None


def as_ig_url(kind: str, shortcode: str) -> str:
    """Build a canonical URL yt-dlp understands safely."""
    return f"https://www.instagram.com/{kind}/{shortcode}/"


def has_group_marker(text: str) -> bool:
    """Group conversion needs a standalone `-c` token (anywhere in the text).
    The caption (if any) follows that marker."""
    return GROUP_MARKER in [t.lower() for t in (text or "").split()]


def extract_caption(text: str, is_private: bool) -> str:
    """Caption for the converted video, per chat type:
      - private: the text written AFTER the Instagram link.
      - group:   the text written AFTER the `-c` marker.
    URLs/markdown artifacts are stripped out — only real caption text remains.
    Returns "" when there is no caption."""
    text = text or ""
    if is_private:
        m = IG_RE.search(text)
        raw = text[_url_query_end(text, m.end()):] if m else ""
        raw = raw.strip()
    else:
        toks = text.split()
        if GROUP_MARKER in [t.lower() for t in toks]:
            i = next(i for i, t in enumerate(toks) if t.lower() == GROUP_MARKER)
            raw = " ".join(toks[i + 1:])
        else:
            raw = ""
    return _clean_caption(raw)


def should_convert(event, state):
    """Return the IG shortcode when this OUTGOING message must convert, else None.

    Rules: only the owner's own messages, feature on, and in non-private
    chats the `-c` marker is required.
    """
    if not getattr(event, "out", False):
        return None
    if not getattr(state, "insta_auto", True):
        return None
    text = getattr(event, "text", "") or ""
    if "instagram" not in text.lower() and "instagr.am" not in text.lower():
        return None
    if not getattr(event, "is_private", False) and not has_group_marker(text):
        return None
    return extract_shortcode(text)


def cooldown_ok(inst, chat_id: int, now=None, premium: bool = False) -> bool:
    if premium:
        return True  # premium: unlimited, no throttling
    now = time.monotonic() if now is None else now
    last = (getattr(inst, "_insta_last", None) or {}).get(chat_id, 0.0)
    return not last or (now - last) >= COOLDOWN_SECS


def ytdlp_available() -> bool:
    import importlib.util
    return importlib.util.find_spec("yt_dlp") is not None


# ---------------------------------------------------------------------- #
# server-side media cache. The first fetch of a reel is real-time; once a
# video has been uploaded its Telegram file-id is stored in a tiny `{shortcode}.json`
# sidecar and the on-disk .mp4 is deleted shortly after — repeat reels then
# go out instantly over the file-id (zero disk, zero re-download), exactly
# like the big public downloader bots.
# ---------------------------------------------------------------------- #
CACHE_DIR_NAME = "igl_cache"
CACHE_MAX_FILES = 200
CACHE_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB cap
FILE_TTL_SECS = 120    # .mp4 is kept as fallback until its file-id is captured + TTL
SIDECAR_EXT = ".json"  # tiny file-id reference (kept; .mp4 is deleted after TTL)


def _cache_dir():
    d = os.environ.get("IGL_CACHE_DIR")
    if not d:
        try:
            from config import config
            d = str(config.BASE_DIR / CACHE_DIR_NAME)
        except Exception:
            d = os.path.join(os.getcwd(), CACHE_DIR_NAME)
    os.makedirs(d, exist_ok=True)
    return d


def cache_path_for(shortcode: str) -> str:
    return os.path.join(_cache_dir(), f"{shortcode}.mp4")


def _sidecar_path(shortcode: str) -> str:
    return os.path.join(_cache_dir(), f"{shortcode}{SIDECAR_EXT}")


def _file_ref_save(shortcode: str, media) -> bool:
    """Persist the sent message's media id/access_hash/file_reference so later
    sends reuse the Telegram file-id instead of the on-disk copy."""
    doc = (getattr(media, "document", None) or getattr(media, "video", None)
           or getattr(media, "round_video", None) or getattr(media, "gif", None))
    if not doc or not getattr(doc, "id", None):
        return False
    data = {
        "id": str(doc.id),
        "ah": str(getattr(doc, "access_hash", 0) or 0),
        "fr": base64.b64encode(getattr(doc, "file_reference", b"") or b"").decode(),
    }
    try:
        with open(_sidecar_path(shortcode), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        return True
    except Exception:
        return False


def _file_ref_load(shortcode: str):
    """Rehydrate (data_dict, file_reference_bytes) from the sidecar, else None."""
    p = _sidecar_path(shortcode)
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        if not d.get("id"):
            return None
        fr = base64.b64decode(d.get("fr") or "") if d.get("fr") else b""
        return d, fr
    except Exception:
        return None


def cache_size_info():
    import glob
    files = glob.glob(os.path.join(_cache_dir(), "*.mp4"))
    total = 0
    for f in files:
        try:
            total += os.path.getsize(f)
        except Exception:
            pass
    return len(files), total


def clear_cache() -> int:
    import glob
    removed = 0
    for patt in (os.path.join(_cache_dir(), "*.mp4"),
                 os.path.join(_cache_dir(), f"*{SIDECAR_EXT}")):
        for f in glob.glob(patt):
            try:
                os.remove(f)
                removed += 1
            except Exception:
                pass
    return removed


_DELETE_TASKS = set()
_VIDEO_TASKS = {}
_VIDEO_TASKS_LOCK = asyncio.Lock()


def _schedule_file_delete(path: str, delay: float = FILE_TTL_SECS):
    """Delete `path` after a short delay via a fire-and-forget bg task."""
    async def _del(p):
        try:
            await asyncio.sleep(delay)
            try:
                os.remove(p)
            except OSError:
                pass
        finally:
            _DELETE_TASKS.discard(_del_task)
    try:
        _del_task = asyncio.ensure_future(_del(path))
        _DELETE_TASKS.add(_del_task)
    except RuntimeError:
        pass  # no running loop (tests, import time) -> lazy cleanup covers it


def _cleanup_expired_cache():
    """Remove on-disk .mp4 files whose file-id is already captured and whose
    short TTL elapsed — the sidecar is enough to keep sending instantly."""
    try:
        import glob
        now = time.time()
        for f in glob.glob(os.path.join(_cache_dir(), "*.mp4")):
            sc = os.path.splitext(os.path.basename(f))[0]
            try:
                stale = (now - os.path.getmtime(f)) > FILE_TTL_SECS
            except OSError:
                continue
            if stale and os.path.exists(_sidecar_path(sc)):
                try:
                    os.remove(f)
                except OSError:
                    pass
    except Exception:
        pass


def _prune_cache():
    try:
        import glob
        files = [(f, os.path.getmtime(f), os.path.getsize(f))
                 for f in glob.glob(os.path.join(_cache_dir(), "*.mp4"))]
        files.sort(key=lambda x: x[1])  # oldest first
        over = len(files) - CACHE_MAX_FILES
        total = sum(x[2] for x in files)
        for f, _, _ in files:
            if over > 0 or total > CACHE_MAX_BYTES:
                try:
                    os.remove(f)
                    total -= os.path.getsize(f) if os.path.exists(f) else 0
                    over -= 1
                except Exception:
                    pass
            else:
                break
    except Exception:
        pass


# ---------------------------------------------------------------------- #
# pipeline: resolve (yt-dlp) -> download -> upload -> cleanup
# ---------------------------------------------------------------------- #
def _resolve_sync(url: str) -> str:
    """Blocking yt-dlp URL extraction (run in a thread; never blocks the loop)."""
    import yt_dlp
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 12,
        "extractor_retries": 0,
        "format": "best[ext=mp4]/best",
        "http_headers": {"User-Agent": UA},
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        return ""
    direct = info.get("url") or ""
    if not direct:
        downloads = info.get("requested_downloads") or []
        if downloads:
            direct = downloads[0].get("url") or ""
    return str(direct).strip()


async def _resolve_video_url(ig_url: str):
    """Returns (direct_url, reason). reason == DEP_MISSING when yt-dlp is absent."""
    if not ytdlp_available():
        logger.warning("insta: yt-dlp not installed — `pip install yt-dlp` on the host")
        return None, DEP_MISSING
    try:
        url = await asyncio.to_thread(_resolve_sync, ig_url)
        return (url, None) if url else (None, None)
    except Exception as e:
        logger.warning("insta resolve fail %s: %s", ig_url, e)
        return None, None


async def _download_video(inst, url: str, shortcode: str):
    import httpx
    target = cache_path_for(shortcode)          # final cached file
    tmp = target + f".part{os.getpid()}.{int(time.time() * 1000)}"
    headers = {"User-Agent": UA, "Referer": "https://www.instagram.com/"}
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=True,
                                     headers=headers, http2=True) as c:
            async with c.stream("GET", url) as r:
                r.raise_for_status()
                total = 0
                with open(tmp, "wb") as fh:
                    async for chunk in r.aiter_bytes(chunk_size=262144):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_DOWNLOAD_BYTES:
                            raise ValueError("file too big")
                        fh.write(chunk)
        os.replace(tmp, target)                 # atomic: other chats never see a half file
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass
        raise
    try:
        _prune_cache()
        _cleanup_expired_cache()
    except Exception:
        pass
    return target


async def _get_video(inst, ig_url: str, shortcode: str):
    """Resolve/download one shortcode once for concurrent chats."""
    cached = cache_path_for(shortcode)
    if os.path.exists(cached):
        return cached, None
    async with _VIDEO_TASKS_LOCK:
        task = _VIDEO_TASKS.get(shortcode)
        if task is None or task.done():
            async def _fetch():
                url, reason = await _resolve_video_url(ig_url)
                if not url:
                    return None, reason
                return await _download_video(inst, url, shortcode), None
            task = asyncio.create_task(_fetch())
            _VIDEO_TASKS[shortcode] = task
    try:
        return await asyncio.shield(task)
    finally:
        async with _VIDEO_TASKS_LOCK:
            if _VIDEO_TASKS.get(shortcode) is task and task.done():
                _VIDEO_TASKS.pop(shortcode, None)


async def _send_by_file_id(inst, chat_id: int, shortcode: str, caption=None):
    """Instant re-send via the previously-captured file-id — no disk, no
    re-download (Telegram already holds the bytes; we only keep the reference)."""
    got = _file_ref_load(shortcode)
    if not got:
        return False
    d, fr = got
    try:
        await inst.client.send_file(
            chat_id,
            _tl.InputDocument(id=int(d["id"]),
                              access_hash=int(d.get("ah", 0) or 0),
                              file_reference=fr),
            caption=caption or None)
        return True
    except Exception as e:
        logger.debug("insta file-id resend fail shortcode=%s: %s", shortcode, e)
        try:
            os.remove(_sidecar_path(shortcode))
        except OSError:
            pass
        return False


async def _send_video(inst, chat_id: int, path, caption=None):
    try:
        return await inst.client.send_file(chat_id, path, caption=caption or None)
    except FloodWaitError as e:
        await sleep_handle_flood(e, logger, "insta:send")
        return await inst.client.send_file(chat_id, path, caption=caption or None)


def _capture_and_clean(shortcode: str, sent):
    """Store the just-sent media's file-id, then schedule the raw file delete."""
    if _file_ref_save(shortcode, getattr(sent, "media", None)):
        _schedule_file_delete(cache_path_for(shortcode))
        _cleanup_expired_cache()


async def _auto_convert(inst, event, ig_url: str, shortcode: str):
    caption = extract_caption(getattr(event, "text", "") or "",
                              bool(getattr(event, "is_private", False)))
    # 1) the owner's link message is deleted immediately.
    try:
        await event.delete()
    except Exception:
        pass
    chat_id = event.chat_id
    try:
        # 2) file-id already captured -> instant send, zero disk.
        if await _send_by_file_id(inst, chat_id, shortcode, caption):
            return
        cached = cache_path_for(shortcode)
        if os.path.exists(cached):
            # 3) still inside the short fallback window -> upload from disk.
            sent = await _send_video(inst, chat_id, cached, caption)
            if sent is not None:
                _capture_and_clean(shortcode, sent)
            return
        # 4) fresh fetch: resolve + download + upload + capture file-id.
        result, reason = await _get_video(inst, ig_url, shortcode)
        if not result:
            if reason == DEP_MISSING:
                try:
                    await inst.client.send_message(
                        chat_id,
                        "❌ yt-dlp missing — host par `pip install yt-dlp` karo.",
                        parse_mode="Markdown")
                except Exception:
                    pass
            return
        path = result
        sent = await _send_video(inst, chat_id, path, caption)
        if sent is not None:
            _capture_and_clean(shortcode, sent)
    except Exception as e:
        # brief feedback so the owner knows the link needs re-sharing.
        logger.warning("insta convert failed shortcode=%s chat=%s: %s",
                       shortcode, chat_id, e)
        try:
            await inst.client.send_message(
                chat_id, "⚠️ Reel fetch fail — public reel hai? Baad me try karo.")
        except Exception:
            pass


# ---------------------------------------------------------------------- #
# command + registration
# ---------------------------------------------------------------------- #
async def cmd_instalink(inst, event):
    toks = (getattr(event, "text", "") or "").strip().split(maxsplit=1)
    arg = toks[1].strip().lower() if len(toks) > 1 else ""
    state = inst.state
    dep = "✅" if ytdlp_available() else "❌ (pip install yt-dlp)"
    if arg == "clear":
        n = clear_cache()
        await event.respond(f"🧹 IG cache cleared: `{n}` files.", parse_mode="Markdown")
        return
    if not arg or arg in ("status", "on", "off"):
        cur = "ON" if state.insta_auto else "OFF"
        lim = "unlimited for premium accounts" if is_premium(getattr(inst, "db", None), inst.owner_id) \
            else f"{int(COOLDOWN_SECS)}s/chat"
        n, size = cache_size_info()
        await event.respond(
            f"🎬 **Insta Auto-Convert**: `{cur}` · yt-dlp {dep}\n\n"
            "• DM me IG link bhejo → instantly video convert.\n"
            "• Groups me `link -c caption` dalo → convert hoga (caption optional).\n"
            "• DM me link ke baad likha text video ka caption ban jata hai.\n"
            "• Sirf aapke apne links handle hote hain.\n\n"
            f"• Rate limit: `{lim}`\n"
            f"• Cache: `{n}` files / `{size // 1024 // 1024} MB` — repeat reels = "
            "instant, file-id se (file khud delete ho jati hai).\n\n"
            "`!instalink on` / `!instalink off` / `!instalink clear`",
            parse_mode="Markdown")
        return
    await event.respond("Usage: `!instalink on|off|status|clear`",
                        parse_mode="Markdown")


async def register(inst):
    client = inst.client

    # --- toggle command ---
    async def _cmd(event):
        if not is_owner_event(event, inst.owner_id):
            return
        await run_owner_cmd(inst, event, cmd_instalink)

    @client.on(events.NewMessage(outgoing=True, pattern=pat("instalink")))
    async def _w(event):
        await _cmd(event)

    # --- silent auto-convert watcher (outgoing messages only) ---
    @client.on(events.NewMessage())
    async def _watcher(event):
        try:
            if not getattr(event, "out", False):
                return
            state = getattr(inst, "state", None)
            shortcode = should_convert(event, state) if state else None
            if not shortcode:
                return
            premium = is_premium(getattr(inst, "db", None), inst.owner_id) \
                if getattr(inst, "db", None) else False
            if not premium:
                if not cooldown_ok(inst, event.chat_id):
                    return
                if not getattr(inst, "_insta_last", None):
                    inst._insta_last = {}
                inst._insta_last[event.chat_id] = time.monotonic()
            text = getattr(event, "text", "") or ""
            kind = extract_kind(text)
            if kind is None:
                return
            await _auto_convert(inst, event, as_ig_url(kind, shortcode), shortcode)
        except Exception:
            logger.exception("insta watcher error user=%s", inst.owner_id)