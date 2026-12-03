"""FND-09 · Schema, transactions and isolation anomalies.

What these checks verify, from outside, in any language:
  1. `./run.sh migrate` builds the schema in an empty database, with the tables and columns the brief names.
  2. The schema itself refuses bad data written with plain SQL, bypassing your code: an unbalanced transfer,
     a transfer with one, none or three entries, a zero or negative amount, a transfer to self, an entry for a
     missing account; and it refuses UPDATE and DELETE of history.
  3. Through your ledger-driver: open, transfer, balance and history behave as the protocol says, and a
     refused transfer leaves no trace.
  4. Concurrency: many drivers at once (one connection each) race transfers out of one account, and random
     transfers in every direction. Afterwards no account is below its limit, every balance equals the sum of
     its entries and of the transfers that were acknowledged, and the total is zero.
  5. Your anomaly scripts (anomalies/*.sql, run by twosession): each naive script breaks its invariant every
     time, and each fixed script never does.
  6. ISOLATION.md exists with a section per anomaly and one on cost.

What they cannot judge: the cost analysis in ISOLATION.md, whether your explanations are right, your own
concurrency tests, and whether the fixed scripts fix the real problem rather than avoid it. Your reviewer
covers those in the explain-back.
"""

from __future__ import annotations

import random
import re
import threading
from collections import Counter, defaultdict
from pathlib import Path

import pytest

from harness import pg, twosession
from harness.ledger import WHERE as DRIVER_WHERE
from harness.proc import REPO

from .common import migrated

BRIEF = "course/briefs/FND-09.md"

# ---------------------------------------------------------------------------------------------------------------
# 1. Migration and the schema contract
# ---------------------------------------------------------------------------------------------------------------

CONTRACT = {
    "accounts": ["id", "overdraft_limit"],
    "transfers": ["id", "from_account", "to_account", "amount"],
    "entries": ["transfer_id", "account_id", "amount"],
}


def test_migrate_builds_the_schema(empty_db, tmp_path):
    migrated(empty_db, tmp_path / "migrate.log")
    with pg.connect(empty_db) as c:
        rows = c.execute("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema()").fetchall()
    have = defaultdict(set)
    for t, col in rows:
        have[t].add(col)
    missing = [f"{t}.{col}" for t, cols in CONTRACT.items() for col in cols if col not in have.get(t, set())]
    assert not missing, (
        f"After `./run.sh migrate` on an empty database, these tables or columns don't exist: {', '.join(missing)}.\n"
        f"The checks write rows into accounts, transfers and entries directly (see {BRIEF}, 'The schema contract'). "
        f"Tables found: {', '.join(sorted(have)) or 'none'}.")


def test_schema_sql_exists():
    path = REPO / "schema.sql"
    assert path.exists() and path.read_text(encoding="utf-8").strip(), (
        "schema.sql doesn't exist at the top of the repo, or is empty. It's a deliverable: the whole schema, with its "
        "constraints, in one file.")


# ---------------------------------------------------------------------------------------------------------------
# 2. Constraints, tested with raw SQL that bypasses the junior's code
# ---------------------------------------------------------------------------------------------------------------

ACCOUNTS = [("chk-a", 1_000_000), ("chk-b", 0), ("chk-c", 0)]


@pytest.fixture(scope="module")
def schema_db(postgres, tmp_path_factory):
    with pg.fresh_database("fnd09") as url:
        migrated(url, tmp_path_factory.mktemp("schema") / "migrate.log")
        sql = "INSERT INTO accounts (id, overdraft_limit) VALUES " + ", ".join(f"('{a}', {l})" for a, l in ACCOUNTS)
        try:
            with pg.connect(url) as c:
                c.execute(sql)
        except Exception as e:  # noqa: BLE001
            pytest.fail(f"The checks couldn't create accounts with plain SQL:\n  {sql}\nThe database said: {e}\n"
                        f"Any other column in accounts needs a default (see {BRIEF}, 'The schema contract').", pytrace=False)
        yield url


