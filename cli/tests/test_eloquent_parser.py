"""Laravel Eloquent: the schema rebuilt from ``database/migrations`` (and a
``schema:dump``), the models mapped to it, naming, and the commands that
show them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from orm_lens.cli import main
from orm_lens.eloquent_parser import (
    default_table,
    has_eloquent_project,
    plural,
    scan_eloquent_models,
    snake,
)
from orm_lens.er_formats import build_dbml
from orm_lens.mcp_server import TOOLS
from orm_lens.models import ParsedField, ParsedModel
from orm_lens.parser import scan_workspace
from orm_lens.workspace import WorkspaceError, clear_cache, harden_path

HEAD = """<?php

use Illuminate\\Database\\Migrations\\Migration;
use Illuminate\\Database\\Schema\\Blueprint;
use Illuminate\\Support\\Facades\\DB;
use Illuminate\\Support\\Facades\\Schema;
"""


def _migration(body: str, uses: str = "") -> str:
    return f"{HEAD}{uses}\nreturn new class extends Migration\n{{\n    public function up(): void\n    {{\n{body}\n    }}\n}};\n"


def _model(name: str, body: str = "", base: str = "Model",
           use: str = "Illuminate\\Database\\Eloquent\\Model") -> str:
    return f"<?php\n\nnamespace App\\Models;\n\nuse {use};\n\nclass {name} extends {base}\n{{\n{body}\n}}\n"


def _write(root: Path, files: dict[str, str], laravel: str = "^11.0") -> None:
    files = {"artisan": "#!/usr/bin/env php\n",
             "composer.json": json.dumps({"require": {"laravel/framework": laravel}}), **files}
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _models(root: Path) -> dict[str, ParsedModel]:
    return {m.table_name or m.name: m for _, m in scan_eloquent_models(root)[0]}


def _fields(model: ParsedModel) -> dict[str, ParsedField]:
    return {f.name: f for f in model.fields}


def _row(model: ParsedModel, name: str) -> tuple[str, str, bool | None, bool]:
    f = _fields(model)[name]
    return f.type, f.args, f.nullable, f.primary_key


USERS = _migration("""        Schema::create('users', function (Blueprint $table) {
            $table->id();
            $table->string('name');
            $table->string('email')->unique();
            $table->rememberToken();
            $table->timestamps();
            $table->softDeletes();
        });""")

POSTS = _migration("""        Schema::create('posts', function (Blueprint $table) {
            $table->id();
            $table->foreignId('user_id')->constrained()->cascadeOnDelete();
            $table->foreignIdFor(User::class, 'editor_id')->nullable()->constrained('users')->nullOnDelete();
            $table->string('title', 100);
            $table->text('body')->nullable();
            $table->decimal('price', 8, 2)->default(0);
            $table->enum('state', ['draft', 'live'])->default('draft');
            $table->morphs('commentable');
            $table->index(['user_id', 'state']);
            $table->unique(['title', 'user_id']);
            $table->timestamps();
        });
        Schema::create('post_tag', function (Blueprint $table) {
            $table->foreignId('post_id')->constrained()->cascadeOnDelete();
            $table->foreignId('tag_id');
            $table->primary(['post_id', 'tag_id']);
        });
        foreach (['tags', 'labels'] as $name) {
            Schema::create($name, function (Blueprint $table) {
                $table->increments('id');
                $table->string('name')->unique();
            });
        }""", uses="use App\\Models\\User;\n")

ALTER = _migration("""        Schema::table('posts', function (Blueprint $table) {
            $table->renameColumn('body', 'content');
            $table->dropColumn('price');
            $table->string('title', 200)->change();
            $table->string('slug')->nullable()->after('title');
        });
        Schema::table('post_tag', function (Blueprint $table) {
            $table->foreign('tag_id')->references('id')->on('tags')->restrictOnDelete();
        });
        Schema::rename('labels', 'categories');
        DB::statement('ALTER TABLE users ADD COLUMN nickname VARCHAR(40) NULL');""")

BLOG = {
    "database/migrations/2024_01_01_000000_create_users_table.php": USERS,
    "database/migrations/2024_01_02_000000_create_posts_table.php": POSTS,
    "database/migrations/2024_01_03_000000_alter_posts.php": ALTER,
    "app/Models/User.php": _model("User", "    public function posts() { return $this->hasMany(Post::class); }",
                                  base="Authenticatable", use="Illuminate\\Foundation\\Auth\\User as Authenticatable"),
    "app/Models/Post.php": _model("Post", """    public function author(): BelongsTo { return $this->belongsTo(User::class, 'user_id'); }
    public function tags() { return $this->belongsToMany(Tag::class)->withTimestamps(); }
    public function commentable() { return $this->morphTo(); }"""),
    "app/Models/Tag.php": _model("Tag"),
    "app/Models/Category.php": _model("Category", "    protected $table = 'categories';"),
}


def test_plural_and_default_table() -> None:
    # Str::plural through doctrine/inflector, and Str::snake(Str::pluralStudly()).
    pairs = {"person": "people", "category": "categories", "child": "children", "status": "statuses",
             "equipment": "equipment", "mouse": "mice", "hero": "heroes", "box": "boxes",
             "quiz": "quizzes", "criterion": "criteria", "analysis": "analyses", "leaf": "leaves",
             "news": "news", "audio": "audio", "user_profile": "user_profiles"}
    assert {w: plural(w) for w in pairs} == pairs
    assert plural("Person") == "People"
    tables = {"UserProfile": "user_profiles", "Person": "people", "BlogPost": "blog_posts",
              "Category": "categories", "OrderItem": "order_items", "Equipment": "equipment",
              "HTTPRequest": "h_t_t_p_requests"}
    assert {c: default_table(c) for c in tables} == tables
    assert snake("PostTag") == "post_tag"


def test_tables_columns_and_keys(tmp_path: Path) -> None:
    _write(tmp_path, BLOG)
    models = _models(tmp_path)
    assert set(models) == {"users", "posts", "post_tag", "tags", "categories"}

    users = models["users"]
    assert users.orm == "eloquent"
    assert users.name == "User"
    assert list(_fields(users)) == ["id", "name", "email", "remember_token", "created_at", "updated_at",
                                    "deleted_at", "nickname"]
    assert _row(users, "id") == ("unsignedBigInteger", "NOT NULL AUTO_INCREMENT", False, True)
    assert _row(users, "email") == ("string(255)", "NOT NULL UNIQUE", False, False)
    assert _row(users, "remember_token") == ("string(100)", "", True, False)
    assert _row(users, "deleted_at") == ("timestamp", "", True, False)
    # Added by DB::statement: the SQL type stays as written.
    assert _row(users, "nickname") == ("varchar(40)", "", True, False)

    posts = models["posts"]
    assert list(_fields(posts)) == ["id", "user_id", "editor_id", "title", "slug", "content", "state",
                                    "commentable_type", "commentable_id", "created_at", "updated_at"]
    user_id = _fields(posts)["user_id"]
    assert (user_id.is_relation, user_id.related_model, user_id.references, user_id.on_delete) == (
        True, "User", ("id",), "CASCADE")
    editor = _fields(posts)["editor_id"]
    assert (editor.related_model, editor.on_delete, editor.nullable) == ("User", "SET_NULL", True)
    # ->change() on Laravel 11+ redefines the whole column.
    assert _row(posts, "title") == ("string(200)", "NOT NULL", False, False)
    assert _row(posts, "content") == ("text", "", True, False)
    assert _row(posts, "state") == ("enum('draft', 'live')", "NOT NULL DEFAULT 'draft'", False, False)
    assert _row(posts, "commentable_id") == ("unsignedBigInteger", "NOT NULL", False, False)
    assert posts.meta["indexes"] == (
        "posts_commentable_type_commentable_id_index (commentable_type, commentable_id); "
        "posts_user_id_state_index (user_id, state); posts_title_user_id_unique (title, user_id) UNIQUE"
    )
    assert posts.meta["eloquentModel"] == "App\\Models\\Post (app/Models/Post.php)"

    pivot = models["post_tag"]
    assert pivot.meta["primaryKey"] == "post_id, tag_id"
    assert [(f.name, f.related_model, f.on_delete, f.primary_key) for f in pivot.fields] == [
        ("post_id", "Post", "CASCADE", True), ("tag_id", "Tag", "RESTRICT", True)]

    # Schema::rename keeps the columns; the model with $table maps the new name.
    assert models["categories"].name == "Category"
    assert _row(models["tags"], "id") == ("unsignedInteger", "NOT NULL AUTO_INCREMENT", False, True)


def test_relationships(tmp_path: Path) -> None:
    _write(tmp_path, BLOG)
    models = _models(tmp_path)
    rels = {r.name: (r.target, r.collection, r.secondary) for r in models["posts"].relationships}
    assert rels == {"author": ("User", False, None), "tags": ("Tag", True, "post_tag"),
                    "commentable": (None, False, None)}
    assert [(r.name, r.target, r.collection) for r in models["users"].relationships] == [("posts", "Post", True)]


def test_lines_and_files(tmp_path: Path) -> None:
    _write(tmp_path, BLOG)
    posts = _models(tmp_path)["posts"]
    created = tmp_path / "database/migrations/2024_01_02_000000_create_posts_table.php"
    altered = tmp_path / "database/migrations/2024_01_03_000000_alter_posts.php"
    assert Path(posts.file_path) == created
    lines = created.read_text(encoding="utf-8").splitlines()
    assert lines[posts.line_number].strip().startswith("Schema::create('posts'")
    assert lines[_fields(posts)["user_id"].line_number].strip().startswith("$table->foreignId('user_id')")
    # A column last defined by a later migration points there.
    title = _fields(posts)["title"]
    assert Path(title.declaration_file or "") == altered
    assert altered.read_text(encoding="utf-8").splitlines()[title.line_number].strip().startswith(
        "$table->string('title', 200)")


@pytest.mark.parametrize(("laravel", "row"), [
    # Laravel 10 (doctrine/dbal) changes only what the call names.
    ("^10.0", ("string(50)", "DEFAULT 'x'", True, False)),
    # Laravel 11+ redefines the column.
    ("^11.0", ("string(50)", "NOT NULL", False, False)),
])
def test_change_depends_on_the_laravel_version(tmp_path: Path, laravel: str, row: tuple[str, str, bool, bool]) -> None:
    _write(tmp_path, {
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('notes', function (Blueprint $table) {
            $table->id();
            $table->string('code')->nullable()->default('x');
        });
        Schema::table('notes', function (Blueprint $table) {
            $table->string('code', 50)->change();
        });"""),
    }, laravel=laravel)
    assert _row(_models(tmp_path)["notes"], "code") == row


