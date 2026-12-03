# FND-02 checks

Run with `python run.py check FND-02`.

| Check | What it verifies |
|---|---|
| `test_suite_passes` | `./run.sh test` runs your suite and exits 0 |
| `test_suite_runs_in_under_30_seconds` | the suite finishes in under 30 s |
| `test_suite_is_not_flaky` | the suite passes 5 runs in a row |
| `test_tests_say_what_bug_they_catch` | at least 8 `catches:` comments in files under `tests/` or `test/` |
| `test_testplan_has_the_three_sections` | `TESTPLAN.md` has sections for what you tested, what you deliberately didn't (and why), and three likely bugs |

**Cannot judge:** whether each `catches:` comment matches what its assertion checks, whether tests are at the right level (parser vs integration), whether your concurrency test could ever fail, or whether the "not tested" reasoning is sound. The mutation run is done by hand after you submit: the website shows you the mutant list. Your reviewer covers the rest.
