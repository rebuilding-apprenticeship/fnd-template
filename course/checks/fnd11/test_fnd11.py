"""FND-11 · A CLI client with retries and idempotency.

The checks start your server (`./run.sh ledgerlite`, as in FND-10) on a fresh, migrated database, put
flaky, a fault-injecting proxy (course/checks/harness/flaky.py), in front of it, and run your CLI as
`./run.sh ledger …` with LEDGER_URL pointing at the proxy. The proxy records every request it sees, with
its Idempotency-Key, so the checks can count attempts and time the gaps between them. The ledger itself is
checked with SQL: every transfer in these checks has an amount no other transfer has.

They verify: the server's side of idempotency (keys required, replays, a reused key, concurrent duplicates);
the JSON output; exact money parsing; bad input refused before anything is sent; refusals not retried;
retryable failures retried with the same key, Retry-After honoured; giving up in time, with backoff that
grows and has jitter; exit codes as declared in RETRIES.md; and 200 transfers through 30% faults, each
applied exactly once.

What they cannot judge (your reviewer will): whether your --help is clear to a newcomer, whether your
retry decisions in RETRIES.md are well argued, and your own tests.
"""

from __future__ import annotations

import json
import statistics
import uuid

import pytest

from harness import pg
from harness.cli import load_exit_codes, run_ledger
from harness.flaky import Flaky
from harness.http import SLACK_MS
from harness.ledgerlite import Api, parallel
from harness.proc import REPO

WHERE = "See course/briefs/FND-11.md."
GIVE_UP_S = 30


def _fail(msg: str) -> None:
    pytest.fail(msg, pytrace=False)


@pytest.fixture
def codes() -> dict[str, int]:
    try:
        return load_exit_codes()
    except AssertionError as e:
        msg = str(e)
    pytest.fail(msg, pytrace=False)


@pytest.fixture
def setup(ledgerlite, db):
    """(server port, Api, bank account, prefix). The bank can go 10^12 below zero."""
    port, prog = ledgerlite()
    api = Api(port)
    prefix = f"l{uuid.uuid4().hex[:5]}"
    api.open(f"{prefix}-bank", 10**12)
    yield port, api, f"{prefix}-bank", prefix
    api.close()


def _applied(db: str, amounts: list[int]) -> dict[int, int]:
    """How many transfers in the ledger have each of these amounts."""
    with pg.connect(db) as conn:
        rows = conn.execute("SELECT amount, count(*) FROM transfers WHERE amount = ANY(%s) GROUP BY amount", [amounts]).fetchall()
    got = {int(a): int(n) for a, n in rows}
    return {a: got.get(a, 0) for a in amounts}


