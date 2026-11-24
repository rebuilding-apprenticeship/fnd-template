"""Count a process's threads and open file descriptors from outside, for leak checks.

Linux: /proc. macOS: `ps -M` and `lsof`. Anything else, or a tool that's missing, gives None, and the
check that wanted the number skips that part with a note instead of guessing.
"""

from __future__ import annotations

import os
import subprocess
import sys


def threads(pid: int) -> int | None:
    try:
        return len(os.listdir(f"/proc/{pid}/task"))
    except OSError:
        pass
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["ps", "-M", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.TimeoutExpired):
            return None
        rows = out.strip().splitlines()[1:]
        return len(rows) or None
    return None


def fds(pid: int) -> int | None:
    try:
        return len(os.listdir(f"/proc/{pid}/fd"))
    except OSError:
        pass
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["lsof", "-n", "-P", "-p", str(pid)], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            return None
        rows = [l for l in out.strip().splitlines()[1:] if l.split()[3:4] and l.split()[3][:1].isdigit()]
        return len(rows) or None
    return None
