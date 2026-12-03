"""FND-10 · A cache, and its consequences.

The checks start `./run.sh ledgerlite --port <n> --data-dir <dir> [--cache-capacity <n>] [--no-cache]` on a
fresh, migrated database, and watch the cache from outside through GET /debug/cache
({size, capacity, hits, misses, computations}). They read your staleness contract and your measurements
from the ```cache-contract and ```cache-results blocks in CACHE.md.

They verify: the debug counters; that a computation takes its 20 ms and a hit doesn't compute; the size
bound; LRU eviction order; 500 concurrent cold reads causing exactly one computation; reads after a
transfer keeping your staleness contract, also while other reads are filling the cache; and, under the
provided replay, that the cache beats --no-cache at p50 and that CACHE.md's numbers are plausible.

What they cannot judge (your reviewer will): the 3-replica analysis, whether your contract sentence is the
right one, the failure path of your stampede protection, and your own tests.
"""

from __future__ import annotations

import re
import socket
import struct
import threading
import time
import uuid

import pytest

from harness import pg, replay
from harness.http import SLACK_MS, BadResponse, Conn, request
from harness.ledgerlite import Api, parallel, start_ledgerlite, wait_healthy
from harness.proc import REPO

WHERE_CACHE = "See course/briefs/FND-10.md, 'CACHE.md'."
COMPUTE_MS = 20
CONTRACT_RE = re.compile(r"^```cache-contract[ \t]*\n(.*?)^```", re.M | re.S)
RESULTS_RE = re.compile(r"^```cache-results[ \t]*\n(.*?)^```", re.M | re.S)
RESULT_KEYS = ("hit-rate", "p50-ms", "p99-ms", "no-cache-p50-ms", "no-cache-p99-ms")
REPLAY_OPS = 3000  # the same as `python run.py replay`, so the hit rates compare


# ---------------------------------------------------------------- CACHE.md


def _cache_md() -> str:
    path = REPO / "CACHE.md"
    if not path.exists():
        pytest.fail("CACHE.md doesn't exist yet. FND-10 asks you to write it at the top of the repo: your staleness "
                    f"contract, your measurements and the 3-replica analysis. {WHERE_CACHE}", pytrace=False)
    return path.read_text(encoding="utf-8")


