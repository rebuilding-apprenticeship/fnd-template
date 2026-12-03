"""`python run.py update`: bring the programme's files in your repository up to date with the template.

Copied into every core template as `.programme/update.py`, next to `.programme/manifest.json`, which
lists each programme file and a hash of its contents as the template shipped it. An update changes a
file only if you haven't: on every one of your branches it must still be exactly what the programme
shipped (or not exist yet). Anything you've edited, and every file you created, is left alone.

The update is one commit on `main`, pushed, then merged into the branch you're on, so it never shows
in an exercise's pull request.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import urllib.request
from pathlib import Path

MANIFEST = ".programme/manifest.json"
FETCH_TIMEOUT = 5


def _git(repo: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout.strip()


def _blob(repo: Path, ref: str, path: str) -> bytes | None:
    r = subprocess.run(["git", "show", f"{ref}:{path}"], cwd=repo, capture_output=True)
    return r.stdout if r.returncode == 0 else None


def _hash(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def _local_manifest(repo: Path) -> dict | None:
    try:
        return json.loads((repo / MANIFEST).read_text())
    except (OSError, ValueError):
        return None


def _git_url(template: str) -> str:
    return os.environ.get("PROGRAMME_TEMPLATE_URL") or f"https://github.com/{template}.git"


def newer_version(repo: Path, template: str) -> bool | None:
    """True if the template has moved on from this copy, False if not, None if we can't tell (offline, say)."""
    mine = _local_manifest(repo)
    url = f"https://raw.githubusercontent.com/{template}/main/{MANIFEST}"
    try:
        with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT) as r:
            theirs = json.loads(r.read())
    except Exception:
        return None
    return mine is None or mine.get("version") != theirs.get("version")


def main(repo: Path, template: str, args: list[str]) -> int:
    dry = "--dry-run" in args
    if _git(repo, "rev-parse", "--git-dir", check=False) == "":
        print("This folder isn't a git repository, so there's nothing to update.")
        return 1
    dirty = _git(repo, "status", "--porcelain", "--untracked-files=no")
    if dirty:
        print("These files have changes that aren't committed, so the update would have to switch branches over them:\n")
        print("\n".join(f"  {line}" for line in dirty.splitlines()))
        print("\nCommit them (git commit -am \"…\"), or set them aside for the update and bring them back after:\n"
              "  git stash && python run.py update && git stash pop")
        return 1
    current = _git(repo, "branch", "--show-current")
    if not current:
        print("You're not on a branch (detached HEAD). Switch to one first, e.g. git switch main.")
        return 1

    print(f"Fetching the programme's current files from {template} …")
    try:
        _git(repo, "fetch", "--quiet", "--depth=1", _git_url(template), "main")
    except RuntimeError as e:
        print(f"Couldn't reach the template: {e}")
        return 1
    new = json.loads(_blob(repo, "FETCH_HEAD", MANIFEST) or b"{}")
    if not new.get("files"):
        print("The template has no manifest yet, so there's nothing to compare against. Try again later.")
        return 1
    old = _local_manifest(repo)
    if old and old.get("version") == new.get("version"):
        print("Already up to date.")
        return 0

    # What the programme shipped to you: your manifest, or, for copies made before manifests existed,
    # your repository's first commit (GitHub's copy of the template).
    if old and old.get("files"):
        shipped = lambda path: old["files"].get(path)  # noqa: E731
    else:
        root = _git(repo, "rev-list", "--max-parents=0", "HEAD").splitlines()[-1]
        shipped = lambda path: _hash(_blob(repo, root, path))  # noqa: E731

    branches = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
    base = "main" if "main" in branches else current
    update, add, remove, yours = [], [], [], []
    for path, want in sorted(new["files"].items()):
        have = {_hash(_blob(repo, b, path)) for b in branches}
        if have == {want}:
            continue
        was = shipped(path)
        if path.startswith(".programme/"):
            # The updater itself is always the programme's, even when it arrived by hand in an older copy.
            (update if None not in have else add).append(path)
            continue
        # Every branch still has what was shipped (or already has the new version); a new file must be
        # absent everywhere. Anything else, including a file you deleted, is yours.
        if have <= ({was, want} if was is not None else {None, want}):
            (update if was is not None else add).append(path)
        else:
            yours.append(path)
    for path in sorted(set(old["files"]) - set(new["files"]) if old and old.get("files") else []):
        have = {_hash(_blob(repo, b, path)) for b in branches}
        if have <= {old["files"][path], None} and have != {None}:
            remove.append(path)

    for label, paths in (("Update", update), ("Add", add), ("Remove", remove)):
        for p in paths:
            print(f"  {label:<7}{p}")
    if yours:
        print("\nLeft alone, because you've changed them (the programme's version differs too):")
        for p in yours:
            print(f"  {p}    see the programme's version: git show FETCH_HEAD:{p}")
    if not (update or add or remove):
        print("\nNothing to change in your files.")
    if dry:
        print("\n(--dry-run: nothing changed.)")
        return 0

    if base != current:
        _git(repo, "switch", "--quiet", base)
    try:
        if update or add:
            _git(repo, "checkout", "FETCH_HEAD", "--", *update, *add)
        if remove:
            _git(repo, "rm", "--quiet", "--", *remove)
        _git(repo, "checkout", "FETCH_HEAD", "--", MANIFEST)
        n = len(update) + len(add) + len(remove)
        _git(repo, "commit", "--quiet", "-m", f"Programme update: {n} file{'s' if n != 1 else ''} from {template}")
    finally:
        if base != current:
            _git(repo, "switch", "--quiet", current)
    print(f"\nCommitted on {base}.")
    if _git(repo, "remote", check=False):
        if subprocess.run(["git", "push", "--quiet", "origin", base], cwd=repo).returncode != 0:
            print(f"Couldn't push {base}; push it yourself (git push origin {base}) so your pull requests compare against it.")
    if base != current:
        # No directory-rename guessing: when the programme moves a folder, files you keep in a folder of the
        # same name (FND-06's races/, say) stay where you put them.
        if subprocess.run(["git", "-c", "merge.directoryRenames=false", "merge", "--quiet", "--no-edit", base],
                          cwd=repo).returncode != 0:
            subprocess.run(["git", "merge", "--abort"], cwd=repo)
            print(f"Merging {base} into {current} hit a conflict, so it was undone. Ask for help in your cohort's channel.")
            return 1
        print(f"Merged into {current}. Your other branches get it when you merge {base} into them (git merge {base}).")
    _clear_emptied(repo, remove)
    if (repo / "course" / "checks").is_dir() and not (repo / "course" / "checks" / ".venv").exists():
        print("The checks have moved, so install their tools again: python run.py setup")
    return 0


def _clear_emptied(repo: Path, removed: list[str]) -> None:
    """Folders the programme emptied (moved elsewhere, say) still hold what git ignores: a checks/.venv,
    __pycache__. Delete such a folder only if nothing in it is tracked and nothing untracked is yours."""
    folders = sorted({str(Path(p).parents[i]) for p in removed for i in range(len(Path(p).parents) - 1)},
                     key=lambda d: d.count("/"), reverse=True)
    for d in folders:
        if (repo / d).is_dir() and not _git(repo, "ls-files", "--", d) \
                and not _git(repo, "ls-files", "--others", "--exclude-standard", "--", d):
            try:
                shutil.rmtree(repo / d)
            except OSError as e:
                print(f"Couldn't remove the old {d}/ ({e.strerror}). Stop whatever is using it, then delete it.")