def test_migrations_run_by_file_name(tmp_path: Path) -> None:
    _write(tmp_path, {
        "database/migrations/2024_02_01_000000_rename.php": _migration(
            "        Schema::rename('drafts', 'articles');"),
        "database/migrations/2024_01_01_000000_create.php": _migration(
            "        Schema::create('drafts', function (Blueprint $table) { $table->id(); });"),
        # Not a migration: Migrator reads *_*.php, without subdirectories.
        "database/migrations/old/2023_01_01_000000_x.php": _migration(
            "        Schema::create('ignored', function (Blueprint $table) { $table->id(); });"),
    })
    assert set(_models(tmp_path)) == {"articles"}


def test_schema_dump_then_newer_migrations(tmp_path: Path) -> None:
    dump = """/*!40101 SET NAMES utf8mb4 */;
DROP TABLE IF EXISTS `migrations`;
CREATE TABLE `migrations` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `migration` varchar(255) NOT NULL,
  `batch` int NOT NULL,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB;
DROP TABLE IF EXISTS `teams`;
CREATE TABLE `teams` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT,
  `name` varchar(255) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'none',
  `owner_id` bigint unsigned DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `teams_name_unique` (`name`),
  KEY `teams_owner_id_foreign` (`owner_id`),
  CONSTRAINT `teams_owner_id_foreign` FOREIGN KEY (`owner_id`) REFERENCES `teams` (`id`) ON DELETE SET NULL
) ENGINE=InnoDB;
INSERT INTO `migrations` VALUES (1,'2024_01_01_000000_create_teams_table',1);
"""
    _write(tmp_path, {
        "database/schema/mysql-schema.sql": dump,
        # Already in the dump: not run again (it would fail on the existing table).
        "database/migrations/2024_01_01_000000_create_teams_table.php": _migration(
            "        Schema::create('teams', function (Blueprint $table) { $table->id(); $table->string('old'); });"),
        "database/migrations/2024_03_01_000000_add_plan.php": _migration(
            "        Schema::table('teams', function (Blueprint $table) { $table->string('plan')->nullable(); });"),
    })
    models = _models(tmp_path)
    assert set(models) == {"teams"}
    teams = models["teams"]
    assert list(_fields(teams)) == ["id", "name", "owner_id", "plan"]
    assert _row(teams, "id") == ("bigint unsigned", "NOT NULL AUTO_INCREMENT", False, True)
    assert _row(teams, "name") == ("varchar(255)", "NOT NULL UNIQUE DEFAULT 'none'", False, False)
    assert _row(teams, "owner_id") == ("bigint unsigned", "", True, False)
    owner = _fields(teams)["owner_id"]
    assert (owner.related_model, owner.on_delete) == ("teams", "SET_NULL")
    assert _row(teams, "plan") == ("string(255)", "", True, False)


def test_interpreted_php(tmp_path: Path) -> None:
    _write(tmp_path, {
        "config/app_tables.php": "<?php\n\nreturn ['audit' => 'audit_log'];\n",
        "database/migrations/2024_01_01_000000_create_logs.php": f"""{HEAD}
return new class extends Migration
{{
    protected string $table = 'logs';

    public function up(): void
    {{
        Schema::create($this->table, function (Blueprint $table) {{
            $table->id();
            $this->stamps($table);
        }});
        Schema::create(config('app_tables.audit'), function (Blueprint $table) {{
            $table->uuid('id')->primary();
            $table->string('event', 64);
        }});
        if (! Schema::hasColumn('logs', 'level')) {{
            Schema::table('logs', fn (Blueprint $table) => $table->tinyInteger('level')->default(1));
        }}
        if (Schema::hasTable('missing')) {{
            Schema::create('never', function (Blueprint $table) {{ $table->id(); }});
        }}
    }}

    private function stamps(Blueprint $table): void
    {{
        $table->timestamp('logged_at')->useCurrent();
    }}
}};
""",
        # An old-style named class.
        "database/migrations/2024_01_02_000000_create_jobs.php": f"""{HEAD}
class CreateJobsTable extends Migration
{{
    public function up()
    {{
        Schema::create('jobs', function (Blueprint $table) {{
            $table->bigIncrements('id');
            $table->string('queue')->index();
        }});
    }}
}}
""",
    })
    models = _models(tmp_path)
    assert set(models) == {"logs", "audit_log", "jobs"}
    logs = models["logs"]
    assert list(_fields(logs)) == ["id", "logged_at", "level"]
    assert _row(logs, "logged_at") == ("timestamp", "NOT NULL DEFAULT CURRENT_TIMESTAMP", False, False)
    assert _row(logs, "level") == ("tinyInteger", "NOT NULL DEFAULT 1", False, False)
    assert _row(models["audit_log"], "id") == ("uuid", "NOT NULL", False, True)
    assert models["jobs"].meta["indexes"] == "jobs_queue_index (queue)"


def test_foreign_id_for_uses_the_model(tmp_path: Path) -> None:
    _write(tmp_path, {
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('shops', function (Blueprint $table) {
            $table->uuid('id')->primary();
        });
        Schema::create('products', function (Blueprint $table) {
            $table->id();
            $table->foreignIdFor(Shop::class)->constrained();
            $table->foreignId('maker_id')->constrained('shops', 'id', 'products_maker_fk');
        });""", uses="use App\\Models\\Shop;\n"),
        "app/Models/Shop.php": _model("Shop", "    use HasUuids;",
                                      use="Illuminate\\Database\\Eloquent\\Model;\nuse Illuminate\\Database\\Eloquent\\Concerns\\HasUuids"),
    })
    products = _models(tmp_path)["products"]
    shop = _fields(products)["shop_id"]
    # HasUuids: foreignIdFor makes a uuid column, constrained() points at the model's table.
    assert (shop.type, shop.related_model, shop.references) == ("uuid", "Shop", ("id",))
    assert _fields(products)["maker_id"].related_model == "Shop"


def test_dropping_columns_indexes_and_keys(tmp_path: Path) -> None:
    _write(tmp_path, {
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('owners', function (Blueprint $table) { $table->id(); });
        Schema::create('pets', function (Blueprint $table) {
            $table->id();
            $table->foreignId('owner_id')->constrained();
            $table->string('name')->unique();
            $table->string('tag');
            $table->index('tag');
        });"""),
        "database/migrations/2024_01_02_000000_b.php": _migration("""        Schema::table('pets', function (Blueprint $table) {
            $table->dropForeign(['owner_id']);
            $table->dropUnique(['name']);
            $table->dropIndex('pets_tag_index');
            $table->dropColumn(['tag']);
        });"""),
    })
    pets = _models(tmp_path)["pets"]
    assert list(_fields(pets)) == ["id", "owner_id", "name"]
    assert not _fields(pets)["owner_id"].is_relation
    assert _row(pets, "name") == ("string(255)", "NOT NULL", False, False)
    assert "indexes" not in pets.meta


def test_not_laravel_and_depth(tmp_path: Path) -> None:
    (tmp_path / "database/migrations").mkdir(parents=True)
    assert scan_eloquent_models(tmp_path) == ([], 0)
    assert not has_eloquent_project(tmp_path)
    deep = tmp_path / "a/b/c/d/e"
    _write(deep, BLOG)
    assert not has_eloquent_project(tmp_path)
    assert has_eloquent_project(tmp_path / "a")


def test_app_names(tmp_path: Path) -> None:
    _write(tmp_path / "api", BLOG)
    _write(tmp_path / "admin", {"database/migrations/2024_01_01_000000_a.php": USERS})
    apps = {(m.app_name, m.table_name) for _, m in scan_eloquent_models(tmp_path)[0]}
    assert ("admin", "users") in apps and ("api", "posts") in apps
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": USERS})
    pairs, files = scan_eloquent_models(tmp_path, taken_names={"eloquent"})
    assert {m.app_name for _, m in pairs} == {"eloquent_2", "admin", "api"}
    assert files >= 3
    excluded = scan_eloquent_models(tmp_path, exclude_globs=["api/*"])[0]
    assert "api" not in {m.app_name for _, m in excluded}


def test_migrations_are_read_although_django_excludes_them(tmp_path: Path) -> None:
    _write(tmp_path, BLOG)
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    app = next(a for a in index.apps if a.name == "eloquent")
    assert {m.orm for m in app.models} == {"eloquent"}
    assert "Ref: eloquent.Post.user_id > eloquent.User.id [delete: cascade]" in build_dbml(index)