def _block(regex: re.Pattern, name: str) -> dict[str, str]:
    m = regex.search(_cache_md())
    if not m:
        pytest.fail(f"CACHE.md has no ```{name} block, so the checks can't read it. {WHERE_CACHE}", pytrace=False)
    out = {}
    for n, line in enumerate(m.group(1).splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        k, sep, v = (s.strip() for s in line.partition("="))
        if not sep:
            pytest.fail(f"Line {n} of the {name} block in CACHE.md isn't `name = value`: {line!r}. {WHERE_CACHE}", pytrace=False)
        out[k] = v
    return out


def staleness_ms() -> int:
    """The declared max-staleness-ms: 0 (invalidate on write) or a TTL from 1000 to 5000 ms."""
    block = _block(CONTRACT_RE, "cache-contract")
    raw = block.get("max-staleness-ms")
    if raw is None or not raw.isdigit():
        pytest.fail(f"The cache-contract block in CACHE.md needs `max-staleness-ms = <integer>`, got {raw!r}. {WHERE_CACHE}", pytrace=False)
    v = int(raw)
    if v != 0 and not 1000 <= v <= 5000:
        pytest.fail(f"`max-staleness-ms = {v}` in CACHE.md. The checks accept 0 (a read after a transfer's response "
                    f"sees it) or a TTL from 1000 to 5000 ms. {WHERE_CACHE}", pytrace=False)
    return v


def results() -> dict[str, float]:
    block = _block(RESULTS_RE, "cache-results")
    out = {}
    for k in RESULT_KEYS:
        try:
            out[k] = float(block[k])
        except (KeyError, ValueError):
            pytest.fail(f"The cache-results block in CACHE.md needs `{k} = <number>` (got {block.get(k)!r}). `python run.py replay` "
                        f"prints the whole block for you. {WHERE_CACHE}", pytrace=False)
    return out


def test_cache_md_states_the_contract():
    text = _cache_md()
    staleness_ms()
    if not re.search(r"may be up to .{1,120}? out of date", text, re.I | re.S):
        pytest.fail("CACHE.md should state the staleness contract as one sentence: \"A balance read may be up to ___ out "
                    f"of date, except when ___.\" The checks look for \"may be up to … out of date\". {WHERE_CACHE}", pytrace=False)
    if not re.search(r"replica", text, re.I):
        pytest.fail(f"CACHE.md doesn't mention replicas. The brief asks what happens to your contract with 3 replicas. {WHERE_CACHE}", pytrace=False)


def test_cache_md_has_measurements():
    r = results()
    if not 0 <= r["hit-rate"] <= 1:
        pytest.fail(f"`hit-rate = {r['hit-rate']}` in CACHE.md: a hit rate is between 0 and 1. {WHERE_CACHE}", pytrace=False)
    for a, b in (("p50-ms", "p99-ms"), ("no-cache-p50-ms", "no-cache-p99-ms")):
        if not 0 < r[a] <= r[b]:
            pytest.fail(f"In CACHE.md, {a} = {r[a]} and {b} = {r[b]}: a p50 is positive and no larger than the p99. {WHERE_CACHE}", pytrace=False)
    if not r["p50-ms"] < r["no-cache-p50-ms"]:
        pytest.fail(f"In CACHE.md, p50 with the cache ({r['p50-ms']} ms) isn't below p50 without it ({r['no-cache-p50-ms']} ms). "
                    "Every computation waits 20 ms, so a cache that works brings the p50 well below that. "
                    f"Measure again with `python run.py replay`. {WHERE_CACHE}", pytrace=False)


# ---------------------------------------------------------------- helpers


def _fail(msg: str, prog=None) -> None:
    tail = f"\n\nLast lines of your server's output:\n{prog.log_tail(12)}" if prog is not None else ""
    pytest.fail(msg + tail, pytrace=False)


def _accounts(api: Api, n: int, prefix: str | None = None, funded: bool = True) -> list[str]:
    prefix = prefix or f"c{uuid.uuid4().hex[:6]}"
    bank = f"{prefix}-bank"
    api.open(bank, 10**12)
    names = [f"{prefix}-{i}" for i in range(n)]
    for a in names:
        api.open(a, 0)
        if funded:
            api.must_transfer(bank, a, 10_000)
    return names


def _delta(before: dict, after: dict, key: str) -> int:
    return after[key] - before[key]


# ---------------------------------------------------------------- the counters and the basics


def test_debug_cache_and_capacity_flags(ledgerlite):
    port, prog = ledgerlite()
    api = Api(port)
    s = api.debug_cache()
    if s["capacity"] <= 0:
        _fail(f"GET /debug/cache says capacity {s['capacity']} with the cache on. Your default capacity should be positive.", prog)
    if s["size"] != 0 or s["hits"] != 0 or s["computations"] != 0:
        _fail(f"A server that just started reports {s}: size, hits and computations should start at 0.", prog)
    port2, prog2 = ledgerlite(["--cache-capacity", "37"], name="cap37")
    got = Api(port2).debug_cache()["capacity"]
    if got != 37:
        _fail(f"Started with --cache-capacity 37, GET /debug/cache says capacity {got}.", prog2)
    port3, prog3 = ledgerlite(["--no-cache"], name="nocache")
    got = Api(port3).debug_cache()["capacity"]
    if got != 0:
        _fail(f"Started with --no-cache, GET /debug/cache says capacity {got}; expected 0.", prog3)


def test_miss_computes_hit_does_not(ledgerlite):
    port, prog = ledgerlite()
    api = Api(port)
    a, b = _accounts(api, 2)
    api.must_transfer(a, b, 1234)
    s0 = api.debug_cache()
    r = api.call("GET", f"/accounts/{a}/balance")
    api.expect(r, 200)
    if r.body != {"id": a, "balance": 10_000 - 1234}:
        _fail(f"{r.show()}\nexpected {{\"id\": \"{a}\", \"balance\": {10_000 - 1234}}}.", prog)
    if r.elapsed_ms < COMPUTE_MS - 2:
        _fail(f"A cold balance read took {r.elapsed_ms:.1f} ms. Every computation waits {COMPUTE_MS} ms on purpose "
              "(course/briefs/LEDGERLITE-API.md), so a cold read can't be faster than that.", prog)
    s1 = api.debug_cache()
    if _delta(s0, s1, "computations") != 1 or _delta(s0, s1, "misses") != 1:
        _fail(f"One cold balance read changed /debug/cache from {s0} to {s1}: expected computations and misses to go up by 1.", prog)
    hits = [api.call("GET", f"/accounts/{a}/balance") for _ in range(5)]
    s2 = api.debug_cache()
    if any(h.body != r.body for h in hits):
        _fail(f"Reading the same balance again gave a different answer: {[h.raw for h in hits]}", prog)
    if _delta(s1, s2, "computations") != 0 or _delta(s1, s2, "hits") != 5:
        _fail(f"Five more reads of the same balance, with no transfer in between, changed /debug/cache from {s1} to {s2}: "
              "expected hits +5 and no new computation.", prog)
    if s2["size"] < 1:
        _fail(f"After reading a balance, /debug/cache says size {s2['size']}.", prog)
    for _ in range(2):
        u = api.call("GET", "/accounts/nobody-here/balance")
        if u.status != 404 or u.code != "unknown_account":
            _fail(f"{u.show()}\nexpected 404 with code unknown_account, every time.", prog)


def test_no_cache_computes_every_read(ledgerlite):
    port, prog = ledgerlite(["--no-cache"])
    api = Api(port)
    (a,) = _accounts(api, 1)
    s0 = api.debug_cache()
    for _ in range(5):
        r = api.expect(api.call("GET", f"/accounts/{a}/balance"), 200)
        if r.elapsed_ms < COMPUTE_MS - 2:
            _fail(f"With --no-cache a balance read took {r.elapsed_ms:.1f} ms; every read computes, and a computation "
                  f"waits {COMPUTE_MS} ms.", prog)
    s1 = api.debug_cache()
    if _delta(s0, s1, "computations") != 5 or _delta(s0, s1, "hits") != 0:
        _fail(f"With --no-cache, five reads changed /debug/cache from {s0} to {s1}: expected 5 computations and no hits.", prog)


# ---------------------------------------------------------------- size bound and LRU


def test_size_bound_holds(ledgerlite):
    port, prog = ledgerlite(["--cache-capacity", "20"])
    api = Api(port)
    names = _accounts(api, 60, funded=False)
    sizes: list[int] = []
    stop = threading.Event()

    def watch() -> None:
        w = Api(port)
        while not stop.is_set():
            sizes.append(w.debug_cache()["size"])
            time.sleep(0.005)
        w.close()

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    s0 = api.debug_cache()

    def read(i: int) -> None:
        c = Api(port)
        for a in names[i::6]:
            c.expect(c.call("GET", f"/accounts/{a}/balance"), 200)
        c.close()

    try:
        parallel(6, read)
    finally:
        stop.set()
        watcher.join()
    s1 = api.debug_cache()
    if max(sizes + [s1["size"]]) > 20:
        _fail(f"With --cache-capacity 20, reading 60 different balances, /debug/cache reported a size of "
              f"{max(sizes + [s1['size']])}. The size must never pass the capacity.", prog)
    if s1["size"] != 20:
        _fail(f"After reading 60 different balances with --cache-capacity 20, the cache holds {s1['size']}; expected it full, at 20.", prog)
    if _delta(s0, s1, "computations") != 60:
        _fail(f"60 different cold balances, read once each, made {_delta(s0, s1, 'computations')} computations; expected 60.", prog)


def test_lru_evicts_the_least_recently_used(ledgerlite):
    port, prog = ledgerlite(["--cache-capacity", "4"])
    api = Api(port)
    a = _accounts(api, 6, funded=False)
    steps = [  # (account index, computes?) with capacity 4
        (0, True), (1, True), (2, True), (3, True),  # cache: 0 1 2 3
        (0, False),                                   # 0 is now the most recent: 1 2 3 0
        (4, True),                                    # evicts 1: 2 3 0 4
        (0, False), (2, False),                       # 3 4 0 2
        (1, True),                                    # evicted earlier; evicts 3: 4 0 2 1
        (3, True),                                    # evicts 4: 0 2 1 3
        (0, False),                                   # 2 1 3 0
        (5, True),                                    # evicts 2: 1 3 0 5
        (2, True),                                    # evicts 1: 3 0 5 2
    ]
    trace = []
    t0 = time.monotonic()
    for i, computes in steps:
        before = api.debug_cache()["computations"]
        api.expect(api.call("GET", f"/accounts/{a[i]}/balance"), 200)
        did = api.debug_cache()["computations"] - before
        trace.append(f"read {a[i]}: {'computed' if did else 'from cache'}")
        if did != (1 if computes else 0):
            want = "a computation (it isn't in the cache)" if computes else "a hit (it's among the 4 most recently used)"
            ttl = staleness_ms_or_none()
            note = (f"\n(Your TTL is {ttl} ms and this sequence has taken {(time.monotonic() - t0) * 1000:.0f} ms so far.)"
                    if ttl else "")
            _fail("With --cache-capacity 4, reading balances in this order:\n  " + "\n  ".join(trace)
                  + f"\nexpected the last read to be {want}. An LRU evicts the entry read longest ago, "
                  f"and a hit counts as a use.{note}", prog)


def staleness_ms_or_none() -> int | None:
    try:
        m = CONTRACT_RE.search((REPO / "CACHE.md").read_text(encoding="utf-8"))
        v = re.search(r"max-staleness-ms\s*=\s*(\d+)", m.group(1)) if m else None
        return int(v.group(1)) if v else None
    except OSError:
        return None


# ---------------------------------------------------------------- stampede


def _burst(port: int, path: str, n: int) -> list[tuple[int, bytes]]:
    """Open n connections first, then send the same GET on all of them as close together as possible."""
    conns: list[Conn] = []
    problem = None
    try:
        for _ in range(n):
            conns.append(Conn(port, timeout=20))
    except OSError as e:
        problem = (f"Couldn't open {n} connections to your server at once (managed {len(conns)}): {e}. Does it accept "
                   "hundreds of connections? (Its listen backlog, or a limit on open files, can stop it.)")
    if problem:
        for c in conns:
            c.close()
        pytest.fail(problem, pytrace=False)
    tag = uuid.uuid4().hex[:8]
    raws = [request("GET", path, headers=[("X-Client-Id", f"stampede-{tag}-{i}")]) for i in range(n)]  # FND-12's rate limit
    gate = threading.Barrier(10)
    out: list = [None] * n

    def go(k: int) -> None:
        mine = list(range(k, n, 10))
        gate.wait()
        for i in mine:
            try:
                conns[i].send(raws[i])
            except OSError as e:
                out[i] = (0, str(e).encode())
        for i in mine:
            if out[i] is not None:
                continue
            try:
                r = conns[i].read_response(20)
                out[i] = (r.status, r.body)
            except (BadResponse, OSError) as e:
                out[i] = (0, str(e).encode())

    try:
        parallel(10, go)
    finally:
        for c in conns:
            c.close()
    return out


def test_stampede_computes_once(ledgerlite):
    port, prog = ledgerlite()
    api = Api(port)
    accs = _accounts(api, 3)
    for round_, acc in enumerate(accs, 1):
        before = api.debug_cache()
        got = _burst(port, f"/accounts/{acc}/balance", 500)
        after = api.debug_cache()
        bad = [(s, b[:120]) for s, b in got if s != 200 or b'"balance":10000' not in b.replace(b" ", b"")]
        if bad:
            _fail(f"Round {round_}: 500 concurrent reads of the cold balance of {acc}: {len(bad)} didn't get 200 with "
                  f"balance 10000, e.g. {bad[:3]}", prog)
        n = _delta(before, after, "computations")
        if n != 1:
            _fail(f"Round {round_}: 500 concurrent reads of one cold balance caused {n} computations "
                  f"(/debug/cache went from {before} to {after}). Expected exactly 1: the first read computes, and the "
                  "others wait for its result instead of computing their own.", prog)


# ---------------------------------------------------------------- staleness


def test_reads_after_a_transfer_keep_the_contract(ledgerlite):
    limit = staleness_ms()
    port, prog = ledgerlite()
    api = Api(port)
    a, b = _accounts(api, 2)
    expected = {a: 10_000, b: 10_000}
    for i in range(6):
        old = api.balance(a)  # warm: now cached
        api.balance(a)
        amount = 7 + i
        api.must_transfer(a, b, amount)
        acked = time.monotonic()
        expected[a] -= amount
        expected[b] += amount
        seen = []
        while True:
            got = api.balance(a)
            waited = (time.monotonic() - acked) * 1000
            seen.append(got)
            if got == expected[a]:
                break
            if got != old:
                _fail(f"After a transfer of {amount} out of {a}, a balance read gave {got}: neither the balance before "
                      f"({old}) nor after ({expected[a]}). Reads so far: {seen}", prog)
            if limit == 0:
                _fail(f"Your contract is max-staleness-ms = 0, but a balance read sent after the transfer's 201 still "
                      f"gave the old balance {got} (expected {expected[a]}). Invalidate before you answer the transfer.", prog)
            if waited > limit + max(SLACK_MS, 250):
                _fail(f"Your contract is max-staleness-ms = {limit}, but {waited:.0f} ms after a transfer's 201, "
                      f"the balance of {a} is still the old {got} (expected {expected[a]}).", prog)
            time.sleep(0.02)


def test_contract_holds_while_reads_fill_the_cache(ledgerlite, db):
    """Readers keep the cache busy refilling while transfers invalidate it: a fill that started before a
    transfer must not put the old balance back afterwards."""
    limit = staleness_ms()
    port, prog = ledgerlite()
    api = Api(port)
    a, b = _accounts(api, 2)
    stop = threading.Event()
    reader_errors: list[str] = []

    def reader(k: int) -> None:
        c = Api(port)
        try:
            while not stop.is_set():
                for acc in (a, b):
                    r = c.call("GET", f"/accounts/{acc}/balance")
                    if r.status != 200:
                        reader_errors.append(r.show())
                        return
        finally:
            c.close()

    threads = [threading.Thread(target=reader, args=(k,), daemon=True) for k in range(8)]
    for t in threads:
        t.start()
    try:
        expected_a = 10_000
        for i in range(30):
            api.must_transfer(a, b, 1)
            expected_a -= 1
            if limit == 0:
                got = api.balance(a)
                if got != expected_a:
                    _fail(f"With 8 other clients reading the same balances, transfer #{i + 1} of 1 out of {a} got its 201, "
                          f"and the next read of {a} gave {got}, expected {expected_a}. A read that was filling the cache "
                          "while the transfer committed probably put the old value back after your invalidation.", prog)
            time.sleep(0.005)
    finally:
        stop.set()
        for t in threads:
            t.join()
    if reader_errors:
        _fail(f"A reader got an error: {reader_errors[0]}", prog)
    time.sleep((limit + max(SLACK_MS, 250)) / 1000 if limit else 0)
    with pg.connect(db) as conn:
        truth = dict(conn.execute("SELECT account_id, sum(amount) FROM entries WHERE account_id = ANY(%s) GROUP BY 1",
                                  [[a, b]]).fetchall())
    for acc in (a, b):
        got = api.balance(acc)
        if got != truth[acc]:
            _fail(f"After 30 transfers with readers busy, and {limit} ms + slack of quiet, the cached balance of {acc} is "
                  f"{got}, but its entries sum to {truth[acc]}. A stale value stayed in the cache past your contract: "
                  "most likely a fill that read the balance before a transfer and stored it after the invalidation.", prog)


# ---------------------------------------------------------------- the replay


def test_replay_cache_beats_no_cache(postgres, tmp_path):
    measured = {}
    for label, extra in (("no-cache", ["--no-cache"]), ("cache", [])):
        with pg.fresh_database("fnd10replay") as url:
            problem = None
            try:
                pg.migrate(url, tmp_path / f"migrate-{label}.log")
                port, prog = start_ledgerlite(tmp_path, url, extra, name=f"replay-{label}")
            except Exception as e:  # NotSetUp, a failed migration, a server that won't start
                problem = str(e)
            if problem:
                pytest.fail(problem, pytrace=False)
            try:
                wait_healthy(port, prog)
                replay.setup(port)
                res = replay.run(port, ops=REPLAY_OPS)
            finally:
                prog.stop()
        if res.errors:
            _fail(f"Under the replay ({label}), {res.errors} requests failed. First: {res.first_error}", prog)
        measured[label] = res
    c, n = measured["cache"], measured["no-cache"]
    summary = (f"Measured here: with the cache p50 {c.p50_ms:.1f} ms, p99 {c.p99_ms:.1f} ms, hit rate "
               f"{c.hit_rate if c.hit_rate is not None else 'n/a'}; with --no-cache p50 {n.p50_ms:.1f} ms, p99 {n.p99_ms:.1f} ms.")
    if not c.p50_ms < n.p50_ms:
        _fail(f"Under the replay, the cache doesn't improve the p50. {summary}")
    if c.hit_rate is None:
        _fail(f"GET /debug/cache didn't answer during the replay, so the hit rate couldn't be measured. {summary}")
    r = results()
    if abs(r["hit-rate"] - c.hit_rate) > 0.2:
        _fail(f"CACHE.md says hit-rate = {r['hit-rate']}, but the same replay here measured {c.hit_rate:.2f}. "
              f"They should be close (within 0.2): same trace, same server. Run `python run.py replay` again and update CACHE.md. {summary}")
