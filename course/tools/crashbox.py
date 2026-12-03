"""crashbox: crash-test your kvd from outside. Run it with make:

    python run.py crashbox --kill --runs 200 --sync always
    python run.py crashbox --powerloss --cuts 50 --sync batch         (Linux only: needs strace)
    python run.py crashbox --at compact-renamed --compact-threshold-bytes 65536

It starts kvd through ./run.sh, drives concurrent SETs through the set/get templates in your
PROTOCOL.md, crashes kvd, restarts it on the same --data-dir and checks every acknowledged write.
See course/checks/harness/crashbox.py and course/checks/harness/powerloss.py for exactly what each mode does.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))

from harness import crashbox  # noqa: E402
from harness.proc import REPO, NotSetUp  # noqa: E402
from harness.transcript import ExampleFailed, load_templates  # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser(prog="crashbox", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--kill", action="store_true", help="SIGKILL at a random moment during concurrent writes")
    mode.add_argument("--powerloss", action="store_true", help="simulate power cuts at random instants (Linux, strace)")
    mode.add_argument("--at", metavar="PROBE", help="kill at a named probe point (CRASHBOX_PROBE=PROBE)")
    p.add_argument("--runs", type=int, default=20, help="kill runs (default 20)")
    p.add_argument("--cuts", type=int, default=20, help="power cuts to simulate (default 20)")
    p.add_argument("--sync", default="always", choices=["none", "batch", "always"])
    p.add_argument("--compact-threshold-bytes", type=int, help="passed to kvd")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--keep", action="store_true", help="keep the work directory (data dirs, kvd logs)")
    a = p.parse_args()
    extra = ["--compact-threshold-bytes", str(a.compact_threshold_bytes)] if a.compact_threshold_bytes else []
    try:
        templates = load_templates(REPO / "PROTOCOL.md")
    except (ExampleFailed, FileNotFoundError) as e:
        print(f"crashbox: can't use PROTOCOL.md's templates:\n{e}")
        return 2
    work = Path(tempfile.mkdtemp(prefix="crashbox-"))
    try:
        if a.kill:
            r = crashbox.kill_runs(work, templates, a.sync, a.runs, seed=a.seed, extra=extra, stop_on_problem=False)
        elif a.powerloss:
            r = crashbox.powerloss_runs(work, templates, a.sync, a.cuts, seed=a.seed, extra=extra)
            if isinstance(r, str):
                print(f"crashbox --powerloss: {r}\nSkipped here. CI (Linux) runs it on every push.")
                return 0
        else:
            outcome, issues = crashbox.probe_run(work, templates, a.at, a.sync, extra, seed=a.seed)
            if outcome != "fired":
                print({"startup": f"probe {a.at} fired during startup, before kvd accepted connections.",
                       "not-reached": f"probe {a.at} never fired in 15 s of writes.",
                       "died": f"kvd exited without printing `PROBE {a.at}`:\n" + (issues[0] if issues else "")}[outcome])
                return 0 if outcome == "startup" else 1
            r = crashbox.Report(runs=1, problems=issues)
    except NotSetUp as e:
        print(e)
        return 2
    finally:
        if a.keep:
            print(f"work directory kept: {work}")
    print(f"crashbox: {r.runs} runs, {r.acks} writes acknowledged, {len(r.problems)} problems")
    for line in r.problems[:20]:
        print("  " + line)
    return 1 if r.problems else 0


if __name__ == "__main__":
    sys.exit(main())