def test_cli_and_mcp(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = harden_path(str(tmp_path))
    assert isinstance(missing, WorkspaceError)
    assert "Laravel" in missing.message

    _write(tmp_path, BLOG)
    assert main(["describe", "Post", "--path", str(tmp_path)]) == 0
    assert 'Schema::create("posts") (model App\\Models\\Post)' in capsys.readouterr().out
    assert main(["describe", "post_tag", "--path", str(tmp_path)]) == 0
    assert 'Schema::create("post_tag")' in capsys.readouterr().out

    assert harden_path(str(tmp_path)) == tmp_path.resolve()
    clear_cache()
    out = json.loads(TOOLS["find_relations"]["handler"]({"workspace_root": str(tmp_path), "model": "User"}))
    assert sorted((r["from"], r["field"], r["on_delete"]) for r in out["inbound"]) == [
        ("eloquent.Post", "editor_id", "SET_NULL"),
        ("eloquent.Post", "user_id", "CASCADE"),
    ]


# -- checked against `php artisan migrate` -----------------------------------


def test_static_properties_and_project_helpers(tmp_path: Path) -> None:
    _write(tmp_path, {
        "app/helpers.php": """<?php

if (! function_exists('rescue_if')) {
    function rescue_if($condition, callable $callback, $default = null)
    {
        return value($condition) ? rescue($callback, $default) : $default;
    }
}
""",
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('activities', function (Blueprint $table) {
            $table->integer('loggable_id');
            $table->integer('extra');
        });
        Schema::create('refs', function (Blueprint $table) { $table->integer('from_id'); $table->integer('to_id'); });
        foreach (static::$columns as $name => $column) {
            Schema::table($name, function (Blueprint $table) use ($name, $column) {
                foreach (is_string($column) ? [$column] : $column as $col) {
                    if (in_array($name . '.' . $col, self::$nullable)) {
                        $table->unsignedBigInteger($col)->nullable()->change();
                    } else {
                        $table->unsignedBigInteger($col)->change();
                    }
                }
            });
        }
        Schema::table('activities', function (Blueprint $table) {
            rescue_if(Schema::hasColumn('activities', 'extra'), fn () => $table->dropColumn('extra'));
        });""").replace("{\n    public function up", """{
    protected static array $columns = ['activities' => 'loggable_id', 'refs' => ['from_id', 'to_id']];
    protected static array $nullable = ['activities.loggable_id'];

    public function up"""),
    })
    models = _models(tmp_path)
    assert [(f.name, f.type, f.nullable) for f in models["activities"].fields] == [
        ("loggable_id", "unsignedBigInteger", True)]
    assert {f.name: f.type for f in models["refs"].fields} == {
        "from_id": "unsignedBigInteger", "to_id": "unsignedBigInteger"}


def test_schema_introspection_and_raw_index(tmp_path: Path) -> None:
    _write(tmp_path, {
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('owners', function (Blueprint $table) { $table->id(); });
        Schema::create('pets', function (Blueprint $table) {
            $table->id();
            $table->foreignId('owner_id')->constrained();
            $table->string('name');
            $table->rawIndex('owner_id, name desc', 'pets_list_index');
            $table->rawIndex('lower(name)', 'pets_lower_name_index');
        });
        Schema::table('pets', function (Blueprint $table) {
            $names = collect(Schema::getIndexes('pets'))->map(fn ($i) => $i['name'])->toArray();
            if (! in_array('pets_name_index', $names)) {
                $table->index('name');
            }
            $leading = collect(Schema::getIndexes('pets'))
                ->contains(fn (array $index): bool => Arr::first($index['columns']) === 'owner_id');
            if (! $leading) {
                $table->index('owner_id', 'never_needed');
            }
        });""", uses="use Illuminate\\Support\\Arr;\n"),
    })
    pets = _models(tmp_path)["pets"]
    assert pets.meta["indexes"] == (
        "pets_list_index (owner_id, name); pets_lower_name_index (lower(name)); pets_name_index (name)")


@pytest.mark.parametrize(("driver", "laravel", "keyed"), [
    ("sqlite", "^10.0", False),  # SQLiteGrammar::compileForeign: only with the table
    ("sqlite", "^11.0", True),   # the table is rebuilt with the key
    ("mysql", "^10.0", True),
])
def test_keys_added_later_on_sqlite(tmp_path: Path, driver: str, laravel: str, keyed: bool) -> None:
    _write(tmp_path, {
        ".env.example": f"DB_CONNECTION={driver}\n",
        "config/database.php": """<?php
return [
    'default' => env('DB_CONNECTION', 'mysql'),
    'connections' => [
        'sqlite' => ['driver' => 'sqlite'],
        'mysql' => ['driver' => 'mysql'],
    ],
];
""",
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('owners', function (Blueprint $table) { $table->increments('id'); });
        Schema::create('pets', function (Blueprint $table) {
            $table->increments('id');
            $table->unsignedInteger('owner_id');
        });
        Schema::table('pets', function (Blueprint $table) {
            $table->foreign('owner_id')->references('id')->on('owners');
        });"""),
    }, laravel=laravel)
    assert _fields(_models(tmp_path)["pets"])["owner_id"].is_relation is keyed


def test_key_type_follows_unique_ids(tmp_path: Path) -> None:
    trait = """<?php

namespace App\\Models\\Concerns;

use Illuminate\\Database\\Eloquent\\Concerns\\HasUuids as EloquentHasUuids;

trait HasPublicUuid
{
    use EloquentHasUuids;

    public function uniqueIds(): array
    {
        return ['uuid'];
    }
}
"""
    _write(tmp_path, {
        "app/Models/Concerns/HasPublicUuid.php": trait,
        "app/Models/Vault.php": _model("Vault", "    use HasPublicUuid;",
                                       use="Illuminate\\Database\\Eloquent\\Model;\nuse App\\Models\\Concerns\\HasPublicUuid"),
        "app/Models/Token.php": _model("Token", "    use HasUlids;",
                                       use="Illuminate\\Database\\Eloquent\\Model;\nuse Illuminate\\Database\\Eloquent\\Concerns\\HasUlids"),
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('vaults', function (Blueprint $table) { $table->id(); $table->uuid('uuid'); });
        Schema::create('tokens', function (Blueprint $table) { $table->ulid('id')->primary(); });
        Schema::create('notes', function (Blueprint $table) {
            $table->id();
            $table->foreignIdFor(Vault::class)->constrained();
            $table->foreignIdFor(Token::class)->constrained();
            $table->foreignIdFor(Client::class)->constrained();
        });""", uses="use App\\Models\\Vault;\nuse App\\Models\\Token;\nuse Laravel\\Passport\\Client;\n"),
        "composer.lock": json.dumps({"packages": [
            {"name": "laravel/framework", "version": "v12.1.0"},
            {"name": "laravel/passport", "version": "v13.0.0"},
        ]}, indent=4),
    })
    models = _models(tmp_path)
    notes = _fields(models["notes"])
    # The trait wraps Laravel's HasUuids but gives the uuid to another column.
    assert (notes["vault_id"].type, notes["vault_id"].related_model) == ("unsignedBigInteger", "Vault")
    assert (notes["token_id"].type, notes["token_id"].related_model) == ("char(26)", "Token")
    # A package model: Passport 13's Client has a uuid key in oauth_clients.
    assert notes["client_id"].type == "uuid"
    assert not notes["client_id"].is_relation  # oauth_clients isn't built here


def test_dump_defaults_and_partial_unique_index(tmp_path: Path) -> None:
    _write(tmp_path, {
        "database/schema/pgsql-schema.sql": """CREATE TABLE public.tags (
    id bigint NOT NULL,
    name character varying(255) DEFAULT NULL::character varying,
    slug character varying(255) NOT NULL
);
CREATE SEQUENCE public.tags_id_seq START WITH 1;
ALTER TABLE ONLY public.tags ALTER COLUMN id SET DEFAULT nextval('public.tags_id_seq'::regclass);
ALTER TABLE ONLY public.tags ADD CONSTRAINT tags_pkey PRIMARY KEY (id);
CREATE UNIQUE INDEX tags_slug_unique ON public.tags USING btree (slug) WHERE (name IS NOT NULL);
""",
    })
    tags = _models(tmp_path)["tags"]
    assert _row(tags, "id") == ("bigint", "NOT NULL AUTO_INCREMENT", False, True)
    assert _row(tags, "name") == ("character varying(255)", "", True, False)
    # A partial unique index doesn't make the column unique, but is listed.
    assert _row(tags, "slug") == ("character varying(255)", "NOT NULL", False, False)
    assert "tags_slug_unique (slug) UNIQUE" in tags.meta["indexes"]


# -- review of #505 -----------------------------------------------------------


@pytest.mark.parametrize("rename", [
    "Schema::table('accounts', function (Blueprint $table) { $table->renameColumn('id', 'account_no'); });",
    "DB::statement('ALTER TABLE accounts RENAME COLUMN id TO account_no');",
    "DB::statement('ALTER TABLE accounts CHANGE id account_no BIGINT UNSIGNED NOT NULL AUTO_INCREMENT');",
])
def test_renaming_a_referenced_column_moves_the_keys(tmp_path: Path, rename: str) -> None:
    # MySQL 8, PostgreSQL and SQLite all point the keys at the new name.
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration(f"""        Schema::create('accounts', function (Blueprint $table) {{ $table->id(); }});
        Schema::create('orders', function (Blueprint $table) {{
            $table->id();
            $table->foreignId('account_id')->references('id')->on('accounts');
        }});
        {rename}""")})
    account_id = _fields(_models(tmp_path)["orders"])["account_id"]
    assert (account_id.related_model, account_id.references) == ("accounts", ("account_no",))


