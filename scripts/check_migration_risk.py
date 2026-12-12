"""Run migration-risk on six real projects and compare with the labelled findings.

In October 2026 orm-lens 1.13.8 reported 407 critical findings on NetBox,
PostHog, authentik, Healthchecks, Plane and paperless-ngx. Two were real
(docs/articles/407-migration-alarms.md). Each finding is a row in
``migration_risk_corpus/<project>.csv``:

``verdict``  ``real`` or ``false``;
``cause``    for a false one, why it is false (see CAUSES);
``now``      the severity the current code should give it, ``-`` when it
             should not be reported.

The script checks out the pinned commits, runs the working copy of orm-lens
and prints every labelled finding whose severity differs from ``now``, and
every critical one that has no label. The exit code is 1 if there are any.

    python scripts/check_migration_risk.py                # all six, about 450 MB
    python scripts/check_migration_risk.py netbox plane   # only these
"""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "scripts" / "migration_risk_corpus"

CAUSES = {
    "squashed": "a squashed migration only runs on an empty database",
    "blank-text": "blank=True text fields are filled with an empty string",
    "no-column": "many-to-many and generic relations add no column",
    "created-in-same-migration": "the table was created a few operations earlier",
    "squash-leaves": "a squash and the migrations it replaces are one leaf",
    "fills-itself": "auto_now, db_default and GeneratedField need no default",
    "nulls-do-not-collide": "existing rows get NULL, which is never a duplicate",
    "name-comes-back": "a later operation adds the removed name again",
    "data-migration-first": "a RunPython or RunSQL before it may empty the table",
}

Key = tuple[str, int, str, str]


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, stdout=subprocess.DEVNULL)


def checkout(workdir: Path, name: str, project: dict[str, str]) -> Path:
    """The project's Python files at the pinned commit."""
    repo = workdir / name
    done = repo / ".git" / "orm-lens-commit"
    if done.is_file() and done.read_text(encoding="utf-8") == project["commit"]:
        return repo
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q")
    # PostHog has paths over the 260 characters Windows allows by default.
    git(repo, "config", "core.longpaths", "true")
    git(repo, "sparse-checkout", "set", "--no-cone", "*.py")
    url = f"https://github.com/{project['repo']}"
    # A named remote, because a partial clone fetches the files on checkout.
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", url], capture_output=True)
    git(repo, "fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", project["commit"])
    git(repo, "checkout", "-q", "--force", "FETCH_HEAD")
    done.write_text(project["commit"], encoding="utf-8")
    return repo


def scan(repo: Path) -> dict[Key, str]:
    """Severity of every finding the working copy reports."""
    cmd = [sys.executable, "-m", "orm_lens", "migration-risk", "--path", str(repo)]
    cmd += ["--format", "json", "--severity", "all", "--exit-zero"]
    out = subprocess.run(cmd, cwd=ROOT / "cli", check=True, capture_output=True).stdout
    found: dict[Key, str] = {}
    for f in json.loads(out.decode("utf-8"))["findings"]:
        path = Path(f["filePath"]).resolve().relative_to(repo.resolve()).as_posix()
        found[(path, f["lineNumber"], f["rule"], f.get("field") or "")] = f["severity"]
    return found


def labels(name: str) -> dict[Key, dict[str, str]]:
    with (CORPUS / f"{name}.csv").open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    return {(r["file"], int(r["line"]), r["rule"], r["field"]): r for r in rows}


def compare(expected: dict[Key, dict[str, str]], found: dict[Key, str]) -> list[str]:
    out = []
    for key, row in expected.items():
        now = found.get(key, "-")
        if now != row["now"]:
            why = row["verdict"] + (f", {CAUSES[row['cause']]}" if row["cause"] else "")
            out.append(f"{key[0]}:{key[1]} {key[2]}: {row['now']} -> {now} ({why})")
    for key, severity in found.items():
        if severity == "critical" and key not in expected:
            out.append(f"{key[0]}:{key[1]} {key[2]}: new critical finding, not labelled")
    return out


def main() -> int:
    projects = json.loads((CORPUS / "projects.json").read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description="Check migration-risk against labelled findings.")
    parser.add_argument("project", nargs="*", help=f"default: {' '.join(projects)}")
    parser.add_argument("--workdir", type=Path, default=ROOT / ".corpus", help="for the checkouts")
    args = parser.parse_args()
    unknown = set(args.project) - set(projects)
    if unknown:
        parser.error(f"unknown project: {', '.join(sorted(unknown))}")
    differences = 0
    for name in args.project or projects:
        expected = labels(name)
        changed = compare(expected, scan(checkout(args.workdir, name, projects[name])))
        differences += len(changed)
        print(f"{name}: {len(expected)} labelled, {len(changed)} different")
        for line in changed:
            print(f"  {line}")
    return 1 if differences else 0


if __name__ == "__main__":
    sys.exit(main())
