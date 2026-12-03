"""FND-07 · HTTP from a raw socket.

The checks start `./run.sh http --port <n> --data-dir <dir>` and speak HTTP/1.1 to it over plain
sockets. They write every request byte by hand and parse every response strictly: a status line,
headers, exactly one Content-Length, a Connection header, then exactly that many body bytes.

They verify: the four routes; Content-Length bodies, including binary and empty ones; keep-alive,
`Connection: close` and HTTP/1.0; pipelining; requests split across many writes; the three size limits
at their boundaries, answered with the codes you declared in HTTP.md; chunked requests refused with
your declared code; the twelve files in course/malformed/ answered without a crash, a hang or a 5xx; slow
clients not stalling anyone else; garbage not killing the server; and two real clients (Python's
http.client, and curl if you have it).

What they cannot judge (your reviewer will): the reasoning behind your status codes, whether your
predictions in HTTP.md were right before you ran them, or whether your memory per connection is
bounded by design rather than by luck.
"""

from __future__ import annotations

import http.client
import random
import shutil
import socket
import subprocess
import threading
import time

import pytest

from harness.http import SLACK_MS, BadResponse, Closed, Conn, request, show
from harness.proc import REPO

WHERE = "See course/briefs/FND-07.md for the routes and the framing rules."
MALFORMED = sorted((REPO / "course" / "malformed").glob("*.http"))
KIB, MIB = 1024, 1024 * 1024


def _fail(msg: str, prog=None) -> None:
    tail = f"\n\nLast lines of your server's output:\n{prog.log_tail(12)}" if prog is not None else ""
    pytest.fail(msg + tail, pytrace=False)


def _rt(conn: Conn, raw: bytes, prog, what: str, timeout: float = 5.0):
    """Send one request and read one response, failing clearly if the response is broken."""
    try:
        return conn.roundtrip(raw, timeout)
    except (BadResponse, OSError) as e:
        _fail(f"{what}\nSent: {show(raw)}\nExpected a complete HTTP/1.1 response, but {e}\n\n{WHERE}", prog)


def _expect(resp, statuses, what: str, raw: bytes, prog, body: bytes | None = None) -> None:
    if isinstance(statuses, int):
        statuses = {statuses}
    if resp.status not in statuses:
        _fail(f"{what}\nSent: {show(raw)}\nExpected status {' or '.join(map(str, sorted(statuses)))}, got:\n  {resp.short()}\n\n{WHERE}", prog)
    if body is not None and resp.body != body:
        _fail(f"{what}\nSent: {show(raw)}\nExpected the body {show(body, 120)}, got {show(resp.body, 120)}.\n\n{WHERE}", prog)


def _alive(prog, after: str) -> None:
    time.sleep(0.05)
    if not prog.alive:
        _fail(f"Your server exited {after}. A bad request must never take the server down.", prog)


def _put(conn, key, value, prog):
    raw = request("PUT", f"/kv/{key}", value)
    resp = _rt(conn, raw, prog, f"PUT a value for {key!r}.")
    _expect(resp, {200, 201, 204}, f"PUT /kv/{key} should store the body.", raw, prog)
    return resp


# ---------------------------------------------------------------- HTTP.md


def test_http_md(limits):
    text = (REPO / "HTTP.md").read_text(encoding="utf-8")
    missing = [p.stem for p in MALFORMED if p.stem not in text and p.stem[:2] + "-" not in text]
    assert not missing, (
        "HTTP.md should say, for each file in course/malformed/, what you predicted your server would do and what it "
        f"actually did. These files aren't mentioned (by name, e.g. `{MALFORMED[0].stem}`): {', '.join(missing)}."
    )
    low = text.lower()
    assert "predict" in low and ("actual" in low or "result" in low), (
        "HTTP.md should hold your predictions (written before you ran the files) and the actual results. "
        "The checks found no 'prediction' and 'actual'/'result' wording in it."
    )


