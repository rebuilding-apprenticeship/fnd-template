"""Drive `./run.sh pool-driver` (FND-05): send a script of commands, collect the events, check invariants.

The protocol is in course/briefs/FND-05.md. Checks write every command up front and close stdin, so a driver
never has to answer interactively. They read stdout on a separate thread, so a driver whose submit()
blocks while the queue is full simply stops reading stdin for a while (that's back-pressure, and fine).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Iterable, Iterator

from harness.proc import NOT_SET_UP, REPO, RUN_SH, NotSetUp

TERMINAL = ("completed", "failed", "cancelled")
STALL_S = 5.0
WHERE = "Look at your pool-driver (the `pool-driver` line in run.sh) and course/briefs/FND-05.md, 'The pool-driver protocol'."


def submit(tid: str, sleep_ms: int = 0, fail: bool = False, **extra) -> dict:
    return {"op": "submit", "id": tid, "sleep_ms": sleep_ms, "fail": fail, **extra}


def shutdown(graceful: bool) -> dict:
    return {"op": "shutdown", "graceful": graceful}


WAIT = {"op": "wait"}


def group_rss_kb(pgid: int) -> int | None:
    """Resident memory (KiB) of every process in a process group. `ps -A -o pgid=,rss=` works on macOS and Linux."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pgid=,rss="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    total, seen = 0, False
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == str(pgid) and parts[1].isdigit():
            total += int(parts[1])
            seen = True
    return total if seen else None


@dataclass
class Run:
    workers: int
    queue: int
    commands: list[dict]
    events: list[dict] = field(default_factory=list)
    exit_code: int | None = None
    timed_out: bool = False
    stalled: bool = False
    bad_lines: list[str] = field(default_factory=list)
    stderr_tail: str = ""
    rss_baseline_kb: int | None = None
    rss_peak_kb: int | None = None
    elapsed: float = 0.0

    @property
    def mode(self) -> str | None:
        return self.events[0].get("full") if self.events and self.events[0].get("event") == "ready" else None

    def of(self, kind: str) -> list[dict]:
        return [e for e in self.events if e.get("event") == kind]

    def ids(self, kind: str) -> set[str]:
        return {e.get("id") for e in self.of(kind)}

    def context(self, n: int = 12) -> str:
        last = "\n".join(json.dumps(e) for e in self.events[-n:]) or "(no events)"
        s = f"Last {min(n, len(self.events))} of {len(self.events)} events:\n{last}"
        if self.stderr_tail:
            s += f"\n\nLast lines on stderr:\n{self.stderr_tail}"
        return s


def drive(workers: int, queue: int, commands: Iterable[dict] | list[dict], timeout: float = 30.0,
          sample_rss: bool = False, pad: int = 0) -> Run:
    """Start the driver, stream `commands` to it, close stdin, collect events until it exits.
    `pad` adds an opaque `payload` string of that many bytes to every submit (for the memory check)."""
    cmds = list(commands)
    payload = "x" * pad
    run = Run(workers, queue, cmds)
    proc = subprocess.Popen(
        ["sh", str(RUN_SH), "pool-driver", "--workers", str(workers), "--queue", str(queue)],
        cwd=REPO, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True, bufsize=1024 * 1024,
    )
    ready = threading.Event()
    stderr_lines: list[str] = []

    def read_out() -> None:
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
                if not isinstance(ev, dict):
                    raise ValueError
            except ValueError:
                if len(run.bad_lines) < 5:
                    run.bad_lines.append(line[:200])
                continue
            run.events.append(ev)
            ready.set()
        ready.set()

    def read_err() -> None:
        for raw in proc.stderr:
            stderr_lines.append(raw.decode("utf-8", "replace").rstrip())
            del stderr_lines[:-15]

    def write_in() -> None:
        try:
            for c in cmds:
                if pad and c.get("op") == "submit":
                    c = {**c, "payload": payload}
                proc.stdin.write((json.dumps(c, separators=(",", ":")) + "\n").encode())
        except (BrokenPipeError, OSError, ValueError):
            pass  # the driver exited early; what it wrote says why
        finally:
            try:
                proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

    stop_sampling = threading.Event()

    def sample() -> None:
        while not stop_sampling.is_set():
            kb = group_rss_kb(proc.pid)
            if kb is not None:
                run.rss_peak_kb = max(run.rss_peak_kb or 0, kb)
            stop_sampling.wait(0.1)

    threads = [threading.Thread(target=f, daemon=True) for f in (read_out, read_err)]
    if sample_rss:
        threads.append(threading.Thread(target=sample, daemon=True))
    for t in threads:
        t.start()
    # Take the baseline before writing anything, so it measures an idle driver.
    if sample_rss:
        ready.wait(10)
        time.sleep(0.2)
        run.rss_baseline_kb = group_rss_kb(proc.pid)
    writer = threading.Thread(target=write_in, daemon=True)
    writer.start()

    # Stop early if the driver goes quiet: no scenario has a task longer than a fraction of a second,
    # so STALL_S with no new event means it is stuck (a dead worker, a missed notify, no exit at EOF).
    start = time.monotonic()
    seen, last_progress = 0, start
    while True:
        try:
            run.exit_code = proc.wait(timeout=0.25)
            break
        except subprocess.TimeoutExpired:
            pass
        now = time.monotonic()
        if len(run.events) != seen:
            seen, last_progress = len(run.events), now
        if now - start > timeout or now - last_progress > STALL_S:
            run.stalled = now - last_progress > STALL_S
            break
    if run.exit_code is None:
        run.timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        run.exit_code = proc.wait(timeout=10)
    run.elapsed = time.monotonic() - start
    stop_sampling.set()
    for t in threads:
        t.join(5)
    writer.join(5)
    for f in (proc.stdout, proc.stderr):
        try:
            f.close()
        except OSError:
            pass
    run.stderr_tail = "\n".join(stderr_lines)

    if run.exit_code == NOT_SET_UP and not run.events:
        raise NotSetUp(
            "`./run.sh pool-driver` isn't set up yet.\n"
            "Edit run.sh so that `pool-driver` starts your driver (see the comments in run.sh and course/briefs/FND-05.md).\n\n"
            f"run.sh said:\n{run.stderr_tail or '(nothing)'}"
        )
    return run


