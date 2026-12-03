# Sequelize models (preview)

`scan`, `list`, `describe`, `hover` and `er` read Sequelize models as well as Django, SQLAlchemy, Prisma, Drizzle, Rails, EF Core and TypeORM ones, and so do the MCP tools `list_apps`, `list_models`, `describe_model`, `find_relations` and `er_diagram`. Sequelize has no schema file, so the model code is read: the classes, the `init` and `define` calls, and the associations between them. It is read as text, with no Node and no database.

```bash
uvx orm-lens scan -f table      # every model and join table
uvx orm-lens er -f dbml         # ER diagram: mermaid, dbml, d2, plantuml or dot
uvx orm-lens describe Document  # one model: columns, keys and what each does on delete
```

The other commands don't read Sequelize yet, and neither does the VS Code extension. The Django analyses never see a Sequelize model, and a Python relation never points at one.

## What is read

The `.ts`, `.js`, `.mjs` and `.cjs` files of every package whose `package.json` depends on `sequelize` or `sequelize-typescript`. `node_modules`, `dist`, `build`, test directories, `*.spec.*`, `*.test.*` and `*.d.ts` are skipped, and so are links that lead outside the workspace. A directory whose `package.json` lists dependencies of its own is another package, read only when it depends on Sequelize too; one that lists none (PeerTube's `server/`, which uses the root's) is read with the root.

In a workspace with no Django or SQLAlchemy project, the MCP server looks for such a `package.json` at most four directories down. If yours is deeper, point `workspace_root` at a directory closer to it. The CLI has no such limit.

**Models** are declared two ways, and both are read:

- sequelize-typescript classes with `@Table`, whose properties carry `@Column`, `@PrimaryKey`, `@AllowNull`, `@Default`, `@Unique`, `@ForeignKey`, `@BelongsTo`, `@HasMany`, `@HasOne` and `@BelongsToMany`. Attributes declared on a base class without `@Table` are inherited.
- `Model.init({ ...attributes }, { sequelize, ... })` and `sequelize.define("Name", { ...attributes }, { ... })`, with the associations made by `A.belongsTo(B, ...)`, `A.hasMany(B, ...)`, `A.hasOne(B, ...)` and `A.belongsToMany(B, ...)` anywhere in the package: in an `associate()` method (`this.belongsTo(models.User)`), in an `index.ts` that sets them all up (`m.Comment.belongsTo(m.User)`), or next to the model. A model exported under another name (`export { Address as AddressModel }`) is found by that name too.

A model is listed under its class name, or the name `define` gives it. The table is `tableName`, or the model name (`modelName` when given) in the plural, as Sequelize makes it (`Category` → `Categories`, `Person` → `People`), or the model name as is with `freezeTableName`.

**Columns** are the attributes, named by `field` or, with `underscored`, in snake_case. The type is the `DataTypes` one without its prefix (`STRING(255)`, `UUID`, `ENUM`); a sequelize-typescript `@Column` without a type takes it from the property's TypeScript type, as sequelize-typescript does. A column is nullable unless `allowNull: false` or it is the primary key. `args` shows `NOT NULL`, `UNIQUE` and `DEFAULT ...` (`Sequelize.fn("now")` as `now()`).

What Sequelize adds is added too: an `id` (`INTEGER`) when no attribute is the primary key, `createdAt` and `updatedAt` unless `timestamps: false` (renamed by `createdAt: "created_at"`, left out by `createdAt: false`), and `deletedAt` for a `paranoid` model.

**Foreign keys** come from the associations and from an attribute's own `references`:

- `A.belongsTo(B)` keys on A: the attribute `foreignKey` names (`"userId"` or `{ name: "userId" }`), else, in sequelize-typescript, the one `@ForeignKey(() => B)` property, else `<as or B's model name><key>` (`belongsTo(User)` → `UserId`).
- `A.hasMany(B)` and `A.hasOne(B)` key on B, named the same way from A's model name.
- `A.belongsToMany(B, { through })` keys on the through model, or on a join table of its own when `through` is a name (`through: "order_categories"`), which is listed as a model.
- An attribute with `references: { model, key }` is a key to that model or table, with its own `onDelete`.

When the model doesn't declare the key, it is added with the type of the column it points at. A key on the primary key or a unique column, and a `hasOne`'s, is shown as a `OneToOneField`; the others as `ForeignKey`.

**Delete policy** is the one Sequelize gives the constraint: an attribute's own `onDelete` wins, then the association's. Without one, a nullable key is `SET NULL`; otherwise `belongsTo` gives `NO ACTION` and `hasMany` / `hasOne` give `CASCADE`. As in Sequelize, a key the model declares counts as nullable here only with `allowNull: true`. `belongsToMany` keys delete on cascade. `constraints: false` makes no constraint, so the key has no delete policy.

## Limits

- Options set for the whole connection (`define` in `new Sequelize(...)`) come from configuration at run time and are not read; a project that sets `underscored` or `freezeTableName` there has other names in the database.
- When a `@ForeignKey` and a `@BelongsTo` name different targets for one column, the association's target is used, since that is the constraint Sequelize makes.
- A database built by hand-written migrations may say otherwise than the models.

## Apps

All the models of a workspace are one app, `sequelize`, since they share one database and refer to each other across files. `orm-lens scan --format json` marks them with `"orm": "sequelize"` and adds `tableName`. Django models serialize exactly as before.

## How it was checked

The models of PeerTube and Outline (sequelize-typescript), and of the Open Collective API and OWASP Juice Shop (`init` and associations), were read and compared with a separate count over the same source: every `@Table` class, `init` and `define` model, and every key the source names — a `belongsTo` / `hasMany` / `hasOne` with `foreignKey`, an attribute with `references`, a `@ForeignKey` used by an association — with its target and its `onDelete` when given. All 192 models and 420 named keys were found (426 keys in all, with the ones Sequelize names itself), no column was left without a type, and the DBML diagram has one reference per key. The only differences are three columns where PeerTube and Outline give `@ForeignKey` one target and `@BelongsTo` another. On the 29 Django and SQLAlchemy projects used for parser changes the output is the same as before.
