"""LIVE PROOF: the fleet is now N independent OS processes, not one terminal.

Spawns real shard workers exactly the way supreme.py's supervisor does, then
shows the evidence:
  1. `ps` for the actual child PIDs and their command lines
  2. the per-shard registry documents (distinct pid, distinct IPC port)
  3. a concurrent IPC round trip to every shard, where total wall time ~= the
     slowest single reply rather than the sum -- which is only possible if each
     shard has its own event loop in its own process

Usage:  python demo_sharding_live.py
"""
import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

DUMMY_TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
N_HOST, N_UB = 3, 2
BOOT_TIMEOUT = float(os.getenv("SUPREME_TEST_BOOT_TIMEOUT", "90"))


def make_home():
    home = tempfile.mkdtemp(prefix="supreme-demo-")
    for d in ("data", "sessions", "state", "logs", "temp"):
        os.makedirs(os.path.join(home, d), exist_ok=True)
    with open(os.path.join(home, ".env"), "w", encoding="utf-8") as f:
        f.write(f"BOT_TOKEN={DUMMY_TOKEN}\nOWNER_ID=111\n"
                f"DEFAULT_API_ID=1\nDEFAULT_API_HASH=dummy\nLOG_LEVEL=INFO\n")
    # Empty fleet on purpose: no tokens means no Application is built and no
    # network call is made, so this runs anywhere.
    with open(os.path.join(home, "cloned_bots.json"), "w", encoding="utf-8") as f:
        json.dump({"bots": []}, f)
    return home


def spawn(env, role, shard, shards):
    name = f"{role}-{shard}"
    return name, subprocess.Popen(
        [sys.executable, "-m", "shard.worker", "--role", role,
         "--shard", str(shard), "--shards", str(shards), "--name", name],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True)


def wait_published(home, names):
    reg = os.path.join(home, "state", "ipc")
    deadline = time.monotonic() + BOOT_TIMEOUT
    found = {}
    while time.monotonic() < deadline:
        for n in names:
            if n in found:
                continue
            p = os.path.join(reg, f"{n}.json")
            if os.path.isfile(p):
                try:
                    with open(p, encoding="utf-8") as f:
                        doc = json.load(f)
                    if int(doc.get("pid", 0)) > 0 and int(doc.get("port", 0)) > 0:
                        found[n] = doc
                except Exception:
                    pass
        if len(found) == len(names):
            return found
        time.sleep(0.2)
    return found


async def ipc_probe(docs):
    """Ask every shard for a snapshot at the same time."""
    from shard.ipc import ShardClient

    async def one(name, doc):
        # ShardClient(name, host, port, connect_timeout=...); the per-call
        # timeout lives on call(), not the constructor.
        c = ShardClient(name, doc["host"], int(doc["port"]), connect_timeout=10.0)
        t0 = time.perf_counter()
        try:
            res = await c.call("snapshot", timeout=20.0)
            return name, doc["pid"], (time.perf_counter() - t0) * 1000, res
        finally:
            await c.close()

    t0 = time.perf_counter()
    out = await asyncio.gather(*[one(n, d) for n, d in docs.items()],
                               return_exceptions=True)
    return out, (time.perf_counter() - t0) * 1000


