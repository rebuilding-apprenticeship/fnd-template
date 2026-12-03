"""FND-10 traffic replay: measure your balance cache. Run it with make:

    python run.py replay                         start your server twice on a throwaway database, with the cache and
                                        with --no-cache, replay the same traffic against each, and print the
                                        ```cache-results block for CACHE.md
    python run.py replay --port 8080      replay against a server you started yourself (migrated, DATABASE_URL
                                        set); prints hit rate and latency for that one run
    ARGS="--ops 20000 --concurrency 32" more traffic, more clients

The traffic: see course/checks/harness/replay.py. It opens accounts r-000 … r-499 and r-bank, funds them, then
replays a fixed, seeded trace: Zipfian balance reads with 2% transfers mixed in. Same seed, same requests.
Postgres: the one in your codespace, or see README.md, 'Setup'; or set CHECKS_PG_URL.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))

from harness import pg, replay  # noqa: E402
from harness.ledgerlite import ApiProblem, start_ledgerlite, wait_healthy  # noqa: E402
from harness.proc import NotSetUp  # noqa: E402


def one(port: int, ops: int, concurrency: int, label: str) -> replay.Result:
    print(f"{label}: setting up {replay.ACCOUNTS} accounts …", file=sys.stderr, flush=True)
    replay.setup(port)
    print(f"{label}: replaying {ops} requests on {concurrency} connections …", file=sys.stderr, flush=True)
    r = replay.run(port, ops, concurrency)
    print(f"{label}: {r.reads} reads, {r.writes} transfers, {r.errors} errors in {r.seconds:.1f} s", file=sys.stderr)
    if r.errors:
        print(f"{label}: first error: {r.first_error}", file=sys.stderr)
    return r


def main() -> int:
    p = argparse.ArgumentParser(prog="replay", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", type=int, help="replay against your running server instead of starting it")
    p.add_argument("--ops", type=int, default=3000)
    p.add_argument("--concurrency", type=int, default=16)
    a = p.parse_args()
    try:
        if a.port:
            r = one(a.port, a.ops, a.concurrency, "replay")
            print("\n".join(r.lines()))
            return 0
        results = {}
        with tempfile.TemporaryDirectory() as tmp:
            for label, extra in (("cache", []), ("no-cache", ["--no-cache"])):
                with pg.fresh_database("replay") as url:
                    pg.migrate(url)
                    port, prog = start_ledgerlite(Path(tmp), url, extra, name=f"replay-{label}")
                    try:
                        wait_healthy(port, prog)
                        results[label] = one(port, a.ops, a.concurrency, label)
                    finally:
                        prog.stop()
        c, n = results["cache"], results["no-cache"]
        print("\nPaste this into CACHE.md:\n")
        print("```cache-results")
        print(f"hit-rate = {c.hit_rate if c.hit_rate is not None else 0:.2f}")
        print(f"p50-ms = {c.p50_ms:.1f}")
        print(f"p99-ms = {c.p99_ms:.1f}")
        print(f"no-cache-p50-ms = {n.p50_ms:.1f}")
        print(f"no-cache-p99-ms = {n.p99_ms:.1f}")
        print("```")
        return 0
    except (NotSetUp, pg.PgUnreachable, ApiProblem, AssertionError) as e:
        print(f"replay: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
