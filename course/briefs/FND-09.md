# FND-09 · Schema, transactions and isolation anomalies

**AI policy: OFF** · ~10 hours · Competencies: C1 mental models, C3 debugging, C6 communication

## Why no tools here

Agents write fluent SQL. They are much less reliable about what happens when two transactions run at once, and the bugs that follow (double-spends, negative balances, lost updates) are invisible in single-user tests. You will cause two isolation anomalies on purpose, in a real Postgres, and fix them. After that, "it's in a transaction" will no longer reassure you on its own.

This will feel slow and artificial, like arithmetic by hand for someone who owns a calculator. That's the point: you're building the reference model you'll use for years to judge code that agents write. Nobody checks whether you used AI. If you do, the only person who loses is you.

## Brief

Ledgerlite is a double-entry ledger. Design a Postgres schema for accounts and entries where:

- every transfer creates exactly two entries that sum to zero;
- an account's balance never goes below its overdraft limit;
- the full history is kept; balances can be derived from entries.

Write the `transfer(from, to, amount)` operation using raw SQL through your language's basic driver (no ORM).

Then demonstrate, with two concurrent sessions you script by hand:

1. a **lost update** or **overdraft** under `READ COMMITTED` with a naive implementation;
2. a **write skew** (e.g. two accounts with a *joint* overdraft limit) that survives `REPEATABLE READ`.

Fix both. Explain each fix in `ISOLATION.md`, including what it costs (locks, retries, throughput).

*Harder, optional:* make `transfer` idempotent, keyed by a client-supplied ID, stored in your FND-04 KV store or in Postgres. Justify which. FND-11 needs this, so doing it now saves work later. The checks don't test it.

Money is an integer number of minor units (cents) everywhere: in the database, in the driver protocol and later in the HTTP API. Never a float.

Language notes. Find out where your driver's transaction boundary really is before you write `transfer`:

- *Python:* `psycopg` (version 3): `python3 -m pip install "psycopg[binary]"`. By default a connection is **not** in autocommit mode: the first statement silently opens a transaction that stays open until you commit. `psycopg.connect(url, autocommit=True)` plus `with conn.transaction():` makes every boundary explicit.
- *TypeScript:* `pg` (node-postgres): `npm install pg`. Every query commits on its own unless you send `BEGIN`. With a `Pool`, `BEGIN`, the queries and `COMMIT` must all go through the same client you checked out.

## Postgres

You need a Postgres server. Your codespace has one running already. On your own machine, install it as README.md's "Setup" says; `python run.py doctor` tells you whether the checks can log in.

The checks connect to `postgresql://postgres:postgres@localhost:5432/postgres`, create a new, empty database for every test, and drop it afterwards. To use a Postgres you already have, give them a role that can create databases: `export CHECKS_PG_URL=postgresql://user:password@host:5432/postgres`. If the checks can't connect, every FND-09 check fails with "Postgres isn't reachable". That's about your setup, not your code.

## The schema contract

The design is yours, with one constraint: the checks write rows directly with SQL, bypassing your code, to test that the database itself enforces the invariants. So the schema must have these tables and columns, with these meanings:

| Table | Columns the checks use |
|---|---|
| `accounts` | `id` (text, chosen by the client, e.g. `alice`), `overdraft_limit` (integer minor units, ≥ 0: the balance may go down to `-overdraft_limit`) |
| `transfers` | `id` (filled in by a default), `from_account`, `to_account`, `amount` (integer minor units) |
| `entries` | `transfer_id`, `account_id`, `amount` (signed: `-amount` on the account the money leaves, `+amount` on the one it reaches) |

Add whatever else you like: more columns, tables, indexes, triggers, functions. Any extra column the checks don't fill in needs a default or must allow `NULL`. The checks write a transfer in this order, so your schema must accept it:

