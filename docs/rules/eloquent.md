# Laravel Eloquent (preview)

`scan`, `list`, `describe`, `hover` and `er` read Laravel projects as well as Django, SQLAlchemy, Prisma, Drizzle, Rails, EF Core, TypeORM, Sequelize, GORM and JPA models, and so do the MCP tools `list_apps`, `list_models`, `describe_model`, `find_relations` and `er_diagram`. An Eloquent model declares no columns: its table is whatever the migrations build. So the migrations in `database/migrations` are replayed, in the order `php artisan migrate` runs them, and the models in the project's PHP files are matched to the tables they build. Everything is read as text, with no PHP, no Composer, no `vendor/` and no database.

```bash
uvx orm-lens scan -f table     # every table the migrations build, with its model
uvx orm-lens er -f mermaid     # ER diagram: mermaid, dbml, d2, plantuml or dot
uvx orm-lens describe Post     # one table: columns, keys and what each does on delete
```

The other commands don't read Laravel yet, and neither does the VS Code extension. The Django analyses never see an Eloquent model, and a Python relation never points at one.

## What is read

A Laravel project is a directory with `database/migrations` (or only a schema dump in `database/schema`, when every migration was squashed into it) and an `artisan` script, or a `composer.json` that requires `laravel/framework`, `illuminate/database` or Lumen. Every one in the workspace is read; `vendor`, `node_modules`, `storage`, `bootstrap`, `public`, build and test directories, hidden directories, files over 2 MB and anything that isn't a regular file are skipped, and nothing outside the workspace is read (a symlink that leads out of it included). The MCP server accepts a workspace when any supported project is found in it; when nothing else qualifies it, it looks for a Laravel project at most four directories down.

**Migrations** are the `*_*.php` files of `database/migrations` (not its subdirectories), sorted by file name, as `Migrator` does. Each one's `up()` is run by a small interpreter that knows what migrations usually do around the schema calls: variables, string concatenation and interpolation, arrays, `foreach` over them, `if`/`else`, `match`, `switch`, `try`, the migration's properties, constants and helper methods, closures, `config()` (read from `config/*.php`, with `env()` taken from `.env.example`; `.env` is never read), functions the project declares itself (a `helpers.php`), `Schema::hasTable()` / `hasColumn()` / `hasIndex()` against the schema built so far, and `DB::getDriverName()` from the default connection. A condition it can't decide takes the first branch. Loops other than `foreach` over a known array are skipped, as are calls it doesn't know (queries, events, jobs, data fixes).

