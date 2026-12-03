"""FND-04 · Crash recovery, checksums and compaction.

What these checks verify, from outside, in any language:
  1. RECOVERY.md has a numbered list of steps; probes.txt names your probe points; storage.toml says
     where your log lives.
  2. Corruption: a flipped byte in the middle of the log makes startup fail loudly (non-zero exit);
     a flipped byte in, or a truncation of, the last record is discarded and the server starts with
     everything before it, and can keep appending.
  3. crashbox --at: kvd is killed at every probe you declare, under load; on restart no acknowledged
     write is lost.
  4. Random SIGKILLs under load with a tiny compaction threshold, so compaction runs constantly.
  5. Compaction keeps disk use bounded.
  6. Write and read pauses while compactions run, with ~64 MB of data.

What they cannot judge (your reviewer will): whether RECOVERY.md covers every step and matches the
code, whether your probes sit at every step, and whether startup recovery is right in cases these
runs don't happen to hit.
"""

from __future__ import annotations

import os
import random
import re
import threading
import time
import tomllib
from pathlib import Path

import pytest

from harness import crashbox
from harness.proc import REPO, Program, free_port
from harness.transcript import ConnectionLost, ExampleFailed, KvClient

NO_COMPACTION = ["--compact-threshold-bytes", str(1 << 30)]
PROBE_THRESHOLD = ["--compact-threshold-bytes", "65536"]
RANDOM_KILLS = 25
RANDOM_KILL_THRESHOLD = ["--compact-threshold-bytes", "16384"]
PROBE_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
PAUSE_LIMIT_MS = 100  # twice the brief's 50 ms, for noisy CI machines
PAUSE_FORGIVEN = 2  # this many slow operations are put down to noise


# ---------------------------------------------------------------- deliverables and contracts


def read_probes() -> list[str]:
    path = REPO / "probes.txt"
    if not path.exists():
        pytest.fail("probes.txt doesn't exist yet. List your probe names in it, one per line. See course/briefs/FND-04.md.", pytrace=False)
    names = [l.strip() for l in path.read_text(encoding="utf-8").splitlines() if l.strip() and not l.strip().startswith("#")]
    bad = [n for n in names if not PROBE_NAME_RE.match(n)]
    if bad:
        pytest.fail(f"probes.txt: probe names may use letters, digits and _ . : - only. These don't: {', '.join(bad)}", pytrace=False)
    return names


def log_glob() -> str:
    path = REPO / "storage.toml"
    if not path.exists():
        pytest.fail(
            "storage.toml doesn't exist yet. The corruption checks need to know where your log lives:\n"
            '  log_glob = "wal-*.log"     # relative to --data-dir\nSee course/briefs/FND-04.md.',
            pytrace=False,
        )
    try:
        conf = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        pytest.fail(f"storage.toml isn't valid TOML: {e}", pytrace=False)
    glob = conf.get("log_glob")
    if not isinstance(glob, str) or not glob or glob.startswith("/") or ".." in glob:
        pytest.fail('storage.toml needs log_glob, a glob relative to --data-dir, e.g. log_glob = "wal-*.log"', pytrace=False)
    return glob


def test_deliverables():
    path = REPO / "RECOVERY.md"
    assert path.exists(), "RECOVERY.md doesn't exist yet. FND-04 asks for it at the top of the repo."
    steps = [l for l in path.read_text(encoding="utf-8").splitlines() if re.match(r"^\s*(\d+[.)]|\|\s*\d+\s*\|)\s*", l)]
    assert len(steps) >= 3, (
        "RECOVERY.md should be a numbered list of every step of compaction (a numbered list, or a table whose first "
        f"column is the step number), each saying what is on disk if kvd dies right after it. Found {len(steps)} numbered steps."
    )
    probes = read_probes()
    assert len(probes) >= 3, f"probes.txt names {len(probes)} probes. Put one at each step of compaction: at least 3."
    log_glob()


# ---------------------------------------------------------------- corruption