def transfer_sql(src: str, dst: str, amount: int, entries: list[tuple[str, int]]) -> list[str]:
    stmts = [f"INSERT INTO transfers (from_account, to_account, amount) VALUES ('{src}', '{dst}', {amount}) RETURNING id"]
    stmts += [f"INSERT INTO entries (transfer_id, account_id, amount) VALUES (:id, '{acc}', {amt})" for acc, amt in entries]
    return stmts


def attempt(url: str, stmts: list[str]) -> tuple[str | None, object]:
    """Run the statements in one transaction and commit. Returns (error or None, the transfer id)."""
    import psycopg

    tid = None
    with pg.connect(url) as c:
        try:
            with c.transaction():
                for s in stmts:
                    s = s.replace(":id", "%s")
                    row = c.execute(s, [tid] if "%s" in s else None)
                    if tid is None and "RETURNING id" in s:
                        tid = row.fetchone()[0]
        except psycopg.Error as e:
            return (f"{getattr(e.diag, 'sqlstate', '')} {str(e).strip().splitlines()[0]}", tid)
    return (None, tid)


def counts(url: str) -> tuple[int, int]:
    with pg.connect(url) as c:
        return (c.execute("SELECT count(*) FROM transfers").fetchone()[0], c.execute("SELECT count(*) FROM entries").fetchone()[0])


def shown(stmts: list[str]) -> str:
    return "\n".join("  " + s.replace(":id", "<the new transfer's id>") + ";" for s in ["BEGIN", *stmts, "COMMIT"])


def committed_control(url: str) -> object:
    stmts = transfer_sql("chk-a", "chk-b", 100, [("chk-a", -100), ("chk-b", 100)])
    err, tid = attempt(url, stmts)
    if err:
        pytest.fail(f"A valid transfer written with plain SQL was refused, so the checks can't test your constraints:\n"
                    f"{shown(stmts)}\nThe database said: {err}\nThe schema must accept a transfer written this way: the "
                    f"transfers row first, then its two entries, then COMMIT (see {BRIEF}, 'The schema contract').",
                    pytrace=False)
    return tid


def test_schema_accepts_a_valid_transfer(schema_db):
    committed_control(schema_db)


BAD = {
    "unbalanced entries (-100 and +90)": ("chk-a", "chk-b", 100, [("chk-a", -100), ("chk-b", 90)]),
    "only one entry": ("chk-a", "chk-b", 100, [("chk-a", -100)]),
    "no entries at all": ("chk-a", "chk-b", 100, []),
    "three entries that sum to zero": ("chk-a", "chk-b", 100, [("chk-a", -100), ("chk-b", 50), ("chk-c", 50)]),
    "a negative amount": ("chk-a", "chk-b", -100, [("chk-a", 100), ("chk-b", -100)]),
    "a zero amount": ("chk-a", "chk-b", 0, [("chk-a", 0), ("chk-b", 0)]),
    "a transfer to itself": ("chk-a", "chk-a", 100, [("chk-a", -100), ("chk-a", 100)]),
    "an account that doesn't exist": ("chk-a", "chk-nobody", 100, [("chk-a", -100), ("chk-nobody", 100)]),
}


@pytest.mark.parametrize("case", list(BAD))
def test_schema_refuses(schema_db, case):
    committed_control(schema_db)
    before = counts(schema_db)
    stmts = transfer_sql(*BAD[case])
    err, _ = attempt(schema_db, stmts)
    after = counts(schema_db)
    assert err is not None, (
        f"The database accepted a transfer with {case}. Expected it to refuse, at an INSERT or at COMMIT.\n"
        f"The checks wrote it with plain SQL, bypassing your code:\n{shown(stmts)}\n"
        f"This invariant has to live in the schema (a CHECK, a foreign key, a constraint trigger), not only in your "
        f"transfer code: any other client, or a bug, could write this.")
    assert after == before, (f"The transfer with {case} was refused ({err}), yet the row counts in (transfers, entries) "
                             f"changed from {before} to {after}. A refused transaction must leave nothing behind.")


