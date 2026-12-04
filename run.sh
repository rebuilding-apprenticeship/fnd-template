#!/usr/bin/env sh
# How the checks start your programs. As you reach each program, replace the `not_set_up` line in its case
# with one `exec` line (the comments show the Python and TypeScript ones).
#
# The checks call `./run.sh <program> [args…]`. Use `exec` so signals reach your program directly.
# Any language works if this file can start it. Python and TypeScript examples are in the comments.
set -eu

program="${1:-}"
[ $# -gt 0 ] && shift

not_set_up() {
  echo "run.sh: '$program' isn't set up yet. In run.sh's '$program' case, replace not_set_up with the exec line for your language." >&2
  exit 2
}

case "$program" in
  kvd)
    # FND-01 to FND-04: ./run.sh kvd --port <n> --data-dir <dir> [--sync none|batch|always] [--compact-threshold-bytes <n>]
    #   Python:     exec python3 src/kvd.py "$@"
    #   TypeScript: exec node --experimental-strip-types src/kvd.ts "$@"
    not_set_up
    ;;
  test)
    # FND-02: ./run.sh test runs your own test suite. Exit code 0 means it passed.
    #   Python:     exec python3 -m pytest -q tests
    #   TypeScript: exec node --experimental-strip-types --test tests/
    not_set_up
    ;;
  pool-driver)
    # FND-05: ./run.sh pool-driver --workers <n> --queue <q>   (protocol in course/briefs/FND-05.md)
    #   Python:     exec python3 src/pool_driver.py "$@"
    #   TypeScript: exec node --experimental-strip-types src/pool_driver.ts "$@"
    not_set_up
    ;;
  race)
    # FND-06: ./run.sh race <1-4> [--fixed]                    (contract in course/briefs/FND-06.md)
    #   Exit 0 = behaved, 1 = the bug showed (say how in one line on stdout), 2 = no program for that race.
    #   Python:     exec python3 src/races/race.py "$@"
    #   TypeScript: exec node --experimental-strip-types src/races/race.ts "$@"
    not_set_up
    ;;
  http)
    # FND-07, FND-08: ./run.sh http --port <n> --data-dir <dir> [--workers <n> --queue <q>]
    #   HTTP/1.1 on 127.0.0.1:<n>, parsed by hand (contract in course/briefs/FND-07.md and course/briefs/FND-08.md).
    #   FND-08's checks always pass --workers and --queue; FND-07's never do, so give them defaults.
    #   Python:     exec python3 src/httpd.py "$@"
    #   TypeScript: exec node --experimental-strip-types src/httpd.ts "$@"
    not_set_up
    ;;
  migrate)
    # FND-09: ./run.sh migrate applies your schema to the empty database in $DATABASE_URL. Exit 0 when done.
    #   Any tool works, e.g. psql, if you have it:  exec psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -q -f schema.sql
    #   Python:     exec python3 src/migrate.py
    #   TypeScript: exec node --experimental-strip-types src/migrate.ts
    not_set_up
    ;;
  ledger-driver)
    # FND-09: ./run.sh ledger-driver talks to $DATABASE_URL; JSON lines in and out (protocol in course/briefs/FND-09.md)
    #   Python:     exec python3 src/ledger_driver.py
    #   TypeScript: exec node --experimental-strip-types src/ledger_driver.ts
    not_set_up
    ;;
  ledgerlite)
    # FND-10 to FND-12: ./run.sh ledgerlite --port <n> --data-dir <dir> [--cache-capacity <n>] [--no-cache] [--workers <n> --queue <q>]
    #   With DATABASE_URL set. Your FND-07/08 HTTP server in front of your FND-09 ledger (course/briefs/LEDGERLITE-API.md).
    #   Python:     exec python3 src/ledgerlite.py "$@"
    #   TypeScript: exec node --experimental-strip-types src/ledgerlite.ts "$@"
    not_set_up
    ;;
  ledger)
    # FND-11: ./run.sh ledger transfer|balance|history … [--json], with LEDGER_URL=http://127.0.0.1:<port>
    #   Python:     exec python3 src/ledger_cli.py "$@"
    #   TypeScript: exec node --experimental-strip-types src/ledger_cli.ts "$@"
    not_set_up
    ;;
  test-all)
    # FND-12: ./run.sh test-all runs all three levels of your tests (unit, integration, fault). Under 5 minutes.
    #   Python:     exec python3 -m pytest -q tests
    #   TypeScript: exec node --experimental-strip-types --test tests/
    not_set_up
    ;;
  *)
    echo "run.sh: unknown program '$program'. Known: kvd, test, pool-driver, race, http, migrate, ledger-driver, ledgerlite, ledger, test-all" >&2
    exit 2
    ;;
esac
