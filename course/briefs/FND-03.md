# FND-03 · Making it durable: an append-only log

**AI policy: OFF** · ~8 hours · Competencies: C1 mental models, C3 verification

## Why no tools here

"Saved" is one of the most dangerous words in software. Between your `write()` and the disk there are user-space buffers, the kernel page cache, the device cache, and a filesystem with its own opinions. Generated storage code very often skips `fsync`, or calls it on the file and not the directory, and it passes every test anyone writes, until the power goes out. You need to have been bitten by this yourself to look for it.

Nobody checks whether you used AI. If you do, the only person who loses is you.

## Brief

Make `kvd` durable. Every `SET` and `DEL` must be appended to a log file before the server acknowledges it. On startup, replay the log to rebuild the map.

Add a `--sync` flag with three modes: `none`, `batch` (fsync at most every 10 ms, acking only after the fsync that covers your write), and `always`. Measure write throughput for each mode with your own load generator and record the results in `DURABILITY.md`.

In `DURABILITY.md`, explain for each mode exactly which acknowledged writes can be lost, and under what failure (process crash, kernel panic, power loss).

## How the checks start your server

```
./run.sh kvd --port <n> --data-dir <dir> --sync none|batch|always
```

Keep everything kvd stores inside `--data-dir`. The checks stop kvd, sometimes with SIGKILL, and start it again with the same `--data-dir`.

## Teaching the checks to SET and GET

From now on the checks write and read their own keys, thousands of them, to crash-test your server. They still don't know your protocol, so you teach them with three **template examples** in `PROTOCOL.md`. They look like `kv-example` blocks, with a tag, and they aren't run as written:

````
```kv-example set
> SET {k1} {len:v}
> {v}
< OK
```

```kv-example get
> GET {k1}
< VALUE {len:v}
< {v}
```

```kv-example get-missing
> GET {k1}
< NOT_FOUND
```
````

- `{k1}` is the key, `{v}` the value, `{len:v}` the value's length in bytes. Values are ASCII letters and digits, 1 to 4096 bytes.
- `set` must send `{v}`. It counts as **acknowledged** once every `<` line has matched.
- `get` must show where the value comes back, in a `< ` line containing `{v}`.
- `get` and `get-missing` must send exactly the same thing. The checks tell the two apart by the reply.
- In `get` and `get-missing`, everything after the first `<` line must be `<` or `<~` lines.

Write these for your own protocol, of course. The example above is just one protocol.

## crashbox

The curriculum's sandbox ships `crashbox`, which crashes your server on purpose. Here it's `course/tools/crashbox.py`:

```
python run.py crashbox --kill --runs 200 --sync always
python run.py crashbox --powerloss --cuts 50 --sync batch     # Linux only
```

- `--kill` runs concurrent writers, SIGKILLs kvd at a random moment, restarts it and checks that every acknowledged write is there. A key may hold its last acknowledged value, or a later value whose SET was sent but not yet acknowledged. Anything else, including "missing", is a lost write.
- `--powerloss` runs kvd under `strace`, which records every file syscall. Then crashbox works out what a power cut at a random instant could leave on disk: file contents only up to their last fsync (sometimes with a torn tail of unsynced bytes), and new, renamed or deleted file names only if their directory was fsynced afterwards. It starts kvd on that directory and checks again. It needs Linux and `strace`, so on macOS it says so and skips. CI runs it on every push. `course/checks/harness/powerloss.py` lists exactly what it models and what it doesn't.

## Deliverables

- the log implementation, with `--sync none|batch|always`
- your load generator, in a file with `load` or `bench` in its name (e.g. `src/loadgen.py`, `bench/load.ts`). Use many connections: one client can't show what `batch` is for.
- `DURABILITY.md`: a Markdown table of throughput for each mode, and one section per mode (a heading naming it) on what can be lost, under which failure
- the `set`, `get` and `get-missing` templates in `PROTOCOL.md`
- new tests in your suite, with `catches:` comments (`./run.sh test` must still pass)

## What the checks verify

Run `python run.py check FND-03`. The checks:

1. look for `DURABILITY.md`: a heading per mode, and a table with numbers for each mode;
2. look for your load generator file;
3. try your templates, with values from 1 to 4096 bytes;
4. for each mode: 100 SETs, a normal stop (SIGTERM), a restart, and all 100 are back;
5. `crashbox --kill`: 30 runs in `always` and 10 in `batch`, with zero acknowledged writes lost;
6. `crashbox --powerloss` (Linux only): 12 power cuts in `always` and 8 in `batch`, with zero acknowledged writes lost. `batch` acks only after the covering fsync, so it shouldn't lose acknowledged writes either.

The curriculum asks for 200 runs of each. That doesn't fit in two minutes, so the checks run fewer. Run more yourself with `python run.py crashbox`.

**What they can't judge:** whether your loss windows in `DURABILITY.md` are right, above all for `none`; whether your throughput numbers are explained, not just reported; and anything about real disks that the power-loss model doesn't cover. Your reviewer covers those in a 25-minute explain-back, starting from your log-append function.

## Submitting

`python run.py submit FND-03`, then open the pull request it prints and mark FND-03 submitted on the website.