HISTORY = {
    "UPDATE an entry's amount": "UPDATE entries SET amount = amount * 2 WHERE transfer_id = :id",
    "DELETE an entry": "DELETE FROM entries WHERE transfer_id = :id",
    "DELETE a transfer": "DELETE FROM transfers WHERE id = :id",
    "UPDATE a transfer's amount": "UPDATE transfers SET amount = amount * 2 WHERE id = :id",
}


@pytest.mark.parametrize("case", list(HISTORY))
def test_history_is_append_only(schema_db, case):
    tid = committed_control(schema_db)
    sql = HISTORY[case]
    import psycopg

    with pg.connect(schema_db) as c:
        before = c.execute("SELECT account_id, amount FROM entries WHERE transfer_id = %s ORDER BY account_id", [tid]).fetchall()
        err = None
        try:
            with c.transaction():
                cur = c.execute(sql.replace(":id", "%s"), [tid])
                changed = cur.rowcount
        except psycopg.Error as e:
            err = str(e).strip().splitlines()[0]
        after = c.execute("SELECT account_id, amount FROM entries WHERE transfer_id = %s ORDER BY account_id", [tid]).fetchall()
    shown_sql = sql.replace(":id", str(tid))
    assert err is not None or (changed == 0 and after == before), (
        f"`{shown_sql}` succeeded and changed {changed} row(s). Expected the database to refuse it: the full history is "
        f"kept, so transfers and entries are append-only (a mistake is corrected by a new, reversing transfer). "
        f"Enforce it in the schema, e.g. with a trigger.\nEntries before: {before}\nEntries after: {after}")
    assert after == before, f"`{shown_sql}` was refused ({err}), but the entries changed: {before} → {after}."


# ---------------------------------------------------------------------------------------------------------------
# 3. The driver, one client at a time
# ---------------------------------------------------------------------------------------------------------------


def expect(resp: dict, what: str, ok: bool = True, error: str | None = None, **fields) -> dict:
    if ok and not resp.get("ok"):
        pytest.fail(f"{what}: expected {{\"ok\": true…}}, got {resp}.\n\n{DRIVER_WHERE}", pytrace=False)
    if not ok and (resp.get("ok") or resp.get("error") != error):
        pytest.fail(f"{what}: expected {{\"ok\": false, \"error\": \"{error}\"}}, got {resp}.\n\n{DRIVER_WHERE}", pytrace=False)
    for k, v in fields.items():
        if resp.get(k) != v:
            pytest.fail(f"{what}: expected \"{k}\": {v!r}, got {resp}.\n\n{DRIVER_WHERE}", pytrace=False)
    return resp


def db_balance(url: str, acc: str) -> int:
    with pg.connect(url) as c:
        return int(c.execute("SELECT coalesce(sum(amount), 0) FROM entries WHERE account_id = %s", [acc]).fetchone()[0])


def test_open_transfer_balance(db, clients):
    (c,) = clients(1)
    expect(c.open("alice", 0), "open alice (limit 0)")
    expect(c.open("bob", 500), "open bob (limit 500)")
    expect(c.open("alice", 0), "open alice a second time", ok=False, error="account_exists")
    expect(c.balance("alice"), "balance of a new account", balance=0)
    t = expect(c.transfer("bob", "alice", 300), "transfer bob → alice 300 (bob may go to -500)")
    if not isinstance(t.get("transfer_id"), (str, int)) or isinstance(t.get("transfer_id"), bool):
        pytest.fail(f"A successful transfer should return its \"transfer_id\" (a string or an integer). Got {t}.\n\n{DRIVER_WHERE}", pytrace=False)
    expect(c.balance("bob"), "balance of bob after sending 300", balance=-300)
    expect(c.balance("alice"), "balance of alice after receiving 300", balance=300)
    expect(c.transfer("bob", "alice", 200), "transfer bob → alice 200 (takes bob exactly to his limit, -500)")
    expect(c.balance("bob"), "balance of bob at his limit", balance=-500)
    for acc in ("alice", "bob"):
        derived = db_balance(db, acc)
        reported = c.balance(acc).get("balance")
        assert derived == reported, (f"The driver says {acc}'s balance is {reported}, but the sum of {acc}'s rows in entries "
                                     f"is {derived}. Balances must be derivable from the entries.")


