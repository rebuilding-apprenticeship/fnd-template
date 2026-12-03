# FND-12 checks (the gate's floor)

Run with `python run.py check FND-12` (about a minute). They need Postgres. They build Ledgerlite from nothing: a fresh, empty database, `./run.sh migrate`, then `./run.sh ledgerlite --port <n> --data-dir <dir>` with `DATABASE_URL` set. They talk to it over HTTP (`harness/ledgerlite.py`), through flaky (`harness/flaky.py`) where noted, run the CLI (`harness/cli.py`), and read the ledger with SQL. Every request carries an `X-Client-Id` that changes every `min(40, requests/2)` requests (from `ledgerlite.json`), so only the rate-limit check meets the limit.

| Check | What it verifies |
|---|---|
| `test_ledgerlite_md` | `LEDGERLITE.md` ≤ 2,500 words; headings with *architecture* (and a fenced block or image under it), *invariant* (≥ 3 items), *fail* (≥ 5 items), *agent* |
| `test_runbook_and_earlier_documents` | `RUNBOOK.md` ≤ 15 non-blank lines, mentions `migrate` and `ledgerlite`; `CACHE.md`, `RETRIES.md`, `ledgerlite.json` exist |
| `test_rate_limit_config` | `ledgerlite.json` is `{"rate_limit": {"requests": 10–10000, "window_ms": 100–10000}}` |
| `test_test_all_is_set_up` | `./run.sh test-all` doesn't say "isn't set up yet" (it is started, then its process group killed after 3 s) |
| `test_migrate_from_empty_twice` | migrate on an empty database creates accounts/transfers/entries; the server works on it; a second migrate exits 0 and the data is unchanged |
| `test_api_contract` | ~60 requests over every endpoint: statuses, error codes, the error shape, `Content-Type: application/json`, exact bodies, overdraft boundary, 2⁵³ − 1, missing key, history order/pagination/`since`/bad parameters, unknown route; all violations reported together; SQL invariants afterwards |
| `test_idempotency_through_flaky` | 8 clients × 30 transfers through flaky at 30% (seeded), each retried with its key until 201: each exactly once; SQL invariants; API balances = entries |
| `test_rate_limit_per_client` | one client id, 4 connections, as fast as possible until a 429: ≥ limit successes; ≤ 2 × limit if within one window; 429 `rate_limited` with integer `Retry-After` 1…(window s + 2); another id gets 200; `/healthz` is 200 while limited; a transfer refused with 429 is applied (201, not a replay) when resent with its key after `Retry-After` |
| `test_statements` | `--workers 2 --queue 1`: 40-entry statement totals exact and ≥ 75 ms; 404; `X-Deadline-Ms: soon` → 400; 300 entries with a 150 ms deadline → 504 `deadline_exceeded` at 145…150 + slack ms, then `running` 0 and `entries_processed` still; two running + one queued → 503 with `Retry-After` within 100 ms + slack; the three finish with 200 |
| `test_crash_safety` | 8 clients send transfers non-stop (each retried with its key until a 201); the server's process group is SIGKILLed 8 times, 0.3–0.8 s apart, and restarted on the same port, data dir and database. Every transfer exactly once; ids given = real ids; SQL invariants; API balances = entries; replaying ~10 completed keys returns the original body and applies nothing |
| `test_smoke_load` | 16 clients, 5 s: 65% balance reads, 30% transfers (some refused), 5% history. Only 200/201/422; ≥ 200 requests; p99 < 2 s + slack; SQL invariants; balances = entries after the staleness window |
| `test_cli_through_flaky` | 40 CLI transfers, 4 at a time, through flaky at 30% (reruns with the key on give-up): each exactly once; `ledger balance --json` agrees |
| `test_cache_contract_holds` | the `CACHE.md` staleness contract after 5 transfers; repeated reads hit |

The curriculum's hidden 120-test acceptance suite, 300 random kills (server and KV) and the 10 planted mutants run against `./run.sh test-all` are scaled to this, about a minute. The kills cover the KV store too: a KV in its own process is in the process group `run.sh` started. The planted-mutant part is done by the reviewers by hand (see the reviewer notes in the reference repo).

**Timing tolerances:** `SLACK_MS` (150 ms, `FND_TIMING_SLACK_MS`) on the statement deadline and the 503; ≥ 75 ms for 80 ms of statement work; p99 < 2 s under a light load. The crash test's kill intervals are seeded and the clients retry for up to 90 s per transfer, so a slow restart slows the test but doesn't fail it.

**Cannot judge:** the invariants-to-code mapping, the specificity of the failure analysis, the agent checklist, whether the junior's tests catch their own regressions, whether `RUNBOOK.md` works on a clean machine, the design and its trade-offs. Those are the heart of the gate: an async review and a 30-minute live explain-back with a second senior.