def _write_records(tmp: Path, templates, n: int = 60) -> tuple[Path, list[tuple[bytes, bytes]]]:
    data = tmp / "data"
    data.mkdir()
    rng = random.Random(21)
    records = [(f"cr{i}x".encode(), f"V{i:03d}".encode() + bytes(rng.choice(crashbox.ALNUM) for _ in range(rng.randint(40, 80)))) for i in range(n)]
    prog, port = crashbox.start_kvd(data, tmp / "write.log", "always", NO_COMPACTION)
    try:
        c = KvClient(port, templates)
        for k, v in records:
            c.set(k, v)
        c.close()
    except (ExampleFailed, ConnectionLost) as e:
        pytest.fail(f"Writing the records to corrupt failed: {e}\n\n{prog.log_tail(10)}", pytrace=False)
    finally:
        crashbox.stop_hard(prog)
    return data, records


def _find(data: Path, needle: bytes) -> tuple[Path, int]:
    glob = log_glob()
    logs = sorted(p for p in data.glob(glob) if p.is_file())
    if not logs:
        pytest.fail(
            f"No file in --data-dir matches log_glob = {glob!r} from storage.toml, after 60 SETs.\n"
            f"Files there: {', '.join(sorted(p.name for p in data.rglob('*') if p.is_file())) or 'none'}",
            pytrace=False,
        )
    for p in logs:
        i = p.read_bytes().find(needle)
        if i >= 0:
            return p, i
    pytest.fail(
        f"Couldn't find a written value in your log files ({', '.join(p.name for p in logs)}). The corruption checks "
        "find a record by searching for its value's bytes, so values must be stored as raw bytes in the log. "
        "If yours aren't, say so in your pull request.",
        pytrace=False,
    )


def _flip(path: Path, offset: int) -> None:
    data = bytearray(path.read_bytes())
    data[offset] = ord("a") if data[offset] != ord("a") else ord("b")  # still a letter: only a checksum can tell
    path.write_bytes(bytes(data))


def _start_expecting_exit(data: Path, log: Path, timeout: float = 10.0) -> tuple[int | None, bool, Program]:
    """Start kvd and see what it does: (exit code or None, whether it accepted connections, program)."""
    import socket

    port = free_port()
    prog = Program("kvd", crashbox.kvd_args(data, "always", port, NO_COMPACTION), log).start()
    deadline = time.monotonic() + timeout
    listening = False
    while time.monotonic() < deadline and prog.alive:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            listening = True
            break
        except OSError:
            time.sleep(0.05)
    code = prog.proc.poll()
    if code is None:
        crashbox.stop_hard(prog)
    else:
        prog.stop()
    return code, listening, prog


def _check_all_but_last(data: Path, tmp: Path, templates, records, what: str) -> None:
    prog, port = crashbox.start_kvd(data, tmp / "after.log", "always", NO_COMPACTION)
    try:
        c = KvClient(port, templates)
        wrong = [k.decode() for k, v in records[:-1] if c.get(k) != v]
        last_key, last_value = records[-1]
        last = c.get(last_key)
        assert not wrong, f"After {what}, records before the damaged one should all be there. Missing or wrong: {', '.join(wrong[:5])}."
        assert last in (None, last_value), (
            f"After {what}, GET of the damaged record's key returned a value that was never written ({last[:20]!r}…). "
            "The checksum should have rejected it."
        )
        c.set(b"crafterx", b"appendedafterrepair")
        c.close()
    except (ExampleFailed, ConnectionLost) as e:
        pytest.fail(f"After {what}, the server started but didn't answer correctly: {e}\n\n{prog.log_tail(10)}", pytrace=False)
    finally:
        crashbox.stop_hard(prog)
    prog, port = crashbox.start_kvd(data, tmp / "after2.log", "always", NO_COMPACTION)
    try:
        c = KvClient(port, templates)
        ok = c.get(b"crafterx") == b"appendedafterrepair" and c.get(records[0][0]) == records[0][1]
        c.close()
    finally:
        crashbox.stop_hard(prog)
    assert ok, (
        f"After {what}, kvd started and accepted a new SET, but after one more restart that SET (or the first record) "
        "was gone. Discarding a damaged tail must also remove it from the file before appending, or the next replay "
        "finds damage in the middle."
    )


