"""Fundamentals (FND): every command for this repository. Run `python run.py` to see them.

Needs only Python 3.11+ to start; the checks' own tools are installed by uv (`python run.py setup`).
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
COURSE = REPO / "course"  # the programme's briefs, checks, tools and starters
TRACK = "FND"
PG_URL = os.environ.get("CHECKS_PG_URL", "postgresql://postgres:postgres@localhost:5432/postgres")

TOOLS = {  # python run.py <tool> [args…] runs course/tools/<tool>.py with the checks' Python
    "crashbox": "FND-03 on: crash-test your kvd, e.g. --kill --runs 200",
    "workload": "FND-05: run the prediction workload through your pool-driver",
    "rawsend": "FND-07: send a raw request file to your server, e.g. course/malformed/04-missing-host.http --port 8080",
    "chaos": "FND-08: misbehaving report requests, e.g. --port 8080 --prefix c.",
    "twosession": "FND-09: step through two Postgres sessions, e.g. anomalies/1-naive.sql",
    "replay": "FND-10: replay balance traffic, with and without your cache",
    "flaky": "FND-11: a fault-injecting proxy on port 9000, e.g. --upstream 8080",
}

HELP = f"""Usage: python run.py <command>

  setup                      install the checks' tools (needs uv)
  doctor                     check that everything this track needs is installed and running
  update                     bring the programme's files up to date (never touches your work)
  start FND-01 [--lang python|typescript]
                             start an exercise: creates its branch, prints the brief,
                             and with --lang copies a minimal starter into src/ (first time only)
  check [FND-01]             run an exercise's checks (default: the exercise of the current branch)
  check-all                  run the checks of every exercise you've started
  hooks                      run the current exercise's checks before each commit
  submit [FND-01]            commit, push and print the review pull-request link

""" + "\n".join(f"  {name:<26} {what}" for name, what in TOOLS.items())


def say(msg: str) -> None:
    print(msg, flush=True)


def fail(msg: str) -> int:
    print(msg, file=sys.stderr)
    return 1


def uv() -> str:
    found = shutil.which("uv")
    if not found:
        sys.exit("uv is not installed. Install it: https://docs.astral.sh/uv/getting-started/installation/\n"
                 "Then run: python run.py setup")
    return found


def in_checks(*args: str) -> int:
    """Run a command with the checks' Python environment."""
    return subprocess.call([uv(), "run", "--project", "course/checks", "--quiet", *args], cwd=REPO)


def git(*args: str, check: bool = True) -> str:
    res = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True)
    if check and res.returncode != 0:
        sys.exit(f"git {' '.join(args)} failed:\n{res.stderr.strip()}")
    return res.stdout.strip()


def exercise(arg: str | None) -> str:
    """FND-01 from 'FND-01', 'fnd-01', '01' or '1'; with no argument, from the current branch."""
    if arg is None:
        branch = git("rev-parse", "--abbrev-ref", "HEAD", check=False)
        if not re.fullmatch(r"fnd-\d\d", branch):
            sys.exit(f"Say which exercise, e.g. python run.py check FND-01 (you're on branch '{branch}').")
        arg = branch
    m = re.fullmatch(r"(?:fnd-?)?(\d{1,2})", arg.strip(), re.I)
    if not m:
        sys.exit(f"'{arg}' isn't an exercise. Use a code like FND-01; the briefs are in course/briefs/.")
    ex = f"{TRACK}-{int(m.group(1)):02d}"
    if not (COURSE / "briefs" / f"{ex}.md").exists():
        sys.exit(f"No exercise called {ex}. See course/briefs/.")
    return ex


def checks_dir(ex: str) -> Path:
    return COURSE / "checks" / ex.lower().replace("-", "")


def started() -> list[str]:
    path = REPO / ".exercises"
    return [l.strip() for l in path.read_text().splitlines() if l.strip()] if path.exists() else []


# Commands ------------------------------------------------------------------------------------


def cmd_setup(args: list[str]) -> int:
    if subprocess.call([uv(), "sync", "--project", "course/checks", "--quiet"], cwd=REPO) != 0:
        return fail("Installing the checks' tools failed. Run `python run.py doctor` to see what's missing.")
    for f in [REPO / "run.sh", *(REPO / ".githooks").glob("*")]:
        f.chmod(f.stat().st_mode | 0o111)
    say("Ready. Next: python run.py start FND-01")
    return 0


