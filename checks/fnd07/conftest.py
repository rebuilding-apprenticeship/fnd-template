"""Fixtures for FND-07: a fresh HTTP server per test, and the status codes declared in HTTP.md."""

from __future__ import annotations

import pytest

from harness.http import NotSetUp, load_limits, start_http


@pytest.fixture
def server(tmp_path):
    """A fresh `./run.sh http` on a free port with an empty data directory. Yields (port, program)."""
    try:
        port, prog = start_http(tmp_path)
    except NotSetUp as e:
        msg = str(e)
    else:
        yield port, prog
        prog.stop()
        return
    pytest.fail(msg, pytrace=False)


@pytest.fixture
def limits():
    try:
        return load_limits()
    except AssertionError as e:
        msg = str(e)
    pytest.fail(msg, pytrace=False)
