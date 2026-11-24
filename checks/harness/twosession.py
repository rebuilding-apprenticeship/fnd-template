"""twosession: run a script of two Postgres sessions, A and B, step by step (FND-09).

A script is one .sql file split into sections by marker lines:

    -- setup            runs first, on its own connection (optional)
    -- A: what A does   a step for session A: every line up to the next marker
    -- B: what B does   a step for session B
    -- check: name      last: a query that returns one row per violated invariant, and no rows when all is well

A marker is `--`, the section name, then either the end of the line or a colon and a label. Lines
before the first marker are ignored. Sessions run in autocommit mode, so BEGIN and COMMIT in the script
are the only transaction boundaries. Steps run in file order. When a step blocks on a lock (Postgres's
pg_blocking_pids says so), the runner reports it and moves to the next step; the blocked step finishes
when the lock is released, and the runner waits for it before that session's next step.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from psycopg.pq import TransactionStatus

from harness.pg import connect

MARKER = re.compile(r"^--\s*(setup|check|A|B)\s*(?::(.*))?$")
STEP_TIMEOUT_S = 10.0
SETTLE_S = 2.0  # after a step, how long to let a just-unblocked step of the other session finish


class ScriptError(Exception):
    """The script itself is malformed, or its setup or check failed."""


@dataclass
class Step:
    who: str  # "A" or "B"
    label: str
    sql: str
    line: int


@dataclass
class Script:
    path: Path
    setup: str = ""
    steps: list[Step] = field(default_factory=list)
    check: str = ""
    check_label: str = ""

    def session_sql(self, who: str) -> str:
        return "\n".join(s.sql for s in self.steps if s.who == who)

    @property
    def switches(self) -> int:
        """How many times execution moves from one session to the other."""
        return sum(1 for a, b in zip(self.steps, self.steps[1:]) if a.who != b.who)


def parse(path: Path) -> Script:
    script = Script(path)
    current: tuple[str, str, int] | None = None
    buf: list[str] = []
    seen_check = False

    def flush() -> None:
        nonlocal seen_check
        if current is None:
            return
        kind, label, line = current
        sql = "\n".join(buf).strip()
        if kind == "setup":
            if script.steps or script.setup:
                raise ScriptError(f"{path.name}, line {line}: `-- setup` must come once, before the first step.")
            script.setup = sql
        elif kind == "check":
            if seen_check:
                raise ScriptError(f"{path.name}, line {line}: only one `-- check` section is allowed.")
            seen_check = True
            script.check, script.check_label = sql, label
        else:
            if seen_check:
                raise ScriptError(f"{path.name}, line {line}: `-- check` must be the last section.")
            if not _has_sql(sql):
                raise ScriptError(f"{path.name}, line {line}: the step for session {kind} has no SQL in it.")
            script.steps.append(Step(kind, label, sql, line))

    for i, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        m = MARKER.match(text.strip())
        if m:
            flush()
            current, buf = (m.group(1), (m.group(2) or "").strip(), i), []
        elif current is not None:
            buf.append(text)
    flush()
    if not script.steps:
        raise ScriptError(f"{path.name} has no steps. Mark each step with a line `-- A: …` or `-- B: …`.")
    if not _has_sql(script.check):
        raise ScriptError(f"{path.name} has no `-- check` section at the end: a query that returns a row for each "
                          f"violated invariant and no rows when everything is fine.")
    return script


def _has_sql(sql: str) -> bool:
    return any(l.strip() and not l.strip().startswith("--") for l in sql.splitlines())


@dataclass
class Outcome:
    violations: list[str] = field(default_factory=list)  # rows returned by the check after the sessions ran
    before: list[str] = field(default_factory=list)  # rows returned by the check right after setup
    errors: list[str] = field(default_factory=list)  # errors inside session steps (often expected, e.g. 40001)
    blocked: list[str] = field(default_factory=list)  # "step 3 (B)" for each step that had to wait for a lock
    open_at_end: list[str] = field(default_factory=list)  # sessions that never committed or rolled back
    hung: str | None = None


class _Session:
    def __init__(self, who: str, url: str):
        self.who = who
        self.conn = connect(url)
        self.pid = self.conn.info.backend_pid
        self.pending: threading.Thread | None = None
        self.pending_step: tuple[int, Step] | None = None
        self.result: list[str] = []
        self.error: str | None = None

    def start(self, n: int, step: Step) -> None:
        self.result, self.error = [], None
        self.pending_step = (n, step)
        self.pending = threading.Thread(target=self._run, args=(step.sql,), daemon=True)
        self.pending.start()

    def _run(self, sql: str) -> None:
        try:
            cur = self.conn.cursor()
            cur.execute(sql)
            while True:
                self.result.append(_describe(cur))
                if not cur.nextset():
                    break
        except Exception as e:  # noqa: BLE001 — every database error is part of what the script shows
            code = getattr(getattr(e, "diag", None), "sqlstate", None) or ""
            self.error = f"ERROR {code}: {str(e).strip().splitlines()[0]}".replace("ERROR : ", "ERROR: ")

    @property
    def running(self) -> bool:
        return self.pending is not None and self.pending.is_alive()


def _describe(cur) -> str:
    if cur.description is None:
        return cur.statusmessage or "ok"
    rows = cur.fetchall()
    cols = [d.name for d in cur.description]
    shown = "; ".join(" | ".join(str(v) for v in r) for r in rows[:8])
    more = f" … ({len(rows)} rows)" if len(rows) > 8 else ""
    return f"{' | '.join(cols)} → {shown or '(no rows)'}{more}"


def _rows(url: str, sql: str, what: str) -> list[str]:
    try:
        with connect(url) as c:
            cur = c.cursor()
            cur.execute(sql)
            rows = cur.fetchall() if cur.description else []
            while cur.nextset():
                rows = cur.fetchall() if cur.description else rows
    except Exception as e:  # noqa: BLE001
        raise ScriptError(f"The {what} failed: {str(e).strip()}") from None
    return [" | ".join(str(v) for v in r) for r in rows]


def run(script: Script, url: str, say: Callable[[str], None] = lambda s: None,
        pause: Callable[[], None] | None = None) -> Outcome:
    out = Outcome()
    if _has_sql(script.setup):
        say("── setup")
        try:
            with connect(url) as c:
                c.execute(script.setup)
        except Exception as e:  # noqa: BLE001
            raise ScriptError(f"The `-- setup` section failed: {str(e).strip()}") from None
    out.before = _rows(url, script.check, "`-- check` query (run once after setup)")
    sessions = {w: _Session(w, url) for w in ("A", "B")}
    control = connect(url)

    def is_blocked(s: _Session) -> bool:
        return bool(control.execute("SELECT cardinality(pg_blocking_pids(%s)) > 0", [s.pid]).fetchone()[0])

    def report(s: _Session) -> None:
        n, step = s.pending_step
        if s.error:
            out.errors.append(f"step {n} ({s.who}): {s.error}")
            say(f"   {s.who} ✗ {s.error}")
        else:
            for r in s.result:
                say(f"   {s.who} → {r}")
        s.pending, s.pending_step = None, None

    def wait(s: _Session, timeout: float) -> str:
        """Wait until the running step finishes ('done') or blocks on a lock ('blocked'); 'timeout' otherwise."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            s.pending.join(0.01)
            if not s.running:
                return "done"
            if is_blocked(s):
                return "blocked"
        return "timeout"

    def finish(s: _Session, why: str) -> bool:
        """Wait for a session's earlier, blocked step to finish. False if it never does."""
        n, _ = s.pending_step
        s.pending.join(STEP_TIMEOUT_S)
        if s.running:
            out.hung = (f"step {n} (session {s.who}) was still waiting for a lock {STEP_TIMEOUT_S:.0f} s later, {why}. "
                        f"Nothing in the script released it: is a COMMIT or ROLLBACK missing in the other session?")
            return False
        catch_up(s)
        return True

    def catch_up(s: _Session) -> None:
        """Report a step that was blocked and has finished since."""
        if s.pending and not s.running:
            say(f"   ({s.who}'s blocked step {s.pending_step[0]} has now finished)")
            report(s)

    try:
        for n, step in enumerate(script.steps, 1):
            s = sessions[step.who]
            other = sessions["B" if step.who == "A" else "A"]
            if s.running and not finish(s, f"when step {n} needed session {s.who} again"):
                return out
            catch_up(s)
            say(f"── step {n} · {step.who}{': ' + step.label if step.label else ''}")
            for line in step.sql.splitlines():
                if line.strip():
                    say(f"   {line}")
            if pause:
                pause()
            s.start(n, step)
            state = wait(s, STEP_TIMEOUT_S)
            if state == "timeout":
                out.hung = f"step {n} (session {step.who}) ran for more than {STEP_TIMEOUT_S:.0f} s without blocking on a lock."
                return out
            if state == "blocked":
                out.blocked.append(f"step {n} ({step.who})")
                say(f"   {step.who} … blocked: waiting for a lock held by {other.who}")
            else:
                report(s)
            # A step that just committed may have released the other session. Let it finish (or block again)
            # before going on, so that every run of the script interleaves the same way.
            if other.running:
                wait(other, SETTLE_S)
            catch_up(other)
        for s in sessions.values():
            if s.running and not finish(s, "after the last step"):
                return out
            catch_up(s)
        for s in sessions.values():
            if s.conn.info.transaction_status != TransactionStatus.IDLE:  # a transaction was left open
                out.open_at_end.append(s.who)
                say(f"   session {s.who} still had a transaction open at the end; it is rolled back")
    finally:
        for s in sessions.values():
            try:
                if s.running:
                    s.conn.cancel()
                    s.pending.join(2)
                s.conn.close()
            except Exception:  # noqa: BLE001
                pass
        control.close()
    say(f"── check{': ' + script.check_label if script.check_label else ''}")
    out.violations = _rows(url, script.check, "`-- check` query")
    for v in out.violations:
        say(f"   ✗ {v}")
    if not out.violations:
        say("   ✓ no rows: the invariant held")
    return out
