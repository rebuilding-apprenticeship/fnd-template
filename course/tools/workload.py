"""FND-05 workload generator: the prediction experiment, through your pool-driver.

    python run.py workload                                   # N=4, Q=100, 10,000 tasks of 10 ms
    python run.py workload --workers 8 --tasks 2000   # anything else you want to try

Starts `./run.sh pool-driver --workers N --queue Q`, submits the tasks as fast as the driver will take
them, closes stdin, and reports wall time, throughput, how many tasks were accepted or rejected, and the
driver's peak resident memory (sampled with `ps`). Write your prediction in PREDICTION.md first.

Standard library only: run it with `uv run --project course/checks python course/tools/workload.py` or plain python3.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]  # course/tools/workload.py: the top of the repository


def rss_kb(pgid: int) -> int | None:
    try:
        out = subprocess.run(["ps", "-A", "-o", "pgid=,rss="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    vals = [int(r) for g, r in (l.split() for l in out.splitlines() if len(l.split()) == 2) if g == str(pgid) and r.isdigit()]
    return sum(vals) if vals else None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--queue", type=int, default=100)
    ap.add_argument("--tasks", type=int, default=10_000)
    ap.add_argument("--sleep-ms", type=int, default=10)
    a = ap.parse_args()

    proc = subprocess.Popen(
        ["sh", str(REPO / "run.sh"), "pool-driver", "--workers", str(a.workers), "--queue", str(a.queue)],
        cwd=REPO, stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True,
    )
    counts: dict[str, int] = {}
    ready = threading.Event()
    first_line: list[str] = []
    cond = threading.Condition()
    state = {"in_flight": 0, "retry": []}

    def read() -> None:
        for raw in proc.stdout:
            try:
                ev = json.loads(raw)
            except ValueError:
                ev = {"event": "not JSON"}
            kind = ev.get("event", "?")
            if not first_line:
                first_line.append(raw.decode(errors="replace").strip())
                ready.set()
            counts[kind] = counts.get(kind, 0) + 1
            with cond:
                if kind in ("completed", "failed", "cancelled"):
                    state["in_flight"] -= 1
                elif kind == "rejected" and ev.get("reason") == "queue_full":
                    state["in_flight"] -= 1
                    state["retry"].append(ev.get("id"))
                cond.notify_all()
        ready.set()
        with cond:
            cond.notify_all()

    peak = [0]
    done = threading.Event()

    def sample() -> None:
        while not done.is_set():
            kb = rss_kb(proc.pid)
            if kb:
                peak[0] = max(peak[0], kb)
            done.wait(0.1)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    if not ready.wait(15) or not first_line:
        proc.kill()
        print("The driver didn't write its ready event within 15 s. Is `pool-driver` set up in run.sh, and does it "
              "flush stdout after each event?", file=sys.stderr)
        return 1
    rejecting = '"reject"' in first_line[0]
    base = rss_kb(proc.pid)
    threading.Thread(target=sample, daemon=True).start()

    def send(tid: str) -> None:
        proc.stdin.write(f'{{"op":"submit","id":"{tid}","sleep_ms":{a.sleep_ms},"fail":false}}\n'.encode())
        proc.stdin.flush()

    # A driver that blocks when the queue is full pushes back by not reading stdin: just write.
    # One that rejects needs the caller to back off and retry, as real callers would: keep at most
    # N + Q tasks in flight, and resubmit each rejected task once something finishes.
    start = time.monotonic()
    retries = 0
    try:
        pending = [f"w{i}" for i in range(a.tasks)][::-1]
        while pending or (rejecting and state["retry"]):
            if rejecting:
                with cond:
                    while state["in_flight"] >= a.workers + a.queue and proc.poll() is None:
                        cond.wait(1)
                    if state["retry"]:
                        tid = state["retry"].pop()
                        retries += 1
                    elif pending:
                        tid = pending.pop()
                    else:
                        cond.wait(0.05)
                        continue
                    state["in_flight"] += 1
            else:
                tid = pending.pop()
            send(tid)
            if rejecting and not pending:
                with cond:  # wait for stragglers that may still be rejected
                    while state["in_flight"] > 0 and not state["retry"] and proc.poll() is None:
                        cond.wait(1)
        proc.stdin.close()
    except BrokenPipeError:
        pass
    code = proc.wait()
    elapsed = time.monotonic() - start
    done.set()
    reader.join(5)

    ideal = a.tasks * a.sleep_ms / 1000 / a.workers
    completed = counts.get("completed", 0)
    print(f"driver:      {first_line[0]}")
    print(f"workload:    {a.tasks} tasks × {a.sleep_ms} ms, workers={a.workers}, queue={a.queue}")
    print(f"wall time:   {elapsed:.2f} s   (if workers never idled and cost nothing: {ideal:.2f} s)")
    print(f"throughput:  {completed / elapsed:.0f} completed tasks/s")
    print(f"outcomes:    accepted {counts.get('accepted', 0)}, rejected {counts.get('rejected', 0)}, "
          f"completed {completed}, failed {counts.get('failed', 0)}"
          + (f", resubmitted after rejection {retries}" if rejecting else ""))
    if base and peak[0]:
        print(f"memory:      {base / 1024:.0f} MiB at start, peak {peak[0] / 1024:.0f} MiB (resident, whole process group)")
    if code != 0:
        print(f"note: the driver exited with code {code}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
