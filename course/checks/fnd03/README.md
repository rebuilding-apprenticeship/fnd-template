# FND-03 checks

Run with `python run.py check FND-03`. About a minute.

| Check | What it verifies |
|---|---|
| `test_durability_md_has_a_table_and_every_mode` | `DURABILITY.md` has a heading per `--sync` mode and a throughput table with numbers for each |
| `test_load_generator_exists` | a source file with `load` or `bench` in its name |
| `test_templates_work` | your `set`, `get` and `get-missing` templates in `PROTOCOL.md` work, for values of 1 to 4096 bytes |
| `test_sync_modes_survive_a_clean_restart` | for each mode: 100 SETs, SIGTERM, restart, all 100 are back |
| `test_crashbox_kill_loses_no_acknowledged_write` | SIGKILL during concurrent writes, restart, check: 30 runs in `always`, 10 in `batch`, zero acknowledged writes lost |
| `test_crashbox_powerloss_loses_no_acknowledged_write` | **Linux only (runs in CI).** Simulated power cuts at random instants: 12 in `always`, 8 in `batch`, zero acknowledged writes lost. Skipped on macOS and Windows, with a message. |

You can run crashbox yourself, with more runs: `python run.py crashbox --kill --runs 200 --sync always`. See `course/briefs/FND-03.md`.

**How the power-loss simulation works.** kvd runs under `strace`, which records every file syscall. crashbox replays that record to work out what a power cut at instant T could leave: file contents only up to their last fsync (sometimes with a torn tail of unsynced bytes), and new, renamed or deleted names only if their directory was fsynced afterwards. `course/checks/harness/powerloss.py` lists exactly what it does and doesn't model.

**Cannot judge:** whether your loss windows in `DURABILITY.md` are right (especially for `none`), whether the numbers are explained, reordering behaviour of real disks beyond the model above. Your reviewer covers these in the explain-back.
