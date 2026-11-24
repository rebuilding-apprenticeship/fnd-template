# FND-04 checks

Run with `python run.py check FND-04`. About a minute.

| Check | What it verifies |
|---|---|
| `test_deliverables` | `RECOVERY.md` has numbered steps; `probes.txt` names at least 3 probes; `storage.toml` has `log_glob` |
| `test_corruption_in_the_middle_stops_startup` | one byte changed inside a record in the middle of the log: kvd exits non-zero and never accepts connections |
| `test_corrupt_last_record_is_discarded` | one byte changed inside the last record: kvd starts, everything before it is there, the damaged value is never returned, and a new SET survives another restart |
| `test_truncated_last_record_is_discarded` | the log cut off halfway through its last record: same as above |
| `test_kill_at_every_probe` | for each probe in `probes.txt`: run writes with `CRASHBOX_PROBE=<name>` until kvd kills itself there, restart, zero acknowledged writes lost |
| `test_random_kills_during_compaction` | 25 SIGKILLs at random moments under load, with `--compact-threshold-bytes 16384` so compaction runs all the time |
| `test_compaction_bounds_disk_use` | overwriting 200 keys 20 times keeps the data directory small |
| `test_compaction_pauses_are_short` | with ~64 MB of data and compaction running over and over, a client times every SET and GET |

**About the pause measurement.** The brief says 50 ms. Laptops and CI machines are noisy, so the check allows 100 ms and forgives 2 slow operations over the whole run. On a fast laptop SSD a stop-the-world compaction of 64 MB can still finish under 100 ms, so passing locally proves less than passing in CI. Run `pytest -s` to see p50, p99 and the maximum.

**How corruption finds your records.** Your log format is yours, so the checks search your log files (`log_glob` in `storage.toml`) for a value they wrote and change one byte inside it, to another letter. That needs values stored as raw bytes. If yours aren't, say so in your pull request.

**Cannot judge:** whether `RECOVERY.md` covers every step and matches the code, whether there's a probe at every step, and recovery paths these runs don't happen to hit. The reviewer picks two steps of `RECOVERY.md` and asks you to prove them from the code.
