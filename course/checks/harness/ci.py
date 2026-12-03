"""CI entry point: run the checks of every started exercise and write a summary table.

The build fails only if the exercise matching the current branch (fnd-01 → FND-01) fails, so an
exercise you haven't reached yet never turns your build red.
"""

from __future__ import annotations

import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]  # course/checks/harness/ci.py: the top of the repository
CHECKS = REPO / "course" / "checks"


def run(ex: str) -> tuple[int, int, int]:
    report = REPO / f".ci-{ex}.xml"
    d = CHECKS / ex.lower().replace("-", "")
    if not d.is_dir():
        return (0, 0, 0)
    subprocess.run([sys.executable, "-m", "pytest", str(d), f"--junitxml={report}"], cwd=CHECKS)
    root = ET.parse(report).getroot()
    suite = root if root.tag == "testsuite" else root.find("testsuite")
    total = int(suite.get("tests", 0))
    failed = int(suite.get("failures", 0)) + int(suite.get("errors", 0))
    skipped = int(suite.get("skipped", 0))
    report.unlink()
    return (total - failed - skipped, failed, total)


def main() -> int:
    started = [l.strip() for l in (REPO / ".exercises").read_text().splitlines() if l.strip()] if (REPO / ".exercises").exists() else []
    branch = os.environ.get("GITHUB_HEAD_REF") or os.environ.get("GITHUB_REF_NAME", "")
    current = branch.upper() if branch.lower().startswith("fnd-") else ""
    rows, exit_code = [], 0
    for ex in started:
        passed, failed, total = run(ex)
        status = "no checks yet" if total == 0 else ("pass" if failed == 0 else "fail")
        rows.append(f"| {ex}{' (this branch)' if ex == current else ''} | {status} | {passed}/{total} |")
        if ex == current and failed:
            exit_code = 1
    summary = "## Exercise checks\n\n| Exercise | Result | Passed |\n|---|---|---|\n" + "\n".join(rows or ["| (none started) | | |"]) + "\n"
    print(summary)
    if out := os.environ.get("GITHUB_STEP_SUMMARY"):
        Path(out).write_text(summary)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
