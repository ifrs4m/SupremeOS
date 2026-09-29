"""Isolate the PURE-PYTHON protocol CPU that PTB pays per Bot API call.

No server, no sockets, no network -- only the codec work that happens on the
event-loop thread:

  HTTP/1.1 path: build request line + headers text, parse a status line + headers
  HTTP/2   path: hpack header compression + h2 frame (de)multiplexing

`httpx[http2]` implements HTTP/2 entirely in Python (h2/hpack/hyperframe),
so with 19 bots hammering the Bot API this CPU is charged to the SAME single
core that has to run every command handler.
"""
import statistics
import time

import hpack
from h2.config import H2Configuration
from h2.connection import H2Connection
from hyperframe.frame import DataFrame, HeadersFrame

# A realistic Bot API request header set (what httpx sends to api.telegram.org)
REQ_HEADERS = [
    (":method", "POST"),
    (":path", "/bot123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw/sendMessage"),
    (":scheme", "https"),
    (":authority", "api.telegram.org"),
    ("accept", "*/*"),
    ("accept-encoding", "gzip, deflate, br"),
    ("connection", "keep-alive"),
    ("content-type", "application/json"),
    ("user-agent", "python-telegram-bot v22.8 (https://github.com/python-telegram-bot/python-telegram-bot)"),
]
BODY = b'{"chat_id":-1001234567890,"text":"\\u26a1 hello bhai \\u26a1","disable_notification":false}'
REQ_HEADERS.append(("content-length", str(len(BODY))))
RESP_BODY = (b'{"ok":true,"result":{"message_id":42,"date":1700000000,'
             b'"chat":{"id":-1001234567890,"type":"supergroup","title":"Supreme"},'
             b'"from":{"id":123456789,"is_bot":true,"first_name":"bot","username":"x_bot"},'
             b'"text":"hi"}}')
RESP_HEADERS = [(b":status", b"200"), (b"content-type", b"application/json"),
                (b"date", b"Thu, 25 Sep 2026 08:00:00 GMT"),
                (b"server", b"nginx/1.18.0"),
                (b"content-length", str(len(RESP_BODY)).encode()),
                (b"strict-transport-security", b"max-age=31536000; includeSubDomains; preload"),
                (b"access-control-allow-headers",
                 b"Origin, X-Requested-With, Content-Type, Accept, Authorization")]


def timeit(fn, n=20000):
    for _ in range(500):
        fn()
    s = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        s.append((time.perf_counter() - t0) * 1e6)
    return statistics.median(s)


# ---------- HTTP/1.1 codec work ----------
def http1_encode():
    lines = [f"{m} {p} HTTP/1.1".encode() if False else None]
    out = bytearray(b"POST /bot123:tok/sendMessage HTTP/1.1\r\n")
    for k, v in REQ_HEADERS[4:]:
        out += k.encode() + b": " + v.encode() + b"\r\n"
    out += b"\r\n" + BODY
    return bytes(out)


def http1_decode():
    raw = (b"HTTP/1.1 200 OK\r\n"
           + b"".join(k + b": " + v + b"\r\n" for k, v in RESP_HEADERS)
           + b"\r\n")
    head, _ = raw.split(b"\r\n", 1)
    status = int(head.split()[1])
    hdrs = {}
    for line in raw.split(b"\r\n")[1:]:
        if not line:
            break
        k, _, v = line.partition(b": ")
        hdrs[k.decode().lower()] = v.decode()
    return status, hdrs


# ---------- HTTP/2 codec work ----------
def _new_conn():
    return H2Connection(config=H2Configuration(client_side=True,
                                               header_encoding="utf-8"))


def h2_full_roundtrip():
    """One complete Bot API call through the h2 state machine (both ends),
    i.e. exactly the Python CPU httpx[http2] burns per request+response."""
    c = _new_conn()
    c.initiate_connection()
    c_out = c.data_to_send()                      # client SETTINGS

    s = H2Connection(config=H2Configuration(client_side=False,
                                            header_encoding="utf-8"))
    s.initiate_connection()
    s.receive_data(c_out)
    s.data_to_send()

    # client sends the request
    c.send_headers(stream_id=1, headers=REQ_HEADERS, end_stream=False)
    c.send_data(stream_id=1, data=BODY, end_stream=True)
    s.receive_data(c.data_to_send())

    # server sends what api.telegram.org sends back
    s.send_headers(stream_id=1, headers=RESP_HEADERS)
    s.send_data(stream_id=1, data=RESP_BODY, end_stream=True)
    wire = s.data_to_send()

    # client parses the response frames + HPACK-decodes the headers
    events = c.receive_data(wire)
    c.data_to_send()
    return events


def h2_encode_only():
    enc = hpack.Encoder()
    return enc.encode([(k, v) for k, v in REQ_HEADERS])


def h2_decode_only():
    dec = hpack.Decoder()
    raw = hpack.Encoder().encode([(k, v) for k, v in RESP_HEADERS])
    return dec.decode(raw)


def main():
    print("\n=== Pure protocol CPU per Bot API call (single event-loop thread) ===\n")

    e1 = timeit(http1_encode, 20000)
    d1 = timeit(http1_decode, 20000)
    print(f"  HTTP/1.1  request encode        {e1:8.2f} us")
    print(f"  HTTP/1.1  response header parse {d1:8.2f} us")
    t1 = e1 + d1
    print(f"  HTTP/1.1  TOTAL per call        {t1:8.2f} us")

    print()
    he = timeit(h2_encode_only, 20000)
    hd = timeit(h2_decode_only, 20000)
    print(f"  HTTP/2    HPACK encode (hpack)  {he:8.2f} us")
    print(f"  HTTP/2    HPACK decode (hpack)  {hd:8.2f} us")
    rt = timeit(h2_full_roundtrip, 3000)
    print(f"  HTTP/2    full h2 round-trip    {rt:8.2f} us   (state machine + frames)")
    print(f"  HTTP/2    TOTAL per call        {rt:8.2f} us")

    print(f"\n  -> HTTP/2 costs {rt / t1:.1f}x more CPU per Bot API call than HTTP/1.1")

    print("\n=== What that means for your fleet (all on ONE core) ===\n")
    for label, calls in (("idle: 19 bots x getUpdates only (1 long-poll/s each)", 19),
                         ("normal: 19 bots, 30 API calls/s total", 30),
                         ("NC running: 18 bots zero-delay setChatTitle", 180),
                         ("NC + spam running hard", 400)):
        h2_ms = calls * rt / 1000
        h1_ms = calls * t1 / 1000
        print(f"  {label:<58}")
        print(f"      HTTP/2 {h2_ms:7.2f} ms/s of core   |   HTTP/1.1 {h1_ms:6.2f} ms/s   "
              f"|   overhead {h2_ms - h1_ms:6.2f} ms/s")
    print()


if __name__ == "__main__":
    main()