@pytest.mark.parametrize("where", ["dump", "statement"])
def test_parentheses_in_quoted_sql_names(tmp_path: Path, where: str) -> None:
    sql = 'CREATE TABLE settings ("display)name" text, "a""(b" text, enabled boolean)'
    if where == "dump":
        files = {"database/schema/pgsql-schema.sql": sql + ";\n",
                 "database/migrations/.gitkeep": ""}
    else:
        files = {"database/migrations/2024_01_01_000000_a.php": _migration(f"        DB::statement('{sql}');")}
    _write(tmp_path, files)
    assert [f.name for f in _models(tmp_path)["settings"].fields] == ["display)name", 'a"(b', "enabled"]


def test_has_index_honours_the_type(tmp_path: Path) -> None:
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('users', function (Blueprint $table) {
            $table->id();
            $table->string('email')->index();
            $table->string('name')->index();
        });
        Schema::table('users', function (Blueprint $table) {
            if (! Schema::hasIndex('users', ['email'], 'unique')) {
                $table->unique('email');
            }
            if (! Schema::hasIndex('users', 'users_name_index', 'unique')) {
                $table->unique('name');
            }
            if (! Schema::hasIndex('users', ['id'], 'primary')) {
                $table->string('never_added');
            }
        });""")})
    users = _models(tmp_path)["users"]
    assert "UNIQUE" in _fields(users)["email"].args
    assert "UNIQUE" in _fields(users)["name"].args
    assert "never_added" not in _fields(users)


def test_same_table_on_two_connections_is_flagged(tmp_path: Path) -> None:
    _write(tmp_path, {
        "config/database.php": """<?php
return [
    'default' => 'sqlite',
    'connections' => [
        'sqlite' => ['driver' => 'sqlite'],
        'reporting' => ['driver' => 'mysql'],
    ],
];
""",
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('users', function (Blueprint $table) { $table->id(); $table->string('email'); });
        Schema::connection('sqlite')->table('users', function (Blueprint $table) { $table->string('name'); });
        Schema::connection('reporting')->create('users', function (Blueprint $table) { $table->id(); $table->integer('visits'); });"""),
    })
    users = _models(tmp_path)["users"]
    # One table per name is kept: the one created last, and it says so.
    assert [f.name for f in users.fields] == ["id", "visits"]
    assert users.meta["connection"] == "reporting"
    assert "sqlite" in users.meta["replacedTable"]
    assert "2024_01_01_000000_a.php" in users.meta["replacedTable"]


def test_same_table_on_the_default_connection_by_name_is_one_table(tmp_path: Path) -> None:
    _write(tmp_path, {
        "config/database.php": "<?php\nreturn ['default' => 'sqlite', 'connections' => ['sqlite' => ['driver' => 'sqlite']]];\n",
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('users', function (Blueprint $table) { $table->id(); });
        Schema::connection('sqlite')->dropIfExists('users');
        Schema::connection('sqlite')->create('users', function (Blueprint $table) { $table->id(); $table->string('email'); });"""),
    })
    assert "replacedTable" not in _models(tmp_path)["users"].meta


def test_relationship_named_arguments(tmp_path: Path) -> None:
    _write(tmp_path, {
        **BLOG,
        "app/Models/Role.php": _model("Role"),
        "app/Models/Team.php": _model("Team", """    public function roles() { return $this->belongsToMany(table: 'role_assignments', related: Role::class); }
    public function admins() { return $this->belongsToMany(Role::class, table: 'team_admins'); }
    public function owner() { return $this->belongsTo(foreignKey: 'owner_id', related: User::class); }"""),
        "database/migrations/2024_01_04_000000_teams.php": _migration("""        Schema::create('teams', function (Blueprint $table) { $table->id(); });
        Schema::create('roles', function (Blueprint $table) { $table->id(); });"""),
    })
    rels = {r.name: (r.target, r.secondary) for r in _models(tmp_path)["teams"].relationships}
    assert rels == {"roles": ("Role", "role_assignments"), "admins": ("Role", "team_admins"), "owner": ("User", None)}


def test_relationships_of_every_model_on_a_table(tmp_path: Path) -> None:
    _write(tmp_path, {
        **BLOG,
        "app/Models/Account.php": _model("Account", """    protected $table = 'users';
    public function posts() { return $this->hasMany(Post::class); }
    public function tags() { return $this->belongsToMany(Tag::class, 'account_tag'); }"""),
    })
    users = _models(tmp_path)["users"]
    assert users.meta["eloquentModel"].startswith("App\\Models\\User")
    # User's `posts` and Account's identical one are listed once.
    assert sorted((r.name, r.target, r.secondary) for r in users.relationships) == [
        ("posts", "Post", None), ("tags", "Tag", "account_tag")]


def test_composer_manifest_outside_the_workspace_is_not_read(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "composer.json").write_text('{"require": {"laravel/framework": "^11.0"}}', encoding="utf-8")
    root = tmp_path / "ws"
    (root / "database" / "migrations").mkdir(parents=True)
    try:
        (root / "composer.json").symlink_to(outside / "composer.json")
    except OSError:
        pytest.skip("symlinks are not available")
    assert not has_eloquent_project(root)
    (root / "composer.json").unlink()
    (root / "composer.json").write_text('{"require": {"laravel/framework": "^11.0"}}', encoding="utf-8")
    assert has_eloquent_project(root)


def test_huge_composer_manifest_is_not_read(tmp_path: Path) -> None:
    (tmp_path / "database" / "migrations").mkdir(parents=True)
    (tmp_path / "composer.json").write_text(
        '{"require": {"laravel/framework": "^11.0"}, "x": "' + "x" * 3_000_000 + '"}', encoding="utf-8")
    assert not has_eloquent_project(tmp_path)


def test_dotted_app_name_resolves(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from orm_lens.models import find_model

    for app in ("api.v2", "web"):
        _write(tmp_path / app, {"database/migrations/2024_01_01_000000_a.php": USERS,
                                "app/Models/User.php": _model("User")})
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    found = find_model(index, "api.v2.User")
    assert found is not None and found.app_name == "api.v2"
    web = find_model(index, "web.User")
    assert web is not None and web.app_name == "web"
    assert main(["describe", "api.v2.User", "--path", str(tmp_path)]) == 0
    assert "api.v2.User" in capsys.readouterr().out


def test_table_only_altered_is_not_labelled_create(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path, {
        **BLOG,
        "app/Models/Entry.php": _model("Entry", "    protected $table = 'telescope_entries';"),
        "database/migrations/2024_01_04_000000_telescope.php": _migration(
            "        Schema::table('telescope_entries', function (Blueprint $table) { $table->string('tag'); });"),
    })
    assert main(["describe", "Entry", "--path", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert 'table "telescope_entries" (model App\\Models\\Entry)' in out
    assert "Schema::create" not in out


def test_column_changed_later_points_at_its_file(tmp_path: Path) -> None:
    _write(tmp_path, BLOG)
    posts = _models(tmp_path)["posts"].to_dict()
    fields = {f["name"]: f for f in posts["fields"]}
    assert posts["filePath"].endswith("2024_01_02_000000_create_posts_table.php")
    assert fields["title"]["declarationFile"].endswith("2024_01_03_000000_alter_posts.php")
    assert "declarationFile" not in fields["user_id"]


# -- review of #505, round 2 --------------------------------------------------


SECRET = "APP_KEY=base64:do-not-leak"


@pytest.mark.parametrize("target", [
    "base_path('.env')",
    "base_path('.env.production')",
    "base_path('.ENV')",
    "storage_path('oauth-private.key')",
    "config_path('services.php')",
    "base_path('composer.json')",
])
def test_migrations_never_read_secrets_into_the_output(tmp_path: Path, target: str) -> None:
    _write(tmp_path, {
        ".env": SECRET + "\n",
        ".env.production": SECRET + "\n",
        "storage/oauth-private.key": SECRET + "\n",
        "config/services.php": f"<?php\nreturn ['stripe' => ['secret' => '{SECRET}']];\n",
        "database/migrations/2024_01_01_000000_a.php": _migration(f"""        Schema::create('leaks', function (Blueprint $table) {{
            $table->id();
            $table->string('value')->default(file_get_contents({target}));
        }});"""),
    })
    leaks = _models(tmp_path)["leaks"]
    assert "do-not-leak" not in json.dumps(leaks.to_dict())
    # The default is there, but unknown.
    assert _fields(leaks)["value"].args == "NOT NULL DEFAULT ?"


def test_a_link_to_a_secret_is_not_read(tmp_path: Path) -> None:
    _write(tmp_path, {
        ".env": SECRET + "\n",
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('leaks', function (Blueprint $table) {
            $table->string('value')->default(file_get_contents(database_path('sql/extra.sql')));
        });"""),
    })
    try:
        (tmp_path / "database" / "sql").mkdir()
        (tmp_path / "database" / "sql" / "extra.sql").symlink_to(tmp_path / ".env")
    except OSError:
        pytest.skip("symlinks are not available")
    assert "do-not-leak" not in json.dumps([m.to_dict() for m in _models(tmp_path).values()])


