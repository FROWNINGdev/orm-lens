#!/usr/bin/env python3
"""External regression corpus for ORM Lens issue #379.

Run from the repository root on fix/379-model-detection:
    python scripts/test_issue_379_corpus.py

Downloads Python source files only (no git clones), caches them under
~/.cache/orm-lens/issue-379, and compares this branch with origin/main.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from io import BytesIO
from pathlib import Path

BRANCH = "fix/379-model-detection"
# Pin every external project to its latest commit on or before issue #379 was
# opened (2026-11-27). Moving branches and stale cache folders made the
# expected model counts non-reproducible.
REPOS = [
    ("openwisp/openwisp-controller", "674532f882ccdf916fcd12a4f85af57b728036c7", "OpenWISP"),
    ("bookwyrm-social/bookwyrm", "8e3cb8ac7c8830013ef5ea3767eef4e785a9004e", "BookWyrm"),
    ("saleor/saleor", "e1ccf4d580025b06c2ff01441a1e798dc4635f24", "Saleor"),
    ("wagtail/wagtail", "bf14d6cb3fecb54a67d0602a8942f2e044b3c71b", "Wagtail"),
    ("HumanSignal/label-studio", "a8ca8ade932781b4accf55be3e1a28b5b94b6fff", "Label Studio"),
    ("inventree/InvenTree", "46e136ae0ce60a9ffd4862058acd3fffe216bd3b", "InvenTree"),
    ("nautobot/nautobot", "115cb277e0e751ca559b3d22d15b3682ce0fccf9", "Nautobot"),
]
OPENWISP_REQUIRED = {
    "Config", "OrganizationConfigSettings", "TaggedTemplate",
    "TemplateTag", "WHOISInfo", "DeviceConnection",
}
CACHE = Path.home() / ".cache" / "orm-lens" / "issue-379"
WORKERS = 20


def request(url: str, *, api: bool = False) -> bytes:
    headers = {"User-Agent": "orm-lens-issue-379-corpus-test"}
    if api:
        headers["Accept"] = "application/vnd.github+json"
    for attempt in range(5):
        try:
            with urllib.request.urlopen(
                urllib.request.Request(url, headers=headers), timeout=45
            ) as response:
                return response.read()
        except (OSError, urllib.error.URLError) as exc:
            if attempt == 4:
                raise RuntimeError(f"Download failed: {url}: {exc}") from exc
            time.sleep(1.5 * (attempt + 1))
    raise AssertionError("unreachable")


def download_project(repo: str, sha: str, label: str) -> Path:
    owner, name = repo.split("/", 1)
    root = CACHE / f"{owner}__{name}__{sha}"
    marker_name = ".orm-lens-download-complete"

    if (root / marker_name).is_file() and (root / marker_name).read_text(encoding="utf-8").strip() == sha:
        print(f"  {label}: using pinned cache {sha[:8]}")
        return root

    # Build into a private staging directory. An interrupted run cannot leave
    # partial files in the reusable cache, and concurrent runs never write
    # into each other's downloads.
    CACHE.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{root.name}.", dir=CACHE))
    try:
        tree = json.loads(request(
            f"https://api.github.com/repos/{repo}/git/trees/{sha}?recursive=1",
            api=True,
        ))
        if tree.get("truncated"):
            raise RuntimeError(f"{label}: GitHub returned a truncated source tree")

        files = [
            item["path"] for item in tree.get("tree", [])
            if item.get("type") == "blob" and item["path"].endswith(".py")
        ]
        print(f"  {label}: downloading {len(files)} Python files ({sha[:8]})")

        def fetch_one(path: str) -> None:
            target = staging / path
            target.parent.mkdir(parents=True, exist_ok=True)
            encoded = urllib.parse.quote(path, safe="/")
            data = request(
                f"https://raw.githubusercontent.com/{repo}/{sha}/{encoded}"
            )
            fd, temporary_name = tempfile.mkstemp(
                prefix=f".{target.name}.", suffix=".download", dir=target.parent
            )
            try:
                with os.fdopen(fd, "wb") as temporary:
                    temporary.write(data)
                    temporary.flush()
                    os.fsync(temporary.fileno())
                Path(temporary_name).replace(target)
            finally:
                Path(temporary_name).unlink(missing_ok=True)

        with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = [pool.submit(fetch_one, path) for path in files]
            for index, future in enumerate(concurrent.futures.as_completed(futures), 1):
                future.result()
                if index % 500 == 0:
                    print(f"    {label}: {index}/{len(files)} files")

        (staging / marker_name).write_text(sha + "\n", encoding="utf-8")
        # Another process may have completed the same pinned snapshot while
        # this one was downloading. Prefer its complete cache if present.
        existing_marker = root / marker_name
        if existing_marker.is_file() and existing_marker.read_text(encoding="utf-8").strip() == sha:
            shutil.rmtree(staging)
            return root
        if root.exists():
            shutil.rmtree(root)
        try:
            staging.replace(root)
        except OSError:
            if existing_marker.is_file() and existing_marker.read_text(encoding="utf-8").strip() == sha:
                shutil.rmtree(staging, ignore_errors=True)
                return root
            raise
        return root
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise

def model_set(project: Path, cli_root: Path) -> set[tuple[str, str, str]]:
    # Keep source identity: (app, class name) collapses a test class and the
    # production model when both deliberately share a name (the bug in #379).
    code = (
        "import json, sys; from pathlib import Path; "
        "from orm_lens.parser import scan_workspace; "
        "root=Path(sys.argv[1]).resolve(); index=scan_workspace(str(root)); "
        "print(json.dumps([{'app': app.name, 'model': model.name, "
        "'file': str(Path(model.file_path).resolve().relative_to(root))} "
        "for app in index.apps for model in app.models]))"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(cli_root) + os.pathsep + env.get("PYTHONPATH", "")
    # Never run Python with a downloaded project as cwd: root-level modules
    # such as json.py or pathlib.py could shadow the standard library.
    result = subprocess.run(
        [sys.executable, "-c", code, str(project)],
        cwd=cli_root,
        check=False,
        env=env,
        text=True,
        capture_output=True,
    )
    if result.returncode:
        raise RuntimeError(
            f"Parser failed for {project}:\n{result.stderr[-4000:]}"
        )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Parser did not return JSON for {project}: {result.stdout[:1000]}"
        ) from exc
    return {(item["app"], item["model"], item["file"]) for item in payload}


def baseline_cli(repo_root: Path, baseline_ref: str, destination: Path) -> Path:
    archive = subprocess.check_output(
        ["git", "archive", "--format=tar", baseline_ref, "cli"],
        cwd=repo_root,
    )
    with tarfile.open(fileobj=BytesIO(archive), mode="r:") as bundle:
        bundle.extractall(destination)
    return destination / "cli"


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    branch = subprocess.check_output(
        ["git", "branch", "--show-current"], cwd=repo_root, text=True
    ).strip()
    if branch != BRANCH:
        print(f"ERROR: switch to {BRANCH!r} first (currently {branch!r}).")
        return 2

    try:
        subprocess.check_output(
            ["git", "rev-parse", "--verify", "origin/main^{commit}"],
            cwd=repo_root, stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        print("ERROR: origin/main is missing. Run: git fetch origin main")
        return 2

    current_cli = repo_root / "cli"
    CACHE.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix="orm-lens-379-baseline-") as temp:
        baseline_root = Path(temp)
        baseline_cli_path = baseline_cli(repo_root, "origin/main", baseline_root)

        print("Issue #379 external corpus check")
        print("Baseline: origin/main | Candidate: fix/379-model-detection")
        print()

        for repo, revision, label in REPOS:
            try:
                project = download_project(repo, revision, label)
                before = model_set(project, baseline_cli_path)
                after = model_set(project, current_cli)

                if label == "OpenWISP":
                    production = {
                        (app, model, path)
                        for app, model, path in after
                        if not path.startswith("tests/")
                    }
                    samples = {
                        (app, model, path)
                        for app, model, path in after
                        if path.startswith("tests/")
                    }
                    missing = OPENWISP_REQUIRED - {model for _, model, _ in production}
                    production_configs = {
                        item for item in production
                        if item[1] == "Config" and item[2].endswith("config/models.py")
                    }
                    passed = (
                        len(production) == 21
                        and len(samples) == 29
                        and not missing
                        and len(production_configs) == 1
                    )
                    detail = (
                        f"{len(production)} production + {len(samples)} sample models "
                        "(expected 21 + 29)"
                    )
                    if missing:
                        detail += f"; missing production models: {', '.join(sorted(missing))}"
                    if len(production_configs) != 1:
                        detail += f"; production Config entries: {sorted(production_configs)}"
                    if len(production) != 21 or len(samples) != 29:
                        detail += (
                            "; unexpected production: "
                            + ", ".join(sorted(f"{app}.{model} ({path})" for app, model, path in production))
                            + "; unexpected samples: "
                            + ", ".join(sorted(f"{app}.{model} ({path})" for app, model, path in samples))
                        )
                elif label == "BookWyrm":
                    removed = before - after
                    added = after - before
                    # This pinned BookWyrm snapshot has no model classes in
                    # conventional test modules. Its 70 production models
                    # should therefore be unchanged by test-module filtering.
                    passed = before == after
                    detail = f"{len(after)} models; unchanged from origin/main (no test-module models in this snapshot)"
                    if removed:
                        detail += f"; removed: {', '.join(sorted(f'{app}.{model} ({path})' for app, model, path in removed))}"
                    if added:
                        detail += f"; added: {', '.join(sorted(f'{app}.{model} ({path})' for app, model, path in added))}"
                else:
                    passed = before == after
                    detail = (
                        f"{len(after)} models; unchanged from origin/main"
                        if passed else
                        f"model set changed: -{len(before - after)} +{len(after - before)}"
                    )
                    if before != after:
                        detail += f"; removed: {', '.join(sorted(f'{app}.{model} ({path})' for app, model, path in before - after))}"
                        detail += f"; added: {', '.join(sorted(f'{app}.{model} ({path})' for app, model, path in after - before))}"

                status = "PASS" if passed else "FAIL"
                print(f"[{status}] {label}: {detail}")
                if not passed:
                    failures.append(label)
            except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, tarfile.TarError) as exc:
                print(f"[ERROR] {label}: {exc}")
                failures.append(label)

    print()
    if failures:
        print(f"FAILED: {', '.join(failures)}")
        return 1
    print("ALL 7 PROJECT CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
