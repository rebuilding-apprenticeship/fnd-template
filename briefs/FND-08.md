# FND-08 · Timeouts, deadlines and cancellation

**AI policy: OFF** · ~8 hours · Competencies: C1 mental models, C3 debugging

## Why no tools here

"Add a timeout" is a common instruction to an agent, and it usually produces a timeout around one call. Real systems need a *deadline* that propagates: when the client has given up, every piece of work done for that client is waste, and possibly harm. Getting this right by hand shows you what is missing when it is absent.

This will feel slow and artificial, like arithmetic by hand for someone who owns a calculator. That's the point: you're building the reference model you'll use for years to judge code that agents write. Nobody checks whether you used AI. If you do, the only person who loses is you.

## Brief

Add a background job to your FND-07 HTTP server: `POST /reports/{prefix}` computes a summary over all keys with the prefix, slowly on purpose (5 ms per key), using your FND-05 `WorkerPool`.

1. The client may send `X-Deadline-Ms`. The server enforces it end to end: the HTTP handler, the queue wait, and the work itself.
2. If the client disconnects, in-flight work for that request is cancelled within 100 ms.
3. Distinguish in your responses: deadline exceeded (`504`), queue full (`503` with `Retry-After`), client cancelled (no response, but logged).
4. No thread, task or timer may outlive its request.

Write `FAILURE.md`: a table of every way a report request can end, what the client sees, what is logged, and what resources are released.

Language notes:

- *Python:* `threading.Event` for cancellation, or `asyncio.timeout`/`wait_for` if your server is asyncio. You can't kill a thread: the task has to notice. Where does it look?
- *TypeScript:* `AbortController` and `AbortSignal`; pass the signal everywhere, including into every wait. `setTimeout` can't wait longer than 2³¹−1 ms (about 24.8 days): a longer delay fires after 1 ms.

## The run.sh contract

The same program as FND-07, with two more flags:

```
./run.sh http --port <n> --data-dir <dir> --workers <n> --queue <q>
```

`--workers` and `--queue` are your pool's N and Q. The checks always pass both. Your pool's submit must be able to say "full" without blocking, so that the server can answer `503`; if your FND-05 pool blocks, add a non-blocking way to submit.

### The report

`POST /reports/{prefix}` (empty body, `Content-Length: 0`) summarises every key that starts with `prefix`, in one pool task:

- for each key, sorted: wait 5 ms, then read its value and count it;
- after each key, add 1 to `keys_processed` (below);
- answer `200` with a JSON body: `{"prefix": "r.", "keys": 40, "bytes": 820}`, where `keys` is how many keys it counted and `bytes` the total length of their values.

One report is one task, and it walks its keys one after another: don't split it across workers.

### Headers

| Header | Meaning |
|---|---|
| `X-Deadline-Ms: <n>` | the client gives up after `<n>` milliseconds, counted from when your server has read the request's headers. Anything absurd (`0`, negative, `10⁹`, not a number) is yours to handle and to justify in `FAILURE.md`; the checks accept `400` or `504` for `0` and negatives, `400` for non-numbers, and expect a huge deadline to be honoured as a long one. No header: no deadline. |
| `X-Request-Id: <id>` | the client's name for the request. Put it in every log line about the request. If there isn't one, make one up. |

### Endings

| Ending | Response |
|---|---|
| finished in time | `200` with the JSON above |
| deadline passed (while queued or while working) | `504`, at the deadline. The work stops; a task whose deadline passed in the queue never starts. |
| queue full | `503` with a `Retry-After` header (seconds, or an HTTP date), at once |
| client disconnected (while queued or while working) | no response. The work stops within 100 ms, and a line on stdout or stderr says so: it contains the request's id and the word `cancelled`. |

The checks disconnect by closing the connection (a FIN) and by resetting it (an RST). Either one, at any point after the request was sent, means the client has gone.

### `GET /debug/reports`

The checks can't see inside your server, so it tells them. `GET /debug/reports` answers `200` with a JSON object:

```json
{"running": 1, "queued": 2, "keys_processed": 5310}
```

| Field | Meaning |
|---|---|
| `running` | report tasks that have started their keys and not yet stopped |
| `queued` | report tasks accepted by the pool that haven't started yet (including ones already cancelled but still waiting to be thrown away) |
| `keys_processed` | keys processed by all reports since the server started |

Other fields are fine. These three are what the checks read. Keep them honest: they are your evidence.

## Tools

- `python run.py chaos --port 8080 --prefix c.` sends misbehaving report requests at your running server: disconnects at random points, resets, deadlines of 0, −1, 1 ms, 10⁹ ms, 10¹⁰ ms and `soon`. It prints what came back and `GET /debug/reports` a second later. Watch your server's threads and open files while it runs (`ps -M <pid>` on macOS, `ls /proc/<pid>/task` on Linux).
- `python run.py rawsend` from FND-07 works here too.

## Deliverables

- the report endpoint, `/debug/reports`, and the deadline and cancellation handling, in your FND-07 server
- `FAILURE.md`: a table with a row for every way a report request can end (at least six), and columns for what the client sees, what is logged, and what is released
- your own tests, including a leak test and a disconnection test (run by `./run.sh test`)

## What the checks verify

Run `python run.py check FND-08`. It takes about 30 seconds. Every timing allows **150 ms of slack** on top of the brief's number, for slow machines. They verify:

- `FAILURE.md` has a table of at least six endings and mentions 504, 503 and cancellation;
- a report over 40 keys gives the right `keys` and `bytes`, takes at least 190 ms, adds 40 to `keys_processed`, and works with deadlines of 10⁹ and 10¹⁰ ms; a prefix with no keys gives zeros;
- with deadlines of 100 and 300 ms on 2 s of work: `504` between the deadline and the deadline + 150 ms; `running` back to 0 within 250 ms of it; no more keys processed afterwards;
- a report queued behind a long one gets `504` at its 200 ms deadline, and never starts when the worker frees up;
- `X-Deadline-Ms` of `0`, `-5`, `soon`, `1e3` and `1` are answered at once and leave nothing running;
- with `--workers 2 --queue 2` and four slow reports in, further reports get `503` with `Retry-After` at once, and the four accepted ones still finish;
- a client that disconnects (closes, or resets) during its report stops the work within 250 ms, processing no more than 50 more keys, and is logged with its id and `cancelled`; a queued report whose client disconnects is logged within 1 s and never starts;
- after 2,000 chaotic requests from 16 clients, within about a second: nothing running or queued, `keys_processed` still, the thread count back within 4 and the open file count back within 6 of where they started (on Linux and macOS; skipped elsewhere), and a normal report still works.

The curriculum asks for 10,000 chaotic requests and responses within the deadline + 50 ms. The checks use 2,000 and 150 ms so that they finish in under a minute and don't flake on slow CI machines. Your own leak test can be stricter. If your laptop is very slow, `FND_TIMING_SLACK_MS=300 python run.py check FND-08` raises the slack; say so in your pull request.

**What they can't judge:** whether `FAILURE.md` covers every ending and is right about what is released; timers and tasks that leak without a thread (an uncleared `setTimeout` or a forgotten asyncio task can't be seen from outside); and whether cancellation is checked in the right places or just often enough. Your reviewer covers these in an async review and a 20-minute explain-back on `FAILURE.md`.

## Submitting

`python run.py submit FND-08`, then open the pull request it prints and mark FND-08 submitted on the website.
