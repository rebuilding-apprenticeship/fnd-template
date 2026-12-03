"""FND-05 · A bounded worker pool.

The checks drive your pool through `./run.sh pool-driver --workers N --queue Q` (protocol in
course/briefs/FND-05.md) and judge only the event stream it writes. In every scenario they check that:
no task is lost or run twice; never more than N tasks run at once; tasks accepted and not yet finished
never exceed N + Q; failures reach the handle; rejections have the right reason.

Scenarios: plain load; all N workers really used; a small queue under pressure; failing tasks;
graceful and non-graceful shutdown; randomised stress with random failures and random shutdowns;
100,000 tasks with memory sampled from outside.

What they cannot judge (your reviewer will): the reasoning in PREDICTION.md, whether you used only
low-level primitives, whether your own tests are any good, and whether the pool is correct under
interleavings these runs didn't happen to hit.
"""

from __future__ import annotations

import random
import re

import pytest

from harness.driver import WAIT, WHERE, drive, max_overlap, problems, shutdown, stream, submit
from harness.proc import REPO, NotSetUp

# The memory check: 100k submits, each carrying a 1 KiB payload. A pool that keeps every task, handle
# or result would hold well over 100 MiB of them. A bounded one holds about N + Q.
MEMORY_TASKS = 100_000
MEMORY_PAD = 1024
MEMORY_LIMIT_MB = 120


def _drive(*a, **kw):
    try:
        return drive(*a, **kw)
    except NotSetUp as e:
        msg = str(e)
    pytest.fail(msg, pytrace=False)  # outside the except, so no chained traceback


def _assert_clean(run, what: str, **kw) -> None:
    found = problems(run, **kw)
    if found:
        pytest.fail(
            f"Scenario: {what} (workers={run.workers}, queue={run.queue}, {sum(1 for c in run.commands if c.get('op') == 'submit')} submits).\n\n"
            + "\n\n".join(f"- {x}" for x in found)
            + f"\n\n{WHERE}\n\n{run.context()}",
            pytrace=False,
        )


def _fail(run, what: str, msg: str) -> None:
    pytest.fail(f"Scenario: {what} (workers={run.workers}, queue={run.queue}).\n\n{msg}\n\n{WHERE}\n\n{run.context()}", pytrace=False)


def test_prediction_md():
    path = REPO / "PREDICTION.md"
    assert path.exists(), (
        "PREDICTION.md doesn't exist yet. Write your prediction for N=4, Q=100, 10,000 tasks of 10 ms "
        "*before* you run `python run.py workload`, and commit it on its own. See course/briefs/FND-05.md."
    )
    text = path.read_text(encoding="utf-8")
    heads = [h.lower() for h in re.findall(r"^#+\s*(.+)$", text, flags=re.M)]
    missing = [w for w in ("prediction", "result") if not any(w in h for h in heads)]
    assert not missing, (
        f"PREDICTION.md needs a heading for each of: Prediction, Result. Missing: {', '.join(missing)}. "
        "The Result section says what you measured and explains the difference."
    )


def test_every_task_runs_exactly_once():
    rnd = random.Random(5)
    cmds = [submit(f"t{i}", sleep_ms=rnd.choice((0, 0, 1, 2))) for i in range(600)]
    run = _drive(4, 16, cmds)
    _assert_clean(run, "600 short tasks, then end of input")
    if run.mode == "block" and len(run.ids("completed")) != 600:
        _fail(run, "600 short tasks", f"Your driver blocks when the queue is full, so all 600 should complete. "
              f"{len(run.ids('completed'))} did.")


def test_uses_exactly_n_workers():
    cmds = list(stream(24, sleep_ms=120))
    run = _drive(3, 30, cmds)
    _assert_clean(run, "24 tasks of 120 ms on 3 workers")
    most, _ = max_overlap(run)
    if most != 3:
        _fail(run, "24 tasks of 120 ms on 3 workers",
              f"Expected 3 tasks running at once for most of the run (there's always work queued). "
              f"At most {most} ran together, so some workers sat idle or never started.")


def test_queue_bound_is_respected():
    n, q = 2, 5
    cmds = list(stream(20, sleep_ms=100))
    run = _drive(n, q, cmds)
    _assert_clean(run, "20 tasks of 100 ms into a queue of 5")
    accepted = len(run.ids("accepted"))
    if run.mode == "reject":
        if not (q <= accepted <= n + q) or len(run.ids("rejected")) != 20 - accepted:
            _fail(run, "20 tasks of 100 ms into a queue of 5",
                  f"Your driver rejects when the queue is full. All 20 submits arrive before the first task can finish, "
                  f"so expected between {q} and {n + q} accepted and the rest rejected with reason 'queue_full'. "
                  f"Got {accepted} accepted, {len(run.ids('rejected'))} rejected.")
    elif len(run.ids("completed")) != 20:
        _fail(run, "20 tasks of 100 ms into a queue of 5",
              f"Your driver blocks when the queue is full, so all 20 should eventually complete. {len(run.ids('completed'))} did.")


