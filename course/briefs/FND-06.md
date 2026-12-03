# FND-06 · Races by hand: produce, observe, fix

**AI policy: OFF** · ~8 hours · Competencies: C1 mental models, C3 debugging, C6 communication

## Why no tools here

Someone who has never written a concurrent program by hand will not see the race condition in one an agent has written. You will write four races on purpose, make each one happen reliably, explain it with a precise interleaving, and fix it. The interleaving diagram is the mental model. Once you can draw one, you can find one.

This will feel slow and artificial, like arithmetic by hand for someone who owns a calculator. That's the point: you're building the reference model you'll use for years to judge code that agents write. Nobody checks whether you used AI. If you do, the only person who loses is you.

## Brief

Write four small programs, each demonstrating a different concurrency bug. Make each one *fail reliably* (in at least 1 in 20 runs), and write the fix behind a `--fixed` flag.

1. **Lost update:** two workers incrementing a shared counter.
2. **Check-then-act:** "if key not in cache, compute and insert," with an expensive compute that must run only once.
3. **Deadlock:** two resources locked in different orders.
4. **A race in your own `kvd` or `WorkerPool`.** Find one, or explain convincingly why none remains. Introducing one on purpose earns no credit.

For each, write `races/NN.md` from `course/races/TEMPLATE.md`: an interleaving table (time steps × threads) that produces the bug, how you made it reproducible, the fix, and why the fix is *sufficient* (not just why it helps).

Language notes:

- *Python:* lost updates are real with `+=` on shared values across threads. `sys.setswitchinterval` raises the rate. If yours never fails, that isn't proof it can't: find out exactly when CPython switches threads.
- *TypeScript:* there is one thread, so races happen between `await` points. #1 becomes read, `await`, write (against your `kvd`, or something that awaits like it). #3 is two async mutexes, which you write yourself.

## How the checks run your races

Edit `run.sh` so that this runs race *n*:

```
./run.sh race <1-4> [--fixed]
```

| Exit code | Meaning |
|---|---|
| 0 | the run behaved correctly |
| 1 | the bug showed. Print **one line on stdout** saying what went wrong, e.g. `counter is 1873, expected 2000` |
| 2 | there is no program for this race (yet) |

Anything else, or exit 1 with nothing on stdout (an uncaught exception, say), counts as a crash.

**The deadlock must detect itself.** A deadlocked program never exits by itself, so give #3 a deadline: if the work hasn't finished after, say, 1 second, print which thread holds which lock and exit 1. The checks kill any run after 6 seconds and count a hang as "the bug showed", but that is a backstop, not the contract. In Python a stuck thread can't be released, so leave with `os._exit(1)`.

For #4, if you found a race, give it a program like the others. If you are arguing that none remains, let `./run.sh race 4` exit 2.

## Deliverables

- the programs for races 1–3 (and 4, if you found one), each with `--fixed`, wired into `run.sh`
- `races/01.md` … `races/04.md`
- a reproduction harness in `races/`, named `repro…` (e.g. `races/repro.sh`): a script that runs a race many times and counts how often the bug shows. Use it to make your reproduction deliberate, and say in each write-up how it affects the timing it measures.

## What the checks verify

Run `python run.py check FND-06`. The checks:

1. run races 1–3 40 times each without `--fixed` and expect the bug in at least 2 runs (1 in 20), then 100 times with `--fixed` and expect it in none. They run several copies at once, so your reproduction shouldn't depend on an idle machine. (The curriculum says 100 and 1,000 runs; this is scaled down to finish in a couple of minutes. Run your own harness for longer.)
2. do the same for race 4, if `./run.sh race 4` is set up;
3. check that `races/01.md` … `04.md` exist, contain an interleaving table (a Markdown table), and have headings for reproduction, the fix and why the fix is sufficient. A `04.md` with no program may instead argue under a heading like `## Why no race remains`;
4. check that your reproduction script exists.

**What they can't judge:** whether your interleaving tables are correct, whether each fix is minimal and the sufficiency argument holds, and whether #4 is a real race. That is the core of this exercise, and your reviewer covers it in a 30-minute explain-back where you draw the interleaving for #2 live. There is no race detector for Python or TypeScript, so the curriculum's race-detector check doesn't apply here.

## Submitting

`python run.py submit FND-06`, then open the pull request it prints and mark FND-06 submitted on the website.