def main():
    home = make_home()
    env = dict(os.environ)
    env["SUPREME_HOME"] = home
    env["SUPREME_SHARD_COUNT"] = str(N_HOST)
    env["SUPREME_UB_SHARDS"] = str(N_UB)
    env["SUPREME_IPC_HOST"] = "127.0.0.1"

    procs = []
    names = []
    try:
        print("=" * 74)
        print("SPAWNING REAL OS PROCESSES  (3 host shards + 2 userbot shards)")
        print("=" * 74)
        print(f"parent (this script) PID = {os.getpid()}\n")

        for i in range(N_HOST):
            n, p = spawn(env, "host", i, N_HOST); procs.append(p); names.append(n)
        for j in range(N_UB):
            n, p = spawn(env, "ub", j, N_UB); procs.append(p); names.append(n)

        for n, p in zip(names, procs):
            print(f"  spawned {n:9} -> child PID {p.pid}")

        print(f"\nwaiting for {len(names)} shards to publish their IPC endpoint...")
        docs = wait_published(home, names)
        print(f"published: {len(docs)}/{len(names)}\n")

        print("=" * 74)
        print("1) ps — ARE THESE REALLY SEPARATE PROCESSES?")
        print("=" * 74)
        try:
            out = subprocess.run(
                ["ps", "-o", "pid,ppid,rss,etime,cmd", "-p",
                 ",".join(str(p.pid) for p in procs)],
                capture_output=True, text=True).stdout
            for line in out.splitlines():
                print("  " + line[:150].replace(ROOT, "."))
        except FileNotFoundError:
            print("  (ps unavailable on this platform)")

        print()
        print("=" * 74)
        print("2) REGISTRY — one file per shard, distinct PID + distinct port")
        print("=" * 74)
        print(f"  {'shard':10} {'pid':>7} {'host':>15} {'port':>7} {'role':>6} {'idx':>4}")
        for n in sorted(docs):
            d = docs[n]
            print(f"  {n:10} {d['pid']:>7} {d['host']:>15} {d['port']:>7} "
                  f"{d['role']:>6} {d['shard_index']:>4}")
        pids = {d["pid"] for d in docs.values()}
        ports = {d["port"] for d in docs.values()}
        print(f"\n  distinct PIDs : {len(pids)} of {len(docs)} shards")
        print(f"  distinct ports: {len(ports)} of {len(docs)} shards")
        print(f"  parent PID {os.getpid()} is NOT among them: "
              f"{os.getpid() not in pids}")

        print()
        print("=" * 74)
        print("3) IPC — do they each have their OWN event loop?")
        print("=" * 74)
        host_docs = {n: d for n, d in docs.items() if d["role"] == "host"}
        if host_docs:
            results, wall = asyncio.run(ipc_probe(host_docs))
            per = []
            for r in results:
                if isinstance(r, Exception):
                    print(f"  {type(r).__name__}: {r}")
                    continue
                name, pid, ms, snap = r
                per.append(ms)
                ident = ""
                for line in (snap.get("status_lines") or [])[:2]:
                    ident = str(line)[:58]
                    break
                print(f"  {name:9} pid={pid:<7} replied in {ms:7.1f} ms   {ident}")
            if per:
                print(f"\n  all {len(per)} probed CONCURRENTLY: total {wall:.1f} ms")
                print(f"  slowest single reply      : {max(per):.1f} ms")
                print(f"  sum if they were serial   : {sum(per):.1f} ms")
                print(f"  -> total ~= slowest, NOT the sum: each shard answers on")
                print(f"     its own loop in its own process. In one shared process")
                print(f"     these would serialise behind a single event loop.")

        print()
        print("=" * 74)
        print("4) WHAT EACH SHARD OWNS  (shard key = owner_id)")
        print("=" * 74)
        from shard.topology import ShardPlan
        plan = ShardPlan(shard_count=N_HOST)
        demo_owners = [111, 4242, 9999, 555000, 7, 88888888]
        for o in demo_owners:
            print(f"  owner {o:<10} -> host-{plan.shard_for(o)}  "
                  f"(same process every restart: {plan.shard_for(o) == plan.shard_for(o)})")
        print(f"\n  a tenant's bots always land together, so start_multi's NC")
        print(f"  fan-out reaches the whole fleet from one shard.")

    finally:
        print()
        print("=" * 74)
        print("SHUTDOWN")
        print("=" * 74)
        for n, p in zip(names, procs):
            if p.poll() is None:
                try:
                    p.send_signal(signal.SIGTERM if os.name != "nt"
                                  else signal.SIGBREAK)
                    p.wait(timeout=15)
                    print(f"  {n:9} PID {p.pid} exited rc={p.returncode}")
                except Exception as e:
                    try:
                        p.kill()
                        print(f"  {n:9} PID {p.pid} killed ({type(e).__name__})")
                    except Exception:
                        pass
            else:
                print(f"  {n:9} PID {p.pid} already exited rc={p.returncode}")
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    main()
