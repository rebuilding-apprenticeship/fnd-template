"""Postgres for the checks (FND-09 on): an admin connection, throwaway databases, `./run.sh migrate`.

The checks connect to an admin URL (env CHECKS_PG_URL), create a fresh database for each test, hand it
to the junior's programs as DATABASE_URL, and drop it afterwards. A codespace runs a Postgres 16 that matches the default URL;
README.md's "Setup" says how to install one locally.
"""

from __future__ import annotations

import os
import secrets
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit, urlunsplit

from harness.proc import NOT_SET_UP, REPO, RUN_SH, NotSetUp

DEFAULT_URL = "postgresql://postgres:postgres@localhost:5432/postgres"
ADMIN_URL = os.environ.get("CHECKS_PG_URL", DEFAULT_URL)
MIGRATE_TIMEOUT_S = 60


class PgUnreachable(Exception):
    """The checks couldn't connect to Postgres at all. Nothing to do with the junior's code."""


def _redact(url: str) -> str:
    parts = urlsplit(url)
    if parts.password:
        netloc = parts.netloc.replace(f":{parts.password}@", ":***@")
        return urlunsplit(parts._replace(netloc=netloc))
    return url


def with_database(url: str, name: str) -> str:
    """The same server and credentials, another database."""
    parts = urlsplit(url)
    if parts.scheme not in ("postgres", "postgresql"):
        raise PgUnreachable(f"CHECKS_PG_URL must be a postgresql:// URL, got {_redact(url)!r}.")
    return urlunsplit(parts._replace(path="/" + name))


def connect(url: str | None = None, **kw):
    """A psycopg connection (autocommit unless told otherwise). Raises PgUnreachable for the admin URL."""
    import psycopg

    kw.setdefault("autocommit", True)
    kw.setdefault("connect_timeout", 5)
    try:
        return psycopg.connect(url or ADMIN_URL, **kw)
    except psycopg.OperationalError as e:
        if url and url != ADMIN_URL:
            raise
        raise PgUnreachable(
            f"Postgres isn't reachable at {_redact(ADMIN_URL)}, so the checks can't run.\n"
            "In a codespace, start it with `sudo service postgresql start`. On your own machine, see README.md, "
            "'Setup', and run `python run.py doctor`.\nUsing your own Postgres instead? Point the checks at a superuser (or a role "
            "that can CREATE DATABASE): export CHECKS_PG_URL=postgresql://user:password@host:5432/postgres\n\n"
            f"The driver said: {str(e).strip().splitlines()[0]}"
        ) from None


@contextmanager
def fresh_database(tag: str = "chk") -> Iterator[str]:
    """Create an empty database, yield its URL, drop it afterwards (even if a test left connections open)."""
    name = f"{tag}_{secrets.token_hex(4)}"
    with connect() as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield with_database(ADMIN_URL, name)
    finally:
        try:
            with connect() as admin:
                admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        except Exception:  # a leftover throwaway database is untidy, not a check failure
            pass


def program_env(db_url: str) -> dict[str, str]:
    return {**os.environ, "DATABASE_URL": db_url}


def migrate(db_url: str, log_path: Path | None = None) -> subprocess.CompletedProcess:
    """Run `./run.sh migrate` against db_url. Raises NotSetUp (exit 2) or AssertionError (any other failure)."""
    try:
        res = subprocess.run(["sh", str(RUN_SH), "migrate"], cwd=REPO, env=program_env(db_url),
                             capture_output=True, text=True, timeout=MIGRATE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise AssertionError(f"`./run.sh migrate` was still running after {MIGRATE_TIMEOUT_S} s on an empty database. "
                             "Is it waiting for input, or for a lock another connection holds?") from None
    if log_path:
        log_path.write_text(f"$ DATABASE_URL=… ./run.sh migrate\n{res.stdout}\n{res.stderr}")
    out = (res.stdout + res.stderr).strip()
    tail = "\n".join(out.splitlines()[-15:]) or "(no output)"
    if res.returncode == NOT_SET_UP:
        raise NotSetUp("`./run.sh migrate` isn't set up yet.\nEdit run.sh so that `migrate` applies your schema.sql to "
                       "the database in $DATABASE_URL (see course/briefs/FND-09.md, 'The run.sh contract').\n\n"
                       f"run.sh said:\n{tail}")
    if res.returncode != 0:
        raise AssertionError(f"`./run.sh migrate` exited with code {res.returncode} on a fresh, empty database; expected 0.\n"
                             f"Run it yourself against an empty database to see why.\n\nLast lines of its output:\n{tail}")
    return res