def _money(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


def _attempts(proxy: Flaky, path: str = "/transfers") -> list:
    return [e for e in proxy.snapshot() if e.path.split("?")[0] == path]


# ---------------------------------------------------------------- documents and help


def test_retries_md(codes):
    text = (REPO / "RETRIES.md").read_text(encoding="utf-8")
    for needle, why in (("500", "what you decided for 500, and why (course/briefs/LEDGERLITE-API.md asks)"),
                        ("429", "how you treat 429 and Retry-After"), ("jitter", "your backoff and its jitter")):
        if needle.lower() not in text.lower():
            _fail(f"RETRIES.md doesn't mention {needle!r}. It should say {why}. {WHERE}")


def test_help_text():
    r = run_ledger(["--help"], "http://127.0.0.1:9")
    if r.code != 0:
        _fail(f"`ledger --help` should print the help and exit 0.\n{r.show()}")
    text = (r.stdout + r.stderr).lower()
    missing = [w for w in ("transfer", "balance", "history", "--json", "--amount", "ledger_url") if w not in text]
    if missing:
        _fail(f"`ledger --help` doesn't mention: {', '.join(missing)}. A new user needs each of these to use the CLI "
              f"without reading the source.\n{r.show()}")
    t = run_ledger(["transfer", "--help"], "http://127.0.0.1:9")
    if t.code != 0:
        _fail(f"`ledger transfer --help` should print help and exit 0.\n{t.show()}")


# ---------------------------------------------------------------- the server's side


def test_server_idempotency(setup, db):
    port, api, bank, p = setup
    a, poor = f"{p}-a", f"{p}-poor"
    api.open(a)
    api.open(poor, 0)
    r = api.call("POST", "/transfers", {"from": bank, "to": a, "amount": 1101})
    if r.status != 400 or r.code != "invalid_request":
        _fail(f"{r.show()}\nexpected 400 invalid_request: from FND-11 on a transfer needs an Idempotency-Key header.")
    key = f"k-{uuid.uuid4()}"
    first = api.expect(api.transfer(bank, a, 1102, key), 201)
    again = api.transfer(bank, a, 1102, key)
    if again.status != 201 or again.body != first.body:
        _fail(f"The same transfer sent twice with the same Idempotency-Key:\n  first:  {first.show()}\n  second: {again.show()}\n"
              "expected the second to get the same status and body.")
    if (again.header("idempotent-replayed") or "").lower() != "true":
        _fail(f"A replayed transfer should carry the header `Idempotent-Replayed: true`.\n  {again.show()}")
    other = api.transfer(bank, a, 1103, key)
    if other.status != 409 or other.code != "idempotency_key_reused":
        _fail(f"The same Idempotency-Key with a different amount:\n  {other.show()}\nexpected 409 idempotency_key_reused.")
    k2 = f"k-{uuid.uuid4()}"
    refused = api.transfer(poor, a, 1104, k2)
    if refused.status != 422:
        _fail(f"{refused.show()}\nexpected 422 insufficient_funds from an account with nothing in it.")
    api.must_transfer(bank, poor, 5000)
    replay = api.transfer(poor, a, 1104, k2)
    if replay.status != 422:
        _fail(f"A transfer was refused (422), then the account was funded, then the same request was sent again with the "
              f"same key:\n  {replay.show()}\nexpected the original 422 again: a key's answer doesn't change "
              "(course/briefs/LEDGERLITE-API.md, 'Idempotency').")
    k3 = f"k-{uuid.uuid4()}"

    def dup(i: int):
        c = Api(port)
        try:
            return c.transfer(bank, a, 1105, k3)
        finally:
            c.close()

    replies = parallel(20, dup)
    ids = {json.dumps(r.body.get("id")) for r in replies if r.status == 201 and isinstance(r.body, dict)}
    odd = [r.show() for r in replies if not (r.status == 201 or (r.status == 409 and r.code == "request_in_progress"))]
    if odd or len(ids) != 1:
        _fail(f"20 identical transfers with one Idempotency-Key, all at once: expected each to get the one transfer's 201 "
              f"(or 409 request_in_progress). Got {len(ids)} different transfer ids; unexpected answers: {odd[:3]}")
    counts = _applied(db, [1101, 1102, 1103, 1104, 1105])
    if counts != {1101: 0, 1102: 1, 1103: 0, 1104: 0, 1105: 1}:
        _fail(f"Transfers in the ledger by amount: {counts}. Expected 1102 and 1105 once each and none of the others "
              "(1101 had no key, 1103 reused a key, 1104 was refused).")


# ---------------------------------------------------------------- the CLI against a well-behaved server


def test_json_output(setup, codes, db):
    port, api, bank, p = setup
    url = f"http://127.0.0.1:{port}"
    a = f"{p}-a"
    api.open(a)
    t = run_ledger(["transfer", "--from", bank, "--to", a, "--amount", "15.00", "--json"], url)
    if t.code != codes["ok"]:
        _fail(f"A transfer the server accepts should exit {codes['ok']}.\n{t.show()}")
    tj = t.json()
    if not (isinstance(tj, dict) and tj.get("amount") == 1500 and tj.get("from") == bank and tj.get("to") == a
            and isinstance(tj.get("id"), (str, int)) and isinstance(tj.get("created_at"), str)):
        _fail(f"`transfer --json` should print the transfer as the server returned it: "
              f"{{\"id\", \"from\", \"to\", \"amount\": 1500, \"created_at\"}}, amount in minor units.\n{t.show()}")
    b = run_ledger(["balance", a, "--json"], url)
    if b.code != codes["ok"] or b.json() != {"id": a, "balance": 1500}:
        _fail(f"`balance --json` should print {{\"id\": \"{a}\", \"balance\": 1500}}.\n{b.show()}")
    h = run_ledger(["history", a, "--json"], url)
    hj = h.json()
    entries = hj.get("entries") if isinstance(hj, dict) else None
    if (h.code != codes["ok"] or not isinstance(entries, list) or len(entries) != 1
            or entries[0].get("amount") != 1500 or entries[0].get("counterparty") != bank):
        _fail(f"`history --json` should print {{\"id\": ..., \"entries\": [...]}} with the entries as the API returns them "
              f"(one here: amount 1500 from {bank}).\n{h.show()}")
    human = run_ledger(["balance", a], url)
    if human.code != codes["ok"] or "15.00" not in human.stdout or human.json() is not None:
        _fail(f"Without --json, `balance` should print something a person reads, with the amount as 15.00.\n{human.show()}")


def test_history_follows_pages_and_since(setup, codes):
    port, api, bank, p = setup
    url = f"http://127.0.0.1:{port}"
    a = f"{p}-h"
    api.open(a)
    for i in range(120):
        api.must_transfer(bank, a, 1 + i)
    h = run_ledger(["history", a, "--json"], url)
    entries = (h.json() or {}).get("entries") if isinstance(h.json(), dict) else None
    if not isinstance(entries, list) or [e.get("amount") for e in entries] != [1 + i for i in range(120)]:
        n = len(entries) if isinstance(entries, list) else "no"
        _fail(f"`history --json` on an account with 120 entries printed {n} entries. The server answers 100 at most per "
              "page, with `next` for the rest: follow it until it is null. Expected all 120, oldest first.\n" + h.show()[:600])
    later = run_ledger(["history", a, "--since", "2999-01-01", "--json"], url)
    if later.code != codes["ok"] or (later.json() or {}).get("entries") != []:
        _fail(f"`history --since 2999-01-01` should list no entries.\n{later.show()}")
    early = run_ledger(["history", a, "--since", "2000-01-01", "--json"], url)
    if early.code != codes["ok"] or len((early.json() or {}).get("entries") or []) != 120:
        _fail(f"`history --since 2000-01-01` should list all 120 entries.\n" + early.show()[:600])


# ---------------------------------------------------------------- money


def test_amounts_are_exact(setup, codes, db):
    port, api, bank, p = setup
    a = f"{p}-m"
    api.open(a)
    cases = {"0.29": 29, "1.15": 115, "19.99": 1999, "10": 1000, "10.5": 1050, "4.35": 435, "1234567.89": 123456789}
    with Flaky(port) as proxy:
        for text, cents in cases.items():
            before = len(_attempts(proxy))
            r = run_ledger(["transfer", "--from", bank, "--to", a, "--amount", text, "--json"], proxy.url)
            sent = [e.json() for e in _attempts(proxy)[before:]]
            if r.code != codes["ok"] or not sent or any(not isinstance(s, dict) or s.get("amount") != cents for s in sent):
                _fail(f"`--amount {text}` should send \"amount\": {cents} (integer minor units). Request bodies sent: "
                      f"{[e.body[:120] for e in _attempts(proxy)[before:]]}\nA float turns 0.29 into 28.999999999999996.\n{r.show()}")
        start = api.balance(a)
        for _ in range(3):
            r = run_ledger(["transfer", "--from", bank, "--to", a, "--amount", "0.1"], proxy.url)
            if r.code != codes["ok"]:
                _fail(f"`--amount 0.1` should work.\n{r.show()}")
        end = api.balance(a)
    if end - start != 30:
        _fail(f"Three transfers of 0.1 changed the balance by {end - start} minor units; expected exactly 30 (0.30).")


def test_bad_input_is_a_usage_error(setup, codes):
    port, api, bank, p = setup
    with Flaky(port) as proxy:
        for amount in ("1.234", "-5", "abc", "1e3", "0", "0.00", "", "1,50", "0x10", "Infinity", "NaN", "99999999999999999999"):
            r = run_ledger(["transfer", "--from", bank, "--to", f"{p}-x", "--amount", amount], proxy.url)
            if r.code != codes["usage"]:
                _fail(f"`--amount {amount!r}` isn't a valid amount: expected exit code {codes['usage']} (usage) and a "
                      f"message saying what's wrong.\n{r.show()}")
        r = run_ledger(["transfer", "--from", bank, "--amount", "1.00"], proxy.url)
        if r.code != codes["usage"]:
            _fail(f"A transfer without --to: expected exit code {codes['usage']} (usage).\n{r.show()}")
        if proxy.snapshot():
            _fail("These command lines are wrong, so nothing should be sent, but the server got:\n" + proxy.summary())


# ---------------------------------------------------------------- refusals and retries


def test_refusals_are_not_retried(setup, codes, db):
    port, api, bank, p = setup
    poor = f"{p}-poor"
    api.open(poor, 0)
    with Flaky(port) as proxy:
        r = run_ledger(["transfer", "--from", poor, "--to", bank, "--amount", "12.01", "--json"], proxy.url)
        if r.code != codes["refused"]:
            _fail(f"Insufficient funds: expected exit code {codes['refused']} (refused).\n{r.show()}")
        err = (r.json() or {}).get("error") if isinstance(r.json(), dict) else None
        if not isinstance(err, dict) or err.get("code") != "insufficient_funds":
            _fail(f"With --json, a refusal should print {{\"error\": {{\"code\": \"insufficient_funds\", \"message\": ...}}}}.\n{r.show()}")
        if len(_attempts(proxy)) != 1:
            _fail(f"422 means the same request gets the same answer: it must not be retried. The server got:\n{proxy.summary()}")
        before = len(proxy.snapshot())
        u = run_ledger(["transfer", "--from", bank, "--to", f"{p}-nobody", "--amount", "12.02"], proxy.url)
        if u.code != codes["refused"]:
            _fail(f"An unknown account: expected exit code {codes['refused']} (refused).\n{u.show()}")
        if len(proxy.snapshot()) - before != 1:
            _fail(f"404 must not be retried. The server got:\n{proxy.summary(proxy.snapshot()[before:])}")
        b = run_ledger(["balance", f"{p}-nobody"], proxy.url)
        if b.code != codes["refused"]:
            _fail(f"`balance` of an unknown account: expected exit code {codes['refused']} (refused).\n{b.show()}")
    if _applied(db, [1201, 1202]) != {1201: 0, 1202: 0}:
        _fail("A refused transfer appeared in the ledger.")


SCENARIOS = [
    # (faults for the first requests, what it tests, the amount in cents)
    (["503", "503"], "two 503s, then the server", 1301),
    (["drop-before"], "a connection dropped before the request reached the server", 1302),
    (["drop-after"], "a connection dropped after the server applied the transfer", 1303),
    (["504-after"], "a 504 after the server applied the transfer", 1304),
    (["drop-after", "503", "drop-before"], "applied, then two failures on the retries", 1305),
]


@pytest.mark.parametrize("script,what,cents", SCENARIOS, ids=["503-503", "drop-before", "drop-after", "504-after", "mixed"])
def test_retries_reuse_the_key(setup, codes, db, script, what, cents):
    port, api, bank, p = setup
    a = f"{p}-r"
    api.open(a)
    with Flaky(port, script=list(script)) as proxy:
        r = run_ledger(["transfer", "--from", bank, "--to", a, "--amount", _money(cents), "--json"], proxy.url)
        attempts = _attempts(proxy)
    where = f"\nWhat the proxy saw:\n{proxy.summary()}\n{r.show()}"
    if r.code != codes["ok"]:
        _fail(f"With {what}, the CLI should retry and succeed (exit {codes['ok']}).{where}")
    keys = {e.key for e in attempts}
    if len(attempts) != len(script) + 1:
        _fail(f"With {what}, expected {len(script) + 1} attempts: one per fault, then one that gets through.{where}")
    if None in keys or len(keys) != 1:
        _fail(f"Every attempt of one transfer must carry the same Idempotency-Key; these carried {sorted(map(str, keys))}.{where}")
    n = _applied(db, [cents])[cents]
    if n != 1:
        _fail(f"With {what}, the transfer is in the ledger {n} times; expected exactly once.{where}")
    got = r.json()
    if isinstance(got, dict) and "drop-after" in script[:1]:
        with pg.connect(db) as conn:
            (tid,) = conn.execute("SELECT id FROM transfers WHERE amount = %s", [cents]).fetchone()
        if str(got.get("id")) != str(tid):
            _fail(f"The first attempt was applied as transfer {tid}; the CLI printed transfer {got.get('id')!r}. The retry "
                  f"should get the original transfer back (the server replays it).{where}")


def test_retry_after_is_honoured(setup, codes):
    port, api, bank, p = setup
    a = f"{p}-ra"
    api.open(a)
    with Flaky(port, script=["429"], retry_after="1") as proxy:
        r = run_ledger(["transfer", "--from", bank, "--to", a, "--amount", "13.50"], proxy.url)
        attempts = _attempts(proxy)
    if r.code != codes["ok"] or len(attempts) != 2:
        _fail(f"After a 429 with Retry-After: 1, the CLI should wait and try once more.\n{proxy.summary()}\n{r.show()}")
    gap = attempts[1].t - attempts[0].t
    if gap < 0.9:
        _fail(f"The proxy answered 429 with `Retry-After: 1`, and the CLI retried {gap * 1000:.0f} ms later. "
              f"Wait at least as long as Retry-After says.\n{proxy.summary()}")
    with Flaky(port, script=["drop-before", "503"]) as proxy:
        b = run_ledger(["balance", a, "--json"], proxy.url)
    if b.code != codes["ok"] or not isinstance(b.json(), dict) or b.json().get("balance") != 1350:
        _fail(f"`balance` should retry a dropped connection and a 503 too.\n{proxy.summary()}\n{b.show()}")


def test_backoff_grows_has_jitter_and_gives_up(setup, codes):
    port, api, bank, p = setup
    a = f"{p}-g"
    api.open(a)
    runs = 6
    with Flaky(port, decide=lambda ev: "503") as proxy:
        results = parallel(runs, lambda i: run_ledger(
            ["transfer", "--from", bank, "--to", a, "--amount", _money(1400 + i), "--json"], proxy.url, timeout=GIVE_UP_S + 30))
        by_key = proxy.by_key()
    where = f"\nWhat the proxy saw for one of them:\n{proxy.summary(next(iter(by_key.values()), []))}"
    for r in results:
        if r.code != codes["unavailable"]:
            _fail(f"Against a server that only ever answers 503, the CLI should give up with exit code "
                  f"{codes['unavailable']} (unavailable).\n{r.show()}{where}")
        if r.elapsed > GIVE_UP_S + SLACK_MS / 1000:
            _fail(f"The CLI took {r.elapsed:.1f} s to give up; give up within {GIVE_UP_S} s.\n{r.show()}")
        err = r.json().get("error") if isinstance(r.json(), dict) else None
        if not isinstance(err, dict) or not isinstance(err.get("code"), str):
            _fail(f"With --json, giving up should print {{\"error\": {{\"code\": ..., \"message\": ...}}}}.\n{r.show()}")
    if len(by_key) != runs:
        _fail(f"{runs} separate transfers should use {runs} different Idempotency-Keys (one each, reused on its retries); "
              f"the proxy saw {len(by_key)}: {sorted(by_key)[:8]}{where}")
    seqs = []
    for key, evs in by_key.items():
        if len(evs) < 4:
            _fail(f"The CLI gave up after {len(evs)} attempts. Make at least 4 before giving up on 503s, so a server's "
                  f"bad second doesn't become a failed command.{where}")
        seqs.append([(b.t - a_.t) * 1000 for a_, b in zip(evs, evs[1:])])
    depth = min(len(s) for s in seqs)
    gaps_at = [[s[i] for s in seqs] for i in range(depth)]
    shown = "\n".join(f"    retry {i + 1}: " + ", ".join(f"{g:.0f}" for g in col) + " ms" for i, col in enumerate(gaps_at))
    if statistics.mean(gaps_at[-1]) <= statistics.mean(gaps_at[0]):
        _fail(f"The waits between attempts don't grow. Across {runs} runs (one column per run):\n{shown}\n"
              "Expected exponential backoff: on average, later waits are longer than the first.")
    jittered = any(max(col) - min(col) > max(15.0, 0.25 * statistics.median(col)) for col in gaps_at)
    if not jittered:
        _fail(f"The waits between attempts are the same in every run, so they have no jitter:\n{shown}\n"
              "With jitter, clients that failed together don't all retry at the same moment.")


# ---------------------------------------------------------------- the main event


def test_exactly_once_through_30_percent_faults(setup, codes, db):
    port, api, bank, p = setup
    targets = [f"{p}-t{i}" for i in range(8)]
    for t in targets:
        api.open(t)
    n = 200
    amounts = [2000 + i for i in range(n)]
    problems: list[str] = []
    with Flaky(port, rate=0.3, seed=11) as proxy:

        def worker(w: int) -> None:
            for i in range(w, n, 8):
                cents = amounts[i]
                args = ["transfer", "--from", bank, "--to", targets[w], "--amount", _money(cents), "--json"]
                r = run_ledger(args, proxy.url)
                tries = 1
                while r.code != codes["ok"] and tries < 4:
                    if r.code != codes["unavailable"]:
                        problems.append(f"transfer of {_money(cents)} exited {r.code}, expected ok or unavailable.\n{r.show()}")
                        return
                    keys = {e.key for e in proxy.snapshot() if (e.json() or {}).get("amount") == cents} - {None}
                    if len(keys) != 1:
                        problems.append(f"the attempts of the transfer of {_money(cents)} carried keys {sorted(keys)}; expected one.")
                        return
                    r = run_ledger(args + ["--idempotency-key", keys.pop()], proxy.url)  # finish it, as RETRIES.md tells a user to
                    tries += 1
                if r.code != codes["ok"]:
                    problems.append(f"the transfer of {_money(cents)} still failed after 4 runs.\n{r.show()}")
                    return

        parallel(8, worker)
        events = proxy.snapshot()
    if problems:
        _fail("Through flaky at 30% faults: " + problems[0])
    keys_by_amount: dict[int, set] = {}
    for e in events:
        body = e.json()
        if isinstance(body, dict) and body.get("amount") in amounts:
            keys_by_amount.setdefault(body["amount"], set()).add(e.key)
    reused = [a for a, ks in keys_by_amount.items() if len(ks) != 1 or None in ks]
    if reused:
        _fail(f"Some transfers were retried with a different Idempotency-Key (or none), e.g. {_money(reused[0])}: "
              f"{sorted(map(str, keys_by_amount[reused[0]]))}. A retry must reuse the key.")
    all_keys = [next(iter(ks)) for ks in keys_by_amount.values()]
    if len(set(all_keys)) != len(all_keys):
        _fail("Two different transfers used the same Idempotency-Key. Each transfer needs its own.")
    counts = _applied(db, amounts)
    wrong = {a: c for a, c in counts.items() if c != 1}
    if wrong:
        sample = ", ".join(f"{_money(a)} ×{c}" for a, c in list(wrong.items())[:6])
        _fail(f"{n} transfers through 30% faults: {len(wrong)} aren't in the ledger exactly once ({sample}). "
              f"Each must be applied exactly once.")
