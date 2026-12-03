"""FND-02 · Testing the store by hand.

What these checks verify, from outside, in any language:
  1. `./run.sh test` runs your test suite and it passes against your own server.
  2. The suite finishes in under 30 seconds.
  3. It passes 5 runs in a row (a flaky test is a bug in the test).
  4. Files under tests/ or test/ carry at least 8 `catches:` comments.
  5. TESTPLAN.md has sections for what you tested, what you deliberately didn't, and the three bugs
     you think are most likely still hiding.

What they cannot judge (your reviewer will): whether each `catches:` comment is honest, whether the
tests are at the right level, whether the "not tested" reasoning is sound. The mutation run is by
hand: after you submit, the website shows you a list of mutants to apply to your own kvd.
"""

from __future__ import annotations

import re
import subprocess
import time

import pytest

from harness.proc import NOT_SET_UP, REPO, RUN_SH

TIME_LIMIT = 30.0
REPEATS = 5
MIN_CATCHES = 8
CATCHES_RE = re.compile(r"(#|//|/\*|\*|--|;)\s*catches:", re.IGNORECASE)
SKIP_DIRS = {"node_modules", ".venv", "venv", "__pycache__", ".git", ".pytest_cache"}


def run_suite() -> tuple[int, float, str]:
    start = time.monotonic()
    try:
        p = subprocess.run(["sh", str(RUN_SH), "test"], cwd=REPO, capture_output=True, timeout=TIME_LIMIT * 3)
    except subprocess.TimeoutExpired:
        return (-1, time.monotonic() - start, f"(stopped after {TIME_LIMIT * 3:.0f} s)")
    out = (p.stdout + p.stderr).decode(errors="replace").strip().splitlines()
    return (p.returncode, time.monotonic() - start, "\n".join(out[-30:]) or "(no output)")


@pytest.fixture(scope="module")
def first_run():
    code, seconds, out = run_suite()
    if code == NOT_SET_UP and "isn't set up yet" in out:
        pytest.fail(
            "`./run.sh test` isn't set up yet.\nEdit the `test)` case in run.sh so it runs your test suite "
            f"(see the comments there).\n\nrun.sh said:\n{out}",
            pytrace=False,
        )
    return code, seconds, out


def test_suite_passes(first_run):
    code, seconds, out = first_run
    assert code == 0, (
        f"`./run.sh test` should exit 0 when your suite passes. It exited {code} after {seconds:.1f} s.\n"
        f"Your suite runs against your own server, so a failure here is either a bug in kvd or in a test.\n\n"
        f"Last lines of its output:\n{out}"
    )


def test_suite_runs_in_under_30_seconds(first_run):
    code, seconds, out = first_run
    assert seconds < TIME_LIMIT, (
        f"Your suite should finish in under {TIME_LIMIT:.0f} s; it took {seconds:.1f} s.\n"
        "Look for fixed sleeps, a server started per test when one per file would do, or timeouts that wait in full."
    )


def test_suite_is_not_flaky(first_run):
    if first_run[0] != 0:
        pytest.skip("the suite doesn't pass once yet, so repeating it tells you nothing")
    for i in range(2, REPEATS + 1):
        code, seconds, out = run_suite()
        assert code == 0, (
            f"Your suite passed on run 1 but failed on run {i} of {REPEATS}. Nothing changed between runs, "
            "so a test depends on timing, ordering, a fixed port or leftover state.\n\n"
            f"Last lines of run {i}:\n{out}"
        )


def test_tests_say_what_bug_they_catch():
    dirs = [d for d in (REPO / "tests", REPO / "test") if d.is_dir()]
    assert dirs, "There is no tests/ or test/ directory at the top of the repo. Put your test suite there."
    counts: dict[str, int] = {}
    for d in dirs:
        for f in d.rglob("*"):
            if f.is_file() and not SKIP_DIRS & set(f.relative_to(REPO).parts):
                try:
                    n = len(CATCHES_RE.findall(f.read_text(encoding="utf-8")))
                except (UnicodeDecodeError, OSError):
                    continue
                if n:
                    counts[str(f.relative_to(REPO))] = n
    total = sum(counts.values())
    found = ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "none"
    assert total >= MIN_CATCHES, (
        f"Every test needs a one-line comment naming the bug it would catch, like\n"
        f"  # catches: DEL of a missing key returning an error instead of 0\n"
        f"Expected at least {MIN_CATCHES} `catches:` comments under {' and '.join(d.name + '/' for d in dirs)}; found {total} ({found})."
    )


HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
NOT_TESTED_RE = re.compile(r"\bnot\b.*\btest|untested|didn.?t\s+test|won.?t\s+test|out of scope", re.IGNORECASE)
LIST_ITEM_RE = re.compile(r"^\s*([-*+]|\d+[.)])\s+\S")


def sections(text: str) -> list[tuple[str, list[str]]]:
    out: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        m = HEADING_RE.match(line)
        if m:
            out.append((m.group(1), []))
        elif out:
            out[-1][1].append(line)
    return out


def test_testplan_has_the_three_sections():
    path = REPO / "TESTPLAN.md"
    assert path.exists(), "TESTPLAN.md doesn't exist yet. FND-02 asks for it at the top of the repo."
    secs = sections(path.read_text(encoding="utf-8"))
    has_body = lambda body: any(l.strip() for l in body)
    not_tested = [s for s in secs if NOT_TESTED_RE.search(s[0])]
    bugs = [s for s in secs if re.search(r"bug", s[0], re.IGNORECASE)]
    tested = [s for s in secs if re.search(r"test", s[0], re.IGNORECASE) and s not in not_tested and s not in bugs]
    problems = []
    if not any(has_body(b) for _, b in tested):
        problems.append("a section on what you tested (a heading with 'tested' in it, e.g. `## What I tested`)")
    if not any(has_body(b) for _, b in not_tested):
        problems.append("a section on what you deliberately did not test, and why (e.g. `## What I did not test`)")
    if not any(has_body(b) for _, b in bugs):
        problems.append("a section on the bugs most likely still hiding (e.g. `## Three bugs I think are still hiding`)")
    shown = ", ".join(f"'{h}'" for h, _ in secs) or "none"
    assert not problems, "TESTPLAN.md is missing:\n  - " + "\n  - ".join(problems) + f"\n(headings found: {shown}; each section needs some text under it)"
    items = max(sum(1 for l in b if LIST_ITEM_RE.match(l)) for _, b in bugs)
    assert items >= 3, (
        f"The bugs section of TESTPLAN.md should name three likely bugs as a list; the longest list under a bugs heading has {items} items."
    )
