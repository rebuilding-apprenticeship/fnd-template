# FND-01 checks

Run with `python run.py check FND-01`.

| Check | What it verifies |
|---|---|
| `test_deliverables_exist` | `PROTOCOL.md` and `DECISIONS.md` exist; at least five decisions |
| `test_examples_cover_every_command` | runnable examples for GET, SET, DEL and KEYS; at least 3 tagged `malformed` |
| `test_every_example_runs_as_written` | each example, run one after another on one server, matches exactly, with no extra output |
| `test_examples_hold_with_50_clients_at_once` | the examples hold on 50 connections at once, 20 rounds each, with unique keys |
| `test_survives_garbage_and_disconnects` | random bytes, half-sent commands and abrupt disconnects don't kill or confuse the server |

**Cannot judge:** whether the protocol design is sensible, whether malformed-input handling is complete, binary and 1 MiB values, the quality of the writing. Your reviewer covers these in the explain-back.
