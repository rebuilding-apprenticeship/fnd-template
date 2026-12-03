"""Raw HTTP/1.1 over sockets, for the FND-07 and FND-08 checks.

No HTTP library: the checks write the bytes of each request themselves and parse each response by hand,
strictly, so that a framing mistake in your server shows up here instead of being smoothed over.
"""

from __future__ import annotations

import os
import re
import socket
import struct
import time
from dataclasses import dataclass
from pathlib import Path

from harness.proc import REPO, NotSetUp, Program, free_port, start_server

# Every timing check allows this much on top of the number the brief states, for slow CI machines.
# Raise it on a very slow laptop with FND_TIMING_SLACK_MS=300 (and say so in your pull request).
SLACK_MS = int(os.environ.get("FND_TIMING_SLACK_MS", "150"))

LIMITS_RE = re.compile(r"^```http-limits[ \t]*\n(.*?)^```", re.M | re.S)
LIMIT_KEYS = {
    "request-line-too-long": {400, 414},
    "headers-too-large": {400, 431},
    "body-too-large": {400, 413},
    "chunked": {411, 501, "decode"},
}

WHERE_LIMITS = "Your codes are declared in the ```http-limits block of HTTP.md (see course/briefs/FND-07.md, 'Declaring your status codes')."


class BadResponse(AssertionError):
    """The server's bytes aren't a valid HTTP/1.1 response, or didn't arrive in time."""


class Closed(BadResponse):
    """The connection closed before a complete response arrived. partial: some of a response had arrived."""

    def __init__(self, msg: str, partial: bool = True) -> None:
        super().__init__(msg)
        self.partial = partial


@dataclass
class Response:
    version: str
    status: int
    reason: str
    headers: list[tuple[str, str]]
    body: bytes
    elapsed_ms: float = 0.0  # from the last byte of the request to the last byte of the response

    def header(self, name: str) -> str | None:
        vals = [v for k, v in self.headers if k.lower() == name.lower()]
        return vals[0] if vals else None

    def all(self, name: str) -> list[str]:
        return [v for k, v in self.headers if k.lower() == name.lower()]

    @property
    def closes(self) -> bool:
        return (self.header("connection") or "").lower() == "close"

    def short(self) -> str:
        body = self.body[:120]
        more = f" … ({len(self.body)} bytes)" if len(self.body) > 120 else ""
        hdrs = "".join(f"\n    {k}: {v}" for k, v in self.headers)
        return f"{self.version} {self.status} {self.reason}{hdrs}\n    body: {body!r}{more}"


def show(raw: bytes, limit: int = 300) -> str:
    """A request as the junior would recognise it, cut short if long."""
    if len(raw) <= limit:
        return repr(raw)
    return f"{raw[:limit]!r} … ({len(raw)} bytes in all)"


def request(method: str, target: str, body: bytes = b"", headers: list[tuple[str, str]] | None = None,
            version: str = "HTTP/1.1", host: bool = True, length: bool | None = None) -> bytes:
    """The bytes of one request. Adds Host, and Content-Length when there is a body (or length=True)."""
    lines = [f"{method} {target} {version}"]
    hs = list(headers or [])
    if host and not any(k.lower() == "host" for k, _ in hs):
        hs.insert(0, ("Host", "localhost"))
    if (length is None and (body or method in ("PUT", "POST"))) or length:
        hs.append(("Content-Length", str(len(body))))
    lines += [f"{k}: {v}" for k, v in hs]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