- `Schema::create`, `table`, `drop`, `dropIfExists`, `rename`, `dropColumns`, `connection(...)`, `withoutForeignKeyConstraints`, and the global settings a service provider makes (`Schema::defaultStringLength`, `morphUsingUuids` / `morphUsingUlids`).
- Every column type of `Blueprint` (`id`, `foreignId`, `foreignIdFor`, `string`, `decimal`, `enum`, `json`, `uuid`, `ulid`, `morphs` and its variants, `timestamps`, `softDeletes`, `rememberToken`, ...) with its modifiers (`nullable`, `default`, `useCurrent`, `unsigned`, `autoIncrement`, `after`, `first`, `storedAs` / `virtualAs`, `change`), indexes (`primary`, `unique`, `index`, `fullText`, `spatialIndex`, on a column or the table, named as `createIndexName` names them) and their drops and renames.
- Foreign keys from `foreign()->references()->on()`, `constrained()` (the table is `Str::plural` of the column name without its `_<key>` suffix, or the model's table for `foreignIdFor` from Laravel 11 on), `cascadeOnDelete()`, `nullOnDelete()`, `restrictOnDelete()`, `onDelete(...)`, and their drops.
- The SQL of `DB::statement` and `DB::unprepared`: `CREATE TABLE`, `CREATE INDEX`, `ALTER TABLE` (add, drop, modify, change and rename columns, keys and constraints), `DROP TABLE` / `INDEX` and `RENAME TABLE`, in MySQL, PostgreSQL and SQLite syntax.

**Schema dump.** When `database/schema/<connection>-schema.sql` exists (`php artisan schema:dump`; the default connection's, else the first), it is loaded first, as `migrate` does on an empty database, and only the migrations it doesn't list in its `migrations` rows are run after it. mysqldump, pg_dump and SQLite dumps are read.

**Laravel version.** It is the one `composer.lock` installs, else the first number of the `composer.json` constraint, else 13. It decides three things:

- `->change()` redefines the whole column from Laravel 11 on, so a modifier that isn't repeated (`nullable`, `default`) is lost; before 11 (doctrine/dbal) only the attributes the call names change.
- Before 11 the added and changed columns of a `Schema::table` run before its other commands; from 11 on everything runs in the order written.
- `foreignIdFor` points `constrained()` at the model's table from 11 on, and before 11 makes an integer column only for a model whose key is an incrementing `int`.
- On SQLite, a foreign key added to an existing table is made from 11 on (the table is rebuilt); before 11 SQLite only gets the keys a table is created with.

`Schema::getIndexes()`, `getIndexListing()`, `getForeignKeys()`, `getColumns()` and `getColumnListing()` answer from the schema built so far, in the shape Laravel returns; on MySQL the indexes include the one InnoDB adds for a foreign key that no index starts with.

**Tables** are the tables the replay ends with, under their own names (without the connection's prefix); the `migrations` table is left out. A table the migrations only alter (one a package's migration creates) is listed too, with `meta.createdOutside`, and `describe` labels it `table "name"` rather than `Schema::create`. A table built on another connection has `meta.connection`. Every model that maps a table brings its relationships; one two classes share (an inherited method) is listed once.

**Columns** keep the `Blueprint` type: `unsignedBigInteger` for `id()` and `foreignId()`, `string(255)` (or the `defaultStringLength` a provider sets), `decimal(8, 2)`, `enum('draft', 'live')`, `timestamp`; a column that comes from SQL keeps the SQL type (`varchar(40)`). `args` shows `NOT NULL`, `UNIQUE` (a unique index on that column alone), `AUTO_INCREMENT`, `AS (...)` for a generated column and `DEFAULT ...`. An auto-increment column is the primary key, as MySQL and SQLite make it, unless the blueprint names a `primary` of its own; a composite key is listed in `meta.primaryKey`. The other indexes are in `meta.indexes` with their names. Each column points at the migration line that last defined it; when that is another file than the one that created the table, `declarationFile` says so.

**Foreign keys** are the constraints the replay leaves in the database, each shown on one of its columns with the model it points at and its delete policy (`CASCADE`, `SET_NULL`, `RESTRICT`, `NO_ACTION`, `SET_DEFAULT`). A key on the columns of a unique index or of the primary key is a `OneToOneField`.

**Models** are the classes that extend `Illuminate\Database\Eloquent\Model`, `Authenticatable`, `Pivot` / `MorphPivot` or a model of a package with a known table (`DatabaseNotification`, Sanctum, Passport, and Spatie's permission, media library and activity log models, with the table names their config files give), directly or through classes of the project. A model's table is `$table`, else what its own `getTable()` returns, else `Str::snake(Str::pluralStudly(class_basename))` (`UserProfile` → `user_profiles`, `Person` → `people`), with the same English rules Laravel takes from doctrine/inflector. The key is `$primaryKey` (`id`), a string when the model uses `HasUuids`, `HasVersion7Uuids` or `HasUlids` and the key is among its `uniqueIds()`, else `$keyType`. A table is listed under the name of the class that maps it (`meta.eloquentModel` gives its full name and file), else under the table's name.

**Relationships** are the model's methods that return `$this->hasOne(...)`, `hasMany`, `belongsTo`, `belongsToMany`, `morphTo`, `morphOne`, `morphMany`, `morphToMany`, `morphedByMany`, `hasOneThrough` or `hasManyThrough`, with anything chained after it. Each one lists its target model, whether it is a collection, and the pivot table of a many-to-many (the second argument, else the two models' snake names in alphabetical order, `post_tag`) or the intermediate table of a `*Through`. A relationship is a navigation, not a key: a `belongsTo` whose column has no constraint in the database is shown as a relationship, and the column stays a plain column.

## Limits

- Migrations are replayed with the semantics of the Laravel version in the project's lock file. A database migrated long ago under an older version can differ: a `->change()` that ran under Laravel 10 kept `nullable`, the same file under 11 or later drops it. A `schema:dump` taken from that database shows what it really has.
- Migrations that packages register from `vendor/` (`loadMigrationsFrom`, `publishesMigrations` not yet published) are not read, so their tables are missing; tables they create and the project's migrations alter are listed with `meta.createdOutside`. Paths a provider adds with `loadMigrationsFrom` inside the project, and modules (nwidart/laravel-modules) with migrations of their own, are not read either.
- `.env` is never read (it holds secrets), only `.env.example`: a project whose real database settings differ from it can take another branch in migrations that check `DB::getDriverName()`, `config()` or `env()`. `app()->environment()` is `production`.
- The interpreter doesn't run queries or loops other than `foreach`, so a migration that builds its schema from database rows (custom fields renamed after what a table holds), or from a `for` / `while` loop, is replayed only where its calls don't depend on them. `Schema::hasTable` and `hasColumn` answer from the replay, not from a database.
- The indexes listed are the ones the migrations name; the one InnoDB adds by itself for a foreign key is not listed.
- Types are Laravel's (`string(255)`), not the column types a given database driver writes (`varchar(255)` on MySQL, `varchar` on SQLite); columns that come from SQL (`DB::statement`, a dump) keep their SQL type. Index names are kept, but the default length of indexed strings, collations, comments and the engine are not shown.
- A table prefix set on the connection is not added to the names.
- One table is kept per name, whatever the connection: when a migration creates a table whose name another connection already has, the later one replaces it and says so in `meta.replacedTable` (connection, file and line of the one dropped). None of the nine applications read does this.
- A model whose table comes from code that isn't a plain property or a `getTable()` with a literal (`$this->table` set in the constructor, a trait that computes it) gets the default name. Models in `vendor/` are only known for the packages listed above.
- `morphTo` has no target model, and the polymorphic keys (`commentable_type`, `commentable_id`) are not foreign keys, since the database has none.

## Apps

Every Laravel project is an app of its own, named after its directory (`eloquent` when the workspace root is the project, `eloquent_2` if another app already has that name). `orm-lens scan --format json` marks its models with `"orm": "eloquent"` and adds `tableName`. Django models serialize exactly as before.

## How it was checked

Nine open-source Laravel applications were read: BookStack, Akaunting, Firefly III, Invoice Ninja, Koel, Laravel.io, Monica, Pixelfed and Snipe-IT (1,621 migrations; 636 tables, 7,670 columns and 613 foreign keys). For five of them the truth came from Laravel itself, not from this reader: the project's dependencies were installed with Composer, `php artisan migrate` built a SQLite database, and its schema (`PRAGMA table_info`, `foreign_key_list`, `index_list`) was compared, table by table, with what the reader built from the same files.

- Koel (Laravel 13) and Monica (13) matched on everything: every table, column, primary key, foreign key, nullability, index and SQLite column type (Koel: 45 tables, 333 columns, 50 foreign keys, 102 indexes; Monica: 125, 1,555, 275, 269).
- Firefly III (13) matched on everything too (79 tables, 662 columns, 113 foreign keys, 67 indexes); the one table more in the database comes from a package's migration in `vendor/`.
- Snipe-IT (12): all 63 tables, foreign keys, primary keys and 123 indexes, 937 of 938 columns; the other is renamed by a migration from the custom fields it reads from the database.
- Akaunting (10): all 45 tables and the 474 columns of the tables its own migrations create, with their nullability and unique keys. The 17 other columns, one foreign key and five indexes are on two tables a package migration in `vendor/` creates (plank/laravel-mediable). 33 column types differ only in name: Laravel 10 writes `float` for `double` on SQLite, and doctrine/dbal, which rebuilds a SQLite table for `->change()`, writes its own names (`clob`, `double precision`, `varchar(255)`).

Invoice Ninja's `schema:dump`, taken from MySQL, was compared, with a separate parser of its own, with the reader's replay of the 256 migrations the dump lists (the dump itself set aside): all 69 tables, 125 foreign keys and primary keys, and 1,582 of 1,583 columns (the other was added by a migration since deleted from the repository). 77 columns are `NOT NULL` in the replay and nullable in the dump, all changed by `->change()`: the database ran those migrations under Laravel 10, which kept `nullable`, while the project now runs Laravel 12, which doesn't (see Limits). BookStack runs only on MySQL and Laravel.io's migrations are squashed into its dump, so they and Pixelfed were read for errors only. A workspace without a Laravel project gets no Eloquent app, and the existing tests, golden snapshots included, pass unchanged.