def test_sql_files_are_still_read(tmp_path: Path) -> None:
    _write(tmp_path, {
        "database/sql/extra.sql": "CREATE TABLE extras (id integer primary key, note text);\n",
        "database/migrations/2024_01_01_000000_a.php": _migration(
            "        DB::unprepared(file_get_contents(database_path('sql/extra.sql')));"),
    })
    assert [f.name for f in _models(tmp_path)["extras"].fields] == ["id", "note"]


@pytest.mark.parametrize(("start", "grow", "rounds"), [
    ("$a = ['x'];", "$a = array_merge($a, $a);", 24),
    ("$a = ['x'];", "$a = [...$a, ...$a];", 24),
    ("$s = 'x';", "$s = $s . $s;", 28),
    ("$s = 'x';", "$s .= $s;", 28),
    ("$s = 'x';", '$s = "$s$s";', 28),
    ("$s = 'x';", "$s = str_replace('x', 'xx', $s);", 28),
    ("$s = 'x';", "$s = implode('', [$s, $s]);", 28),
    ("$s = 'x';", "$s = sprintf('%s%s', $s, $s);", 28),
])
def test_values_that_double_in_a_loop_stay_bounded(tmp_path: Path, start: str, grow: str, rounds: int) -> None:
    import time
    import tracemalloc

    _write(tmp_path, {
        "database/migrations/2024_01_01_000000_a.php": _migration(f"""        {start}
        foreach ([{', '.join(str(i) for i in range(rounds))}] as $i) {{
            {grow}
        }}"""),
        "database/migrations/2024_01_02_000000_b.php": _migration(
            "        Schema::create('after', function (Blueprint $table) { $table->id(); });"),
    })
    tracemalloc.start()
    began = time.perf_counter()
    try:
        models = _models(tmp_path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert "after" in models
    assert peak < 64 * 1024 * 1024
    assert time.perf_counter() - began < 10


@pytest.mark.parametrize("unit", ["$x", "${x}", "\\101", "\\x41", "\\u{41}"])
def test_long_interpolated_strings_lex_in_linear_time(unit: str) -> None:
    import time

    from orm_lens.eloquent_parser import parse_php

    text = '<?php\n$s = "' + unit * 400_000 + '";\n'
    began = time.perf_counter()
    parse_php(Path("big.php"), text)
    assert time.perf_counter() - began < 5


# -- review of #505, round 3 --------------------------------------------------


def test_a_path_with_a_nul_byte_is_an_unknown_value(tmp_path: Path) -> None:
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('notes', function (Blueprint $table) {
            $table->string('body')->default(file_get_contents(database_path("bad\\0.sql")));
        });""")})
    assert _fields(_models(tmp_path)["notes"])["body"].args == "NOT NULL DEFAULT ?"


def _bounded_scan(tmp_path: Path, body: str) -> dict[str, ParsedModel]:
    import time
    import tracemalloc

    _write(tmp_path, {
        "database/migrations/2024_01_01_000000_a.php": _migration(body),
        "database/migrations/2024_01_02_000000_b.php": _migration(
            "        Schema::create('after', function (Blueprint $table) { $table->id(); });"),
    })
    tracemalloc.start()
    began = time.perf_counter()
    try:
        models = _models(tmp_path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert "after" in models
    assert peak < 64 * 1024 * 1024
    assert time.perf_counter() - began < 10
    return models


_RENDER_ROUNDS = ", ".join(str(i) for i in range(24))
_COMPARE_ROUNDS = ", ".join(str(i) for i in range(28))


@pytest.mark.parametrize(("use", "column", "expected"), [
    ("$table->json('doc')->default($a);", "doc", ("json", "NOT NULL DEFAULT ?")),
    ("$table->enum('kind', $a);", "kind", ("enum(?)", "NOT NULL")),
    ("$table->string('total')->storedAs($a);", "total", ("string(255)", "NOT NULL AS (?)")),
])
def test_shared_nested_arrays_are_not_expanded(tmp_path: Path, use: str, column: str,
                                               expected: tuple[str, str]) -> None:
    models = _bounded_scan(tmp_path, f"""        $a = ['x'];
        foreach ([{_RENDER_ROUNDS}] as $i) {{
            $a = [$a, $a];
        }}
        Schema::create('docs', function (Blueprint $table) use ($a) {{
            {use}
        }});""")
    field = _fields(models["docs"])[column]
    assert (field.type, field.args) == expected


def test_deeply_nested_default_is_not_rendered(tmp_path: Path) -> None:
    rounds = ", ".join(str(i) for i in range(5000))
    models = _bounded_scan(tmp_path, f"""        $a = 'x';
        foreach ([{rounds}] as $i) {{
            $a = [$a];
        }}
        Schema::create('docs', function (Blueprint $table) use ($a) {{
            $table->json('doc')->default($a);
        }});""")
    assert _fields(models["docs"])["doc"].args == "NOT NULL DEFAULT ?"


@pytest.mark.parametrize("compare", ["$a == $b", "$a !== $b", "in_array($a, [$b])", "collect([$b])->contains($a)"])
def test_comparing_shared_nested_arrays_is_bounded(tmp_path: Path, compare: str) -> None:
    _bounded_scan(tmp_path, f"""        $a = ['x'];
        $b = ['x'];
        foreach ([{_COMPARE_ROUNDS}] as $i) {{
            $a = [$a, $a];
            $b = [$b, $b];
        }}
        if ({compare}) {{
            Schema::create('compared', function (Blueprint $table) {{ $table->id(); }});
        }}""")


def test_flat_and_small_nested_defaults_render_as_before(tmp_path: Path) -> None:
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('docs', function (Blueprint $table) {
            $table->json('tags')->default(['a', 'b']);
            $table->json('tree')->default(['a' => ['b' => [1, 2.5, true, null]]]);
            $table->enum('kind', ['x', "it's"]);
        });""")})
    docs = _fields(_models(tmp_path)["docs"])
    assert docs["tags"].args == "NOT NULL DEFAULT ['a', 'b']"
    assert docs["tree"].args == "NOT NULL DEFAULT [[[1, 2.5, true, NULL]]]"
    assert docs["kind"].type == "enum('x', 'it\\'s')"


# -- review of #505, round 4 --------------------------------------------------


def test_arrays_are_values(tmp_path: Path) -> None:
    # PHP copies an array on assignment and when it is captured: changing
    # one copy never changes another, and `$a[] = $a` appends the old $a.
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        $cols = ['a'];
        $more = $cols;
        $more[] = 'b';
        $fn = function (Blueprint $table) use ($cols) {
            foreach ($cols as $c) {
                $table->string('f_' . $c);
            }
        };
        $cols[] = 'late';
        $self = ['x'];
        $self[] = $self;
        $self['k'] = $self;
        Schema::create('t', function (Blueprint $table) use ($cols, $more, $self) {
            foreach ($more as $c) {
                $table->string('m_' . $c);
            }
            $table->json('doc')->default($self);
        });
        Schema::create('u', $fn);""")})
    models = _models(tmp_path)
    assert [f.name for f in models["t"].fields] == ["m_a", "m_b", "doc"]
    assert _fields(models["t"])["doc"].args == "NOT NULL DEFAULT ['x', ['x'], ['x', ['x']]]"
    assert [f.name for f in models["u"].fields] == ["f_a"]


@pytest.mark.parametrize("size", [20, 1000])
def test_comparing_arrays_appended_to_themselves_is_bounded(tmp_path: Path, size: int) -> None:
    items = ", ".join(str(i) for i in range(size))
    models = _bounded_scan(tmp_path, f"""        $a = [{items}];
        $b = [{items}];
        $a[] = $a;
        $b[] = $b;
        Schema::create($a == $b ? 'equal' : 'unequal', function (Blueprint $table) {{ $table->id(); }});""")
    # Two equal values: the comparison finishes, within the step budget, and
    # is known to be true (an unknown result names no table).
    assert "equal" in models


# -- review of #505, round 5 --------------------------------------------------


def test_overwriting_keys_of_a_full_array(tmp_path: Path) -> None:
    items = ", ".join(str(i) for i in range(100_000))
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration(f"""        $a = [{items}];
        $a[0] = 'first';
        $a[1] = 'second';
        $kept = $a;
        $a[] = 'one_too_many';
        Schema::create('t', function (Blueprint $table) use ($a, $kept) {{
            $table->string($kept[0]);
            $table->string($kept[1]);
            $table->string(is_array($a) ? 'still_an_array' : 'unknown');
        }});""")})
    assert [f.name for f in _models(tmp_path)["t"].fields] == ["first", "second"]


def test_the_key_is_evaluated_before_the_array_is_written(tmp_path: Path) -> None:
    # php -r: $a = ['old']; $a[0] = 'old'; $a[count($snapshot = $a)] = 'new';
    # leaves $a ['old', 'new'] and $snapshot ['old'].
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        $a = ['old'];
        $a[0] = 'old';
        $a[count($snapshot = $a)] = 'new';
        Schema::create('t', function (Blueprint $table) use ($a, $snapshot) {
            foreach ($a as $c) {
                $table->string('a_' . $c);
            }
            foreach ($snapshot as $c) {
                $table->string('s_' . $c);
            }
        });""")})
    assert [f.name for f in _models(tmp_path)["t"].fields] == ["a_old", "a_new", "s_old"]


