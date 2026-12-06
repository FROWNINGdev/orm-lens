"""Prisma schemas: parsing, schema grouping, and the commands that show them."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from orm_lens.cli import _build_mermaid, main
from orm_lens.er_formats import build_d2, build_dbml, build_dot, build_plantuml
from orm_lens.mcp_server import TOOLS
from orm_lens.models import ParsedField, ParsedModel, find_user_model
from orm_lens.parser import scan_workspace
from orm_lens.prisma_parser import has_prisma_schema, scan_prisma_models
from orm_lens.workspace import WorkspaceError, clear_cache, harden_path

DATASOURCE = 'datasource db {\n  provider = "postgresql"\n  url = env("DATABASE_URL")\n}\n'

BLOG = DATASOURCE + """
/// A person. model Ghost { id Int @id }
model User {
  id      Int      @id @default(autoincrement())
  email   String   @unique // the login
  site    String   @default("https://example.com/{x}") @db.VarChar(200)
  bio     String?
  roles   Role[]
  posts   Post[]
  profile Profile?

  @@map("users")
  @@index([email, bio(sort: Desc)])
  @@index([site])
}

/* model Commented {
  id Int @id
} */
model Profile {
  id     Int  @id
  userId Int  @unique
  user   User @relation(fields: [userId], references: [id], onDelete: Cascade)
}

model Post {
  id       Int   @id
  authorId Int?
  author   User? @relation(
    fields: [authorId],
    references: [id]
  )
  tags     Tag[]
}

model Tag {
  name  String @id
  posts Post[]
}

enum Role {
  ADMIN
  MEMBER
}
"""


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _models(root: Path, source: str) -> dict[str, ParsedModel]:
    _write(root, {"prisma/schema.prisma": source})
    return {m.name: m for _, m in scan_prisma_models(root)[0]}


def _field(model: ParsedModel, name: str) -> ParsedField:
    return next(f for f in model.fields if f.name == name)


def _relations(model: ParsedModel) -> list[tuple[str, str | None, str | None, str | None]]:
    return [
        (f.name, f.related_model, f.relation_kind, f.on_delete)
        for f in model.fields
        if f.is_relation
    ]


def test_columns_comments_and_block_attributes(tmp_path: Path) -> None:
    models = _models(tmp_path, BLOG)
    assert list(models) == ["User", "Profile", "Post", "Tag"]
    user = models["User"]
    assert (user.orm, user.table_name, models["Post"].table_name) == ("prisma", "users", "Post")
    assert [(f.name, f.type, f.nullable, f.primary_key) for f in user.fields] == [
        ("id", "Int", False, True),
        ("email", "String", False, False),
        ("site", "String", False, False),
        ("bio", "String", True, False),
        ("roles", "Role[]", False, False),
    ]
    assert _field(user, "email").args == "@unique"
    assert _field(user, "site").args == '@default("https://example.com/{x}") @db.VarChar(200)'
    assert user.meta == {"map": '"users"', "index": "[email, bio(sort: Desc)]; [site]"}


def test_line_numbers_are_zero_based_and_survive_comments(tmp_path: Path) -> None:
    models = _models(tmp_path, BLOG)
    lines = BLOG.split("\n")
    assert lines[models["Profile"].line_number] == "model Profile {"
    assert lines[_field(models["Post"], "authorId").line_number].strip() == "authorId Int?"


def test_windows_line_endings_and_bom(tmp_path: Path) -> None:
    path = tmp_path / "schema.prisma"
    path.write_bytes(b"\xef\xbb\xbf" + BLOG.replace("\n", "\r\n").encode())
    models = {m.name: m for _, m in scan_prisma_models(tmp_path)[0]}
    assert list(models) == ["User", "Profile", "Post", "Tag"]
    assert _field(models["Post"], "authorId").related_model == "User"


def test_relations_sit_on_the_key_column(tmp_path: Path) -> None:
    models = _models(tmp_path, BLOG)
    assert _relations(models["Profile"]) == [("userId", "User", "OneToOneField", "CASCADE")]
    assert _relations(models["Post"]) == [
        ("authorId", "User", "ForeignKey", "SET_NULL"),
        ("tags", "Tag", "ManyToManyField", None),
    ]
    assert _field(models["Post"], "authorId").type == "Int"
    assert _relations(models["User"]) == _relations(models["Tag"]) == []
    assert [(r.name, r.target, r.collection, r.secondary) for r in models["Tag"].relationships] == [
        ("posts", "Post", True, "_PostToTag")
    ]
    assert [(r.name, r.collection) for r in models["User"].relationships] == [
        ("posts", True),
        ("profile", False),
    ]


@pytest.mark.parametrize(
    ("datasource", "column", "relation", "expected"),
    [
        ('provider = "postgresql"', "Int", "A", "RESTRICT"),
        ('provider = "postgresql"', "Int?", "A?", "SET_NULL"),
        # A required column decides, even under an optional relation field.
        ('provider = "postgresql"', "Int", "A?", "RESTRICT"),
        ('provider = "sqlserver"', "Int", "A", "NO_ACTION"),
        ('provider = "sqlserver"\n relationMode = "prisma"', "Int", "A", "RESTRICT"),
    ],
)
def test_default_on_delete(
    tmp_path: Path, datasource: str, column: str, relation: str, expected: str
) -> None:
    models = _models(
        tmp_path,
        f"datasource db {{\n {datasource}\n}}\n"
        "model A {\n id Int @id\n bs B[]\n}\n"
        f"model B {{\n id Int @id\n aId {column}\n"
        f" a {relation} @relation(fields: [aId], references: [id])\n}}\n",
    )
    assert _relations(models["B"]) == [("aId", "A", "ForeignKey", expected)]


def test_composite_keys_sharing_a_column_both_stay(tmp_path: Path) -> None:
    models = _models(
        tmp_path,
        """
