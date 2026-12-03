"""FND-08 · Timeouts, deadlines and cancellation.

The checks start `./run.sh http --port <n> --data-dir <dir> --workers <n> --queue <q>`, fill the store
over HTTP, and send `POST /reports/{prefix}` requests. They watch the work from outside through
`GET /debug/reports` ({"running", "queued", "keys_processed"}) and through your server's log.

They verify: the report result and its pace (5 ms per key); 504 at the deadline, during the work and
while queued, and that the work then stops; 503 with Retry-After when the queue is full; a client
disconnect stopping its work within 100 ms, running or queued, and being logged; absurd deadlines; and,
after 2,000 chaotic requests, that nothing is left running or queued and the thread and file-descriptor
counts are back to where they started.

Every timing allows SLACK_MS (150 ms, or FND_TIMING_SLACK_MS) on top of the brief's number.

What they cannot judge (your reviewer will): whether FAILURE.md covers every ending, timers that leak
without a thread (an uncleared setTimeout is invisible from outside), and whether your cancellation is
checked in the right places rather than just often enough.
"""

from __future__ import annotations

import email.utils
import json
import random
import re
import threading
import time
import uuid

import pytest

from harness import procstat
from harness.http import SLACK_MS, BadResponse, Conn, NotSetUp, request, show, start_http
from harness.proc import REPO

WHERE = "See course/briefs/FND-08.md for the report contract and GET /debug/reports."
MS_PER_KEY = 5


# ---------------------------------------------------------------- helpers


def _fail(msg: str, prog=None) -> None:
    tail = f"\n\nLast lines of your server's output:\n{prog.log_tail(12)}" if prog is not None else ""
    pytest.fail(msg + tail, pytrace=False)


def _server(tmp_path, workers: int, queue: int):
    try:
        return start_http(tmp_path, ["--workers", str(workers), "--queue", str(queue)])
    except NotSetUp as e:
        msg = str(e)
    pytest.fail(msg, pytrace=False)


@pytest.fixture
def make_server(tmp_path):
    started = []

    def make(workers: int = 4, queue: int = 8):
        port, prog = _server(tmp_path, workers, queue)
        started.append(prog)
        return port, prog

    yield make
    for p in started:
        p.stop()


