"""Start the junior's programs through ./run.sh and manage their lifetime.

Checks never import the junior's code. They start it the way the junior said to in run.sh,
talk to it over sockets, pipes and files, and stop it with signals.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]  # course/checks/harness/proc.py: the top of the repository
RUN_SH = REPO / "run.sh"

NOT_SET_UP = 2  # run.sh exits 2 when a program isn't wired up yet



class NotSetUp(Exception):
    """run.sh doesn't know how to start this program yet."""


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class Program:
    name: str
    args: list[str]
    log_path: Path
    env: dict[str, str] | None = None  # extra environment variables, e.g. CRASHBOX_PROBE
    prefix: list[str] | None = None  # a command to run run.sh under, e.g. strace
    proc: subprocess.Popen | None = None
    _log: object | None = field(default=None, repr=False)

    def start(self) -> "Program":
        self._log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(
            [*(self.prefix or []), "sh", str(RUN_SH), self.name, *self.args],
            cwd=REPO,
            env={**os.environ, **self.env} if self.env else None,
            stdout=self._log,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # its own process group, so we can signal everything it started
        )
        return self

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def log_tail(self, lines: int = 25) -> str:
        try:
            text = self.log_path.read_text(errors="replace")
        except FileNotFoundError:
            return "(no output)"
        tail = text.strip().splitlines()[-lines:]
        return "\n".join(tail) if tail else "(no output)"

    def check_not_exited(self) -> None:
        """Raise NotSetUp or a clear failure if the program has already exited."""
        if self.proc is None or self.proc.poll() is None:
            return
        code = self.proc.returncode
        if code == NOT_SET_UP:
            raise NotSetUp(
                f"`./run.sh {self.name}` isn't set up yet.\n"
                f"Edit run.sh so that `{self.name}` starts your program (see the comments in run.sh).\n\n"
                f"run.sh said:\n{self.log_tail(5)}"
            )
        raise AssertionError(
            f"`./run.sh {self.name} {' '.join(self.args)}` exited with code {code} before it was ready.\n\n"
            f"Last lines of its output:\n{self.log_tail()}"
        )

    def wait_for_port(self, port: int, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.check_not_exited()
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    return
            except OSError:
                time.sleep(0.05)
        raise AssertionError(
            f"`./run.sh {self.name}` started, but nothing accepted connections on 127.0.0.1:{port} "
            f"within {timeout:.0f} s.\nCheck that your server listens on the port given by --port.\n\n"
            f"Last lines of its output:\n{self.log_tail()}"
        )

    def kill(self, sig: int = signal.SIGKILL) -> None:
        if self.alive:
            try:
                os.killpg(self.proc.pid, sig)
            except ProcessLookupError:
                pass

    def stop(self, timeout: float = 3.0) -> None:
        if self.alive:
            self.kill(signal.SIGTERM)
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.kill(signal.SIGKILL)
                self.proc.wait(timeout=timeout)
        if self._log:
            self._log.close()
            self._log = None


def start_server(
    name: str, args: list[str], port: int, log_path: Path, timeout: float = 10.0,
    env: dict[str, str] | None = None, prefix: list[str] | None = None,
) -> Program:
    prog = Program(name, args, log_path, env=env, prefix=prefix).start()
    try:
        prog.wait_for_port(port, timeout)
    except BaseException:
        prog.stop()
        raise
    return prog
