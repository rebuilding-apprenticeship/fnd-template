"""FND-09 fixtures: a throwaway Postgres database per test, migrated with `./run.sh migrate`."""

from __future__ import annotations

import pytest

from harness import pg
from harness.ledger import LedgerClient

from .common import migrated
from harness.proc import NotSetUp


@pytest.fixture(scope="session")
def postgres() -> str:
    """Fail every FND-09 check with one clear message if Postgres isn't there."""
    problem = None
    try:
        with pg.connect():
            pass
    except pg.PgUnreachable as e:
        problem = str(e)
    if problem:
        pytest.fail(problem, pytrace=False)
    return pg.ADMIN_URL


@pytest.fixture
def empty_db(postgres):
    with pg.fresh_database("fnd09") as url:
        yield url


@pytest.fixture
def db(empty_db, tmp_path):
    """A fresh database with the junior's schema applied."""
    return migrated(empty_db, tmp_path / "migrate.log")


@pytest.fixture
def clients(db, tmp_path):
    """clients(n) starts n ledger-drivers on the test's database. They're closed at the end."""
    started: list[LedgerClient] = []

    def make(n: int = 1) -> list[LedgerClient]:
        new = [LedgerClient(db, tmp_path / f"driver-{len(started) + i}.log") for i in range(n)]
        started.extend(new)
        return new

    yield make
    for c in started:
        c.close()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    """Show 'not set up yet' and driver protocol problems as plain messages, without a stack trace."""
    from harness.ledger import DriverError

    try:
        return (yield)
    except (NotSetUp, DriverError) as e:
        pytest.fail(str(e), pytrace=False)
