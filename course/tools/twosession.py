"""twosession: step through two Postgres sessions by hand (FND-09). Run it with make:

    python run.py twosession anomalies/1-naive.sql                    pause before each step (press Enter)
    python run.py twosession anomalies/1-naive.sql --no-pause    run straight through, as the checks do

It creates a throwaway database, applies your schema with `./run.sh migrate`, runs the script's setup,
then its steps for sessions A and B in order, and finally its check query. A step that has to wait for
a lock is reported as blocked, and the next step runs. The database is dropped at the end.

Script format: see course/briefs/FND-09.md, 'The anomaly scripts', or course/checks/harness/twosession.py.
Postgres: the one in your codespace, or see README.md, 'Setup'; or set CHECKS_PG_URL.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))

from harness import pg, twosession  # noqa: E402
from harness.proc import NotSetUp  # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser(prog="twosession", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("file", help="the script, e.g. anomalies/1-naive.sql")
    p.add_argument("--no-pause", action="store_true", help="don't wait for Enter before each step")
    p.add_argument("--no-migrate", action="store_true", help="start from an empty database instead of your schema")
    a = p.parse_args()
    path = Path(a.file)
    if not path.exists():
        print(f"twosession: {path} doesn't exist.")
        return 2
    try:
        script = twosession.parse(path)
        with pg.fresh_database("twosession") as url:
            if not a.no_migrate:
                with tempfile.TemporaryDirectory() as d:
                    pg.migrate(url, Path(d) / "migrate.log")
            pause = None if a.no_pause else (lambda: input("   [Enter to run this step] "))
            out = twosession.run(script, url, say=print, pause=pause)
    except (pg.PgUnreachable, NotSetUp, AssertionError, twosession.ScriptError) as e:
        print(f"twosession: {e}")
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\ntwosession: stopped.")
        return 130
    print()
    if out.before:
        print("Note: the check already failed right after setup, before either session ran.")
    if out.hung:
        print(f"Stuck: {out.hung}")
        return 1
    print(f"Blocked steps: {', '.join(out.blocked) or 'none'}. Errors in steps: {len(out.errors)}.")
    print("Result: the invariant was violated." if out.violations else "Result: the invariant held.")
    return 0  # a violated invariant is what a naive script is for, so it isn't an error here


if __name__ == "__main__":
    sys.exit(main())