# ---------------------------------------------------------------- routes


def test_routes(server):
    port, prog = server
    with Conn(port) as c:
        value = b"hello, world"
        resp = _put(c, "greeting", value, prog)
        raw = request("GET", "/kv/greeting")
        _expect(_rt(c, raw, prog, "GET a key that was just PUT."), 200, "GET /kv/greeting should return the stored value.", raw, prog, value)

        _put(c, "greeting", b"replaced", prog)
        _expect(_rt(c, raw, prog, "GET after overwriting."), 200, "GET should return the newer value after a second PUT.", raw, prog, b"replaced")

        binary = bytes(range(256)) + b"\r\n\r\nGET / HTTP/1.1\r\n\x00"
        _put(c, "binary", binary, prog)
        raw = request("GET", "/kv/binary")
        _expect(_rt(c, raw, prog, "GET a binary value."), 200, "A value is any bytes, including CR, LF and NUL; GET must return them exactly.", raw, prog, binary)

        _put(c, "empty", b"", prog)
        raw = request("GET", "/kv/empty")
        _expect(_rt(c, raw, prog, "GET an empty value."), 200, "An empty value (PUT with Content-Length: 0) exists and is empty.", raw, prog, b"")

        raw = request("GET", "/kv/never-set")
        _expect(_rt(c, raw, prog, "GET a missing key."), 404, "GET of a key that was never set is 404.", raw, prog)

        raw = request("DELETE", "/kv/greeting")
        _expect(_rt(c, raw, prog, "DELETE an existing key."), {200, 204}, "DELETE of an existing key succeeds.", raw, prog)
        raw = request("GET", "/kv/greeting")
        _expect(_rt(c, raw, prog, "GET after DELETE."), 404, "After DELETE, GET is 404.", raw, prog)
        raw = request("DELETE", "/kv/greeting")
        _expect(_rt(c, raw, prog, "DELETE a missing key."), 404, "DELETE of a key that doesn't exist is 404.", raw, prog)


def test_prefix_listing(server):
    port, prog = server
    with Conn(port) as c:
        for k in ("app.2", "app.1", "apple", "b.1"):
            _put(c, k, b"x", prog)
        cases = [("app.", b"app.1\napp.2\n"), ("app", b"app.1\napp.2\napple\n"), ("zzz", b""), ("", b"app.1\napp.2\napple\nb.1\n")]
        for prefix, want in cases:
            raw = request("GET", f"/kv?prefix={prefix}")
            _expect(_rt(c, raw, prog, f"List keys with prefix {prefix!r}."), 200,
                    f"GET /kv?prefix={prefix} lists the matching keys, sorted, one per line, each ending in \\n.", raw, prog, want)
        raw = request("GET", "/kv")
        _expect(_rt(c, raw, prog, "List all keys."), 200, "GET /kv with no query lists every key.", raw, prog, b"app.1\napp.2\napple\nb.1\n")


def test_unknown_routes_and_methods(server):
    port, prog = server
    with Conn(port) as c:
        raw = request("GET", "/nope")
        _expect(_rt(c, raw, prog, "GET a path that doesn't exist."), 404, "A path with no route is 404.", raw, prog)
    with Conn(port) as c:
        raw = request("POST", "/kv/x", b"v")
        resp = _rt(c, raw, prog, "POST to /kv/{key}, which has no POST.")
        _expect(resp, 405, "A known path with a method it doesn't support is 405 Method Not Allowed.", raw, prog)
        if not resp.header("allow"):
            _fail(f"A 405 response must say which methods the path does support, in an Allow header (RFC 9110 §15.5.6).\nGot:\n  {resp.short()}", prog)
    with Conn(port) as c:
        raw = request("BREW", "/kv/x")
        resp = _rt(c, raw, prog, "An unknown method.")
        _expect(resp, {405, 501}, "A method the server doesn't know is 405 or 501, never a 5xx crash.", raw, prog)