def test_references(tmp_path: Path) -> None:
    # The names are what PHP 8.4 gives for the same code.
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        $cols = ['a'];
        $fn = function () use (&$cols) { $cols[] = 'b'; };
        $fn();
        $seen = function () use (&$cols) { return $cols; };
        $kept = $cols;
        $cols = ['z'];
        $later = $seen();
        $x = [1];
        $y = &$x;
        $y[] = 2;
        $rows = [[1], [2]];
        foreach ($rows as &$r) {
            $r[] = 9;
        }
        unset($r);
        $p = [];
        $this->add($p);
        Schema::create('t', function (Blueprint $table) use ($kept, $later, $x, $rows, $p) {
            $table->string('use_' . implode('_', $kept));
            $table->string('outer_' . implode('_', $later));
            $table->string('alias_' . implode('_', $x));
            foreach ($rows as $row) {
                $table->string('row_' . implode('_', $row));
            }
            $table->string('param_' . implode('_', $p));
        });
    }

    private function add(array &$arr): void
    {
        $arr[] = 'p';""")})
    assert [f.name for f in _models(tmp_path)["t"].fields] == [
        "use_a_b", "outer_z", "alias_1_2", "row_1_9", "row_2_9", "param_p"]


# -- review of #505, round 6 --------------------------------------------------


def test_static_before_visibility_does_not_hang(tmp_path: Path) -> None:
    import subprocess
    import sys

    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": f"""{HEAD}
return new class extends Migration
{{
    static public function name(): string
    {{
        return 'made';
    }}

    public function up(): void
    {{
        Schema::create($this->name(), function (Blueprint $table) {{ $table->id(); }});
    }}
}};
"""})
    code = ("import sys\nfrom orm_lens.eloquent_parser import scan_eloquent_models\n"
            "print(sorted(m.table_name for _, m in scan_eloquent_models(sys.argv[1])[0]))")
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True,
                          timeout=60, cwd=Path(__file__).resolve().parents[1], check=True)
    assert done.stdout.strip() == "['made']"


def test_if_not_exists_keeps_what_exists(tmp_path: Path) -> None:
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('users', function (Blueprint $table) {
            $table->id();
            $table->string('email');
            $table->index('email', 'users_email_idx');
        });
        DB::statement('CREATE TABLE IF NOT EXISTS users (id integer)');
        DB::statement('CREATE INDEX IF NOT EXISTS users_email_idx ON users (id)');
        DB::statement('ALTER TABLE users ADD COLUMN IF NOT EXISTS email text');
        DB::statement('CREATE TABLE IF NOT EXISTS logs (id integer)');
        DB::statement('ALTER TABLE logs ADD COLUMN IF NOT EXISTS note text');
        DB::statement('CREATE INDEX IF NOT EXISTS logs_note_idx ON logs (note)');""")})
    models = _models(tmp_path)
    users, logs = models["users"], models["logs"]
    assert [(f.name, f.type) for f in users.fields] == [("id", "unsignedBigInteger"), ("email", "string(255)")]
    assert users.meta["indexes"] == "users_email_idx (email)"
    assert [(f.name, f.type) for f in logs.fields] == [("id", "integer"), ("note", "text")]
    assert logs.meta["indexes"] == "logs_note_idx (note)"


def test_dump_skips_only_the_migrations_its_rows_record(tmp_path: Path) -> None:
    mysql = """-- 2024_02_01_000000_add_plan was planned for the next release.
CREATE TABLE `teams` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB;
CREATE TABLE `notes` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT,
  `body` varchar(255) NOT NULL DEFAULT '2024_03_01_000000_add_owner',
  PRIMARY KEY (`id`)
) ENGINE=InnoDB;
INSERT INTO `migrations` VALUES (1,'2024_01_01_000000_create_teams_table',1);
"""
    pgsql = """-- 2024_02_01_000000_add_plan was planned for the next release.
CREATE TABLE public.teams (
    id bigint NOT NULL
);
CREATE TABLE public.notes (
    id bigint NOT NULL,
    body character varying(255) DEFAULT '2024_03_01_000000_add_owner'::character varying NOT NULL
);
COPY public.migrations (id, migration, batch) FROM stdin;
1\t2024_01_01_000000_create_teams_table\t1
\\.
"""
    for name, dump in (("mysql", mysql), ("pgsql", pgsql)):
        root = tmp_path / name
        _write(root, {
            f"database/schema/{name}-schema.sql": dump,
            "database/migrations/2024_01_01_000000_create_teams_table.php": _migration(
                "        Schema::create('teams', function (Blueprint $table) { $table->id(); $table->string('old'); });"),
            "database/migrations/2024_02_01_000000_add_plan.php": _migration(
                "        Schema::table('teams', function (Blueprint $table) { $table->string('plan'); });"),
            "database/migrations/2024_03_01_000000_add_owner.php": _migration(
                "        Schema::table('teams', function (Blueprint $table) { $table->string('owner'); });"),
        })
        assert list(_fields(_models(root)["teams"])) == ["id", "plan", "owner"], name


def test_many_appends_are_linear(tmp_path: Path) -> None:
    items = ", ".join(str(i) for i in range(20_000))
    models = _bounded_scan(tmp_path, f"""        $a = [];
        foreach ([{items}] as $i) {{
            $a[] = $i;
        }}
        $a[50000] = 'far';
        $a[] = 'next';
        Schema::create('t', function (Blueprint $table) use ($a) {{
            $table->string('n_' . count($a));
            $table->string($a[50001]);
        }});""")
    assert list(_fields(models["t"])) == ["n_20002", "next"]


def test_array_literals_stop_at_the_item_cap(tmp_path: Path) -> None:
    def table(name: str, size: int) -> str:
        items = ", ".join("0" for _ in range(size))
        return _migration(f"""        $a = [{items}];
        Schema::create('{name}', function (Blueprint $table) use ($a) {{
            $table->id();
            $table->string('n_' . count($a));
        }});""")

    _write(tmp_path, {
        "database/migrations/2024_01_01_000000_a.php": table("fits", 100_000),
        "database/migrations/2024_01_02_000000_b.php": table("over", 100_001),
    })
    models = _models(tmp_path)
    assert list(_fields(models["fits"])) == ["id", "n_100000"]
    assert list(_fields(models["over"])) == ["id"]


def test_reference_parameters(tmp_path: Path) -> None:
    # Types are not checked: only "&" right before the variable makes a
    # reference, not the one of an intersection type.
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        $it = ['a'];
        $this->clear($it);
        $cols = [];
        $this->add(columns: $cols);
        Schema::create('t', function (Blueprint $table) use ($it, $cols) {
            $table->string(is_null($it) ? 'cleared' : 'kept');
            $table->string('named_' . implode('_', $cols));
        });
    }

    private function clear(Countable&Iterator $arg): void
    {
        $arg = null;
    }

    private function add(array &$columns): void
    {
        $columns[] = 'p';""")})
    assert list(_fields(_models(tmp_path)["t"])) == ["kept", "named_p"]


def test_a_reference_assignment_gives_a_copy(tmp_path: Path) -> None:
    # php: $a = ['old']; $a[0] = 'old'; $snapshot = ($b = &$a); $b[] = 'new';
    # leaves $a ['old', 'new'] and $snapshot ['old'].
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        $a = ['old'];
        $a[0] = 'old';
        $snapshot = ($b = &$a);
        $b[] = 'new';
        Schema::create('t', function (Blueprint $table) use ($a, $snapshot) {
            $table->string('a_' . implode('_', $a));
            $table->string('s_' . implode('_', $snapshot));
        });""")})
    assert list(_fields(_models(tmp_path)["t"])) == ["a_old_new", "s_old"]


def test_broken_php_is_skipped_not_raised(tmp_path: Path) -> None:
    # Found by mutating the corpus: a group expected after "while" or
    # "catch" that isn't there.
    _write(tmp_path, {
        "database/migrations/2024_01_01_000000_a.php": _migration("        while <= 1 {}\n        try {} catch \\ {}"),
        "database/migrations/2024_01_02_000000_b.php": _migration(
            "        Schema::create('after', function (Blueprint $table) { $table->id(); });"),
    })
    assert "after" in _models(tmp_path)


# -- review of #505, round 7 --------------------------------------------------


