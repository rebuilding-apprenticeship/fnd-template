# FND-06 checks

Run with `python run.py check FND-06` (under a minute). They run `./run.sh race <n> [--fixed]`: exit 0 = behaved, exit 1 with a line on stdout = the bug showed, exit 2 = not set up, anything else = crash. Runs that take longer than 6 s are killed and counted as hangs.

| Check | What it verifies |
|---|---|
| `test_race_reproduces_and_fix_holds[1-3]` | without `--fixed`, the bug shows in at least 2 of 40 runs (a hang counts); with `--fixed`, 100 runs all exit 0 |
| `test_race_4_program_if_any` | the same, if `./run.sh race 4` is set up; skipped otherwise |
| `test_writeup[1-3]` | `races/0N.md` exists, has no template instructions left, has a Markdown table and headings for reproduction, the fix and why it is sufficient |
| `test_writeup_4` | `races/04.md` has the same, or (with no program for race 4) argues under a heading such as "Why no race remains" |
| `test_reproduction_script` | `races/repro…` exists |

The run counts are scaled down from the curriculum's 100 and 1,000 to keep the checks under two minutes. Several runs go at once.

**Cannot judge:** whether the interleaving tables are correct, whether the fixes are minimal and the sufficiency arguments hold, whether #4 is a real race. That's the explain-back. There's no race detector for Python or TypeScript, so that check from the curriculum doesn't apply.
