"""FND-07: send a file of raw bytes to your HTTP server and print exactly what comes back, with timing.

    python run.py rawsend course/malformed/01-content-length-and-chunked.http --port 8080
    uv run --project course/checks python course/tools/rawsend.py course/malformed/04-missing-host.http --port 8080 --slow 0.2

Start your server first (`./run.sh http --port 8080 --data-dir data`). The file is sent as it is, byte for
byte: no line endings are changed. After sending, rawsend waits for the server; if nothing arrives within
--wait seconds it closes its sending side (as a client that has finished would) and waits again.

Standard library only: run it with `uv run --project course/checks python course/tools/rawsend.py` or plain python3.
"""

from __future__ import annotations

import argparse
import socket
import sys
import time


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--wait", type=float, default=2.0, help="seconds to wait for a reply before half-closing")
    ap.add_argument("--slow", type=float, default=0.0, help="send one byte every SLOW seconds (a slow client)")
    args = ap.parse_args()

    data = open(args.file, "rb").read()
    print(f"→ {len(data)} bytes from {args.file}: {data[:400]!r}{' …' if len(data) > 400 else ''}")
    start = time.monotonic()
    sock = socket.create_connection(("127.0.0.1", args.port), timeout=5)
    if args.slow:
        for i in range(len(data)):
            sock.sendall(data[i : i + 1])
            time.sleep(args.slow)
    else:
        sock.sendall(data)
    sent = time.monotonic()
    half_closed = False
    got = b""
    while True:
        sock.settimeout(args.wait)
        try:
            chunk = sock.recv(65536)
        except socket.timeout:
            if half_closed:
                print(f"… nothing more after {time.monotonic() - sent:.2f} s; giving up with the connection still open.")
                break
            print(f"… no more bytes for {args.wait:.1f} s; closing the sending side (shutdown SHUT_WR).")
            sock.shutdown(socket.SHUT_WR)
            half_closed = True
            continue
        except ConnectionResetError:
            print(f"✗ connection reset by the server after {(time.monotonic() - sent) * 1000:.0f} ms")
            break
        if not chunk:
            print(f"✓ the server closed the connection after {(time.monotonic() - sent) * 1000:.0f} ms")
            break
        got += chunk
        print(f"← {(time.monotonic() - sent) * 1000:7.1f} ms  {len(chunk)} bytes: {chunk[:2000]!r}")
    sock.close()
    print(f"total: {len(got)} bytes received, {(time.monotonic() - start):.2f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
