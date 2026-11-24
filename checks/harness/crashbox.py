"""crashbox: crash-test a kvd from outside, in any language (FND-03, FND-04).

Writers drive concurrent SETs through the junior's template examples (see transcript.py) and record,
for every write, when it was sent and when (if ever) it was acknowledged. Then crashbox crashes the
server one of three ways, restarts it on the same data directory, and checks that every acknowledged
write is still there:

  kill       SIGKILL the server's process group at a random moment during the writes.
  probe      start the server with CRASHBOX_PROBE=<name>; the junior's code kills itself at that point.
  powerloss  (Linux) trace the server's file syscalls with strace, pick a random instant, and rebuild
             the data directory as a power cut at that instant could have left it (see powerloss.py).

A key's value after the crash may be its last acknowledged value or any later value whose write had
been sent but not acknowledged. Anything else, including "missing", is a lost write.
"""

from __future__ import annotations

import random
import shutil
import signal
import string
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from harness.proc import NotSetUp, Program, free_port, start_server
from harness.transcript import ConnectionLost, ExampleFailed, KvClient, Templates, _show

ALNUM = (string.ascii_letters + string.digits).encode()


def gen_value(rng: random.Random) -> bytes:
    r = rng.random()
    n = rng.randint(1, 200) if r < 0.7 else rng.randint(200, 1000) if r < 0.95 else rng.randint(1000, 4096)
    return bytes(rng.choice(ALNUM) for _ in range(n))


@dataclass
class Write:
    value: bytes
    sent: float
    acked: float | None = None


@dataclass
class Load:
    """Concurrent writers, each with its own keys (so each key has at most one write in flight)."""

    port: int
    templates: Templates
    seed: int
    writers: int = 8
    keys_per_writer: int = 40
    tag: str = "a"
    history: dict[bytes, list[Write]] = field(default_factory=dict)
    errors: list[tuple[float, str]] = field(default_factory=list)
    acks: int = 0
    _stop: threading.Event = field(default_factory=threading.Event)
    _threads: list[threading.Thread] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def keys(self, w: int) -> list[bytes]:
        return [f"cb{self.tag}w{w}k{i}x".encode() for i in range(self.keys_per_writer)]

    def _run(self, w: int) -> None:
        rng = random.Random(self.seed * 1000 + w)
        keys = self.keys(w)
        try:
            client = KvClient(self.port, self.templates)
        except ConnectionLost as e:
            with self._lock:
                self.errors.append((time.time(), f"writer {w}: {e}"))
            return
        try:
            while not self._stop.is_set():
                key, value = rng.choice(keys), gen_value(rng)
                write = Write(value, time.time())
                with self._lock:
                    self.history.setdefault(key, []).append(write)
                client.set(key, value)
                write.acked = time.time()
                with self._lock:
                    self.acks += 1
        except (ConnectionLost, ExampleFailed) as e:
            with self._lock:
                self.errors.append((time.time(), f"writer {w}: {e}"))
        finally:
            client.close()

    def start(self) -> "Load":
        self._stop.clear()
        self._threads = [threading.Thread(target=self._run, args=(w,), daemon=True) for w in range(self.writers)]
        for t in self._threads:
            t.start()
        return self

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout)

    def errors_before(self, t: float) -> list[str]:
        return [msg for when, msg in self.errors if when < t]

    def rebase(self, observed: dict[bytes, bytes | None]) -> None:
        """After a verified restart, what the server holds now is the new truth."""
        self.history = {k: [Write(v, 0.0, 0.0)] for k, v in observed.items() if v is not None}


def allowed(writes: list[Write], cut: float | None) -> tuple[set, Write | None]:
    """Values a key may hold after a crash at `cut` (None: after everything), and its last acked write."""
    acked = [i for i, w in enumerate(writes) if w.acked is not None and (cut is None or w.acked <= cut)]
    first = acked[-1] if acked else 0
    ok = {w.value for w in writes[first:] if cut is None or w.sent <= cut}
    if not acked:
        ok.add(None)
    return ok, writes[acked[-1]] if acked else None