def cmd_start(args: list[str]) -> int:
    if not args:
        return fail("Say which exercise: python run.py start FND-01 [--lang python|typescript]")
    ex, lang = exercise(args[0]), None
    if "--lang" in args:
        i = args.index("--lang")
        lang = args[i + 1] if i + 1 < len(args) else None
        if lang not in ("python", "typescript"):
            return fail("--lang takes python or typescript. Using another language? Set up src/ yourself.")
    if ex not in started():
        with open(REPO / ".exercises", "a") as f:
            f.write(ex + "\n")
    if git("rev-parse", "--git-dir", check=False):
        branch = ex.lower()
        exists = subprocess.run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=REPO).returncode == 0
        git("switch", "--quiet", *([] if exists else ["-c"]), branch)
        say(f"On branch {branch}.")
    if lang:
        if (REPO / "src").exists():
            say("src/ already exists, so the starter was not copied.")
        else:
            shutil.copytree(COURSE / "starters" / lang / "src", REPO / "src")
            ext = "py" if lang == "python" else "ts"
            say(f"Copied the {lang} starter to src/kvd.{ext}: edit that file (not the one in course/starters/), "
                f"and in run.sh's kvd case, replace not_set_up with the {lang} exec line.")
    say(f"\nBrief: course/briefs/{ex}.md\nWhen you're ready: python run.py check {ex}")
    return 0


def cmd_check(args: list[str]) -> int:
    ex = exercise(args[0] if args else None)
    if not checks_dir(ex).is_dir():
        return fail(f"No checks for {ex} yet.")
    return in_checks("pytest", str(checks_dir(ex).relative_to(REPO)), *args[1:])


def cmd_check_all(args: list[str]) -> int:
    if not started():
        return fail("No exercises started yet. Run: python run.py start FND-01")
    status = 0
    for ex in started():
        say(f"== {ex}")
        status |= cmd_check([ex]) != 0
    return status


def cmd_check_ci(args: list[str]) -> int:
    return in_checks("python", "course/checks/harness/ci.py")


def cmd_hooks(args: list[str]) -> int:
    git("config", "core.hooksPath", ".githooks")
    say("Installed: each commit on an exercise branch runs that exercise's checks. Skip once with git commit --no-verify.")
    return 0


def cmd_submit(args: list[str]) -> int:
    ex = exercise(args[0] if args else None)
    branch = ex.lower()
    deliverables = checks_dir(ex) / "deliverables.txt"
    if deliverables.exists():
        missing = [f for f in deliverables.read_text().splitlines()
                   if f.strip() and not f.startswith("#") and not (REPO / f.strip()).exists()]
        if missing:
            return fail("Not submitted. These deliverables are missing: " + " ".join(missing))
    current = git("rev-parse", "--abbrev-ref", "HEAD")
    if current != branch:
        return fail(f"You're on '{current}'. Submit from the exercise branch: git switch {branch}")
    say(f"Running the {ex} checks first (they don't block submitting; your reviewer sees the result either way)…")
    if cmd_check([ex]) != 0:
        say("Some checks fail. Submitting anyway. Say why in the pull request.")
    git("add", "-A")
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=REPO).returncode != 0:
        git("commit", "--quiet", "-m", f"{ex}: submit for review")
    n = len(git("tag", "--list", f"{branch}-submitted-*").split())
    tag = f"{branch}-submitted-{n + 1}"
    git("tag", tag)
    git("push", "--quiet", "-u", "origin", branch)
    git("push", "--quiet", "origin", tag)
    remote = re.sub(r"\.git$", "", re.sub(r"^git@github\.com:", "https://github.com/", git("remote", "get-url", "origin")))
    say(f"\nSubmitted {ex} as {tag}.\n"
        f"Open the review pull request (first submission only): {remote}/compare/main...{branch}?expand=1\n"
        f"Then mark {ex} as submitted on the website.")
    return 0


