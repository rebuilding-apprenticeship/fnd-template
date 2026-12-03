"""Power-loss simulation for crashbox (Linux only): what would survive a power cut at instant T?

The server runs under `strace -f`, which records every file syscall it makes, with timestamps and the
bytes written. Replaying that record against a model of the file system gives, for any instant T, the
data directory a strict POSIX file system could leave behind if the power failed at T:

  * File contents survive only up to that file's last completed fsync/fdatasync before T. Bytes written
    after it are lost, except that, half the time, a random prefix of the unsynced bytes appended at
    the end survives too: a torn tail, as a real disk can leave.
  * A name (a created, renamed or unlinked file) survives only if its directory was fsynced after the
    change. A file created and fsynced, in a directory never fsynced, is gone.
  * sync() and syncfs() make everything durable.

What it does NOT simulate, so a pass here is necessary, not sufficient:
  * Reordering by the device or file system beyond the above (e.g. ext4 data=ordered actually keeps
    more than this model; a lying disk cache keeps less).
  * Writes through mmap, O_DIRECT semantics, copy_file_range/sendfile, and fds passed between processes.
  * Torn writes in the middle of a file (only the appended tail is torn).
  * Subdirectories of the data directory are assumed durable as soon as they are created.

Timestamps: strace -ttt prints when each syscall started and -T how long it took, so a syscall counts
as done at start + duration. A write the client saw acknowledged before T must therefore have had its
covering fsync complete before T.
"""

from __future__ import annotations

import os
import random
import re
import signal
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from harness.proc import REPO, Program

SYSCALLS = [
    "open", "openat", "openat2", "creat", "close",
    "write", "pwrite64", "writev", "pwritev", "pwritev2", "lseek", "ftruncate", "truncate",
    "fsync", "fdatasync", "sync", "syncfs",
    "rename", "renameat", "renameat2", "unlink", "unlinkat", "mkdir", "mkdirat",
]


def strace_prefix(trace: Path) -> list[str]:
    return ["strace", "-f", "-qq", "-ttt", "-T", "-xx", "-s", str(16 * 1024 * 1024), "-o", str(trace),
            "-e", "trace=" + ",".join("?" + s for s in SYSCALLS)]


def stop_traced(prog: Program) -> None:
    """Stop strace gently first, so it flushes its output, then make sure the server is gone."""
    if prog.alive:
        try:
            prog.proc.send_signal(signal.SIGTERM)  # strace detaches, writes out the trace and exits
            prog.proc.wait(timeout=10)
        except (subprocess.TimeoutExpired, ProcessLookupError):
            pass
    prog.kill(signal.SIGKILL)  # the server, still in strace's process group
    prog.stop()


@dataclass
class Call:
    name: str
    args: str
    ret: int
    done: float


LINE_RE = re.compile(r"^(\d+)\s+(\d+\.\d+)\s+(.*)$")
UNFINISHED_RE = re.compile(r"^(\w+)\((.*) <unfinished \.\.\.>$")
RESUMED_RE = re.compile(r"^<\.\.\. (\w+) resumed>(.*)$")
DONE_RE = re.compile(r"^(\w+)\((.*)\)\s+=\s+(-?\d+|\?)(.*?)(?:\s+<(\d+\.\d+)>)?$", re.DOTALL)
STRING_RE = re.compile(r'"((?:[^"\\]|\\.)*)"(\.\.\.)?')
ESC_RE = re.compile(r"\\(x[0-9a-fA-F]{2}|[0-7]{1,3}|.)")
SIMPLE_ESC = {"n": 10, "t": 9, "r": 13, "v": 11, "f": 12, '"': 34, "\\": 92}


def unquote(s: str) -> bytes:
    out = bytearray()
    pos = 0
    for m in ESC_RE.finditer(s):
        out += s[pos : m.start()].encode("latin-1", "replace")
        t = m.group(1)
        if t[0] == "x":
            out.append(int(t[1:], 16))
        elif t[0] in "01234567":
            out.append(int(t, 8) & 0xFF)
        else:
            out.append(SIMPLE_ESC.get(t, ord(t)))
        pos = m.end()
    out += s[pos:].encode("latin-1", "replace")
    return bytes(out)


class TraceError(Exception):
    pass