def verify(port: int, templates: Templates, history: dict[bytes, list[Write]], cut: float | None = None) -> tuple[list[str], dict]:
    """GET every key the load touched. Returns (problems, observed values)."""
    problems: list[str] = []
    observed: dict[bytes, bytes | None] = {}
    client = KvClient(port, templates)
    try:
        for key, writes in sorted(history.items()):
            ok, last = allowed(writes, cut)
            try:
                got = client.get(key)
            except (ConnectionLost, ExampleFailed) as e:
                problems.append(f"GET {key.decode()} after the restart failed: {e}")
                break
            observed[key] = got
            if got not in ok:
                if last is None:
                    problems.append(f"key {key.decode()}: never acknowledged, but GET returned a value nobody wrote: {_show(got)[:60]}")
                elif got is None:
                    problems.append(f"key {key.decode()}: LOST. A SET of {len(last.value)} bytes was acknowledged, but after the restart the key is missing.")
                else:
                    problems.append(
                        f"key {key.decode()}: LOST. The last acknowledged SET was {len(last.value)} bytes ({last.value[:16].decode()}…), "
                        f"but after the restart GET returned {len(got)} bytes ({got[:16].decode(errors='replace')}…), an older or wrong value."
                    )
    finally:
        client.close()
    return problems, observed


def kvd_args(data_dir: Path, sync: str, port: int, extra: list[str]) -> list[str]:
    return ["--port", str(port), "--data-dir", str(data_dir), "--sync", sync, *extra]


def start_kvd(data_dir: Path, log: Path, sync: str, extra: list[str], env: dict | None = None, prefix: list[str] | None = None) -> tuple[Program, int]:
    port = free_port()
    return start_server("kvd", kvd_args(data_dir, sync, port, extra), port, log, env=env, prefix=prefix), port


def stop_hard(prog: Program) -> None:
    prog.kill(signal.SIGKILL)
    if prog.proc:
        try:
            prog.proc.wait(timeout=10)
        except Exception:
            pass
    prog.stop()


@dataclass
class Report:
    runs: int = 0
    acks: int = 0
    problems: list[str] = field(default_factory=list)

    def add(self, run: str, problems: list[str]) -> None:
        self.problems += [f"{run}: {p}" for p in problems]


def kill_runs(work: Path, templates: Templates, sync: str, runs: int, seed: int = 1, extra: list[str] | None = None,
              cycles_per_dir: int = 5, min_s: float = 0.1, max_s: float = 0.6, writers: int = 8, stop_on_problem: bool = True) -> Report:
    """`runs` kill-and-restart cycles; every `cycles_per_dir` cycles start a fresh data directory, so
    most restarts replay a log that has already been through earlier crashes."""
    rng = random.Random(seed)
    extra = extra or []
    report = Report()
    load: Load | None = None
    data = work
    for run in range(runs):
        if run % cycles_per_dir == 0:
            data = work / f"data-{run // cycles_per_dir}"
            data.mkdir(parents=True, exist_ok=True)
            load = None
        label = f"kill run {run + 1}/{runs} (--sync {sync})"
        prog, port = start_kvd(data, work / f"kvd-{run}.log", sync, extra)
        try:
            new = Load(port, templates, seed=seed * 100 + run, writers=writers, tag=f"r{run % cycles_per_dir}")
            if load:  # keep checking the keys of earlier cycles too
                new.history.update(load.history)
            load = new.start()
            time.sleep(rng.uniform(min_s, max_s))
            kill_at = time.time()
            stop_hard(prog)
            load.stop()
        finally:
            stop_hard(prog)
        report.runs += 1
        report.acks += load.acks
        early = load.errors_before(kill_at - 0.01)
        if early:
            report.add(label, [f"before the kill, a writer failed: {early[0]}\n    Server output:\n{prog.log_tail(10)}"])
            break
        prog2, port2 = start_kvd(data, work / f"kvd-{run}-restart.log", sync, extra)
        try:
            problems, observed = verify(port2, templates, load.history)
        finally:
            stop_hard(prog2)
        report.add(label, problems)
        if problems and stop_on_problem:
            break
        load.rebase(observed)
    return report


