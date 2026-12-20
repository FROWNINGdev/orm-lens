"""Rails ``db/schema.rb``: tables, keys, the omitted ``column:``, naming, and
the commands that show them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from orm_lens.cli import main
from orm_lens.er_formats import build_d2, build_dbml, build_dot, build_plantuml
from orm_lens.mcp_server import TOOLS
from orm_lens.models import ParsedModel
from orm_lens.parser import scan_workspace
from orm_lens.rails_schema_parser import has_rails_schema, scan_rails_models, singular_forms
from orm_lens.workspace import WorkspaceError, clear_cache, harden_path

SCHEMA = '''# This file is auto-generated from the current state of the database.

ActiveRecord::Schema[8.0].define(version: 2025_01_01_000000) do
  # These are extensions that must be enabled in order to support this database
  enable_extension "pg_catalog.plpgsql"

  create_table "accounts", id: :uuid, default: -> { "gen_random_uuid()" }, force: :cascade do |t|
    t.string "username", default: "", null: false
    t.string "email", limit: 255
    t.string "tags", default: [], array: true
    t.decimal "balance", precision: 19, scale: 4
    t.datetime "created_at", null: false
    t.index ["username"], name: "index_accounts_on_username", unique: true
    t.index "lower((email)::text)", name: "index_accounts_on_lower_email", unique: true
    t.index ["email"], name: "index_accounts_partial", unique: true, where: "(email IS NOT NULL)"
  end

  create_table "people", force: :cascade do |t|
    t.string "name", comment: "Shown as \\"name, first\\""
  end

  create_table "profiles", primary_key: "account_id", id: :uuid, force: :cascade do |t|
    t.text "bio"
  end

  create_table "statuses", force: :cascade do |t|
    t.uuid "account_id", null: false
    t.bigint "person_id"
    t.bigint "reply_to_id"
    t.text "text", default: "", null: false
    t.virtual "search", type: :tsvector, as: "to_tsvector('simple', text)", stored: true
    t.check_constraint "char_length(text) < 500", name: "text_length"
  end

  create_table "statuses_tags", primary_key: ["status_id", "tag_id"], force: :cascade do |t|
    t.bigint "status_id", null: false
    t.string "tag_id", null: false
  end

  create_table "tags", id: false, force: :cascade do |t|
    t.string "name", null: false
    t.index ["name"], name: "index_tags_on_name", unique: true
  end

  create_table "taggings", id: :serial, force: :cascade do |t|
    t.string "tag_name"
  end

  add_foreign_key "profiles", "accounts", on_delete: :cascade
  add_foreign_key "statuses", "accounts", on_delete: :cascade
  add_foreign_key "statuses", "people"
  add_foreign_key "statuses", "statuses", column: "reply_to_id", on_delete: :nullify
  add_foreign_key "statuses_tags", "statuses", on_delete: :cascade
  add_foreign_key "statuses_tags", "tags", column: "tag_id", primary_key: "name", on_delete: :restrict
  add_foreign_key "taggings", "tags", column: "tag_name", primary_key: "name"
end
'''


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _models(root: Path) -> dict[str, ParsedModel]:
    return {m.name: m for _, m in scan_rails_models(root)[0]}


def _fields(model: ParsedModel) -> dict[str, Any]:
    return {f.name: f for f in model.fields}


def test_tables_columns_and_primary_keys(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, {"db/schema.rb": SCHEMA}))
    assert list(models) == ["accounts", "people", "profiles", "statuses", "statuses_tags", "tags", "taggings"]
    assert {m.app_name for m in models.values()} == {"rails"}

    accounts = _fields(models["accounts"])
    assert list(accounts) == ["id", "username", "email", "tags", "balance", "created_at"]
    assert (accounts["id"].type, accounts["id"].primary_key, accounts["id"].args) == (
        "uuid", True, "NOT NULL DEFAULT gen_random_uuid()",
    )
    assert accounts["id"].line_number == models["accounts"].line_number
    assert accounts["username"].args == 'NOT NULL UNIQUE DEFAULT ""'
    # Neither an index on an expression nor a partial one makes ``email`` unique.
    assert (accounts["email"].type, accounts["email"].args, accounts["email"].nullable) == ("string(255)", "", True)
    assert (accounts["tags"].type, accounts["tags"].args) == ("string[]", "DEFAULT []")
    assert accounts["balance"].type == "decimal(19, 4)"

    assert _fields(models["people"])["id"].type == "bigint"
    statuses = _fields(models["statuses"])
    assert statuses["search"].type == "tsvector"
    assert "text_length" not in statuses
    assert models["statuses_tags"].meta == {"primaryKey": "status_id, tag_id"}
    assert [f.name for f in models["statuses_tags"].fields if f.primary_key] == ["status_id", "tag_id"]
    assert not any(f.primary_key for f in models["tags"].fields)
    assert _fields(models["taggings"])["id"].type == "serial"

    lines = SCHEMA.splitlines()
    assert lines[models["statuses"].line_number].strip().startswith('create_table "statuses"')
    assert lines[statuses["person_id"].line_number].strip() == 't.bigint "person_id"'


def test_foreign_keys_find_their_column(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, {"db/schema.rb": SCHEMA}))
    statuses = _fields(models["statuses"])
    assert (statuses["account_id"].related_model, statuses["account_id"].on_delete) == ("accounts", "CASCADE")
    # ``people`` is irregular: the column is ``person_id``.
    assert (statuses["person_id"].related_model, statuses["person_id"].on_delete) == ("people", "NO_ACTION")
    assert (statuses["reply_to_id"].related_model, statuses["reply_to_id"].on_delete) == ("statuses", "SET_NULL")

    profile = _fields(models["profiles"])["account_id"]
    assert (profile.primary_key, profile.relation_kind, profile.on_delete) == (True, "OneToOneField", "CASCADE")

    link = _fields(models["statuses_tags"])
    assert (link["status_id"].relation_kind, link["status_id"].on_delete) == ("ForeignKey", "CASCADE")
    assert (link["tag_id"].related_model, link["tag_id"].references, link["tag_id"].on_delete) == (
        "tags", ("name",), "RESTRICT",
    )


@pytest.mark.parametrize(
    ("plural", "singular"),
    [
        ("accounts", "account"), ("categories", "category"), ("statuses", "status"),
        ("boxes", "box"), ("addresses", "address"), ("people", "person"), ("wolves", "wolf"),
        ("news", "news"), ("media_attachments", "media_attachment"),
        ("diagnoses", "diagnosis"), ("crises", "crisis"), ("theses", "thesis"), ("axes", "axis"),
        ("synopses", "synopsis"), ("parentheses", "parenthesis"), ("prognoses", "prognosis"),
    ],
)
def test_singular_forms(plural: str, singular: str) -> None:
    assert singular in singular_forms(plural)


def test_foreign_key_to_a_sis_table(tmp_path: Path) -> None:
    # Rails leaves out ``column:`` because "diagnoses".singularize is "diagnosis".
    schema = """\
