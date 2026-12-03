# FND-09 checks

Run with `python run.py check FND-09` (under a minute for a correct ledger). They need Postgres (your codespace has it; see README.md, 'Setup', otherwise), or set `CHECKS_PG_URL` to a role that can create databases (default `postgresql://postgres:postgres@localhost:5432/postgres`). Each test gets a fresh, empty database, passed to your programs as `DATABASE_URL`, and dropped afterwards. If Postgres isn't reachable, every check fails with "Postgres isn't reachable": that is about setup, not your code.

They run `./run.sh migrate` (apply your schema to an empty database) and `./run.sh ledger-driver` (JSON lines in and out, one connection per driver), and run your `anomalies/*.sql` through twosession (`course/checks/harness/twosession.py`, also `python run.py twosession`).

| Check | What it verifies |
|---|---|
| `test_migrate_builds_the_schema` | `./run.sh migrate` exits 0 on an empty database and creates the contract's tables and columns |
| `test_schema_sql_exists` | `schema.sql` exists and isn't empty |
| `test_schema_accepts_a_valid_transfer` | a balanced transfer written with plain SQL (transfer row, two entries, COMMIT) commits |
| `test_schema_refuses[…]` | with plain SQL, bypassing your code, the database refuses: unbalanced entries, one entry, none, three, a negative amount, a zero amount, a transfer to itself, an unknown account. Nothing is left behind. |
| `test_history_is_append_only[…]` | `UPDATE` and `DELETE` on entries and transfers are refused (or change nothing) |
| `test_open_transfer_balance` | open, transfer and balance through the driver; transferring down to the limit exactly works; the reported balance equals the sum of the entries |
| `test_refused_transfers_leave_no_trace` | `insufficient_funds`, `same_account`, `unknown_account`, `invalid_amount`, `account_exists` codes; refused transfers write no rows |
| `test_history_is_kept_in_order` | history lists every entry on the account, oldest first, with signed amounts and the right transfer ids |
| `test_concurrent_overdraft_race` | 5 rounds: 20 drivers at once send 3 transfers each of 100 out of an account with limit 1000. Exactly 10 succeed, the rest get `insufficient_funds`, the balance ends at -1000 |
| `test_random_concurrent_transfers_keep_invariants` | 20 drivers × 200 random transfers between 6 accounts, every direction. Only `ok` or `insufficient_funds`; no account below its limit; every balance equals its entries, its history and the acknowledged transfers; every transfer has exactly two entries summing to zero; the total is zero |
| `test_naive_anomaly_script_reproduces[1-2]` | `anomalies/N-naive.sql` interleaves two sessions, and its check returns rows in each of 3 runs (but none right after setup). #1 uses no isolation level above READ COMMITTED; #2 runs both sessions at REPEATABLE READ |
| `test_fixed_anomaly_script_holds[1-2]` | `anomalies/N-fixed.sql` interleaves two sessions and its check returns no rows in each of 3 runs, without getting stuck |
| `test_isolation_md` | `ISOLATION.md` has headings for the lost update or overdraft, the write skew, and the cost |

The curriculum's 50 clients × 1,000 transfers is scaled to 20 × 200 to stay within a couple of minutes.

**Cannot judge:** the cost analysis, whether the explanations in `ISOLATION.md` are right, the junior's own concurrency tests, whether a fixed script fixes the real problem rather than stepping around it, and which invariants are enforced in the database versus in code beyond the ones tested here. The isolation levels of the anomaly scripts are checked from their text, not observed. That's the 30-minute explain-back.
