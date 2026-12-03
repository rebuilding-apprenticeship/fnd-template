"""Drive `./run.sh ledger-driver` (FND-09): one JSON command per line in, one JSON response per line out.

Each LedgerClient is one driver process with its own database connection, so N clients are N concurrent
sessions. The protocol is in course/briefs/FND-09.md, 'The ledger-driver protocol'.
"""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import threading
from pathlib import Path

from harness.pg import program_env
from harness.proc import NOT_SET_UP, REPO, RUN_SH, NotSetUp

WHERE = "Look at your ledger-driver (the `ledger-driver` line in run.sh) and course/briefs/FND-09.md, 'The ledger-driver protocol'."
CALL_TIMEOUT_S = 15.0


class DriverError(AssertionError):
    pass


class LedgerClient:
    def __init__(self, db_url: str, log_path: Path):
        self.log_path = log_path
        self._log = open(log_path, "ab")
        self.proc = subprocess.Popen(
            ["sh", str(RUN_SH), "ledger-driver"], cwd=REPO, env=program_env(db_url),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._log, start_new_session=True,
        )
        self._lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.sent: list[dict] = []

    def _read(self) -> None:
        for raw in self.proc.stdout:
            self._lines.put(raw.decode("utf-8", "replace").strip())
        self._lines.put(None)

    def stderr_tail(self, n: int = 12) -> str:
        try:
            lines = self.log_path.read_text(errors="replace").strip().splitlines()[-n:]
        except FileNotFoundError:
            lines = []
        return "\n".join(lines) or "(nothing)"

    def call(self, cmd: dict, timeout: float = CALL_TIMEOUT_S) -> dict:
        self.sent.append(cmd)
        line = json.dumps(cmd, separators=(",", ":"))
        try:
            self.proc.stdin.write((line + "\n").encode())
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass  # it exited; the read below says how
        try:
            got = self._lines.get(timeout=timeout)
        except queue.Empty:
            raise DriverError(f"Sent {line}\nand got no response within {timeout:.0f} s. Expected one JSON line per command, "
                              f"flushed straight away. A transaction waiting on a lock that's never released also looks "
                              f"like this.\n\nYour driver's stderr:\n{self.stderr_tail()}\n\n{WHERE}") from None
        if got is None:
            code = self.proc.wait(timeout=5)
            if code == NOT_SET_UP and len(self.sent) == 1:
                raise NotSetUp("`./run.sh ledger-driver` isn't set up yet.\nEdit run.sh so that `ledger-driver` starts "
                               "your driver (see the comments in run.sh and course/briefs/FND-09.md).\n\n"
                               f"run.sh said:\n{self.stderr_tail(5)}")
            raise DriverError(f"Sent {line}\nbut the driver exited (code {code}) without answering. It should answer every "
                              f"command and exit only when stdin closes.\n\nYour driver's stderr:\n{self.stderr_tail()}\n\n{WHERE}")
        try:
            resp = json.loads(got)
            if not isinstance(resp, dict) or not isinstance(resp.get("ok"), bool):
                raise ValueError
        except ValueError:
            raise DriverError(f"Sent {line}\nand got {got[:300]!r}. Expected one JSON object per line with \"ok\": true or "
                              f"false. Nothing else goes on stdout; logs go to stderr.\n\n{WHERE}") from None
        return resp

    # Convenience wrappers. Each returns the response unchanged.
    def open(self, acc: str, limit: int) -> dict:
        return self.call({"op": "open", "id": acc, "overdraft_limit": limit})

    def transfer(self, src: str, dst: str, amount) -> dict:
        return self.call({"op": "transfer", "from": src, "to": dst, "amount": amount})

    def balance(self, acc: str) -> dict:
        return self.call({"op": "balance", "id": acc})

    def history(self, acc: str) -> dict:
        return self.call({"op": "history", "id": acc})

    def close(self) -> int | None:
        try:
            self.proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass
        try:
            code = self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            code = self.proc.wait(timeout=5)
        self._log.close()
        return code