```sql
BEGIN;
INSERT INTO transfers (from_account, to_account, amount) VALUES ('chk-a', 'chk-b', 100) RETURNING id;
INSERT INTO entries (transfer_id, account_id, amount) VALUES (<that id>, 'chk-a', -100);
INSERT INTO entries (transfer_id, account_id, amount) VALUES (<that id>, 'chk-b', 100);
COMMIT;
```

## The run.sh contract

Two programs, both reading the database URL from the environment variable `DATABASE_URL`.

**`./run.sh migrate`** applies your schema to the empty database in `$DATABASE_URL` and exits 0. Write the schema in `schema.sql`. The migration can be a few lines of your language that run that file, or `psql` if you have it.

**`./run.sh ledger-driver`** is a thin program over your ledger code, so the checks can call it. It opens one connection, reads **JSON Lines** commands on stdin (one JSON object per line), handles them one at a time, in order, and writes exactly one JSON response line on stdout for each, flushed straight away. Nothing else goes on stdout; logs go to stderr. When stdin closes, it exits 0. The checks run many drivers at once to make concurrent sessions, so the concurrency is between drivers, not inside one.

| Command | Success response |
|---|---|
| `{"op":"open","id":"alice","overdraft_limit":5000}` | `{"ok":true}` |
| `{"op":"transfer","from":"bob","to":"alice","amount":1500}` | `{"ok":true,"transfer_id":"42"}` (a string or an integer) |
| `{"op":"balance","id":"alice"}` | `{"ok":true,"balance":1500}` |
| `{"op":"history","id":"alice"}` | `{"ok":true,"entries":[{"transfer_id":"42","amount":1500}]}`: every entry on the account, oldest first, amounts signed |

A refused command answers `{"ok":false,"error":"<code>","message":"<anything>"}` and the driver carries on. Use these codes:

| Code | When |
|---|---|
| `insufficient_funds` | the transfer would take `from` below its overdraft limit |
| `unknown_account` | an account in the command doesn't exist |
| `same_account` | `from` and `to` are the same |
| `invalid_amount` | the amount (or `overdraft_limit`) isn't a positive integer (≥ 0 for the limit) |
| `account_exists` | `open` for an id that already exists |

Anything else that goes wrong (a database error, say) is your choice of code, e.g. `internal`, with the error in `message`. Under concurrency, every transfer must end up `ok` or `insufficient_funds`. A deadlock or serialization failure that reaches the caller counts as a failure. Your code decides how that can't happen.

A short session:

```
→ {"op":"open","id":"alice","overdraft_limit":0}
← {"ok":true}
→ {"op":"open","id":"bob","overdraft_limit":500}
← {"ok":true}
→ {"op":"transfer","from":"bob","to":"alice","amount":300}
← {"ok":true,"transfer_id":"1"}
→ {"op":"transfer","from":"alice","to":"bob","amount":301}
← {"ok":false,"error":"insufficient_funds","message":"alice has 300, limit 0"}
→ {"op":"history","id":"alice"}
← {"ok":true,"entries":[{"transfer_id":"1","amount":300}]}
```

The HTTP API that FND-10 to FND-12 build on is in [LEDGERLITE-API.md](LEDGERLITE-API.md). You don't need it yet.

## The anomaly scripts

Each anomaly is a pair of SQL scripts in `anomalies/`: a naive one that shows the anomaly, and a fixed one that doesn't.

| File | Shows |
|---|---|
| `anomalies/1-naive.sql` | a lost update or an overdraft, both sessions at `READ COMMITTED` (the default) |
| `anomalies/1-fixed.sql` | the same two sessions, with your fix |
| `anomalies/2-naive.sql` | a write skew, both sessions at `REPEATABLE READ` |
| `anomalies/2-fixed.sql` | the same two sessions, with your fix |

`twosession` runs a script one step at a time, so you can watch each session:

```
python run.py twosession anomalies/1-naive.sql                     # pauses before each step: press Enter
python run.py twosession anomalies/1-naive.sql --no-pause     # straight through, as the checks run it
```