def test_integers_overflow_to_floats_as_in_php(tmp_path: Path) -> None:
    # The defaults are what var_export gives in PHP 8.4 for the same code.
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        $n = 2;
        foreach ([1, 2, 3, 4, 5, 6, 7] as $i) {
            $n = $n * $n;
        }
        Schema::create('t', function (Blueprint $table) use ($n) {
            $table->float('squared')->default($n);
            $table->float('max_plus_one')->default(PHP_INT_MAX + 1);
            $table->float('negated_min')->default(-PHP_INT_MIN);
            $table->bigInteger('cast_back')->default((int) (PHP_INT_MAX + 1));
            $table->float('min_minus_one')->default(PHP_INT_MIN - 1);
            $table->float('literal')->default(9223372036854775808);
            $table->float('half')->default(0.5);
            $table->float('whole')->default(2.0);
            $table->string('c_' . (PHP_INT_MAX + 1));
        });""")})
    fields = _fields(_models(tmp_path)["t"])
    assert {name: f.args for name, f in fields.items()} == {
        "squared": "NOT NULL DEFAULT 3.402823669209385E+38",
        "max_plus_one": "NOT NULL DEFAULT 9.223372036854776E+18",
        "negated_min": "NOT NULL DEFAULT 9.223372036854776E+18",
        "cast_back": "NOT NULL DEFAULT -9223372036854775807-1",
        "min_minus_one": "NOT NULL DEFAULT -9.223372036854776E+18",
        "literal": "NOT NULL DEFAULT 9.223372036854776E+18",
        "half": "NOT NULL DEFAULT 0.5",
        "whole": "NOT NULL DEFAULT 2.0",
        "c_9.2233720368548E+18": "NOT NULL",
    }


def test_squaring_in_a_loop_is_bounded(tmp_path: Path) -> None:
    rounds = ", ".join(str(i) for i in range(40))
    models = _bounded_scan(tmp_path, f"""        $n = 2;
        foreach ([{rounds}] as $i) {{
            $n = $n * $n;
        }}
        Schema::create('t', function (Blueprint $table) use ($n) {{
            $table->float('big')->default($n);
        }});""")
    assert _fields(models["t"])["big"].args == "NOT NULL DEFAULT INF"


def test_by_reference_foreach_stores_values(tmp_path: Path) -> None:
    # php: $rows ends [['a', 'b']], and so does $snapshot. (No unset($r):
    # reading $r for it would hide the bug.)
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        $rows = [['a']];
        foreach ($rows as &$r) {
            $r[] = 'b';
        }
        $snapshot = $rows;
        foreach ($rows as $row) {
            $row[] = 'c';
        }
        Schema::create('t', function (Blueprint $table) use ($rows, $snapshot) {
            $table->string('rows_' . implode('_', $rows[0]));
            $table->string('snapshot_' . implode('_', $snapshot[0]));
        });""")})
    assert list(_fields(_models(tmp_path)["t"])) == ["rows_a_b", "snapshot_a_b"]


@pytest.mark.parametrize(("driver", "expected"), [
    ("pgsql", None),
    ("sqlite", None),
    ("mariadb", "users_idx (note)"),
])
def test_index_names_are_schema_wide_outside_mysql(tmp_path: Path, driver: str, expected: str | None) -> None:
    _write(tmp_path, {
        "config/database.php": f"<?php\n\nreturn ['default' => 'main', 'connections' => "
                               f"['main' => ['driver' => '{driver}']]];\n",
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('logs', function (Blueprint $table) {
            $table->string('body');
            $table->index('body', 'users_idx');
        });
        Schema::create('users', function (Blueprint $table) {
            $table->string('note');
        });
        DB::statement('CREATE INDEX IF NOT EXISTS users_idx ON users (note)');"""),
    })
    assert _models(tmp_path)["users"].meta.get("indexes") == expected


# -- review of #505, round 8 --------------------------------------------------


def test_integer_literals_past_the_float_range_are_inf(tmp_path: Path) -> None:
    huge = "1" + "0" * 309
    _write(tmp_path, {
        "database/migrations/2024_01_01_000000_a.php": _migration(f"""        Schema::create('t', function (Blueprint $table) {{
            $table->float('big')->default({huge});
            $table->float('small')->default(-{huge});
            $table->float('near')->default(1{"0" * 308});
        }});"""),
        "database/migrations/2024_01_02_000000_b.php": _migration(
            "        Schema::create('after', function (Blueprint $table) { $table->id(); });"),
    })
    models = _models(tmp_path)
    assert {name: f.args for name, f in _fields(models["t"]).items()} == {
        "big": "NOT NULL DEFAULT INF",
        "small": "NOT NULL DEFAULT -INF",
        "near": "NOT NULL DEFAULT 1.0E+308",
    }
    assert "after" in models


@pytest.mark.parametrize("where", ["parse", "run"])
def test_an_unexpected_error_skips_only_its_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                      where: str) -> None:
    from orm_lens import eloquent_parser

    # Only the first migration meets the bug; the second is read as usual.
    def first(path: Path) -> bool:
        return path.name.startswith("2024_01_01")

    if where == "parse":
        parse = eloquent_parser._Parser.file

        def broken_parse(self: eloquent_parser._Parser) -> None:
            if first(self.f.path):
                raise ZeroDivisionError("a bug in the reader")
            parse(self)

        monkeypatch.setattr(eloquent_parser._Parser, "file", broken_parse)
    else:
        binary = eloquent_parser._Runner.binary

        def broken_binary(self: eloquent_parser._Runner, n: object, env: object, frame: eloquent_parser._Frame) -> object:
            if first(frame.file.path):
                raise ZeroDivisionError("a bug in the reader")
            return binary(self, n, env, frame)

        monkeypatch.setattr(eloquent_parser._Runner, "binary", broken_binary)
    _write(tmp_path, {
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('first', function (Blueprint $table) { $table->id(); });
        $x = 1 + 1;
        Schema::create('skipped', function (Blueprint $table) { $table->id(); });"""),
        "database/migrations/2024_01_02_000000_b.php": _migration("""        $y = 2 + 2;
        Schema::create('after', function (Blueprint $table) { $table->id(); });"""),
    })
    models = _models(tmp_path)
    # A file that can't be parsed is skipped whole; one that fails running
    # keeps what ran before.
    expected = {"after"} if where == "parse" else {"first", "after"}
    assert set(models) == expected


def _connection_config(driver: str, reporting: str = "mysql") -> str:
    return (f"<?php\n\nreturn ['default' => 'main', 'connections' => ['main' => ['driver' => '{driver}'], "
            f"'reporting' => ['driver' => '{reporting}']]];\n")


def test_the_dump_is_read_with_its_connections_driver(tmp_path: Path) -> None:
    # The default connection is SQLite, the dump's is MariaDB: index names
    # are per table there.
    _write(tmp_path, {
        "config/database.php": _connection_config("sqlite", reporting="mariadb"),
        "database/schema/reporting-schema.sql": """CREATE TABLE `logs` (
  `body` varchar(255) NOT NULL,
  KEY `lookup_idx` (`body`)
);
CREATE TABLE `users` (
  `note` varchar(255) NOT NULL
);
CREATE INDEX IF NOT EXISTS lookup_idx ON users (note);
""",
        "database/migrations/2024_01_01_000000_a.php": _migration(
            "        Schema::create('after', function (Blueprint $table) { $table->id(); });"),
    })
    assert _models(tmp_path)["users"].meta.get("indexes") == "lookup_idx (note)"


def test_index_owners_are_compared_by_resolved_connection(tmp_path: Path) -> None:
    _write(tmp_path, {
        "config/database.php": _connection_config("sqlite"),
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('logs', function (Blueprint $table) {
            $table->string('body');
            $table->index('body', 'lookup_idx');
        });
        Schema::connection('main')->create('users', function (Blueprint $table) {
            $table->string('note');
        });
        DB::statement('CREATE INDEX IF NOT EXISTS lookup_idx ON users (note)');"""),
    })
    assert "indexes" not in _models(tmp_path)["users"].meta


def test_int_cast_of_a_string_reads_its_numeric_prefix(tmp_path: Path) -> None:
    # The values are what PHP 8.4 gives.
    cases = {"months": ("12 months", 12), "signed": ("  -3.9e1x", -39), "inf": ("1e400", 0),
             "dot": (".5", 0), "big": ("1e30", 9223372036854775807), "none": ("abc", 0)}
    columns = "\n".join(f"            $table->integer('{name}')->default((int) '{text}');"
                        for name, (text, _) in cases.items())
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration(
        f"        Schema::create('t', function (Blueprint $table) {{\n{columns}\n        }});")})
    fields = _fields(_models(tmp_path)["t"])
    assert {name: f.args for name, f in fields.items()} == {
        name: f"NOT NULL DEFAULT {value}" for name, (_, value) in cases.items()}


def test_an_int_and_a_float_are_ordered_as_floats(tmp_path: Path) -> None:
    # php: PHP_INT_MAX < PHP_INT_MAX + 1 is false, the two are the same double.
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration(
        "        Schema::create(PHP_INT_MAX < PHP_INT_MAX + 1 ? 'less' : 'not_less', "
        "function (Blueprint $table) { $table->id(); });")})
    assert set(_models(tmp_path)) == {"not_less"}


# -- review of #505, round 9 --------------------------------------------------


def test_the_dumps_tables_are_on_its_connection(tmp_path: Path) -> None:
    _write(tmp_path, {
        "config/database.php": _connection_config("mysql", reporting="sqlite"),
        "database/schema/reporting-schema.sql": """CREATE TABLE logs (
  body varchar(255) NOT NULL
);
CREATE INDEX lookup_idx ON logs (body);
""",
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::connection('reporting')->create('users', function (Blueprint $table) {
            $table->string('note');
        });
        DB::connection('reporting')->statement('CREATE INDEX IF NOT EXISTS lookup_idx ON users (note)');"""),
    })
    models = _models(tmp_path)
    assert models["logs"].meta.get("connection") == "reporting"
    assert "indexes" not in models["users"].meta


def test_a_dump_with_no_known_default_is_the_defaults(tmp_path: Path) -> None:
    _write(tmp_path, {
        "database/schema/mysql-schema.sql": """CREATE TABLE logs (
  body varchar(255) NOT NULL
);
""",
        "database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::table('logs', function (Blueprint $table) {
            $table->string('note');
        });"""),
    })
    models = _models(tmp_path)
    assert "connection" not in models["logs"].meta
    assert {"body", "note"} <= {f.name for f in models["logs"].fields}


def test_a_budget_spent_does_not_reach_the_next_constructor(tmp_path: Path) -> None:
    rounds = ", ".join(str(i) for i in range(100))
    _write(tmp_path, {
        "database/migrations/2024_01_01_000000_a.php": _migration(f"""        foreach ([{rounds}] as $i) {{
            foreach ([{rounds}] as $j) {{
                foreach ([{rounds}] as $k) {{
                    $x = $k;
                }}
            }}
        }}"""),
        "database/migrations/2024_01_02_000000_b.php": f"""{HEAD}
