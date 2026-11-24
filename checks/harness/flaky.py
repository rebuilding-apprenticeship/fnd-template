"""flaky: a fault-injecting HTTP proxy between a client and Ledgerlite (FND-11, FND-12).

It reads each request from the client (HTTP/1.1, Content-Length bodies, keep-alive), decides what to do
with it, and records what it did. The faults:

  pass         forward the request, return the server's response
  drop-before  close the client's connection (a reset) without forwarding: the server never sees it
  drop-after   forward, read the server's whole response, then reset the client's connection without
               sending it: the server has applied the request, the client can't know
  503          answer 503 `unavailable` itself, without forwarding (no Retry-After)
  429          answer 429 `rate_limited` itself, with `Retry-After: 1`, without forwarding
  slow         forward, then hold the response for `slow_ms` (300 ms) before sending it
  504-after    forward, then answer 504 `deadline_exceeded` instead of the server's response: applied,
               but the client is told the server gave up

Each forwarded request goes to the server on a new connection with `Connection: close`. Every request the
client sends is recorded as an Event, with the Idempotency-Key it carried, so the checks can see each retry.

    with Flaky(server_port, rate=0.3, seed=1) as proxy:      # 30% of requests get a fault
        ... point the client at proxy.port ...
    with Flaky(server_port, script=["503", "503"]) as proxy:  # the first two requests get 503, then pass
"""

from __future__ import annotations

import json
import random
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from harness.http import BadResponse, Conn

FAULTS = ("pass", "drop-before", "drop-after", "503", "429", "slow", "504-after")
# The mix of faults at a given rate: weights out of 30, so rate=0.3 gives these as percentages.
DEFAULT_MIX = {"drop-before": 7, "drop-after": 8, "503": 6, "429": 2, "slow": 3, "504-after": 4}
MAX_HEAD = 64 * 1024
MAX_BODY = 1024 * 1024


@dataclass
class Event:
    t: float  # time.monotonic() when the request had fully arrived
    method: str
    path: str
    key: str | None  # Idempotency-Key
    body: bytes
    fault: str
    upstream: int | None = None  # the server's status, if the request was forwarded and answered
    client_id: str | None = None

    def json(self) -> object:
        try:
            return json.loads(self.body)
        except ValueError:
            return None


def _reset(sock: socket.socket) -> None:
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()
    except OSError:
        pass


def _synthetic(status: int, reason: str, code: str, message: str, keep: bool, extra: list[tuple[str, str]] = ()) -> bytes:
    body = json.dumps({"error": {"code": code, "message": f"flaky: {message}"}}).encode()
    lines = [f"HTTP/1.1 {status} {reason}", "Content-Type: application/json", f"Content-Length: {len(body)}",
             f"Connection: {'keep-alive' if keep else 'close'}", *[f"{k}: {v}" for k, v in extra]]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


