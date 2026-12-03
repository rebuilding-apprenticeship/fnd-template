# FND-05 · A bounded worker pool

**AI policy: OFF** · ~6 hours · Competencies: C1 mental models

## Why no tools here

Every service has background work, and every language gives you a pool, an executor or a queue. Agents reach for them automatically, and get the edges wrong just as automatically: unbounded queues, lost tasks on shutdown, an exception that silently kills a worker. Building one by hand shows you where the edges are.

This will feel slow and artificial, like arithmetic by hand for someone who owns a calculator. That's the point: you're building the reference model you'll use for years to judge code that agents write. Nobody checks whether you used AI. If you do, the only person who loses is you.

## Brief

Implement a `WorkerPool` with:

- a fixed number of workers, N;
- a bounded queue of size Q, where `submit()` blocks when the queue is full, **or** returns an error. Your choice: document it, and say who pays for it;
- `submit()` returns a handle the caller can wait on for the result or the error;
- a task that throws must not kill its worker;
- `shutdown(graceful=True)` finishes queued tasks and refuses new ones; `shutdown(graceful=False)` cancels queued tasks and returns them to the caller.

Use only your language's lowest-level primitives: threads, mutexes, condition variables, channels or semaphores. No executor or pool from the standard library or a package (no `concurrent.futures`, `queue.Queue`, `multiprocessing.Pool`, `p-limit`, `p-queue`, …). Nobody checks this either.

- *Python:* `threading.Thread` and `threading.Condition`. The GIL does not make compound operations atomic. Sleep-bound tasks release it.
- *TypeScript:* either a pool over `worker_threads` with `MessageChannel`, or a promise-based concurrency limiter. Choose, and justify the choice in a comment. The second teaches you the event-loop model.

Before you run the load test, write down your **prediction** for throughput and memory use with N=4, Q=100 and 10,000 tasks that each sleep 10 ms. Commit it on its own. Then run it (`python run.py workload`) and explain the difference.

## The pool-driver protocol

The checks can't call your `WorkerPool` directly, so you also write a small **driver**: a program that reads commands and turns them into calls on your pool. Keep it thin; the pool is the exercise. Edit `run.sh` so that this starts it:

```
./run.sh pool-driver --workers <n> --queue <q>
```

It reads **JSON Lines** commands on stdin (one JSON object per line) and writes JSON Lines events on stdout. Nothing else goes on stdout; logs go to stderr. Write each event as one line and flush it straight away (line-buffered output), because `python run.py workload` reads the events while it runs.

**Commands**

| Command | What the driver does |
|---|---|
| `{"op":"submit","id":"t1","sleep_ms":10,"fail":false}` | submit a task to the pool. The task sleeps `sleep_ms`, then throws an error with the message `task t1 failed` if `fail` is true, else returns its id (`"t1"`). A submit may carry other fields (e.g. `payload`); ignore them. |
| `{"op":"shutdown","graceful":true}` | **start** shutting the pool down and go straight on to the next command. Don't wait for the queue to drain. The checks send at most one. |
| `{"op":"wait"}` | stop reading commands until every accepted task has its final event, then write `{"event":"drained"}`. |
| *end of input* (stdin closes) | if there was no shutdown, shut down gracefully. Wait for every worker to stop and every accepted task to have its final event, write `{"event":"shutdown_complete"}`, exit 0. |

If your `submit()` blocks when the queue is full, the driver blocks too and stops reading stdin for a while. That's fine: it's back-pressure.

**Events**