def seed(port: int, prog, prefix: str, n: int, size=lambda i: 8) -> int:
    """PUT n keys `<prefix><i>` over 4 keep-alive connections. Returns the total value bytes."""
    errors: list[str] = []

    def put(part: int) -> None:
        try:
            with Conn(port, timeout=10) as c:
                for i in range(part, n, 4):
                    r = c.roundtrip(request("PUT", f"/kv/{prefix}{i:05d}", b"v" * size(i)))
                    if r.status not in (200, 201, 204):
                        errors.append(f"PUT /kv/{prefix}{i:05d} got {r.status}")
                        return
        except (BadResponse, OSError) as e:
            errors.append(str(e))

    ts = [threading.Thread(target=put, args=(p,)) for p in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    if errors:
        _fail(f"Filling the store over HTTP (PUT /kv/..., as in FND-07) failed: {errors[0]}", prog)
    return sum(size(i) for i in range(n))


def report_req(prefix: str, deadline=None, rid: str | None = None) -> bytes:
    hs = []
    if deadline is not None:
        hs.append(("X-Deadline-Ms", str(deadline)))
    if rid:
        hs.append(("X-Request-Id", rid))
    return request("POST", f"/reports/{prefix}", b"", headers=hs)


class Debug:
    """A keep-alive connection that polls GET /debug/reports."""

    def __init__(self, port: int, prog) -> None:
        self.port, self.prog = port, prog
        self.conn = Conn(port)

    def get(self) -> dict[str, int]:
        raw = request("GET", "/debug/reports")
        try:
            r = self.conn.roundtrip(raw)
        except (BadResponse, OSError):
            self.conn.close()
            self.conn = Conn(self.port)
            try:
                r = self.conn.roundtrip(raw)
            except (BadResponse, OSError) as e:
                _fail(f"GET /debug/reports got no valid response: {e}\n\n{WHERE}", self.prog)
        try:
            data = json.loads(r.body)
            vals = {k: data[k] for k in ("running", "queued", "keys_processed")}
            assert r.status == 200 and all(isinstance(v, int) and not isinstance(v, bool) for v in vals.values())
        except (ValueError, KeyError, TypeError, AssertionError):
            _fail(f"GET /debug/reports should be 200 with a JSON object holding integers running, queued and "
                  f"keys_processed. Got:\n  {r.short()}\n\n{WHERE}", self.prog)
        return vals

    def wait_until(self, cond, timeout: float, what: str) -> tuple[dict[str, int], float]:
        """Poll every 10 ms until cond(stats). Returns (stats, seconds waited)."""
        t0 = time.monotonic()
        while True:
            s = self.get()
            if cond(s):
                return s, time.monotonic() - t0
            if time.monotonic() - t0 > timeout:
                _fail(f"Waited {timeout * 1000:.0f} ms for {what}. Last GET /debug/reports: {s}", self.prog)
            time.sleep(0.01)

    def close(self) -> None:
        self.conn.close()


def _send_report(port, prog, raw: bytes, timeout: float = 10.0, what: str = "A report request."):
    with Conn(port, timeout=timeout) as c:
        try:
            return c.roundtrip(raw, timeout)
        except (BadResponse, OSError) as e:
            _fail(f"{what}\nSent: {show(raw)}\nExpected a complete response, but {e}\n\n{WHERE}", prog)


def _json(resp, prog, what: str) -> dict:
    try:
        data = json.loads(resp.body)
        assert isinstance(data, dict)
        return data
    except (ValueError, AssertionError):
        _fail(f"{what}\nA 200 report response should be JSON like {{\"prefix\": \"r.\", \"keys\": 40, \"bytes\": 820}}. Got:\n  {resp.short()}", prog)


def _log_has(prog, rid: str, word: str, timeout: float = 1.0) -> bool:
    end = time.monotonic() + timeout
    while True:
        try:
            text = prog.log_path.read_text(errors="replace")
        except FileNotFoundError:
            text = ""
        if any(rid in line and word in line.lower() for line in text.splitlines()):
            return True
        if time.monotonic() > end:
            return False
        time.sleep(0.05)


def _stays(dbg: Debug, kp: int, seconds: float, what: str, prog) -> None:
    time.sleep(seconds)
    s = dbg.get()
    if s["keys_processed"] != kp:
        _fail(f"{what}\nkeys_processed went from {kp} to {s['keys_processed']} over {seconds * 1000:.0f} ms when nothing "
              f"should have been running. Work that nobody is waiting for is still going.", prog)


# ---------------------------------------------------------------- FAILURE.md


def test_failure_md():
    path = REPO / "FAILURE.md"
    assert path.exists(), ("FAILURE.md doesn't exist yet: a table of every way a report request can end, what the client "
                           "sees, what is logged, and what is released. See course/briefs/FND-08.md.")
    text = path.read_text(encoding="utf-8")
    rows = [l for l in text.splitlines() if l.strip().startswith("|") and not re.match(r"^\s*\|[\s:|-]+\|\s*$", l)]
    assert len(rows) >= 7, (f"FAILURE.md should hold a table with a row for each way a report can end (at least six, "
                            f"plus the header row). It has {len(rows)} table rows.")
    missing = [w for w in ("504", "503", "cancel") if w not in text.lower()]
    assert not missing, f"FAILURE.md doesn't mention: {', '.join(missing)}. Each of those endings needs a row."


# ---------------------------------------------------------------- results and pace


def test_report_result_and_pace(make_server):
    port, prog = make_server(4, 8)
    total = seed(port, prog, "r.", 40, size=lambda i: i + 1)
    seed(port, prog, "s.", 5)
    dbg = Debug(port, prog)
    try:
        before = dbg.get()
        if before != {"running": 0, "queued": 0, "keys_processed": 0}:
            _fail(f"Before any report, GET /debug/reports should show all zeros. It shows {before}.", prog)
        for deadline in (None, 10**9, 10**10):
            resp = _send_report(port, prog, report_req("r.", deadline), what=f"POST /reports/r. with deadline {deadline}.")
            if resp.status != 200:
                _fail(f"POST /reports/r. (40 keys, deadline {deadline}) should be 200. Got:\n  {resp.short()}\n\n"
                      + (f"A deadline of {deadline} ms is days away: absurd, but it hasn't expired. (In Node, setTimeout "
                         "can't wait longer than 2³¹−1 ms, about 24.8 days: longer delays fire after 1 ms.)" if deadline else WHERE), prog)
            data = _json(resp, prog, "POST /reports/r.")
            if data.get("keys") != 40 or data.get("bytes") != total:
                _fail(f"POST /reports/r. covers the 40 keys starting with 'r.' (values of 1..40 bytes, {total} bytes in all). "
                      f"Expected keys=40, bytes={total}; got {data}.", prog)
            floor = 40 * MS_PER_KEY - 10
            if resp.elapsed_ms < floor:
                _fail(f"A report over 40 keys took {resp.elapsed_ms:.0f} ms. At 5 ms per key it can't take less than "
                      f"{floor} ms. The deliberate slowness is what makes cancellation observable.", prog)
        after = dbg.get()
        if after["keys_processed"] - before["keys_processed"] != 120:
            _fail(f"Three reports over 40 keys each should add 120 to keys_processed. It went from {before['keys_processed']} "
                  f"to {after['keys_processed']}.", prog)
        if after["running"] or after["queued"]:
            _fail(f"After the reports finished, running and queued should be 0. GET /debug/reports: {after}", prog)
        resp = _send_report(port, prog, report_req("nothing-here."), what="A report over a prefix with no keys.")
        data = _json(resp, prog, "POST /reports/nothing-here.")
        if resp.status != 200 or data.get("keys") != 0 or data.get("bytes") != 0:
            _fail(f"A report over a prefix with no keys is 200 with keys=0, bytes=0. Got {resp.status} {data}.", prog)
    finally:
        dbg.close()


# ---------------------------------------------------------------- deadlines


@pytest.mark.parametrize("deadline", [100, 300])
def test_deadline_during_work(make_server, deadline):
    port, prog = make_server(2, 4)
    seed(port, prog, "d.", 400)
    dbg = Debug(port, prog)
    try:
        k0 = dbg.get()["keys_processed"]
        c = Conn(port, timeout=10)
        raw = report_req("d.", deadline)
        try:
            resp = c.roundtrip(raw, 10)
        except (BadResponse, OSError) as e:
            _fail(f"A report over 400 keys (2 s of work) with a {deadline} ms deadline.\nSent: {show(raw)}\nExpected 504, but {e}", prog)
        if resp.status != 504:
            _fail(f"A report over 400 keys at 5 ms each needs 2 s, but X-Deadline-Ms was {deadline}. Expected 504. Got:\n  {resp.short()}", prog)
        if not resp.closes:  # the 504 said keep-alive, so the connection must still work
            try:
                again = c.roundtrip(request("GET", "/kv/d.00000"), 5)
                problem = None if again.status == 200 else again.short()
            except (BadResponse, OSError) as e:
                problem = str(e)
            if problem:
                _fail(f"The 504 said `Connection: keep-alive`, but the next request on that connection (GET /kv/d.00000) "
                      f"didn't get a 200: {problem}. Whatever was waiting for the client must be cleaned up "
                      f"before the connection reads its next request.", prog)
        c.close()
        if not (deadline - 5 <= resp.elapsed_ms <= deadline + SLACK_MS):
            _fail(f"The 504 for a {deadline} ms deadline arrived after {resp.elapsed_ms:.0f} ms. Expected between "
                  f"{deadline - 5} and {deadline + SLACK_MS} ms (the deadline, plus {SLACK_MS} ms slack).", prog)
        s, waited = dbg.wait_until(lambda s: s["running"] == 0, (100 + SLACK_MS) / 1000,
                                   f"running to drop to 0 within {100 + SLACK_MS} ms of the 504 (the work must stop when the deadline passes)")
        limit = (deadline + 100 + 2 * SLACK_MS) // MS_PER_KEY
        done = s["keys_processed"] - k0
        if done > limit:
            _fail(f"With a {deadline} ms deadline, the report processed {done} keys. At 5 ms per key that is "
                  f"{done * MS_PER_KEY} ms of work: it carried on well after the deadline (limit {limit} keys).", prog)
        _stays(dbg, s["keys_processed"], 0.3, f"After a 504 for a {deadline} ms deadline:", prog)
    finally:
        dbg.close()


def test_deadline_while_queued(make_server):
    port, prog = make_server(1, 4)
    seed(port, prog, "long.", 400)
    seed(port, prog, "short.", 20)
    dbg = Debug(port, prog)
    results: dict[str, object] = {}

    def long_report() -> None:
        try:
            with Conn(port, timeout=10) as c:
                results["long"] = c.roundtrip(report_req("long.", 800), 10)
        except (BadResponse, OSError) as e:
            results["long"] = e

    try:
        t = threading.Thread(target=long_report)
        t.start()
        dbg.wait_until(lambda s: s["running"] == 1, 2, "the long report to start running")
        resp = _send_report(port, prog, report_req("short.", 200), what="A report queued behind a long one, with a 200 ms deadline.")
        if resp.status != 504:
            _fail(f"One worker is busy with an 800 ms report. A second report with a 200 ms deadline waits in the queue "
                  f"until its deadline passes, so it should get 504 at about 200 ms. Got:\n  {resp.short()}", prog)
        if resp.elapsed_ms > 200 + SLACK_MS:
            _fail(f"The queued report's 504 came after {resp.elapsed_ms:.0f} ms, not at its 200 ms deadline (+{SLACK_MS} ms). "
                  "The deadline covers the time spent waiting in the queue, not only the work.", prog)
        t.join(10)
        long = results.get("long")
        if not hasattr(long, "status") or long.status != 504:
            _fail(f"The long report (400 keys, 800 ms deadline) should end with 504. Got: {getattr(long, 'short', lambda: long)()}", prog)
        s, _ = dbg.wait_until(lambda s: s["running"] == 0, (100 + SLACK_MS) / 1000, "the long report's work to stop after its 504")
        _stays(dbg, s["keys_processed"], 0.4,
               "The short report's deadline passed while it was still queued, so it must never start once the worker is free.", prog)
    finally:
        dbg.close()


@pytest.mark.parametrize("value,codes", [("0", {400, 504}), ("-5", {400, 504}), ("soon", {400}), ("1e3", {400}), ("1", {504})])
def test_absurd_deadlines(make_server, value, codes):
    port, prog = make_server(2, 4)
    seed(port, prog, "a.", 40)
    raw = request("POST", "/reports/a.", b"", headers=[("X-Deadline-Ms", value)])
    resp = _send_report(port, prog, raw, what=f"A report with X-Deadline-Ms: {value}.")
    if resp.status not in codes:
        _fail(f"X-Deadline-Ms: {value} should get {' or '.join(map(str, sorted(codes)))}. Got:\n  {resp.short()}\n\n"
              "Which of those you choose is yours to justify in FAILURE.md.", prog)
    if resp.elapsed_ms > 50 + SLACK_MS:
        _fail(f"X-Deadline-Ms: {value} took {resp.elapsed_ms:.0f} ms to answer. It can be answered at once.", prog)
    dbg = Debug(port, prog)
    try:
        s, _ = dbg.wait_until(lambda s: s["running"] == 0 and s["queued"] == 0, (100 + SLACK_MS) / 1000,
                              f"nothing to be running or queued after X-Deadline-Ms: {value}")
        _stays(dbg, s["keys_processed"], 0.2, f"After X-Deadline-Ms: {value}:", prog)
    finally:
        dbg.close()


# ---------------------------------------------------------------- queue full


def test_queue_full_is_503_with_retry_after(make_server):
    port, prog = make_server(2, 2)
    seed(port, prog, "f.", 100)
    dbg = Debug(port, prog)
    results: dict[int, object] = {}

    def held(i: int) -> None:
        try:
            with Conn(port, timeout=10) as c:
                results[i] = c.roundtrip(report_req("f."), 10)
        except (BadResponse, OSError) as e:
            results[i] = e

    threads = []
    try:
        for i in range(4):
            t = threading.Thread(target=held, args=(i,))
            t.start()
            threads.append(t)
            time.sleep(0.03)
        dbg.wait_until(lambda s: s["running"] == 2 and s["queued"] == 2, 1.0,
                       "2 reports running and 2 queued (workers=2, queue=2, four 500 ms reports sent)")
        for j in range(3):
            resp = _send_report(port, prog, report_req("f."), what="A report while the pool and its queue are full.")
            if resp.status != 503:
                _fail(f"With 2 workers busy and 2 reports queued (queue=2), another report should be refused at once with "
                      f"503. Got:\n  {resp.short()}", prog)
            ra = (resp.header("retry-after") or "").strip()
            if not (ra.isdigit() or email.utils.parsedate(ra)):
                _fail(f"A 503 should carry Retry-After: a number of seconds or an HTTP date (RFC 9110 §10.2.3). Got "
                      f"{ra!r}.\n  {resp.short()}", prog)
            if resp.elapsed_ms > 100 + SLACK_MS:
                _fail(f"The 503 took {resp.elapsed_ms:.0f} ms. A full queue should be refused at once, not after waiting for room.", prog)
        for t in threads:
            t.join(10)
        bad = {i: (r.status if hasattr(r, "status") else r) for i, r in results.items()
               if not (hasattr(r, "status") and r.status == 200 and _json(r, prog, "report").get("keys") == 100)}
        if len(results) < 4 or bad:
            _fail(f"The four reports that were accepted should each finish with 200 and keys=100. These didn't: {bad or 'some never answered'}", prog)
    finally:
        dbg.close()


# ---------------------------------------------------------------- client disconnects


@pytest.mark.parametrize("how", ["close", "reset"])
def test_disconnect_cancels_running_work(make_server, how):
    port, prog = make_server(2, 4)
    seed(port, prog, "c.", 1000)
    dbg = Debug(port, prog)
    rid = f"fnd08-{how}-{uuid.uuid4().hex[:8]}"
    try:
        c = Conn(port)
        c.send(report_req("c.", rid=rid))
        dbg.wait_until(lambda s: s["running"] == 1, 2, "the report to start running")
        time.sleep(0.3)
        k_close = dbg.get()["keys_processed"]
        c.close(reset=how == "reset")
        s, waited = dbg.wait_until(lambda s: s["running"] == 0, 1.5, "running to drop to 0 after the client disconnected")
        if waited * 1000 > 100 + SLACK_MS:
            _fail(f"The client {'closed' if how == 'close' else 'reset'} the connection while its report was running. The work "
                  f"stopped {waited * 1000:.0f} ms later; the limit is 100 ms (+{SLACK_MS} ms slack).", prog)
        extra = s["keys_processed"] - k_close
        if extra > (100 + SLACK_MS) // MS_PER_KEY:
            _fail(f"After the client disconnected, the report processed {extra} more keys ({extra * MS_PER_KEY} ms of work). "
                  f"It should stop within 100 ms.", prog)
        _stays(dbg, s["keys_processed"], 0.3, "After the client disconnected:", prog)
        if not _log_has(prog, rid, "cancel"):
            _fail(f"A cancelled report gets no response, so it must be logged: a line on stdout or stderr containing the "
                  f"request's X-Request-Id ({rid}) and the word 'cancelled'. None appeared within 1 s.", prog)
    finally:
        dbg.close()


def test_disconnect_cancels_queued_work(make_server):
    port, prog = make_server(1, 4)
    seed(port, prog, "long.", 300)
    seed(port, prog, "q.", 40)
    dbg = Debug(port, prog)
    rid = f"fnd08-queued-{uuid.uuid4().hex[:8]}"
    try:
        holder = Conn(port, timeout=10)
        holder.send(report_req("long.", 600))
        dbg.wait_until(lambda s: s["running"] == 1, 2, "the long report to start running")
        q = Conn(port)
        q.send(report_req("q.", rid=rid))
        dbg.wait_until(lambda s: s["queued"] >= 1, 1, "the second report to be queued")
        q.close()
        if not _log_has(prog, rid, "cancel", timeout=1.0):
            _fail(f"A queued report whose client disconnected should be cancelled and logged at once: a line containing "
                  f"{rid} and 'cancelled'. None appeared within 1 s, while it was still queued.", prog)
        try:
            holder.read_response(5)
        except BadResponse as e:
            _fail(f"The long report (600 ms deadline) got no response: {e}", prog)
        holder.close()
        s, _ = dbg.wait_until(lambda s: s["running"] == 0 and s["queued"] == 0, (100 + SLACK_MS) / 1000,
                              "nothing running or queued after the long report's 504")
        _stays(dbg, s["keys_processed"], 0.4, "The queued report's client went away, so it must never start when the worker is free.", prog)
    finally:
        dbg.close()


# ---------------------------------------------------------------- leaks


def test_no_leaks_after_chaos(make_server):
    port, prog = make_server(4, 8)
    for p, n in (("c1.", 5), ("c2.", 20), ("c3.", 100)):
        seed(port, prog, p, n)
    pid = prog.proc.pid
    dbg = Debug(port, prog)
    try:
        for _ in range(3):  # warm up: let lazy thread pools and caches settle before the baseline
            _send_report(port, prog, report_req("c1.", 10**9))
            _send_report(port, prog, report_req("c3.", 30))
        time.sleep(0.2)
        base_threads, base_fds = procstat.threads(pid), procstat.fds(pid)
        problems: list[str] = []
        lock = threading.Lock()

        def note(msg: str) -> None:
            with lock:
                if len(problems) < 10:
                    problems.append(msg)

        def chaos(seed_: int, n: int) -> None:
            rnd = random.Random(seed_)
            for _ in range(n):
                kind = rnd.random()
                try:
                    c = Conn(port, timeout=5)
                except OSError as e:
                    note(f"connect failed: {e}")
                    continue
                try:
                    if kind < 0.2:  # half a request, then gone
                        raw = report_req(rnd.choice(["c1.", "c3."]), 100)
                        c.send(raw[: rnd.randint(1, len(raw) - 1)])
                    elif kind < 0.45:  # a whole request, then gone at a random moment
                        c.send(report_req(rnd.choice(["c2.", "c3."]), rnd.choice([None, 10**9, 500])))
                        time.sleep(rnd.uniform(0, 0.06))
                    else:  # a whole request, answer read
                        prefix = rnd.choice(["c1.", "c2.", "c3."])
                        dl = rnd.choice([None, 0, -1, 1, 5, 20, 50, 10**9]) if prefix != "c3." else rnd.randint(1, 60)
                        r = c.roundtrip(report_req(prefix, dl), 5)
                        if r.status >= 500 and r.status not in (503, 504):
                            note(f"POST /reports/{prefix} deadline {dl}: {r.status}")
                except (BadResponse, OSError) as e:
                    note(f"{e}")
                finally:
                    c.close(reset=rnd.random() < 0.5)

        threads = [threading.Thread(target=chaos, args=(i, 125)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(120)
        if problems:
            _fail("During 2,000 chaotic requests (disconnects at random points, deadlines of 0, −1, 1 ms … 10⁹ ms), some "
                  "went wrong:\n" + "\n".join(f"- {p}" for p in problems), prog)
        if not prog.alive:
            _fail("Your server exited during the chaotic requests.", prog)
        s, _ = dbg.wait_until(lambda s: s["running"] == 0 and s["queued"] == 0, 1 + SLACK_MS / 1000,
                              "nothing running or queued within 1 s of the last chaotic request")
        _stays(dbg, s["keys_processed"], 0.3, "After the chaotic requests:", prog)
        notes = []
        end = time.monotonic() + 1 + SLACK_MS / 1000
        while True:
            th, fd = procstat.threads(pid), procstat.fds(pid)
            ok_t = base_threads is None or th is None or th <= base_threads + 4
            ok_f = base_fds is None or fd is None or fd <= base_fds + 6
            if (ok_t and ok_f) or time.monotonic() > end:
                break
            time.sleep(0.1)
        if base_threads is None or th is None:
            notes.append("threads not counted on this machine")
        elif not ok_t:
            _fail(f"Your server had {base_threads} threads before the chaotic requests and {th} a second after them. "
                  "Something per request (a thread, a timer thread, a watcher) outlives its request.", prog)
        if base_fds is None or fd is None:
            notes.append("file descriptors not counted on this machine")
        elif not ok_f:
            _fail(f"Your server had {base_fds} open file descriptors before the chaotic requests and {fd} a second after. "
                  "Connections (or something else) aren't closed when their request ends.", prog)
        if notes:
            print("note: " + "; ".join(notes))
        resp = _send_report(port, prog, report_req("c2."), what="A normal report after the chaos.")
        if resp.status != 200 or _json(resp, prog, "report after chaos").get("keys") != 20:
            _fail(f"After the chaos, a normal report over 20 keys should still be 200 with keys=20. Got:\n  {resp.short()}", prog)
    finally:
        dbg.close()
