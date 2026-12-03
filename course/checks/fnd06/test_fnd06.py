"""FND-06 · Races by hand: produce, observe, fix.

What these checks verify, from outside, in any language:
  1. Races 1-3: without --fixed, the bug shows in at least 2 of 40 runs (5%); with --fixed, in none of
     100 runs. A hang counts as "the bug showed" for the deadlock, but your program should detect its
     own deadlock and exit 1 (see the brief).
  2. Race 4: if `./run.sh race 4` is set up, the same rule. If it isn't, races/04.md must argue why no
     race remains.
  3. races/01.md … 04.md exist, each with an interleaving table and sections on reproduction, the fix and
     why the fix is sufficient; races/ has your reproduction script.

What they cannot judge (your reviewer will, live): whether the interleaving tables are correct, whether
the fix is minimal and the sufficiency argument holds, and whether #4 is a real race. There's no race
detector for Python or TypeScript, so that part of the curriculum's checks doesn't apply here.
"""

from __future__ import annotations

import re

import pytest

from harness.proc import REPO
from harness.races import BUG, CRASH, HANG, NOT_SETUP, OK, run_many, run_once

BUGGY_RUNS, BUGGY_MIN = 40, 2  # the curriculum's "at least 1 in 20", scaled down to stay under 2 minutes
FIXED_RUNS = 100
TIMEOUT_S = 6.0
NAMES = {"1": "lost update", "2": "check-then-act", "3": "deadlock", "4": "a race in your kvd or WorkerPool"}
WHERE = "Look at the `race` line in run.sh, your program for race {n}, and course/briefs/FND-06.md, 'How the checks run your races'."


def _example(o) -> str:
    text = (o.stdout.strip() or "(nothing on stdout)") + ("\n  stderr: " + o.stderr.strip()[-600:] if o.stderr.strip() else "")
    return f"exit {o.code}: {text}"


def _check_race(n: str) -> None:
    where = WHERE.format(n=n)
    probe = run_once(n, False, TIMEOUT_S)
    if probe.kind == NOT_SETUP:
        pytest.fail(f"`./run.sh race {n}` isn't set up yet (it exited 2).\nEdit run.sh so that `race` starts your "
                    f"programs; race {n} is: {NAMES[n]}.\n\nrun.sh said: {probe.stderr.strip() or '(nothing)'}", pytrace=False)

    buggy = run_many(n, False, BUGGY_RUNS, TIMEOUT_S)
    crash = buggy.first(CRASH) or buggy.first(NOT_SETUP)
    if crash:
        pytest.fail(f"Race {n} ({NAMES[n]}) without --fixed: a run neither passed nor reported the bug. Expected exit 0 "
                    f"(behaved) or exit 1 with one line on stdout saying what went wrong.\nGot {_example(crash)}\n"
                    f"All runs: {buggy.summary()}.\n\n{where}", pytrace=False)
    showed = buggy.counts[BUG] + buggy.counts[HANG]
    if showed < BUGGY_MIN:
        pytest.fail(f"Race {n} ({NAMES[n]}) without --fixed: the bug showed in {showed} of {BUGGY_RUNS} runs; expected at "
                    f"least {BUGGY_MIN} (1 in 20). Make it reproducible on purpose (more iterations, a barrier, a "
                    f"deliberately wide window) and say how in races/0{n}.md.\n\n{where}", pytrace=False)

    fixed = run_many(n, True, FIXED_RUNS, TIMEOUT_S)
    bad = fixed.first(BUG) or fixed.first(HANG) or fixed.first(CRASH) or fixed.first(NOT_SETUP)
    if bad:
        what = "hung (killed after %.0f s)" % TIMEOUT_S if bad.kind == HANG else _example(bad)
        pytest.fail(f"Race {n} ({NAMES[n]}) with --fixed: expected every one of {FIXED_RUNS} runs to exit 0. "
                    f"Results: {fixed.summary()}.\nFirst bad run: {what}\n\n{where}", pytrace=False)
    if buggy.counts[HANG]:
        print(f"note: race {n} hung in {buggy.counts[HANG]} runs and was killed. That counts as the bug showing, "
              f"but your program should detect the deadlock itself and exit 1.")


@pytest.mark.parametrize("n", ["1", "2", "3"])
def test_race_reproduces_and_fix_holds(n):
    _check_race(n)


def test_race_4_program_if_any():
    probe = run_once("4", False, TIMEOUT_S)
    if probe.kind == NOT_SETUP:
        pytest.skip("No program for race 4 (`./run.sh race 4` exits 2), so races/04.md must argue that none remains.")
    _check_race("4")


TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$")
SECTIONS = {
    "how you made it reproducible": re.compile(r"reproduc", re.I),
    "the fix": re.compile(r"\bfix", re.I),
    "why the fix is sufficient": re.compile(r"sufficien", re.I),
}
NO_RACE = re.compile(r"no race|none remains|why none|argument", re.I)


def _writeup(n: str):
    path = REPO / "races" / f"0{n}.md"
    if not path.exists():
        pytest.fail(f"races/0{n}.md doesn't exist yet. Copy course/races/TEMPLATE.md to races/0{n}.md and fill it in "
                    f"for race {n} ({NAMES[n]}).", pytrace=False)
    text = path.read_text(encoding="utf-8")
    if "TEMPLATE:" in text:
        pytest.fail(f"races/0{n}.md still contains the template's 'TEMPLATE:' instructions. Replace them with your write-up.", pytrace=False)
    lines = text.splitlines()
    has_table = any(TABLE_RULE.match(b) and TABLE_ROW.match(a) for a, b in zip(lines, lines[1:]))
    heads = [l for l in lines if l.lstrip().startswith("#")]
    missing = [name for name, rx in SECTIONS.items() if not any(rx.search(h) for h in heads)]
    return has_table, missing, heads


@pytest.mark.parametrize("n", ["1", "2", "3"])
def test_writeup(n):
    has_table, missing, _ = _writeup(n)
    assert has_table, (f"races/0{n}.md needs an interleaving table: a Markdown table with a row per time step and a "
                       f"column per thread or task (see course/races/TEMPLATE.md). No table was found.")
    assert not missing, f"races/0{n}.md needs a heading for each of: {', '.join(missing)}."


def test_writeup_4():
    has_table, missing, heads = _writeup("4")
    argued = any(NO_RACE.search(h) for h in heads)
    if run_once("4", False, TIMEOUT_S).kind != NOT_SETUP or not argued:
        assert has_table and not missing, (
            "races/04.md should either describe the race you found (an interleaving table, and headings for "
            "reproduction, the fix and why it is sufficient), or argue that none remains under a heading such as "
            "'## Why no race remains'. If you have a program for race 4, the full write-up is needed. "
            f"Missing: {', '.join(missing + ([] if has_table else ['an interleaving table'])) or 'nothing'}.")


def test_reproduction_script():
    found = sorted(p.name for p in (REPO / "races").glob("repro*")) if (REPO / "races").is_dir() else []
    assert found, ("races/ should contain your reproduction harness: a script named repro-something (e.g. "
                   "races/repro.sh) that runs a race many times and counts how often the bug shows.")
