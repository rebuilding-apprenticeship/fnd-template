# FND-10 · A cache, and its consequences

**AI policy: OFF** · ~7 hours · Competencies: C1 mental models, C3 debugging

## Why no tools here

"Add caching" is a one-line request to an agent, and it produces a cache with no stated consistency contract. Caching is a trade between freshness and load. You need to be able to say what that trade is for any cache you see.

This will feel slow and artificial, like arithmetic by hand for someone who owns a calculator. That's the point: you're building the reference model you'll use for years to judge code that agents write. Nobody checks whether you used AI. If you do, the only person who loses is you.

## Brief

This is where Ledgerlite's HTTP server appears. Put the API in [LEDGERLITE-API.md](LEDGERLITE-API.md) on your FND-07/08 HTTP server, in front of your FND-09 ledger: accounts, transfers and balances at least (history is needed by FND-11, so you may as well do it now). Same rules as FND-07: you parse HTTP yourself.

`GET /accounts/{id}/balance` is slow: it sums entries, and then waits 20 ms on purpose so the cost shows on any machine. Put an in-process LRU cache in front of it, written by you, with a size bound.

1. Choose an invalidation strategy (TTL, write-through invalidation, or versioned keys) and state the **staleness contract** in one sentence: "A balance read may be up to ___ out of date, except when ___."
2. Prevent a stampede: 500 concurrent requests for a cold key cause exactly one computation.
3. Measure the hit rate and p50/p99 latency, with and without the cache, under the provided traffic replay.

Then answer in `CACHE.md`: you are told the service will run as 3 replicas. What happens to your staleness contract?

Write the LRU yourself: no `functools.lru_cache`, no `lru-cache` package. In Python an `OrderedDict` is fine, in TypeScript a `Map` (it keeps insertion order). Think about what "size" means for memory in your language: an entry is more than its key and its number.

## The run.sh contract

```
./run.sh migrate                                                            # FND-09's, unchanged
./run.sh ledgerlite --port <n> --data-dir <dir> [--cache-capacity <n>] [--no-cache]
```

Both with `DATABASE_URL` set. The checks give each test a fresh database, run `migrate`, then start `ledgerlite` and wait up to 10 s for `GET /healthz` to answer 200. `--data-dir` is for FND-12; ignore it for now. Accept `--workers` and `--queue` too (FND-12 uses them).

| Flag | Meaning |
|---|---|
| `--cache-capacity <n>` | at most `<n>` balances in the cache. Without it, your default. |
| `--no-cache` | no cache at all: every balance read computes. The replay compares against this. |

Every request the checks send carries an `X-Client-Id` header. You can ignore it until FND-12.

### `GET /debug/cache`

The checks can't see inside your cache, so it tells them: `{"size", "capacity", "hits", "misses", "computations"}`. The exact meanings are in [LEDGERLITE-API.md](LEDGERLITE-API.md#get-debugcache-fnd-10). `computations` is the one that matters most: it counts the times the server actually summed the entries and waited its 20 ms. Keep the counters honest; they are your evidence.

## CACHE.md

Two blocks the checks read, anywhere in the file:

````
```cache-contract
max-staleness-ms = 0      # 0: a read that starts after a transfer's response sees that transfer
```
````

`max-staleness-ms` is `0` if a balance read that starts after a transfer's `201` always sees the transfer (invalidation on write, versioned keys), or your TTL in milliseconds, from 1000 to 5000, if you chose a TTL. The sentence in the brief goes next to it, in words, with the exception you found.

````
```cache-results
hit-rate = 0.50
p50-ms = 1.0
p99-ms = 30.0
no-cache-p50-ms = 25.0
no-cache-p99-ms = 40.0
```
````

The numbers above are an example, not yours. `python run.py replay` prints this block for you.

Then the 3-replica question, in its own section.

## Tools

- `python run.py replay` creates a throwaway database, starts your server twice (with the cache, then with `--no-cache`), replays the same traffic against each and prints the `cache-results` block. The traffic: 500 accounts, balance reads with a Zipfian key distribution (a few accounts get most of the reads), 2% transfers mixed in, on 16 connections, from a fixed seed. `python run.py replay --port 8080` replays against a server you started yourself; `ARGS="--ops 20000"` replays more.
- `curl` and `python run.py rawsend` work as before.

## Deliverables

- the Ledgerlite HTTP API on your server, with the cache, its size bound and stampede protection, wired into `run.sh` as `ledgerlite`
- `GET /debug/cache`
- `CACHE.md`: the staleness contract (the sentence and the `cache-contract` block), how your invalidation keeps it, your stampede protection and what happens when the one computation fails, the measurements (`cache-results`), and the 3-replica analysis
- your own tests (run by `./run.sh test`), including the stampede and staleness

## What the checks verify

Run `python run.py check FND-10`. It takes about half a minute and needs Postgres, as in FND-09. They verify:

- `CACHE.md` has the `cache-contract` block, the contract sentence ("may be up to … out of date"), a mention of replicas, and a `cache-results` block whose numbers make sense: a hit rate between 0 and 1, each p50 no larger than its p99, the cached p50 below the uncached one;
- `GET /debug/cache` has the five counters, starting at 0, with `capacity` following `--cache-capacity` and 0 under `--no-cache`;
- a cold read takes at least its 20 ms and adds one computation; five more reads add five hits and no computation; an unknown account is 404 every time; with `--no-cache`, every read computes;
- with `--cache-capacity 20`, 60 different balances read by 6 clients: the size never passes 20, ends at 20, and each balance computed once;
- with `--cache-capacity 4`, a sequence of 13 reads hits and misses exactly as an LRU would, where a hit counts as a use;
- 500 connections opened, then the same cold balance requested on all of them at once: all get the right balance, and `computations` goes up by exactly 1 (three rounds);
- after a transfer's `201`, reads of the balance respect your `max-staleness-ms`: at once for 0, within the TTL plus 250 ms for a TTL;
- the same, while 8 other clients read the same two balances non-stop during 30 transfers; afterwards the cached balances equal the sum of the entries in the database;
- under the replay (3,000 requests, as `python run.py replay` sends), the cached p50 is below the `--no-cache` p50, and the hit rate measured here is within 0.2 of the one in `CACHE.md`.

Timing checks allow 150 ms of slack, or more with `FND_TIMING_SLACK_MS=300 python run.py check FND-10` on a slow machine; say so in your pull request if you need it.

**What they can't judge:** the 3-replica analysis, whether your contract sentence names the right exception, the failure path of your stampede protection, eviction under concurrency, and your own tests. Your reviewer covers these in an async written review.

## Submitting

`python run.py submit FND-10`, then open the pull request it prints and mark FND-10 submitted on the website.
