# Ledgerlite HTTP API

The contract between Ledgerlite's server and everything that talks to it: the cache in FND-10, the `ledger` CLI in FND-11, and the capstone's acceptance suite in FND-12. The server is your FND-07/08 HTTP server in front of your FND-09 ledger. Sections marked FND-10 or FND-12 are added by those exercises.

## Starting it

```
./run.sh migrate                                    # with DATABASE_URL set: apply your schema to an empty database
./run.sh ledgerlite --port <n> --data-dir <dir>     # with DATABASE_URL set
```

It listens on `127.0.0.1:<n>` and speaks HTTP/1.1 (your FND-07/08 parser). Request and response bodies are JSON (`Content-Type: application/json`), UTF-8. `<dir>` is where the server keeps its own files: from FND-12 on, your FND-04 KV store for idempotency keys and rate-limit counters. Before that you may ignore it. The checks wait up to 10 s for the port to accept connections.

More flags, used by the exercises that need them. Accept them all from the start, even if they do nothing yet:

| Flag | Exercise | Meaning |
|---|---|---|
| `--cache-capacity <n>` | FND-10 | the balance cache holds at most `<n>` entries. Without it, your default. |
| `--no-cache` | FND-10 | turn the balance cache off: every balance read computes |
| `--workers <n> --queue <q>` | FND-12 | the report pool's N and Q. Without them, your defaults. |

## Conventions

- **Money** is a JSON integer number of minor units (cents): `1000` is 10.00. One currency. Amounts are positive and at most 2^53 − 1 (9007199254740991), so every JSON parser reads them exactly. Balances are signed integers in the same units. Never a float, on either side. Turning `10.00` into `1000` is the client's job, done without floats.
- **Account ids** are 1–64 characters from `A–Z a–z 0–9 _ -`, chosen by the client.
- **Transfer ids** are strings chosen by the server.
- **Times** are RFC 3339 in UTC, e.g. `2026-01-01T09:30:00.123Z`.
- **Errors** have one shape, whatever the status: `{"error": {"code": "insufficient_funds", "message": "alice has 300, limit 0"}}`. Clients branch on `code`. `message` is for people.

## Endpoints

### `POST /accounts`: open an account

Request: `{"id": "alice", "overdraft_limit": 5000}`. `overdraft_limit` is optional (default 0) and ≥ 0. The balance may go down to `-overdraft_limit`.

| Status | Body |
|---|---|
| 201 | `{"id": "alice", "overdraft_limit": 5000, "balance": 0}` |
| 400 | `invalid_request` (not JSON, a field missing or of the wrong type, a bad id), `invalid_amount` |
| 409 | `account_exists` |

### `GET /accounts/{id}`: an account

200 `{"id": "alice", "overdraft_limit": 5000, "balance": 1500}`, or 404 `unknown_account`.

### `GET /accounts/{id}/balance`: the balance

200 `{"id": "alice", "balance": 1500}`, or 404 `unknown_account`. This is the read FND-10 caches. Its staleness contract is whatever your `CACHE.md` says.

From FND-10 on, computing a balance (a cache miss, or every read with `--no-cache`) sums the account's entries and then **waits 20 ms on purpose**, so the cost of a computation is visible on any machine, the way FND-08's reports take 5 ms per key. `GET /accounts/{id}` doesn't go through the cache and doesn't wait.

### `POST /transfers`: move money

Request headers: `Idempotency-Key: <key>`, 1–255 printable ASCII characters, unique per intended transfer. Optional in FND-09's server; required from FND-11 on (400 `invalid_request` without it).

Request body: `{"from": "bob", "to": "alice", "amount": 1500}`

| Status | Body |
|---|---|
| 201 | `{"id": "t_42", "from": "bob", "to": "alice", "amount": 1500, "created_at": "2026-01-01T09:30:00.123Z"}` |
| 400 | `invalid_request`, `invalid_amount` (not a positive integer within range), `same_account` |
| 404 | `unknown_account` (either side) |
| 409 | `idempotency_key_reused`: this key was already used with a different body |
| 422 | `insufficient_funds`: `from` would go below its overdraft limit. Nothing was applied. |

Idempotency: a request with a key the server has already completed, and the **same** body, applies nothing and gets the original status and body again, with the header `Idempotent-Replayed: true`. That holds for a refusal too: a replayed 422 stays 422. A key is kept for at least 24 hours. While the first request with a key is still in progress, a second one with the same key waits for it or gets 409 `request_in_progress`; it never applies the transfer twice.

