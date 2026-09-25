#!/usr/bin/env python3
"""SUPREME-UB: multi-user userbot platform entry point.

ONE process, MANY TelegramClient instances:

    setup logging/dirs
    open database
    UserbotManager (restores EVERY registered account session)
    ManagementBot (login/OTP/2FA/status/control via Telegram)
    supervisor (per-account reconnect with bounded backoff)

Run:  py supreme.py
"""
import asyncio
import logging
import os
import sys

# Anchor every relative path (sessions/, data/, .env, logs/, ...) to the
# project root, no matter which directory the script is launched from.
os.chdir(os.path.dirname(os.path.abspath(__file__)))

from config import config
from database import Database
from ffmpeg import ffmpeg_available
from logger import get_logger, setup_logging
from management_bot import ManagementBot
from session_manager import ensure_dirs
from userbot_manager import UserbotManager
from bot_hosting import BotHostManager

logger = get_logger("supreme.main")

PIDFILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "supreme.pid")


def _pid_alive(pid: int) -> bool:
    """Windows-safe existence probe (os.kill(pid, 0) is broken on win32)."""
    import ctypes
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = ctypes.windll.kernel32.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if h:
        ctypes.windll.kernel32.CloseHandle(h)
        return True
    return ctypes.windll.kernel32.GetLastError() == 5  # exists, access denied


def acquire_single_instance() -> bool:
    """Refuse to start while another instance is running.

    Atomic (O_CREAT|O_EXCL) so two processes started at the exact same
    moment can never both pass. Two pollers on the same bot token split
    Telegram updates between themselves, which breaks login flows and
    commands.
    """
    for _attempt in range(2):
        try:
            fd = os.open(PIDFILE,
                         os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
            return True
        except FileExistsError:
            try:
                with open(PIDFILE, encoding="utf-8") as f:
                    raw = f.read().strip()
            except OSError:
                raw = ""
            if raw.lstrip("-").isdigit():
                old = int(raw)
                if old != os.getpid() and _pid_alive(old):
                    print(f"[SUPREME] Already running (PID {old}). "
                          f"Stop that instance first, then start again.")
                    return False
            # stale lockfile -> remove and retry once
            try:
                os.remove(PIDFILE)
            except OSError:
                pass
            continue
        except OSError:
            return True  # cannot create lockfile; proceed anyway
    print("[SUPREME] Could not acquire the single-instance lock.")
    return False


def release_single_instance():
    try:
        if os.path.exists(PIDFILE):
            with open(PIDFILE, encoding="utf-8") as f:
                raw = f.read().strip()
            if raw == str(os.getpid()):
                os.remove(PIDFILE)
    except OSError:
        pass


def banner():
    lines = [
        "███████╗██╗   ██╗██████╗ ██████╗ ███████╗███╗   ███╗███████╗",
        "██╔════╝██║   ██║██╔══██╗██╔══██╗██╔════╝████╗ ████║██╔════╝",
        "███████╗██║   ██║██████╔╝██████╔╝█████╗  ██╔████╔██║█████╗  ",
        "╚════██║██║   ██║██╔═══╝ ██╔══██ ██╔══╝  ██║╚██╔╝██║██╔══╝  ",
        "███████║╚██████╔╝██║     ██   ██ ███████╗██║ ╚═╝ ██║███████╗",
        "╚══════╝ ╚═════╝ ╚═╝     ╚═════╝ ╚══════╝╚═╝     ╚═╝╚══════╝",
    ]
    for line in lines:
        print(f"\033[96m{line}\033[0m")
    print("\033[93mMulti-user userbot platform — one bot, many accounts\033[0m\n")


async def main():
    setup_logging()
    config.validate()
    ensure_dirs()
    config.ensure_dirs()
    banner()

    ffmpeg_available()  # init once; shared by every instance

    db = Database()

    manager = UserbotManager(db)
    host = BotHostManager(db=db)
    mgmt = ManagementBot(db=db, manager=manager, host=host)
    manager.set_notifier(mgmt.notify)

    await manager.restore_accounts()
    if config.SUPREME_SKIP_BOT:
        logger.info("SUPREME_SKIP_BOT=true — management bot not started (headless mode)")
    else:
        await mgmt.start()
    await manager.start_supervisor()

    await host.start_all()   # tenant-hosted polling bots (allowed_updates)

    logger.info("SUPREME online — %d accounts managed, %d hosted bots",
                len(manager.instances), len(host.apps))
    try:
        await mgmt.wait_until_stopped()
    finally:
        await host.stop_all()
        await mgmt.stop()
        await manager.shutdown()
        db.close()
        logger.info("SUPREME shut down cleanly")
    return 1 if getattr(mgmt, "restart_requested", False) else 0


if __name__ == "__main__":
    import os
    import time

    if not acquire_single_instance():
        sys.exit(1)

    # Process supervisor: any unexpected crash (network outage, updater death,
    # uncaught exception) restarts main() in-process with bounded backoff, so
    # the platform heals itself instead of going offline until a human
    # restarts it. (os.execv is unreliable on Windows — never use it here.)
    attempt = 0
    try:
        while True:
            code = 0
            try:
                code = asyncio.run(main()) or 0
            except KeyboardInterrupt:
                print("\nBye.")
                break
            except SystemExit as e:
                if e.code in (0, None):
                    break
                logging.getLogger("supreme.main").exception("Exited with code %s", e.code)
                code = e.code if isinstance(e.code, int) else 1
            except Exception as e:
                logging.getLogger("supreme.main").exception("Fatal error: %s", e)
                code = 1
            if code in (0, None):
                break                              # clean shutdown (Ctrl+C / stop)
            attempt += 1
            backoff = min(5 * attempt, 60)
            logging.getLogger("supreme.main").warning(
                "Restarting in %ds (attempt %d)", backoff, attempt)
            time.sleep(backoff)
    finally:
        release_single_instance()