# ---------------------------------------------------------------- connections


def test_keep_alive(server):
    port, prog = server
    with Conn(port) as c:
        for i in range(50):
            raw = request("PUT", f"/kv/ka-{i}", f"v{i}".encode())
            resp = _rt(c, raw, prog, f"Request {i + 1} of 50 on one connection.")
            if resp.closes:
                _fail(f"Request {i + 1} of 50 on one HTTP/1.1 connection got `Connection: close`. HTTP/1.1 keeps the "
                      f"connection open unless the client asks otherwise.\n  {resp.short()}", prog)
            raw = request("GET", f"/kv/ka-{i}")
            _expect(_rt(c, raw, prog, f"GET {i + 1} of 50 on one connection."), 200, "Keep-alive: every request on the connection gets its own response.", raw, prog, f"v{i}".encode())
            if (h := (resp.header("connection") or "").lower()) != "keep-alive":
                _fail(f"A response that keeps the connection open should say `Connection: keep-alive`; this one says {h!r}.", prog)


def test_connection_close_and_http10(server):
    port, prog = server
    with Conn(port) as c:
        raw = request("GET", "/kv/missing", headers=[("Connection", "close")])
        resp = _rt(c, raw, prog, "A request with `Connection: close`.")
        if not resp.closes:
            _fail(f"The client sent `Connection: close`, so the response should say `Connection: close` too.\n  {resp.short()}", prog)
        if not c.closed_within(2):
            _fail("After answering a `Connection: close` request, the server should close the connection. It was still open 2 s later.", prog)
    with Conn(port) as c:
        raw = request("GET", "/kv/missing", version="HTTP/1.0", host=False)
        resp = _rt(c, raw, prog, "An HTTP/1.0 request with no Connection header.")
        _expect(resp, 404, "HTTP/1.0 requests are still answered (and HTTP/1.0 doesn't require Host).", raw, prog)
        if not resp.closes or not c.closed_within(2):
            _fail("HTTP/1.0 without `Connection: keep-alive` means one request per connection: answer with "
                  f"`Connection: close`, then close.\n  {resp.short()}", prog)


def test_pipelining(server):
    port, prog = server
    with Conn(port) as c:
        batch = request("PUT", "/kv/p1", b"one") + request("GET", "/kv/p1") + request("GET", "/kv/p-missing") + request("DELETE", "/kv/p1")
        c.send(batch)
        try:
            got = [c.read_response() for _ in range(4)]
        except BadResponse as e:
            _fail(f"Four requests arrived in one write (pipelining): PUT, GET, GET of a missing key, DELETE.\n"
                  f"Expected four responses in order, but {e}\n\nOne read() can hold several requests, or part of one. {WHERE}", prog)
        codes = [r.status for r in got]
        ok = codes[0] in (200, 201, 204) and codes[1:3] == [200, 404] and codes[3] in (200, 204) and got[1].body == b"one"
        if not ok:
            _fail(f"Pipelined PUT, GET, GET-missing, DELETE: expected a PUT success, then 200 'one', 404, and a DELETE success, "
                  f"in that order. Got: {codes}, GET body {got[1].body!r}.", prog)
        c.send(b"".join(request("GET", f"/kv/p-{i}") for i in range(30)))
        try:
            n = sum(1 for _ in range(30) if c.read_response().status == 404)
        except BadResponse as e:
            _fail(f"30 pipelined GETs in one write: expected 30 responses, but {e}", prog)
        assert n == 30, f"30 pipelined GETs of missing keys should give 30 × 404; {n} were 404."