### `GET /accounts/{id}/history`: the entries on an account

Query parameters, both optional: `since` (an RFC 3339 date `2026-01-01` or date-time; entries at or after it) and `limit` (1–1000, default 100).

200:

```json
{"id": "alice",
 "entries": [{"transfer_id": "t_42", "amount": 1500, "counterparty": "bob", "created_at": "2026-01-01T09:30:00.123Z"}],
 "next": null}
```

Oldest first. `amount` is signed: negative when money left the account. If there are more than `limit` entries, `next` is a URL path that fetches the next page; otherwise it is `null`. 400 `invalid_request` for a bad `since` or `limit`; 404 `unknown_account`.

### `GET /healthz`

200 `{"status": "ok"}` once the server can reach Postgres; 503 `unavailable` otherwise.

### `GET /debug/cache` (FND-10)

The checks can't see inside your cache, so it tells them, like `/debug/reports` in FND-08:

```json
{"size": 812, "capacity": 1000, "hits": 51234, "misses": 4410, "computations": 4398}
```

| Field | Meaning |
|---|---|
| `size` | balances in the cache now; never more than `capacity` |
| `capacity` | the size bound (`--cache-capacity`, or your default; 0 with `--no-cache`) |
| `hits` | balance reads answered from the cache |
| `misses` | balance reads that weren't (including reads that waited for another read's computation) |
| `computations` | times the server actually computed a balance (summed the entries and waited its 20 ms) |

Counters start at 0 when the server starts. Keep them honest: they are your evidence.

### `POST /accounts/{id}/statement` (FND-12)

A report, run on your FND-05 worker pool with FND-08's deadlines. Empty body. The task walks the account's entries oldest first and **waits 2 ms per entry on purpose**, then answers 200:

```json
{"id": "alice", "entries": 120, "credits": 50000, "debits": 12000, "balance": 38000}
```

`credits` is the sum of the positive entries, `debits` the sum of the negative ones as a positive number, `balance` is `credits - debits`. 404 `unknown_account`.

The request may carry `X-Deadline-Ms: <n>`, counted from when the server has read the request's head, as in FND-08. When it passes, whether the task is queued or running: 504 `deadline_exceeded`, at the deadline, and the work stops. A full queue: 503 `unavailable` with `Retry-After`, at once. A client that disconnects: no response, the work stops. 400 `invalid_request` for a deadline that isn't a non-negative integer.

### `GET /debug/reports` (FND-12)

`{"running": 0, "queued": 0, "entries_processed": 5310}`: statement tasks running now, accepted but not started, and entries walked by all statements since the server started.

## Rate limiting (FND-12)

Every request except `GET /healthz` and `GET /debug/…` counts against its client's limit. A client is the value of the `X-Client-Id` header (1–64 printable ASCII characters), or the peer's IP address when there is none. The limit lives in `ledgerlite.json` at the top of the repo, which your server reads and the checks read too:

```json
{"rate_limit": {"requests": 100, "window_ms": 1000}}
```

A client that has sent `requests` requests within a window gets 429 `rate_limited`, with `Retry-After` in whole seconds (at least 1), until the window lets it in again. Fixed or sliding windows are your choice. A refused request applies nothing, and a transfer refused this way is **not** recorded against its `Idempotency-Key`: the same request is accepted once the client is let in. Keep the counters in your FND-04 KV store (or justify moving them). The checks accept `requests` from 10 to 10000 and `window_ms` from 100 to 10000.

## Status codes, and which a client may retry

| Status | Meaning | Retry? |
|---|---|---|
| 200, 201 | done | no need |
| 400, 404, 409, 422 | the request is wrong, or refused by a rule. Sending it again gives the same answer. | no |
| 429 | `rate_limited` (FND-12). `Retry-After` says when. | yes, after `Retry-After` |
| 500 | a bug | it depends: say what you decided, and why, in FND-11's `RETRIES.md` |
| 503 | overloaded or unavailable; nothing was applied | yes, with backoff |
| 504 | the server gave up on its deadline (FND-08). The transfer may or may not have been applied. | only with the same `Idempotency-Key` |

A dropped connection or a timeout on the client side is like a 504: the client can't know whether a transfer was applied, which is why transfers carry idempotency keys.
