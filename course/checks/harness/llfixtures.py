"""pytest fixtures shared by the FND-10 to FND-12 checks. Each of those conftest.py files imports them.

  postgres     fails every check with one clear message if Postgres isn't reachable
  db           a fresh, empty database with `./run.sh migrate` applied; dropped afterwards
  ledgerlite   ledgerlite(extra=[...]) starts `./run.sh ledgerlite` on db; stopped at the end of the test
"""

from __future__ import annotations

import resource
import sys

import pytest

from harness import pg
from harness.ledgerlite import ApiProblem, start_ledgerlite, wait_healthy
from harness.proc import NotSetUp


def raise_fd_limit(want: int = 4096) -> None:
    """The stampede check holds 500 connections open; macOS starts processes with 256 file descriptors.
    The server is started from here, so it inherits the raised limit too."""
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        target = want if hard == resource.RLIM_INFINITY else min(want, hard)
        if soft < target:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (ValueError, OSError):  # pragma: no cover - the check that needs it says so
        print("could not raise the open-file limit", file=sys.stderr)


@pytest.fixture(scope="session")
def postgres() -> str:
    problem = None
    try:
        with pg.connect():
            pass
    except pg.PgUnreachable as e:
        problem = str(e)
    if problem:
        pytest.fail(problem, pytrace=False)
    return pg.ADMIN_URL


def migrated_database(tag: str, tmp_path):
    """A context manager: a fresh database with the junior's migration applied."""
    from contextlib import contextmanager

    @contextmanager
    def cm():
        with pg.fresh_database(tag) as url:
            problem = None
            try:
                pg.migrate(url, tmp_path / f"migrate-{tag}.log")
            except (NotSetUp, AssertionError) as e:
                problem = str(e)
            if problem:  # outside the except block, so the message isn't followed by "during handling of …"
                pytest.fail(problem, pytrace=False)
            yield url

    return cm()


@pytest.fixture
def db(postgres, tmp_path, request):
    tag = request.node.module.__name__.split(".")[0].replace("test_", "")
    with migrated_database(tag, tmp_path) as url:
        yield url


@pytest.fixture
def ledgerlite(db, tmp_path):
    """ledgerlite(extra, name=..., db_url=...) -> (port, program). Waits for GET /healthz to answer 200."""
    started = []

    def make(extra: list[str] | None = None, name: str = "ledgerlite", db_url: str | None = None, data_dir=None, port=None):
        problem = None
        try:
            p, prog = start_ledgerlite(tmp_path, db_url or db, extra, name=name, data_dir=data_dir, port=port)
        except (NotSetUp, AssertionError) as e:
            problem = str(e)
        if problem:
            pytest.fail(problem, pytrace=False)
        started.append(prog)
        try:
            wait_healthy(p, prog)
        except AssertionError as e:
            problem = f"{e}\n\nLast lines of your server's output:\n{prog.log_tail(12)}"
        if problem:
            pytest.fail(problem, pytrace=False)
        return p, prog

    yield make
    for prog in started:
        prog.stop()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    """'Not set up yet' and API contract problems are plain messages, without a stack trace."""
    problem = None
    try:
        return (yield)
    except (NotSetUp, ApiProblem) as e:
        problem = str(e)
    pytest.fail(problem, pytrace=False)
