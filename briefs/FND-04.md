# FND-04 · Crash recovery, checksums and compaction

**AI policy: OFF** · ~10 hours · Competencies: C1 mental models, C3 verification, C6 communication

## Why no tools here

A log that only grows is half a storage engine. The other half is the operations that change files while the system is running: compaction, snapshots, renames. These are where real data-loss bugs live. Building one by hand teaches the model you will use for the rest of your career: *at every instant, if the machine dies right now, what is on disk, and can I recover from it?*

Nobody checks whether you used AI. If you do, the only person who loses is you.

## Brief

Turn your log into a proper write-ahead log:

1. Each record has a length prefix and a CRC32 checksum. On replay, a corrupt or torn record at the tail is discarded and logged. A corrupt record in the *middle* stops startup with a clear error.
2. Add compaction: when the log exceeds a size threshold, write a snapshot of the current map and start a new log segment. Old segments are deleted only when it is safe.
3. Compaction must not block reads, and must block writes for no more than 50 ms.

Write `RECOVERY.md`: a numbered list of every step of compaction. For each step, state what is on disk if the process dies immediately after it, and how startup recovers.

## How the checks start your server

```
./run.sh kvd --port <n> --data-dir <dir> --sync none|batch|always --compact-threshold-bytes <n>
```

`--compact-threshold-bytes` is the log size at which compaction starts. The checks set it as low as 16 KiB, so compaction runs constantly, and as high as 1 GiB, so it never does. Pick your own default.

"Fails loudly" means: print what is wrong and where (file, offset) and exit with a non-zero code, without accepting connections.

## Probe points

`crashbox` gains `--at <probe>`: it kills kvd at a point you name in your code. The contract, for any language:

- At each interesting point (each step of compaction, at least), call `probe("<name>")`.
- If the environment variable `CRASHBOX_PROBE` equals the name, the probe writes `PROBE <name>` and a newline to stderr, then kills its own process with SIGKILL. No cleanup, no flushing, no `finally`.
- It must not let your code take one more step. A signal sent to your own process can take a moment to land, especially from a thread, so block after sending it.
- List every probe name in `probes.txt`, one per line (`#` starts a comment). Names use letters, digits and `_ . : -`.

Python:

```python
import os, signal, time

def probe(name: str) -> None:
    if os.environ.get("CRASHBOX_PROBE") == name:
        os.write(2, f"PROBE {name}\n".encode())
        os.kill(os.getpid(), signal.SIGKILL)
        while True:
            time.sleep(1)
```

TypeScript:

```ts
import fs from "node:fs";

export function probe(name: string): void {
  if (process.env.CRASHBOX_PROBE === name) {
    fs.writeSync(2, `PROBE ${name}\n`);
    process.kill(process.pid, "SIGKILL");
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0); // block until the signal lands
  }
}
```

Try one yourself: `python run.py crashbox --at <name> --compact-threshold-bytes 65536`.

## Where your log lives: `storage.toml`

The corruption checks damage your log on purpose, so they need to find it. Add `storage.toml` at the top of the repo:

```toml
# Where kvd's write-ahead log segments live, as a glob relative to --data-dir.
log_glob = "wal-*.log"
```

To find a record, the checks search those files for a value they wrote, and change one byte inside it to another letter. A checksum notices; nothing else does. So store values as raw bytes in the log. If your design can't, say so in your pull request.

## Deliverables

- the WAL with length prefixes and CRC32 checksums
- compaction, triggered by `--compact-threshold-bytes`
- probe points at each step of compaction, listed in `probes.txt`
- `storage.toml`
- `RECOVERY.md`: a numbered list (or a table whose first column is the step number) of every compaction step
- tests that kill at each probe and check recovery, in your own suite, with `catches:` comments

## What the checks verify

Run `python run.py check FND-04`. The checks:

1. look for `RECOVERY.md` with numbered steps, at least 3 probes in `probes.txt`, and `log_glob` in `storage.toml`;
2. write 60 records with `--sync always`, then change one byte in the middle record: kvd must exit non-zero without accepting connections;
3. change one byte in the last record, or cut the file off halfway through it: kvd must start, every earlier record must be there, the damaged value must never come back, and a new SET must survive one more restart (so the damaged tail has to be removed from the file, not just skipped);
4. for every probe in `probes.txt`: run writes with `CRASHBOX_PROBE` set until kvd kills itself there, restart it, and check that no acknowledged write is lost. A probe that never fires within 15 s, under writes with `--compact-threshold-bytes 65536`, is a failure;
5. 25 SIGKILLs at random moments under load, with compaction running all the time;
6. that compaction keeps the data directory small;
7. time every SET and GET while compaction runs over and over on ~64 MB of data. The brief says 50 ms. Machines are noisy, so the check allows 100 ms and forgives 2 slow operations.

The curriculum asks for 500 random kills. That doesn't fit in two minutes, so the checks run 25. Run more yourself: `python run.py crashbox --kill --runs 500 --compact-threshold-bytes 16384`.

**What they can't judge:** whether `RECOVERY.md` covers every step and matches your code, whether you have a probe at every step, and recovery paths these runs don't happen to hit. Your reviewer picks two steps of `RECOVERY.md` at random and asks you to prove them from the code, in a 30-minute explain-back.

## Submitting

`python run.py submit FND-04`, then open the pull request it prints and mark FND-04 submitted on the website.
