# FND-05 checks

Run with `python run.py check FND-05` (about a minute). They drive `./run.sh pool-driver --workers N --queue Q` with the protocol in `course/briefs/FND-05.md` and judge only the events it writes.

Every scenario checks the same invariants: each submit gets one `accepted` or `rejected`; each accepted task gets exactly one final event; nothing runs twice; at most N tasks run at once (from `started`/`finished` timestamps); accepted-but-unfinished tasks never exceed N + Q; failures reach the handle with the task's message; rejections have the right reason; the stream starts with `ready` and ends with `shutdown_complete`.

| Check | What it verifies |
|---|---|
| `test_prediction_md` | `PREDICTION.md` exists with Prediction and Result headings |
| `test_every_task_runs_exactly_once` | 600 short tasks: the invariants; in block mode, all 600 complete |
| `test_uses_exactly_n_workers` | 24 tasks of 120 ms on 3 workers: exactly 3 run at once |
| `test_queue_bound_is_respected` | 20 tasks of 100 ms into a queue of 5: block mode completes all; reject mode accepts between Q and N + Q |
| `test_failing_tasks_dont_kill_workers` | 40 throwing tasks, `wait`, then 16 tasks still run N at a time |
| `test_graceful_shutdown_finishes_queue_and_refuses_new` | queued tasks complete; later submits are rejected while the queue drains |
| `test_non_graceful_shutdown_cancels_queued` | every never-started task is reported `cancelled`, before the running ones finish; running ones complete |
| `test_random_stress[0-5]` | random N, Q, sleeps, 10% failures, random shutdown kind and moment, `wait`s |
| `test_memory_stays_bounded` | 100,000 tasks with a 1 KiB payload each; the driver's resident memory (`ps`, whole process group) grows by under 120 MiB |

**Cannot judge:** the reasoning in `PREDICTION.md`, or whether it was committed before the run (the reviewer reads the commit history); whether only low-level primitives were used; the quality of your own tests; interleavings these runs didn't hit. The curriculum's race-detector run has no Python or TypeScript equivalent here.
