"""Run the `ledger` CLI (FND-11) through run.sh, and read the exit codes it declares in RETRIES.md."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass

from harness.proc import REPO, RUN_SH, NotSetUp

EXIT_RE = re.compile(r"^```ledger-exit-codes[ \t]*\n(.*?)^```", re.M | re.S)
REQUIRED_EXITS = ("ok", "usage", "refused", "unavailable")
WHERE_EXITS = "Your exit codes are declared in the ```ledger-exit-codes block of RETRIES.md (see course/briefs/FND-11.md, 'Exit codes')."
CLI_TIMEOUT_S = 60


@dataclass
class CliResult:
    args: list[str]
    code: int
    stdout: str
    stderr: str
    elapsed: float

    @property
    def command(self) -> str:
        return "./run.sh ledger " + " ".join(a if re.fullmatch(r"[\w.:/=@-]+", a) else repr(a) for a in self.args)

    def show(self) -> str:
        out = self.stdout.strip()[:400] or "(nothing)"
        err = self.stderr.strip()[-400:] or "(nothing)"
        return f"$ {self.command}\nexit code {self.code} after {self.elapsed:.1f} s\nstdout: {out}\nstderr: {err}"

    def json(self) -> object:
        try:
            return json.loads(self.stdout)
        except ValueError:
            return None


def run_ledger(args: list[str], url: str, timeout: float = CLI_TIMEOUT_S) -> CliResult:
    t0 = time.monotonic()
    try:
        res = subprocess.run(["sh", str(RUN_SH), "ledger", *args], cwd=REPO, env={**os.environ, "LEDGER_URL": url},
                             capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise AssertionError(f"`./run.sh ledger {' '.join(args)}` was still running after {timeout:.0f} s. "
                             "A CLI should give up within its retry budget (course/briefs/FND-11.md asks for 30 s at most).") from None
    r = CliResult(args, res.returncode, res.stdout, res.stderr, time.monotonic() - t0)
    if r.code == 2 and "isn't set up yet" in r.stderr:
        raise NotSetUp("`./run.sh ledger` isn't set up yet.\nEdit run.sh so that `ledger` starts your CLI "
                       f"(see the comments in run.sh and course/briefs/FND-11.md).\n\nrun.sh said:\n{r.stderr.strip()[-300:]}")
    return r


def load_exit_codes() -> dict[str, int]:
    path = REPO / "RETRIES.md"
    if not path.exists():
        raise AssertionError("RETRIES.md doesn't exist yet. FND-11 asks you to write it at the top of the repo, "
                             "with your retry decisions and a ```ledger-exit-codes block.")
    m = EXIT_RE.search(path.read_text(encoding="utf-8"))
    if not m:
        raise AssertionError("RETRIES.md has no ```ledger-exit-codes block, so the checks don't know your exit codes.\n" + WHERE_EXITS)
    codes: dict[str, int] = {}
    for n, line in enumerate(m.group(1).splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        k, sep, v = (s.strip() for s in line.partition("="))
        if not sep or not v.isdigit():
            raise AssertionError(f"Line {n} of the ledger-exit-codes block isn't `name = number`: {line!r}\n{WHERE_EXITS}")
        codes[k] = int(v)
    missing = [k for k in REQUIRED_EXITS if k not in codes]
    if missing:
        raise AssertionError(f"The ledger-exit-codes block doesn't declare: {', '.join(missing)}.\n{WHERE_EXITS}")
    if codes["ok"] != 0:
        raise AssertionError(f"`ok = {codes['ok']}` in the ledger-exit-codes block: success must be exit code 0.\n{WHERE_EXITS}")
    seen: dict[int, str] = {}
    for k, v in codes.items():
        if v > 125:
            raise AssertionError(f"`{k} = {v}`: exit codes above 125 mean something else to the shell. Use 1 to 125.\n{WHERE_EXITS}")
        if v in seen:
            raise AssertionError(f"`{seen[v]}` and `{k}` are both exit code {v}. Each needs its own number, or a "
                                 f"script can't tell them apart.\n{WHERE_EXITS}")
        seen[v] = k
    return codes


__all__ = ["CliResult", "REQUIRED_EXITS", "load_exit_codes", "run_ledger"]
