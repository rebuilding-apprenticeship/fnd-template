"""FND-12 · Ledgerlite: the capstone (gate).

The checks build Ledgerlite from nothing the way RUNBOOK.md would: a fresh, empty database, `./run.sh migrate`,
then `./run.sh ledgerlite --port <n> --data-dir <dir>` with DATABASE_URL set. They talk to it over HTTP
(course/briefs/LEDGERLITE-API.md), through flaky where a check says so, and read the ledger with SQL.

They verify: migrations from empty, twice; the API contract end to end; idempotency under 30% network
faults; per-client rate limiting as declared in ledgerlite.json; statements on the worker pool with
deadlines and a bounded queue; crash safety (the server killed with SIGKILL eight times under load, no
acknowledged transfer lost, none applied twice); a smoke load with the invariants checked afterwards; the
CLI through flaky; the cache contract; and the deliverables.

These checks are the floor. What they cannot judge is the heart of the gate: the invariants-to-code mapping,
the failure analysis, the "what to check in agent output" section, whether your tests would catch your own
regressions, and your design. Two reviewers cover those.
"""

from __future__ import annotations

import json
import os
import random
import signal
import re
import statistics
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone

import pytest

from harness import pg
from harness.cli import load_exit_codes, run_ledger
from harness.flaky import Flaky
from harness.http import SLACK_MS
from harness.ledgerlite import Api, ApiProblem, CONFIG, parallel, rate_limit
from harness.proc import REPO, RUN_SH

WHERE = "See course/briefs/FND-12.md and course/briefs/LEDGERLITE-API.md."
RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")
BIG = 10**12


def _fail(msg: str, prog=None) -> None:
    tail = f"\n\nLast lines of your server's output:\n{prog.log_tail(12)}" if prog is not None else ""
    pytest.fail(msg + tail, pytrace=False)


def _sql(db: str, query: str, params=None):
    with pg.connect(db) as conn:
        return conn.execute(query, params or []).fetchall()


def _ledger_ok(db: str) -> list[str]:
    """Invariant violations visible in SQL: unbalanced transfers, a total that isn't zero, an account below its limit."""
    problems = []
    (total,) = _sql(db, "SELECT coalesce(sum(amount), 0) FROM entries")[0]
    if total != 0:
        problems.append(f"all entries sum to {total}, not 0")
    bad = _sql(db, "SELECT t.id FROM transfers t LEFT JOIN entries e ON e.transfer_id = t.id GROUP BY t.id "
                   "HAVING count(e.id) <> 2 OR coalesce(sum(e.amount), 1) <> 0 LIMIT 5")
    if bad:
        problems.append(f"transfers without exactly two entries summing to zero: {[r[0] for r in bad]}")
    low = _sql(db, "SELECT a.id, coalesce(sum(e.amount), 0), a.overdraft_limit FROM accounts a LEFT JOIN entries e "
                   "ON e.account_id = a.id GROUP BY a.id, a.overdraft_limit HAVING coalesce(sum(e.amount), 0) < -a.overdraft_limit LIMIT 5")
    if low:
        problems.append(f"accounts below their overdraft limit: {low}")
    return problems


def _counts_by_amount(db: str, amounts: list[int]) -> dict[int, int]:
    got = {int(a): int(n) for a, n in _sql(db, "SELECT amount, count(*) FROM transfers WHERE amount = ANY(%s) GROUP BY amount", [amounts])}
    return {a: got.get(a, 0) for a in amounts}


def definite(api: Api, src: str, dst: str, amount: int, key: str, give_up_s: float = 60.0):
    """Send a transfer until it gets a definite answer (201 or 422), retrying everything else with the same key,
    as a well-behaved client would. Returns the reply."""
    end = time.monotonic() + give_up_s
    last = ""
    while time.monotonic() < end:
        try:
            r = api.transfer(src, dst, amount, key)
        except ApiProblem as e:
            last = str(e).splitlines()[1] if "\n" in str(e) else str(e)
            time.sleep(0.05)
            continue
        if r.status in (201, 422):
            return r
        if r.status not in (429, 500, 503, 504) and r.code != "request_in_progress":
            raise AssertionError(f"{r.show()}\nA valid transfer, sent again with the same key after a failure, got an answer "
                                 f"that isn't 201, 422 or retryable. {WHERE}")
        last = r.show()
        wait = r.header("retry-after")
        time.sleep(min(float(wait), 10.0) if wait and wait.isdigit() else 0.05)
    raise AssertionError(f"A transfer of {amount} ({src} → {dst}, key {key}) got no definite answer (201 or 422) in "
                         f"{give_up_s:.0f} s of retrying with the same key. Last: {last}")


# ---------------------------------------------------------------- deliverables


def _sections(text: str) -> dict[str, str]:
    """Heading text (lower case) -> everything under it, up to the next heading of the same or a higher level."""
    lines = text.splitlines()
    heads = [(i, len(m.group(1)), m.group(2).strip().lower()) for i, l in enumerate(lines) if (m := re.match(r"^(#{1,6})\s+(.*)", l))]
    out = {}
    for n, (i, level, title) in enumerate(heads):
        end = next((j for j, lv, _ in heads[n + 1:] if lv <= level), len(lines))
        out.setdefault(title, "\n".join(lines[i + 1:end]))
    return out


