"""Song play for the account userbot (!find / !play, or bare in DMs).

  find <song name>  -> best match sidha bhejo (koi list/selection nahi).
  play <song name>  -> same — best match download hoke audio aata hai.

First request for a song downloads it (inherently network-bound). After that
the Telegram file-id is cached, so every later request for the SAME song goes
out instantly — same trick as the insta module (zero re-download).

Backend is yt-dlp (already a requirement for !instalink). ffmpeg is used for
mp3 conversion when present; without it the original audio file is sent
directly and Telegram still plays it as music. YouTube blocked? Search falls
back to SoundCloud automatically.

Caption: Premium users get NO caption; everyone else gets the free watermark
"By Team-SupremeOS..! @SupremeOSbot".

YouTube bot-check fix (2026):
  * yt-dlp ko latest rakho:            pip install -U yt-dlp
  * player clients ab rotate hain:     tv / web_safari pehle try hote hain
    (android ab kai networks pe PO-token maangta hai). Bina code badle order
    change karne ke liye env:          YT_PLAYER_CLIENTS=tv,web_safari
  * datacenter/VPS IP pe cookies:      browser se YouTube cookies.txt export
    karke env set karo:                YT_COOKIES_FILE=/path/cookies.txt
"""
import asyncio
import base64
import json
import logging
import os
import re
import tempfile
import time
from collections import OrderedDict

from telethon import events
from telethon.tl.types import DocumentAttributeAudio, InputDocument

try:
    from config import config, BASE_DIR as _CONFIG_BASE_DIR
except Exception:  # pragma: no cover - import-time guard only
    config = None
    _CONFIG_BASE_DIR = None

from modules.helpers import is_owner_event, pat_args, run_owner_cmd
from tiers import is_premium

logger = logging.getLogger("supreme.songs")

CACHE_DIR_NAME = "song_cache"
CACHE_MAX_FILES = 100
FILE_TTL_SECS = 900          # .mp3/.m4a kept briefly as download fallback
SIDECAR_EXT = ".json"        # tiny file-id reference (kept; audio deleted)
FIND_LIMIT = 5
FREE_CAPTION = "By Team-SupremeOS..! @SupremeOSbot"
SEARCH_CACHE_TTL_SECS = 300
SEARCH_CACHE_MAX = 128

# Hardcoded speed settings (owner ke instruction se — no .env fiddling):
_SONG_QUALITY = "96"         # .m4a @96kbps: 4-min song ~2.9MB, fast upload
MAX_SONG_SECS = 8 * 60       # 8+ min ki audio cut karke 8 min ki hi bheji
_MAX_SONG_SECS_LABEL = "8 min"

# Upload: parts PARALLEL bheje jate hain (client([req, req, ...]) = batch),
# to har part ka RTT-stall nahi hota. 512KB is the safe MaxFilePartSize.
UPLOAD_PART_SIZE_KB = 512
UPLOAD_PARALLEL_PARTS = 10

_SEARCH_CACHE = OrderedDict()
_SEARCH_CACHE_LOCK = asyncio.Lock()
_SEARCH_TASKS = {}
_SEARCH_TASKS_LOCK = asyncio.Lock()
_DOWNLOAD_TASKS = {}
_DOWNLOAD_TASKS_LOCK = asyncio.Lock()
_CLEANUP_TASKS = set()