def test_corruption_in_the_middle_stops_startup(tmp_path, templates):
    data, records = _write_records(tmp_path, templates)
    path, at = _find(data, records[len(records) // 2][1])
    _flip(path, at + 10)
    code, listening, prog = _start_expecting_exit(data, tmp_path / "corrupt.log")
    assert not listening, (
        f"One byte was changed in the value of record {len(records) // 2 + 1} of {len(records)} in {path.name}, so a record "
        "in the middle of the log is corrupt. kvd started and accepted connections anyway. It should refuse to start "
        "and say why: records after a corrupt one can't be trusted, and dropping them silently is data loss."
    )
    assert code is not None and code != 0, (
        f"After corruption in the middle of {path.name}, kvd should exit with a non-zero code and an error message. "
        f"It {'exited with code 0' if code == 0 else 'neither listened nor exited within 10 s'}.\n\nIts output:\n{prog.log_tail(10)}"
    )


def test_corrupt_last_record_is_discarded(tmp_path, templates):
    data, records = _write_records(tmp_path, templates)
    path, at = _find(data, records[-1][1])
    _flip(path, at + 10)
    code, listening, prog = _start_expecting_exit(data, tmp_path / "tail.log", timeout=10)
    assert listening, (
        f"One byte was changed in the value of the last record in {path.name}. A damaged final record is what a crash "
        "mid-append leaves, so kvd should discard it, log that it did, and start. It "
        f"{'exited with code ' + str(code) if code is not None else 'did not accept connections within 10 s'}.\n\n"
        f"Its output:\n{prog.log_tail(10)}"
    )
    _check_all_but_last(data, tmp_path, templates, records, "a corrupt last record")


def test_truncated_last_record_is_discarded(tmp_path, templates):
    data, records = _write_records(tmp_path, templates)
    path, at = _find(data, records[-1][1])
    with open(path, "r+b") as f:
        f.truncate(at + len(records[-1][1]) // 2)
    code, listening, prog = _start_expecting_exit(data, tmp_path / "trunc.log", timeout=10)
    assert listening, (
        f"{path.name} was cut off halfway through its last record, as a crash mid-append would leave it. kvd should "
        f"discard the partial record and start. It {'exited with code ' + str(code) if code is not None else 'did not accept connections within 10 s'}.\n\n"
        f"Its output:\n{prog.log_tail(10)}"
    )
    _check_all_but_last(data, tmp_path, templates, records, "a truncated last record")


# ---------------------------------------------------------------- crashes


def test_kill_at_every_probe(tmp_path, templates):
    problems = []
    for name in read_probes():
        outcome, issues = crashbox.probe_run(tmp_path, templates, name, "always", PROBE_THRESHOLD, max_s=15)
        if outcome == "not-reached":
            problems.append(
                f"probe {name}: never fired. crashbox ran writes for 15 s with CRASHBOX_PROBE={name} and "
                "--compact-threshold-bytes 65536, and kvd never wrote `PROBE " + name + "` to stderr and killed itself. "
                "Is the probe called, with exactly this name? Does that point run under this load?"
            )
        elif outcome == "died":
            problems.append(f"probe {name}: kvd exited without writing `PROBE {name}` first. Its last output:\n{issues[0]}")
        elif issues:
            problems.append(f"probe {name}: after the kill and a restart, acknowledged writes were lost:\n    " + "\n    ".join(issues[:3]))
    if problems:
        pytest.fail("\n\n".join(problems), pytrace=False)


def test_random_kills_during_compaction(tmp_path, templates):
    r = crashbox.kill_runs(tmp_path, templates, "always", RANDOM_KILLS, seed=41, extra=RANDOM_KILL_THRESHOLD, min_s=0.2, max_s=0.8)
    if r.problems:
        pytest.fail(
            f"{RANDOM_KILLS} SIGKILLs at random moments, under load, with --compact-threshold-bytes 16384 so compaction "
            f"runs constantly ({r.acks} writes acknowledged over {r.runs} completed runs). Problems:\n\n" + "\n".join(r.problems[:5]),
            pytrace=False,
        )


def _dir_size(d: Path) -> int:
    return sum(p.stat().st_size for p in d.rglob("*") if p.is_file())


def test_compaction_bounds_disk_use(tmp_path, templates):
    data = tmp_path / "data"
    data.mkdir()
    threshold = 65536
    prog, port = crashbox.start_kvd(data, tmp_path / "kvd.log", "none", ["--compact-threshold-bytes", str(threshold)])
    rng = random.Random(5)
    keys = [f"db{i}x".encode() for i in range(200)]
    try:
        c = KvClient(port, templates)
        for _ in range(20):
            for k in keys:
                c.set(k, bytes(rng.choice(crashbox.ALNUM) for _ in range(500)))
        c.close()
        time.sleep(0.5)  # let a compaction in progress finish
        size = _dir_size(data)
    finally:
        crashbox.stop_hard(prog)
    live = len(keys) * 510
    limit = 2 * live + 4 * threshold
    assert size <= limit, (
        f"20 rounds of overwriting 200 keys wrote ~2 MB to a store that holds ~{live // 1024} KB. With "
        f"--compact-threshold-bytes {threshold}, the data directory should stay under {limit // 1024} KB, but it is "
        f"{size // 1024} KB. Is compaction triggered by the threshold, and are old segments deleted?"
    )


# ---------------------------------------------------------------- pauses


class DirWatcher(threading.Thread):
    """Counts compaction-like events: a new (name, inode) pair, or a file getting smaller."""

    def __init__(self, d: Path):
        super().__init__(daemon=True)
        self.d, self.events, self.stop = d, 0, threading.Event()

    def snap(self) -> dict:
        out = {}
        for p in self.d.rglob("*"):
            try:
                st = p.stat()
                out[(p.name, st.st_ino)] = st.st_size
            except OSError:
                pass
        return out

    def run(self) -> None:
        prev = self.snap()
        while not self.stop.wait(0.02):
            cur = self.snap()
            if set(cur) - set(prev) or any(cur[k] < prev[k] for k in cur.keys() & prev.keys()):
                self.events += 1
            prev = cur


def test_compaction_pauses_are_short(tmp_path, templates):
    data = tmp_path / "data"
    data.mkdir()
    threshold = 4 * 1024 * 1024
    n_keys, size = 16000, 4000
    prog, port = crashbox.start_kvd(data, tmp_path / "kvd.log", "none", ["--compact-threshold-bytes", str(threshold)])
    rng = random.Random(6)
    value = lambda: bytes(rng.choice(crashbox.ALNUM) for _ in range(size))
    keys = [f"ps{i}x".encode() for i in range(n_keys)]
    try:
        def preload(part: list[bytes]) -> None:
            c = KvClient(port, templates, timeout=10)
            v = os.urandom(size // 2).hex().encode()[:size]
            for k in part:
                c.set(k, v)
            c.close()

        threads = [threading.Thread(target=preload, args=(keys[i::4],)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        watcher = DirWatcher(data)
        watcher.start()
        c = KvClient(port, templates, timeout=10)
        writes, reads = [], []
        start = time.monotonic()
        while time.monotonic() - start < 12 and not (watcher.events >= 15 and time.monotonic() - start > 3):
            k, v = rng.choice(keys), value()
            t0 = time.perf_counter()
            c.set(k, v)
            t1 = time.perf_counter()
            c.get(k)
            t2 = time.perf_counter()
            writes.append((t1 - t0) * 1000)
            reads.append((t2 - t1) * 1000)
        c.close()
        watcher.stop.set()
    except (ExampleFailed, ConnectionLost) as e:
        pytest.fail(f"During the pause measurement the server stopped answering: {e}\n\n{prog.log_tail(10)}", pytrace=False)
    finally:
        crashbox.stop_hard(prog)
    if watcher.events == 0:
        pytest.fail(
            f"No compaction was seen: with ~64 MB of data and --compact-threshold-bytes {threshold}, no file in the data "
            "directory was created, replaced or shrunk during 12 s of writes. Is compaction triggered by the threshold?",
            pytrace=False,
        )

    def judge(lat: list[float], what: str) -> tuple[str, bool]:
        s = sorted(lat)
        slow = [x for x in s if x > PAUSE_LIMIT_MS]
        summary = f"{len(s)} {what}: p50 {s[len(s) // 2]:.1f} ms, p99 {s[int(len(s) * 0.99)]:.1f} ms, max {s[-1]:.0f} ms; {len(slow)} over {PAUSE_LIMIT_MS} ms"
        print(summary)  # shown with `pytest -s`, and on failure
        return summary, len(slow) > PAUSE_FORGIVEN

    bad = [m for m, slow in (judge(writes, "writes"), judge(reads, "reads")) if slow]
    assert not bad, (
        f"While compaction ran over ~64 MB of data ({watcher.events} file changes seen in the data directory), some operations waited too long.\n  "
        + "\n  ".join(bad)
        + f"\nThe brief allows writes to block for at most 50 ms, and reads not at all. This check allows {PAUSE_LIMIT_MS} ms, "
        f"and forgives {PAUSE_FORGIVEN} slow operations, for noisy machines. Is the whole snapshot written while holding the lock or the event loop?"
    )
