"""Ledgerlite over HTTP, for the FND-10 to FND-12 checks and course/tools/replay.py.

`./run.sh ledgerlite --port <n> --data-dir <dir> [flags]` with DATABASE_URL set, after `./run.sh migrate`.
The API is course/briefs/LEDGERLITE-API.md. Requests are written and responses parsed by harness/http.py, strictly,
on keep-alive connections that are reused (thousands of short connections would use up local ports).

Every request carries an X-Client-Id that changes every few requests, so that the checks' own traffic never
runs into your FND-12 rate limit except where a check means it to.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from harness.http import BadResponse, Conn, request
from harness.proc import REPO, NotSetUp, Program, free_port, start_server

WHERE_API = "The API contract is course/briefs/LEDGERLITE-API.md."
CONFIG = REPO / "ledgerlite.json"


class ApiProblem(AssertionError):
    """The server's answer broke the API contract, or didn't come."""


def start_ledgerlite(tmp_path: Path, db_url: str, extra: list[str] | None = None, name: str = "ledgerlite",
                     data_dir: Path | None = None, port: int | None = None) -> tuple[int, Program]:
    """Start `./run.sh ledgerlite`. Raises NotSetUp or AssertionError (with the server's output) if it won't start."""
    port = port or free_port()
    data = data_dir or tmp_path / f"{name}-data"
    data.mkdir(parents=True, exist_ok=True)
    prog = start_server("ledgerlite", ["--port", str(port), "--data-dir", str(data), *(extra or [])], port,
                        tmp_path / f"{name}.log", env={"DATABASE_URL": db_url})
    return port, prog


def rate_limit() -> tuple[int, int] | None:
    """(requests, window_ms) from ledgerlite.json, or None if it's missing or unreadable."""
    try:
        cfg = json.loads(CONFIG.read_text())["rate_limit"]
        return int(cfg["requests"]), int(cfg["window_ms"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def rotate_every() -> int:
    rl = rate_limit()
    return max(1, min(40, (rl[0] // 2) if rl else 40))


@dataclass
class Reply:
    status: int
    body: object  # parsed JSON, or None if the body isn't JSON
    raw: bytes
    headers: list[tuple[str, str]]
    elapsed_ms: float
    what: str  # the request, for messages

    def header(self, name: str) -> str | None:
        vals = [v for k, v in self.headers if k.lower() == name.lower()]
        return vals[0] if vals else None

    @property
    def code(self) -> str | None:
        """The error code, if the body has the API's error shape."""
        if isinstance(self.body, dict) and isinstance(self.body.get("error"), dict):
            c = self.body["error"].get("code")
            return c if isinstance(c, str) else None
        return None

    def show(self) -> str:
        body = self.raw[:300].decode("utf-8", "replace")
        return f"{self.what} → {self.status} {body}"


class Api:
    """One client: a keep-alive connection, reopened when the server closes it."""

    def __init__(self, port: int, client_id: str | None = None, rotate: int | None = None, timeout: float = 15.0) -> None:
        self.port = port
        self.base_id = client_id or f"chk-{uuid.uuid4().hex[:10]}"
        self.rotate = rotate if rotate is not None else rotate_every()
        self.fixed_id = client_id is not None and rotate is None
        self.sent = 0
        self.timeout = timeout
        self.conn: Conn | None = None

    def close(self) -> None:
        if self.conn:
            self.conn.close()
            self.conn = None

    def client_id(self) -> str:
        if self.fixed_id or self.rotate <= 0:
            return self.base_id
        return f"{self.base_id}-{self.sent // self.rotate}"

    def call(self, method: str, path: str, body: object = None, headers: list[tuple[str, str]] | None = None,
             raw_body: bytes | None = None, timeout: float | None = None) -> Reply:
        data = raw_body if raw_body is not None else (json.dumps(body).encode() if body is not None else b"")
        hs = [("X-Client-Id", self.client_id())] + list(headers or [])
        if data:
            hs.append(("Content-Type", "application/json"))
        raw = request(method, path, data, hs, length=method in ("POST", "PUT") or bool(data))
        self.sent += 1
        what = f"{method} {path}" + (f" {data[:200].decode('utf-8', 'replace')}" if data else "")
        for attempt in (1, 2):
            fresh = self.conn is None
            try:
                if self.conn is None:
                    self.conn = Conn(self.port, timeout=timeout or self.timeout)
                self.conn.send(raw)
                resp = self.conn.read_response(timeout or self.timeout)
                break
            except (BadResponse, OSError) as e:
                self.close()
                # A kept-alive connection the server had already closed: send once more on a new one.
                if attempt == 1 and not fresh and "without a response" in str(e):
                    continue
                raise ApiProblem(f"{what}\ngot no complete HTTP response: {e}\n{WHERE_API}") from None
        if resp.closes:
            self.close()
        try:
            parsed = json.loads(resp.body) if resp.body else None
        except ValueError:
            parsed = None
        return Reply(resp.status, parsed, resp.body, resp.headers, resp.elapsed_ms, what)

    # -------------------------------------------------------------- helpers that expect success

    def expect(self, reply: Reply, status: int | tuple[int, ...], why: str = "") -> Reply:
        want = (status,) if isinstance(status, int) else status
        if reply.status not in want:
            raise ApiProblem(f"{reply.what}\nexpected {' or '.join(map(str, want))}{' (' + why + ')' if why else ''}, "
                             f"got {reply.status}: {reply.raw[:300].decode('utf-8', 'replace')}\n{WHERE_API}")
        if not isinstance(reply.body, dict):
            raise ApiProblem(f"{reply.what}\ngot {reply.status} with a body that isn't a JSON object: {reply.raw[:200]!r}\n{WHERE_API}")
        return reply

    def open(self, acc: str, limit: int = 0) -> dict:
        return self.expect(self.call("POST", "/accounts", {"id": acc, "overdraft_limit": limit}), 201, "a new account").body

    def transfer(self, src: str, dst: str, amount: int, key: str | None = None) -> Reply:
        return self.call("POST", "/transfers", {"from": src, "to": dst, "amount": amount},
                         [("Idempotency-Key", key or f"chk-{uuid.uuid4()}")])

    def must_transfer(self, src: str, dst: str, amount: int, key: str | None = None) -> dict:
        return self.expect(self.transfer(src, dst, amount, key), 201, "a transfer with enough funds").body

    def balance(self, acc: str) -> int:
        r = self.expect(self.call("GET", f"/accounts/{acc}/balance"), 200)
        b = r.body.get("balance")
        if not isinstance(b, int) or isinstance(b, bool):
            raise ApiProblem(f"{r.what}\nexpected {{\"id\": ..., \"balance\": <integer minor units>}}, got {r.raw[:200]!r}\n{WHERE_API}")
        return b

    def debug_cache(self) -> dict:
        r = self.call("GET", "/debug/cache")
        if r.status != 200 or not isinstance(r.body, dict):
            raise ApiProblem(f"GET /debug/cache\nexpected 200 with a JSON object, got {r.status}: {r.raw[:200]!r}\n"
                             "See course/briefs/LEDGERLITE-API.md, 'GET /debug/cache'.")
        missing = [k for k in ("size", "capacity", "hits", "misses", "computations")
                   if not isinstance(r.body.get(k), int) or isinstance(r.body.get(k), bool)]
        if missing:
            raise ApiProblem(f"GET /debug/cache answered {r.raw[:200]!r}\nexpected integer fields size, capacity, hits, "
                             f"misses and computations; missing or not integers: {', '.join(missing)}.\n"
                             "See course/briefs/LEDGERLITE-API.md, 'GET /debug/cache'.")
        return r.body


def wait_healthy(port: int, prog: Program | None = None, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    api = Api(port)
    last = "no answer"
    try:
        while time.monotonic() < deadline:
            if prog is not None:
                prog.check_not_exited()
            try:
                r = api.call("GET", "/healthz", timeout=2)
                if r.status == 200:
                    return
                last = f"{r.status} {r.raw[:100]!r}"
            except ApiProblem as e:
                last = str(e).splitlines()[1] if "\n" in str(e) else str(e)
            time.sleep(0.1)
    finally:
        api.close()
    raise AssertionError(f"GET /healthz didn't answer 200 within {timeout:.0f} s of the port opening (last: {last}).\n{WHERE_API}")


def parallel(n: int, fn) -> list:
    """Run fn(i) for i in range(n) on n threads. Re-raises the first exception (an AssertionError keeps its message)."""
    results: list = [None] * n
    errors: list[BaseException] = []

    def run(i: int) -> None:
        try:
            results[i] = fn(i)
        except BaseException as e:  # noqa: BLE001 - surfaced below
            errors.append(e)

    threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
    return results


ID_SAFE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

__all__ = ["Api", "ApiProblem", "NotSetUp", "Reply", "parallel", "rate_limit", "start_ledgerlite", "wait_healthy"]
