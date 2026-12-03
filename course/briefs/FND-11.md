# FND-11 · A CLI client with retries and idempotency

**AI policy: OFF** · ~6 hours · Competencies: C1 mental models, C6 communication

## Why no tools here

Retries are where clients turn a server's bad minute into a bad hour, and where a "safe" retry quietly sends money twice. You will write the client side and see failure from the caller's point of view.

This will feel slow and artificial, like arithmetic by hand for someone who owns a calculator. That's the point: you're building the reference model you'll use for years to judge code that agents write. Nobody checks whether you used AI. If you do, the only person who loses is you.

## Brief

Write `ledger`, a CLI for Ledgerlite: `ledger transfer --from A --to B --amount 10.00`, `ledger balance A`, `ledger history A --since 2026-01-01`.

- Retries with exponential backoff and full jitter for retryable failures only. You decide which are retryable, and document the decision.
- Every `transfer` carries an idempotency key, so a retried transfer never applies twice (extend the server if you didn't do the FND-09 harder variant).
- Output is human-readable by default and JSON with `--json`. Exit codes are documented.
- Amounts are never handled as floating-point numbers.

Write `--help` text that a new user could follow without reading the source.

The server side is your FND-10 server. From this exercise on, `POST /transfers` requires an `Idempotency-Key` and behaves as [LEDGERLITE-API.md](LEDGERLITE-API.md#post-transfers-move-money) says: a repeat with the same key and body replays the original answer with `Idempotent-Replayed: true`, a refusal included; the same key with a different body is 409 `idempotency_key_reused`; two requests with one key at the same moment never apply it twice. Where you keep the keys is your choice (FND-12 asks you to justify it). What happens when your server crashes between applying a transfer and recording its key? FND-12's checks will find out.

An HTTP client library is fine for the CLI (`http.client` or `urllib` in Python, `node:http` or `fetch` in TypeScript), but nothing that retries for you. The retries are the exercise.

Money: `decimal.Decimal` or integer parsing of the text in Python; in TypeScript, parse the string yourself into an integer number of cents and check `Number.isSafeInteger`. `parseFloat("0.29") * 100` is `28.999999999999996`.

## The run.sh contract

```
./run.sh ledger <command> [options]        # with LEDGER_URL=http://127.0.0.1:<port> in the environment
```

The checks start your server (`./run.sh ledgerlite`, as in FND-10) and put a fault-injecting proxy in front of it. `LEDGER_URL` points at the proxy.

| Command | Prints with `--json` (on stdout) |
|---|---|
| `ledger transfer --from A --to B --amount 10.00 [--idempotency-key K]` | the transfer as the server returned it: `{"id", "from", "to", "amount": 1000, "created_at"}` |
| `ledger balance A` | `{"id": "A", "balance": 1500}` |
| `ledger history A [--since 2026-01-01]` | `{"id": "A", "entries": [...]}`: every entry, oldest first, as the API returns them, following `next` through all the pages |
| `ledger --help`, `ledger <command> --help` | help text, exit 0 |

- `--amount` takes a positive decimal with at most two decimal places: `10`, `10.5`, `10.00`, `0.29`. Anything else (`1.234`, `-5`, `0`, `1e3`, `abc`) is a usage error, and nothing is sent.
- `--idempotency-key K` uses `K` instead of a fresh key. That's how a user finishes a transfer the CLI gave up on, without risking a second one: say so when you give up.
- Without `--json`, print for a person: amounts as `15.00`, not `1500`.
- With `--json`, a failure prints `{"error": {"code": "...", "message": "..."}}` on stdout: the server's code when it sent one, otherwise one of your own.

### Exit codes

Declare them in a block in `RETRIES.md`. The checks read it, and then expect exactly these codes:

````
```ledger-exit-codes
ok = 0
usage = 2          # the command line is wrong; nothing was sent
refused = 3        # the server said no; retrying won't help
unavailable = 4    # gave up after retrying
```
````

`ok` must be 0. The other three are required; the numbers are yours (1 to 125, all different). Add more if you have more outcomes worth telling apart.

### What the checks need from your retries

So that they can measure your backoff: at least 4 attempts before giving up on a server that keeps answering 503, a first backoff of at least 50 ms, a cap, and giving up within 30 s in all. A per-attempt timeout of 2 s or more: the proxy's slow responses take 300 ms.

## RETRIES.md

- Which outcomes you retry, and which you don't, and why: each status code in the API's table, a dropped connection, a timeout. The API leaves 500 to you: say what you decided.
- Your backoff: the formula, the cap, the total budget, and why jitter.
- Your idempotency keys: when one is made, how long the server keeps it, and what happens after that.
- The `ledger-exit-codes` block.

## Tools

- `python run.py flaky --upstream 8080` starts the proxy on port 9000 in front of your server. 30% of requests get a fault: a connection dropped before or after the server saw the request, a 503, a 429 with `Retry-After: 1`, a slow response, a 504 after the server applied it. `--fault drop-after` gives every request the same fault. It prints each request with its `Idempotency-Key`, so you can watch your retries. The checks use the same proxy (`course/checks/harness/flaky.py`).
- `LEDGER_URL=http://127.0.0.1:9000 ./run.sh ledger …` to try your CLI through it.

## Deliverables

- the CLI, wired into `run.sh` as `ledger`, with its `--help`
- the server change for idempotency
- `RETRIES.md`, with the `ledger-exit-codes` block
- your own tests through flaky (run by `./run.sh test`)

## What the checks verify

Run `python run.py check FND-11`. It takes about a minute. They verify:

- `RETRIES.md` has a valid `ledger-exit-codes` block and talks about 500, 429 and jitter; `ledger --help` exits 0 and mentions every command, `--json`, `--amount` and `LEDGER_URL`;
- the server: a transfer without a key is 400; the same key and body replays the same answer with `Idempotent-Replayed: true`; a different body is 409 `idempotency_key_reused`; a 422 stays 422 when replayed, even after the account is funded; 20 identical requests with one key at once apply it once;
- `--json` output for `transfer`, `balance` and `history`, the human `balance` output, and `history` over 120 entries (so, more than one page) with and without `--since`;
- `--amount 0.29`, `1.15`, `19.99`, `10`, `10.5`, `4.35` and `1234567.89` send exactly the right number of cents, and three transfers of `0.1` change a balance by exactly 30;
- twelve bad amounts and a missing `--to` exit with `usage` and send nothing;
- 422 and 404 exit with `refused` after exactly one request;
- after two 503s, a connection dropped before the server, a connection dropped after the server applied the transfer, a 504 after it applied, and a mix of these, the CLI succeeds, every attempt carries the same key, and the transfer is in the ledger exactly once, with the id the CLI printed;
- after a 429 with `Retry-After: 1`, the next attempt waits at least 0.9 s; `balance` retries too;
- against a server that only answers 503: six runs at once each give up with `unavailable` within 30 s, after at least 4 attempts, each with its own key; the waits grow on average, and differ between runs (jitter);
- 200 transfers through flaky at 30% faults, 8 at a time, each exactly once in the ledger. If the CLI gives up on one, the check runs it again with the key it used, as your give-up message should tell a user to.

The curriculum's 1,000 transfers are scaled down to 200 so the checks finish in about a minute.

**What they can't judge:** whether your `--help` is clear to a newcomer, whether your retry decisions are well argued, whether your error messages tell the user what to do next, and your own tests. Your reviewer covers these in an async written review, and tries your CLI from its help text alone.

## Submitting

`python run.py submit FND-11`, then open the pull request it prints and mark FND-11 submitted on the website. After you mark it submitted, the website shows which failures the API's authors consider retryable, and why, to compare with your `RETRIES.md`.
