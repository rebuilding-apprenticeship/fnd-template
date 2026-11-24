"""The FND-10 traffic replay: balance reads with a Zipfian key distribution, and a few transfers.

The trace is generated from a fixed seed, so every run, yours and the checks', replays the same requests:
500 accounts `r-000` … `r-499`, ranked by popularity with Zipf exponent 1.1 (the top 10 accounts get about
half the reads), 98% balance reads and 2% transfers of 1 cent between two popular accounts. Clients take
the next request from the trace as soon as they finish the last, on 16 keep-alive connections.

Latency is measured per balance read, from the last byte of the request to the last byte of the response.
The hit rate comes from your GET /debug/cache counters before and after the run: hits / (hits + misses).
"""

from __future__ import annotations

import bisect
import itertools
import random
import threading
import time
import uuid
from dataclasses import dataclass

from harness.ledgerlite import Api, ApiProblem

ACCOUNTS = 500
ZIPF_S = 1.1
SEED = 10
WRITE_SHARE = 0.02
FUNDING = 1_000_000


def account(i: int) -> str:
    return f"r-{i:03d}"


def trace(ops: int, seed: int = SEED) -> list[tuple]:
    rng = random.Random(seed)
    weights = [1 / (r + 1) ** ZIPF_S for r in range(ACCOUNTS)]
    cum = list(itertools.accumulate(weights))
    order = list(range(ACCOUNTS))
    rng.shuffle(order)  # popularity rank -> account, so the hot accounts aren't simply r-000, r-001, …

    def pick() -> int:
        return order[bisect.bisect(cum, rng.random() * cum[-1])]

    out: list[tuple] = []
    for _ in range(ops):
        if rng.random() < WRITE_SHARE:
            a, b = pick(), pick()
            while b == a:
                b = pick()
            out.append(("transfer", account(a), account(b)))
        else:
            out.append(("read", account(pick())))
    return out


def setup(port: int, concurrency: int = 8) -> None:
    """Open the 500 accounts and fund each from `r-bank`. Accounts that already exist are fine (a rerun)."""
    api = Api(port)
    r = api.call("POST", "/accounts", {"id": "r-bank", "overdraft_limit": 10**15})
    if r.status not in (201, 409):
        raise ApiProblem(f"replay setup: {r.show()}\nexpected 201 (or 409 on a rerun)")
    api.close()
    next_i = itertools.count()
    errors: list[str] = []

    def work() -> None:
        c = Api(port)
        try:
            while (i := next(next_i)) < ACCOUNTS and not errors:
                r = c.call("POST", "/accounts", {"id": account(i), "overdraft_limit": 0})
                if r.status == 201:
                    t = c.transfer("r-bank", account(i), FUNDING)
                    if t.status != 201:
                        errors.append(f"funding {account(i)}: {t.show()}")
                elif r.status != 409:
                    errors.append(f"opening {account(i)}: {r.show()}")
        except ApiProblem as e:
            errors.append(str(e))
        finally:
            c.close()

    threads = [threading.Thread(target=work, daemon=True) for _ in range(concurrency)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise ApiProblem("replay setup failed: " + errors[0])


@dataclass
class Result:
    reads: int
    writes: int
    errors: int
    first_error: str
    hit_rate: float | None
    p50_ms: float
    p99_ms: float
    seconds: float

    def lines(self, prefix: str = "") -> list[str]:
        hr = "n/a" if self.hit_rate is None else f"{self.hit_rate:.2f}"
        return [f"{prefix}hit-rate = {hr}", f"{prefix}p50-ms = {self.p50_ms:.1f}", f"{prefix}p99-ms = {self.p99_ms:.1f}"]


def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(len(s) - 1, int(q * len(s)))]


def run(port: int, ops: int = 3000, concurrency: int = 16, seed: int = SEED) -> Result:
    ops_list = trace(ops, seed)
    probe = Api(port)
    try:
        before = probe.debug_cache()
    except ApiProblem:
        before = None
    lat: list[float] = []
    writes = [0]
    errors: list[str] = []
    lock = threading.Lock()
    cursor = itertools.count()
    run_id = uuid.uuid4().hex[:8]

    def work() -> None:
        c = Api(port)
        mine: list[float] = []
        try:
            while (i := next(cursor)) < len(ops_list):
                op = ops_list[i]
                if op[0] == "read":
                    r = c.call("GET", f"/accounts/{op[1]}/balance")
                    if r.status == 200:
                        mine.append(r.elapsed_ms)
                    else:
                        with lock:
                            errors.append(r.show())
                else:
                    r = c.transfer(op[1], op[2], 1, key=f"replay-{run_id}-{i}")
                    with lock:
                        if r.status == 201:
                            writes[0] += 1
                        else:
                            errors.append(r.show())
        except ApiProblem as e:
            with lock:
                errors.append(str(e))
        finally:
            c.close()
            with lock:
                lat.extend(mine)

    t0 = time.monotonic()
    threads = [threading.Thread(target=work, daemon=True) for _ in range(concurrency)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    seconds = time.monotonic() - t0
    hit_rate = None
    if before is not None:
        try:
            after = probe.debug_cache()
            hits, misses = after["hits"] - before["hits"], after["misses"] - before["misses"]
            hit_rate = hits / (hits + misses) if hits + misses else 0.0
        except ApiProblem:
            pass
    probe.close()
    return Result(len(lat), writes[0], len(errors), errors[0] if errors else "", hit_rate, pct(lat, 0.5), pct(lat, 0.99), seconds)


__all__ = ["ACCOUNTS", "Result", "run", "setup", "trace"]