def problems(run: Run, *, allow_cancel: bool = True) -> list[str]:
    """Every invariant the event stream must satisfy, whatever the scenario. Returns plain-language problems."""
    p: list[str] = []
    n, q = run.workers, run.queue
    if run.timed_out:
        if run.stalled:
            p.append(f"The driver wrote nothing for {STALL_S:.0f} s and hadn't exited, so the checks stopped it. Expected "
                     "it to keep running tasks and to exit once stdin closed and every task had finished. Is a worker "
                     "dead or waiting on a condition nobody signals, or does end-of-input not trigger shutdown?")
        else:
            p.append("The driver was still running after the time limit. Expected it to exit once stdin closed and every "
                     "task had finished. Is a worker stuck, or does end-of-input not trigger shutdown?")
    if run.bad_lines:
        p.append("Some stdout lines weren't JSON objects (one event per line, nothing else on stdout; logs go to stderr):\n  "
                 + "\n  ".join(run.bad_lines))
    if run.mode not in ("block", "reject"):
        first = json.dumps(run.events[0]) if run.events else "(nothing)"
        p.append('The first event should be {"event":"ready","full":"block"} or {"event":"ready","full":"reject"}. '
                 f"It was: {first}")
    if run.exit_code not in (0, None) and not run.timed_out:
        p.append(f"The driver exited with code {run.exit_code}; expected 0.")
    if not run.timed_out and (not run.events or run.events[-1].get("event") != "shutdown_complete"):
        p.append('The last event should be {"event":"shutdown_complete"}, written after stdin closed and every '
                 "accepted task had its final event.")

    submits = [c for c in run.commands if c.get("op") == "submit"]
    after_shutdown: set[str] = set()
    seen_shutdown = False
    for c in run.commands:
        if c.get("op") == "shutdown":
            seen_shutdown = True
        elif c.get("op") == "submit" and seen_shutdown:
            after_shutdown.add(c["id"])
    graceful_only = all(c.get("graceful", True) for c in run.commands if c.get("op") == "shutdown")
    by_id: dict[str, Counter] = defaultdict(Counter)
    for e in run.events:
        if "id" in e:
            by_id[e["id"]][e.get("event")] += 1
    known = {c["id"] for c in submits}
    unknown = sorted(set(by_id) - known)
    if unknown:
        p.append(f"Events for ids that were never submitted: {unknown[:5]}")

    lost, twice, both, ghosts, wrong_reason = [], [], [], [], []
    for c in submits:
        tid, counts = c["id"], by_id.get(c["id"], Counter())
        acc, rej = counts["accepted"], counts["rejected"]
        terminal = sum(counts[k] for k in TERMINAL)
        if acc + rej != 1:
            both.append(f"{tid} (accepted {acc}×, rejected {rej}×)")
            continue
        if rej:
            if sum(counts.values()) != 1:
                ghosts.append(tid)
            continue
        if counts["started"] > 1 or counts["finished"] > 1 or terminal > 1:
            twice.append(f"{tid} ({dict(counts)})")
        elif terminal == 0 and not run.timed_out:
            lost.append(tid)
    if both:
        p.append(f"Each submit should get exactly one `accepted` or `rejected`. These didn't: {both[:5]}")
    if lost:
        p.append(f"{len(lost)} accepted task(s) never got a final event (completed, failed or cancelled), so they were "
                 f"lost: {lost[:8]}{' …' if len(lost) > 8 else ''}")
    if twice:
        p.append(f"{len(twice)} task(s) ran or were reported more than once: {twice[:5]}")
    if ghosts:
        p.append(f"Rejected tasks must not run or be reported again, but these were: {ghosts[:5]}")

    for e in run.of("rejected"):
        reason = e.get("reason")
        tid = e.get("id")
        if tid in after_shutdown:
            if reason != "shutdown":
                wrong_reason.append(f"{tid}: reason {reason!r}, expected 'shutdown' (it was submitted after shutdown)")
        elif reason != "queue_full" or run.mode != "reject":
            wrong_reason.append(f"{tid}: reason {reason!r}" + (" (your driver said full=block, so submit should wait, not reject)" if run.mode == "block" else ""))
    for tid in after_shutdown:
        if by_id.get(tid, Counter())["accepted"]:
            wrong_reason.append(f"{tid} was accepted although it was submitted after shutdown")
    if wrong_reason:
        p.append("Wrong rejections:\n  " + "\n  ".join(wrong_reason[:6]))

    # Per-task order and outcome.
    order: list[str] = []
    state: dict[str, set] = defaultdict(set)
    fail_flag = {c["id"]: bool(c.get("fail")) for c in submits}
    for e in run.events:
        kind, tid = e.get("event"), e.get("id")
        if tid is None or kind in ("accepted", "rejected"):
            continue
        s = state[tid]
        if kind == "finished" and "started" not in s:
            order.append(f"{tid}: `finished` before `started`")
        if kind in ("completed", "failed") and "finished" not in s:
            order.append(f"{tid}: `{kind}` before the task's own `finished` event")
        if kind == "cancelled" and "started" in s:
            order.append(f"{tid}: `cancelled` after it had started (only queued tasks can be cancelled)")
        if kind == "completed":
            if fail_flag.get(tid):
                order.append(f"{tid}: should fail (fail=true) but was reported `completed`")
            elif e.get("result") != tid:
                order.append(f"{tid}: completed with result {e.get('result')!r}; expected the task's return value, its id {tid!r}")
        if kind == "failed":
            if not fail_flag.get(tid):
                order.append(f"{tid}: reported `failed` but was submitted with fail=false. error: {e.get('error')!r}")
            elif f"task {tid} failed" not in str(e.get("error", "")):
                order.append(f"{tid}: failed, but `error` was {e.get('error')!r}; expected it to contain the message the task "
                             f"threw, 'task {tid} failed'. Does the error reach the handle?")
        if kind == "cancelled" and (graceful_only or not allow_cancel):
            order.append(f"{tid}: cancelled, but only a graceful shutdown was asked for, which must finish queued tasks")
        s.add(kind)
    if order:
        p.append("Events out of order or with the wrong outcome:\n  " + "\n  ".join(order[:8]))

    untimed = [e.get("id") for e in run.events if e.get("event") in ("started", "finished")
               and not isinstance(e.get("t"), (int, float))]
    if untimed:
        p.append(f"`started` and `finished` events need `t`, a number of milliseconds from a monotonic clock. "
                 f"These didn't have one: {untimed[:5]}")
    over = max_overlap(run)
    if over[0] > n:
        p.append(f"{over[0]} tasks were running at once (from the started/finished timestamps, around t={over[1]:.1f} ms); "
                 f"the pool has only {n} workers.")

    # Queue bound: tasks accepted but not yet finished (or cancelled) can never exceed N running + Q queued.
    in_flight, worst, at = 0, 0, 0
    for i, e in enumerate(run.events):
        k = e.get("event")
        if k == "accepted":
            in_flight += 1
        elif k in ("finished", "cancelled"):
            in_flight -= 1
        if in_flight > worst:
            worst, at = in_flight, i
    if worst > n + q:
        p.append(f"At event #{at}, {worst} tasks had been accepted and not yet finished. With {n} workers and a queue of "
                 f"{q}, at most {n + q} can be (running + queued). The queue isn't bounded, or `finished` is written late "
                 f"(the task itself should write it, before it returns).")
    return p


def max_overlap(run: Run, ids: set[str] | None = None) -> tuple[int, float]:
    """Most tasks running at the same moment, from started/finished `t`. Ties: finish counts before start."""
    starts = {e["id"]: e.get("t") for e in run.of("started") if ids is None or e["id"] in ids}
    ends = {e["id"]: e.get("t") for e in run.of("finished") if ids is None or e["id"] in ids}
    points = []
    for tid, t0 in starts.items():
        if not isinstance(t0, (int, float)):
            continue
        t1 = ends.get(tid)
        points.append((t0, 1))
        points.append((t1 if isinstance(t1, (int, float)) else float("inf"), -1))
    points.sort(key=lambda x: (x[0], x[1]))
    cur = best = 0
    when = 0.0
    for t, d in points:
        cur += d
        if cur > best:
            best, when = cur, t
    return best, when


def stream(n: int, prefix: str = "t", **kw) -> Iterator[dict]:
    for i in range(n):
        yield submit(f"{prefix}{i}", **kw)
