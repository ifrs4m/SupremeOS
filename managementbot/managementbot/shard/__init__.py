"""SUPREME process sharding.

``supreme.py`` used to run the management bot, every hosted bot and every
userbot account inside a single process on a single asyncio event loop.
Python executes bytecode on one thread at a time, so an 8-vCPU VM gave the
platform ~1 core of throughput, and any CPU-heavy work — MTProto AES on an
upload, HPACK framing on a Bot API call, DES decryption on a song — blocked
every other bot's reply for as long as it ran.

This package splits the fleet across processes:

    supreme.py            supervisor: spawns, monitors, restarts
      ├─ shard.worker --role host --shard i --shards N   (polling bots)
      ├─ shard.worker --role ub   --shard j --shards M   (MTProto accounts)
      └─ shard.worker --role lead                        (management bot)

Modules
-------
``ipc``        length-prefixed JSON-RPC over loopback TCP, multiplexed,
               with exception re-hydration so ``except FloodWaitError``
               keeps working across the boundary.
``registry``   per-shard endpoint publication (one file each — no lock
               contention at boot) plus the cross-platform ``pid_alive``
               probe.
``topology``   fleet discovery and the owner_id → shard mapping. The shard
               key is the *owner*, never the token, because
               ``core.start_multi`` fans a command out to all of a tenant's
               bots locally.
``roles``      what each worker actually runs, and the Telethon → JSON
               serialiser that lets ``BotCreator`` drive a remote client.
``worker``     process entrypoint.
``supervisor`` process lifecycle.

Backwards compatibility
-----------------------
With ``SUPREME_SHARD_COUNT=1`` (the default) and ``SUPREME_MODE=single``,
``supreme.py`` runs exactly the old in-process topology. Sharding is opt-in
so an existing deployment keeps working unchanged.
"""

__all__ = ["ipc", "registry", "roles", "supervisor", "topology", "worker"]