def test_requests_split_across_writes(server):
    port, prog = server
    with Conn(port) as c:
        raw = request("PUT", "/kv/split", b"0123456789" * 10)
        for i in range(len(raw)):
            c.send(raw[i : i + 1])
            if i % 16 == 0:
                time.sleep(0.002)
        try:
            resp = c.read_response()
        except BadResponse as e:
            _fail(f"A PUT sent one byte per write. Expected a response once the last byte arrived, but {e}\n\n"
                  "A request can arrive in any number of pieces: one read() is not one request.", prog)
        _expect(resp, {200, 201, 204}, "A PUT that arrived one byte at a time.", raw, prog)
        head, body = raw.split(b"\r\n\r\n", 1)
        c.send(head + b"\r\n\r\n" + body[:37])
        time.sleep(0.3)
        c.send(body[37:])
        resp = _rt(c, b"", prog, "The rest of a body, 300 ms after its first part.")
        _expect(resp, {200, 201, 204}, "A PUT whose body arrived in two parts, 300 ms apart.", raw, prog)
        raw = request("GET", "/kv/split")
        _expect(_rt(c, raw, prog, "GET the split value."), 200, "The value stored from a split request must be complete.", raw, prog, b"0123456789" * 10)


# ---------------------------------------------------------------- limits


def _limit_response(port, raw: bytes, code: int, what: str, prog) -> None:
    with Conn(port) as c:
        try:
            c.send(raw)
        except OSError:
            pass  # the server may close before reading everything; the response should still be there
        try:
            resp = c.read_response(5)
        except BadResponse as e:
            hint = ("\n\nIf your server sends the response and closes at once while the client is still sending, the "
                    "client's OS can discard the response (a TCP reset). Close the sending side first, then read and "
                    "discard for a moment before closing: a 'lingering close', RFC 9112 §9.6."
                    if isinstance(e, Closed) else "")
            _fail(f"{what}\nSent: {show(raw, 160)}\nExpected your declared status {code}, but {e}{hint}", prog)
        if resp.status != code:
            _fail(f"{what}\nExpected your declared status {code} (from HTTP.md), got:\n  {resp.short()}", prog)
        if not resp.closes:
            _fail(f"{what}\nAfter refusing a request for its size, the rest of the stream can't be trusted: answer with "
                  f"`Connection: close` and close.\nGot:\n  {resp.short()}", prog)
        if not c.closed_within(3):
            _fail(f"{what}\nThe response said `Connection: close`, but the connection was still open 3 s later.", prog)
    _alive(prog, f"after: {what}")


def test_request_line_limit(server, limits):
    port, prog = server
    base = len("GET /kv?prefix= HTTP/1.1")
    ok = f"GET /kv?prefix={'a' * (8192 - base)} HTTP/1.1".encode()
    assert len(ok) == 8192
    with Conn(port) as c:
        raw = ok + b"\r\nHost: localhost\r\n\r\n"
        _expect(_rt(c, raw, prog, "A request line of exactly 8192 bytes (8 KiB, not counting CRLF)."), 200,
                "A request line of exactly 8 KiB is within the limit, so it is served normally.", raw, prog, b"")
    too_long = f"GET /kv?prefix={'a' * (8193 - base)} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
    _limit_response(port, too_long, limits["request-line-too-long"], "A request line of 8193 bytes, one over the 8 KiB limit.", prog)
    _limit_response(port, b"GET /kv?prefix=" + b"a" * 100_000, limits["request-line-too-long"],
                    "100 KB of request line with no line ending yet: refuse it without waiting for the end.", prog)


def _headers_of(total: int) -> list[tuple[str, str]]:
    """Header lines whose bytes (each line plus its CRLF, Host included) add up to exactly `total`."""
    hs = [("Host", "localhost")]
    used = len("Host: localhost\r\n")
    i = 0
    while total - used > 0:
        room = total - used
        name = f"X-Fill-{i:03d}"
        overhead = len(name) + 4  # ": " and CRLF
        n = min(1000, room - overhead)
        if n < 1:  # the remainder is too short for a line: lengthen the previous one instead
            k, v = hs[-1]
            hs[-1] = (k, v + "y" * room)
            break
        hs.append((name, "y" * n))
        used += overhead + n
        i += 1
    return hs


