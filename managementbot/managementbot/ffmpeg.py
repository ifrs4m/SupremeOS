"""FFmpeg infrastructure — application-level, checked ONCE at startup.

All userbot instances reuse the same FFmpeg installation; nothing here is
downloaded or re-checked per account connect.

Detection order (first match wins):
    1. FFMPEG_PATH      (explicit executable path from .env)
    2. ffmpeg on PATH
    3. <project root>/ffmpeg(.exe)   (Windows-RDP friendly drop-in)
    4. FFMPEG_DIR / ffmpeg(.exe)

If FFmpeg is unavailable the application still starts normally; media
features should call ffmpeg_executable() and report its clean
FFmpegUnavailableError instead of crashing.
"""
import logging
import os
import shutil
import subprocess
from pathlib import Path

from config import config

_BASE_DIR = Path(__file__).resolve().parent

_checked = False
_available = False
_executable = None


class FFmpegUnavailableError(RuntimeError):
    """Raised by media features when FFmpeg is not installed."""


def _probe(binary: str) -> bool:
    try:
        result = subprocess.run([binary, "-version"], capture_output=True,
                                timeout=10)
        return result.returncode == 0
    except Exception:
        return False


def _candidates() -> list:
    names = []
    if config.FFMPEG_PATH:
        names.append(config.FFMPEG_PATH)
    on_path = shutil.which("ffmpeg")
    if on_path:
        names.append(on_path)
    root_exe = _BASE_DIR / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if root_exe.exists():
        names.append(str(root_exe))
    shim = Path(config.FFMPEG_DIR) / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if shim.exists():
        names.append(str(shim))
    return names


def ffmpeg_available() -> bool:
    """Check FFmpeg once per process. Safe to call at any time, never raises."""
    global _checked, _available, _executable
    if _checked:
        return _available
    _checked = True

    for candidate in _candidates():
        if not candidate:
            continue
        if not Path(candidate).exists():
            continue
        if _probe(candidate):
            _available = True
            _executable = candidate
            # Make the binary usable by subprocess-based features.
            os.environ["PATH"] = (str(Path(candidate).parent) + os.pathsep
                                  + os.environ.get("PATH", ""))
            break

    logging.getLogger("supreme.ffmpeg").info(
        "ffmpeg %s (%s)",
        "available" if _available else "NOT available — media features disabled",
        _executable or "not found (checked FFMPEG_PATH, PATH, FFMPEG_DIR)")
    return _available


def ffmpeg_executable() -> str:
    """Validated ffmpeg binary path, or a clean feature-specific error."""
    ffmpeg_available()
    if not _executable:
        raise FFmpegUnavailableError(
            "ffmpeg is not installed. Set FFMPEG_PATH (full path to ffmpeg.exe) "
            "in .env, install it, or add it to PATH.")
    return _executable
