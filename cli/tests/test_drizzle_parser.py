"""Drizzle snapshots: both drizzle-kit layouts, keys, naming, and the commands
that show them."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from orm_lens.cli import _build_mermaid, main
from orm_lens.drizzle_parser import has_drizzle_snapshot, scan_drizzle_models
from orm_lens.er_formats import build_d2, build_dbml, build_dot, build_plantuml
from orm_lens.mcp_server import TOOLS
from orm_lens.models import ParsedModel
from orm_lens.parser import scan_workspace
from orm_lens.workspace import WorkspaceError, clear_cache, harden_path

# -- drizzle-kit 0.x ---------------------------------------------------------


def _col(
    name: str,
    type: str = "text",
    *,
    pk: bool = False,
    not_null: bool = False,
    default: str | None = None,
    unique: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {"name": name, "type": type, "primaryKey": pk, "notNull": not_null or pk}
    if default is not None:
        out["default"] = default
    if unique:
        out["isUnique"] = True
        out["uniqueName"] = f"{name}_unique"
    return out


def _fk(
    table: str, columns: list[str], to: str, columns_to: list[str], on_delete: str | None = None, **extra: str
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": f"{table}_{'_'.join(columns)}_{to}_fk",
        "tableFrom": table,
        "tableTo": to,
        "columnsFrom": columns,
        "columnsTo": columns_to,
        "onUpdate": "no action",
        **extra,
    }
    if on_delete is not None:
        out["onDelete"] = on_delete
    return out


def _table(
    name: str,
    columns: list[dict[str, Any]],
    *,
    schema: str = "",
    fks: tuple[dict[str, Any], ...] = (),
    pk: tuple[str, ...] = (),
    indexes: tuple[dict[str, Any], ...] = (),
) -> tuple[str, dict[str, Any]]:
    key = f"{schema or 'public'}.{name}"
    return key, {
        "name": name,
        "schema": schema,
        "columns": {c["name"]: c for c in columns},
        "indexes": {i["name"]: i for i in indexes},
        "foreignKeys": {fk["name"]: fk for fk in fks},
        "compositePrimaryKeys": {f"{name}_pk": {"name": f"{name}_pk", "columns": list(pk)}} if pk else {},
        "uniqueConstraints": {},
        "policies": {},
        "checkConstraints": {},
        "isRLSEnabled": False,
    }


def _legacy(*tables: tuple[str, dict[str, Any]], dialect: str = "postgresql") -> str:
    return json.dumps(
        {
            "id": "b", "prevId": "a", "version": "7", "dialect": dialect,
            "tables": dict(tables), "enums": {}, "schemas": {}, "sequences": {},
            "_meta": {"columns": {}, "schemas": {}, "tables": {}},
        },
        indent=2,
    )


BLOG = _legacy(
    _table("users", [
        _col("id", "uuid", pk=True, default="gen_random_uuid()"),
        _col("email", not_null=True, unique=True),
        _col("name"),
    ]),
    _table(
        "profiles",
        [_col("user_id", "uuid", pk=True), _col("bio")],
        fks=(_fk("profiles", ["user_id"], "users", ["id"], "cascade"),),
    ),
    _table(
        "posts",
        [
            _col("id", "serial", pk=True),
            _col("author_id", "uuid"),
            _col("editor_id", "uuid"),
            _col("slug", not_null=True),
            _col("lower_title"),
        ],
        fks=(
            _fk("posts", ["author_id"], "users", ["id"], "set null"),
            _fk("posts", ["editor_id"], "users", ["id"]),
        ),
        indexes=(
            {"name": "posts_slug_idx", "isUnique": True, "concurrently": False, "method": "btree", "with": {},
             "columns": [{"expression": "slug", "isExpression": False, "asc": True, "nulls": "last"}]},
            {"name": "posts_lower_idx", "isUnique": True, "concurrently": False, "method": "btree", "with": {},
             "columns": [{"expression": "lower(title)", "isExpression": True, "asc": True, "nulls": "last"}]},
            {"name": "posts_partial_idx", "isUnique": True, "where": "author_id is not null", "concurrently": False,
             "method": "btree", "with": {},
             "columns": [{"expression": "lower_title", "isExpression": False, "asc": True, "nulls": "last"}]},
        ),
    ),
    _table("tags", [_col("name", pk=True)]),
    _table(
        "posts_tags",
        [_col("post_id", "integer", not_null=True), _col("tag", not_null=True)],
        pk=("post_id", "tag"),
        fks=(
            _fk("posts_tags", ["post_id"], "posts", ["id"], "cascade"),
            _fk("posts_tags", ["tag"], "tags", ["name"], "cascade"),
        ),
    ),
    _table("users", [_col("id", "uuid", pk=True), _col("email")], schema="auth"),
    _table(
        "accounts",
        [_col("id", "uuid", pk=True), _col("owner_id", "uuid", not_null=True)],
        fks=(_fk("accounts", ["owner_id"], "users", ["id"], "restrict", schemaTo="auth"),),
    ),
)

JOURNAL = json.dumps(
    {
        "version": "7",
        "dialect": "postgresql",
        "entries": [
            {"idx": 0, "version": "7", "when": 1, "tag": "0000_init", "breakpoints": True},
            {"idx": 1, "version": "7", "when": 2, "tag": "0001_more", "breakpoints": True},
        ],
    },
    indent=2,
)


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _blog(root: Path, out: str = "packages/db/drizzle") -> Path:
    return _write(
        root,
        {
            f"{out}/meta/_journal.json": JOURNAL,
            f"{out}/meta/0000_snapshot.json": _legacy(_table("users", [_col("id", pk=True)])),
            f"{out}/meta/0001_snapshot.json": BLOG,
            f"{out}/0000_init.sql": "",
            f"{out}/0001_more.sql": "",
        },
    )


def _models(root: Path) -> dict[str, ParsedModel]:
    return {m.name: m for _, m in scan_drizzle_models(root)[0]}


def _fields(model: ParsedModel) -> dict[str, Any]:
    return {f.name: f for f in model.fields}


def test_legacy_snapshot_columns_and_keys(tmp_path: Path) -> None:
    models = _models(_blog(tmp_path))
    assert list(models) == ["users", "profiles", "posts", "tags", "posts_tags", "auth_users", "accounts"]
    assert {m.app_name for m in models.values()} == {"db"}

    users = _fields(models["users"])
    assert (users["id"].primary_key, users["id"].nullable) == (True, False)
    assert users["id"].args == "NOT NULL DEFAULT gen_random_uuid()"
    assert users["email"].args == "NOT NULL UNIQUE"
    assert users["name"].nullable is True

    user_id = _fields(models["profiles"])["user_id"]
    assert (user_id.is_relation, user_id.related_model, user_id.relation_kind, user_id.on_delete) == (
        True, "users", "OneToOneField", "CASCADE",
    )
    posts = _fields(models["posts"])
    assert (posts["author_id"].relation_kind, posts["author_id"].on_delete) == ("ForeignKey", "SET_NULL")
    assert (posts["author_id"].key_columns, posts["author_id"].references) == (("author_id",), ("id",))
    # Without ON DELETE the database takes no action.
    assert posts["editor_id"].on_delete == "NO_ACTION"
    # Only a plain unique index makes a column unique: not an expression, not a partial one.
    assert [name for name, f in posts.items() if "UNIQUE" in f.args] == ["slug"]

    link = models["posts_tags"]
    assert link.meta == {"dialect": "postgresql", "primaryKey": "post_id, tag"}
    assert [f.name for f in link.fields if f.primary_key] == ["post_id", "tag"]

    auth = models["auth_users"]
    assert (auth.table_name, auth.meta["schema"]) == ("auth.users", "auth")
    owner = _fields(models["accounts"])["owner_id"]
    assert (owner.related_model, owner.on_delete) == ("auth_users", "RESTRICT")


def test_line_numbers_point_into_the_snapshot(tmp_path: Path) -> None:
    models = _models(_blog(tmp_path))
    lines = BLOG.splitlines()
    posts = models["posts"]
    assert lines[posts.line_number].strip() == '"public.posts": {'
    assert lines[_fields(posts)["slug"].line_number].strip() == '"slug": {'
    assert posts.file_path.endswith(os.path.join("meta", "0001_snapshot.json"))


def test_the_journal_picks_the_snapshot(tmp_path: Path) -> None:
    _blog(tmp_path)
    meta = tmp_path / "packages" / "db" / "drizzle" / "meta"
    # A leftover with a higher number is not the latest migration.
    (meta / "0005_snapshot.json").write_text(_legacy(_table("stale", [_col("id", pk=True)])), encoding="utf-8")
    assert "posts" in _models(tmp_path)
    # Without a readable journal the highest name stands in.
    (meta / "_journal.json").write_text("{", encoding="utf-8")
    assert list(_models(tmp_path)) == ["stale"]


# -- drizzle-kit 1.x ---------------------------------------------------------


def _ddl(*entities: dict[str, Any], dialect: str = "sqlite") -> str:
    return json.dumps(
        {"version": "7", "dialect": dialect, "id": "b", "prevIds": ["a"], "ddl": list(entities), "renames": []},
        indent=2,
    )


def _e(kind: str, **fields: Any) -> dict[str, Any]:
    return {**fields, "entityType": kind}


SQLITE = _ddl(
    _e("tables", name="user"),
    _e("tables", name="session"),
    _e("tables", name="member"),
    _e("columns", table="user", name="id", type="text", notNull=False, autoincrement=False, default=None),
    _e("columns", table="user", name="email", type="text", notNull=True, autoincrement=False, default=None),
    _e("columns", table="user", name="handle", type="text", notNull=True, autoincrement=False, default="'x'"),
    _e("columns", table="session", name="id", type="text", notNull=True, autoincrement=False, default=None),
    _e("columns", table="session", name="user_id", type="text", notNull=True, autoincrement=False, default=None),
    _e("columns", table="member", name="user_id", type="text", notNull=True, autoincrement=False, default=None),
    _e("columns", table="member", name="team", type="text", notNull=True, autoincrement=False, default=None),
    _e("pks", table="user", name="user_pk", columns=["id"], nameExplicit=False),
    _e("pks", table="session", name="session_pk", columns=["id"], nameExplicit=False),
    _e("pks", table="member", name="member_pk", columns=["user_id", "team"], nameExplicit=False),
    _e("indexes", table="user", name="user_email_unique", isUnique=True, where=None, origin="manual",
       columns=[{"value": "email", "isExpression": False}]),
    _e("uniques", table="user", name="user_handle_unique", columns=["handle"], nameExplicit=False),
    _e("fks", table="session", name="session_user_fk", columns=["user_id"], tableTo="user", columnsTo=["id"],
       onUpdate="NO ACTION", onDelete="CASCADE", nameExplicit=False),
    _e("fks", table="member", name="member_user_fk", columns=["user_id"], tableTo="user", columnsTo=["id"],
       onUpdate="NO ACTION", onDelete="SET NULL", nameExplicit=False),
)


def _folders(root: Path, out: str = "drizzle") -> Path:
    return _write(
        root,
        {
            f"{out}/20250101000000_init/snapshot.json": _ddl(_e("tables", name="old")),
            f"{out}/20250101000000_init/migration.sql": "",
            f"{out}/20250201000000_more/snapshot.json": SQLITE,
            f"{out}/20250201000000_more/migration.sql": "",
        },
    )


def test_drizzle_kit_1_folders(tmp_path: Path) -> None:
    models = _models(_folders(tmp_path))
    assert list(models) == ["user", "session", "member"]
    assert {m.app_name for m in models.values()} == {"drizzle"}
    user = _fields(models["user"])
    assert [n for n, f in user.items() if f.primary_key] == ["id"]
    assert (user["email"].args, user["handle"].args) == ("NOT NULL UNIQUE", "NOT NULL UNIQUE DEFAULT 'x'")
    session = _fields(models["session"])["user_id"]
    assert (session.related_model, session.relation_kind, session.on_delete) == (
        "user", "ForeignKey", "CASCADE",
    )
    # Part of a composite primary key: not one-to-one.
    member = _fields(models["member"])["user_id"]
    assert (member.relation_kind, member.on_delete) == ("ForeignKey", "SET_NULL")
    assert models["member"].meta == {"dialect": "sqlite", "primaryKey": "user_id, team"}

    lines = SQLITE.splitlines()
    assert lines[models["session"].line_number].strip() == "{"
    assert '"name": "session"' in lines[models["session"].line_number + 1]


def test_a_1x_folder_wins_over_the_meta_it_was_upgraded_from(tmp_path: Path) -> None:
    _blog(tmp_path, out="drizzle")
    _folders(tmp_path)
    assert list(_models(tmp_path)) == ["user", "session", "member"]


# -- Keys and names ----------------------------------------------------------


def test_two_keys_on_one_column_both_stay(tmp_path: Path) -> None:
    snapshot = _legacy(
        _table("a", [_col("id", "integer", pk=True)]),
        _table("b", [_col("id", "integer", pk=True), _col("slug", "integer", not_null=True, unique=True)]),
        _table(
            "share",
            [_col("id", "integer", pk=True), _col("owner_id", "integer", not_null=True)],
            fks=(
                _fk("share", ["owner_id"], "a", ["id"], "cascade"),
                _fk("share", ["owner_id"], "b", ["slug"], "cascade"),
            ),
        ),
    )
    _write(tmp_path, {"drizzle/meta/_journal.json": JOURNAL, "drizzle/meta/0001_snapshot.json": snapshot})
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    dbml = build_dbml(index)
    assert "Ref: drizzle.share.owner_id > drizzle.a.id [delete: cascade]" in dbml
    assert "Ref: drizzle.share.owner_id > drizzle.b.slug [delete: cascade]" in dbml
    share = _fields(index.apps[0].models[2])
    assert share["share_owner_id_b_fk"].type == "relationship"


def test_composite_keys_and_a_table_without_a_primary_key(tmp_path: Path) -> None:
    snapshot = _legacy(
        _table("org", [_col("region", not_null=True), _col("code", "integer", not_null=True)], pk=("region", "code")),
        _table(
            "team",
            [_col("id", "integer", pk=True), _col("region", not_null=True), _col("org_code", "integer", not_null=True)],
            fks=(_fk("team", ["region", "org_code"], "org", ["region", "code"], "cascade"),),
        ),
        _table("token", [_col("expires", "timestamp"), _col("token", not_null=True, unique=True)]),
        _table(
            "use",
            [_col("id", "integer", pk=True), _col("t", not_null=True)],
            fks=(_fk("use", ["t"], "token", ["token"]),),
        ),
    )
    _write(tmp_path, {"db/meta/_journal.json": JOURNAL, "db/meta/0001_snapshot.json": snapshot})
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    dbml = build_dbml(index)
    assert "Ref: drizzle.team.(region, org_code) > drizzle.org.(region, code) [delete: cascade]" in dbml
    assert "Ref: drizzle.use.t > drizzle.token.token" in dbml
    token = dbml[dbml.index("Table drizzle.token") : dbml.index("Table drizzle.use")]
    assert "[pk]" not in token
    assert "  id " not in token
    for build in (build_d2, build_plantuml, build_dot):
        text = build(index)
        assert "Integer" not in text  # the type of a made-up ``id``
        assert "expires" in text


def test_a_dotted_table_name_is_not_a_model_path(tmp_path: Path) -> None:
    # midday: pgTable("auth.users") is a table of that name in ``public``.
    snapshot = _legacy(
        _table("users", [_col("id", "uuid", pk=True)]),
        ("public.auth.users", _table("auth.users", [_col("id", "uuid", pk=True)])[1]),
        _table("auth_users", [_col("id", "uuid", pk=True)]),
        _table(
            "teams",
            [_col("id", "uuid", pk=True), _col("owner", "uuid")],
            fks=(_fk("teams", ["owner"], "auth.users", ["id"], "cascade"),),
        ),
    )
    _write(tmp_path, {"drizzle/meta/_journal.json": JOURNAL, "drizzle/meta/0001_snapshot.json": snapshot})
    models = _models(tmp_path)
    assert [(name, m.table_name) for name, m in models.items()] == [
        ("users", "users"), ("auth_users_2", "auth.users"), ("auth_users", "auth_users"), ("teams", "teams"),
    ]
    assert _fields(models["teams"])["owner"].related_model == "auth_users_2"


def test_app_names_are_unique(tmp_path: Path) -> None:
    for out in ("packages/db/drizzle", "services/db/migrations", "apps/web/src/db/migrations"):
        _blog(tmp_path, out)
    _write(tmp_path, {"web/models.py": "from django.db import models\n\n\nclass Page(models.Model):\n    pass\n"})
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    assert [app.name for app in index.apps] == [
        "apps_web_src_db_migrations", "packages_db_drizzle", "services_db_migrations", "web",
    ]


def test_skipped_directories_excludes_and_unreadable_snapshots(tmp_path: Path) -> None:
    _blog(tmp_path, "node_modules/lib/drizzle")
    _blog(tmp_path, "tests/drizzle")
    _blog(tmp_path, "vendored/drizzle")
    _write(tmp_path, {"broken/drizzle/meta/_journal.json": JOURNAL, "broken/drizzle/meta/0001_snapshot.json": "{"})
    models, read = scan_drizzle_models(tmp_path, exclude_globs=["vendored/*"])
    assert (models, read) == ([], 1)
    assert has_drizzle_snapshot(tmp_path)


def test_only_regular_files_are_read(tmp_path: Path) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("no named pipes here")
    meta = tmp_path / "drizzle" / "meta"
    meta.mkdir(parents=True)
    (meta / "_journal.json").write_text(JOURNAL, encoding="utf-8")
    os.mkfifo(meta / "0001_snapshot.json")
    assert scan_drizzle_models(tmp_path) == ([], 0)


def test_symlink_outside_the_workspace_is_not_read(tmp_path: Path) -> None:
    outside = _blog(tmp_path / "outside", "drizzle")
    inside = tmp_path / "inside"
    inside.mkdir()
    try:
        (inside / "drizzle").symlink_to(outside / "drizzle", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available here")
    assert scan_drizzle_models(inside) == ([], 0)


# -- Commands ----------------------------------------------------------------


def test_django_analyses_do_not_see_drizzle(tmp_path: Path) -> None:
    _blog(tmp_path)
    assert scan_workspace(str(tmp_path)).apps == []
    assert scan_workspace(str(tmp_path), include_sqlalchemy=True).apps == []


def test_diagrams_draw_key_columns_and_edges(tmp_path: Path) -> None:
    index = scan_workspace(str(_blog(tmp_path)), include_other_orms=True)
    dbml = build_dbml(index)
    assert "// Drizzle schema exported by orm-lens" in dbml
    assert "Ref: db.profiles.user_id - db.users.id [delete: cascade]" in dbml
    assert "Ref: db.posts.author_id > db.users.id [delete: set null]" in dbml
    assert "Ref: db.posts_tags.tag > db.tags.name [delete: cascade]" in dbml
    assert "Ref: db.accounts.owner_id > db.auth_users.id [delete: restrict]" in dbml
    assert "    uuid author_id" in _build_mermaid(index)
    for build in (build_d2, build_plantuml, build_dot):
        assert "author_id" in build(index)


def test_prisma_and_drizzle_stay_apart(tmp_path: Path) -> None:
    _blog(tmp_path, "apps/api/drizzle")
    _write(
        tmp_path,
        {
            "apps/web/prisma/schema.prisma": (
                'datasource db {\n  provider = "postgresql"\n  url = env("URL")\n}\n'
                "model users {\n id Int @id\n posts posts[]\n}\n"
                "model posts {\n id Int @id\n authorId Int\n author users @relation(fields: [authorId], references: [id])\n}\n"
            )
        },
    )
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    assert [app.name for app in index.apps] == ["api", "web"]
    dbml = build_dbml(index)
    assert "// Prisma + Drizzle schema exported by orm-lens" in dbml
    assert "Ref: api.posts.author_id > api.users.id [delete: set null]" in dbml
    assert "Ref: web.posts.authorId > web.users.id [delete: restrict]" in dbml
    assert "Ref: api.posts.author_id > web." not in dbml


def test_cli_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _blog(tmp_path)

    assert main(["list", "--path", str(tmp_path)]) == 0
    assert capsys.readouterr().out.split()[:3] == ["db.users", "db.profiles", "db.posts"]

    assert main(["scan", "--path", str(tmp_path)]) == 0
    posts = json.loads(capsys.readouterr().out)["apps"][0]["models"][2]
    assert (posts["orm"], posts["tableName"]) == ("drizzle", "posts")
    author = next(f for f in posts["fields"] if f["name"] == "author_id")
    assert (author["isRelation"], author["nullable"], author["keyColumns"]) == (True, True, ["author_id"])

    assert main(["describe", "posts", "--path", str(tmp_path)]) == 0
    described = capsys.readouterr().out
    assert '_pgTable("posts")_' in described
    assert "Drizzle, table `posts`" in described
    assert "| `author_id` | ForeignKey | **users** |" in described

    assert main(["describe", "auth_users", "--path", str(tmp_path)]) == 0
    assert '_pgSchema("auth").table("users")_' in capsys.readouterr().out

    assert main(["hover", "posts", "--path", str(tmp_path)]) == 0
    hover = capsys.readouterr().out
    assert "_Drizzle_" in hover
    assert "models.Model" not in hover


def test_mcp_accepts_a_drizzle_only_workspace(tmp_path: Path) -> None:
    missing = harden_path(str(tmp_path))
    assert isinstance(missing, WorkspaceError)
    assert "Drizzle" in missing.message

    _blog(tmp_path)
    # The SQL migrations next to it would let the workspace in as well.
    assert has_drizzle_snapshot(tmp_path)
    assert harden_path(str(tmp_path)) == tmp_path.resolve()
    clear_cache()
    args = {"workspace_root": str(tmp_path), "model": "users"}
    assert "db.users" in TOOLS["list_models"]["handler"](args)
    assert json.loads(TOOLS["describe_model"]["handler"](args))["tableName"] == "users"
    out = json.loads(TOOLS["find_relations"]["handler"](args))
    assert [(r["from"], r["on_delete"]) for r in out["inbound"]] == [
        ("db.profiles", "CASCADE"),
        ("db.posts", "SET_NULL"),
        ("db.posts", "NO_ACTION"),
    ]


def test_a_column_named_like_a_property_has_its_own_line(tmp_path: Path) -> None:
    snapshot = _legacy(_table("things", [_col("id", "uuid", pk=True), _col("type"), _col("name")]))
    _write(tmp_path, {"drizzle/meta/_journal.json": JOURNAL, "drizzle/meta/0001_snapshot.json": snapshot})
    lines = snapshot.splitlines()
    fields = _fields(_models(tmp_path)["things"])
    for name in ("id", "type", "name"):
        assert lines[fields[name].line_number].strip() == f'"{name}": {{', name


def test_a_missing_target_keeps_its_schema(tmp_path: Path) -> None:
    snapshot = _legacy(
        _table("users", [_col("id", "uuid", pk=True)]),
        _table(
            "accounts",
            [_col("id", "uuid", pk=True), _col("owner_id", "uuid")],
            fks=(_fk("accounts", ["owner_id"], "users", ["id"], "cascade", schemaTo="auth"),),
        ),
    )
    _write(tmp_path, {"drizzle/meta/_journal.json": JOURNAL, "drizzle/meta/0001_snapshot.json": snapshot})
    assert _fields(_models(tmp_path)["accounts"])["owner_id"].related_model == "auth.users"
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    assert "owner_id" not in [line for line in build_dbml(index).splitlines() if line.startswith("Ref:")].__str__()
    assert "accounts }o--||" not in _build_mermaid(index)


def test_keys_stay_inside_their_schema(tmp_path: Path) -> None:
    # A table named "self", and a key to a table this snapshot does not
    # have while a Prisma schema next to it does.
    snapshot = _legacy(
        _table("self", [_col("id", "uuid", pk=True)]),
        _table(
            "sessions",
            [_col("id", "uuid", pk=True), _col("self_id", "uuid"), _col("user_id", "uuid")],
            fks=(
                _fk("sessions", ["self_id"], "self", ["id"], "cascade"),
                _fk("sessions", ["user_id"], "users", ["id"], "cascade"),
            ),
        ),
    )
    _write(
        tmp_path,
        {
            "drizzle/meta/_journal.json": JOURNAL,
            "drizzle/meta/0001_snapshot.json": snapshot,
            "prisma/schema.prisma": (
                'datasource db {\n  provider = "postgresql"\n  url = env("DB")\n}\n\n'
                "model users {\n  id String @id\n}\n"
            ),
        },
    )
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    refs = [line for line in build_dbml(index).splitlines() if line.startswith("Ref:")]
    assert refs == ["Ref: drizzle.sessions.self_id > drizzle.self.id [delete: cascade]"]
    mermaid = _build_mermaid(index)
    assert "self_id" in mermaid and "user_id [" not in mermaid


def test_a_journal_that_is_not_a_file_is_not_read(tmp_path: Path) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("no named pipes here")
    meta = tmp_path / "drizzle" / "meta"
    meta.mkdir(parents=True)
    os.mkfifo(meta / "_journal.json")
    (meta / "0001_snapshot.json").write_text(BLOG, encoding="utf-8")
    models, read = scan_drizzle_models(tmp_path)
    assert read == 1 and len(models) == 7


def test_describe_keeps_a_dot_in_the_table_name(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    snapshot = _legacy(("public.auth.users", _table("auth.users", [_col("id", "uuid", pk=True)])[1]))
    _write(tmp_path, {"drizzle/meta/_journal.json": JOURNAL, "drizzle/meta/0001_snapshot.json": snapshot})
    assert main(["describe", "auth_users", "--path", str(tmp_path)]) == 0
    assert 'pgTable("auth.users")' in capsys.readouterr().out


def test_a_non_ascii_column_key_has_its_own_line(tmp_path: Path) -> None:
    raw = json.loads(_legacy(_table("menu", [_col("id", pk=True), _col("café"), _col("prix")])))
    # drizzle-kit writes the key as is; an escaped one is valid JSON too.
    for ascii_only in (False, True):
        root = tmp_path / str(ascii_only)
        snapshot = json.dumps(raw, indent=2, ensure_ascii=ascii_only)
        _write(root, {"drizzle/meta/_journal.json": JOURNAL, "drizzle/meta/0001_snapshot.json": snapshot})
        lines = snapshot.splitlines()
        fields = _fields(_models(root)["menu"])
        for name in ("café", "prix"):
            line = lines[fields[name].line_number].strip()
            assert line.endswith(": {") and line != '"columns": {', (ascii_only, name, line)