def test_header_limit(server, limits):
    port, prog = server
    with Conn(port) as c:
        hs = _headers_of(32 * KIB - 2)
        raw = request("GET", "/kv/hdr", headers=hs)
        _expect(_rt(c, raw, prog, "Headers totalling 32766 bytes (just under 32 KiB, so within it even if you count the blank line)."), 404,
                "Headers within the 32 KiB limit are fine: this GET of a missing key should be 404.", raw, prog)
    raw = request("GET", "/kv/hdr", headers=_headers_of(32 * KIB + 1))
    _limit_response(port, raw, limits["headers-too-large"], "Headers totalling 32769 bytes, over the 32 KiB limit.", prog)
    _limit_response(port, b"GET /kv/hdr HTTP/1.1\r\nHost: localhost\r\nX-Endless: " + b"z" * 200_000, limits["headers-too-large"],
                    "One header line that goes on for 200 KB: refuse it without waiting for the end of the headers.", prog)


def test_body_limit(server, limits):
    port, prog = server
    value = bytes(random.Random(7).getrandbits(8) for _ in range(MIB))
    with Conn(port, timeout=15) as c:
        raw = request("PUT", "/kv/big", value)
        resp = _rt(c, raw, prog, "PUT a body of exactly 1 MiB.", timeout=15)
        _expect(resp, {200, 201, 204}, "A body of exactly 1 MiB is within the limit, so it is stored.", raw, prog)
        raw = request("GET", "/kv/big")
        resp = _rt(c, raw, prog, "GET the 1 MiB value.", timeout=15)
        if resp.status != 200 or resp.body != value:
            _fail(f"GET /kv/big should return the 1 MiB value exactly. Got status {resp.status} with {len(resp.body)} bytes"
                  f"{' (different bytes)' if len(resp.body) == MIB else ''}.", prog)
    head = f"PUT /kv/too-big HTTP/1.1\r\nHost: localhost\r\nContent-Length: {MIB + 1}\r\n\r\n".encode()
    _limit_response(port, head, limits["body-too-large"],
                    "Headers declaring a body of 1 MiB + 1 byte (the body itself is not sent): refuse it from Content-Length, before reading the body.", prog)


def test_chunked_rejected(server, limits):
    port, prog = server
    if limits["chunked"] == "decode":
        pytest.skip("HTTP.md says you decode chunked bodies (the harder variant). The checks don't test that; your reviewer will.")
    raw = b"PUT /kv/chunky HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"
    _limit_response(port, raw, limits["chunked"], "A PUT with `Transfer-Encoding: chunked`.", prog)
    with Conn(port) as c:
        raw = request("GET", "/kv/chunky")
        _expect(_rt(c, raw, prog, "GET after a refused chunked PUT."), 404, "A refused request must not have stored anything.", raw, prog)


# ---------------------------------------------------------------- course/malformed/

# Accepting these as if they were fine is how request smuggling starts, so they must not get a 2xx.
NEVER_2XX = {"01", "02", "07", "08", "09", "10", "11"}