ActiveRecord::Schema[8.0].define(version: 2024_01_01_000000) do
  create_table "diagnoses", force: :cascade do |t|
    t.string "code", null: false
  end

  create_table "prescriptions", force: :cascade do |t|
    t.bigint "diagnosis_id", null: false
  end

  add_foreign_key "prescriptions", "diagnoses", on_delete: :cascade
end
"""
    models = _models(_write(tmp_path, {"db/schema.rb": schema}))
    fk = _fields(models["prescriptions"])["diagnosis_id"]
    assert (fk.relation_kind, fk.related_model, fk.on_delete) == ("ForeignKey", "diagnoses", "CASCADE")


def test_diagrams(tmp_path: Path) -> None:
    index = scan_workspace(str(_write(tmp_path, {"db/schema.rb": SCHEMA})), include_other_orms=True)
    dbml = build_dbml(index)
    assert "// Rails schema exported by orm-lens" in dbml
    assert "Ref: rails.statuses.account_id > rails.accounts.id [delete: cascade]" in dbml
    assert "Ref: rails.profiles.account_id - rails.accounts.id [delete: cascade]" in dbml
    assert "Ref: rails.taggings.tag_name > rails.tags.name" in dbml
    tags = dbml[dbml.index("Table rails.tags") : dbml.index("Table rails.taggings")]
    assert "[pk]" not in tags
    assert "  id " not in tags
    for build in (build_d2, build_plantuml, build_dot):
        assert "reply_to_id" in build(index)


def test_schema_files_and_app_names(tmp_path: Path) -> None:
    small = SCHEMA.split('  create_table "people"')[0] + "end\n"
    _write(
        tmp_path,
        {
            "db/schema.rb": small,
            "db/queue_schema.rb": small.replace('"accounts"', '"solid_queue_jobs"'),
            "apps/api/db/schema.rb": small,
            "engines/billing/spec/dummy/db/schema.rb": small,
            "vendor/bundle/ruby/gems/x/db/schema.rb": small,
            "lib/db/schema.rb": "# not an Active Record dump\n",
            "web/models.py": "from django.db import models\n\n\nclass Page(models.Model):\n    pass\n",
        },
    )
    assert scan_rails_models(tmp_path)[1] == 4
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    assert [app.name for app in index.apps] == ["api", "queue", "rails", "web"]
    assert [m.name for app in index.apps if app.name == "queue" for m in app.models] == ["solid_queue_jobs"]
    assert has_rails_schema(tmp_path)


def test_django_analyses_do_not_see_rails(tmp_path: Path) -> None:
    _write(tmp_path, {"db/schema.rb": SCHEMA})
    assert scan_workspace(str(tmp_path)).apps == []


def test_cli_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path, {"db/schema.rb": SCHEMA})

    assert main(["scan", "--path", str(tmp_path)]) == 0
    statuses = json.loads(capsys.readouterr().out)["apps"][0]["models"][3]
    assert (statuses["orm"], statuses["tableName"]) == ("rails", "statuses")

    assert main(["describe", "statuses", "--path", str(tmp_path)]) == 0
    described = capsys.readouterr().out
    assert '_create_table "statuses"_' in described
    assert "Rails, table `statuses`" in described
    assert "| `account_id` | ForeignKey | **accounts** |" in described

    assert main(["hover", "statuses", "--path", str(tmp_path)]) == 0
    assert "_Rails_" in capsys.readouterr().out


def test_mcp_accepts_a_rails_only_workspace(tmp_path: Path) -> None:
    missing = harden_path(str(tmp_path))
    assert isinstance(missing, WorkspaceError)
    assert "Rails" in missing.message

    _write(tmp_path, {"db/schema.rb": SCHEMA})
    assert harden_path(str(tmp_path)) == tmp_path.resolve()
    clear_cache()
    out = json.loads(TOOLS["find_relations"]["handler"]({"workspace_root": str(tmp_path), "model": "accounts"}))
    assert [(r["from"], r["field"], r["on_delete"]) for r in out["inbound"]] == [
        ("rails.profiles", "account_id", "CASCADE"),
        ("rails.statuses", "account_id", "CASCADE"),
    ]


DUMP_FORMS = '''ActiveRecord::Schema[8.0].define(version: 2025_01_01_000000) do
  create_table "admin_people", force: :cascade do |t|
    t.string "name"
  end

  create_table "codes", id: { type: :string, limit: 32, default: -> { "gen_code()" } }, force: :cascade do |t|
    t.column "state", "enum('draft','published')", null: false
  end

  create_table "memberships", force: :cascade do |t|
    t.bigint "admin_person_id"
    t.string "code_id", limit: 32
  end

  add_foreign_key "memberships", "admin_people"
  add_foreign_key "memberships", "codes"
end
'''


def test_forms_the_dumper_writes(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, {"db/schema.rb": DUMP_FORMS}))
    # An irregular plural at the end of a name keeps its prefix.
    assert singular_forms("admin_people")[0] == "admin_person"
    memberships = _fields(models["memberships"])
    assert memberships["admin_person_id"].related_model == "admin_people"
    assert memberships["code_id"].related_model == "codes"
    # A key with more attributes comes as a hash; a type with no method, through t.column.
    codes = _fields(models["codes"])
    assert (codes["id"].type, codes["id"].primary_key, codes["id"].args) == (
        "string(32)", True, "NOT NULL DEFAULT gen_code()",
    )
    assert (codes["state"].type, codes["state"].args) == ("enum('draft','published')", "NOT NULL")
