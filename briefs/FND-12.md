# FND-12 ★ · Ledgerlite: the capstone (gate)

**AI policy: OFF** · ~20 hours (week 8) · Competencies: C1 mental models, C3 debugging, C6 communication

## Why no tools here

The earlier exercises built parts. This one asks you to put them together into a service that a stranger could run, test and trust, and to defend every line of it. When you finish, you will have a personal reference implementation of the things generated code most often gets wrong. You will check later agent output against it for years.

This will feel slow and artificial, like arithmetic by hand for someone who owns a calculator. That's the point: you're building the reference model you'll use for years to judge code that agents write. Nobody checks whether you used AI. If you do, the only person who loses is you.

## Brief

Assemble Ledgerlite into a single, runnable service:

1. HTTP API (your FND-07/08 server): accounts, transfers, balances, history, reports.
2. Postgres for the ledger (FND-09), with migrations you can run from empty.
3. Your WAL-backed KV store (FND-04) for idempotency keys and per-client rate-limit counters. Justify keeping this outside Postgres, or move it in and justify that.
4. Your worker pool (FND-05) for report generation with deadlines (FND-08).
5. A cache (FND-10) and the CLI (FND-11).
6. **A test suite** at three levels: unit, integration (real Postgres and real KV), and a fault suite (crashes, network faults via `flaky`, concurrent transfers).

Then write `LEDGERLITE.md` (max 4 pages):

- architecture in one diagram;
- the three invariants the system guarantees, and *where in the code* each is enforced;
- the five most likely ways it fails in production, and what you would see in the logs for each;
- what you would ask an agent to build next, and what you would check in its output.

The whole contract is [LEDGERLITE-API.md](LEDGERLITE-API.md). This exercise adds three parts of it: the statement report (`POST /accounts/{id}/statement`, on your pool, 2 ms per entry on purpose, with `X-Deadline-Ms`), `GET /debug/reports`, and rate limiting per client, declared in `ledgerlite.json`.

Your KV store can live inside the server process (your `Store`, as FND-07 did) or run as its own process that `./run.sh ledgerlite` starts. Either way, the checks kill everything `run.sh` started with SIGKILL, and restart it with the same `--data-dir` and database.

## The run.sh contract

```
./run.sh migrate                                                   # an empty database in $DATABASE_URL → your schema; safe to run twice
./run.sh ledgerlite --port <n> --data-dir <dir> [--workers <n> --queue <q>] [--cache-capacity <n>] [--no-cache]
./run.sh ledger …                                                  # FND-11's CLI, with LEDGER_URL
./run.sh test-all                                                  # your three levels of tests; under 5 minutes
```

`migrate` and `ledgerlite` run with `DATABASE_URL` set. `--data-dir` is where your KV store keeps its files; after a crash, the server starts again on the same directory and must recover from it.

### ledgerlite.json

At the top of the repo. Your server reads its rate limit from it; the checks read it too, and then expect exactly that limit:

```json
{"rate_limit": {"requests": 100, "window_ms": 1000}}
```

The checks accept 10 to 10000 requests per window, and windows of 100 to 10000 ms. Every request the checks send carries an `X-Client-Id`, which changes every few requests unless a check means to hit your limit, so pick a limit that real clients could live with, not one that dodges the checks.

## Deliverables

- the assembled service, wired into `run.sh` (`migrate`, `ledgerlite`, `ledger`, `test-all`), tagged `v1.0`
- `ledgerlite.json`
- `LEDGERLITE.md`: the four sections above, with these words in their headings so the checks can find them: *architecture*, *invariant*, *fail*, *agent*
- `RUNBOOK.md`: about 10 lines that start Ledgerlite from nothing on a clean machine. Your reviewer runs it literally.
- your test suite, run by `./run.sh test-all` in under 5 minutes: unit, integration (real Postgres, real KV) and fault tests (crashes, `flaky`, concurrent transfers)
- `CACHE.md` and `RETRIES.md` from FND-10 and FND-11, up to date

## What the checks verify

Run `python run.py check FND-12`. It takes about a minute, and needs Postgres. The checks are the floor of this gate, not the gate. They verify:

- `LEDGERLITE.md` is under about 2,500 words and has an architecture section with a diagram (a fenced block or an image), at least three invariants, at least five failure modes (as list items or table rows), and a section on agents; `RUNBOOK.md` is at most 15 lines and mentions `migrate` and `ledgerlite`; `CACHE.md`, `RETRIES.md` and `ledgerlite.json` exist, and the limit in it is in range; `./run.sh test-all` is set up (it is started and stopped after 3 s; the checks don't run your suite);
- `./run.sh migrate` on an empty database creates the FND-09 tables, and running it again changes nothing;
- the API, end to end: about 60 requests covering every endpoint, status and error code in the contract, the error shape and `Content-Type` on every answer, amounts up to 2⁵³ − 1, history pages and `since`; afterwards the ledger is consistent;
- 240 transfers from 8 clients through `flaky` at 30% faults, each retried with its key until it gets a 201: each is in the ledger exactly once, and the balances match;
- one client sending as fast as it can gets 429 `rate_limited`, with `Retry-After`, after at least your limit and (within one window) at most twice it; another client isn't affected; `/healthz` isn't counted; after `Retry-After`, the client is let in again, and a transfer refused with 429 is applied when retried with the same key;
- statements with `--workers 2 --queue 1`: the right totals, at least 2 ms per entry; 404 for an unknown account; 400 for a deadline of `soon`; a 150 ms deadline on 600 ms of work gives 504 `deadline_exceeded` at the deadline and the work stops; with two running and one queued, the next is refused with 503 and `Retry-After` at once, and the three accepted ones finish;
- crash safety: 8 clients send transfers non-stop while the server (and everything `run.sh` started) is killed with SIGKILL 8 times and restarted on the same data directory. Every transfer, retried with its key until it gets a 201, is in the ledger exactly once; the id each client was given is the transfer's real id; balances match the entries; replaying a completed transfer with its key returns the original response and applies nothing;
- a smoke load: 16 clients for 5 s, reads, transfers and history; only expected statuses, p99 under 2 s, the invariants hold, and balances match the entries;
- 40 transfers through the CLI and `flaky` at 30% faults, each exactly once;
- the staleness contract in `CACHE.md` still holds, and the cache still hits.

The curriculum's hidden acceptance suite, its 300 random kills and its planted mutants are scaled down to what runs in a minute on a laptop. Your reviewers apply mutants of their own to your code and run your `./run.sh test-all`: your tests should catch your own regressions. Timing checks allow 150 ms of slack, or more with `FND_TIMING_SLACK_MS`; say so in your pull request if you need it.

**What they can't judge:** whether your invariants are mapped to the right lines of code, whether your failure analysis names specific signals rather than generic risks, whether the "what to check in agent output" section is usable, whether your tests would catch a removed `FOR UPDATE` or a missing `fsync`, whether `RUNBOOK.md` works on a clean machine, and your design. These are the heart of the gate. Two reviewers cover them: your reviewer in an async written review, and a second senior, who hasn't seen your code, in a 30-minute live explain-back.

## Submitting

`python run.py submit FND-12`, then tag the release (`git tag v1.0 && git push origin v1.0`), open the pull request `python run.py submit` printed, and mark FND-12 submitted on the website.
