"""FND-03 · Making it durable: an append-only log.

What these checks verify, from outside, in any language:
  1. DURABILITY.md has a throughput table and a section for each --sync mode; a load generator exists.
  2. PROTOCOL.md's set / get / get-missing templates work against your server.
  3. kvd accepts --sync none|batch|always, and a clean restart replays the log.
  4. crashbox --kill: SIGKILL at a random moment during concurrent writes, restart, check. In `always`
     mode, zero acknowledged writes lost over 30 runs; in `batch` mode over 10.
  5. crashbox --powerloss (Linux, so in CI): rebuild the data directory a power cut could leave at a
     random instant, start kvd on it, check. Zero acknowledged writes lost in `always` and `batch`.

What they cannot judge (your reviewer will): whether DURABILITY.md's loss windows are right, above all
for `none`; whether the throughput numbers are explained; whether your fsync is in the right place for
reasons the simulation doesn't model (see harness/powerloss.py for exactly what it models).
"""

from __future__ import annotations

import random
import re

import pytest

from harness import crashbox
from harness.proc import REPO
from harness.transcript import ConnectionLost, ExampleFailed, KvClient

MODES = ("none", "batch", "always")
KILL_RUNS = {"always": 30, "batch": 10}
POWER_CUTS = {"always": 12, "batch": 8}
LOADGEN_RE = re.compile(r"(load|bench)", re.IGNORECASE)
CODE_EXT = {".py", ".ts", ".js", ".mjs", ".go", ".java", ".rs", ".rb", ".kt", ".c", ".cc", ".cpp", ".sh", ".ex", ".exs", ".cs"}
SKIP = {"checks", "tools", "starters", "node_modules", ".venv", "venv", ".git", "__pycache__", "briefs"}


def test_durability_md_has_a_table_and_every_mode():
    path = REPO / "DURABILITY.md"
    assert path.exists(), "DURABILITY.md doesn't exist yet. FND-03 asks for it at the top of the repo."
    text = path.read_text(encoding="utf-8")
    headings = [l.lstrip("#").strip().lower() for l in text.splitlines() if re.match(r"^\s{0,3}#{1,6}\s", l)]
    missing = [m for m in MODES if not any(re.search(rf"\b{m}\b", h) for h in headings)]
    assert not missing, (
        f"DURABILITY.md needs a section (a heading) for each --sync mode, saying which acknowledged writes it can lose "
        f"and under which failure. No heading mentions: {', '.join(missing)}."
    )
    rows = [l for l in text.splitlines() if l.strip().startswith("|")]
    has_sep = any(re.match(r"^\s*\|?\s*:?-{3,}", l) for l in rows)
    table_rows = [r for r in rows if re.search(r"\d", r)]
    modes_in_table = [m for m in MODES if any(re.search(rf"\b{m}\b", r, re.IGNORECASE) for r in table_rows)]
    assert has_sep and len(modes_in_table) == 3, (
        "DURABILITY.md needs a Markdown table of measured write throughput, one row per mode with its numbers, e.g.\n"
        "  | Mode | Clients | Writes/s |\n  |---|---|---|\n  | none | 50 | 41,000 |\n"
        f"Found a table: {'yes' if has_sep else 'no'}; modes with numbers in it: {', '.join(modes_in_table) or 'none'}."
    )


def test_load_generator_exists():
    found = [
        p for p in REPO.rglob("*")
        if p.is_file() and p.suffix in CODE_EXT and LOADGEN_RE.search(p.name)
        and not SKIP & set(p.relative_to(REPO).parts)
    ]
    assert found, (
        "Couldn't find your load generator. FND-03 asks you to measure throughput with your own; "
        "give its file a name with `load` or `bench` in it (e.g. src/loadgen.py or bench/load.ts)."
    )


def test_templates_work(kvd, templates):
    port, prog = kvd
    rng = random.Random(3)
    client = KvClient(port, templates)
    try:
        for n in (1, 7, 300, 4096):
            key = f"tpl{n}x".encode()
            assert client.get(key) is None, f"GET of key {key.decode()}, never set, should match your get-missing template."
            value = bytes(rng.choice(crashbox.ALNUM) for _ in range(n))
            client.set(key, value)
            got = client.get(key)
            assert got == value, (
                f"SET then GET of a {n}-byte value through your templates returned {len(got or b'')} bytes.\n"
                "Check the get template shows exactly where the value comes back."
            )
    except (ExampleFailed, ConnectionLost) as e:
        pytest.fail(f"Your template examples don't work against your server:\n{e}\n\n{prog.log_tail(10)}", pytrace=False)
    finally:
        client.close()


@pytest.mark.parametrize("mode", MODES)
def test_sync_modes_survive_a_clean_restart(tmp_path, templates, mode):
    data = tmp_path / "data"
    data.mkdir()
    prog, port = crashbox.start_kvd(data, tmp_path / "kvd.log", mode, [])
    rng = random.Random(4)
    values = {f"rs{i}x".encode(): crashbox.gen_value(rng) for i in range(100)}
    try:
        c = KvClient(port, templates)
        for k, v in values.items():
            c.set(k, v)
        c.close()
    except (ExampleFailed, ConnectionLost) as e:
        pytest.fail(f"With --sync {mode}, writing failed: {e}\n\n{prog.log_tail(10)}", pytrace=False)
    finally:
        prog.stop()
    prog, port = crashbox.start_kvd(data, tmp_path / "kvd2.log", mode, [])
    try:
        c = KvClient(port, templates)
        lost = [k.decode() for k, v in values.items() if c.get(k) != v]
        c.close()
    finally:
        prog.stop()
    assert not lost, (
        f"With --sync {mode}: 100 SETs, then a normal stop (SIGTERM) and a restart on the same --data-dir. "
        f"{len(lost)} keys came back missing or wrong (first: {lost[0]}).\n"
        "Every SET must be appended to the log before it's acknowledged, and startup must replay the log."
    )


def _report(r: crashbox.Report, what: str) -> None:
    if r.problems:
        more = f"\n…and {len(r.problems) - 5} more." if len(r.problems) > 5 else ""
        pytest.fail(
            f"{what} failed ({r.acks} writes acknowledged over {r.runs} completed runs).\n"
            "Every acknowledged write must survive this crash. Look at where you ack relative to write() and fsync(),\n"
            "and at what replay does with the tail of the log.\n\n" + "\n".join(r.problems[:5]) + more,
            pytrace=False,
        )


@pytest.mark.parametrize("mode", ["always", "batch"])
def test_crashbox_kill_loses_no_acknowledged_write(tmp_path, templates, mode):
    r = crashbox.kill_runs(tmp_path, templates, mode, KILL_RUNS[mode], seed=11)
    assert r.acks > 0 or r.problems, "No write was acknowledged during the kill runs, so nothing was tested. Is kvd answering SETs?"
    _report(r, f"crashbox --kill, --sync {mode}")


@pytest.mark.parametrize("mode", ["always", "batch"])
def test_crashbox_powerloss_loses_no_acknowledged_write(tmp_path, templates, mode):
    r = crashbox.powerloss_runs(tmp_path, templates, mode, POWER_CUTS[mode], seed=12)
    if isinstance(r, str):
        pytest.skip(r)
    _report(r, f"crashbox --powerloss, --sync {mode}")
