import os
import time
from pathlib import Path

from config import config


def session_path_for(owner_id: int) -> str:
    return str(Path(config.SESSIONS_DIR) / f"user_{owner_id}.session")


def temp_dir_for(owner_id: int) -> Path:
    d = Path(config.TEMP_DIR) / f"user_{owner_id}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def session_exists(owner_id: int) -> bool:
    return Path(session_path_for(owner_id)).exists()


def delete_session(owner_id: int):
    base = session_path_for(owner_id)
    for suffix in ("", ".session"):
        p = Path(base + suffix)
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def list_session_files() -> list:
    return [p.name for p in Path(config.SESSIONS_DIR).glob("user_*.session")]


def clean_temp(owner_id: int):
    d = temp_dir_for(owner_id)
    try:
        for f in d.iterdir():
            try:
                f.unlink()
            except OSError:
                pass
    except OSError:
        pass


def ensure_dirs():
    # Windows antivirus/indexers briefly lock freshly-created dirs after a
    # process is killed; retry a few times before giving up.
    for attempt in range(4):
        try:
            for d in (config.SESSIONS_DIR, config.TEMP_DIR, config.LOG_DIR,
                      config.FFMPEG_DIR):
                Path(d).mkdir(parents=True, exist_ok=True)
            break
        except OSError:
            if attempt == 3:
                raise
            time.sleep(0.5 * (attempt + 1))
    if os.name == "nt":
        os.system("color")
