"""FND-08 chaos client: report requests that misbehave, against your running server.

    python run.py chaos --port 8080 --prefix c. --requests 500

Start your server first (`./run.sh http --port 8080 --data-dir data --workers 4 --queue 8`) and PUT some
keys under the prefix. Each request does one of: disconnect half-way through its headers; send a whole
report and disconnect at a random moment; send an absurd X-Deadline-Ms (0, -1, 1, 10⁹, 10¹⁰, "soon");
or wait for the answer. At the end it prints what came back, then GET /debug/reports a second later.
Watch your server's threads, timers and open files while it runs.

Standard library only: run it with `uv run --project course/checks python course/tools/chaos.py` or plain python3.
"""

from __future__ import annotations

import argparse
import collections
import random
import socket
import struct
import sys
import threading
import time


def req(prefix: str, deadline) -> bytes:
    hs = "Host: localhost\r\nContent-Length: 0\r\n"
    if deadline is not None:
        hs += f"X-Deadline-Ms: {deadline}\r\n"
    return f"POST /reports/{prefix} HTTP/1.1\r\n{hs}\r\n".encode()


def status_of(sock: socket.socket) -> str:
    data = b""
    while b"\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            return "closed, no response"
        data += chunk
    return data.split(b"\r\n", 1)[0].decode("latin-1", "replace")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--prefix", default="")
    ap.add_argument("--requests", type=int, default=500)
    ap.add_argument("--clients", type=int, default=16)
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args()
    seen: collections.Counter = collections.Counter()
    lock = threading.Lock()

    def one(rnd: random.Random) -> str:
        s = socket.create_connection(("127.0.0.1", args.port), timeout=10)
        try:
            kind = rnd.random()
            dl = rnd.choice([None, 0, -1, 1, 5, 50, 10**9, 10**10, "soon"])
            raw = req(args.prefix, dl)
            if kind < 0.25:
                s.sendall(raw[: rnd.randint(1, len(raw) - 1)])
                return "disconnected mid-headers"
            s.sendall(raw)
            if kind < 0.5:
                time.sleep(rnd.uniform(0, 0.2))
                return "disconnected after sending"
            return f"deadline {dl}: {status_of(s)}"
        finally:
            if rnd.random() < 0.5:  # half the time a reset rather than a clean close
                s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            s.close()

    def client(n: int, seed: int) -> None:
        rnd = random.Random(seed)
        for _ in range(n):
            try:
                what = one(rnd)
            except OSError as e:
                what = f"error: {e}"
            with lock:
                seen[what] += 1

    base = args.seed if args.seed is not None else random.randrange(10**6)
    per = max(1, args.requests // args.clients)
    t0 = time.monotonic()
    ts = [threading.Thread(target=client, args=(per, base + i)) for i in range(args.clients)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    print(f"{per * args.clients} requests in {time.monotonic() - t0:.1f} s (seed {base})")
    for what, n in sorted(seen.items()):
        print(f"{n:6d}  {what}")
    time.sleep(1)
    try:
        s = socket.create_connection(("127.0.0.1", args.port), timeout=5)
        s.sendall(b"GET /debug/reports HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        out = b""
        while chunk := s.recv(4096):
            out += chunk
        print("1 s later, GET /debug/reports:", out.split(b"\r\n\r\n", 1)[-1].decode(errors="replace"))
    except OSError as e:
        print(f"GET /debug/reports failed: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