def test_refused_transfers_leave_no_trace(db, clients):
    (c,) = clients(1)
    expect(c.open("alice", 0), "open alice (limit 0)")
    expect(c.open("bob", 100), "open bob (limit 100)")
    cases = [
        (("bob", "alice", 101), "insufficient_funds", "bob → alice 101 (bob's limit is 100)"),
        (("alice", "alice", 10), "same_account", "alice → alice 10"),
        (("alice", "nobody", 10), "unknown_account", "alice → nobody (no such account)"),
        (("nobody", "alice", 10), "unknown_account", "nobody → alice (no such account)"),
        (("bob", "alice", 0), "invalid_amount", "bob → alice 0"),
        (("bob", "alice", -5), "invalid_amount", "bob → alice -5"),
    ]
    for (src, dst, amount), error, what in cases:
        expect(c.transfer(src, dst, amount), f"transfer {what}", ok=False, error=error)
    expect(c.balance("nobody"), "balance of an account that doesn't exist", ok=False, error="unknown_account")
    expect(c.history("nobody"), "history of an account that doesn't exist", ok=False, error="unknown_account")
    expect(c.balance("bob"), "bob's balance after only refused transfers", balance=0)
    assert counts(db) == (0, 0), (f"After only refused transfers, (transfers, entries) should hold (0, 0) rows; they hold "
                                  f"{counts(db)}. A refused transfer must roll back everything it wrote.")


def test_history_is_kept_in_order(db, clients):
    (c,) = clients(1)
    expect(c.open("alice", 0), "open alice")
    expect(c.open("bob", 1000), "open bob (limit 1000)")
    expect(c.open("carol", 0), "open carol")
    ids = []
    for src, dst, amt in [("bob", "alice", 300), ("alice", "carol", 120), ("bob", "alice", 50), ("alice", "bob", 30)]:
        ids.append((str(expect(c.transfer(src, dst, amt), f"transfer {src} → {dst} {amt}")["transfer_id"]), src, dst, amt))
    expect(c.transfer("alice", "carol", 1000), "transfer alice → carol 1000 (more than alice has)", ok=False, error="insufficient_funds")
    want = [(tid, -amt if src == "alice" else amt) for tid, src, dst, amt in ids if "alice" in (src, dst)]
    resp = expect(c.history("alice"), "history of alice")
    entries = resp.get("entries")
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        pytest.fail(f"history should return \"entries\": a list of {{\"transfer_id\", \"amount\"}} objects. Got {resp}.\n\n{DRIVER_WHERE}", pytrace=False)
    got = [(str(e.get("transfer_id")), e.get("amount")) for e in entries]
    assert got == want, (f"alice's history should list every entry on her account, oldest first, as (transfer_id, signed "
                         f"amount):\n  expected {want}\n  got      {got}")
    expect(c.balance("alice"), "alice's balance", balance=sum(a for _, a in want))


# ---------------------------------------------------------------------------------------------------------------
# 4. Concurrency
# ---------------------------------------------------------------------------------------------------------------

CLIENTS = 20  # concurrent drivers, one database connection each (the curriculum says 50; scaled to a laptop)
RACE_ROUNDS = 5
RANDOM_TRANSFERS = 200  # per client (the curriculum says 1,000)