def _items(text: str) -> int:
    """List items or table rows (not the header or separator) in a section."""
    items = len(re.findall(r"^\s*(?:[-*+]|\d+[.)])\s+\S", text, re.M))
    rows = [l for l in text.splitlines() if l.strip().startswith("|") and not re.match(r"^\s*\|[\s:|-]+\|\s*$", l)]
    return max(items, len(rows) - 1 if rows else 0)


def test_ledgerlite_md():
    path = REPO / "LEDGERLITE.md"
    if not path.exists():
        _fail(f"LEDGERLITE.md doesn't exist yet. {WHERE}")
    text = path.read_text(encoding="utf-8")
    words = len(text.split())
    if words > 2500:
        _fail(f"LEDGERLITE.md has {words} words. The brief says at most 4 pages: keep it under about 2,500 words.")
    secs = _sections(text)

    def find(pattern: str) -> str | None:
        return next((body for head, body in secs.items() if re.search(pattern, head)), None)

    arch = find(r"architect")
    if arch is None:
        _fail("LEDGERLITE.md has no heading for the architecture (e.g. `## Architecture`).")
    if "```" not in arch and "![" not in arch:
        _fail("The architecture section of LEDGERLITE.md needs its one diagram: a fenced block (ASCII art, Mermaid) or an image.")
    inv = find(r"invariant")
    if inv is None or _items(inv) < 3:
        _fail("LEDGERLITE.md needs a section on the invariants (a heading containing 'invariant') listing the three the "
              "system guarantees, and where in the code each is enforced, as list items or table rows.")
    fails = find(r"fail")
    if fails is None or _items(fails) < 5:
        _fail("LEDGERLITE.md needs a section on failure (a heading containing 'fail') with the five most likely ways it fails "
              "in production and what you'd see in the logs for each, as list items or table rows.")
    if find(r"agent") is None:
        _fail("LEDGERLITE.md needs a section (a heading containing 'agent') on what you would ask an agent to build next, "
              "and what you'd check in its output.")