class Conn:
    """One TCP connection to the server, with a read buffer so pipelined responses can be split."""

    def __init__(self, port: int, timeout: float = 5.0) -> None:
        self.port = port
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.timeout = timeout
        self.buf = b""
        self.eof = False
        self.sent_at = time.monotonic()

    def __enter__(self) -> "Conn":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def send(self, data: bytes) -> None:
        self.sock.sendall(data)
        self.sent_at = time.monotonic()

    def close(self, reset: bool = True) -> None:
        """reset=True: close with SO_LINGER 0, so thousands of short connections don't use up ports."""
        try:
            if reset:
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            self.sock.close()
        except OSError:
            pass

    def _fill(self, deadline: float) -> bool:
        """Read more bytes. False on end of stream. Raises BadResponse on timeout."""
        if self.eof:
            return False
        left = deadline - time.monotonic()
        if left <= 0:
            raise BadResponse("timeout")
        self.sock.settimeout(left)
        try:
            chunk = self.sock.recv(65536)
        except socket.timeout:
            raise BadResponse("timeout") from None
        except (ConnectionResetError, BrokenPipeError):
            chunk = b""
        if not chunk:
            self.eof = True
            return False
        self.buf += chunk
        return True

    def read_response(self, timeout: float | None = None, head: bool = False) -> Response:
        """Read exactly one response. Strict: status line, headers, then exactly Content-Length bytes."""
        timeout = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + timeout
        try:
            while b"\r\n\r\n" not in self.buf:
                if len(self.buf) > 64 * 1024:
                    raise BadResponse(f"the response headers go on for more than 64 KiB without a blank line: {self.buf[:200]!r}")
                if not self._fill(deadline):
                    if self.buf:
                        raise Closed(f"the connection closed in the middle of a response's headers. Received: {self.buf[:300]!r}")
                    raise Closed("the connection closed without a response", partial=False)
        except Closed:
            raise
        except BadResponse:
            got = f" Received so far: {self.buf[:300]!r}" if self.buf else " Nothing came back at all."
            raise BadResponse(f"no complete response within {timeout:.1f} s.{got}") from None
        head_bytes, self.buf = self.buf.split(b"\r\n\r\n", 1)
        lines = head_bytes.split(b"\r\n")
        m = re.fullmatch(rb"(HTTP/1\.[01]) (\d{3}) ?(.*)", lines[0])
        if not m:
            raise BadResponse(f"the status line isn't `HTTP/1.1 <3-digit code> <reason>`: {lines[0][:200]!r}")
        version, status, reason = m.group(1).decode(), int(m.group(2)), m.group(3).decode("latin-1")
        headers = []
        for line in lines[1:]:
            if b":" not in line or line[:1] in (b" ", b"\t"):
                raise BadResponse(f"a response header line isn't `Name: value`: {line[:200]!r}")
            k, v = line.split(b":", 1)
            if k != k.strip() or not k:
                raise BadResponse(f"a response header name has spaces around it: {line[:200]!r}")
            headers.append((k.decode("latin-1"), v.strip().decode("latin-1")))
        resp = Response(version, status, reason, headers, b"")
        lengths = resp.all("content-length")
        if resp.all("transfer-encoding"):
            raise BadResponse(f"the response uses Transfer-Encoding; the brief asks for Content-Length on every response.\n{resp.short()}")
        if not lengths:
            if status == 204 or 100 <= status < 200:
                lengths = ["0"]
            else:
                raise BadResponse(f"the response has no Content-Length header. Every response needs one.\n{resp.short()}")
        if len(set(lengths)) != 1 or not lengths[0].isdigit():
            raise BadResponse(f"the response's Content-Length isn't one non-negative integer: {lengths}\n{resp.short()}")
        if not resp.all("connection"):
            raise BadResponse(f"the response has no Connection header. Every response needs one (keep-alive or close).\n{resp.short()}")
        n = 0 if head else int(lengths[0])
        try:
            while len(self.buf) < n:
                if not self._fill(deadline):
                    raise Closed(f"the connection closed after {len(self.buf)} of the {n} body bytes that Content-Length promised.\n{resp.short()}")
        except Closed:
            raise
        except BadResponse:
            raise BadResponse(f"Content-Length says {n} bytes, but only {len(self.buf)} arrived within {timeout:.1f} s.\n{resp.short()}") from None
        resp.body, self.buf = self.buf[:n], self.buf[n:]
        resp.elapsed_ms = (time.monotonic() - self.sent_at) * 1000
        return resp

    def roundtrip(self, raw: bytes, timeout: float | None = None) -> Response:
        self.send(raw)
        return self.read_response(timeout)

    def closed_within(self, timeout: float) -> bool:
        """True if the server closes the connection within timeout (any bytes it sends are discarded)."""
        deadline = time.monotonic() + timeout
        try:
            while self._fill(deadline):
                pass
            return True
        except BadResponse:
            return False

    def extra_bytes(self, wait: float = 0.2) -> bytes:
        """Whatever arrives in the next `wait` seconds that isn't part of a response already read."""
        deadline = time.monotonic() + wait
        try:
            while self._fill(deadline):
                pass
        except BadResponse:
            pass
        return self.buf


# ---------------------------------------------------------------- the program


def start_http(tmp_path: Path, extra: list[str] | None = None, name: str = "http") -> tuple[int, Program]:
    port = free_port()
    data = tmp_path / f"data-{port}"
    data.mkdir()
    prog = start_server("http", ["--port", str(port), "--data-dir", str(data), *(extra or [])], port, tmp_path / f"{name}.log")
    return port, prog


def load_limits() -> dict[str, int | str]:
    """The status codes the junior declared in HTTP.md, as {limit: code}. Raises AssertionError with help."""
    path = REPO / "HTTP.md"
    if not path.exists():
        raise AssertionError("HTTP.md doesn't exist yet. FND-07 asks you to write it at the top of the repo. See course/briefs/FND-07.md.")
    m = LIMITS_RE.search(path.read_text(encoding="utf-8"))
    if not m:
        raise AssertionError("HTTP.md has no ```http-limits block, so the checks don't know which status codes you chose.\n" + WHERE_LIMITS)
    found: dict[str, int | str] = {}
    for n, line in enumerate(m.group(1).splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if "=" not in line:
            raise AssertionError(f"Line {n} of the http-limits block isn't `name = value`: {line!r}\n{WHERE_LIMITS}")
        k, v = (s.strip() for s in line.split("=", 1))
        if k not in LIMIT_KEYS:
            raise AssertionError(f"The http-limits block names {k!r}, which the checks don't know. Use: {', '.join(LIMIT_KEYS)}.")
        val: int | str = int(v) if v.isdigit() else v
        if val not in LIMIT_KEYS[k]:
            allowed = ", ".join(str(x) for x in sorted(LIMIT_KEYS[k], key=str))
            raise AssertionError(f"In HTTP.md, `{k} = {v}`, but the checks accept only: {allowed}.\n{WHERE_LIMITS}")
        found[k] = val
    missing = [k for k in LIMIT_KEYS if k not in found]
    if missing:
        raise AssertionError(f"The http-limits block in HTTP.md doesn't declare: {', '.join(missing)}.\n{WHERE_LIMITS}")
    return found


__all__ = [
    "SLACK_MS", "BadResponse", "Closed", "Conn", "NotSetUp", "Response", "load_limits", "request", "show", "start_http",
]
