"""Run `./run.sh race <n> [--fixed]` (FND-06) many times and classify each run.

Exit 0: behaved correctly. Exit 1 plus a line on stdout: the bug showed. Exit 2: not set up.
A run that hangs past the time limit is killed and counted as a hang.
"""

from __future__ import annotations

import os
import signal
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from harness.proc import NOT_SET_UP, REPO, RUN_SH

OK, BUG, HANG, NOT_SETUP, CRASH = "ok", "bug", "hang", "not set up", "crash"


@dataclass
class Outcome:
    kind: str
    code: int | None
    stdout: str
    stderr: str


@dataclass
class Tally:
    race: str
    fixed: bool
    outcomes: list[Outcome] = field(default_factory=list)

    @property
    def counts(self) -> Counter:
        return Counter(o.kind for o in self.outcomes)

    def first(self, kind: str) -> Outcome | None:
        return next((o for o in self.outcomes if o.kind == kind), None)

    def summary(self) -> str:
        c = self.counts
        return ", ".join(f"{c[k]} {k}" for k in (OK, BUG, HANG, CRASH, NOT_SETUP) if c[k])


def run_once(race: str, fixed: bool, timeout: float) -> Outcome:
    args = ["sh", str(RUN_SH), "race", race] + (["--fixed"] if fixed else [])
    proc = subprocess.Popen(args, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, err = proc.communicate()
        return Outcome(HANG, None, out.decode(errors="replace"), err.decode(errors="replace"))
    stdout, stderr = out.decode(errors="replace"), err.decode(errors="replace")
    code = proc.returncode
    if code == 0:
        kind = OK
    elif code == 1 and stdout.strip():
        kind = BUG
    elif code == NOT_SET_UP:
        kind = NOT_SETUP
    else:
        kind = CRASH
    return Outcome(kind, code, stdout, stderr)


def run_many(race: str, fixed: bool, times: int, timeout: float, parallel: int = 6) -> Tally:
    tally = Tally(race, fixed)
    with ThreadPoolExecutor(parallel) as ex:
        tally.outcomes = list(ex.map(lambda _: run_once(race, fixed, timeout), range(times)))
    return tally