model User {
  tenantId Int
  id Int
  members Member[]
  @@id([tenantId, id])
}
model Project {
  tenantId Int
  id Int
  members Member[]
  @@id([tenantId, id])
}
model Member {
  tenantId Int
  userId Int
  projectId Int
  user User @relation(fields: [tenantId, userId], references: [tenantId, id])
  project Project @relation(fields: [tenantId, projectId], references: [tenantId, id])
  @@id(name: "pk", fields: [tenantId, userId, projectId])
}
""",
    )
    member = models["Member"]
    assert _relations(member) == [
        ("userId", "User", "ForeignKey", "RESTRICT"),
        ("projectId", "Project", "ForeignKey", "RESTRICT"),
    ]
    assert [f.name for f in member.fields if f.primary_key] == ["tenantId", "userId", "projectId"]


def test_two_relations_on_one_column_both_stay(tmp_path: Path) -> None:
    models = _models(
        tmp_path,
        """
model A {
  id Int @id
  c C[]
}
model B {
  id Int @id
  c C[]
}
model C {
  id Int @id
  ownerId Int
  a A @relation(fields: [ownerId], references: [id], map: "c_a")
  b B @relation(fields: [ownerId], references: [id], map: "c_b")
}
""",
    )
    assert _relations(models["C"]) == [
        ("ownerId", "A", "ForeignKey", "RESTRICT"),
        ("b", "B", "ForeignKey", "RESTRICT"),
    ]
    assert _field(models["C"], "b").type == "relationship"


def test_composite_unique_makes_a_one_to_one(tmp_path: Path) -> None:
    models = _models(
        tmp_path,
        """
model A {
  x Int
  y Int
  b B?
  @@id([x, y])
}
model B {
  id Int @id
  ax Int
  ay Int
  a A @relation(fields: [ax, ay], references: [x, y])
  @@unique([ax, ay])
}
""",
    )
    assert _relations(models["B"]) == [("ax", "A", "OneToOneField", "RESTRICT")]


def test_self_relations(tmp_path: Path) -> None:
    models = _models(
        tmp_path,
        """
