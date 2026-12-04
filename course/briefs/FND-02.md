# FND-02 · Testing the store by hand

**AI policy: OFF** · ~5 hours · Competencies: C3 verification, C1 mental models

## Why no tools here

An agent will write you two hundred tests in a minute. Most will assert that the code does what the code does. Writing tests by hand forces the question that matters: *what bug is this test for?* You will write fewer tests, and each one will have a reason.

Nobody checks whether you used AI. If you do, the only person who loses is you.

## Brief

Write a test suite for `kvd`. Every test must have a one-line comment that names the bug it would catch, e.g. `# catches: DEL of a missing key returning an error instead of 0`.

Your suite must include:

- unit tests for the parser, separate from the network;
- integration tests that start a real server on a random port;
- at least one test with more than one client at once;
- at least one test for malformed input from your `PROTOCOL.md`.

Then write `TESTPLAN.md`: what you tested, what you deliberately did *not* test and why, and the three bugs you think are most likely still hiding.

Use your language's standard test runner only: `pytest` or `unittest` for Python, `node:test` for TypeScript (JUnit 5, `go test` and so on for others). No property-testing libraries in this exercise.

## How the checks run your tests

In `run.sh`'s `test)` case, replace `not_set_up` with one `exec` line, so that this runs your whole suite and exits 0 when it passes:

```
./run.sh test
```

Your suite starts its own server, on a port it picks (bind to port 0, or ask the OS for a free one). The checks don't start kvd for you here. Put the tests in `tests/` or `test/` at the top of the repo.

For example:

```
#   Python:     exec python3 -m pytest -q tests
#   TypeScript: exec node --experimental-strip-types --test tests/*.test.ts
```

In a codespace, `python3` has `pytest` (setup installs it). On your own machine, install it (`python3 -m pip install --user pytest`, or a virtualenv), or use `unittest`, which needs nothing: `exec python3 -m unittest discover -s tests`.

## Deliverables

- the test suite, under `tests/` or `test/`, wired into `run.sh`
- `TESTPLAN.md`, with three sections: what you tested; what you deliberately did not test, and why; the three bugs you think are most likely still hiding (as a list)

## What the checks verify

Run `python run.py check FND-02`. The checks:

1. run `./run.sh test` and expect exit code 0;
2. expect it to finish in under 30 seconds;
3. run it 4 more times: it must pass every time (a flaky test is a bug in the test);
4. count `catches:` comments in files under `tests/` or `test/`: at least 8;
5. look for the three sections in `TESTPLAN.md`, by their headings (`## What I tested`, `## What I did not test`, `## Bugs I think are still hiding`, or similar), each with text under it, and at least three list items under the bugs heading.

**What they can't judge:** whether your `catches:` comments are honest (does the assertion actually check that?), whether each test is at the right level, whether your concurrency test could ever fail, and whether the "not tested" reasoning is sound. Your reviewer covers those.

## After you submit: the mutants

In the curriculum a platform mutates your code automatically. Here you do it yourself. When you mark FND-02 submitted on the website, it shows you a list of 15 mutants: small, deliberate bugs, described so you can apply each one to your own `kvd` by hand. You apply each, run your suite, and record which ones it kills. Predict before you look at results. The instructions come with the list.

## Submitting

`python run.py submit FND-02`, then open the pull request it prints and mark FND-02 submitted on the website. Apply the mutants, and add your results table to the pull request description.