def test_runbook_and_earlier_documents():
    path = REPO / "RUNBOOK.md"
    if not path.exists():
        _fail(f"RUNBOOK.md doesn't exist yet: about ten lines that start Ledgerlite from nothing. {WHERE}")
    lines = [l for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    if len(lines) > 15:
        _fail(f"RUNBOOK.md has {len(lines)} non-blank lines. The brief asks for about 10; the checks allow 15.")
    text = "\n".join(lines)
    for needle in ("migrate", "ledgerlite"):
        if needle not in text:
            _fail(f"RUNBOOK.md doesn't mention `{needle}`. Starting from nothing means migrating, then starting the server.")
    missing = [f for f in ("CACHE.md", "RETRIES.md", "ledgerlite.json") if not (REPO / f).exists()]
    if missing:
        _fail(f"Missing: {', '.join(missing)}. The capstone includes FND-10's CACHE.md, FND-11's RETRIES.md and the "
              "rate-limit config.")


def test_rate_limit_config():
    if not CONFIG.exists():
        _fail("ledgerlite.json doesn't exist yet. It holds the rate limit your server reads and the checks read: "
              '{"rate_limit": {"requests": 100, "window_ms": 1000}}. See course/briefs/LEDGERLITE-API.md, \'Rate limiting\'.')
    rl = rate_limit()
    if rl is None:
        _fail(f"ledgerlite.json should be JSON like {{\"rate_limit\": {{\"requests\": 100, \"window_ms\": 1000}}}}; got "
              f"{CONFIG.read_text()[:200]!r}")
    requests_, window = rl
    if not 10 <= requests_ <= 10000 or not 100 <= window <= 10000:
        _fail(f"ledgerlite.json says {requests_} requests per {window} ms. The checks accept 10 to 10000 requests and "
              "100 to 10000 ms.")


def test_test_all_is_set_up(postgres, tmp_path):
    """The checks don't run your suite (it may take 5 minutes); they only see that `./run.sh test-all` starts it."""
    err_path = tmp_path / "test-all.log"
    with open(err_path, "wb") as err_file:  # a file, not a pipe: anything the suite starts can't keep us waiting
        proc = subprocess.Popen(["sh", str(RUN_SH), "test-all"], cwd=REPO, stdout=subprocess.DEVNULL, stderr=err_file,
                                start_new_session=True)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # the suite and everything it started
            except ProcessLookupError:
                pass
            proc.wait()
    err = err_path.read_text(errors="replace")
    if proc.returncode == 2 and "isn't set up yet" in err:
        _fail("`./run.sh test-all` isn't set up yet. It runs your three levels of tests (unit, integration, fault). "
              f"{WHERE}")


# ---------------------------------------------------------------- from nothing


def test_migrate_from_empty_twice(postgres, ledgerlite, tmp_path):
    with pg.fresh_database("fnd12empty") as url:
        problem = None
        try:
            pg.migrate(url, tmp_path / "migrate-1.log")
        except Exception as e:  # NotSetUp or a failure: both plain messages
            problem = str(e)
        if problem:
            _fail(problem)
        tables = {r[0] for r in _sql(url, "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}
        if not {"accounts", "transfers", "entries"} <= tables:
            _fail(f"After `./run.sh migrate` on an empty database the tables are {sorted(tables)}; expected at least "
                  "accounts, transfers and entries (the FND-09 schema contract).")
        port, prog = ledgerlite(db_url=url)
        api = Api(port)
        api.open("m-a", BIG)
        api.open("m-b")
        api.must_transfer("m-a", "m-b", 4321)
        prog.stop()
        try:
            pg.migrate(url, tmp_path / "migrate-2.log")
        except AssertionError as e:
            problem = ("`./run.sh migrate` should be safe to run again on a database it already migrated (a runbook gets "
                       f"rerun). The second run failed:\n{e}")
        if problem:
            _fail(problem)
        port, prog = ledgerlite(db_url=url, name="after-remigrate")
        if Api(port).balance("m-b") != 4321:
            _fail("After running `./run.sh migrate` a second time, the data is gone or changed. A migration must never "
                  "touch data it has already migrated.", prog)


# ---------------------------------------------------------------- the API contract


class Contract:
    """Collects contract violations, so one run shows all of them."""

    def __init__(self, api: Api) -> None:
        self.api, self.problems = api, []

    def check(self, r, status, code: str | tuple | None = None, why: str = "") -> object:
        want_codes = (code,) if isinstance(code, str) else code
        ok = r.status == status and (code is None or r.code in want_codes)
        ctype = (r.header("content-type") or "").split(";")[0].strip().lower()
        if ok and r.raw and ctype != "application/json":
            self.problems.append(f"{r.what}\n    Content-Type is {ctype or 'missing'}, expected application/json")
        if ok and r.status >= 400 and r.code is None:
            self.problems.append(f"{r.what}\n    the error body isn't {{\"error\": {{\"code\", \"message\"}}}}: {r.raw[:150]!r}")
        if not ok:
            want = f"{status}" + (f" {'/'.join(want_codes)}" if code else "")
            self.problems.append(f"{r.what}\n    expected {want}{' (' + why + ')' if why else ''}, got {r.status} {r.raw[:200].decode('utf-8', 'replace')}")
        return r.body

    def fail_if_any(self, prog) -> None:
        if self.problems:
            n = len(self.problems)
            _fail(f"{n} answer{'s' if n > 1 else ''} broke the API contract (course/briefs/LEDGERLITE-API.md):\n\n" + "\n\n".join(self.problems[:15])
                  + (f"\n\n… and {n - 15} more" if n > 15 else ""), prog)


def test_api_contract(ledgerlite, db):
    port, prog = ledgerlite()
    api = Api(port)
    c = Contract(api)
    call = api.call
    c.check(call("GET", "/healthz"), 200)
    # accounts
    body = c.check(call("POST", "/accounts", {"id": "alice"}), 201)
    if body != {"id": "alice", "overdraft_limit": 0, "balance": 0}:
        c.problems.append(f"POST /accounts {{\"id\": \"alice\"}}\n    expected the body {{\"id\": \"alice\", \"overdraft_limit\": 0, \"balance\": 0}}, got {body}")
    c.check(call("POST", "/accounts", {"id": "bob", "overdraft_limit": 5000}), 201)
    c.check(call("POST", "/accounts", {"id": "whale", "overdraft_limit": 2**53 - 1}), 201)
    c.check(call("POST", "/accounts", {"id": "rich", "overdraft_limit": BIG}), 201)
    c.check(call("POST", "/accounts", {"id": "alice"}), 409, "account_exists")
    for bad in ({"id": "has space"}, {"id": "x" * 65}, {"id": ""}, {}, {"id": 7}):
        c.check(call("POST", "/accounts", bad), 400, "invalid_request", "a missing or bad id")
    for bad in (-1, 1.5, "10", True, 2**53):
        c.check(call("POST", "/accounts", {"id": "lim", "overdraft_limit": bad}), 400, ("invalid_amount", "invalid_request"))
    c.check(call("POST", "/accounts", raw_body=b"{not json"), 400, "invalid_request")
    c.check(call("POST", "/accounts", raw_body=b"[1, 2]"), 400, "invalid_request")
    c.check(call("GET", "/accounts/nobody"), 404, "unknown_account")
    c.check(call("GET", "/accounts/nobody/balance"), 404, "unknown_account")
    c.check(call("GET", "/accounts/nobody/history"), 404, "unknown_account")
    # transfers
    t = c.check(api.transfer("bob", "alice", 1500), 201)
    if isinstance(t, dict):
        if not (isinstance(t.get("id"), str) and t.get("from") == "bob" and t.get("to") == "alice" and t.get("amount") == 1500
                and isinstance(t.get("created_at"), str) and RFC3339.match(t["created_at"])):
            c.problems.append(f"POST /transfers\n    expected {{\"id\": <string>, \"from\": \"bob\", \"to\": \"alice\", \"amount\": 1500, "
                              f"\"created_at\": <RFC 3339>}}, got {t}")
    for bad in (0, -5, 1.5, "100", None, 2**53):
        c.check(api.transfer("bob", "alice", bad), 400, "invalid_amount")
    c.check(api.transfer("alice", "alice", 1), 400, "same_account")
    c.check(api.transfer("bob", "nobody", 1), 404, "unknown_account")
    c.check(api.transfer("nobody", "bob", 1), 404, "unknown_account")
    c.check(api.transfer("alice", "bob", 1501), 422, "insufficient_funds", "alice has 1500 and no overdraft")
    c.check(api.transfer("bob", "alice", 3501), 422, "insufficient_funds", "bob would go to -5001, limit 5000")
    c.check(api.transfer("bob", "alice", 3500), 201, None, "exactly down to bob's limit")
    c.check(call("POST", "/accounts", {"id": "big"}), 201)
    c.check(api.transfer("whale", "big", 2**53 - 1), 201, None, "the largest amount the API allows")
    c.check(call("POST", "/transfers", {"from": "bob", "to": "alice", "amount": 1}), 400, "invalid_request", "no Idempotency-Key")
    c.check(call("POST", "/transfers", raw_body=b"nope", headers=[("Idempotency-Key", "k-raw")]), 400, "invalid_request")
    # reads agree
    acct = c.check(call("GET", "/accounts/bob"), 200)
    if acct != {"id": "bob", "overdraft_limit": 5000, "balance": -5000}:
        c.problems.append(f"GET /accounts/bob\n    expected {{\"id\": \"bob\", \"overdraft_limit\": 5000, \"balance\": -5000}}, got {acct}")
    bal = c.check(call("GET", "/accounts/alice/balance"), 200)
    if bal != {"id": "alice", "balance": 5000}:
        c.problems.append(f"GET /accounts/alice/balance\n    expected {{\"id\": \"alice\", \"balance\": 5000}}, got {bal}")
    big = c.check(call("GET", "/accounts/big/balance"), 200)
    if big != {"id": "big", "balance": 2**53 - 1}:
        c.problems.append(f"GET /accounts/big/balance\n    expected {{\"id\": \"big\", \"balance\": {2**53 - 1}}} exactly, got {big}")
    # history
    h = c.check(call("GET", "/accounts/bob/history"), 200)
    if isinstance(h, dict):
        e = h.get("entries")
        if not (isinstance(e, list) and [x.get("amount") for x in e] == [-1500, -3500] and h.get("next") is None
                and all(x.get("counterparty") == "alice" and RFC3339.match(str(x.get("created_at"))) and isinstance(x.get("transfer_id"), str) for x in e)):
            c.problems.append(f"GET /accounts/bob/history\n    expected two entries, oldest first, amounts -1500 and -3500, "
                              f"counterparty alice, string transfer ids, RFC 3339 times, next null; got {h}")
    for i in range(5):
        api.must_transfer("rich", "bob", 10 + i)
    pages, path, seen = 0, "/accounts/bob/history?limit=3", []
    while path and pages < 10:
        page = c.check(call("GET", path), 200)
        if not isinstance(page, dict):
            break
        seen += [x.get("amount") for x in page.get("entries", [])]
        path, pages = page.get("next"), pages + 1
    if seen != [-1500, -3500, 10, 11, 12, 13, 14] or pages != 3:
        c.problems.append(f"GET /accounts/bob/history?limit=3, following next\n    expected 3 pages and the amounts "
                          f"[-1500, -3500, 10, 11, 12, 13, 14]; got {pages} pages and {seen}")
    for q in ("limit=0", "limit=1001", "limit=x", "since=yesterday"):
        c.check(call("GET", f"/accounts/bob/history?{q}"), 400, "invalid_request")
    future = c.check(call("GET", "/accounts/bob/history?since=2999-01-01"), 200)
    if isinstance(future, dict) and future.get("entries") != []:
        c.problems.append(f"GET /accounts/bob/history?since=2999-01-01\n    expected no entries, got {future}")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    today = c.check(call("GET", f"/accounts/bob/history?since={now}"), 200)
    if isinstance(today, dict) and len(today.get("entries") or []) != 7:
        c.problems.append(f"GET /accounts/bob/history?since={now}\n    expected all 7 entries (they're from today), got {today}")
    c.check(call("GET", "/no/such/route"), 404)
    c.fail_if_any(prog)
    problems = _ledger_ok(db)
    if problems:
        _fail("After the API checks, the ledger is inconsistent: " + "; ".join(problems), prog)


# ---------------------------------------------------------------- idempotency under faults


def test_idempotency_through_flaky(ledgerlite, db):
    port, prog = ledgerlite()
    api = Api(port)
    accs = [f"f{i}" for i in range(6)]
    for a in accs:
        api.open(a, BIG)
    n_threads, per = 8, 30
    amounts = {(w, i): 50_000 + w * 1000 + i for w in range(n_threads) for i in range(per)}
    with Flaky(port, rate=0.3, seed=12) as proxy:

        def work(w: int) -> None:
            rng = random.Random(w)
            c = Api(proxy.port)
            try:
                for i in range(per):
                    src, dst = rng.sample(accs, 2)
                    r = definite(c, src, dst, amounts[(w, i)], f"f-{w}-{i}-{uuid.uuid4().hex[:6]}")
                    if r.status != 201:
                        raise AssertionError(f"{r.show()}\nexpected 201: every account here has a large overdraft.")
            finally:
                c.close()

        parallel(n_threads, work)
        faults = sum(1 for e in proxy.snapshot() if e.fault != "pass")
    counts = _counts_by_amount(db, list(amounts.values()))
    wrong = {a: n for a, n in counts.items() if n != 1}
    if wrong:
        _fail(f"{len(amounts)} transfers through 30% network faults ({faults} faults injected), each retried with its "
              f"key until it got a 201: {len(wrong)} are not in the ledger exactly once, e.g. {list(wrong.items())[:5]} "
              "(amount: times applied).", prog)
    problems = _ledger_ok(db)
    if problems:
        _fail("After the faults: " + "; ".join(problems), prog)
    truth = dict(_sql(db, "SELECT account_id, sum(amount) FROM entries GROUP BY 1"))
    for a in accs:
        if api.balance(a) != truth.get(a, 0):
            _fail(f"GET /accounts/{a}/balance says {api.balance(a)}, its entries sum to {truth.get(a, 0)}.", prog)


# ---------------------------------------------------------------- rate limiting


def test_rate_limit_per_client(ledgerlite, db):
    rl = rate_limit()
    if rl is None:
        _fail("ledgerlite.json is missing or unreadable; see test_rate_limit_config.")
    limit, window_ms = rl
    port, prog = ledgerlite()
    setup = Api(port)
    setup.open("rl-a", BIG)
    setup.open("rl-b")
    me = f"rl-{uuid.uuid4().hex[:8]}"
    lock = threading.Lock()
    log: list[tuple[float, int, object]] = []  # (time, status, reply)
    stop = threading.Event()
    cap = 3 * limit + 10

    def burst(k: int) -> None:
        c = Api(port, client_id=me)
        try:
            while not stop.is_set():
                with lock:
                    if len(log) >= cap:
                        return
                r = c.call("GET", "/accounts/rl-a")
                with lock:
                    log.append((time.monotonic(), r.status, r))
                    if r.status == 429:
                        stop.set()
        finally:
            c.close()

    t0 = time.monotonic()
    parallel(4, burst)
    first_429 = next((i for i, (_, s, _) in enumerate(log) if s == 429), None)
    if first_429 is None:
        _fail(f"One client (X-Client-Id: {me}) sent {len(log)} requests in {(time.monotonic() - t0) * 1000:.0f} ms, and none got "
              f"429. ledgerlite.json allows {limit} per {window_ms} ms. See course/briefs/LEDGERLITE-API.md, 'Rate limiting'.", prog)
    # Four connections, so count every 200 (a response logged after the first 429 may have been served before it).
    ok_before = sum(1 for _, s, _ in log if s == 200)
    others = [r.show() for _, s, r in log if s not in (200, 429)]
    if others:
        _fail(f"Unexpected answers during the burst: {others[:3]}", prog)
    took_ms = (log[-1][0] - t0) * 1000
    if ok_before < limit:
        _fail(f"A fresh client got 429 after only {ok_before} requests; ledgerlite.json allows {limit} per {window_ms} ms.", prog)
    if took_ms < window_ms and ok_before > 2 * limit:
        _fail(f"A client got {ok_before} requests through in {took_ms:.0f} ms, less than one window of {window_ms} ms. "
              f"Even with fixed windows (a burst across a boundary) that's at most {2 * limit}.", prog)
    r429 = log[first_429][2]
    retry_after = (r429.header("retry-after") or "").strip()
    if r429.code != "rate_limited" or not retry_after.isdigit() or not 1 <= int(retry_after) <= window_ms // 1000 + 2:
        _fail(f"{r429.show()}\nRetry-After: {retry_after or '(missing)'}\nexpected 429 with code rate_limited and "
              f"Retry-After in whole seconds, from 1 to {window_ms // 1000 + 2}.", prog)
    mine = Api(port, client_id=me)
    other = Api(port, client_id=f"rl-other-{uuid.uuid4().hex[:6]}")
    if other.call("GET", "/accounts/rl-a").status != 200:
        _fail("While one client is rate limited, another client (a different X-Client-Id) was refused too. The limit is per client.", prog)
    h = mine.call("GET", "/healthz")
    if h.status != 200:
        _fail(f"GET /healthz from a rate-limited client: {h.show()}\nexpected 200: /healthz doesn't count.", prog)
    key = f"rl-key-{uuid.uuid4().hex[:8]}"
    refused = mine.transfer("rl-a", "rl-b", 7777, key)
    retried_at = time.monotonic()
    if refused.status == 429:
        time.sleep(int((refused.header("retry-after") or "1").strip() or 1) + SLACK_MS / 1000)
    else:
        time.sleep(int(retry_after) + SLACK_MS / 1000)
    later = mine.transfer("rl-a", "rl-b", 7777, key)
    if later.status != 201 or (later.header("idempotent-replayed") or "").lower() == "true" and refused.status == 429:
        _fail(f"A transfer refused with 429, sent again with the same key after Retry-After "
              f"({time.monotonic() - retried_at:.1f} s later):\n  first:  {refused.show()}\n  second: {later.show()}\n"
              "expected the second to be applied (201): a 429 isn't recorded against the Idempotency-Key.", prog)
    if _counts_by_amount(db, [7777])[7777] != 1:
        _fail("The transfer of 7777 isn't in the ledger exactly once.", prog)


# ---------------------------------------------------------------- statements on the pool


def _reports(api: Api) -> dict:
    r = api.call("GET", "/debug/reports")
    if r.status != 200 or not isinstance(r.body, dict) or not all(isinstance(r.body.get(k), int) for k in ("running", "queued", "entries_processed")):
        raise ApiProblem(f"{r.show()}\nexpected 200 {{\"running\", \"queued\", \"entries_processed\"}}. See course/briefs/LEDGERLITE-API.md.")
    return r.body


def test_statements(ledgerlite, db):
    port, prog = ledgerlite(["--workers", "2", "--queue", "1"])
    api = Api(port)
    api.open("s-bank", BIG)
    api.open("s-small", BIG)
    api.open("s-big", BIG)
    for i in range(40):
        if i % 4 == 3:
            api.must_transfer("s-small", "s-bank", 5 + i)
        else:
            api.must_transfer("s-bank", "s-small", 100 + i)

    def fill_big(k: int) -> None:
        c = Api(port)
        for i in range(k, 300, 6):
            c.must_transfer("s-bank", "s-big", 1)
        c.close()

    parallel(6, fill_big)
    credits = sum(100 + i for i in range(40) if i % 4 != 3)
    debits = sum(5 + i for i in range(40) if i % 4 == 3)
    r = api.call("POST", "/accounts/s-small/statement")
    want = {"id": "s-small", "entries": 40, "credits": credits, "debits": debits, "balance": credits - debits}
    if r.status != 200 or r.body != want:
        _fail(f"{r.show()}\nexpected 200 {want}", prog)
    if r.elapsed_ms < 40 * 2 - 5:
        _fail(f"A statement over 40 entries took {r.elapsed_ms:.0f} ms; each entry takes 2 ms on purpose, so at least 80 ms.", prog)
    if api.call("POST", "/accounts/nobody/statement").status != 404:
        _fail("A statement for an unknown account should be 404 unknown_account.", prog)
    bad = api.call("POST", "/accounts/s-small/statement", headers=[("X-Deadline-Ms", "soon")])
    if bad.status != 400:
        _fail(f"{bad.show()}\nexpected 400 for X-Deadline-Ms: soon", prog)

    # a deadline in the middle of the work
    before = _reports(api)
    r = api.call("POST", "/accounts/s-big/statement", headers=[("X-Deadline-Ms", "150")])
    if r.status != 504 or r.code != "deadline_exceeded":
        _fail(f"{r.show()}\nA statement over 300 entries (600 ms of work) with X-Deadline-Ms: 150: expected 504 deadline_exceeded.", prog)
    if not 150 - 5 <= r.elapsed_ms <= 150 + SLACK_MS:
        _fail(f"The 504 came after {r.elapsed_ms:.0f} ms; expected it at the 150 ms deadline (slack {SLACK_MS} ms).", prog)
    time.sleep((250 + SLACK_MS) / 1000)
    mid = _reports(api)
    time.sleep(0.2)
    after = _reports(api)
    if mid["running"] != 0 or after["entries_processed"] != mid["entries_processed"]:
        _fail(f"After the 504, /debug/reports went {before} → {mid} → {after}: the work should stop (running 0, "
              "entries_processed still).", prog)

    # a bounded queue: two workers busy, one queued, the next refused at once
    def slow(i: int):
        c = Api(port)
        try:
            return c.call("POST", "/accounts/s-big/statement", timeout=30)
        finally:
            c.close()

    out: list = [None] * 3
    threads = []
    for i in range(3):
        th = threading.Thread(target=lambda i=i: out.__setitem__(i, slow(i)), daemon=True)
        th.start()
        threads.append(th)
        time.sleep(0.05)
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        s = _reports(api)
        if s["running"] == 2 and s["queued"] == 1:
            break
        time.sleep(0.01)
    full = api.call("POST", "/accounts/s-small/statement")
    for th in threads:
        th.join(timeout=30)
    if full.status != 503 or not full.header("retry-after") or full.elapsed_ms > 100 + SLACK_MS:
        _fail(f"{full.show()}\nWith --workers 2 --queue 1, two statements running and one queued: expected 503 with "
              f"Retry-After, at once (took {full.elapsed_ms:.0f} ms).", prog)
    done = [o for o in out if o is not None and o.status == 200 and isinstance(o.body, dict) and o.body.get("entries") == 300]
    if len(done) != 3:
        _fail(f"The three accepted statements should all finish with 200 and 300 entries: {[o.show() if o else None for o in out]}", prog)


# ---------------------------------------------------------------- crash safety


def test_crash_safety(ledgerlite, db, tmp_path):
    port, prog = ledgerlite()
    data_dir = tmp_path / "ledgerlite-data"
    api = Api(port)
    accs = [f"k{i}" for i in range(6)]
    for a in accs:
        api.open(a, BIG)
    api.close()
    n_threads, kills = 8, 8
    next_amount = iter(range(70_000, 10**9))
    acked: dict[int, dict] = {}
    keys: dict[int, str] = {}
    lock = threading.Lock()
    killing_done = threading.Event()

    def work(w: int) -> None:
        rng = random.Random(100 + w)
        c = Api(port)
        try:
            while not killing_done.is_set():
                src, dst = rng.sample(accs, 2)
                with lock:
                    amount = next(next_amount)
                key = f"crash-{w}-{amount}-{uuid.uuid4().hex[:6]}"
                r = definite(c, src, dst, amount, key, give_up_s=90)
                with lock:
                    acked[amount] = r.body if r.status == 201 else {"status": r.status}
                    keys[amount] = key
                time.sleep(rng.random() * 0.01)
        finally:
            c.close()

    workers = [threading.Thread(target=work, args=(w,), daemon=True) for w in range(n_threads)]
    for t in workers:
        t.start()
    rng = random.Random(7)
    current = prog
    restarts = []
    try:
        for k in range(kills):
            time.sleep(0.3 + rng.random() * 0.5)  # under load: the clients never stop sending
            current.kill()
            current.proc.wait(timeout=10)
            t0 = time.monotonic()
            current = ledgerlite(name=f"restart-{k + 1}", data_dir=data_dir, port=port)[1]
            restarts.append(time.monotonic() - t0)
        time.sleep(0.3)
    finally:
        killing_done.set()
    for t in workers:
        t.join(timeout=120)
    if any(t.is_alive() for t in workers):
        _fail("Some clients were still retrying 2 minutes after the last kill.", current)
    amounts = {a: a for a in acked}
    if len(acked) < 50:
        _fail(f"Only {len(acked)} transfers completed while the server was killed and restarted {len(restarts)} times.", current)
    not_201 = {a: b for a, b in acked.items() if "status" in b}
    if not_201:
        _fail(f"Transfers between accounts with large overdrafts got refusals after crashes: {list(not_201.items())[:3]}", current)
    counts = _counts_by_amount(db, list(amounts.values()))
    lost = [a for a, n in counts.items() if n == 0]
    double = [a for a, n in counts.items() if n > 1]
    if lost or double:
        _fail(f"The server was killed (SIGKILL) {len(restarts)} times while 8 clients sent {len(amounts)} transfers, each "
              f"retried with its key until it got a 201. Afterwards: {len(lost)} acknowledged transfers are missing from "
              f"the ledger (e.g. amounts {lost[:5]}) and {len(double)} were applied more than once (e.g. {double[:5]}). "
              "Every acknowledged transfer must be there exactly once.", current)
    ids = dict(_sql(db, "SELECT amount, id FROM transfers WHERE amount = ANY(%s)", [list(amounts.values())]))
    phantom = [(a, b.get("id"), ids.get(a)) for a, b in acked.items() if str(b.get("id")) != str(ids.get(a))]
    if phantom:
        _fail(f"Some clients were told a transfer id that isn't the transfer in the ledger (amount, told, actual): "
              f"{phantom[:5]}. A retry after a crash should get the original transfer back.", current)
    problems = _ledger_ok(db)
    if problems:
        _fail("After the crashes the ledger is inconsistent: " + "; ".join(problems), current)
    api = Api(port)
    truth = dict(_sql(db, "SELECT account_id, sum(amount) FROM entries GROUP BY 1"))
    for a in accs:
        if api.balance(a) != truth.get(a, 0):
            _fail(f"After the crashes, GET /accounts/{a}/balance says {api.balance(a)}; its entries sum to {truth.get(a, 0)}.", current)
    for amount in list(acked)[:: max(1, len(acked) // 10)]:
        r = api.transfer(*[acked[amount]["from"], acked[amount]["to"]], amount, keys[amount])
        if r.status != 201 or r.body != acked[amount]:
            _fail(f"After the crashes, replaying a completed transfer with its key:\n  {r.show()}\nexpected the original "
                  f"201 again: {json.dumps(acked[amount])}", current)
    if _counts_by_amount(db, list(acked)) != {a: 1 for a in acked}:
        _fail("Replaying completed transfers with their keys applied some of them again.", current)


# ---------------------------------------------------------------- smoke load


def test_smoke_load(ledgerlite, db):
    port, prog = ledgerlite()
    api = Api(port)
    accs = [f"s{i}" for i in range(10)]
    for i, a in enumerate(accs):
        api.open(a, 0 if i % 2 else 50_000)
    api.open("s-bank", BIG)
    for a in accs:
        api.must_transfer("s-bank", a, 20_000)
    seconds = 5.0
    stats = {"lat": [], "status": {}, "bad": []}
    lock = threading.Lock()

    def work(w: int) -> None:
        rng = random.Random(1000 + w)
        c = Api(port)
        end = time.monotonic() + seconds
        lat, st, bad = [], {}, []
        try:
            while time.monotonic() < end:
                x = rng.random()
                if x < 0.65:
                    r = c.call("GET", f"/accounts/{rng.choice(accs)}/balance")
                    good = r.status == 200
                elif x < 0.95:
                    src, dst = rng.sample(accs, 2)
                    r = c.transfer(src, dst, rng.randint(1, 3000))
                    good = r.status in (201, 422)
                else:
                    r = c.call("GET", f"/accounts/{rng.choice(accs)}/history?limit=20")
                    good = r.status == 200
                lat.append(r.elapsed_ms)
                st[r.status] = st.get(r.status, 0) + 1
                if not good:
                    bad.append(r.show())
        finally:
            c.close()
            with lock:
                stats["lat"] += lat
                stats["bad"] += bad
                for k, v in st.items():
                    stats["status"][k] = stats["status"].get(k, 0) + v

    parallel(16, work)
    n = len(stats["lat"])
    p50 = statistics.median(stats["lat"]) if n else 0
    p99 = sorted(stats["lat"])[int(0.99 * n)] if n else 0
    summary = f"{n} requests from 16 clients in {seconds:.0f} s; statuses {stats['status']}; p50 {p50:.1f} ms, p99 {p99:.0f} ms."
    if stats["bad"]:
        _fail(f"Under load, {len(stats['bad'])} requests got an unexpected answer, e.g.:\n  " + "\n  ".join(stats["bad"][:3])
              + f"\n{summary}", prog)
    if n < 200:
        _fail(f"Only {n} requests completed in {seconds:.0f} s. {summary}", prog)
    if p99 > 2000 + SLACK_MS:
        _fail(f"Under a light load the p99 latency is {p99:.0f} ms; expected under 2 s. {summary}", prog)
    problems = _ledger_ok(db)
    if problems:
        _fail("After the load: " + "; ".join(problems) + f"\n{summary}", prog)
    truth = dict(_sql(db, "SELECT account_id, sum(amount) FROM entries GROUP BY 1"))
    from fnd10.test_fnd10 import staleness_ms_or_none

    time.sleep((staleness_ms_or_none() or 0) / 1000 + 0.05)
    for a in accs:
        if api.balance(a) != truth.get(a, 0):
            _fail(f"After the load, GET /accounts/{a}/balance says {api.balance(a)}; its entries sum to {truth.get(a, 0)}.", prog)


# ---------------------------------------------------------------- the CLI


def test_cli_through_flaky(ledgerlite, db):
    problem = None
    try:
        codes = load_exit_codes()
    except AssertionError as e:
        problem = str(e)
    if problem:
        _fail(problem)
    port, prog = ledgerlite()
    api = Api(port)
    api.open("c-bank", BIG)
    targets = [f"c-{i}" for i in range(4)]
    for t in targets:
        api.open(t)
    amounts = [90_000 + i for i in range(40)]
    problems: list[str] = []
    with Flaky(port, rate=0.3, seed=13) as proxy:

        def worker(w: int) -> None:
            for i in range(w, len(amounts), 4):
                cents = amounts[i]
                args = ["transfer", "--from", "c-bank", "--to", targets[w], "--amount", f"{cents // 100}.{cents % 100:02d}", "--json"]
                r = run_ledger(args, proxy.url)
                for _ in range(3):
                    if r.code == codes["ok"]:
                        break
                    ks = {e.key for e in proxy.snapshot() if (e.json() or {}).get("amount") == cents} - {None}
                    if r.code != codes["unavailable"] or len(ks) != 1:
                        break
                    r = run_ledger(args + ["--idempotency-key", ks.pop()], proxy.url)
                if r.code != codes["ok"]:
                    problems.append(r.show())
                    return

        parallel(4, worker)
    if problems:
        _fail(f"The CLI through flaky at 30% faults failed: {problems[0]}", prog)
    wrong = {a: n for a, n in _counts_by_amount(db, amounts).items() if n != 1}
    if wrong:
        _fail(f"40 CLI transfers through 30% faults: {len(wrong)} not applied exactly once: {list(wrong.items())[:5]}", prog)
    b = run_ledger(["balance", targets[0], "--json"], f"http://127.0.0.1:{port}")
    want = sum(amounts[0::4])
    if b.code != codes["ok"] or (b.json() or {}).get("balance") != want:
        _fail(f"`ledger balance {targets[0]} --json` should show {want}.\n{b.show()}", prog)


def test_cache_contract_holds(ledgerlite):
    from fnd10.test_fnd10 import staleness_ms

    limit = staleness_ms()
    port, prog = ledgerlite()
    api = Api(port)
    api.open("cc-a", BIG)
    api.open("cc-b")
    for i in range(5):
        before = api.balance("cc-b")
        api.balance("cc-b")
        api.must_transfer("cc-a", "cc-b", 100 + i)
        end = time.monotonic() + (limit + max(SLACK_MS, 250)) / 1000
        while api.balance("cc-b") != before + 100 + i:
            if limit == 0 or time.monotonic() > end:
                _fail(f"CACHE.md says max-staleness-ms = {limit}, but after a transfer's 201 the balance of cc-b still "
                      f"shows {before} (expected {before + 100 + i}).", prog)
            time.sleep(0.02)
    s = api.debug_cache()
    if s["hits"] == 0:
        _fail(f"Repeated balance reads with no transfer in between should hit the cache; /debug/cache says {s}.", prog)