# ---------------------------------------------------------------------- #
# pure helpers (unit tested)
# ---------------------------------------------------------------------- #
def norm_query(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def fmt_duration(secs) -> str:
    try:
        s = int(secs or 0)
    except (TypeError, ValueError):
        return "?:??"
    if s <= 0:
        return "?:??"
    return f"{s // 60}:{s % 60:02d}"


def _cache_root():
    if _CONFIG_BASE_DIR is not None:
        d = os.path.join(str(_CONFIG_BASE_DIR), CACHE_DIR_NAME)
    else:
        d = os.path.join(os.getcwd(), CACHE_DIR_NAME)
    os.makedirs(d, exist_ok=True)
    return d


def _safe_key(q: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", norm_query(q)).strip("_")[:80] or "song"


def _audio_path(q: str) -> str:
    return os.path.join(_cache_root(), f"{_safe_key(q)}.audio")


def _sidecar_path(q: str) -> str:
    return os.path.join(_cache_root(), f"{_safe_key(q)}{SIDECAR_EXT}")


def _song_caption(inst) -> str:
    """Premium -> no watermark; trial/free -> SUPREME watermark."""
    try:
        if is_premium(getattr(inst, "db", None), inst.owner_id):
            return ""
    except Exception:
        pass
    return FREE_CAPTION


def _media_save(q: str, media, title: str, performer: str, duration):
    doc = (getattr(media, "document", None) or getattr(media, "audio", None)
           or getattr(media, "video", None))
    if not doc or not getattr(doc, "id", None):
        return False
    data = {
        "id": str(doc.id),
        "ah": str(getattr(doc, "access_hash", 0) or 0),
        "fr": base64.b64encode(getattr(doc, "file_reference", b"") or b"").decode(),
        "title": title or "",
        "performer": performer or "",
        "duration": int(duration or 0),
    }
    try:
        with open(_sidecar_path(q), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        _prune_cache()
        return True
    except Exception:
        return False


def _media_load(q: str):
    try:
        with open(_sidecar_path(q), encoding="utf-8") as fh:
            data = json.load(fh)
        doc_id = int(data.get("id") or 0)
        if not doc_id:
            return None
        ah = int(data.get("ah") or 0)
        fr = base64.b64decode(data.get("fr") or "")
        return {
            "input": InputDocument(id=doc_id, access_hash=ah, file_reference=fr),
            "title": data.get("title") or "",
            "performer": data.get("performer") or "",
            "duration": int(data.get("duration") or 0),
        }
    except Exception:
        return None


def _media_recall(query: str):
    """Exact cached replay → else FUZZY recall: pehle bheji gayi song ko reuse
    karo jab nayi query uski variant ho (extra words / order change), taaki
    'shape of you ed sheeren' wapas pura download na kare agar 'shape of you'
    already cache me hai. Returns (matched_query, media_dict) or None."""
    import re as _re
    q = norm_query(query)
    if not q:
        return None
    hit = _media_load(q)
    if hit:
        return q, hit
    qw = set(_re.split(r"[^a-z0-9]+", q))
    root = _cache_root()
    matches = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        names = []
    for fn in names:
        if not fn.endswith(SIDECAR_EXT):
            continue
        toks = [t for t in _re.split(r"[^a-z0-9]+", fn[:-len(SIDECAR_EXT)])
                if t]
        if not toks:
            continue
        # Same file: cached-query ke sab words nayi query me maujood
        # (extra words allowed). Title bhi check karo — dono me koi bhi.
        words = toks
        cq = _media_load(" ".join(toks))
        alt_words = words
        if not cq:
            continue
        title_toks = set(_re.split(r"[^a-z0-9]+",
                                   norm_query(cq.get("title") or "")))
        if title_toks:
            words = list(set(words) | title_toks)
        coverage = sum(1 for w in words if w in qw)
        if coverage and coverage >= max(1, len(words) - 1) and len(qw) <= len(words) + len(qw):
            matches.append((coverage, " ".join(toks), cq))
    if matches:
        # longest/most-covered cached query wins
        matches.sort(key=lambda m: (m[0], -len(m[1].split())), reverse=True)
        return matches[0][1], matches[0][2]
    return None


def _media_sig(title: str, performer: str, duration):
    """Global song fingerprint — same song across queries AND accounts."""
    return f"{norm_query(title or '')}|{norm_query(performer or '')}|{int(duration or 0)}"


_GLOBAL_FILE = "global_songs.json"


def _media_global_get(sig: str):
    """Shared cross-account document cache: Telegram documents are GLOBAL —
    kisi bhi session ne ek baar upload kiya to baaki sab reference se bhej
    sakte hain (no re-upload, ~instant). Returns InputDocument-ish dict."""
    try:
        with open(_global_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    d = (data or {}).get(sig)
    if not d:
        return None
    doc_id = int(d.get("id") or 0)
    if not doc_id:
        return None
    return {
        "input": InputDocument(id=doc_id,
                               access_hash=int(d.get("ah") or 0),
                               file_reference=base64.b64decode(d.get("fr") or "")),
        "title": d.get("title") or "",
        "performer": d.get("performer") or "",
        "duration": int(d.get("duration") or 0),
    }


def _media_global_set(sig: str, media, title: str, performer: str, duration):
    try:
        doc = (getattr(media, "document", None) or getattr(media, "audio", None)
               or getattr(media, "video", None))
        if not doc or not getattr(doc, "id", None):
            return
        data = {}
        try:
            with open(_global_path(), encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            data = {}
        data[sig] = {
            "id": str(doc.id),
            "ah": str(getattr(doc, "access_hash", 0) or 0),
            "fr": base64.b64encode(getattr(doc, "file_reference", b"") or b"").decode(),
            "title": title,
            "performer": performer,
            "duration": int(duration or 0),
        }
        with open(_global_path(), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
    except Exception:
        pass


def _global_path():
    return os.path.join(_cache_root(), _GLOBAL_FILE)


def _prune_cache():
    try:
        root = _cache_root()
        now = time.time()
        files = []
        for name in os.listdir(root):
            p = os.path.join(root, name)
            try:
                if not name.endswith(SIDECAR_EXT) and now - os.path.getmtime(p) > FILE_TTL_SECS:
                    os.remove(p)          # audio file past TTL -> drop (file-id sidecar stays)
                    continue
                files.append((os.path.getmtime(p), p))
            except OSError:
                continue
        files.sort(reverse=True)
        for _, p in files[CACHE_MAX_FILES:]:
            try:
                os.remove(p)
            except OSError:
                pass
    except Exception:
        pass


def _cleanup_audio(q: str):
    key = _safe_key(q)
    try:
        root = _cache_root()
        prefix = "song_" + key + "."
        for name in os.listdir(root):
            if name.startswith(prefix):
                try:
                    os.remove(os.path.join(root, name))
                except OSError:
                    pass
    except Exception:
        pass


def _schedule_audio_cleanup(q: str, delay: float = FILE_TTL_SECS):
    """Delay local-file cleanup so concurrent callers sharing one download
    cannot delete the file before every sender has uploaded it."""
    async def _delete():
        try:
            await asyncio.sleep(delay)
            _cleanup_audio(q)
        finally:
            _CLEANUP_TASKS.discard(task)
    try:
        task = asyncio.create_task(_delete())
        _CLEANUP_TASKS.add(task)
    except RuntimeError:
        _cleanup_audio(q)


# ---------------------------------------------------------------------- #
# yt-dlp search / download
# ---------------------------------------------------------------------- #
def ytdlp_available() -> bool:
    import importlib.util
    return importlib.util.find_spec("yt_dlp") is not None


def _player_clients():
    """YouTube player-client rotation, overridable via env without code edits.

    YouTube's bot-check treats every client differently and WHICH one passes
    rotates every few weeks. Default order follows what currently clears the
    datacenter check most reliably (tv / web_safari; android often needs a
    PO token now). Set YT_PLAYER_CLIENTS="mweb" (comma list) to override."""
    raw = os.environ.get("YT_PLAYER_CLIENTS") or os.environ.get(
        "YT_PLAYER_CLIENT") or ""
    c = [x.strip() for x in raw.split(",") if x.strip()]
    if c:
        return [c]          # one combined attempt with the user's list
    return [["visionos"], ["tv", "web_safari"], ["android"], ["mweb"]]


def _transcode_enabled() -> bool:
    """Default OFF: mp3 conversion wastes 5-15s per song. .m4a shippable as-is
    (Telegram music player plays it natively). SONG_TRANSCODE=1 = old mp3."""
    return (os.environ.get("SONG_TRANSCODE") or "").lower() in (
        "1", "true", "yes", "on")


def player_clients_active():
    """YouTube attempts are OFF by default. Flagged/datacenter IPs get zero
    playable YouTube formats regardless of cookies/POT/client, and every
    attempt costs seconds. JioSaavn->SoundCloud is the reliable path.
    Set YT_ENABLE=1 in .env ONLY on machines where YouTube actually works
    (residential IP)."""
    return (os.environ.get("YT_ENABLE") or "").lower() in ("1", "true",
                                                           "yes", "on")


def _yt_cookies_active():
    """True when a cookie source is configured (env or repo auto-find)."""
    cookie_file = os.environ.get("YT_COOKIES_FILE") or os.environ.get(
        "YTDLP_COOKIES")
    if not cookie_file or not os.path.isfile(cookie_file):
        auto = os.path.join(_CONFIG_BASE_DIR or os.getcwd(), "cookies.txt")
        if os.path.isfile(auto):
            cookie_file = auto
    if cookie_file and os.path.isfile(cookie_file):
        return True
    if os.environ.get("YT_COOKIES_FROM_BROWSER") or "":
        return True
    return False


def _ydl_base_opts(use_cookies: bool = True):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "socket_timeout": 10,
        "retries": 1,
        "fragment_retries": 1,
        "concurrent_fragment_downloads": 4,
    }
    # Optional exported cookies let yt-dlp pass YouTube's datacenter
    # challenge without hard-coding credentials in the repository.
    # visionos client cookies leta hi nahi (yt-dlp usse skip kar deta hai),
    # isliye use_cookies=False wale attempts me ye sab chhod diya jata hai.
    if use_cookies:
        cookie_file = os.environ.get("YT_COOKIES_FILE") or os.environ.get(
            "YTDLP_COOKIES")
        if not cookie_file or not os.path.isfile(cookie_file):
            # Resilience: .env galat/udd hone pe bhi repo-folder ki cookies.txt
            # khud utha lo — bas wahi koi naya baaz nahi chahiye.
            auto = os.path.join(_CONFIG_BASE_DIR or os.getcwd(), "cookies.txt")
            if os.path.isfile(auto):
                cookie_file = auto
                logger.info("songs: YT cookies auto-found at %s", auto)
        if cookie_file and os.path.isfile(cookie_file):
            opts["cookiefile"] = cookie_file
            logger.info("songs: YT cookies from %s", cookie_file)
        elif cookie_file:
            logger.warning("songs: YT_COOKIES_FILE '%s' not found on disk — "
                           "cookies NOT applied", cookie_file)
        # Even easier on desktop hosts: reuse the logged-in browser's YouTube
        # cookies automatically (chromium family via chrome/edge, or firefox).
        cfb = os.environ.get("YT_COOKIES_FROM_BROWSER") or ""
        if cfb:
            parts = [p.strip().lower() for p in cfb.split(",") if p.strip()]
            if parts:
                opts["cookiesfrombrowser"] = [(p,) for p in parts]
                logger.info("songs: YT cookies-from-browser %s", parts)
    # Background 2026+ k requirement: YouTube signature/n-challenge ko solve
    # karne ke liye yt-dlp ko JS runtime chahiye (sirf deno default hai,
    # node explicit banana padta hai). Jo bhi mila usse enable karo, warna
    # "Signature solving failed" -> formats missing -> page needs reloaded.
    try:
        import shutil
        runtimes = {}
        if shutil.which("deno"):
            runtimes["deno"] = {}
        if shutil.which("node"):
            runtimes["node"] = {}
        if runtimes:
            opts["js_runtimes"] = runtimes
            logger.info("songs: yt-dlp JS runtimes enabled: %s",
                        list(runtimes))
    except Exception:
        pass
    try:
        from ffmpeg import ffmpeg_available, ffmpeg_executable
        if ffmpeg_available():
            exe = ffmpeg_executable() or None
            if exe:
                opts["ffmpeg_location"] = exe
    except Exception:
        pass
    return opts


def search_metadata(query: str, limit: int = FIND_LIMIT,
                    prefix: str = "ytsearch"):
    """Blocking yt-dlp metadata search (run via asyncio.to_thread).
    `prefix` is the search-engine id: ytsearch (YouTube) / scsearch
    (SoundCloud). Returns a list of entries.
    Cookies only matter for YouTube — don't attach them to SC requests."""
    import yt_dlp
    opts = _ydl_base_opts(use_cookies=(prefix == "ytsearch"))
    opts["skip_download"] = True
    opts["extract_flat"] = True
    out = []
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"{prefix}{limit}:{query}", download=False)
        for e in (info or {}).get("entries") or []:
            if not e:
                continue
            out.append({
                "url": (e.get("url") or e.get("webpage_url") or ""),
                "title": e.get("title") or e.get("id") or "?",
                "uploader": e.get("channel") or e.get("uploader") or "",
                "duration": e.get("duration") or 0,
            })
    return out


def search_auto(query: str, limit: int = FIND_LIMIT):
    """Search with engine fallback: YouTube first (fast + best coverage) when
    enabled (YT_ENABLE=1), otherwise straight to SoundCloud — the default for
    flagged host IPs where YT playback never works but search does."""
    order = (("ytsearch", "YouTube"), ("scsearch", "SoundCloud"))
    if not player_clients_active():
        order = (("scsearch", "SoundCloud"), ("ytsearch", "YouTube"))
    for prefix, label in order:
        try:
            entries = search_metadata(query, limit, prefix)
            if entries:
                return entries, label
        except Exception:
            continue
    return [], "none"


async def _search_auto_cached(query: str, limit: int = FIND_LIMIT):
    """Avoid repeating the same slow extractor search for a short period."""
    key = (norm_query(query), int(limit))
    now = time.monotonic()
    async with _SEARCH_CACHE_LOCK:
        cached = _SEARCH_CACHE.get(key)
        if cached and now - cached[0] < SEARCH_CACHE_TTL_SECS:
            _SEARCH_CACHE.move_to_end(key)
            return cached[1]
        if cached:
            _SEARCH_CACHE.pop(key, None)
    async with _SEARCH_TASKS_LOCK:
        task = _SEARCH_TASKS.get(key)
        if task is None or task.done():
            task = asyncio.create_task(asyncio.to_thread(search_auto, query, limit))
            _SEARCH_TASKS[key] = task
    try:
        result = await asyncio.shield(task)
    finally:
        async with _SEARCH_TASKS_LOCK:
            if _SEARCH_TASKS.get(key) is task and task.done():
                _SEARCH_TASKS.pop(key, None)
    async with _SEARCH_CACHE_LOCK:
        _SEARCH_CACHE[key] = (time.monotonic(), result)
        _SEARCH_CACHE.move_to_end(key)
        while len(_SEARCH_CACHE) > SEARCH_CACHE_MAX:
            _SEARCH_CACHE.popitem(last=False)
    return result


def download_audio(url: str, query: str, client=None,
                   formats=("bestaudio/best", "bestaudio*", "best",
                            "worstaudio/worst", "worst", None),
                   use_cookies: bool = True):
    """Blocking yt-dlp best-audio download (run via asyncio.to_thread).
    Returns (file_path, info_dict). Converts to mp3 when ffmpeg is present,
    otherwise keeps the original audio container. Tries each format in
    `formats` in order (None in the list = yt-dlp's default full selection);
    raises the last error when all fail.
    `client` (list or str) -> youtube player_client extractor-arg, e.g.
    ["tv", "web_safari"] to dodge YouTube's "not a bot" datacenter check."""
    import yt_dlp
    key = _safe_key(query)
    tmpdir = os.path.dirname(_audio_path(query)) or tempfile.gettempdir()
    outtmpl = os.path.join(tmpdir, "song_" + key + ".%(ext)s")
    base = _ydl_base_opts(use_cookies=use_cookies)
    base["outtmpl"] = outtmpl
    base["default_search"] = "ytsearch1"
    if client:
        cli = [client] if isinstance(client, str) else list(client)
        base.setdefault("extractor_args", {})
        base["extractor_args"].setdefault("youtube", {})
        base["extractor_args"]["youtube"]["player_client"] = cli
    try:
        from ffmpeg import ffmpeg_available
        if ffmpeg_available() and _transcode_enabled():
            base["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]
            base["prefer_ffmpeg"] = True
    except Exception:
        pass
    last_err = None
    info = {}
    candidates = list(formats) if formats else [None]
    if not candidates:
        candidates = [None]
    for fmt in candidates:
        _cleanup_audio(key)   # stale/partial files hatao — cancelled SC retries se bachi aadhi file yahan na aaye
        try:
            info = {}
            opts = dict(base)
            if fmt:
                opts["format"] = fmt
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True) or {}
            path = _find_output(tmpdir, key)
            if path:
                return path, (info or {})
        except Exception as e:  # try next format
            logger.debug("song download (%s) failed: %s", fmt, e)
            last_err = e
    if last_err is not None:
        raise last_err
    return "", (info or {})


def _find_output(tmpdir: str, key: str) -> str:
    """Locate the finished file (mp3 after ffmpeg post-processing, or the raw
    .m4a/.webm/.opus otherwise) by scanning the temp dir for song_<key>.*"""
    prefix = "song_" + key + "."
    found = [os.path.join(tmpdir, n) for n in os.listdir(tmpdir)
             if n.startswith(prefix) and os.path.isfile(os.path.join(tmpdir, n))]
    if not found:
        return ""
    for p in found:
        if p.lower().endswith(".mp3"):
            return p
    for p in found:
        if p.lower().endswith((".m4a", ".webm", ".opus", ".ogg", ".aac", ".mp4a")):
            return p
    return found[0]


# ---------------------------------------------------------------------- #
# JioSaavn direct provider (official API -> 320kbps CDN mp4/mp3).
# No YouTube bot-check, no auth — the fast + reliable path for Indian songs.
# ---------------------------------------------------------------------- #
JS_API = "https://www.jiosaavn.com/api.php"
JS_UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.jiosaavn.com/"}
DES_KEY = b"38346591"


def _pydes_import():
    """Get the pyDes module. First tries the vendored modules/_pydes.py via an
    absolute-path spec load (works no matter how sys.path is set up on the
    host), then a plain import as fallback."""
    import importlib.util
    import os as _os
    here = _os.path.dirname(_os.path.abspath(__file__))
    candidate = _os.path.join(here, "_pydes.py")
    try:
        if _os.path.isfile(candidate):
            spec = importlib.util.spec_from_file_location(
                "_pydes_loc", candidate)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    except Exception:
        pass
    for name in ("_pydes", "pyDes"):
        try:
            return __import__(name)
        except Exception:
            continue
    return None


def jiosaavn_available() -> bool:
    return _pydes_import() is not None


def _js_call(params: dict, timeout: int = 20):
    import json as _json
    import urllib.parse
    import urllib.request
    url = JS_API + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=JS_UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return _json.loads(r.read().decode("utf-8", "ignore"))


def js_search(query: str, limit: int = 3) -> list:
    """Best-match JioSaavn results (pure helpers, run via to_thread).
    Skips DRM-locked tracks; returns [{title, uploader, duration, pid, high}]"""
    try:
        data = _js_call({"__call": "search.getResults", "q": query,
                         "_format": "json", "_marker": "0", "ctx": "web6dot0"})
    except Exception:
        return []
    out = []
    for r in (data or {}).get("results") or []:
        try:
            dur = int(r.get("duration") or 0)
        except (TypeError, ValueError):
            dur = 0
        out.append({
            "title": r.get("song") or r.get("title") or "?",
            "uploader": r.get("singers") or r.get("primary_artists") or "",
            "duration": dur,
            "pid": r.get("id") or "",
            "high": str(r.get("320kbps") or "").lower() == "true",
        })
        if len(out) >= (limit or 1):
            break
    return out


def _dl_ranges(url: str, dest: str, n: int = 4, timeout: int = 45) -> bool:
    """Parallel byte-range download (CDN throttle bypass). n workers — 4 is
    enough on small VPS cores; 6+ triggers CPU spikes (ping-timeout feel)."""
    import concurrent.futures
    import urllib.request
    head = urllib.request.Request(url, method="HEAD", headers=JS_UA)
    try:
        with urllib.request.urlopen(head, timeout=15) as r:
            total = int(r.headers.get("Content-Length") or 0)
            accept = str(r.headers.get("Accept-Ranges") or "").lower()
    except Exception:
        return False
    if total <= 0 or "bytes" not in accept:
        return False
    size = max(1 << 20, total // n)          # >=1MB per range
    ranges = []
    off = 0
    while off < total:
        end = min(off + size - 1, total - 1)
        ranges.append((off, end, off))
        off = end + 1

    def _fetch(i, start, end):
        h = dict(JS_UA, Range=f"bytes={start}-{end}")
        with urllib.request.urlopen(
                urllib.request.Request(url, headers=h), timeout=timeout) as r:
            return i, start, r.read()

    out = [None] * len(ranges)
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(ranges)) as ex:
        for f in concurrent.futures.as_completed(
                [ex.submit(_fetch, i, s, e) for i, (s, e, _) in enumerate(ranges)]):
            i, start, data = f.result()
            out[i] = (start, data)
    if any(x is None for x in out):
        return False
    with open(dest, "wb") as fh:
        for start, data in sorted(out, key=lambda x: x[0]):
            fh.write(data)
    return os.path.getsize(dest) >= total


def js_download(pid: str, query: str):
    """Fetch + decrypt + download the JioSaavn track (BLOCKING, to_thread).
    Returns (file_path, info). Converts mp4 -> mp3 when ffmpeg is present."""
    import urllib.request
    pydes = _pydes_import()
    if pydes is None:
        raise RuntimeError("JioSaavn: pyDes/_pydes missing")
    PAD_PKCS5, ECB, des = (pydes.PAD_PKCS5, pydes.ECB, pydes.des)
    key = _safe_key(query)
    tmpdir = os.path.dirname(_audio_path(query)) or tempfile.gettempdir()

    data = _js_call({"__call": "song.getDetails", "pids": pid,
                     "_format": "json", "_marker": "0", "ctx": "web6dot0"})
    songs = (data or {}).get("songs") or []
    if not songs:
        raise RuntimeError("JioSaavn: details khaali")
    s = songs[0]
    eu = s.get("encrypted_media_url") or ""
    if not eu:
        raise RuntimeError("JioSaavn: encrypted_media_url nahi mila")
    plain = PAD_PKCS5
    url = des(DES_KEY, ECB, padmode=plain).decrypt(base64.b64decode(eu)) \
        .decode("utf-8", "ignore")
    m = re.search(r"(.*)_(\d+)(\.(?:mp4|m4a))", url)
    if not m:
        raise RuntimeError("JioSaavn: malformed media url")
    base_url, cur_q, ext = m.group(1), m.group(2), m.group(3)
    # Hardcoded quality (default speed mode). Source already AAC — .m4a direct.
    q = _SONG_QUALITY
    try_q = q
    info = {}
    try:
        dur = int(s.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0
    info = {"title": s.get("song") or query,
            "uploader": s.get("singers") or s.get("primary_artists") or "",
            "duration": dur}

    src = os.path.join(tmpdir, f"song_{key}.js{ext}")
    last_err = None
    for qs in (try_q, cur_q):
        candidate = f"{base_url}_{qs}{ext}"
        try:
            if _dl_ranges(candidate, src):
                last_err = None
                break
            with urllib.request.urlopen(
                    urllib.request.Request(candidate, headers=JS_UA),
                    timeout=60) as r, open(src, "wb") as fh:
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    fh.write(chunk)
            last_err = None
            break
        except Exception as e:
            last_err = e
            try:
                os.remove(src)
            except OSError:
                pass
    if last_err is not None:
        raise last_err

    # FAST path (default): .m4a bhejo bina ffmpeg re-encode — Telegram music
    # player wahi play karta hai. SONG_TRANSCODE=1 par purana mp3 conversion.
    if not _transcode_enabled():
        if src.lower().endswith((".js.mp4", ".js.m4a", ".js.mov")):
            fast = os.path.join(tmpdir, f"song_{key}.m4a")
            try:
                os.replace(src, fast)
                src = fast
            except OSError:
                pass
        return src, info
    try:
        from ffmpeg import ffmpeg_executable
        ff = ffmpeg_executable()
        out = os.path.join(tmpdir, f"song_{key}.mp3")
        sub = __import__("subprocess").run(
            [ff, "-y", "-loglevel", "error", "-i", src, "-vn",
             "-b:a", f"{q}k", "-ar", "44100", out], timeout=240)
        if sub.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0:
            try:
                os.remove(src)
            except OSError:
                pass
            return out, info
    except Exception:
        pass
    return src, info


# ---------------------------------------------------------------------- #
# commands
# ---------------------------------------------------------------------- #
def _trim_audio(src: str, secs: int):
    """Fast no-re-encode trim to `secs` (ffmpeg -c copy, kab laut ke sath).
    Returns trimmed path or None (reject then)."""
    try:
        from ffmpeg import ffmpeg_executable
        ff = ffmpeg_executable()
        if not ff:
            return None
        root, ext = os.path.splitext(src)
        out = root + ".cut" + (ext or ".m4a")
        sub = __import__("subprocess").run(
            [ff, "-y", "-loglevel", "error", "-i", src, "-t", str(secs),
             "-c", "copy", "-map", "0:a:0", out], timeout=180)
        if sub.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0:
            return out
        try:
            os.remove(out)
        except OSError:
            pass
    except Exception:
        pass
    return None


async def _usage(event) -> None:
    await event.respond(
        "🎵 **SONGS**\n\n"
        "`find <song>` — best match sidha aata hai\n"
        "`play <song>` — same (ya `!find`/`!play` prefix ke saath)\n\n"
        "Koi list/select nahi — likhte hi audio.",
        parse_mode="Markdown")


async def cmd_find(inst, event):
    # find == play: direct best-match send, no selection step.
    await cmd_play(inst, event)


async def _fetch_audio(inst, event, query: str, key: str, url: str,
                       source: str, status: "_Status" = None):
    """Speed-first fallbacks:
      1. YouTube battery — SIRF YT_ENABLE=1 par (residential IP hosts).
      2. JioSaavn — direct HTTP search + CDN range-download = fastest path
         (no yt-dlp spawn at all). SC search BAAD me warm hota hai.
      3. SoundCloud (yt-dlp) — background me warm, JS miss pe hi awaited.
    Returns (path, info, label) or raises RuntimeError with details."""
    last = ""

    async def _js_path():
        if not jiosaavn_available():
            return None
        t0 = time.monotonic()
        try:
            cand = await asyncio.to_thread(js_search, query, 3)
        except Exception as e:
            logger.info("song JS search failed after %.1fs: %s",
                        time.monotonic() - t0, e)
            return None
        logger.info("song JS search %.1fs (%d results)", time.monotonic() - t0,
                    len(cand or []))
        for c in cand or []:
            pid = (c or {}).get("pid")
            if not pid:
                continue
            try:
                dur = int((c or {}).get("duration") or 0)
            except (TypeError, ValueError):
                dur = 0
            if MAX_SONG_SECS and dur > MAX_SONG_SECS:
                logger.info("song skip JS %s (%.1f min > %s limit)",
                            pid or "?", dur / 60, _MAX_SONG_SECS_LABEL)
                continue
            t1 = time.monotonic()
            try:
                p, i = await asyncio.to_thread(js_download, pid, query)
                logger.info("song JS download %.1fs -> %s %.2fMB",
                            time.monotonic() - t1,
                            os.path.basename(p),
                            os.path.getsize(p) / 1048576 if (p and
                            os.path.exists(p)) else -1)
                if p and os.path.exists(p):
                    return p, i, "JioSaavn"
            except Exception as e:
                logger.info("song JS pid %s failed after %.1fs: %s",
                            pid, time.monotonic() - t1, e)
        return None

    async def _sc_path():
        t0 = time.monotonic()
        try:
            entries = await asyncio.to_thread(search_metadata, query, 2,
                                              "scsearch")
        except Exception as e:
            logger.info("song SC search failed after %.1fs: %s",
                        time.monotonic() - t0, e)
            return None
        logger.info("song SC search %.1fs (%d results)", time.monotonic() - t0,
                    len(entries or []))
        for e in entries or []:
            u = (e or {}).get("url") or ""
            if not u:
                continue
            try:
                dur = int((e or {}).get("duration") or 0)
            except (TypeError, ValueError):
                dur = 0
            if MAX_SONG_SECS and dur > MAX_SONG_SECS:
                logger.info("song skip SC %s (%.1f min > %s limit)",
                            u[:60], dur / 60, _MAX_SONG_SECS_LABEL)
                continue
            t1 = time.monotonic()
            try:
                p, i = await asyncio.to_thread(download_audio, u, key)
                logger.info("song SC download %.1fs -> %s", time.monotonic() - t1,
                            os.path.basename(p) if (p and os.path.exists(p)) else "?")
                if p and os.path.exists(p):
                    return p, i, "SoundCloud"
            except Exception as ex:
                logger.info("song SC dl failed after %.1fs: %s",
                            time.monotonic() - t1, ex)
        return None

    # 1) YouTube battery — sirf jab explicitly enabled (YT_ENABLE=1).
    if player_clients_active():
        urls = []
        had_entries = False
        if url:
            urls = [e.strip() for e in url.split("||") if e.strip()] or [url]
        else:
            try:
                entries, search_src = await _search_auto_cached(query, 3)
            except Exception as e:
                entries, search_src = [], "none"
                last = f"search: {type(e).__name__}: {str(e)[:100]}"
            if entries:
                had_entries = True
                urls = [e.get("url") or "" for e in entries if e.get("url")]
                if not source or source in ("none", "YouTube", ""):
                    source = search_src or "YouTube"
        if had_entries:
            yt_clients = _player_clients()
            for u in urls:
                if not u:
                    continue
                # visionos client cookies nahi leta, aur home-IP m3u8 path bina
                # cookies ke chalta hai — pehle wo pre-flight try karo.
                if (yt_clients and yt_clients[0] == ["visionos"] and
                        _yt_cookies_active()):
                    try:
                        path, info = await asyncio.to_thread(
                            lambda u=u, q=key: download_audio(
                                u, q, client=["visionos"], use_cookies=False))
                        if path:
                            return path, info, "YouTube (visionos)"
                    except Exception as e:
                        last = f"YouTube (visionos, no-cookie): {str(e)[:120]}"
                        logger.debug("song visionos no-cookie failed: %s", e)
                for clients in yt_clients + [None]:
                    if clients:
                        label = "YouTube (" + "+".join(clients) + ")"
                    else:
                        label = source or "YouTube (default)"
                    try:
                        path, info = await asyncio.to_thread(
                            lambda u=u, q=key, c=clients: download_audio(
                                u, q, client=c))
                        if path:
                            return path, info, label
                    except Exception as e:
                        msg = str(e)
                        last = f"{label}: {msg[:120]}"
                        logger.debug("song attempt %s failed: %s", label, e)
                        # Bot-check/format-wall errors same story har client ke
                        # liye hoti hain (IP-level block) — agla result try.
                        if any(t in msg for t in (
                                "Sign in to confirm you're not a bot",
                                "Requested format is not available",
                                "The page needs to be reloaded",
                                "Only images are available")):
                            logger.debug("song URL %s bricked: %r",
                                         u, msg[:80])
                            break

    # 2) FAST PATH — JioSaavn direct (yt-dlp spawn nahi hota, ek hi CDN hit).
    #    SC ko PARALLEL me warm NAHI karte: chhoti VPS par JS + SC dono sat
    #    karne se CPU/bandwidth saturated — Telegram keepalives late → ping
    #    spike + sab kuch slow lagta. SC sirf JS miss pe chalta hai (sequential).
    try:
        js = await _js_path()
    except Exception:
        js = None
    if js:
        return js
    try:
        sc = await _sc_path()
    except Exception:
        sc = None
    if sc:
        return sc

    raise RuntimeError(last or "search: kuch nahi mila (spelling check karo)")


async def _fetch_audio_shared(inst, event, query: str, key: str, url: str,
                              source: str, status: "_Status" = None):
    """Share one in-flight download between identical concurrent requests."""
    async with _DOWNLOAD_TASKS_LOCK:
        task = _DOWNLOAD_TASKS.get(key)
        if task is None or task.done():
            task = asyncio.create_task(
                _fetch_audio(inst, event, query, key, url, source, status))
            _DOWNLOAD_TASKS[key] = task
    try:
        return await task
    finally:
        async with _DOWNLOAD_TASKS_LOCK:
            if _DOWNLOAD_TASKS.get(key) is task and task.done():
                _DOWNLOAD_TASKS.pop(key, None)


class _Status:
    """ONE status message, edited in place on every update — never a new
    message per percentage (user's requirement). Falls back to a fresh send
    only if the status message itself got deleted."""

    def __init__(self, event):
        self._event = event
        self._msg = None

    async def show(self, text):
        if self._msg is not None:
            try:
                await self._msg.edit(text, parse_mode="Markdown")
                return
            except Exception:
                self._msg = None
        try:
            self._msg = await self._event.respond(text, parse_mode="Markdown")
        except Exception:
            self._msg = None

    async def clear(self):
        if self._msg is not None:
            try:
                await self._msg.delete()
            except Exception:
                pass
            self._msg = None


async def cmd_play(inst, event):
    toks = (getattr(event, "text", "") or "").strip().split(maxsplit=1)
    query = toks[1].strip() if len(toks) > 1 else ""
    if not query:
        await _usage(event)
        return
    if re.fullmatch(r"\d{1,2}", query):
        await event.respond(
            "✅ Ab list/select nahi hai — direct best match aata hai.\n"
            "Bass `find <song>` ya `play <song>` type karo.",
            parse_mode="Markdown")
        return

    # Quiet by default (insta-style): delete the command message; only the
    # file arrives. Typing `!show%` (anytime, even mid-download) turns the
    # live ⏳/🎧/📤 % status on/off. Every status update EDITS one message.
    show = bool(getattr(inst, "_song_show_progress", False))
    if not show:
        try:
            await event.delete()
        except Exception:
            pass

    st = _Status(event)

    async def _status(text):
        if getattr(inst, "_song_show_progress", False):
            await st.show(text)

    key = norm_query(query)

    # Fast path: same song before -> reuse Telegram file-id (instant).
    # FUZZY — extra words ("shape of you ed sheeren") wali aisi query bhi
    # pehle bheji gayi "shape of you" ko detect karke reuse kar leti hai.
    recalled = _media_recall(query)
    if recalled:
        ckey, cached = recalled
        try:
            cap = _song_caption(inst)
            await _status(f"⚡ **{cached['title']}** — instant")
            await _send_audio(inst, event.chat_id, cached["input"],
                              cached["title"], cached["performer"],
                              cached["duration"], cap, event=event, status=st)
            await st.clear()
            return
        except Exception as e:
            logger.warning("song file-id replay failed (%s), redownloading", type(e).__name__)
            try:
                os.remove(_sidecar_path(ckey))
            except OSError:
                pass

    await _status(f"⏳ `{query}` — dhunda ja raha...")
    try:
        path, info, label = await _fetch_audio_shared(
            inst, event, query, key, "", "", status=st)
        logger.info("song ready via %s: %r (%s)", label, query,
                    os.path.getsize(path) if (path and os.path.exists(path))
                    else -1)
    except Exception as e:
        msg = str(e) or "unknown"
        logger.warning("song download failed for %r: %s", query, e)
        if msg.startswith("search:"):
            await event.respond(
                "❌ " + msg.replace("search:", "kuch nahi mila", 1) + ".",
                parse_mode="Markdown")
        else:
            await event.respond(
                "❌ Download fail.\n"
                f"`{msg[:160]}`\n\n"
                "Aap bhi sunne yahan Indian songs → JioSaavn, baaki → "
                "SoundCloud. Phir se try karo ya spelling check lagao.",
                parse_mode="Markdown")
        return
    if not path or not os.path.exists(path):
        await event.respond("❌ Audio file nahi bana (ffmpeg chahiye ho sakta hai).", parse_mode="Markdown")
        return

    title = info.get("title") or query
    performer = info.get("uploader") or info.get("channel") or ""
    duration = int(info.get("duration") or 0)
    cap = _song_caption(inst)
    # 8 min had: badi file upload nahi hogi — cut karke 8 min ki bhejo,
    # warna (agar ffmpeg nahi) reject karke message do.
    if MAX_SONG_SECS and duration > MAX_SONG_SECS:
        # ffmpeg is blocking; keep the event loop responsive for commands
        # and concurrent song requests.
        trimmed = await asyncio.to_thread(
            _trim_audio, path, MAX_SONG_SECS)
        if trimmed:
            logger.info("song trimmed: %.1f min -> %s (%s)",
                        duration / 60, _MAX_SONG_SECS_LABEL, os.path.basename(trimmed))
            path = trimmed
            duration = MAX_SONG_SECS
        else:
            try:
                os.remove(path)
            except OSError:
                pass
            try:
                await event.respond(
                    f"❌ Ye song **{duration // 60}:{duration % 60:02d}** ki hai — "
                    f"{_MAX_SONG_SECS_LABEL} se badi, nahi bheji.",
                    parse_mode="Markdown")
            except Exception:
                pass
            return
    try:
        src_note = f" · _{label}_" if label != "YouTube" else ""
        await _status(
            f"🎧 {title}{f' — {performer}' if performer else ''} · `{fmt_duration(duration)}`{src_note}\n"
            f"📤 Upload ho raha hai...")
        # Cross-account reuse: same song kabhi kisi bhi session ne bheja hai
        # to document GLOBAL hai — reference bhejo, upload bilkul nahi.
        gsig = _media_sig(title, performer, duration)
        gdoc = _media_global_get(gsig)
        if gdoc:
            try:
                m2 = await _send_audio(inst, event.chat_id, gdoc["input"],
                                       title, performer, duration, cap,
                                       event=event, status=st)
                if m2 is not None:
                    _media_save(key, m2, title, performer, duration)
                    await st.clear()
                    return
            except Exception:
                pass
        media = await _send_audio(inst, event.chat_id, path, title, performer,
                              duration, cap, event=event, status=st)
    except Exception as e:
        logger.warning("song send failed for %r: %s", query, type(e).__name__)
        try:
            await event.respond(
                "❌ Audio send fail. Phir se try karo.",
                parse_mode="Markdown")
        except Exception:
            pass
        media = None
    finally:
        _schedule_audio_cleanup(key)
    if media is not None:
        _media_save(key, media, title, performer, duration)
        try:
            _media_global_set(_media_sig(title, performer, duration), media,
                              title, performer, duration)
        except Exception:
            pass
    await st.clear()


def _read_and_chunk(path, part_kb: int):
    """Blocking half of an upload: read the file and slice it into parts.

    Runs in a worker thread, never on the event loop. Measured on a 9MB song:
    read 0.96ms + slicing 0.76ms. Small in isolation, but this is a shard
    process serving every tenant bot on it, and anything blocking the loop
    freezes all of them for that long.
    """
    with open(os.fspath(path), "rb") as f:
        data = f.read()
    size = len(data)
    part = min(part_kb * 1024, size) if size else part_kb * 1024
    chunks = [data[i:i + part] for i in range(0, size, part)]
    return data, size, chunks


def _md5_hex(data: bytes) -> str:
    import hashlib
    return hashlib.md5(data).hexdigest()


async def _upload_parts_parallel(client, path, part_kb: int = UPLOAD_PART_SIZE_KB,
                                 concurrency: int = UPLOAD_PARALLEL_PARTS,
                                 on_part=None):
    """Upload a local file's parts in concurrent waves.

    Parts are position-addressed and Telegram assembles them out of order, so
    ``concurrency`` requests are batched per round trip. Awaiting wave by wave
    (rather than firing every part at once) keeps a large upload from
    monopolising the account's socket while other traffic waits.

    Two things here used to run on the event loop and are now off it:
      * reading + chunking the file (see ``_read_and_chunk``)
      * the MD5 checksum, which costs ~13.9ms for a 9MB song — by far the
        largest blocking cost in this path, and it is only needed for files
        <=10MB, i.e. exactly song territory. It now runs in the default
        executor *concurrently with the upload waves*, which are network-bound,
        so it adds no wall-clock time at all. hashlib releases the GIL for
        buffers this size, so the thread genuinely runs in parallel.

    Returns InputFile/InputFileBig for send_file.
    """
    import random
    from telethon.tl.functions.upload import SaveFilePartRequest, \
        SaveBigFilePartRequest
    from telethon.tl.types import InputFile, InputFileBig

    data, size, chunks = await asyncio.to_thread(_read_and_chunk, path, part_kb)
    n = len(chunks) or 1
    fid = random.getrandbits(63)

    if size > (10 * 1024 * 1024):
        mk = lambda start, i, c: SaveBigFilePartRequest(
            file_id=fid, file_part=start + i, file_total_parts=n, bytes=c)
        ret, in_file = InputFileBig, True
    else:
        mk = lambda start, i, c: SaveFilePartRequest(
            file_id=fid, file_part=start + i, bytes=c)
        ret, in_file = InputFile, False

    # Start the checksum now so it overlaps the uploads instead of adding to
    # the tail. Big files use InputFileBig, which carries no checksum.
    md5_future = None
    if not in_file:
        md5_future = asyncio.get_running_loop().run_in_executor(
            None, _md5_hex, data)
    # The whole buffer has been sliced into chunks, so the parent copy is only
    # still needed for the checksum. Dropping the reference here would halve
    # peak memory for big uploads, but md5_future closes over it, so it stays
    # alive until that resolves — acceptable, and required for correctness.

    batches = []
    for start in range(0, n, concurrency):
        batches.append([mk(start, i, c)
                        for i, c in enumerate(chunks[start:start + concurrency])])
    for i, batch in enumerate(batches):
        await client(batch)
        if on_part:
            await on_part(min((i + 1) * len(batch), n), n)

    name = os.path.basename(os.fspath(path))
    if in_file:
        return ret(id=fid, parts=n, name=name)
    return InputFile(id=fid, parts=n, name=name,
                     md5_checksum=await md5_future)



async def _send_audio(inst, chat_id, file, title: str, performer: str,
                      duration: int, caption: str = "", event=None,
                      status: _Status = None):
    attrs = [DocumentAttributeAudio(
        duration=int(duration or 0),
        title=(title or "")[:64],
        performer=(performer or "")[:64],
    )]
    mime = None
    if isinstance(file, (str, os.PathLike)):
        if os.fspath(file).lower().endswith((".m4a", ".js.m4a")):
            mime = "audio/mp4"

    async def _progress(pct):
        if event is None or not getattr(inst, "_song_show_progress", False):
            return
        try:
            if status is not None:
                await status.show(f"🎧 {title}\n📤 Upload {pct}%...")
            else:
                await event.respond(f"🎧 {title}\n📤 Upload {pct}%...",
                                    parse_mode="Markdown")
        except Exception:
            pass

    t_up = time.monotonic()
    try:
        if isinstance(file, (str, os.PathLike)):
            if UPLOAD_PARALLEL_PARTS > 1:
                last_pct = [-1]
                async def _on_part(done, total):
                    pct = int(done * 100 / max(total, 1))
                    if pct % 10 == 0 and pct != last_pct[0]:
                        last_pct[0] = pct
                        await _progress(pct)
                input_file = await _upload_parts_parallel(
                    inst.client, file, on_part=_on_part)
            else:
                input_file = await inst.client.upload_file(
                    file, part_size_kb=UPLOAD_PART_SIZE_KB)
            msg = await inst.client.send_file(
                chat_id, input_file, attributes=attrs, caption=caption or None,
                mime_type=mime)
        else:
            # cached InputDocument replay — no upload at all, just re-send.
            msg = await inst.client.send_file(
                chat_id, file, attributes=attrs, caption=caption or None,
                mime_type=mime)
        size = -1
        if isinstance(file, (str, os.PathLike)):
            try:
                size = os.path.getsize(file)
            except OSError:
                pass
        logger.info("song upload %.1fs at %.2f MB/s -> chat %s: %r (%.1f MB) via %s",
                    time.monotonic() - t_up,
                    (size / 1048576) / max(time.monotonic() - t_up, 0.01),
                    chat_id, title or "?", size / 1048576,
                    getattr(inst.client, "session", type(inst.client).__name__))
        return msg
    except Exception:
        # Let the caller decide: expired cached InputDocument replay should
        # fall back to a fresh download instead of silently vanishing.
        logger.exception("song send failed")
        raise


async def cmd_show(inst, event):
    """Toggle live progress on/off (default OFF = quiet, file-only mode)."""
    state = not bool(getattr(inst, "_song_show_progress", False))
    setattr(inst, "_song_show_progress", state)
    note = ("📊 Progress ON — download/upload ka % ab dikhega."
            if state else "📊 Progress OFF — silence mode, only the file arrives.")
    try:
        m = await event.respond(note, parse_mode="Markdown")
    except Exception:
        m = None
    if m is not None and getattr(m, "delete", None):
        async def _del(msg=m, secs=2.2):
            try:
                await asyncio.sleep(secs)
                await msg.delete()
            except Exception:
                pass
        asyncio.create_task(_del())


async def register(inst):
    client = inst.client

    # Version log so "YouTube se download fail" debug karna aasan rahe —
    # purana yt-dlp = YouTube ke naye bot-check ke saamne guaranteed fail.
    try:
        import yt_dlp as _yd
        logger.info("songs module ready (yt-dlp %s)", _yd.version.__version__)
    except Exception:
        logger.warning("songs module ready BUT yt_dlp missing — "
                       "run: pip install -U yt-dlp")

    async def _gate(event, func):
        if not is_owner_event(event, inst.owner_id):
            return
        await run_owner_cmd(inst, event, func)

    @client.on(events.NewMessage(outgoing=True, pattern=pat_args("find")))
    async def _find(event):
        await _gate(event, cmd_find)

    @client.on(events.NewMessage(outgoing=True, pattern=pat_args("play")))
    async def _play(event):
        await _gate(event, cmd_play)

    # Bare-word triggers for DMs only: `find sone` / `play gaana` — no prefix.
    # Kept out of groups so ordinary messages like "play karo" never download.
    _B_FIND = re.compile(r"(?i)^find(?:\s+(.+?))?\s*$")
    _B_PLAY = re.compile(r"(?i)^play(?:\s+(.+?))?\s*$")

    @client.on(events.NewMessage(outgoing=True))
    async def _find_bare(event):
        if not getattr(event, "is_private", False):
            return
        if not _B_FIND.match(getattr(event, "text", "") or ""):
            return
        await _gate(event, cmd_find)

    @client.on(events.NewMessage(outgoing=True))
    async def _play_bare(event):
        if not getattr(event, "is_private", False):
            return
        if not _B_PLAY.match(getattr(event, "text", "") or ""):
            return
        await _gate(event, cmd_play)

    # Progress toggle: `!show%` (or `show%` in DM) -> live % during download
    # and upload. Default is quiet: command + status auto-delete, file only.
    @client.on(events.NewMessage(outgoing=True, pattern=pat_args("show%")))
    async def _show(event):
        await _gate(event, cmd_show)

    _B_SHOW = re.compile(r"(?i)^show%(?:\s*)$")

    @client.on(events.NewMessage(outgoing=True))
    async def _show_bare(event):
        if not getattr(event, "is_private", False):
            return
        if not _B_SHOW.match(getattr(event, "text", "") or ""):
            return
        await _gate(event, cmd_show)

    setattr(inst, "_song_show_progress", False)