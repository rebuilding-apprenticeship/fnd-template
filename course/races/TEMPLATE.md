# Race NN · <name>

> TEMPLATE: copy this file to races/01.md … races/04.md and replace every section. Delete these
> TEMPLATE: lines; the checks fail while any remain.

## The bug

One paragraph: what the program does, what should happen, what goes wrong instead.

## Interleaving

One row per step, one column per thread (or async task). Write what each one does at that step, and
the shared state after it. Mark the step where things go wrong.

| Step | Thread A | Thread B | Shared state after |
|---|---|---|---|
| 1 | reads `counter` → 41 | | counter = 41 |
| 2 | | reads `counter` → 41 | counter = 41 |
| 3 | | writes 42 | counter = 42 |
| 4 | writes 42 ← **B's increment is lost** | | counter = 42 |

## How I made it reproducible

What you did to make the bad interleaving likely (iterations, a barrier, a deliberately wide window,
switch intervals), how often it fails, and how your harness might change the timing it measures.

## The fix

The change, and the code it touches.

## Why the fix is sufficient

Not why it helps: why the bad interleaving above, and every other one, can no longer happen.