@pytest.mark.parametrize("path", MALFORMED, ids=[p.stem for p in MALFORMED])
def test_malformed(server, limits, path):
    port, prog = server
    raw = path.read_bytes()
    num = path.stem[:2]
    resp = None
    with Conn(port) as c:
        c.send(raw)
        try:
            resp = c.read_response(2)
        except Closed as e:
            if e.partial:
                _fail(f"course/malformed/{path.name}: {e}", prog)
        except BadResponse:  # no answer yet: the server may be waiting for more bytes
            try:
                c.sock.shutdown(socket.SHUT_WR)  # as a client that has finished sending would
            except OSError:
                pass
            try:
                resp = c.read_response(3)
            except Closed as e:
                if e.partial:
                    _fail(f"course/malformed/{path.name}: {e}", prog)
            except BadResponse as e:
                _fail(f"course/malformed/{path.name}: no response within 2 s, and none within 3 s more after the client "
                      f"closed its sending side ({e}). The server is stuck on this request.\n"
                      f"Try it: python run.py rawsend course/malformed/{path.name}", prog)
        if resp is not None:
            if resp.status >= 500 and resp.status not in (501, 505):
                _fail(f"course/malformed/{path.name} got {resp.status}. A malformed request is the client's fault: a 4xx, not a "
                      f"server error.\n  {resp.short()}", prog)
            decoded = num == "01" and limits["chunked"] == "decode" and resp.closes
            if 200 <= resp.status < 300 and num in NEVER_2XX and not decoded:
                _fail(f"course/malformed/{path.name} was accepted with {resp.status}. Accepting this request as if it were "
                      f"well-formed is how request smuggling and truncated data start. What does RFC 9112 say?\n  {resp.short()}", prog)
    _alive(prog, f"after course/malformed/{path.name}")
    with Conn(port) as c:
        raw2 = request("GET", f"/kv/malformed-{num}")
        resp2 = _rt(c, raw2, prog, f"A normal request after course/malformed/{path.name}.")
        if num == "07" and resp2.status != 404:
            _fail("course/malformed/07 declares 100 bytes and sends 10, then the client stops. Those 10 bytes must not be stored as the value.", prog)
        if resp2.status not in (200, 404):
            _fail(f"After course/malformed/{path.name}, a normal GET should still work (200 or 404). Got:\n  {resp2.short()}", prog)


# ---------------------------------------------------------------- isolation and robustness


def test_slow_clients_dont_block_others(server):
    port, prog = server
    slow_req = [request("GET", f"/kv/slow-{i}") for i in range(8)]
    results: dict[int, object] = {}
    stop = threading.Event()

    def slow(i: int) -> None:
        try:
            with Conn(port, timeout=20) as c:
                for b in range(len(slow_req[i])):
                    if stop.is_set():
                        return
                    c.send(slow_req[i][b : b + 1])
                    time.sleep(0.05)
                results[i] = c.read_response(5).status
        except (BadResponse, OSError) as e:
            results[i] = e

    stalled = []
    for _ in range(6):  # half a request, then silence
        c = Conn(port)
        c.send(b"PUT /kv/stalled HTTP/1.1\r\nHost: localhost\r\nContent-Le")
        stalled.append(c)
    body_stall = Conn(port)
    body_stall.send(b"PUT /kv/stalled HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1000\r\n\r\nonly part of the body")
    stalled.append(body_stall)
    threads = [threading.Thread(target=slow, args=(i,), daemon=True) for i in range(8)]
    for t in threads:
        t.start()
    try:
        time.sleep(0.2)
        worst = 0.0
        t_end = time.monotonic() + 2.0
        n = 0
        while time.monotonic() < t_end or n < 20:
            with Conn(port) as c:
                raw = request("PUT", f"/kv/fast-{n}", b"quick")
                t0 = time.monotonic()
                try:
                    resp = c.roundtrip(raw, 2)
                except (BadResponse, OSError) as e:
                    _fail(f"While 8 clients trickle requests at one byte per 50 ms and 7 more sent half a request and went "
                          f"quiet, a normal client's PUT got no response: {e}.\nOne slow client must never stall the others.", prog)
                worst = max(worst, time.monotonic() - t0)
                if resp.status not in (200, 201, 204):
                    _fail(f"A normal PUT next to slow clients got {resp.status}.\n  {resp.short()}", prog)
            n += 1
        limit = 0.5 + SLACK_MS / 1000
        if worst > limit:
            _fail(f"With slow clients connected, the slowest of {n} normal requests took {worst * 1000:.0f} ms (limit "
                  f"{limit * 1000:.0f} ms). The slow clients are holding up everyone else.", prog)
        for t in threads:
            t.join(10)
        bad = {i: r for i, r in results.items() if r != 404}
        if len(results) < 8 or bad:
            _fail(f"Each slow client sent a whole GET of a missing key at one byte per 50 ms, and should get a 404 at the end. "
                  f"Results: {results}", prog)
    finally:
        stop.set()
        for c in stalled:
            c.close()
    _alive(prog, "after the slow-client test")


