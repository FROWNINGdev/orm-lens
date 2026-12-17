"""Plain-SQL migration risks: discovery per tool, each rule, each precision case.

The cases mirror what a run over Cal.com, Documenso, Umami, Langfuse,
Trigger.dev (Prisma), lobe-chat and openstatus (Drizzle) hit.
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path

from orm_lens.cli import main
from orm_lens.sql_migration_risk import analyze_sql_migration_risks

NN = "sql_add_column_not_null_no_default"
INIT = 'CREATE TABLE "User" ("id" TEXT NOT NULL, CONSTRAINT "User_pkey" PRIMARY KEY ("id"));\n'


def _prisma(tmp_path: Path, *bodies: str, provider: str = "postgresql") -> Path:
    migrations = tmp_path / "prisma" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "migration_lock.toml").write_text(f'provider = "{provider}"\n', encoding="utf-8")
    for i, body in enumerate((INIT, *bodies)):
        folder = migrations / f"2024010100000{i}_step{i}"
        folder.mkdir()
        (folder / "migration.sql").write_text(body, encoding="utf-8")
    return tmp_path


def _rules(root: Path) -> dict[str, list]:
    out: dict[str, list] = {}
    for f in analyze_sql_migration_risks(str(root)):
        out.setdefault(f.rule, []).append(f)
    return out


# -- Prisma ------------------------------------------------------------------


def test_prisma_not_null_without_default_is_critical(tmp_path: Path) -> None:
    body = (
        "/*\n  Warnings:\n\n  - Added the required column `email` to the `User` table without a default value.\n*/\n"
        '-- AlterTable\nALTER TABLE "User" ADD COLUMN "email" TEXT NOT NULL;\n'
    )
    (f,) = _rules(_prisma(tmp_path, body))[NN]
    assert (f.severity, f.app, f.model, f.field, f.line_number) == ("critical", "prisma", "User", "email", 7)
    assert f.migration == "20240101000001_step1"


def test_first_migration_runs_on_an_empty_database(tmp_path: Path) -> None:
    migrations = tmp_path / "prisma" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "migration_lock.toml").write_text('provider = "postgresql"\n', encoding="utf-8")
    (migrations / "0_init").mkdir()
    (migrations / "0_init" / "migration.sql").write_text(
        'ALTER TABLE "User" ADD COLUMN "email" TEXT NOT NULL;\nCREATE INDEX "i" ON "User"("email");\n',
        encoding="utf-8",
    )
    assert analyze_sql_migration_risks(str(tmp_path)) == []


def test_default_generated_and_serial_columns_are_filled(tmp_path: Path) -> None:
    body = (
        'ALTER TABLE "User" ADD COLUMN "a" TEXT NOT NULL DEFAULT \'x\',\n'
        'ADD COLUMN "b" INTEGER NOT NULL GENERATED ALWAYS AS IDENTITY,\n'
        'ADD COLUMN "c" BIGSERIAL NOT NULL,\n'
        'ADD COLUMN "d" TEXT DEFAULT \'NOT NULL\',\n'
        'ADD COLUMN "e" TIMESTAMP(3) NOT NULL DEFAULT NOW();\n'
    )
    assert NN not in _rules(_prisma(tmp_path, body))


def test_hand_fixed_backfill_is_not_critical(tmp_path: Path) -> None:
    # Cal.com 20241119132536: nullable, UPDATE, then SET NOT NULL.
    body = (
        'ALTER TABLE "User" ADD COLUMN "locale" TEXT;\n'
        'UPDATE "User" SET "locale" = \'en\';\n'
        'ALTER TABLE "User" ALTER COLUMN "locale" SET NOT NULL;\n'
    )
    rules = _rules(_prisma(tmp_path, body))
    assert NN not in rules
    (f,) = rules["sql_set_not_null_scans_table"]
    assert (f.model, f.field) == ("User", "locale")


def test_drop_and_re_add_as_not_null_is_critical(tmp_path: Path) -> None:
    # Trigger.dev 20231121155237: Prisma recreates a column whose type changed.
    body = 'ALTER TABLE "User" DROP COLUMN "value",\nADD COLUMN     "value" BYTEA NOT NULL;\n'
    rules = _rules(_prisma(tmp_path, body))
    assert [f.severity for f in rules[NN]] == ["critical"]
    assert [f.field for f in rules["sql_drop_column_breaks_running_code"]] == ["value"]


def test_emptied_table_downgrades_to_warning(tmp_path: Path) -> None:
    # Langfuse 20240807111359: DELETE FROM, then a NOT NULL column.
    body = 'DELETE FROM "User";\nALTER TABLE "User" ADD COLUMN "org" TEXT NOT NULL;\n'
    (f,) = _rules(_prisma(tmp_path, body))[NN]
    assert (f.severity, f.confidence) == ("warning", "medium")


def test_table_created_in_the_same_migration_is_empty(tmp_path: Path) -> None:
    body = (
        'CREATE TABLE "Team" ("id" TEXT NOT NULL);\n'
        'ALTER TABLE "Team" ADD COLUMN "slug" TEXT NOT NULL;\n'
        'CREATE UNIQUE INDEX "Team_slug_key" ON "Team"("slug");\n'
        'ALTER TABLE "Team" ADD CONSTRAINT "Team_user_fkey" FOREIGN KEY ("id") REFERENCES "User"("id");\n'
    )
    assert analyze_sql_migration_risks(str(_prisma(tmp_path, body))) == []


def test_lock_rules_on_existing_tables(tmp_path: Path) -> None:
    body = (
        'CREATE INDEX "User_email_idx" ON "public"."User"("email");\n'
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS "User_name_idx" ON "User"("name");\n'
        'ALTER TABLE "User" ADD CONSTRAINT "User_team_fkey" FOREIGN KEY ("teamId") REFERENCES "Team"("id");\n'
        'ALTER TABLE "User" ADD CONSTRAINT "User_v_fkey" FOREIGN KEY ("v") REFERENCES "V"("id") NOT VALID;\n'
        'ALTER TABLE "User" ADD CONSTRAINT "User_age_check" CHECK ("age" > 0);\n'
        'ALTER TABLE "User" ADD CONSTRAINT "User_email_key" UNIQUE ("email");\n'
        'ALTER TABLE "User" ADD CONSTRAINT "User_name_key" UNIQUE USING INDEX "User_name_idx";\n'
        'ALTER TABLE "User" ALTER COLUMN "age" SET DATA TYPE BIGINT;\n'
    )
    rules = _rules(_prisma(tmp_path, body))
    assert [f.line_number for f in rules["sql_create_index_locks_table"]] == [1]
    assert len(rules["sql_add_foreign_key_validates_rows"]) == 1
    assert len(rules["sql_add_check_constraint_validates_rows"]) == 1
    assert len(rules["sql_add_unique_constraint_locks_and_may_fail"]) == 1
    assert [f.field for f in rules["sql_alter_column_type_rewrites"]] == ["age"]
    assert all(f.severity == "warning" for fs in rules.values() for f in fs)


def test_renames_and_drops(tmp_path: Path) -> None:
    body = (
        'ALTER TABLE "User" RENAME COLUMN "name" TO "fullName";\n'
        'ALTER TABLE IF EXISTS "VerificationRequest" RENAME TO "VerificationToken";\n'
        'ALTER TABLE "User" RENAME CONSTRAINT "a" TO "b";\n'
        'DROP TABLE "Legacy";\n'
    )
    rules = _rules(_prisma(tmp_path, body))
    (col,) = rules["sql_rename_column_breaks_running_code"]
    assert (col.old_name, col.field) == ("name", "fullName")
    (table,) = rules["sql_rename_table_breaks_running_code"]
    assert (table.old_name, table.model) == ("VerificationRequest", "VerificationRequest")
    assert [f.model for f in rules["sql_drop_table_breaks_running_code"]] == ["Legacy"]


def test_mysql_fills_not_null_and_builds_indexes_online(tmp_path: Path) -> None:
    body = (
        "ALTER TABLE `User` ADD COLUMN `email` VARCHAR(191) NOT NULL;\n"
        "CREATE INDEX `User_email_idx` ON `User`(`email`);\n"
        "ALTER TABLE `User` MODIFY `age` BIGINT NOT NULL;\n"
        "ALTER TABLE `User` ADD CONSTRAINT `f` FOREIGN KEY (`t`) REFERENCES `Team`(`id`);\n"
    )
    rules = _rules(_prisma(tmp_path, body, provider="mysql"))
    assert NN not in rules and "sql_create_index_locks_table" not in rules
    assert [f.field for f in rules["sql_alter_column_type_rewrites"]] == ["age"]
    assert "sql_add_foreign_key_validates_rows" in rules


def test_sqlite_redefine_is_a_rebuild(tmp_path: Path) -> None:
    body = (
        "PRAGMA foreign_keys=OFF;\n"
        'CREATE TABLE "new_User" ("id" TEXT NOT NULL PRIMARY KEY, "email" TEXT NOT NULL);\n'
        'INSERT INTO "new_User" ("id") SELECT "id" FROM "User";\n'
        'DROP TABLE "User";\n'
        'ALTER TABLE "new_User" RENAME TO "User";\n'
        'CREATE UNIQUE INDEX "User_email_key" ON "User"("email");\n'
        "PRAGMA foreign_keys=ON;\n"
    )
    assert analyze_sql_migration_risks(str(_prisma(tmp_path, body, provider="sqlite"))) == []


# -- Drizzle -----------------------------------------------------------------


def _drizzle(tmp_path: Path, dialect: str, tags_and_bodies: list[tuple[str, str]]) -> Path:
    folder = tmp_path / "drizzle"
    (folder / "meta").mkdir(parents=True)
    entries = [{"idx": i, "tag": tag, "when": 1716982944425 + i} for i, (tag, _) in enumerate(tags_and_bodies)]
    (folder / "meta" / "_journal.json").write_text(json.dumps({"dialect": dialect, "entries": entries}), encoding="utf-8")
    for tag, body in tags_and_bodies:
        (folder / f"{tag}.sql").write_text(body, encoding="utf-8")
    return tmp_path


def test_drizzle_follows_the_journal_and_unwraps_do_blocks(tmp_path: Path) -> None:
    root = _drizzle(tmp_path, "postgresql", [
        ("0000_init", 'CREATE TABLE IF NOT EXISTS "users" ("id" text PRIMARY KEY NOT NULL);'),
        ("0001_posts", (
            'CREATE TABLE IF NOT EXISTS "posts" ("id" text PRIMARY KEY NOT NULL, "user_id" text);\n'
            "--> statement-breakpoint\n"
            'ALTER TABLE "users" ADD COLUMN "handle" text NOT NULL;--> statement-breakpoint\n'
            "DO $$ BEGIN\n"
            ' ALTER TABLE "users" ADD CONSTRAINT "users_x_fk" FOREIGN KEY ("x") REFERENCES "posts"("id");\n'
            "EXCEPTION\n WHEN duplicate_object THEN null;\nEND $$;\n"
        )),
    ])
    rules = _rules(root)
    (nn,) = rules[NN]
    assert (nn.app, nn.migration, nn.line_number) == ("drizzle", "0001_posts", 3)
    (fk,) = rules["sql_add_foreign_key_validates_rows"]
    assert (fk.model, fk.line_number) == ("users", 5)


def test_drizzle_sqlite_set_aside_rebuild(tmp_path: Path) -> None:
    # openstatus 0003: rename t to t_old, drop t_old, create t again.
    root = _drizzle(tmp_path, "sqlite", [
        ("0000_init", "CREATE TABLE `incident` (`id` integer PRIMARY KEY NOT NULL);"),
        ("0001_rebuild", (
            "ALTER TABLE `incident` RENAME TO `incident_old`;--> statement-breakpoint\n"
            "DROP TABLE `incident_old`;--> statement-breakpoint\n"
            "CREATE TABLE `incident` (`id` integer PRIMARY KEY NOT NULL, `title` text NOT NULL);\n"
        )),
    ])
    assert analyze_sql_migration_risks(str(root)) == []


def test_function_bodies_and_strings_are_not_statements(tmp_path: Path) -> None:
    body = (
        "CREATE FUNCTION wipe() RETURNS trigger AS $body$\n"
        "BEGIN DELETE FROM \"User\"; ALTER TABLE \"User\" DROP COLUMN \"x\"; RETURN NEW; END;\n"
        "$body$ LANGUAGE plpgsql;\n"
        "COMMENT ON TABLE \"User\" IS 'DROP TABLE \"User\"; ALTER TABLE x ADD COLUMN y int NOT NULL';\n"
        "/* ALTER TABLE \"User\" ADD COLUMN \"z\" TEXT NOT NULL; */\n"
    )
    assert analyze_sql_migration_risks(str(_prisma(tmp_path, body))) == []


# -- file-based tools --------------------------------------------------------


def test_flyway_orders_by_version(tmp_path: Path) -> None:
    folder = tmp_path / "src" / "main" / "resources" / "db" / "migration"
    folder.mkdir(parents=True)
    (folder / "V10__add_email.sql").write_text("ALTER TABLE users ADD COLUMN email text NOT NULL;", encoding="utf-8")
    (folder / "V2__init.sql").write_text("CREATE TABLE users (id bigint PRIMARY KEY);", encoding="utf-8")
    (folder / "V1__base.sql").write_text("CREATE TABLE things (id bigint);", encoding="utf-8")
    (folder / "R__views.sql").write_text("ALTER TABLE users ADD COLUMN v text NOT NULL;", encoding="utf-8")
    (f,) = analyze_sql_migration_risks(str(tmp_path))
    assert (f.app, f.migration, f.model) == ("flyway", "V10__add_email", "users")


def test_explicit_column_names_can_be_constraint_words(tmp_path: Path) -> None:
    folder = tmp_path / "migrations"
    folder.mkdir()
    (folder / "000001_init.up.sql").write_text(
        "CREATE TABLE settings (id bigserial PRIMARY KEY, index integer);", encoding="utf-8"
    )
    (folder / "000002_add.up.sql").write_text(
        "ALTER TABLE settings ADD COLUMN key text NOT NULL;\n"
        "ALTER TABLE settings ADD COLUMN IF NOT EXISTS unique integer NOT NULL;\n"
        "ALTER TABLE settings DROP COLUMN IF EXISTS index;",
        encoding="utf-8",
    )
    (folder / "000003_drop.up.sql").write_text(
        "ALTER TABLE settings DROP COLUMN key;\n"
        "ALTER TABLE settings DROP CONSTRAINT settings_pkey;",
        encoding="utf-8",
    )
    rules = _rules(tmp_path)
    assert sorted(f.field for f in rules[NN]) == ["key", "unique"]
    assert sorted(f.field for f in rules["sql_drop_column_breaks_running_code"]) == ["index", "key"]


def test_golang_migrate_reads_only_up_files(tmp_path: Path) -> None:
    folder = tmp_path / "db" / "migrations" / "postgres"
    folder.mkdir(parents=True)
    (folder / "000001_init.up.sql").write_text("CREATE TABLE teams (id text);", encoding="utf-8")
    (folder / "000001_init.down.sql").write_text("DROP TABLE teams;", encoding="utf-8")
    (folder / "000002_drop.up.sql").write_text("ALTER TABLE teams DROP COLUMN name;", encoding="utf-8")
    (folder / "000002_drop.down.sql").write_text("ALTER TABLE teams ADD COLUMN name text NOT NULL;", encoding="utf-8")
    (f,) = analyze_sql_migration_risks(str(tmp_path))
    assert (f.app, f.rule, f.migration) == ("golang-migrate", "sql_drop_column_breaks_running_code", "000002_drop")


def test_goose_and_dbmate_skip_the_down_section(tmp_path: Path) -> None:
    goose = tmp_path / "sql" / "schema"
    goose.mkdir(parents=True)
    (goose / "001_init.sql").write_text("-- +goose Up\nCREATE TABLE a (id int);\n-- +goose Down\nDROP TABLE a;\n", encoding="utf-8")
    (goose / "002_add.sql").write_text(
        "-- +goose Up\nALTER TABLE a ADD COLUMN b int NOT NULL;\n-- +goose Down\nALTER TABLE a DROP COLUMN b;\n",
        encoding="utf-8",
    )
    dbmate = tmp_path / "db" / "migrations"
    dbmate.mkdir(parents=True)
    (dbmate / "20240101_init.sql").write_text("-- migrate:up\nCREATE TABLE c (id int);\n", encoding="utf-8")
    (dbmate / "20240102_rename.sql").write_text(
        "-- migrate:up\nALTER TABLE c RENAME TO d;\n\n-- migrate:down\nDROP TABLE d;\n", encoding="utf-8"
    )
    found = sorted((f.app, f.rule, f.line_number) for f in analyze_sql_migration_risks(str(tmp_path)))
    assert found == [
        ("dbmate", "sql_rename_table_breaks_running_code", 2),
        ("goose", NN, 2),
    ]


def test_supabase_migrations(tmp_path: Path) -> None:
    folder = tmp_path / "supabase" / "migrations"
    folder.mkdir(parents=True)
    (folder / "20240101000000_remote_schema.sql").write_text("create table public.profiles (id uuid);", encoding="utf-8")
    (folder / "20240201000000_index.sql").write_text("create index profiles_id_idx on public.profiles (id);", encoding="utf-8")
    (f,) = analyze_sql_migration_risks(str(tmp_path))
    assert (f.app, f.rule, f.model) == ("supabase", "sql_create_index_locks_table", "profiles")


def test_dependencies_are_not_scanned(tmp_path: Path) -> None:
    for skip in ("node_modules/pkg/prisma/migrations", "vendor/github.com/x/migrations"):
        folder = tmp_path / skip
        folder.mkdir(parents=True)
        (folder / "000001_a.up.sql").write_text("CREATE TABLE a (id int);", encoding="utf-8")
        (folder / "000002_b.up.sql").write_text("DROP TABLE a;", encoding="utf-8")
    assert analyze_sql_migration_risks(str(tmp_path)) == []


def test_plain_sql_files_are_not_migrations(tmp_path: Path) -> None:
    (tmp_path / "schema.sql").write_text("ALTER TABLE a ADD COLUMN b int NOT NULL;", encoding="utf-8")
    (tmp_path / "seeds").mkdir()
    (tmp_path / "seeds" / "01.sql").write_text("DROP TABLE a;", encoding="utf-8")
    assert analyze_sql_migration_risks(str(tmp_path)) == []


# -- CLI ---------------------------------------------------------------------


def test_cli_reports_sql_findings_and_fails_on_critical(tmp_path: Path) -> None:
    _prisma(tmp_path, 'ALTER TABLE "User" ADD COLUMN "email" TEXT NOT NULL;\n')
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(["migration-risk", "--path", str(tmp_path), "--format", "json"])
    payload = json.loads(out.getvalue())
    assert code == 1
    assert [(f["rule"], f["app"]) for f in payload["findings"]] == [(NN, "prisma")]


def test_sarif_links_each_rule_to_its_own_page(tmp_path: Path) -> None:
    _prisma(tmp_path, 'ALTER TABLE "User" ADD COLUMN "email" TEXT NOT NULL;\n')
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        main(["migration-risk", "--path", str(tmp_path), "--format", "sarif"])
    (rule,) = json.loads(out.getvalue())["runs"][0]["tool"]["driver"]["rules"]
    assert rule["helpUri"].endswith(f"docs/rules/sql-migrations.md#{NN}")


def test_sarif_links_alembic_rules_to_the_alembic_page() -> None:
    from orm_lens.ci_formats import migration_risks_sarif
    from orm_lens.migrations_parser import MigrationRisk

    risk = MigrationRisk(
        file_path="versions/a.py", line_number=1, app="alembic", migration="a", operation="add_column",
        model="t", field="c", rule="alembic_multiple_heads", description="d", mitigation="m",
        confidence="high", severity="critical",
    )
    (rule,) = migration_risks_sarif([risk], root=".")["runs"][0]["tool"]["driver"]["rules"]
    assert rule["helpUri"].endswith("docs/rules/alembic.md#alembic_multiple_heads")


# -- review follow-ups -------------------------------------------------------


def test_if_not_exists_on_an_existing_table_creates_nothing(tmp_path: Path) -> None:
    body = (
        'CREATE TABLE IF NOT EXISTS "User" ("id" TEXT NOT NULL);\n'
        'ALTER TABLE "User" ADD COLUMN "email" TEXT NOT NULL;\n'
    )
    assert [f.severity for f in _rules(_prisma(tmp_path, body))[NN]] == ["critical"]


def test_schema_qualified_tables_stay_apart(tmp_path: Path) -> None:
    body = (
        "CREATE TABLE scratch.users (id int);\n"
        "ALTER TABLE public.users ADD COLUMN email text NOT NULL;\n"
        'CREATE TABLE "public"."Team" ("id" TEXT NOT NULL);\n'
        'CREATE INDEX "Team_id_idx" ON "Team"("id");\n'
    )
    rules = _rules(_prisma(tmp_path, body))
    assert [f.model for f in rules[NN]] == ["users"]
    assert "sql_create_index_locks_table" not in rules


def test_nested_flyway_folders_are_one_history(tmp_path: Path) -> None:
    location = tmp_path / "src" / "main" / "resources" / "db" / "migration"
    (location / "releases").mkdir(parents=True)
    (location / "V1__init.sql").write_text("CREATE TABLE users (id bigint);", encoding="utf-8")
    (location / "releases" / "V2__required.sql").write_text(
        "ALTER TABLE users ADD COLUMN email text NOT NULL;", encoding="utf-8"
    )
    (f,) = analyze_sql_migration_risks(str(tmp_path))
    assert (f.rule, f.migration) == (NN, "V2__required")


def test_delete_with_where_does_not_empty_the_table(tmp_path: Path) -> None:
    body = (
        "CREATE TABLE audit (id int);\n"
        "INSERT INTO audit VALUES (1);\n"
        "DELETE FROM audit WHERE id = 2;\n"
        "ALTER TABLE audit ADD COLUMN code text NOT NULL;\n"
        'DELETE FROM "User" WHERE "id" = \'gone\';\n'
        'ALTER TABLE "User" ADD COLUMN "org" TEXT NOT NULL;\n'
    )
    rules = _rules(_prisma(tmp_path, body))
    assert [(f.model, f.severity) for f in rules[NN]] == [("audit", "critical"), ("User", "critical")]


def test_rows_inserted_into_a_new_table_count(tmp_path: Path) -> None:
    body = (
        "CREATE TABLE audit (id int);\n"
        "INSERT INTO audit VALUES (1);\n"
        "ALTER TABLE audit ADD COLUMN code text NOT NULL;\n"
        "CREATE INDEX audit_code_idx ON audit (code);\n"
        'DELETE FROM "User";\n'
        "INSERT INTO \"User\" (id) VALUES ('x');\n"
        'ALTER TABLE "User" ADD COLUMN "org" TEXT NOT NULL;\n'
    )
    rules = _rules(_prisma(tmp_path, body))
    assert [(f.model, f.severity) for f in rules[NN]] == [("audit", "critical"), ("User", "critical")]
    assert "sql_create_index_locks_table" not in rules  # nobody uses the new table yet


def test_default_null_fills_nothing(tmp_path: Path) -> None:
    body = 'ALTER TABLE "User" ADD COLUMN "email" TEXT NOT NULL DEFAULT NULL;\n'
    assert [f.field for f in _rules(_prisma(tmp_path, body))[NN]] == ["email"]


def test_a_rename_moves_the_new_table_state(tmp_path: Path) -> None:
    body = (
        "CREATE TABLE staging (id int);\n"
        "ALTER TABLE staging RENAME TO fresh;\n"
        'ALTER TABLE "User" RENAME TO staging;\n'
        "ALTER TABLE staging ADD COLUMN code text NOT NULL;\n"
        "ALTER TABLE fresh ADD COLUMN code text NOT NULL;\n"
    )
    assert [f.model for f in _rules(_prisma(tmp_path, body))[NN]] == ["staging"]


def test_commas_in_quoted_identifiers(tmp_path: Path) -> None:
    body = 'ALTER TABLE "User" ADD COLUMN "last,name" TEXT NOT NULL, ADD COLUMN "a(b" TEXT;\n'
    assert [f.field for f in _rules(_prisma(tmp_path, body))[NN]] == ["last,name"]


def test_mcp_accepts_a_sql_only_workspace(tmp_path: Path) -> None:
    from orm_lens.mcp_server import TOOLS
    from orm_lens.sql_migration_risk import has_sql_migrations

    folder = tmp_path / "supabase" / "migrations"
    folder.mkdir(parents=True)
    (folder / "20240101000000_init.sql").write_text("create table profiles (id uuid);", encoding="utf-8")
    (folder / "20240201000000_req.sql").write_text(
        "alter table profiles add column handle text not null;", encoding="utf-8"
    )
    assert has_sql_migrations(tmp_path)
    assert not has_sql_migrations(tmp_path / "supabase" / "migrations" / "..", max_depth=0)
    out = json.loads(TOOLS["migration_risk"]["handler"]({"workspace_root": str(tmp_path)}))
    assert [(f["app"], f["rule"]) for f in out["findings"]] == [("supabase", NN)]


def test_mcp_accepts_goose_and_dbmate_outside_a_migrations_directory(tmp_path: Path) -> None:
    from orm_lens.sql_migration_risk import has_sql_migrations

    for tool, up in (("goose", "-- +goose Up"), ("dbmate", "-- migrate:up")):
        root = tmp_path / tool
        changes = root / "db" / "changes"
        changes.mkdir(parents=True)
        (changes / "001_init.sql").write_text(f"{up}\nCREATE TABLE a (id int);\n", encoding="utf-8")
        (changes / "002_add.sql").write_text(f"{up}\nALTER TABLE a ADD COLUMN b int NOT NULL;\n", encoding="utf-8")
        assert has_sql_migrations(root), tool
        assert [(f.app, f.rule) for f in analyze_sql_migration_risks(str(root))] == [(tool, NN)]
    plain = tmp_path / "plain" / "db"
    plain.mkdir(parents=True)
    (plain / "001_seed.sql").write_text("INSERT INTO a VALUES (1);\n", encoding="utf-8")
    assert not has_sql_migrations(tmp_path / "plain")


def _flyway(folder: Path, *bodies: str) -> None:
    folder.mkdir(parents=True)
    for i, body in enumerate(bodies, 1):
        (folder / f"V{i}__step{i}.sql").write_text(body, encoding="utf-8")


def test_a_checkout_directory_does_not_name_the_dialect(tmp_path: Path) -> None:
    project = tmp_path / "builds" / "mysql" / "app"
    _flyway(project / "db" / "migration", "CREATE TABLE users (id bigint);", "ALTER TABLE users ADD COLUMN email text NOT NULL;")
    assert [f.rule for f in analyze_sql_migration_risks(str(project))] == [NN]
    # The scanned root's own name still counts: MySQL fills the new column.
    assert analyze_sql_migration_risks(str(tmp_path / "builds" / "mysql")) == []


def test_the_sql_names_the_dialect_when_nothing_else_does(tmp_path: Path) -> None:
    folder = tmp_path / "db" / "migrations"
    folder.mkdir(parents=True)
    (folder / "1_init.up.sql").write_text(
        "CREATE TABLE `users` (`id` int NOT NULL AUTO_INCREMENT, PRIMARY KEY (`id`)) ENGINE=InnoDB;",
        encoding="utf-8",
    )
    (folder / "2_email.up.sql").write_text("ALTER TABLE `users` ADD COLUMN `email` varchar(255) NOT NULL;", encoding="utf-8")
    # MySQL gives existing rows the type's implicit default.
    assert analyze_sql_migration_risks(str(tmp_path)) == []


def test_sibling_flyway_vendor_folders_stay_apart(tmp_path: Path) -> None:
    location = tmp_path / "src" / "main" / "resources" / "db" / "migration"
    _flyway(location / "mysql", "CREATE TABLE users (id bigint);", "ALTER TABLE users ADD COLUMN a text NOT NULL;")
    _flyway(location / "postgresql", "CREATE TABLE users (id bigint);", "ALTER TABLE users ADD COLUMN b text NOT NULL;")
    assert [(f.rule, f.field) for f in analyze_sql_migration_risks(str(tmp_path))] == [(NN, "b")]


def test_mysql_strings_escape_quotes_with_a_backslash(tmp_path: Path) -> None:
    _flyway(
        tmp_path / "db" / "migration" / "mysql",
        "CREATE TABLE t (id int, c int);",
        "INSERT INTO t VALUES (1, 'it\\'s; here');\nALTER TABLE t DROP COLUMN c;",
    )
    assert [f.rule for f in analyze_sql_migration_risks(str(tmp_path))] == ["sql_drop_column_breaks_running_code"]


def test_tables_created_from_a_query_have_rows(tmp_path: Path) -> None:
    body = (
        'CREATE TABLE backup AS SELECT * FROM "User";\n'
        "ALTER TABLE backup ADD COLUMN a text NOT NULL;\n"
        'SELECT * INTO archive FROM "User";\n'
        "ALTER TABLE archive ADD COLUMN b text NOT NULL;\n"
        "CREATE TABLE g (x int, y int GENERATED ALWAYS AS (x * 2) STORED);\n"
        "ALTER TABLE g ADD COLUMN c text NOT NULL;\n"
    )
    found = _rules(_prisma(tmp_path, body))[NN]
    assert [(f.model, f.severity) for f in found] == [("backup", "critical"), ("archive", "critical")]


def test_create_table_as_execute_has_rows_and_with_no_data_has_none(tmp_path: Path) -> None:
    body = (
        'PREPARE snapshot AS SELECT * FROM "User";\n'
        "CREATE TABLE backup AS EXECUTE snapshot;\n"
        "ALTER TABLE backup ADD COLUMN a text NOT NULL;\n"
        'CREATE TABLE shell AS SELECT * FROM "User" WITH NO DATA;\n'
        "ALTER TABLE shell ADD COLUMN b text NOT NULL;\n"
    )
    assert [f.model for f in _rules(_prisma(tmp_path, body))[NN]] == ["backup"]


def test_strings_and_comments_do_not_name_the_dialect(tmp_path: Path) -> None:
    _flyway(
        tmp_path / "db" / "migration",
        "-- not MySQL: ENGINE=InnoDB AUTO_INCREMENT\n"
        "CREATE TABLE users (id int, note text DEFAULT 'UNSIGNED `x` ENGINE=a');",
        "ALTER TABLE users ADD COLUMN email text NOT NULL;",
    )
    assert [f.rule for f in analyze_sql_migration_risks(str(tmp_path))] == [NN]


def test_a_nested_vendor_folder_names_the_merged_history(tmp_path: Path) -> None:
    location = tmp_path / "db" / "migration"
    _flyway(location, "CREATE TABLE t (id int, c text);")
    (location / "mysql").mkdir()
    (location / "mysql" / "V2__drop.sql").write_text(
        "INSERT INTO t VALUES (1, 'it\\'s; here');\nALTER TABLE t DROP COLUMN c;", encoding="utf-8"
    )
    assert [f.rule for f in analyze_sql_migration_risks(str(tmp_path))] == ["sql_drop_column_breaks_running_code"]


def test_a_nested_release_joins_the_closest_vendor_history(tmp_path: Path) -> None:
    location = tmp_path / "db" / "migration"
    _flyway(location, "CREATE TABLE t (id int);")
    (location / "mysql").mkdir()
    (location / "mysql" / "V2__m.sql").write_text("CREATE TABLE m (id int);", encoding="utf-8")
    (location / "postgresql").mkdir()
    (location / "postgresql" / "V2__p.sql").write_text("CREATE TABLE p (id int, c text);", encoding="utf-8")
    (location / "postgresql" / "releases").mkdir()
    (location / "postgresql" / "releases" / "V3__drop.sql").write_text("ALTER TABLE p DROP COLUMN c;", encoding="utf-8")
    found = analyze_sql_migration_risks(str(tmp_path))
    assert [(f.rule, f.model) for f in found] == [("sql_drop_column_breaks_running_code", "p")]


def _drizzle_v1(root: Path, dialect: str, bodies: list[str], out: str = "drizzle") -> Path:
    for i, body in enumerate(bodies):
        step = root / out / f"2025010100000{i}_step{i}"
        step.mkdir(parents=True)
        (step / "migration.sql").write_text(body, encoding="utf-8")
        snapshot = {"version": "8", "dialect": dialect, "ddl": []}
        (step / "snapshot.json").write_text(json.dumps(snapshot), encoding="utf-8")
    return root


def test_drizzle_kit_1_folders_are_one_history_named_by_the_snapshot(tmp_path: Path) -> None:
    from orm_lens.sql_migration_risk import has_sql_migrations

    bodies = ['CREATE TABLE "users" ("id" text PRIMARY KEY);', 'ALTER TABLE "users" ADD COLUMN "handle" text NOT NULL;']
    # The default out folder, and one named migrations that is not Prisma's.
    for out in ("drizzle", "src/db/migrations"):
        name = out.replace("/", "-")
        pg = _drizzle_v1(tmp_path / f"pg-{name}", "postgresql", bodies, out)
        assert has_sql_migrations(pg), out
        assert [(f.migration, f.rule) for f in analyze_sql_migration_risks(str(pg))] == [
            ("20250101000001_step1", NN)
        ], out
        # MySQL fills the new column, so the snapshot's dialect decides.
        my = _drizzle_v1(tmp_path / f"my-{name}", "mysql", bodies, out)
        assert analyze_sql_migration_risks(str(my)) == [], out


def test_drizzle_kit_1_replaces_an_old_journal(tmp_path: Path) -> None:
    root = _drizzle_v1(tmp_path, "postgresql", [
        'CREATE TABLE "users" ("id" text PRIMARY KEY);',
        'ALTER TABLE "users" ADD COLUMN "handle" text NOT NULL;',
    ])
    (root / "drizzle" / "meta").mkdir()
    entries = [{"idx": 0, "tag": "0000_old"}]
    (root / "drizzle" / "meta" / "_journal.json").write_text(json.dumps({"dialect": "postgresql", "entries": entries}), encoding="utf-8")
    (root / "drizzle" / "0000_old.sql").write_text('ALTER TABLE "users" DROP COLUMN "id";', encoding="utf-8")
    assert [f.rule for f in analyze_sql_migration_risks(str(root))] == [NN]


def test_a_linked_migration_folder_outside_the_workspace_is_not_read(tmp_path: Path) -> None:
    import pytest

    root = _drizzle_v1(tmp_path / "app", "postgresql", ['CREATE TABLE "users" ("id" text PRIMARY KEY);'])
    outside = _drizzle_v1(tmp_path / "outside", "postgresql", ['ALTER TABLE "users" ADD COLUMN "h" text NOT NULL;'])
    try:
        (root / "drizzle" / "20250101000009_linked").symlink_to(
            outside / "drizzle" / "20250101000000_step0", target_is_directory=True
        )
    except OSError:
        pytest.skip("symlinks are not available here")
    assert analyze_sql_migration_risks(str(root)) == []


def test_a_prisma_lock_wins_over_a_stray_snapshot(tmp_path: Path) -> None:
    history = tmp_path / "db" / "history"
    for i, body in enumerate(['CREATE TABLE "t" ("id" int);', 'ALTER TABLE "t" ADD COLUMN "h" text NOT NULL;']):
        step = history / f"2025010100000{i}_step{i}"
        step.mkdir(parents=True)
        (step / "migration.sql").write_text(body, encoding="utf-8")
    (history / "20250101000001_step1" / "snapshot.json").write_text("{}", encoding="utf-8")
    (history / "migration_lock.toml").write_text('provider = "mysql"', encoding="utf-8")
    # MySQL fills the new column, so there is nothing to report.
    assert analyze_sql_migration_risks(str(tmp_path)) == []


def test_a_snapshot_without_its_migration_is_not_a_drizzle_1_folder(tmp_path: Path) -> None:
    out = tmp_path / "drizzle"
    (out / "meta").mkdir(parents=True)
    journal = {"dialect": "postgresql", "entries": [{"idx": 0, "tag": "0000_a"}, {"idx": 1, "tag": "0001_b"}]}
    (out / "meta" / "_journal.json").write_text(json.dumps(journal), encoding="utf-8")
    (out / "0000_a.sql").write_text('CREATE TABLE "t" ("id" int);', encoding="utf-8")
    (out / "0001_b.sql").write_text('ALTER TABLE "t" ADD COLUMN "h" text NOT NULL;', encoding="utf-8")
    # Stray folders: a snapshot alone, and a migration.sql alone.
    (out / "x").mkdir()
    (out / "x" / "snapshot.json").write_text("{}", encoding="utf-8")
    (out / "y").mkdir()
    (out / "y" / "migration.sql").write_text("SELECT 1;", encoding="utf-8")
    assert [(f.migration, f.rule) for f in analyze_sql_migration_risks(str(tmp_path))] == [("0001_b", NN)]


def test_a_linked_1_x_folder_does_not_hide_the_journal(tmp_path: Path) -> None:
    import pytest

    out = tmp_path / "app" / "drizzle"
    (out / "meta").mkdir(parents=True)
    journal = {"dialect": "postgresql", "entries": [{"idx": 0, "tag": "0000_a"}, {"idx": 1, "tag": "0001_b"}]}
    (out / "meta" / "_journal.json").write_text(json.dumps(journal), encoding="utf-8")
    (out / "0000_a.sql").write_text('CREATE TABLE "t" ("id" int);', encoding="utf-8")
    (out / "0001_b.sql").write_text('ALTER TABLE "t" ADD COLUMN "h" text NOT NULL;', encoding="utf-8")
    (out / "y").mkdir()
    (out / "y" / "migration.sql").write_text("SELECT 1;", encoding="utf-8")
    outside = _drizzle_v1(tmp_path / "outside", "postgresql", ['CREATE TABLE "u" ("id" int);'])
    try:
        (out / "x").symlink_to(outside / "drizzle" / "20250101000000_step0", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available here")
    # The only complete 1.x folder is outside the workspace, so the journal stays.
    assert [(f.migration, f.rule) for f in analyze_sql_migration_risks(str(tmp_path / "app"))] == [("0001_b", NN)]
