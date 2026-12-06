# GORM models (preview)

`scan`, `list`, `describe`, `hover` and `er` read GORM models as well as Django, SQLAlchemy, Prisma, Drizzle, Rails, EF Core, TypeORM and Sequelize ones, and so do the MCP tools `list_apps`, `list_models`, `describe_model`, `find_relations` and `er_diagram`. GORM has no schema file, since `db.AutoMigrate` builds the tables from Go structs, so the structs are read: their fields, tags, embedded structs and relation fields, with the names GORM v1.31 gives tables and columns. They are read as text, with no Go toolchain and no database.

```bash
uvx orm-lens scan -f table      # every model and join table
uvx orm-lens er -f dbml         # ER diagram: mermaid, dbml, d2, plantuml or dot
uvx orm-lens describe User      # one model: columns, keys and what each does on delete
```

The other commands don't read GORM yet, and neither does the VS Code extension. The Django analyses never see a GORM model, and a Python relation never points at one.

## What is read

The `.go` files of every Go module whose `go.mod` names `gorm.io/gorm` in a `require` (a `replace` alone doesn't count). `vendor`, `testdata`, `node_modules`, `third_party`, hidden directories and ones starting with `_`, `*_test.go`, files over 2 MB, anything that isn't a regular file and links that lead outside the workspace (a `go.mod` included) are skipped. A directory with a `go.mod` of its own is another module, read only when it requires GORM too. Types are followed through the module's imports, so `model.User` in `main.go` is the `User` of the `model` package.

The MCP server accepts a workspace when any supported project is found in it. When nothing else (Django, SQLAlchemy, Prisma and the other readers) qualifies it, it looks for such a `go.mod` at most four directories down; if yours is deeper and nothing else is in the workspace, point `workspace_root` at a directory closer to it. Once the workspace is accepted, GORM modules are read at any depth, and the CLI has no limit at all.

**Tables** are the structs passed to `AutoMigrate` as a literal (`&model.User{}`, `new(User)`, `User{}`; a variable, as in `db.AutoMigrate(&u)`, is not followed), and the ones with a `TableName()` method, plus the exported ones with `gorm.Model` or a `gorm:"..."` tag and a primary key (an unexported struct with only tags to go by is not taken), plus every struct a relation field points at. A struct that is only ever embedded in others (a `Base` with `ID` and timestamps) is part of them, not a table, unless it has a `TableName()` method of its own. A struct is listed under its name, with its package directory in front when two share one. The table is what `TableName()` returns when it returns a literal (a comment after it is fine), else the name in snake_case and plural, as GORM's naming strategy has it: `HTTPServer` → `http_servers`, `Category` → `categories`, `Person` → `people`, with the quirks of the `inflection` version GORM uses (`Index` → `indices`, `Human` → `humen`, a name ending in a digit unchanged).

**Columns** are the exported fields, named by `column:` (in a backquoted tag or a `"..."` one) or the field name in snake_case (`UserID` → `user_id`, `APIKey` → `api_key`). `gorm:"-"` and `-:all` leave a field out, and so does `-:migration`, which GORM doesn't create. The fields of an embedded struct (`gorm.Model`, a struct of the project, or a named field with `embedded`) take its place, with `embeddedPrefix` in front of their names (`gorm.Model` too), and show where they were declared. When a field of the struct and an embedded one have one column name, the column is the field fewest embedded structs down (`ID string` declared next to `gorm.Model`), in the place of the first, as GORM keeps it. The type is GORM's own (`string`, `string(100)` with `size`, `int64`, `uint64`, `float64`, `decimal(10, 2)` with `precision` and `scale`; a `size` that isn't a number is ignored, as GORM ignores it; `bool`, `time`, `bytes`) since the SQL type is the dialect driver's choice, or the one `type:` writes as is (`varchar(180)`, `text`, `jsonb`). `time.Time`, `sql.NullString` and the other `sql.Null*` types, `gorm.DeletedAt`, `datatypes.JSON` / `Date` / `UUID`, `uuid.UUID` and `decimal.Decimal` are columns of the type their methods give; a type of the project with a `Value()` method is shown by its name, or by what its `GormDataType()` returns. `serializer:` makes a field `string`, except a number, a `bool`, `time.Time` and a type with `GormDataType()`, whose type GORM sets after the serializer's.

As in GORM, a column is `NOT NULL` only with `not null`; a pointer, a `sql.Null*` and a plain `string` are all nullable. The primary key is the fields tagged `primaryKey`, else `ID`. `args` also shows `UNIQUE` (from `unique`, or a unique index on that field alone: every `index` and `uniqueIndex` clause counts, a field's second one included, and clauses with one name are one index, composite when several fields give it; an unnamed one is named as GORM names it, `idx_<table>_<field>` with the Go field name in snake_case, not the column (`Email` with `column:email_address` gives `idx_users_email`), or with what `composite:` gives instead of the field, cut to 64 characters with a hash at the end when longer) and `DEFAULT ...`.

**Foreign keys** come from the relation fields, found the way GORM's `guessRelation` finds them:

- A field of a struct type (`Company Company`, `Manager *User`) is tried as has-one first: the key is a field of the other struct named after this one (`Profile.UserID`). Else it is belongs-to: the key is this struct's `<Field>ID` (`CompanyID`). For a field of its own type, belongs-to is tried first.
- A slice (`CreditCards []CreditCard`) is has-many: the key is `CreditCard.UserID`.
- `foreignKey:` and `references:` name the fields, as in GORM, by column name first and then by field name; without `references:`, one key points at the primary key GORM prioritizes (`ID` of a composite one), several at all of them, so `Authority SysAuthority gorm:"foreignKey:AuthorityId;references:AuthorityId"` is a has-one when `SysAuthority` has an `AuthorityId` too, exactly as GORM decides.
- `many2many:user_languages` adds the join table as a model: one column per key of each side (`user_id`, `language_code`, or the names `joinForeignKey` / `joinReferences` give; `friend_id` for `Friends []*User`, `user_id_reference` for a `User []User` on `User`), together its primary key; a side with a composite key is one constraint over its columns. A join table that a model of the project declares itself is that model, and one whose name a model already has is listed as `<table>_join`. A `many2many` field with `-:migration` gets no join table, as GORM doesn't create it.
- `polymorphic:` relations make no constraint in GORM, so they add no key; they are listed under `relationships`, like every relation field.

The key column takes the type of the column it points at, as GORM gives it (`CompanyID int` pointing at a `uint` key is `uint64`). It is shown as a `ForeignKey`, or as a `OneToOneField` for a has-one or a key that is unique on its own. When a belongs-to and the has-one or has-many on the other side name one key, GORM makes one constraint, and the has side's tags count.

**Delete policy** is `constraint:OnDelete:...` (`CASCADE`, `SET NULL`, `RESTRICT`, `SET DEFAULT`), and `NO ACTION` without it, since GORM then writes no `ON DELETE`. `constraint:-` and `-:migration` make no constraint, so the key has no delete policy. So does `DisableForeignKeyConstraintWhenMigrating: true` or `IgnoreRelationshipsWhenMigrating: true` in a `gorm.Config` (the latter also creates no join tables), which most of the projects below set. The keys and relations are still shown, since queries join on them.

`SingularTable: true` and `TablePrefix: "t_"` written in a `schema.NamingStrategy` are applied too; a `TableName()` is not prefixed, as in GORM. Settings count for the program the module is built into: what a module of the workspace requires or imports, itself included, makes one program with it (a plugin linked into the application by a module that requires both), and its settings are those of all its modules. Two applications under one root keep their own settings and their own join tables. A module that two programs with different settings both use (a shared `models`) gets only its own, and its models say so in `meta.gormSettings`, since its tables have one name in one program and another in the other.

## Limits

- Settings that come from configuration at run time (`SingularTable: cfg.Singular`) are not read; a project that sets them that way has other names in the database.
- A struct with a `gorm` tag and a primary key that is never migrated (a request form that carries GORM tags) is taken for a table.
- The columns of a struct embedded from another module (go-admin's `models.ControlBy`) can't be read, so its fields are missing; the struct is listed among the model's bases.
- When both sides of a `many2many` name the same single join column (`joinForeignKey:TenantID;joinReferences:TenantID` on two tables keyed by `TenantID` alone), the join table has that one column and shows the owner's key only, since a column holds one relation here.
- A program is read from `require` and imports, not from what is linked: a module that requires two applications without building them together (a tools module) makes their settings count for both.
- A struct passed to `AutoMigrate` through a variable (`db.AutoMigrate(&u)`) is not seen as migrated; it is listed only when it has another sign of a table, or a relation points at it.
- A `TableName()` that computes the name is not followed, and neither are `db.Table(...)`, scopes or a project's own `Namer`.
- When two relations use one column as their key (`SysBaseMenu.Parameters` and `SysMenu.Parameters` on `sys_base_menu_id`), GORM makes both constraints, and the column shows the one found by GORM's default names first.

## Apps

All the models of a workspace are one app, `gorm` (`gorm_2` if another app already has that name), since they usually refer to each other across packages. The grouping is by workspace, not a sign of one database. `orm-lens scan --format json` marks them with `"orm": "gorm"` and adds `tableName`. Django models serialize exactly as before.

## How it was checked

The models of 1Panel, PhotoPrism, gin-vue-admin, new-api, go-admin and gotify were read and compared with a separate count over the same source: every field of a listed model whose type is another listed model is a relation field, and each must be listed among its model's relationships and have a key on one side, or a join table for `many2many`. All 64 relation fields were found, across 250 tables and 3 join tables with 56 foreign keys, and no column was left without a type. Of the 250 tables, 243 are passed to `AutoMigrate` or have a `TableName()`; the other 7 have GORM tags and a primary key. On the 29 Django and SQLAlchemy projects used for parser changes the output is the same as before.