def cmd_doctor(args: list[str]) -> int:
    problems = 0

    def row(ok: bool | None, what: str, fix: str = "") -> None:
        nonlocal problems
        mark = {True: "ok  ", False: "FIX ", None: "note"}[ok]
        print(f"{mark} {what}" + (f"\n       {fix}" if fix and ok is not True else ""))
        problems += ok is False

    in_codespace = bool(os.environ.get("CODESPACES"))
    row(None, "running in a GitHub codespace" if in_codespace else f"running on your own machine ({sys.platform})")
    if os.name == "nt":
        row(False, "Windows: this track needs Linux or macOS (processes, signals, crash tests)",
            "Open your repository in a codespace (Code → Codespaces on GitHub), or use WSL: "
            "https://learn.microsoft.com/windows/wsl/install")
    row(sys.version_info >= (3, 11), f"Python {sys.version.split()[0]}", "Install Python 3.11 or newer.")
    row(shutil.which("git") is not None, "git", "Install git: https://git-scm.com/downloads")
    row(shutil.which("uv") is not None, "uv", "Install uv: https://docs.astral.sh/uv/getting-started/installation/")
    synced = (COURSE / "checks" / ".venv").exists()
    row(synced, "the checks' tools are installed", "Run: python run.py setup")

    starter = (REPO / "src").exists() and any((REPO / "src").rglob("*.ts"))
    node = shutil.which("node")
    if node:
        version = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip()
        major = int(re.sub(r"\D.*", "", version.lstrip("v")) or 0)
        row(major >= 22 or (None if not starter else False), f"Node {version}",
            "TypeScript here needs Node 22 or newer: https://nodejs.org/en/download")
    else:
        row(False if starter else None, "Node isn't installed (only needed if you write TypeScript)",
            "Install Node 22 or newer: https://nodejs.org/en/download")

    try:
        socket.create_connection(("localhost", 5432), timeout=2).close()
        reachable = True
    except OSError:
        reachable = False
    if reachable and synced:
        res = subprocess.run([uv(), "run", "--project", "course/checks", "--quiet", "python", "-c",
                              f"import psycopg; psycopg.connect({PG_URL!r}).close()"], cwd=REPO, capture_output=True, text=True)
        row(res.returncode == 0, "Postgres accepts the checks' login (needed from FND-09)",
            "The checks log in as postgres/postgres. Create that role: "
            "psql postgres -c \"create role postgres superuser login password 'postgres'\" "
            "(or set CHECKS_PG_URL to a role that can create databases)")
    elif reachable:
        row(None, "Postgres is running on localhost:5432; run setup, then doctor again, to check the login")
    else:
        row(None, "Postgres isn't running on localhost:5432 (needed from FND-09)", "Start it: see README.md, 'Postgres'")

    if sys.platform.startswith("linux"):
        row(shutil.which("strace") is not None or None, "strace (FND-03's power-loss test; optional)",
            "sudo apt-get install strace")
    free_gb = shutil.disk_usage(REPO).free / 1e9
    row(free_gb >= 2, f"{free_gb:.0f} GB free on disk", "Free up at least 2 GB.")

    print("\nAll set." if problems == 0 else f"\n{problems} thing(s) to fix above.")
    programme_note()
    return 1 if problems else 0


def cmd_tool(name: str, args: list[str]) -> int:
    return in_checks("python", f"course/tools/{name}.py", *args)


def programme():
    """The shared updater and this copy's template (.programme/), or (None, None) in a copy made before it existed."""
    import importlib.util
    import json
    if not (REPO / ".programme" / "update.py").exists():
        return None, None
    try:
        template = json.loads((REPO / ".programme" / "manifest.json").read_text())["template"]
    except (OSError, ValueError, KeyError):
        template = "rebuilding-apprenticeship/fnd-template"  # a copy made before manifests: update.py was fetched by hand
    spec = importlib.util.spec_from_file_location("programme_update", REPO / ".programme" / "update.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, template


def programme_note() -> None:
    """For doctor: say so if the programme's files have changed since this copy was made or last updated."""
    module, template = programme()
    if module and module.newer_version(REPO, template):
        print("\nnote The programme's files have been updated since your copy. Run: python run.py update")


def cmd_update(args: list[str]) -> int:
    module, template = programme()
    if not module:
        return fail("This repository can't update itself: it was made before `python run.py update` existed, or it's an "
                    "advanced-tier repository. Ask in your cohort's channel.")
    return module.main(REPO, template, args)


COMMANDS = {"setup": cmd_setup, "doctor": cmd_doctor, "start": cmd_start, "check": cmd_check,
            "check-all": cmd_check_all, "check-ci": cmd_check_ci, "hooks": cmd_hooks, "submit": cmd_submit, "update": cmd_update}


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        say(HELP)
        return 0
    name, rest = argv[0], argv[1:]
    if name in COMMANDS:
        return COMMANDS[name](rest)
    if name in TOOLS:
        return cmd_tool(name, rest)
    return fail(f"Unknown command '{name}'.\n\n{HELP}")


if __name__ == "__main__":
    if sys.version_info < (3, 11):
        sys.exit(f"This needs Python 3.11 or newer; this is {sys.version.split()[0]}. Run `python3 run.py`, or install a newer Python.")
    sys.exit(main(sys.argv[1:]))
