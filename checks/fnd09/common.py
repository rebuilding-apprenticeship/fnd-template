"""Helpers shared by the FND-09 checks and their fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest

from harness import pg
from harness.proc import NotSetUp


def migrated(url: str, log: Path) -> str:
    """Run `./run.sh migrate` on url; turn 'not set up' and migration failures into plain check failures."""
    try:
        pg.migrate(url, log)
    except (NotSetUp, AssertionError) as e:
        pytest.fail(str(e), pytrace=False)
    return url