def parse_trace(path: Path) -> list[Call]:
    pending: dict[str, tuple[float, str, str]] = {}
    calls: list[Call] = []
    with open(path, encoding="latin-1") as f:
        for raw in f:
            m = LINE_RE.match(raw.rstrip("\n"))
            if not m:
                continue
            pid, t, body = m.group(1), float(m.group(2)), m.group(3)
            if body.startswith(("---", "+++")):
                continue
            if mu := UNFINISHED_RE.match(body):
                pending[pid] = (t, mu.group(1), mu.group(2))
                continue
            if mr := RESUMED_RE.match(body):
                if pid not in pending:
                    continue
                t, name, head = pending.pop(pid)
                body = f"{name}({head}{mr.group(2)}"
            md = DONE_RE.match(body)
            if not md or md.group(3) == "?":
                continue
            calls.append(Call(md.group(1), md.group(2), int(md.group(3)), t + float(md.group(5) or 0)))
    calls.sort(key=lambda c: c.done)
    return calls


class File:
    def __init__(self, data: bytes = b"", durable: bytes = b""):
        self.data = bytearray(data)
        self.durable = bytes(durable)

    def put(self, off: int, buf: bytes) -> None:
        if off > len(self.data):
            self.data += b"\0" * (off - len(self.data))
        self.data[off : off + len(buf)] = buf


@dataclass
class Fd:
    file: File | None  # None: a directory
    path: str
    offset: int = 0
    append: bool = False