def run_together(cs, work) -> list:
    """Run work(i, client) on every client at once, released by a barrier. Re-raises the first exception."""
    barrier = threading.Barrier(len(cs))
    results: list = [None] * len(cs)
    errors: list[BaseException] = []

    def go(i, c):
        try:
            c.balance("warm-up")  # every driver connected and answering before the race starts
            barrier.wait(timeout=60)
            results[i] = work(i, c)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)
            barrier.abort()

    threads = [threading.Thread(target=go, args=(i, c), daemon=True) for i, c in enumerate(cs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(300)
    real = [e for e in errors if not isinstance(e, threading.BrokenBarrierError)]
    if real or errors:
        raise (real or errors)[0]
    return results


def unexpected(outcomes: list[tuple[tuple, dict]]) -> list[str]:
    return [f"{src} → {dst} {amt}: {str(r)[:220]}" for (src, dst, amt), r in outcomes
            if not r.get("ok") and r.get("error") != "insufficient_funds"]


def test_concurrent_overdraft_race(db, clients):
    """CLIENTS drivers drain one account at once. Exactly limit/amount transfers may succeed."""
    cs = clients(CLIENTS)
    setup = cs[0]
    limit, amount, per_client = 1000, 100, 3
    for r in range(RACE_ROUNDS):
        src = f"src{r}"
        dsts = [f"dst{r}-{k}" for k in range(4)]
        expect(setup.open(src, limit), f"open {src} (limit {limit})")
        for d in dsts:
            expect(setup.open(d, 0), f"open {d}")

        def work(i, c):
            return [((src, dsts[(i + k) % 4], amount), c.transfer(src, dsts[(i + k) % 4], amount)) for k in range(per_client)]

        outcomes = [o for res in run_together(cs, work) for o in res]
        odd = unexpected(outcomes)
        assert not odd, (f"Round {r + 1}: {CLIENTS} drivers each sent {per_client} transfers of {amount} out of {src} at "
                         f"the same moment. Every one should get ok, or insufficient_funds. These got something else "
                         f"(a deadlock or a serialization failure your code didn't retry?):\n  " + "\n  ".join(odd[:6]))
        ok = sum(1 for _, res in outcomes if res.get("ok"))
        bal = db_balance(db, src)
        assert ok == limit // amount and bal == -limit, (
            f"Round {r + 1}: {src} starts at 0 with an overdraft limit of {limit}; {CLIENTS} drivers each sent "
            f"{per_client} transfers of {amount} out of it at the same moment. Exactly {limit // amount} should succeed "
            f"and leave it at -{limit}.\nGot {ok} successful transfers and a balance of {bal} (the sum of its entries)."
            + ("\nThat's an overdraft: several transactions read the same balance and each decided it was enough. "
               "Look at what your transfer reads before it writes, and what stops a second transaction reading the same "
               "thing at the same time." if bal < -limit else ""))


def test_random_concurrent_transfers_keep_invariants(db, clients):
    cs = clients(CLIENTS)
    setup = cs[0]
    limits = {"bank": 1_000_000, "a1": 0, "a2": 0, "a3": 200, "a4": 500, "a5": 1000}
    for acc, l in limits.items():
        expect(setup.open(acc, l), f"open {acc} (limit {l})")
    applied: list[tuple[str, str, int, str]] = []
    for acc in list(limits)[1:]:
        r = expect(setup.transfer("bank", acc, 500), f"transfer bank → {acc} 500 (seed money)")
        applied.append(("bank", acc, 500, str(r["transfer_id"])))
    accs = list(limits)

    stop = threading.Event()  # the first unexpected response ends the run early: no need to wait for 4,000

    def work(i, c):
        rng = random.Random(9000 + i)
        out = []
        for _ in range(RANDOM_TRANSFERS):
            if stop.is_set():
                break
            src, dst = rng.sample(accs, 2)
            amt = rng.randint(1, 400)
            r = c.transfer(src, dst, amt)
            out.append(((src, dst, amt), r))
            if not r.get("ok") and r.get("error") != "insufficient_funds":
                stop.set()
        return out

    outcomes = [o for res in run_together(cs, work) for o in res]
    odd = unexpected(outcomes)
    assert not odd, (f"{CLIENTS} drivers sent {RANDOM_TRANSFERS} random transfers each, in every direction, at once. Each "
                     f"should get ok or insufficient_funds; these got something else (a deadlock from locking accounts "
                     f"in different orders, or a serialization failure that wasn't retried?):\n  " + "\n  ".join(odd[:6]))
    applied += [(s, d, a, str(r.get("transfer_id"))) for (s, d, a), r in outcomes if r.get("ok")]
    expected = Counter()
    for s, d, a, _ in applied:
        expected[s] -= a
        expected[d] += a

    problems = []
    with pg.connect(db) as conn:
        bad_transfers = conn.execute(
            "SELECT transfer_id, count(*), sum(amount) FROM entries GROUP BY transfer_id HAVING count(*) <> 2 OR sum(amount) <> 0 LIMIT 5"
        ).fetchall()
        n_transfers = conn.execute("SELECT count(*) FROM transfers").fetchone()[0]
        db_ids = {str(r[0]) for r in conn.execute("SELECT DISTINCT transfer_id FROM entries")}
    if bad_transfers:
        problems.append(f"transfers whose entries aren't exactly two summing to zero (transfer_id, count, sum): {bad_transfers}")
    if n_transfers != len(applied):
        problems.append(f"the transfers table has {n_transfers} rows, but {len(applied)} transfers were acknowledged with ok")
    acked = {tid for *_, tid in applied}
    if acked - db_ids:
        problems.append(f"acknowledged transfers with no entries in the database: {sorted(acked - db_ids)[:5]}")
    total = 0
    for acc, l in limits.items():
        derived = db_balance(db, acc)
        reported = setup.balance(acc).get("balance")
        hist = setup.history(acc).get("entries") or []
        total += derived
        if derived < -l:
            problems.append(f"{acc} is at {derived}, below its overdraft limit of -{l}")
        if derived != expected[acc]:
            problems.append(f"{acc}: the acknowledged transfers add up to {expected[acc]}, but its entries sum to {derived}")
        if reported != derived:
            problems.append(f"{acc}: the driver reports balance {reported}, but its entries sum to {derived}")
        if sum(e.get("amount", 0) for e in hist) != derived:
            problems.append(f"{acc}: its history ({len(hist)} entries) sums to {sum(e.get('amount', 0) for e in hist)}, not {derived}")
    if total != 0:
        problems.append(f"the balances of all accounts add up to {total}; double entry means they always add up to 0")
    ok = len(applied) - len(limits) + 1
    assert not problems, (f"After {CLIENTS} drivers × {RANDOM_TRANSFERS} random concurrent transfers ({ok} succeeded), "
                          f"the ledger is inconsistent:\n  " + "\n  ".join(problems[:10]))


# ---------------------------------------------------------------------------------------------------------------
# 5. The anomaly scripts, run by twosession
# ---------------------------------------------------------------------------------------------------------------

ANOMALY_RUNS = 3
ANOMALIES = {"1": "a lost update or an overdraft under READ COMMITTED", "2": "a write skew that survives REPEATABLE READ"}
STRONGER = re.compile(r"repeatable\s+read|serializable|default_transaction_isolation", re.I)
REPEATABLE = re.compile(r"repeatable\s+read", re.I)
SCRIPT_WHERE = f"See {BRIEF}, 'The anomaly scripts', and try it yourself: python run.py twosession anomalies/{{name}}.sql"


def load(n: str, kind: str) -> twosession.Script:
    name = f"{n}-{kind}"
    path = REPO / "anomalies" / f"{name}.sql"
    if not path.exists():
        pytest.fail(f"anomalies/{name}.sql doesn't exist yet. Anomaly {n} is {ANOMALIES[n]}; write the {kind} version as "
                    f"a two-session script.\n{SCRIPT_WHERE.format(name=name)}", pytrace=False)
    try:
        script = twosession.parse(path)
    except twosession.ScriptError as e:
        pytest.fail(f"{e}\n{SCRIPT_WHERE.format(name=name)}", pytrace=False)
    if {s.who for s in script.steps} != {"A", "B"} or script.switches < 2:
        pytest.fail(f"anomalies/{name}.sql should interleave two sessions: steps for both A and B, switching between them "
                    f"at least twice (A, B, A…). It has {len(script.steps)} steps: "
                    f"{' '.join(s.who for s in script.steps)}.", pytrace=False)
    return script


def run_script(script: twosession.Script, tmp_path: Path, name: str, i: int) -> twosession.Outcome:
    lines: list[str] = []
    with pg.fresh_database("fnd09") as url:
        migrated(url, tmp_path / f"migrate-{i}.log")
        try:
            out = twosession.run(script, url, say=lines.append)
        except twosession.ScriptError as e:
            pytest.fail(f"anomalies/{name}.sql: {e}\n{SCRIPT_WHERE.format(name=name)}", pytrace=False)
    (tmp_path / f"{name}-{i}.txt").write_text("\n".join(lines))
    if out.before:
        pytest.fail(f"anomalies/{name}.sql: the check already returns rows right after `-- setup`, before either session "
                    f"has run: {out.before[:3]}. The invariant must hold after setup, so that only the two sessions can "
                    f"break it.", pytrace=False)
    if out.hung:
        pytest.fail(f"anomalies/{name}.sql got stuck: {out.hung}\n\nWhat ran:\n" + "\n".join(lines[-25:]), pytrace=False)
    return out


@pytest.mark.parametrize("n", list(ANOMALIES))
def test_naive_anomaly_script_reproduces(postgres, tmp_path, n):
    name = f"{n}-naive"
    script = load(n, "naive")
    sessions = script.session_sql("A") + "\n" + script.session_sql("B")
    if n == "1" and STRONGER.search(sessions + script.setup):
        pytest.fail(f"anomalies/{name}.sql should run at READ COMMITTED, Postgres's default, but it asks for "
                    f"'{STRONGER.search(sessions + script.setup).group(0)}'.", pytrace=False)
    if n == "2":
        weak = [w for w in "AB" if not REPEATABLE.search(script.session_sql(w))]
        if weak or re.search(r"serializable", sessions, re.I):
            pytest.fail(f"anomalies/{name}.sql should show a write skew that survives REPEATABLE READ: both sessions "
                        f"start with BEGIN ISOLATION LEVEL REPEATABLE READ (or SET TRANSACTION …), and neither uses "
                        f"SERIALIZABLE. Missing in session(s): {', '.join(weak) or 'none'}.", pytrace=False)
    for i in range(ANOMALY_RUNS):
        out = run_script(script, tmp_path, name, i)
        assert out.violations, (
            f"anomalies/{name}.sql ran to the end (run {i + 1} of {ANOMALY_RUNS}) and its check returned no rows, so the "
            f"anomaly didn't happen. A naive script must break its invariant every time: you control the interleaving, "
            f"so it shouldn't depend on luck.\nSteps that blocked: {', '.join(out.blocked) or 'none'}. Errors: "
            f"{'; '.join(out.errors) or 'none'}.\nFull output: {tmp_path / f'{name}-{i}.txt'}\n{SCRIPT_WHERE.format(name=name)}")


@pytest.mark.parametrize("n", list(ANOMALIES))
def test_fixed_anomaly_script_holds(postgres, tmp_path, n):
    name = f"{n}-fixed"
    script = load(n, "fixed")
    for i in range(ANOMALY_RUNS):
        out = run_script(script, tmp_path, name, i)
        assert not out.violations, (
            f"anomalies/{name}.sql (run {i + 1} of {ANOMALY_RUNS}): its check returned rows, so the fix didn't hold:\n  "
            + "\n  ".join(out.violations[:5])
            + f"\nSteps that blocked: {', '.join(out.blocked) or 'none'}. Errors: {'; '.join(out.errors) or 'none'}.\n"
            f"Full output: {tmp_path / f'{name}-{i}.txt'}\n{SCRIPT_WHERE.format(name=name)}")


# ---------------------------------------------------------------------------------------------------------------
# 6. ISOLATION.md
# ---------------------------------------------------------------------------------------------------------------

SECTIONS = {
    "anomaly 1 (the lost update or overdraft)": re.compile(r"lost update|overdraft", re.I),
    "anomaly 2 (the write skew)": re.compile(r"write.skew", re.I),
    "what the fixes cost": re.compile(r"\bcost", re.I),
}


def test_isolation_md():
    path = REPO / "ISOLATION.md"
    assert path.exists(), ("ISOLATION.md doesn't exist yet. It explains each anomaly, each fix, and what the fixes cost "
                           f"(see {BRIEF}, 'Deliverables').")
    heads = [l for l in path.read_text(encoding="utf-8").splitlines() if l.lstrip().startswith("#")]
    missing = [name for name, rx in SECTIONS.items() if not any(rx.search(h) for h in heads)]
    assert not missing, f"ISOLATION.md needs a heading for each of: {', '.join(missing)}. Headings found: {heads or 'none'}."