class Flaky:
    def __init__(self, upstream_port: int, rate: float = 0.0, seed: int | None = None, script: list[str] | None = None,
                 decide: Callable[[Event], str] | None = None, mix: dict[str, int] | None = None, slow_ms: int = 300,
                 retry_after: str = "1", listen_port: int = 0) -> None:
        self.upstream_port = upstream_port
        self.rate, self.mix = rate, mix or DEFAULT_MIX
        self.rng = random.Random(seed)
        self.script = list(script or [])
        self.decide_fn = decide
        self.slow_ms, self.retry_after = slow_ms, retry_after
        self.events: list[Event] = []
        self.lock = threading.Lock()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", listen_port))
        self.sock.listen(512)
        self.port = self.sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.closed = False
        self.clients: set[socket.socket] = set()
        threading.Thread(target=self._accept, daemon=True, name="flaky-accept").start()

    def __enter__(self) -> "Flaky":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass
        with self.lock:
            for c in list(self.clients):
                _reset(c)

    # -------------------------------------------------------------- what happened

    def snapshot(self) -> list[Event]:
        with self.lock:
            return list(self.events)

    def by_key(self) -> dict[str, list[Event]]:
        out: dict[str, list[Event]] = {}
        for e in self.snapshot():
            if e.key is not None:
                out.setdefault(e.key, []).append(e)
        return out

    def summary(self, events: list[Event] | None = None, limit: int = 12) -> str:
        events = self.snapshot() if events is None else events
        if not events:
            return "    (no requests reached the proxy)"
        t0 = events[0].t
        rows = [f"    +{(e.t - t0) * 1000:7.0f} ms  {e.method} {e.path}  key={e.key!r}  fault={e.fault}"
                + (f"  server said {e.upstream}" if e.upstream else "") for e in events[:limit]]
        if len(events) > limit:
            rows.append(f"    … {len(events) - limit} more")
        return "\n".join(rows)

    # -------------------------------------------------------------- the proxy

    def _choose(self, ev: Event) -> str:
        if self.decide_fn is not None:
            return self.decide_fn(ev)
        with self.lock:
            if self.script:
                return self.script.pop(0)
            if self.rate and self.rng.random() < self.rate:
                faults, weights = zip(*self.mix.items())
                return self.rng.choices(faults, weights)[0]
        return "pass"

    def _accept(self) -> None:
        while not self.closed:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            with self.lock:
                self.clients.add(c)
            threading.Thread(target=self._serve, args=(c,), daemon=True, name="flaky-conn").start()

    def _read_request(self, c: socket.socket, buf: bytearray) -> tuple[bytes, bytes, list[tuple[str, str]], str] | None:
        """(request line, body, headers, raw head) or None at EOF/garbage."""
        while b"\r\n\r\n" not in buf:
            if len(buf) > MAX_HEAD:
                return None
            chunk = c.recv(65536)
            if not chunk:
                return None
            buf += chunk
        head, _, rest = bytes(buf).partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = []
        for line in lines[1:]:
            k, sep, v = line.partition(":")
            if not sep:
                return None
            headers.append((k.strip(), v.strip()))
        n = 0
        for k, v in headers:
            if k.lower() == "content-length":
                if not v.isdigit() or int(v) > MAX_BODY:
                    return None
                n = int(v)
            if k.lower() == "transfer-encoding":
                return None  # the API uses Content-Length; flaky doesn't speak chunked
        while len(rest) < n:
            chunk = c.recv(65536)
            if not chunk:
                return None
            rest += chunk
        del buf[:]
        buf += rest[n:]
        return lines[0].encode("latin-1"), rest[:n], headers, head.decode("latin-1")

    def _serve(self, c: socket.socket) -> None:
        c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        buf = bytearray()
        try:
            while not self.closed:
                got = self._read_request(c, buf)
                if got is None:
                    break
                line, body, headers, _ = got
                parts = line.decode("latin-1").split(" ")
                method, path, version = (parts + ["", "", ""])[:3]
                hmap = {k.lower(): v for k, v in headers}
                conn_tokens = {t.strip().lower() for t in hmap.get("connection", "").split(",")}
                keep = "keep-alive" in conn_tokens if version == "HTTP/1.0" else "close" not in conn_tokens
                ev = Event(time.monotonic(), method, path, hmap.get("idempotency-key"), body, "pass",
                           client_id=hmap.get("x-client-id"))
                ev.fault = self._choose(ev)
                with self.lock:
                    self.events.append(ev)
                if ev.fault == "drop-before":
                    _reset(c)
                    return
                if ev.fault == "503":
                    c.sendall(_synthetic(503, "Service Unavailable", "unavailable", "injected 503", keep))
                    if not keep:
                        break
                    continue
                if ev.fault == "429":
                    c.sendall(_synthetic(429, "Too Many Requests", "rate_limited", "injected 429", keep,
                                         [("Retry-After", self.retry_after)]))
                    if not keep:
                        break
                    continue
                forwarded = self._forward(line, headers, body)
                if forwarded is None:  # the server is down or broke the connection: so does the proxy
                    _reset(c)
                    return
                status, reason, rheaders, rbody = forwarded
                ev.upstream = status
                if ev.fault == "drop-after":
                    _reset(c)
                    return
                if ev.fault == "504-after":
                    c.sendall(_synthetic(504, "Gateway Timeout", "deadline_exceeded", "injected 504 after the server answered", keep))
                    if not keep:
                        break
                    continue
                if ev.fault == "slow":
                    time.sleep(self.slow_ms / 1000)
                out = [f"HTTP/1.1 {status} {reason}"] + [f"{k}: {v}" for k, v in rheaders
                                                         if k.lower() not in ("content-length", "connection")]
                out += [f"Content-Length: {len(rbody)}", f"Connection: {'keep-alive' if keep else 'close'}"]
                c.sendall(("\r\n".join(out) + "\r\n\r\n").encode("latin-1") + rbody)
                if not keep:
                    break
        except OSError:
            pass
        finally:
            with self.lock:
                self.clients.discard(c)
            try:
                c.close()
            except OSError:
                pass

    def _forward(self, line: bytes, headers: list[tuple[str, str]], body: bytes):
        hs = [(k, v) for k, v in headers if k.lower() not in ("connection", "content-length", "keep-alive")]
        hs += [("Content-Length", str(len(body))), ("Connection", "close")]
        raw = line + b"\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hs).encode("latin-1") + b"\r\n" + body
        try:
            up = Conn(self.upstream_port, timeout=30)
        except OSError:
            return None
        try:
            up.send(raw)
            resp = up.read_response(30)
        except (BadResponse, OSError):
            return None
        finally:
            up.close()
        return resp.status, resp.reason, resp.headers, resp.body


__all__ = ["DEFAULT_MIX", "FAULTS", "Event", "Flaky"]
