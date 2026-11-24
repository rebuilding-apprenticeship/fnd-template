"""Shared fixtures. Every check starts the junior's program through ./run.sh."""

from __future__ import annotations

from pathlib import Path

import pytest

from harness.proc import REPO, NotSetUp, free_port, start_server


@pytest.fixture
def kvd(tmp_path: Path):
    """A fresh kvd on a free port with an empty data directory. Yields (port, program)."""
    port = free_port()
    data = tmp_path / "data"
    data.mkdir()
    try:
        prog = start_server("kvd", ["--port", str(port), "--data-dir", str(data)], port, tmp_path / "kvd.log")
    except NotSetUp as e:
        pytest.fail(str(e), pytrace=False)
    yield port, prog
    prog.stop()


@pytest.fixture
def protocol_md() -> Path:
    path = REPO / "PROTOCOL.md"
    if not path.exists():
        pytest.fail("PROTOCOL.md doesn't exist yet. FND-01 asks you to write it at the top of the repo.", pytrace=False)
    return path


@pytest.fixture
def templates(protocol_md):
    """The junior's set / get / get-missing template examples (FND-03 on)."""
    from harness.transcript import ExampleFailed, load_templates

    try:
        return load_templates(protocol_md)
    except ExampleFailed as e:
        pytest.fail(str(e), pytrace=False)
