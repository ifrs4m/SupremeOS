"""A/B latency probe: api.telegram.org vs the local MTProto Bot API server.

Usage:  python botapi/probe.py <BOT_TOKEN> [iterations]
Reads BOT_TOKEN from .env if not given. Calls only getMe (read-only,
does NOT consume updates, safe to run while polling is live).
"""
import asyncio
import os
import sys
import time

import httpx

from dotenv import load_dotenv

load_dotenv()


async def main():
    token = sys.argv[1] if len(sys.argv) > 1 else os.getenv("BOT_TOKEN", "")
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 10
    if not token:
        print("no token given")
        return

    pubs = []
    locs = []
    async with httpx.AsyncClient(http2=True, timeout=30) as c:
        for i in range(max(1, n)):
            t0 = time.monotonic()
            await c.get(f"https://api.telegram.org/bot{token}/getMe")
            pubs.append((time.monotonic() - t0) * 1000)
        for i in range(max(1, n)):
            try:
                t0 = time.monotonic()
                r = await c.get("http://127.0.0.1:8081/bot" + token + "/getMe")
                locs.append((time.monotonic() - t0) * 1000)
            except Exception as e:
                print("local server error:", type(e).__name__, e)
                locs = []
                break

    def stat(xs):
        if not xs:
            return "-"
        return f"min {min(xs):.0f} | avg {sum(xs)/len(xs):.0f} | max {max(xs):.0f}"

    print(f"api.telegram.org getMe ({len(pubs)}x):  {stat(pubs)} ms")
    print(f"localhost MTProto  getMe ({len(locs)}x):  {stat(locs)} ms")


asyncio.run(main())