def test_failing_tasks_dont_kill_workers():
    n = 4
    cmds = [submit(f"bad{i}", sleep_ms=1, fail=True) for i in range(40)] + [WAIT]
    cmds += list(stream(16, prefix="good", sleep_ms=150))
    run = _drive(n, 100, cmds)
    what = "40 tasks that throw, then 16 tasks of 150 ms"
    _assert_clean(run, what)
    if len(run.ids("failed")) != 40:
        _fail(run, what, f"Expected 40 `failed` events, one per throwing task. Got {len(run.ids('failed'))}.")
    if "drained" not in {e.get("event") for e in run.events}:
        _fail(run, what, 'After {"op":"wait"} the driver should write {"event":"drained"} once every accepted task has its final event.')
    good = {f"good{i}" for i in range(16)}
    most, _ = max_overlap(run, good)
    if len(run.ids("completed") & good) != 16 or most != n:
        _fail(run, what, f"After the failures, all {n} workers should still be alive: expected the 16 later tasks to "
              f"complete with {n} running at once. {len(run.ids('completed') & good)} completed, at most {most} at once. "
              "A task that throws must not kill its worker.")


def test_graceful_shutdown_finishes_queue_and_refuses_new():
    cmds = list(stream(8, sleep_ms=200)) + [shutdown(True)] + [submit("late1"), submit("late2")]
    run = _drive(2, 10, cmds)
    what = "8 tasks of 200 ms on 2 workers, graceful shutdown, then 2 more submits"
    _assert_clean(run, what)
    done = run.ids("completed")
    if len(done & {f"t{i}" for i in range(8)}) != 8:
        _fail(run, what, f"A graceful shutdown finishes every queued task. Expected 8 completed, got {len(done)}.")
    pos = {(e.get("event"), e.get("id")): i for i, e in enumerate(run.events)}
    last_finish = max(i for i, e in enumerate(run.events) if e.get("event") == "finished")
    late = [pos.get(("rejected", t)) for t in ("late1", "late2")]
    if any(i is None or i > last_finish for i in late):
        _fail(run, what, "Submits after a graceful shutdown must be rejected straight away (reason 'shutdown'), "
              "while the queue is still draining, not after it. Does your `shutdown` command wait for the queue "
              "before reading the next command? It should only start the shutdown.")


def test_non_graceful_shutdown_cancels_queued():
    cmds = list(stream(12, sleep_ms=300)) + [shutdown(False), submit("late")]
    run = _drive(2, 12, cmds)
    what = "12 tasks of 300 ms on 2 workers, then shutdown(graceful=false)"
    _assert_clean(run, what)
    started, cancelled = run.ids("started"), run.ids("cancelled")
    accepted = run.ids("accepted")
    if accepted - started != cancelled:
        _fail(run, what, f"Every accepted task that never started should be reported `cancelled`. "
              f"Not started: {sorted(accepted - started)}; cancelled: {sorted(cancelled)}.")
    if len(cancelled) < 8:
        _fail(run, what, f"Expected about 10 queued tasks to be cancelled (2 workers busy for 300 ms each). Only "
              f"{len(cancelled)} were. Did queued tasks keep running after shutdown(graceful=false)?")
    first_finish = min((i for i, e in enumerate(run.events) if e.get("event") == "finished"), default=len(run.events))
    if any(e.get("event") == "cancelled" and i > first_finish for i, e in enumerate(run.events)):
        _fail(run, what, "Cancelled tasks should be reported when shutdown(graceful=false) returns them, not after "
              "the running tasks finish. Your shutdown seems to wait for the running tasks first.")
    if len(run.ids("completed")) != len(started):
        _fail(run, what, "Tasks already running when shutdown(graceful=false) is called should still finish and report "
              f"`completed`. {len(started)} started, {len(run.ids('completed'))} completed.")


@pytest.mark.parametrize("seed", range(6))
def test_random_stress(seed):
    rnd = random.Random(1000 + seed)
    n, q, total = rnd.randint(1, 8), rnd.choice((1, 2, 5, 16, 64)), 1500
    cut = rnd.randint(total // 3, total)
    graceful = rnd.random() < 0.5
    cmds = []
    for i in range(total):
        if i == cut:
            cmds.append(shutdown(graceful))
        elif rnd.random() < 0.004:
            cmds.append(WAIT)
        cmds.append(submit(f"s{i}", sleep_ms=rnd.choice((0, 0, 0, 1, 2)), fail=rnd.random() < 0.1))
    if cut == total:
        cmds.append(shutdown(graceful))
    cmds += [submit(f"after{i}") for i in range(20)]
    run = _drive(n, q, cmds, timeout=60)
    _assert_clean(run, f"random stress #{seed}: {total} tasks, 10% throw, shutdown(graceful={str(graceful).lower()}) after {cut}")


def test_memory_stays_bounded():
    rnd = random.Random(7)
    cmds = [submit(f"m{i}", fail=rnd.random() < 0.1) for i in range(MEMORY_TASKS)]
    run = _drive(4, 100, cmds, timeout=100, sample_rss=True, pad=MEMORY_PAD)
    what = f"{MEMORY_TASKS:,} instant tasks with a {MEMORY_PAD}-byte payload each, 10% throw"
    _assert_clean(run, what)
    if run.rss_baseline_kb is None or run.rss_peak_kb is None:
        pytest.skip("Couldn't read the driver's memory with `ps` on this machine, so memory wasn't checked.")
    grew_mb = (run.rss_peak_kb - run.rss_baseline_kb) / 1024
    if grew_mb > MEMORY_LIMIT_MB:
        _fail(run, what, f"The driver's resident memory grew by {grew_mb:.0f} MiB (from {run.rss_baseline_kb // 1024} MiB "
              f"at start to a peak of {run.rss_peak_kb // 1024} MiB). Expected under {MEMORY_LIMIT_MB} MiB: a bounded pool "
              f"holds about N + Q = 104 tasks at a time. Look for anything that keeps every task, handle or result: "
              f"a list of all handles, a results map that is never cleared, an unbounded queue.")
