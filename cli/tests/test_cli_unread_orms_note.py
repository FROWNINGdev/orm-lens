"""A Django-only command says what it did not check.

``nplusone`` and ``drift`` read Django code (``nplusone`` SQLAlchemy too). Run
on a Prisma or Rails project they found nothing to check and printed "No N+1
anti-patterns detected" and "no drift", which reads as a clean result for a
schema they never looked at. They now add a note on stderr that names the
models they do not read and the commands that do. stdout and the exit code
are unchanged, and ``--quiet`` drops the note.
"""

from __future__ import annotations

import contextlib
import io
from pathlib import Path

import pytest

from orm_lens.cli import main
from orm_lens.parser import scan_workspace

PRISMA = """\
datasource db {
  provider = "postgresql"
  url      = env("DATABASE_URL")
}

model User {
  id    Int    @id @default(autoincrement())
  posts Post[]
}

model Post {
  id       Int  @id @default(autoincrement())
  author   User @relation(fields: [authorId], references: [id])
  authorId Int
}
"""

DJANGO = """\
from django.db import models


class Author(models.Model):
    name = models.CharField(max_length=50)
"""


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        exit_code = main(argv)
    # The note is wrapped to the terminal width; compare it as one line.
    return exit_code, out.getvalue(), " ".join(err.getvalue().split())


def _prisma_project(root: Path, models: str = PRISMA) -> Path:
    (root / "prisma").mkdir()
    (root / "prisma" / "schema.prisma").write_text(models, encoding="utf-8")
    return root


def _django_app(root: Path) -> Path:
    (root / "blog").mkdir()
    (root / "blog" / "models.py").write_text(DJANGO, encoding="utf-8")
    return root


def test_nplusone_names_the_models_it_did_not_check(tmp_path: Path) -> None:
    exit_code, out, err = _run(["nplusone", "--path", str(_prisma_project(tmp_path))])

    assert exit_code == 0
    assert out == "No N+1 anti-patterns detected.\n"
    assert (
        "note: nplusone checks Django and SQLAlchemy code only, and this "
        "workspace has none. Its 2 Prisma models were not checked: scan, list, "
        "describe, hover and er read them."
    ) in err


def test_drift_names_the_models_it_did_not_check(tmp_path: Path) -> None:
    exit_code, out, err = _run(["drift", "--path", str(_prisma_project(tmp_path))])

    assert exit_code == 0
    assert out.startswith("no drift")
    assert (
        "note: drift checks Django code only, and this workspace has none. "
        "Its 2 Prisma models were not checked"
    ) in err


def test_one_model_is_singular(tmp_path: Path) -> None:
    one = PRISMA.split("model Post")[0].replace("  posts Post[]\n", "")
    _, _, err = _run(["nplusone", "--path", str(_prisma_project(tmp_path, one))])

    assert "Its 1 Prisma model was not checked" in err


@pytest.mark.parametrize("command", ["nplusone", "drift"])
def test_json_output_is_untouched(tmp_path: Path, command: str) -> None:
    project = str(_prisma_project(tmp_path))
    exit_code, out, err = _run([command, "--path", project, "--format", "json"])

    assert exit_code == 0
    assert "note:" not in out
    assert f"note: {command} checks" in err


def test_blast_radius_names_the_models_it_did_not_check(tmp_path: Path) -> None:
    exit_code, out, err = _run(["blast-radius", "--path", str(_prisma_project(tmp_path))])

    assert exit_code == 0
    assert out == "no schema-changing operations found — nothing to review.\n"
    assert (
        "note: blast-radius checks Django code only, and this workspace has none. "
        "Its 2 Prisma models were not checked"
    ) in err


@pytest.mark.parametrize("command", ["nplusone", "drift", "blast-radius"])
def test_quiet_drops_the_note(tmp_path: Path, command: str) -> None:
    project = str(_prisma_project(tmp_path))
    exit_code, _, err = _run([command, "--path", project, "--quiet"])

    assert exit_code == 0
    assert err == ""


@pytest.mark.parametrize("command", ["nplusone", "drift", "blast-radius"])
def test_no_note_when_there_is_django_code_to_check(tmp_path: Path, command: str) -> None:
    # A Django backend next to a Prisma service: the command did check
    # something, so its answer is not about nothing.
    project = str(_prisma_project(_django_app(tmp_path)))
    _, _, err = _run([command, "--path", project])

    assert "note:" not in err


@pytest.mark.parametrize("command", ["nplusone", "drift"])
def test_a_reader_that_fails_costs_only_the_note(
    tmp_path: Path, command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The scan behind the note runs every reader, and the command already has
    # its answer: a reader that raises on some file must not take it away.
    def failing(*args: object, **kwargs: object) -> object:
        if kwargs.get("include_other_orms"):
            raise RecursionError("maximum recursion depth exceeded")
        return scan_workspace(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("orm_lens.cli.scan_workspace", failing)
    project = str(_prisma_project(tmp_path))
    exit_code, out, err = _run([command, "--path", project, "--format", "json"])

    assert exit_code == 0
    assert out.strip()
    assert "note:" not in err


@pytest.mark.parametrize("command", ["nplusone", "drift"])
def test_django_code_never_starts_the_other_readers(
    tmp_path: Path, command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Django app with no migrations directory gives drift nothing to replay,
    # the same as a Prisma project does. It must not cost a scan of every ORM.
    full_scans: list[object] = []

    def recording(*args: object, **kwargs: object) -> object:
        if kwargs.get("include_other_orms"):
            full_scans.append(args)
        return scan_workspace(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("orm_lens.cli.scan_workspace", recording)
    _run([command, "--path", str(_django_app(tmp_path))])

    assert full_scans == []


@pytest.mark.parametrize("command", ["nplusone", "drift"])
def test_no_note_in_a_workspace_with_no_models(tmp_path: Path, command: str) -> None:
    _, _, err = _run([command, "--path", str(tmp_path)])

    assert "note:" not in err
