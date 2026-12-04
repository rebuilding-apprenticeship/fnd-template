"""FND-01 · A key-value store in memory.

What these checks verify, from outside, in any language:
  1. PROTOCOL.md has runnable examples for GET, SET, DEL and KEYS, and at least three of malformed input.
  2. Every example runs exactly as written, one after another, on one server.
  3. The examples still hold on 50 connections at once, 20 times each, with different keys per run.
  4. The server survives garbage, half-sent commands and clients that disconnect, and still answers.

What they cannot judge (your reviewer will): whether the protocol design is sensible, whether your
malformed-input handling is complete, binary and 1 MiB values, and the quality of PROTOCOL.md and
DECISIONS.md.
"""

from __future__ import annotations

import os
import random
import socket
import threading

import pytest

from harness.proc import REPO
from harness.transcript import Conn, ExampleFailed, parse, run_example

REQUIRED_COMMANDS = {"GET", "SET", "DEL", "KEYS"}
CLIENTS = 50
ROUNDS = 20


def _examples(protocol_md):
    try:
        examples = parse(protocol_md)
    except ExampleFailed as e:
        pytest.fail(str(e), pytrace=False)
    if not examples:
        pytest.fail(
            "PROTOCOL.md has no ```kv-example blocks, so there's nothing the checks can run.\n"
            "See course/briefs/FND-01.md, 'Writing examples the checks can run'.",
            pytrace=False,
        )
    return examples


def test_deliverables_exist():
    missing = [f for f in ("PROTOCOL.md", "DECISIONS.md") if not (REPO / f).exists()]
    assert not missing, f"Missing deliverables at the top of the repo: {', '.join(missing)}"
    decisions = (REPO / "DECISIONS.md").read_text(encoding="utf-8")
    entries = [l for l in decisions.splitlines() if l.lstrip().startswith(("-", "*", "1", "2", "3", "4", "5", "6", "7", "8", "9", "#"))]
    assert len(entries) >= 5, (
        "DECISIONS.md should list at least five decisions, each with the alternative you rejected. "
        f"It has {len(entries)} list items or headings."
    )


def test_examples_cover_every_command(protocol_md):
    examples = _examples(protocol_md)
    seen = set().union(*(e.commands() for e in examples if not e.malformed))
    missing = REQUIRED_COMMANDS - seen
    assert not missing, (
        f"PROTOCOL.md has no runnable example that uses: {', '.join(sorted(missing))}.\n"
        "Write at least one ```kv-example block for every command."
    )
    malformed = [e for e in examples if e.malformed]
    assert len(malformed) >= 3, (
        f"PROTOCOL.md has {len(malformed)} examples tagged `malformed`; FND-01 asks for at least 3.\n"
        "Tag a block like this: ```kv-example malformed"
    )


def test_every_example_runs_as_written(protocol_md, kvd):
    port, prog = kvd
    failures = []
    for ex in _examples(protocol_md):
        try:
            run_example(ex, port, run_id=f"s{ex.index}")
        except (ExampleFailed, OSError) as e:
            failures.append(str(e))
        if not prog.alive:
            pytest.fail(f"The server exited while running {ex.label()}.\n\nIts last output:\n{prog.log_tail()}", pytrace=False)
    assert not failures, "Some examples didn't match the server:\n\n" + "\n\n".join(failures)


def test_examples_hold_with_50_clients_at_once(protocol_md, kvd):
    port, prog = kvd
    examples = [e for e in _examples(protocol_md) if not e.malformed]
    errors: list[str] = []
    lock = threading.Lock()
    start = threading.Barrier(CLIENTS)

    def client(n: int) -> None:
        start.wait()
        conn = None
        try:
            conn = Conn(port)  # one connection per client, reused across rounds, like a real client
            for r in range(ROUNDS):
                for ex in examples:
                    conn = run_example(ex, port, run_id=f"c{n:02d}r{r:02d}e{ex.index}", check_extra=False, conn=conn)
        except (ExampleFailed, OSError) as e:
            with lock:
                errors.append(f"client {n}: {e}")
        finally:
            if conn:
                conn.close()

    threads = [threading.Thread(target=client, args=(i,)) for i in range(CLIENTS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert prog.alive, f"The server exited under concurrent load.\n\nIts last output:\n{prog.log_tail()}"
    assert not errors, (
        f"{len(errors)} of {CLIENTS} clients saw a wrong answer when running your examples concurrently "
        "(every client uses different keys, so the answers should be the same as when run alone).\n"
        "If an example uses a fixed key instead of {k1}…{k9}, clients will collide: use placeholders.\n\n"
        + "\n\n".join(errors[:3])
    )


def test_survives_garbage_and_disconnects(protocol_md, kvd):
    port, prog = kvd
    rng = random.Random(7)
    for i in range(10):
        with socket.create_connection(("127.0.0.1", port), timeout=2) as s:
            if i % 3 == 0:
                s.sendall(bytes(rng.getrandbits(8) for _ in range(64 * 1024)))
            elif i % 3 == 1:
                s.sendall(b"SET half")  # a command cut off mid-way
            else:
                s.sendall(os.urandom(512) + b"\n" * 5)
    assert prog.alive, f"The server exited after receiving garbage or a half-sent command.\n\nIts last output:\n{prog.log_tail()}"
    first = next((e for e in _examples(protocol_md) if not e.malformed), None)
    if first:
        try:
            run_example(first, port, run_id="after-garbage")
        except (ExampleFailed, OSError) as e:
            pytest.fail(f"After the garbage, the server stopped answering correctly:\n{e}", pytrace=False)
