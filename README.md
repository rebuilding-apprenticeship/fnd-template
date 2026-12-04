# Fundamentals (FND)

Weeks 1–8. You build a small service from nothing, with the tools switched off: a key-value store, its durability and crash recovery, a worker pool, races, raw HTTP, timeouts, SQL transactions, a cache, a CLI client. At the end they come together as **Ledgerlite**, a tiny double-entry ledger service (FND-12).

This is one repository for the whole track. Each exercise is a branch that you open as a pull request for review.

## Setup (once)

**Use a codespace.** On your repository's GitHub page choose **Code → Codespaces → Create codespace on main**. It opens VS Code in your browser with everything installed: Python, Node 22, uv, Postgres 16 and the checks' tools. It works the same on any laptop, including Windows. When it's ready, run `python run.py doctor` in its terminal to confirm. Codespaces stop after 30 idle minutes and keep your work; reopen yours from the same menu.

**Or work on your own machine** (macOS or Linux; on Windows, use the codespace or [WSL](https://learn.microsoft.com/windows/wsl/install), because this track is about processes, signals and crashes, which work differently on Windows):

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/), Python 3.11+, and Node 22+ if you'll write TypeScript. Any language works if `run.sh` can start it.
2. **Postgres 16**, needed from FND-09 on. The checks log in as `postgres` with password `postgres` on localhost:5432 and make a throwaway database per test.
   - **macOS:** `brew install postgresql@16 && brew services start postgresql@16`, then create the login: `$(brew --prefix postgresql@16)/bin/psql postgres -c "create role postgres superuser login password 'postgres'"`
   - **Linux (Ubuntu, also WSL):** `sudo apt install postgresql`, then `sudo -u postgres psql -c "alter user postgres password 'postgres'"`
   - **Already have a Postgres?** Set `CHECKS_PG_URL=postgresql://user:password@host:5432/postgres` to a role that can create databases.
3. Run:

   ```
   python run.py setup
   npm install                # TypeScript only (skip it for Python): lets your editor know Node's modules
   python run.py doctor       # says exactly what's missing, if anything
   python run.py hooks        # optional: run the exercise's checks before each commit
   ```

On macOS, if `python` isn't found, use `python3`.

## Working on an exercise

```
python run.py start FND-01                    # creates branch fnd-01 and points you at course/briefs/FND-01.md
python run.py start FND-01 --lang python      # same, and copies a minimal starter into src/ (or --lang typescript)
python run.py check                           # run the checks of the exercise you're on
python run.py submit                          # commit, push, and print the pull-request link
python run.py crashbox --kill --runs 200      # FND-03 on: crash-test your kvd (see course/briefs/FND-03.md)
python run.py rawsend course/malformed/04-missing-host.http --port 8080   # FND-07: send raw bytes, see the reply
python run.py chaos --port 8080 --prefix c.   # FND-08: misbehaving report requests
python run.py twosession anomalies/1-naive.sql   # FND-09: step through two Postgres sessions
python run.py replay                          # FND-10: replay balance traffic, with and without your cache
python run.py flaky --upstream 8080           # FND-11: a fault-injecting proxy on port 9000
```

## Where your work goes

| Yours to write and edit | |
|---|---|
| `src/` | your code: `kvd` and everything after it. `python run.py start FND-01 --lang python` puts a starter here |
| `run.sh` | how the checks start your programs: as you reach each one, replace its `not_set_up` line with the `exec` line for your language |
| `PROTOCOL.md`, `DECISIONS.md` and each exercise's other write-ups | at the top of the repository, next to this README (FND-06's go in `races/`) |
| `tests/` | your own tests (from FND-02) |

| Leave alone | |
|---|---|
| `course/` | the programme's part: the briefs, the checks and their tools, and the starters. `start --lang` copies a starter into `src/`; edit that copy, not the original. If something here looks wrong, ask; don't change it |
| `run.py`, `.programme/`, `.exercises` | the commands, what `python run.py update` uses, and the list of exercises you've started (`start` and `submit` keep it) |

`python run.py` on its own lists every command. The checks never read your code. They start your programs through `run.sh` and talk to them over sockets, files and signals, so edit `run.sh` as each exercise asks.

## Keeping up to date

Now and then the programme fixes a check or clarifies a brief. `python run.py doctor` tells you when there's something new, and `python run.py update` brings it in: it changes only files you haven't touched, commits the update on `main`, and merges it into the branch you're on. Your code and write-ups are never changed; if a file you've edited also changed in the programme, it's left alone and listed. `python run.py update --dry-run` shows what it would do.

## Exercises

| Week | Exercise | Brief |
|---|---|---|
| 1 | FND-01 · A key-value store in memory | [course/briefs/FND-01.md](course/briefs/FND-01.md) |
| 1 | FND-02 · Testing the store by hand | [course/briefs/FND-02.md](course/briefs/FND-02.md) |
| 2 | FND-03 · Making it durable: an append-only log | [course/briefs/FND-03.md](course/briefs/FND-03.md) |
| 3 | FND-04 · Crash recovery, checksums and compaction | [course/briefs/FND-04.md](course/briefs/FND-04.md) |
| 4 | FND-05 · A bounded worker pool | [course/briefs/FND-05.md](course/briefs/FND-05.md) |
| 4 | FND-06 · Races by hand: produce, observe, fix | [course/briefs/FND-06.md](course/briefs/FND-06.md) |
| 5 | FND-07 · HTTP from a raw socket | [course/briefs/FND-07.md](course/briefs/FND-07.md) |
| 6 | FND-08 · Timeouts, deadlines and cancellation | [course/briefs/FND-08.md](course/briefs/FND-08.md) |
| 7 | FND-09 · Schema, transactions and isolation anomalies | [course/briefs/FND-09.md](course/briefs/FND-09.md) |
| 7 | FND-10 · A cache, and its consequences | [course/briefs/FND-10.md](course/briefs/FND-10.md) |
| 7 | FND-11 · A CLI client with retries and idempotency | [course/briefs/FND-11.md](course/briefs/FND-11.md) |
| 8 | FND-12 ★ · Ledgerlite: the capstone (gate) | [course/briefs/FND-12.md](course/briefs/FND-12.md) |

## The rules, briefly

- **AI is off for this whole track.** Nobody checks. The track exists to build the mental model you'll later use to judge code that agents write, and using an agent here skips exactly that.
- **The checks are the floor, not the grade.** Each brief says what the checks can't judge. Your reviewer covers it, mostly by asking you questions.
- **Don't edit `course/`.** If you think a check is wrong, say so in your pull request, or use **Flag** on the exercise page of the website.