It creates a throwaway database, applies your schema with `./run.sh migrate`, then runs the script. Marker lines split the script into sections:

```sql
-- setup
CREATE TABLE …;  INSERT …;            -- runs first, on its own connection
-- A: begin and read alice's balance
BEGIN;
SELECT …;
-- B: the same, in the other session
BEGIN;
SELECT …;
-- A: write and commit
…
-- check: no account below its limit
SELECT … ;                            -- one row per violated invariant; no rows when all is well
```

A marker is `--`, then `setup`, `A`, `B` or `check`, then either the end of the line or a colon and a label. Steps run in file order, each on its session's own connection. Sessions are in autocommit mode, so your `BEGIN` and `COMMIT` are the only transaction boundaries. When a step has to wait for a lock, twosession says so and runs the next step. The waiting step finishes when the lock is released, and twosession waits for it before that session's next step.

The scripts run against a fresh database with your migration applied. They may use your ledger tables, or create their own in `-- setup` (a write skew needs a joint limit your ledger may not have, and a schema that already prevents the overdraft can't show it). A script can't branch the way your code does. To carry a value from a read to a later write, as your code would, keep it in a temporary table.

## Deliverables

- `schema.sql` with its constraints, and `./run.sh migrate`
- your `transfer` implementation (and the rest of the ledger operations), with the driver, wired into `run.sh`
- `anomalies/1-naive.sql`, `1-fixed.sql`, `2-naive.sql`, `2-fixed.sql`
- `ISOLATION.md`: a section per anomaly (what happens, step by step, and why the fix is enough) and a section on what the fixes cost: locks, retries, throughput
- your own concurrency tests, run by `./run.sh test` with `DATABASE_URL` set

## What the checks verify

Run `python run.py check FND-09`. It takes under a minute when your code is right. The checks:

1. run `./run.sh migrate` on an empty database and look for the tables and columns in the schema contract;
2. write rows with plain SQL, bypassing your code, and expect the **database** to refuse: an unbalanced transfer; one entry, no entries, or three; a zero or negative amount; a transfer to self; an entry for an account that doesn't exist. They also expect it to refuse `UPDATE` and `DELETE` on transfers and entries, because the history is kept. A valid transfer, written the same way, must be accepted;
3. drive your ledger-driver: open, transfer, balance and history; each refusal gets the right code and leaves nothing behind; balances equal the sum of the account's entries; history lists every entry, oldest first;
4. start 20 drivers at once. In five rounds, all of them send transfers out of one account at the same moment: exactly as many must succeed as the overdraft limit allows. Then each sends 200 random transfers between six accounts, in every direction. Every transfer must get `ok` or `insufficient_funds`. Afterwards no account is below its limit, every balance equals the sum of its entries and of the acknowledged transfers, and all balances add up to zero. (The curriculum says 50 clients × 1,000 transfers; this is scaled down to run in a minute on a laptop.)
5. run each anomaly script three times through twosession, each time in a fresh database: a naive script must break its invariant in every run, and a fixed one in none. The check must find nothing wrong right after `-- setup`. `1-naive.sql` must not ask for a stronger isolation level, and both sessions in `2-naive.sql` must use `REPEATABLE READ`;
6. check that `ISOLATION.md` has headings for the lost update or overdraft, the write skew, and the cost.

**What they can't judge:** the cost analysis in `ISOLATION.md`, whether your explanations are right, your own concurrency tests, and whether a fixed script fixes the real problem rather than stepping around it. Nor can they see which invariants you enforce in the database and which in your code, beyond the ones above. Your reviewer covers this in a 30-minute explain-back: they run one of your anomaly scripts step by step and ask you to predict what each session sees, and whether it blocks, before every step.

## Submitting

`python run.py submit FND-09`, then open the pull request it prints and mark FND-09 submitted on the website.
