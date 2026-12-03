# FND-11 checks

Run with `python run.py check FND-11` (about a minute). They need Postgres, as in FND-09. Each test gets a fresh, migrated database and starts the junior's server, `./run.sh ledgerlite --port <n> --data-dir <dir>` (FND-10's). In front of it the checks put **flaky** (`harness/flaky.py`, also `python run.py flaky`), a fault-injecting HTTP proxy, and run the CLI as `./run.sh ledger …` with `LEDGER_URL` pointing at the proxy. The proxy records every request (method, path, body, `Idempotency-Key`, fault, arrival time), which is how attempts, keys and backoff are measured. The ledger is checked with SQL: each transfer in these checks has an amount no other transfer has.

flaky's faults: `drop-before` (reset, never forwarded), `drop-after` (forwarded and answered, then reset), `503`, `429` with `Retry-After: 1` (not forwarded), `slow` (300 ms), `504-after` (forwarded and applied, then 504). At a rate of 0.3 the mix is 7/8/6/2/3/4 %.

| Check | What it verifies |
|---|---|
| `test_retries_md` | `RETRIES.md` has a valid `ledger-exit-codes` block (`ok` = 0; `usage`, `refused`, `unavailable` distinct, 1–125) and mentions 500, 429 and jitter |
| `test_help_text` | `--help` exits 0 and mentions transfer, balance, history, `--json`, `--amount`, `LEDGER_URL`; `transfer --help` exits 0 |
| `test_server_idempotency` | (HTTP, no CLI) no key → 400; same key and body → same status and body with `Idempotent-Replayed: true`; other body → 409 `idempotency_key_reused`; a 422 stays 422 after funding; 20 concurrent identical requests → one transfer (201s, or 409 `request_in_progress`) |
| `test_json_output` | `transfer`, `balance`, `history` with `--json` print the documented shapes; human `balance` shows `15.00` and isn't JSON |
| `test_history_follows_pages_and_since` | 120 entries → all 120, oldest first (the CLI follows `next`); `--since` in the future → none, in the past → all |
| `test_amounts_are_exact` | seven decimal amounts arrive at the server as exactly the right cents (seen in the proxy); three `0.1` transfers change the balance by exactly 30 |
| `test_bad_input_is_a_usage_error` | twelve bad amounts and a missing `--to` → `usage`, and nothing reaches the proxy |
| `test_refusals_are_not_retried` | 422 → `refused`, one request, `--json` error code `insufficient_funds`; unknown account → `refused`, one request; `balance` of an unknown account → `refused` |
| `test_retries_reuse_the_key[…]` | scripted faults (503 ×2; drop-before; drop-after; 504-after; drop-after + 503 + drop-before) → exit `ok`, exactly one attempt per fault plus one, one key on all attempts, the transfer once in the ledger; after drop-after, the printed id is the applied transfer's |
| `test_retry_after_is_honoured` | 429 with `Retry-After: 1` → the retry comes ≥ 0.9 s later; `balance` retries a drop and a 503 |
| `test_backoff_grows_has_jitter_and_gives_up` | 6 CLI runs at once against a proxy that only answers 503: each exits `unavailable` within 30 s with a `--json` error, after ≥ 4 attempts, one key per run; mean wait at the last retry index > at the first; at some retry index the waits across runs differ by > max(15 ms, 25% of their median) |
| `test_exactly_once_through_30_percent_faults` | 200 transfers, 8 CLI processes at a time, flaky at 30% (seeded): a run that gives up is rerun with `--idempotency-key` (the key it used), up to 3 times; every attempt of a transfer used one key, different transfers different keys; each transfer is in the ledger exactly once |

The curriculum says 1,000 transfers; 200 keep the suite near a minute (each CLI run is a process start).

**Timing tolerances:** `Retry-After: 1` is checked as ≥ 0.9 s. The jitter and growth tests compare runs with each other rather than against a formula, so they accept any exponential backoff with real randomness (full or equal jitter), and are insensitive to machine speed: a backoff without jitter differs between runs only by scheduling noise, far below 25%. Giving up is allowed 30 s + slack.

**Cannot judge:** help-text clarity for a newcomer, the reasoning in `RETRIES.md`, whether error messages say what to do next, handling a reused key with a different payload from the CLI's side, a total retry deadline beyond the 30 s bound, and the junior's own tests. That's the async written review, where the reviewer tries the CLI from `--help` alone.