| Event | When |
|---|---|
| `{"event":"ready","full":"block"}` or `"full":"reject"` | first line, once the pool is up. `full` says what your `submit()` does when the queue is full. |
| `{"event":"accepted","id":"t1"}` | `submit()` returned a handle |
| `{"event":"rejected","id":"t1","reason":"queue_full"}` | `submit()` refused because the queue was full (only if you chose to reject) |
| `{"event":"rejected","id":"t1","reason":"shutdown"}` | `submit()` refused because shutdown had started |
| `{"event":"started","id":"t1","worker":2,"t":1234.5}` | written **by the task itself**, first thing when it runs. `t` is milliseconds from a monotonic clock (`time.monotonic()*1000`, `performance.now()`). `worker` is optional. |
| `{"event":"finished","id":"t1","t":1244.6}` | written **by the task itself**, last thing before it returns or throws |
| `{"event":"completed","id":"t1","result":"t1"}` | the handle gave back the task's result |
| `{"event":"failed","id":"t1","error":"task t1 failed"}` | the handle gave back the task's error |
| `{"event":"cancelled","id":"t1"}` | `shutdown(graceful=False)` returned this queued task to the caller |
| `{"event":"drained"}`, `{"event":"shutdown_complete"}` | see the commands above |

Every accepted task ends with exactly one of `completed`, `failed` or `cancelled`. Tasks already running when a non-graceful shutdown starts finish normally and report `completed` or `failed`. `completed` and `failed` must come from the **handle**, not from the task, so that the checks see your errors really reach the caller. Events from different threads must never be mixed within a line.

A short session (block mode, N=1):

```
→ {"op":"submit","id":"a","sleep_ms":50,"fail":false}
→ {"op":"submit","id":"b","sleep_ms":0,"fail":true}
→ (stdin closes)
← {"event":"ready","full":"block"}
← {"event":"accepted","id":"a"}
← {"event":"started","id":"a","worker":0,"t":101.2}
← {"event":"accepted","id":"b"}
← {"event":"finished","id":"a","t":151.4}
← {"event":"completed","id":"a","result":"a"}
← {"event":"started","id":"b","worker":0,"t":151.5}
← {"event":"finished","id":"b","t":151.6}
← {"event":"failed","id":"b","error":"task b failed"}
← {"event":"shutdown_complete"}
```

## The workload

`python run.py workload` runs the prediction experiment through your driver: 10,000 tasks of 10 ms, N=4, Q=100. It reports wall time, throughput and the driver's peak memory. If your pool rejects when full, the tool backs off and resubmits, as a real caller would. `python run.py workload --workers 8 --sleep-ms 1` tries other shapes. It takes about 25 seconds, so write your prediction first.

## Deliverables

- `WorkerPool` source, and the driver, wired into `run.sh`
- your own tests for the pool (run by `./run.sh test`, as in FND-02)
- the chosen full-queue behaviour (block or reject) and why, in a comment at the top of the pool or in `DECISIONS.md`
- `PREDICTION.md` with a **Prediction** section, committed *on its own, before* you run the workload, then a **Result** section: what you measured, and which of your assumptions was wrong. Your reviewer reads the commit history, so the order of commits is part of the deliverable.

## What the checks verify

Run `python run.py check FND-05`. It takes about a minute. In every scenario the checks read your event stream and verify that:

- no task is lost or run twice; each submit gets one `accepted` or `rejected`, and each accepted task exactly one final event;
- never more than N tasks run at once (from the `started`/`finished` timestamps), and all N are used when there's work;
- tasks accepted but not yet finished never exceed N + Q, so the queue really is bounded;
- a throwing task's error reaches its handle, and the worker survives: after 40 failures, N tasks still run at once;
- a graceful shutdown finishes every queued task and rejects new submits straight away, while still draining;
- a non-graceful shutdown cancels and reports every queued task promptly, and running tasks still complete;
- randomised runs with random failures and a random shutdown keep all of the above;
- 100,000 tasks, each carrying a 1 KiB payload, run with the driver's memory (sampled with `ps`) growing by less than 120 MiB;
- `PREDICTION.md` has Prediction and Result sections.

**What they can't judge:** the reasoning in `PREDICTION.md`, whether you used only low-level primitives, whether your own tests are good, and interleavings these runs didn't happen to hit. A pool can pass every check and still have a race. Your reviewer reads the code and your prediction, and may ask you to walk through a scenario.

## Submitting

`python run.py submit FND-05`, then open the pull request it prints and mark FND-05 submitted on the website.