return new class extends Migration
{{
    private $name;

    public function __construct()
    {{
        $this->name = 'made';
    }}

    public function up(): void
    {{
        Schema::create($this->name, function (Blueprint $table) {{ $table->id(); }});
    }}
}};
""",
    })
    assert set(_models(tmp_path)) == {"made"}


def test_numbers_are_ascii_and_any_length(tmp_path: Path) -> None:
    # The values are what PHP 8.4 gives.
    zeros = "0" * 4300
    nines = "9" * 5000
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration(f"""        Schema::create('t', function (Blueprint $table) {{
            $table->integer('arabic')->default((int) '\u0661\u0662 months');
            $table->integer('zeros')->default((int) '{zeros}7');
            $table->integer('long')->default((int) '{nines}');
            $table->integer('short')->default((int) '99999999999999999999 x');
            $table->float('literal')->default(1{zeros});
        }});
        $keys = ['99999999999999999999' => 'big', '\u0661' => 'arabic', '7' => 'seven', '-0' => 'negzero'];
        Schema::create('k', function (Blueprint $table) use ($keys) {{
            foreach ($keys as $key => $name) {{
                $table->string($name . (is_string($key) ? '_string' : '_int'));
            }}
        }});""")})
    models = _models(tmp_path)
    assert {name: f.args for name, f in _fields(models["t"]).items()} == {
        "arabic": "NOT NULL DEFAULT 0",
        "zeros": "NOT NULL DEFAULT 7",
        "long": "NOT NULL DEFAULT 0",
        "short": "NOT NULL DEFAULT 9223372036854775807",
        "literal": "NOT NULL DEFAULT INF",
    }
    assert list(_fields(models["k"])) == ["big_string", "arabic_string", "seven_int", "negzero_string"]


def test_overlong_numbers_in_the_project_settings_are_ignored(tmp_path: Path) -> None:
    nines = "9" * 5000
    _write(tmp_path, {
        "app/Providers/AppServiceProvider.php": f"<?php\n\nSchema::defaultStringLength({nines});\n",
        "database/migrations/2024_01_01_000000_a.php": _migration(
            "        Schema::create('t', function (Blueprint $table) { $table->string('name'); });"),
    }, laravel="^" + nines)
    assert _fields(_models(tmp_path)["t"])["name"].type == "string(255)"


def test_php_string_functions(tmp_path: Path) -> None:
    # PHP 8.4: strtolower, strtoupper and ucfirst change ASCII letters only,
    # trim strips " \t\n\r\0\x0B", and Str::studly splits on space, - and _.
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('t', function (Blueprint $table) {
            $table->string(strtolower('\u00c4B'));
            $table->string(mb_strtolower('\u00c4C'));
            $table->string(ucfirst('\u00e9lan'));
            $table->string(trim("\\0 d\\u{a0}"));
            $table->string(Str::studly("e\\tf-g h_i"));
            $table->string(Str::snake('\u00dfa b'));
        });""", uses="use Illuminate\\Support\\Str;\n")})
    assert list(_fields(_models(tmp_path)["t"])) == [
        "\u00c4b", "\u00e4c", "\u00e9lan", "d\u00a0", "E\tfGHI", "\u00dfa_b"]


def test_sql_whitespace_is_ascii_and_names_are_not(tmp_path: Path) -> None:
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        DB::statement("CREATE\\u{a0}TABLE spaced (id int)");
        DB::statement('CREATE TABLE \u00e9t\u00e9 (id int)');""")})
    assert set(_models(tmp_path)) == {"\u00e9t\u00e9"}


def test_an_array_as_an_array_key_ends_the_migration(tmp_path: Path) -> None:
    # PHP 8.4: TypeError "Cannot access offset of type array on array".
    for statement in ("$a[$k] = 'x';", "$v = $a[$k];", "$a = [$k => 'x'];"):
        root = tmp_path / str(len(list(tmp_path.iterdir())))
        _write(root, {
            "database/migrations/2024_01_01_000000_a.php": _migration(f"""        Schema::create('before', function (Blueprint $table) {{ $table->id(); }});
        $k = [1];
        $a = [];
        {statement}
        Schema::create('after', function (Blueprint $table) {{ $table->id(); }});"""),
            "database/migrations/2024_01_02_000000_b.php": _migration(
                "        Schema::create('next', function (Blueprint $table) { $table->id(); });"),
        })
        assert set(_models(root)) == {"before", "next"}, statement


def test_explicit_octal_literals(tmp_path: Path) -> None:
    # PHP 8.1: 0o17 and 0O17 are 15, as 017 is.
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('t', function (Blueprint $table) {
            $table->integer('a')->default(0o17);
            $table->integer('b')->default(0O17);
            $table->integer('c')->default(0o1_7);
            $table->integer('d')->default(017);
        });""")})
    assert {name: f.args for name, f in _fields(_models(tmp_path)["t"]).items()} == {
        name: "NOT NULL DEFAULT 15" for name in "abcd"}


def test_a_php_name_may_look_like_a_number(tmp_path: Path) -> None:
    # PHP 8.4: \u0661\u0662 is a name (bytes from 0x80 up), so it can be a constant.
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": f"""{HEAD}
return new class extends Migration
{{
    const \u0661\u0662 = 'x';

    public function up(): void
    {{
        Schema::create('t', function (Blueprint $table) {{
            $table->string('c_' . self::\u0661\u0662);
        }});
    }}
}};
"""})
    assert list(_fields(_models(tmp_path)["t"])) == ["c_x"]


def _sql_models(tmp_path: Path, sql: str, driver: str = "pgsql") -> dict[str, ParsedModel]:
    _write(tmp_path, {
        "config/database.php": _connection_config(driver),
        "database/migrations/2024_01_01_000000_a.php": _migration(
            "        DB::unprepared(<<<'SQL'\n" + sql + "\nSQL);"),
    })
    return _models(tmp_path)


def test_sql_names_fold_only_ascii_letters(tmp_path: Path) -> None:
    # PostgreSQL (UTF-8) lower-cases only A-Z in an unquoted name.
    models = _sql_models(tmp_path, """CREATE TABLE \u00c9v\u00e9nements (id int);
ALTER TABLE "\u00c9v\u00e9nements" ADD COLUMN note text;
CREATE TABLE EVENTS (id int);
ALTER TABLE "events" ADD COLUMN note text;""")
    assert set(models) == {"\u00c9v\u00e9nements", "events"}
    assert list(_fields(models["\u00c9v\u00e9nements"])) == ["id", "note"]
    assert list(_fields(models["events"])) == ["id", "note"]


def test_sql_keywords_end_where_a_name_would(tmp_path: Path) -> None:
    # check\u00e9 and exclude_x are names; U+00A0 is a name character, not
    # whitespace; AS (( ... )) still ends the type.
    models = _sql_models(tmp_path, """CREATE TABLE settings (
    check\u00e9 integer,
    exclude_x integer,
    \u00a0id integer,
    total integer AS ((check\u00e9 + 1)),
    CHECK (check\u00e9 > 0),
    CHECK(exclude_x > 0)
);""", driver="mysql")
    fields = _fields(models["settings"])
    assert list(fields) == ["check\u00e9", "exclude_x", "\u00a0id", "total"]
    assert fields["total"].type == fields["check\u00e9"].type


def test_references_lists_are_read_past_quoted_parentheses(tmp_path: Path) -> None:
    models = _sql_models(tmp_path, """CREATE TABLE parent (id int PRIMARY KEY, "key)part" int UNIQUE);
CREATE TABLE child (
    a int REFERENCES parent ("key)part") ON DELETE CASCADE,
    b int,
    c int REFERENCES parent,
    FOREIGN KEY (b) REFERENCES parent ("key)part")
);""")
    fields = _fields(models["child"])
    assert (fields["a"].references, fields["a"].on_delete) == (("key)part",), "CASCADE")
    assert fields["b"].references == ("key)part",)
    assert fields["c"].references == ("id",)


def test_migration_rows_in_a_schema_with_a_non_ascii_name(tmp_path: Path) -> None:
    _write(tmp_path, {
        "database/schema/pgsql-schema.sql": """CREATE TABLE public.users (
    id bigint NOT NULL,
    email character varying(255) NOT NULL
);
COPY "m\u00e9tier".migrations (id, migration, batch) FROM stdin;
1\t2024_01_01_000000_create_users_table\t1
\\.
""",
        "database/migrations/2024_01_01_000000_create_users_table.php": _migration(
            "        Schema::create('users', function (Blueprint $table) { $table->id(); $table->string('old'); });"),
    })
    assert list(_fields(_models(tmp_path)["users"])) == ["id", "email"]


def test_inflector_patterns_are_ascii() -> None:
    # doctrine/inflector compiles its rules without /u: \\w is ASCII there.
    assert plural("Software") == "Software"
    assert plural("\u00c9ware") == "\u00c9wares"


def test_raw_index_columns_are_sql_names(tmp_path: Path) -> None:
    _write(tmp_path, {"database/migrations/2024_01_01_000000_a.php": _migration("""        Schema::create('t', function (Blueprint $table) {
            $table->string('a$b');
            $table->string('c');
            $table->rawIndex('a$b, c DESC', 't_idx');
        });""")})
    assert _models(tmp_path)["t"].meta["indexes"] == "t_idx (a$b, c)"