@dataclass
class Model:
    root: Path
    cwd: Path = REPO
    initial: dict[str, bytes] = field(default_factory=dict)  # relative path -> contents, all durable

    def __post_init__(self) -> None:
        self.rootp = os.path.normpath(str(self.root.resolve()))
        self.vol: dict[str, File] = {}
        self.dur: dict[str, File] = {}
        self.dirs: set[str] = {self.rootp}
        self.fds: dict[int, Fd] = {}
        for rel, data in self.initial.items():
            f = File(data, data)
            p = os.path.join(self.rootp, rel)
            self.vol[p] = self.dur[p] = f

    def inside(self, p: str) -> bool:
        return p == self.rootp or p.startswith(self.rootp + os.sep)

    def resolve(self, dirfd: str, raw: bytes) -> str:
        p = raw.decode("utf-8", "surrogateescape")
        if not os.path.isabs(p):
            base = str(self.cwd)
            d = dirfd.strip()
            if d != "AT_FDCWD" and d.lstrip("-").isdigit() and int(d) in self.fds:
                base = self.fds[int(d)].path
            p = os.path.join(base, p)
        p = os.path.normpath(p)
        # macOS-style /private prefixes and symlinked temp dirs: match the root however it was spelled
        real = os.path.realpath(os.path.dirname(p))
        return os.path.join(real, os.path.basename(p)) if os.path.isdir(real) else p

    def relevant(self, calls: list[Call]) -> bool:
        """Did the server write anything under the data directory?"""
        probe = Model(self.root, self.cwd, dict(self.initial))
        for c in calls:
            probe.apply(c)
        before = {os.path.join(probe.rootp, r) for r in self.initial}
        return set(probe.vol) != before or any(bytes(f.data) != f.durable for f in probe.vol.values())

    # -- applying syscalls

    def apply(self, c: Call) -> None:
        if c.ret < 0:
            return
        a = c.args
        strings = [(unquote(m.group(1)), bool(m.group(2))) for m in STRING_RE.finditer(a)]
        first = a.split(",", 1)[0].strip()
        fd = int(first) if first.lstrip("-").isdigit() else None
        n = c.name
        if n in ("open", "creat", "openat", "openat2"):
            if not strings:
                return
            p = self.resolve(first if n.startswith("openat") else "AT_FDCWD", strings[0][0])
            flags = set(re.findall(r"O_[A-Z]+", a))
            if n == "creat":
                flags |= {"O_CREAT", "O_TRUNC", "O_WRONLY"}
            if not self.inside(p):
                self.fds.pop(c.ret, None)
                return
            if "O_DIRECTORY" in flags or p in self.dirs or os.path.isdir(p):
                self.fds[c.ret] = Fd(None, p)
                return
            f = self.vol.get(p)
            if f is None:
                f = File()
                self.vol[p] = f
            if "O_TRUNC" in flags and flags & {"O_WRONLY", "O_RDWR"}:
                f.data = bytearray()
            self.fds[c.ret] = Fd(f, p, 0, "O_APPEND" in flags)
        elif n == "close":
            if fd is not None:
                self.fds.pop(fd, None)
        elif n in ("write", "pwrite64", "writev", "pwritev", "pwritev2"):
            h = self.fds.get(fd)
            if h is None or h.file is None:
                return
            if any(trunc for _, trunc in strings):
                raise TraceError(f"strace cut short a {c.ret}-byte write, so crashbox can't see what was written")
            buf = b"".join(s for s, _ in strings)[: c.ret]
            if n in ("pwrite64", "pwritev", "pwritev2"):
                if n == "pwrite64":
                    off = int(a.rsplit(",", 1)[-1].strip())
                else:  # pwritev(fd, [iov…], iovcnt, offset[, flags])
                    off = int(re.findall(r"-?\d+", a.rsplit("]", 1)[-1])[1])
                h.file.put(off, buf)
            else:
                if h.append:
                    h.offset = len(h.file.data)
                h.file.put(h.offset, buf)
                h.offset += len(buf)
        elif n == "lseek":
            h = self.fds.get(fd)
            if h is not None:
                h.offset = c.ret
        elif n in ("ftruncate", "truncate"):
            if n == "ftruncate":
                h = self.fds.get(fd)
                f = h.file if h else None
            else:
                f = self.vol.get(self.resolve("AT_FDCWD", strings[0][0])) if strings else None
            if f is not None:
                size = int(a.rsplit(",", 1)[-1].strip())
                del f.data[size:]
                if size > len(f.data):
                    f.data += b"\0" * (size - len(f.data))
        elif n in ("fsync", "fdatasync"):
            h = self.fds.get(fd)
            if h is None:
                return
            if h.file is None:
                self.sync_dir(h.path)
            else:
                h.file.durable = bytes(h.file.data)
        elif n in ("sync", "syncfs"):
            for f in self.vol.values():
                f.durable = bytes(f.data)
            self.dur = dict(self.vol)
        elif n in ("rename", "renameat", "renameat2"):
            parts = [p.strip() for p in a.split(",")]
            if n == "rename" and len(strings) >= 2:
                old, new = self.resolve("AT_FDCWD", strings[0][0]), self.resolve("AT_FDCWD", strings[1][0])
            elif len(strings) >= 2 and len(parts) >= 4:
                old, new = self.resolve(parts[0], strings[0][0]), self.resolve(parts[2], strings[1][0])
            else:
                return
            if old in self.vol:
                f = self.vol.pop(old)
                if self.inside(new):
                    self.vol[new] = f
        elif n in ("unlink", "unlinkat"):
            if not strings:
                return
            p = self.resolve(first if n == "unlinkat" else "AT_FDCWD", strings[0][0])
            self.vol.pop(p, None)
            if "AT_REMOVEDIR" in a:
                self.dirs.discard(p)
        elif n in ("mkdir", "mkdirat"):
            if strings:
                self.dirs.add(self.resolve(first if n == "mkdirat" else "AT_FDCWD", strings[0][0]))

    def sync_dir(self, d: str) -> None:
        for p in set(self.vol) | set(self.dur):
            if os.path.dirname(p) == d:
                if p in self.vol:
                    self.dur[p] = self.vol[p]
                else:
                    self.dur.pop(p, None)

    def survivors(self, rng: random.Random) -> dict[str, bytes]:
        out: dict[str, bytes] = {}
        torn = rng.random() < 0.5
        for p, f in self.dur.items():
            if not self.inside(p) or p in self.dirs:
                continue
            data = f.durable
            extra = len(f.data) - len(data)
            if torn and extra > 0 and f.data[: len(data)] == data:
                data += bytes(f.data[len(data) : len(data) + rng.randint(0, extra)])
            out[os.path.relpath(p, self.rootp)] = data
        return out

    def states_at(self, calls: list[Call], times: list[float], rng: random.Random):
        """Yield (time, surviving files) for each cut time, in order."""
        i = 0
        for t in sorted(times):
            while i < len(calls) and calls[i].done <= t:
                self.apply(calls[i])
                i += 1
            yield t, self.survivors(rng)


def materialise(files: dict[str, bytes], d: Path) -> None:
    d.mkdir(parents=True, exist_ok=True)
    for rel, data in files.items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