def probe_run(work: Path, templates: Templates, name: str, sync: str, extra: list[str], max_s: float = 15.0, seed: int = 1) -> tuple[str, list[str]]:
    """Run load with CRASHBOX_PROBE=name until the server kills itself. Returns (outcome, problems).

    outcome: "fired" (died with the PROBE line), "startup" (fired before accepting connections),
    "not-reached" (still running after max_s), "died" (exited without the PROBE line).
    """
    data = work / f"probe-{name}"
    data.mkdir(parents=True, exist_ok=True)
    log = work / f"probe-{name}.log"
    port = free_port()
    prog = Program("kvd", kvd_args(data, sync, port, extra), log, env={"CRASHBOX_PROBE": name}).start()
    try:
        try:
            prog.wait_for_port(port, 10.0)
        except (AssertionError, NotSetUp):
            if f"PROBE {name}" in prog.log_tail(50):
                return "startup", []
            raise
        load = Load(port, templates, seed=seed, writers=4).start()
        deadline = time.monotonic() + max_s
        while prog.alive and time.monotonic() < deadline:
            time.sleep(0.02)
        load.stop()
    finally:
        stop_hard(prog)
    if f"PROBE {name}" not in prog.log_tail(50):
        return ("not-reached" if time.monotonic() >= deadline else "died"), [prog.log_tail(10)]
    prog2, port2 = start_kvd(data, work / f"probe-{name}-restart.log", sync, extra)
    try:
        problems, _ = verify(port2, templates, load.history)
    finally:
        stop_hard(prog2)
    return "fired", problems


def powerloss_runs(work: Path, templates: Templates, sync: str, cuts: int, seed: int = 1, extra: list[str] | None = None,
                   load_s: float = 2.0) -> Report | str:
    """Linux with strace only. Returns a Report, or a string saying why it can't run here."""
    import platform

    from harness import powerloss

    if platform.system() != "Linux":
        return "power-loss simulation needs Linux (it traces file syscalls with strace). It runs in CI on every push."
    if not shutil.which("strace"):
        return "strace is not installed. On Debian or Ubuntu: sudo apt-get install -y strace"
    rng = random.Random(seed)
    extra = extra or []
    report = Report()
    data = work / "traced"
    data.mkdir(parents=True, exist_ok=True)
    trace = work / "trace.txt"
    prog, port = start_kvd(data, work / "kvd-traced.log", sync, extra, prefix=powerloss.strace_prefix(trace))
    try:
        load = Load(port, templates, seed=seed).start()
        t0 = time.time()
        time.sleep(load_s)
        load.stop()
        t1 = time.time()
    finally:
        powerloss.stop_traced(prog)
    early = load.errors_before(t1)
    if early:
        report.add(f"traced run (--sync {sync})", [f"a writer failed while the server ran under strace: {early[0]}\n    Server output:\n{prog.log_tail(10)}"])
        return report
    report.acks = load.acks
    model = powerloss.Model(data)
    calls = powerloss.parse_trace(trace)
    if not model.relevant(calls):
        return ("crashbox saw no file writes under the data directory in the strace output, so it can't simulate a power cut. "
                "If kvd writes nothing to --data-dir, the kill checks tell you; otherwise this is a crashbox bug, please report it.")
    times = sorted(rng.uniform(t0, t1) for _ in range(cuts))
    for i, (cut, files) in enumerate(model.states_at(calls, times, rng)):
        d = work / f"cut-{i}"
        powerloss.materialise(files, d)
        label = f"power cut {i + 1}/{cuts} at +{cut - t0:.3f} s (--sync {sync})"
        try:
            prog2, port2 = start_kvd(d, work / f"cut-{i}.log", sync, extra)
        except AssertionError as e:
            report.add(label, [f"kvd didn't start on the data directory a power cut would leave: {e}"])
            continue
        try:
            problems, _ = verify(port2, templates, load.history, cut=cut)
        finally:
            stop_hard(prog2)
        report.runs += 1
        report.add(label, problems)
    return report
