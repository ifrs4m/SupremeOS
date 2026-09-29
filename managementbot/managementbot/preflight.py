#!/usr/bin/env python3
"""SUPREME-UB deployment preflight check.

Verifies everything needed to boot before the real process starts:
  .env / config validity, all module imports, every / and ! command
  wiring (handler exists + callback handled), database access,
  ffmpeg detection and directory layout.

Exit code 0 = ready to deploy, 1 = fix the reported issues.
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)

FAIL = []
OK = []


def check(name, ok, detail=""):
    (OK if ok else FAIL).append(f"{name}{' - ' + detail if detail else ''}")
    return ok


def main():
    check("python", sys.version_info >= (3, 10), sys.version.split()[0])

    # ---- .env / config ------------------------------------------------
    check(".env exists", os.path.isfile(".env"))
    from config import config
    check("config.validate()", _try(config.validate), "BOT_TOKEN + OWNER_ID set and valid")

    # ---- module imports ----------------------------------------------
    for mod in ("database", "ffmpeg", "logger", "management_bot",
                "security", "session_manager", "task_manager",
                "userbot_manager", "supreme"):
        check(f"import {mod}", _try(lambda m=mod: __import__(m)))

    # ---- directory layout ---------------------------------------------
    from session_manager import ensure_dirs
    check("ensure_dirs()", _try(ensure_dirs))

    # ---- database ------------------------------------------------------
    from database import Database
    db = None
    db_ok = _try(lambda: (Database(), "open ok"))
    check("database open", db_ok)
    if db_ok:
        try:
            db = Database()
            check("accounts table query", db.ping())
        finally:
            if db is not None:
                db.close()

    # ---- ffmpeg --------------------------------------------------------
    from ffmpeg import ffmpeg_available, ffmpeg_executable
    check("ffmpeg available", _try(ffmpeg_available))
    if ffmpeg_available():
        check("ffmpeg binary", _try(ffmpeg_executable), ffmpeg_executable() or "n/a")

    # ---- command wiring (every ! and / command must have a handler) ----
    import management_bot as mb
    src = open(mb.__file__, encoding="utf-8").read()
    defined = set(re.findall(r"async def (_cmd_\w+)\(", src))
    reg = set(re.findall(r'CommandHandler\("(\w+)"', src))
    bang = set(mb._BANG_COMMANDS.keys())
    name = lambda m: m.replace("_cmd_", "")
    methods = {name(d) for d in defined}
    check("all /commands have handlers", reg <= methods,
          "missing: " + ", ".join(sorted(reg - methods)) if reg - methods else "")
    check("all !commands have handlers", bang <= methods,
          "missing: " + ", ".join(sorted(bang - methods)) if bang - methods else "")
    check("every handler registered", methods == (reg | bang),
          "unregistered: " + ", ".join(sorted(methods - (reg | bang)))
          if methods - (reg | bang) else "")

    cb_made = set(re.findall(r'callback_data="(\w+)"', src))
    cb_handled = set(re.findall(r'data == "(\w+)"', src))
    check("all callbacks handled", cb_made <= cb_handled,
          "missing: " + ", ".join(sorted(cb_made - cb_handled)) if cb_made - cb_handled else "")

    check("no legacy /hints in replies", "Send /" not in src and "Use /" not in src)

    # ---- test suite ----------------------------------------------------
    import unittest
    from tests import (test_commands, test_connect_flow, test_logging,
                       test_multi_user)
    runner = unittest.TextTestRunner(stream=open(os.devnull, "w"), verbosity=0)
    suite = unittest.TestSuite(
        unittest.defaultTestLoader.loadTestsFromModule(m)
        for m in (test_commands, test_connect_flow, test_logging, test_multi_user)
    )
    result = runner.run(suite)
    check("test suite", result.wasSuccessful(),
          f"{result.testsRun} tests, {len(result.failures) + len(result.errors)} failures")

    # ---- summary --------------------------------------------------------
    print(f"PREFLIGHT: {len(OK)} ok, {len(FAIL)} failed")
    for msg in OK:
        print(f"  [OK]   {msg}")
    for msg in FAIL:
        print(f"  [FAIL] {msg}")
    return 0 if not FAIL else 1


def _try(fn):
    try:
        fn()
        return True
    except Exception as e:
        return False


if __name__ == "__main__":
    sys.exit(main())
