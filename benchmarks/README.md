# Latency benchmarks (offline, no tokens / no network needed)

Ye teen scripts `REVIEW.md` ke Section A ke numbers reproduce karte hain.
Sab **offline** hain — koi bot token, network ya Telegram connection nahi chahiye.

## Setup

```bash
python3 -m venv .bench-venv
.bench-venv/bin/pip install "python-telegram-bot==22.8" "httpx[http2]"
```

## Run

```bash
# A8 — PTB handler-scan cost per update (326 entries vs 166 consolidated)
.bench-venv/bin/python benchmarks/bench_dispatch.py

# A2 — HTTP/2 (h2/hpack) vs HTTP/1.1 codec CPU per Bot API call
.bench-venv/bin/python benchmarks/bench_protocol.py

# A2 — client-side-only HTTP/2 cost (what PTB actually charges your loop)
#      NOTE: bench_protocol.py se import karta hai, isliye usi dir se chalao
cd benchmarks && ../.bench-venv/bin/python bench_h2_client.py
```

## Measured results (Python 3.11, PTB 22.8, h2 4.4.1, hpack 4.2.0)

```
A2  HTTP/1.1 codec per Bot API call        4.40 us
    HTTP/2   codec per Bot API call      265.66 us     -> 60.4x
      HPACK encode                        52.21 us
      HPACK decode                        96.58 us

A8  handler dispatch, plain group message
    current layout (326 entries)          80.8 us p50 / 142.1 us p99
    consolidated   (166 entries)          40.7 us p50 /  82.8 us p99  -> 1.98x
```

`bench_h2_client.py` deliberately **client-side only** measure karta hai (server frames
pre-generated hain) — kyunki `bench_protocol.py` ka full round-trip dono ends ka kaam ginta
hai, jo real cost ka ~2x overstate karta.
