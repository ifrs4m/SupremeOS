"""Client-side-only HTTP/2 cost per Bot API call (what httpx[http2] in PTB
actually charges your single event-loop thread). Server frames are
pre-generated so only the CLIENT's Python work is timed.
"""
import statistics, time
import hpack
from h2.config import H2Configuration
from h2.connection import H2Connection
from bench_protocol import REQ_HEADERS, BODY, RESP_HEADERS, RESP_BODY, http1_encode, http1_decode

def build_server_wire():
    s = H2Connection(config=H2Configuration(client_side=False, header_encoding="utf-8"))
    s.initiate_connection()
    settings = s.data_to_send()
    c = H2Connection(config=H2Configuration(client_side=True, header_encoding="utf-8"))
    c.initiate_connection()
    s.receive_data(c.data_to_send())
    c.send_headers(1, REQ_HEADERS, end_stream=False)
    c.send_data(1, BODY, end_stream=True)
    s.receive_data(c.data_to_send())
    s.send_headers(1, RESP_HEADERS)
    s.send_data(1, RESP_BODY, end_stream=True)
    return s.data_to_send()

WIRE = build_server_wire()

def client_call():
    c = H2Connection(config=H2Configuration(client_side=True, header_encoding="utf-8"))
    c.initiate_connection(); c.data_to_send()
    c.send_headers(1, REQ_HEADERS, end_stream=False)
    c.send_data(1, BODY, end_stream=True)
    c.data_to_send()
    ev = c.receive_data(WIRE)   # frame parse + HPACK decode
    c.data_to_send()
    return ev

def timeit(fn, n=8000):
    for _ in range(400): fn()
    s=[]
    for _ in range(n):
        t0=time.perf_counter(); fn(); s.append((time.perf_counter()-t0)*1e6)
    return statistics.median(s)

h2c = timeit(client_call)
h1c = timeit(lambda: (http1_encode(), http1_decode()))
print("\n=== CLIENT-ONLY protocol CPU per Bot API call ===")
print(f"  HTTP/1.1 (httpx http1 path)  {h1c:8.2f} us")
print(f"  HTTP/2   (httpx + h2/hpack)  {h2c:8.2f} us")
print(f"  -> ratio {h2c/h1c:.1f}x more CPU per call on the event-loop thread\n")
print("=== Fleet impact: ms of ONE core burned per second ===")
for label, calls in (("idle (19 long-polls/s)",19),("normal (30 calls/s)",30),
                     ("NC on 18 bots (~180 calls/s)",180),("NC+spam hard (~400 calls/s)",400)):
    print(f"  {label:<30} HTTP/2 {calls*h2c/1000:7.2f} ms/s   HTTP/1.1 {calls*h1c/1000:6.2f} ms/s")
print()