def test_survives_garbage(server):
    port, prog = server
    rnd = random.Random(42)
    starts = [b"", b"GET ", b"PUT /kv/x HTTP/1.1\r\n", b"PUT /kv/x HTTP/1.1\r\nHost: a\r\nContent-Length: 10\r\n\r\nabc",
              b"\r\n\r\n\r\n", b"GET /kv/x HTTP/1.1\r\nHost: a\r\n" + b"\x00\xff" * 50 + b"\r\n\r\n"]
    for i in range(60):
        try:
            c = Conn(port, timeout=1)
            c.send(rnd.choice(starts) + rnd.randbytes(rnd.randint(0, 3000)))
            if i % 3 == 0:
                c.extra_bytes(0.05)
            c.close(reset=i % 2 == 0)
        except OSError:
            pass
        if not prog.alive:
            _fail(f"Your server exited after garbage connection {i + 1} of 60 (random bytes, half-sent requests, "
                  "abrupt disconnects). It must survive anything a client sends.", prog)
    _alive(prog, "after 60 connections of garbage")
    with Conn(port) as c:
        _put(c, "after-garbage", b"fine", prog)
        raw = request("GET", "/kv/after-garbage")
        _expect(_rt(c, raw, prog, "A normal request after garbage."), 200, "The server still works after garbage.", raw, prog, b"fine")


def test_many_clients_at_once(server):
    port, prog = server
    errors: list[str] = []

    def client(i: int) -> None:
        try:
            with Conn(port, timeout=10) as c:
                for j in range(25):
                    v = f"client {i} value {j}".encode()
                    if c.roundtrip(request("PUT", f"/kv/mc-{i}", v)).status not in (200, 201, 204):
                        errors.append(f"client {i}: PUT {j} failed")
                        return
                    r = c.roundtrip(request("GET", f"/kv/mc-{i}"))
                    if r.status != 200 or r.body != v:
                        errors.append(f"client {i}: GET {j} returned {r.status} {r.body[:60]!r}, expected {v!r}")
                        return
        except (BadResponse, OSError) as e:
            errors.append(f"client {i}: {e}")

    threads = [threading.Thread(target=client, args=(i,)) for i in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    if errors:
        _fail(f"40 keep-alive clients at once, 25 PUT+GET rounds each, each on its own key. {len(errors)} went wrong:\n"
              + "\n".join(errors[:8]), prog)


def test_real_clients(server):
    port, prog = server
    h = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        h.request("PUT", "/kv/real", body=b"from http.client")
        r = h.getresponse()
        r.read()
        h.request("GET", "/kv/real")
        r = h.getresponse()
        body = r.read()
        if r.status != 200 or body != b"from http.client":
            _fail(f"Python's http.client (keep-alive, PUT then GET) got {r.status} {body!r}.", prog)
    except (OSError, http.client.HTTPException) as e:
        _fail(f"Python's http.client couldn't talk to your server: {e!r}", prog)
    finally:
        h.close()
    curl = shutil.which("curl")
    if not curl:
        return
    out = subprocess.run([curl, "-s", "-S", "-i", "--max-time", "5", "-X", "PUT", "--data-binary", "from curl",
                          f"http://127.0.0.1:{port}/kv/curl", "--next", "-s", "-S", f"http://127.0.0.1:{port}/kv/curl"],
                         capture_output=True, timeout=15)
    if out.returncode != 0 or not out.stdout.endswith(b"from curl"):
        _fail(f"curl (PUT then GET on one connection) didn't get the value back.\ncurl exit {out.returncode}, "
              f"stderr {out.stderr[:300]!r}\nstdout ends {out.stdout[-300:]!r}", prog)
