# FND-10 checks

Run with `python run.py check FND-10` (about half a minute). They need Postgres, as in FND-09: your codespace's, or see README.md, 'Setup'. Each test gets a fresh database, migrated with `./run.sh migrate`, and starts `./run.sh ledgerlite --port <n> --data-dir <dir> [--cache-capacity <n>] [--no-cache]` on it with `DATABASE_URL` set. The checks wait for `GET /healthz` to answer 200, then watch the cache through `GET /debug/cache` (`size`, `capacity`, `hits`, `misses`, `computations`). They read the `cache-contract` and `cache-results` blocks in `CACHE.md`.

| Check | What it verifies |
|---|---|
| `test_cache_md_states_the_contract` | `CACHE.md` has a `cache-contract` block with `max-staleness-ms` = 0 or 1000–5000, the sentence "may be up to … out of date", and mentions replicas |
| `test_cache_md_has_measurements` | the `cache-results` block has the five numbers; hit rate in [0, 1]; each p50 ≤ its p99; cached p50 < uncached p50 |
| `test_debug_cache_and_capacity_flags` | the counters exist and start at 0; `capacity` is positive by default, 37 with `--cache-capacity 37`, 0 with `--no-cache` |
| `test_miss_computes_hit_does_not` | a cold read returns the right balance, takes ≥ 18 ms and adds one computation and one miss; five more reads add five hits and no computation; an unknown account is 404 `unknown_account`, twice |
| `test_no_cache_computes_every_read` | with `--no-cache`, five reads take ≥ 18 ms each and make five computations |
| `test_size_bound_holds` | `--cache-capacity 20`, 60 balances read by 6 clients while a watcher polls: size never > 20, ends at 20, 60 computations |
| `test_lru_evicts_the_least_recently_used` | `--cache-capacity 4`, 13 reads in a fixed order: each one is a hit or a computation exactly as an LRU (hits count as use) predicts |
| `test_stampede_computes_once` | 3 rounds: 500 connections opened, then the same cold balance requested on all at once; all 200 with the right balance; `computations` +1 |
| `test_reads_after_a_transfer_keep_the_contract` | 6 times: warm the cache, transfer, read until the new balance shows. Every read is the old or new balance; for 0 ms the first read after the 201 is new; for a TTL, within TTL + max(slack, 250 ms) |
| `test_contract_holds_while_reads_fill_the_cache` | 8 clients read two balances non-stop during 30 transfers; for 0 ms, each read right after a 201 is up to date; afterwards (TTL + slack later) both cached balances equal the entries' sum in SQL |
| `test_replay_cache_beats_no_cache` | the replay (`harness/replay.py`, 3,000 requests, 16 connections) against `--no-cache` and then the cache, each on its own fresh database: no errors; cached p50 < uncached p50; measured hit rate within 0.2 of `CACHE.md`'s |

The traffic replay is `course/tools/replay.py` (`python run.py replay`): 500 accounts, Zipf exponent 1.1, 98% balance reads and 2% transfers, a fixed seed. The curriculum's k6 script is replaced by this tool, so that nothing beyond `uv` is needed.

**Timing tolerances:** the 20 ms computation is checked as ≥ 18 ms. TTL contracts get TTL + max(`SLACK_MS`, 250 ms); `SLACK_MS` is 150 by default (`FND_TIMING_SLACK_MS` changes it). A 0 ms contract has no tolerance: it is about order (the read starts after the 201), not time. The latency comparison is cached p50 < uncached p50, which the 20 ms computation makes a wide margin. The process raises its open-file limit to 4096 (macOS starts at 256) so 500 connections fit; the server inherits it.

**Cannot judge:** the 3-replica analysis; whether the contract sentence names the right exception; what the stampede protection does when the one computation fails; eviction under concurrency beyond the size bound; memory accounting; the junior's own tests. That's the async written review.