model User {
  id Int @id
  bossId Int?
  boss User? @relation("Reports", fields: [bossId], references: [id])
  reports User[] @relation("Reports")
  followers User[] @relation("Follows")
  following User[] @relation(name: "Follows")
}
""",
    )
    user = models["User"]
    assert _relations(user) == [
        ("bossId", "User", "ForeignKey", "SET_NULL"),
        ("followers", "User", "ManyToManyField", None),
    ]
    assert _field(user, "followers").through_model == "_Follows"
    assert [r.secondary for r in user.relationships] == [None, None, "_Follows", "_Follows"]


def test_mongodb_many_to_many_has_no_join_table(tmp_path: Path) -> None:
    models = _models(
        tmp_path,
        """
datasource db {
  provider = "mongodb"
}
type Address {
  street String
}
model Post {
  id String @id @map("_id") @db.ObjectId
  address Address
  tagIds String[] @db.ObjectId
  tags Tag[] @relation(fields: [tagIds], references: [id])
}
model Tag {
  id String @id @map("_id") @db.ObjectId
  postIds String[] @db.ObjectId
  posts Post[] @relation(fields: [postIds], references: [id])
}
""",
    )
    assert list(models) == ["Post", "Tag"]
    assert _relations(models["Post"]) == [("tags", "Tag", "ManyToManyField", None)]
    assert _field(models["Post"], "tags").through_model is None
    assert _field(models["Post"], "address").type == "Address"
    assert models["Post"].table_name == "Post"


def test_view_and_unsupported_column(tmp_path: Path) -> None:
    models = _models(
        tmp_path,
        'view Stats {\n  id Int @unique\n  area Unsupported("geometry(Point, 4326)")? @ignore\n}\n',
    )
    area = _field(models["Stats"], "area")
    assert (area.type, area.nullable, area.args) == (
        'Unsupported("geometry(Point, 4326)")',
        True,
        "@ignore",
    )


def test_unfinished_block_does_not_hide_the_next_one(tmp_path: Path) -> None:
    models = _models(
        tmp_path,
        'model A {\n  id Int @id @default("x\n  n Int @map(\n\nmodel B {\n  id Int @id\n}\n',
    )
    assert list(models) == ["A", "B"]
    assert [f.name for f in models["B"].fields] == ["id"]


def test_a_schema_split_over_files_is_one_app(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "apps/web/prisma/schema/base.prisma": DATASOURCE,
            "apps/web/prisma/schema/user.prisma": "model User {\n id Int @id\n posts Post[]\n}\n",
            "apps/web/prisma/schema/blog/post.prisma": (
                "model Post {\n id Int @id\n userId Int\n"
                " user User @relation(fields: [userId], references: [id])\n}\n"
            ),
        },
    )
    found, files = scan_prisma_models(tmp_path)
    assert files == 3
    assert {(Path(app).name, m.app_name) for app, m in found} == {("web", "web")}
    post = next(m for _, m in found if m.name == "Post")
    assert _relations(post) == [("userId", "User", "ForeignKey", "RESTRICT")]


def test_separate_schemas_stay_apart(tmp_path: Path) -> None:
    schema = DATASOURCE + (
        "model User {\n id Int @id\n posts Post[]\n}\n"
        "model Post {\n id Int @id\n userId Int\n"
        " user User @relation(fields: [userId], references: [id])\n}\n"
    )
    _write(
        tmp_path,
        {
            "prisma/schema.postgres.prisma": schema,
            "prisma/schema.sqlite.prisma": schema.replace("postgresql", "sqlite"),
            "packages/prisma/schema.prisma": schema,
            "packages/billing/prisma/schema.prisma": schema,
        },
    )
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    assert {app.name: len(app.models) for app in index.apps} == {
        "billing": 2,
        "packages_prisma_schema": 2,
        "prisma_schema_postgres": 2,
        "prisma_schema_sqlite": 2,
    }
    for app in index.apps:
        assert f"Ref: {app.name}.Post.userId > {app.name}.User.id" in build_dbml(index)


def test_skipped_directories_and_excludes(tmp_path: Path) -> None:
    schema = "model A {\n id Int @id\n}\n"
    _write(
        tmp_path,
        {
            "node_modules/pkg/schema.prisma": schema,
            ".cache/schema.prisma": schema,
            "tests/schema.prisma": schema,
            "old/schema.prisma": schema,
        },
    )
    assert [m.file_path for _, m in scan_prisma_models(tmp_path)[0]] == [
        str(tmp_path.resolve() / "old" / "schema.prisma")
    ]
    assert scan_prisma_models(tmp_path, ("old/*",)) == ([], 0)


def test_symlink_outside_the_workspace_is_not_read(tmp_path: Path) -> None:
    _write(tmp_path, {"outside.prisma": "model Secret {\n id Int @id\n}\n"})
    root = tmp_path / "project"
    root.mkdir()
    try:
        os.symlink(tmp_path / "outside.prisma", root / "schema.prisma")
    except OSError:
        pytest.skip("symlinks need extra rights here")
    assert scan_prisma_models(root) == ([], 0)
    assert not has_prisma_schema(root)


def test_diagrams_draw_key_columns_and_edges(tmp_path: Path) -> None:
    _write(tmp_path, {"prisma/schema.prisma": BLOG})
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    dbml = build_dbml(index)
    assert "// Prisma schema exported by orm-lens" in dbml
    assert "  authorId Int\n" in dbml
    assert "Ref: prisma.Profile.userId - prisma.User.id [delete: cascade]" in dbml
    assert "Ref: prisma.Post.authorId > prisma.User.id [delete: set null]" in dbml
    assert "Ref: prisma.Post.tags <> prisma.Tag.name" in dbml
    mermaid = _build_mermaid(index)
    assert "    Int authorId" in mermaid
    assert "posts" not in mermaid
    for build in (build_d2, build_plantuml, build_dot):
        assert "authorId" in build(index)


def test_refs_end_at_the_declared_columns(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "schema.prisma": """
model User {
  id Int @id
  email String @unique
  posts Post[]
}
model Post {
  id Int @id
  authorEmail String
  author User @relation(fields: [authorEmail], references: [email])
}
model Org {
  region String
  code Int
  teams Team[]
  @@id([region, code])
}
model Team {
  id Int @id
  region String
  orgCode Int
  org Org @relation(fields: [region, orgCode], references: [region, code])
}
model A {
  id Int @id
  shares Share[]
}
model B {
  id Int @id
  slug Int @unique
  shares Share[]
}
model Share {
  id Int @id
  ownerId Int
  a A @relation(fields: [ownerId], references: [id], map: "share_a")
  b B @relation(fields: [ownerId], references: [slug], map: "share_b")
}
"""
        },
    )
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    dbml = build_dbml(index)
    assert "Ref: prisma.Post.authorEmail > prisma.User.email" in dbml
    assert "Ref: prisma.Team.(region, orgCode) > prisma.Org.(region, code)" in dbml
    assert "Ref: prisma.Share.ownerId > prisma.A.id" in dbml
    assert "Ref: prisma.Share.ownerId > prisma.B.slug" in dbml
    d2 = build_d2(index)
    assert "prisma.Post.authorEmail -> prisma.User.email" in d2
    assert "prisma.Share.ownerId -> prisma.B.slug" in d2

    team = next(m for m in index.apps[0].models if m.name == "Team").to_dict()
    key = next(f for f in team["fields"] if f["isRelation"])
    assert (key["keyColumns"], key["references"]) == (["region", "orgCode"], ["region", "code"])


def test_model_without_an_id_gets_no_made_up_column(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "schema.prisma": (
                "model Token {\n expires DateTime\n token String @unique\n uses Use[]\n}\n"
                "model Use {\n id Int @id\n t String\n"
                " tok Token @relation(fields: [t], references: [token])\n}\n"
            )
        },
    )
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    dbml = build_dbml(index)
    token = dbml[dbml.index("Table prisma.Token") : dbml.index("Table prisma.Use")]
    assert "[pk]" not in token
    assert "  id " not in token
    assert "Ref: prisma.Use.t > prisma.Token.token" in dbml
    for build in (build_d2, build_plantuml, build_dot):
        text = build(index)
        assert "Integer" not in text  # the type of a made-up ``id``
        assert "expires" in text


def test_default_text_is_not_a_primary_key(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "schema.prisma": (
                'model A {\n note String @default("primary_key=True")\n id Int @id\n}\n'
            )
        },
    )
    dbml = build_dbml(scan_workspace(str(tmp_path), include_other_orms=True))
    assert "  note String\n  id Int [pk]\n" in dbml


def test_strings_keep_their_escapes_and_spaces(tmp_path: Path) -> None:
    escaped = "caf" + chr(92) + "u00e9"
    models = _models(
        tmp_path,
        'model A {\n id Int @id\n note String   @default("a  b")   @map("n")\n'
        f' @@map("{escaped}")\n @@index([note],   map: "x  y")\n}}\n'
        f'model B {{\n id Int @id\n @@map("bad{chr(92)}q")\n}}\n',
    )
    assert models["A"].table_name == "caf" + chr(0xE9)
    assert _field(models["A"], "note").args == '@default("a  b") @map("n")'
    assert models["A"].meta["index"] == '[note], map: "x  y"'
    assert models["B"].table_name == f"bad{chr(92)}q"


def test_app_names_are_unique(tmp_path: Path) -> None:
    schema = DATASOURCE + "model User {\n id Int @id\n}\n"
    _write(
        tmp_path,
        {
            "db/schema-prod.prisma": schema,
            "db/schema_prod.prisma": schema,
            "front/web/prisma/schema.prisma": schema,
            "web/models.py": (
                "from django.db import models\n\n\n"
                "class User(models.Model):\n    name = models.TextField()\n\n\n"
                "class Post(models.Model):\n"
                "    author = models.ForeignKey(User, models.CASCADE)\n"
            ),
        },
    )
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    assert [app.name for app in index.apps] == [
        "db_schema_prod", "db_schema_prod_2", "front_web_prisma_schema", "web",
    ]
    assert "  Post }o--|| web_User" in _build_mermaid(index)
    assert "Ref: web.Post.author > web.User.id" in build_dbml(index)
    assert build_dot(index).count('    "web.User" [label=') == 1


def test_only_regular_files_are_read(tmp_path: Path) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("no named pipes here")
    os.mkfifo(tmp_path / "schema.prisma")
    assert scan_prisma_models(tmp_path) == ([], 0)
    assert not has_prisma_schema(tmp_path)


def test_self_relation_is_inbound_too(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "schema.prisma": (
                "model Employee {\n id Int @id\n bossId Int?\n"
                ' boss Employee? @relation("Boss", fields: [bossId], references: [id])\n'
                ' team Employee[] @relation("Boss")\n}\n'
            )
        },
    )
    clear_cache()
    out = json.loads(TOOLS["find_relations"]["handler"](
        {"workspace_root": str(tmp_path), "model": "Employee"}
    ))
    assert [(r["from"], r["field"]) for r in out["inbound"]] == [("prisma.Employee", "bossId")]


def test_django_never_points_at_a_prisma_model(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "api/shop/__init__.py": "",
            "api/shop/models.py": (
                "from django.conf import settings\n"
                "from django.db import models\n\n\n"
                "class Order(models.Model):\n"
                "    buyer = models.ForeignKey(settings.AUTH_USER_MODEL, models.CASCADE)\n"
                "    seller = models.ForeignKey('auth.User', models.CASCADE)\n"
            ),
            "web/prisma/schema.prisma": DATASOURCE + "model User {\n id Int @id\n}\n",
        },
    )
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    assert [app.name for app in index.apps] == ["shop", "web"]
    assert find_user_model(index) is None
    assert "Ref:" not in build_dbml(index)
    assert "Order }o--" not in _build_mermaid(index)
    assert "// Django + Prisma schema" in build_dbml(index)

    clear_cache()
    out = json.loads(TOOLS["find_relations"]["handler"](
        {"workspace_root": str(tmp_path), "model": "web.User"}
    ))
    assert out == {"outbound": [], "inbound": [], "relationships": []}


def test_prisma_app_name_does_not_hide_a_django_label_alias(tmp_path: Path) -> None:
    # wagtail's images/ app has the label wagtailimages; a Prisma schema in a
    # directory of that name must not make the label look like a real app.
    _write(
        tmp_path,
        {
            "images/models.py": (
                "from django.db import models\n\n"
                "class Image(models.Model):\n"
                "    title = models.CharField(max_length=10)\n"
            ),
            "pages/models.py": (
                "from django.db import models\n\n"
                "class Page(models.Model):\n"
                "    image = models.ForeignKey('wagtailimages.Image', models.CASCADE)\n"
            ),
            "wagtailimages/prisma/schema.prisma": DATASOURCE + "model Foo {\n id Int @id\n}\n",
        },
    )
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    assert sorted(app.name for app in index.apps) == ["images", "pages", "wagtailimages"]
    clear_cache()
    out = json.loads(TOOLS["find_relations"]["handler"](
        {"workspace_root": str(tmp_path), "model": "images.Image"}
    ))
    assert [(r["from"], r["field"]) for r in out["inbound"]] == [("pages.Page", "image")]


def test_django_analyses_do_not_see_prisma(tmp_path: Path) -> None:
    _write(tmp_path, {"schema.prisma": BLOG})
    assert scan_workspace(str(tmp_path)).apps == []
    assert scan_workspace(str(tmp_path), include_sqlalchemy=True).apps == []


def test_django_json_has_no_new_keys(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "blog/models.py": (
                "from django.db import models\n\n\n"
                "class Post(models.Model):\n    title = models.TextField(primary_key=True)\n"
            )
        },
    )
    model = scan_workspace(str(tmp_path), include_other_orms=True).to_dict()["apps"][0]["models"][0]
    assert "orm" not in model
    assert set(model["fields"][0]) == {"name", "type", "args", "isRelation", "lineNumber"}


def test_cli_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path, {"prisma/schema.prisma": BLOG})

    assert main(["list", "--path", str(tmp_path)]) == 0
    assert capsys.readouterr().out.split() == [
        "prisma.User", "prisma.Profile", "prisma.Post", "prisma.Tag",
    ]

    assert main(["scan", "--path", str(tmp_path)]) == 0
    post = json.loads(capsys.readouterr().out)["apps"][0]["models"][2]
    assert (post["orm"], post["tableName"]) == ("prisma", "Post")
    assert post["fields"][0]["primaryKey"] is True
    assert post["fields"][1]["nullable"] is True
    assert "lazy" not in post["relationships"][0]

    assert main(["describe", "Post", "--path", str(tmp_path)]) == 0
    described = capsys.readouterr().out
    assert "_model Post_" in described
    assert "Prisma, table `Post`" in described
    assert "| `author` | **User** | one | - |" in described
    assert "| `authorId` | Int | `` |" in described
    assert "| `authorId` | ForeignKey | **User** |" in described

    assert main(["hover", "Post", "--path", str(tmp_path)]) == 0
    hover = capsys.readouterr().out
    assert "models.Model" not in hover
    assert "`author` → **User** _(one)_" in hover
    assert "- `authorId` — Int" in hover


def test_mcp_accepts_a_prisma_only_workspace(tmp_path: Path) -> None:
    missing = harden_path(str(tmp_path))
    assert isinstance(missing, WorkspaceError)
    assert "Prisma" in missing.message

    _write(tmp_path, {"packages/db/prisma/schema/schema.prisma": BLOG})
    assert harden_path(str(tmp_path)) == tmp_path.resolve()
    clear_cache()
    args = {"workspace_root": str(tmp_path), "model": "User"}
    assert "db.User" in TOOLS["list_models"]["handler"](args)
    assert json.loads(TOOLS["describe_model"]["handler"](args))["tableName"] == "users"
    out = json.loads(TOOLS["find_relations"]["handler"](args))
    assert [(r["from"], r["on_delete"]) for r in out["inbound"]] == [
        ("db.Profile", "CASCADE"),
        ("db.Post", "SET_NULL"),
    ]
    assert [r["name"] for r in out["relationships"]] == ["posts", "profile"]
