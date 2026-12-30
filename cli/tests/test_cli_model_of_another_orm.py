"""A model that list can see may belong to an ORM a Django command cannot read."""

from __future__ import annotations

from pathlib import Path

import pytest

from orm_lens.cli import main


@pytest.fixture
def project(tmp_path: Path) -> Path:
    schema = tmp_path / "prisma" / "schema.prisma"
    schema.parent.mkdir()
    schema.write_text(
        """\
model User {
  id    Int    @id @default(autoincrement())
  posts Post[]
}

model Post {
  id       Int  @id @default(autoincrement())
  author   User @relation(fields: [authorId], references: [id], onDelete: Cascade)
  authorId Int
}
""",
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.parametrize("command", ["cascade", "suggest-indexes"])
def test_known_model_names_its_orm(
    project: Path, command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["list", "--path", str(project)]) == 0
    assert "prisma.User" in capsys.readouterr().out.splitlines()

    assert main([command, "prisma.User", "--path", str(project)]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert f"error: 'prisma.User' is a Prisma model; {command} reads Django models only" in err
    assert "not found" not in err


@pytest.mark.parametrize("command", ["cascade", "suggest-indexes"])
@pytest.mark.parametrize(
    ("name", "flags"), [("prisma.Missing", []), ("prisma.User", ["--exclude", "prisma/**"])]
)
def test_missing_or_excluded_model_keeps_the_lookup_error(
    project: Path, command: str, name: str, flags: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([command, name, "--path", str(project), "--quiet", *flags]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err == f"error: model {name!r} not found\n"
