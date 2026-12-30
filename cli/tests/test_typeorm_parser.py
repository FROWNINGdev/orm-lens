"""TypeORM entities: columns and their names, base classes and mixins, keys,
join tables, single-table inheritance, and the commands that show them."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from orm_lens.cli import main
from orm_lens.er_formats import build_dbml
from orm_lens.mcp_server import TOOLS
from orm_lens.models import ParsedModel
from orm_lens.parser import scan_workspace
from orm_lens.typeorm_parser import has_typeorm_project, scan_typeorm_models
from orm_lens.workspace import WorkspaceError, clear_cache, harden_path

PACKAGE = '{"name": "api", "dependencies": {"typeorm": "^0.3.20", "reflect-metadata": "^0.2.0"}}'

BASE = """import { Column, CreateDateColumn, PrimaryGeneratedColumn } from 'typeorm';
import type { ColumnOptions } from 'typeorm';

export const jsonType = process.env.DB === 'sqlite' ? 'simple-json' : 'jsonb';

export function JsonColumn(options?: ColumnOptions) {
  return Column({ ...options, type: jsonType });
}

/** Every table has these. */
export abstract class Base {
  @PrimaryGeneratedColumn('uuid')
  id: string;

  @CreateDateColumn({ type: 'timestamptz' })
  createdAt: Date;
}

function withVersion<T extends new (...args: any[]) => {}>(base: T) {
  class Derived extends base {
    @Column({ default: 1 })
    version: number;
  }
  return Derived;
}

export const Versioned = withVersion(Base);
"""

USER = """import { Column, Entity, Index, OneToMany, OneToOne, Unique } from 'typeorm';

import { Base, JsonColumn } from './base';
import type { Post } from './post';
import { Profile } from './profile';

@Entity('users')
export class User extends Base {
  @Column({ length: 254 })
  @Index({ unique: true })
  email: string;

  @Column({ name: 'display_name', nullable: true })
  displayName?: string | null;

  @Column({ type: 'enum', enum: ['admin', 'member'], default: 'member' })
  role: 'admin' | 'member';

  @JsonColumn({ nullable: true })
  settings: Record<string, unknown> | null;

  @Unique('uq_handle', ['handle'])
  @Column()
  handle: string;

  @OneToMany(() => Post, (post) => post.author)
  posts: Post[];

  @OneToOne(() => Profile, (profile) => profile.user)
  profile: Profile;
}
"""

POST = """import { Column, Entity, Index, JoinColumn, JoinTable, ManyToMany, ManyToOne } from 'typeorm';

import { Versioned } from './base';
import { Tag } from './tag';
import { User } from './user';

@Entity({ name: 'posts', schema: 'blog' })
@Index(['slug'], { unique: true, where: '"deletedAt" IS NULL' })
export class Post extends Versioned {
  @Column()
  slug: string;

  @Column('decimal', { precision: 10, scale: 2, default: () => '0' })
  price: string;

  @ManyToOne(() => User, (user) => user.posts, { onDelete: 'CASCADE', nullable: false })
  author: User;

  @Column({ nullable: true })
  editorId: string | null;

  @ManyToOne(() => User, { onDelete: 'SET NULL' })
  @JoinColumn({ name: 'editorId' })
  editor: User | null;

  @ManyToOne('Post')
  @JoinColumn([{ name: 'parent_slug', referencedColumnName: 'slug' }])
  parent?: Post;

  @ManyToMany(() => Tag)
  @JoinTable()
  tags: Tag[];
}
"""

TAG = """import { Column, Entity, PrimaryColumn } from 'typeorm';

@Entity()
export class Tag {
  @PrimaryColumn()
  name: string;

  @Column({ type: 'int', default: 0 })
  uses: number;

  @Column({ type: 'timestamptz', default: () => 'now()' })
  seenAt: Date;

  @Column(() => Audit)
  audit: Audit;
}
"""

PROFILE = """import { Column, Entity, JoinColumn, OneToOne, PrimaryColumn } from 'typeorm';

import { User } from './user';

@Entity()
export class Profile {
  @PrimaryColumn('uuid')
  userId: string;

  @OneToOne(() => User, (user) => user.profile, { onDelete: 'CASCADE' })
  @JoinColumn({ name: 'userId' })
  user: User;

  @Column('text', { nullable: true })
  bio: string;
}
"""

CONTENT = """import { ChildEntity, Column, Entity, TableInheritance } from 'typeorm';

import { Base } from './base';

@Entity()
@TableInheritance({ column: { type: 'varchar', name: 'kind' } })
export class Content extends Base {
  @Column()
  title: string;
}

@ChildEntity()
export class Article extends Content {
  @Column()
  body: string;
}
"""

MIKRO = """import { Entity, PrimaryKey, Property } from '@mikro-orm/core';

@Entity()
export class Invoice {
  @PrimaryKey()
  id!: number;
}
"""

FILES = {
    "apps/api/package.json": PACKAGE,
    "apps/api/src/entities/base.ts": BASE,
    "apps/api/src/entities/user.ts": USER,
    "apps/api/src/entities/post.ts": POST,
    "apps/api/src/entities/tag.ts": TAG,
    "apps/api/src/entities/profile.ts": PROFILE,
    "apps/api/src/entities/content.ts": CONTENT,
    "apps/api/src/entities/invoice.ts": MIKRO,
    "apps/api/src/entities/user.spec.ts": "import { Entity } from 'typeorm';\n@Entity()\nexport class Fake {}\n",
    "apps/web/package.json": '{"name": "web", "dependencies": {"react": "^19.0.0"}}',
    "apps/web/src/model.ts": "import { Entity } from 'typeorm';\n@Entity()\nexport class NotRead {}\n",
}


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _models(root: Path) -> dict[str, ParsedModel]:
    return {m.name: m for _, m in scan_typeorm_models(root)[0]}


def _fields(model: ParsedModel) -> dict[str, Any]:
    return {f.name: f for f in model.fields}


def _row(model: ParsedModel, name: str) -> tuple[Any, ...]:
    f = _fields(model)[name]
    return (f.type, f.args, f.nullable, f.primary_key)


def test_tables_and_columns(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, FILES))
    assert sorted(models) == ["Content", "Post", "Profile", "Tag", "User", "posts_tags_tag"]
    assert {m.app_name for m in models.values()} == {"typeorm"}
    user = models["User"]
    assert user.table_name == "users"
    # Base class first, then the class's own columns.
    assert [f.name for f in user.fields][:3] == ["id", "createdAt", "email"]
    assert _row(user, "id") == ("uuid", "NOT NULL", False, True)
    assert _fields(user)["id"].inherited_from == "Base"
    assert _row(user, "createdAt") == ("timestamptz", "NOT NULL", False, False)
    assert _row(user, "email") == ("varchar(254)", "NOT NULL UNIQUE", False, False)
    # ``name`` renames the column; ``nullable`` is the only way to allow NULL.
    assert _row(user, "display_name") == ("varchar", "", True, False)
    assert _row(user, "role") == ("enum", "NOT NULL DEFAULT 'member'", False, False)
    # A project's own decorator that calls Column(), with its type.
    assert _row(user, "settings") == ("simple-json | jsonb", "", True, False)
    assert _row(user, "handle") == ("varchar", "NOT NULL UNIQUE", False, False)
    assert "posts" not in _fields(user) and "profile" not in _fields(user)
    assert [(r.name, r.target, r.collection) for r in user.relationships] == [
        ("posts", "Post", True), ("profile", "Profile", False),
    ]

    post = models["Post"]
    assert post.table_name == "blog.posts"
    # The mixin adds ``version`` after the base class.
    assert [f.name for f in post.fields][:4] == ["id", "createdAt", "version", "slug"]
    assert _fields(post)["version"].inherited_from == "withVersion"
    # A partial unique index does not make ``slug`` unique.
    assert _row(post, "slug") == ("varchar", "NOT NULL", False, False)
    assert _row(post, "price") == ("decimal(10, 2)", "NOT NULL DEFAULT 0", False, False)
    tag = models["Tag"]
    assert tag.table_name == "tag"
    assert _row(tag, "name") == ("varchar", "NOT NULL", False, True)
    assert _row(tag, "seenAt") == ("timestamptz", "NOT NULL DEFAULT now()", False, False)
    # An embedded class (``@Column(() => Audit)``) is not read yet.
    assert [f.name for f in tag.fields] == ["name", "uses", "seenAt"]

    lines = POST.splitlines()
    assert lines[post.line_number].startswith("export class Post")
    assert lines[_fields(post)["slug"].line_number].strip() == "slug: string;"


def test_foreign_keys(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, FILES))
    post = _fields(models["Post"])
    # No @JoinColumn: the property name and the target's key, ``authorId``.
    author = post["authorId"]
    assert (author.type, author.args, author.nullable) == ("uuid", "NOT NULL", False)
    assert (author.related_model, author.relation_kind, author.on_delete) == ("User", "ForeignKey", "CASCADE")
    assert (author.key_columns, author.references) == (("authorId",), ("id",))
    # @JoinColumn names a column the class declares: the key goes on it, with
    # the type of the key it points at, as TypeORM gives it.
    editor = post["editorId"]
    assert (editor.type, editor.related_model, editor.on_delete) == ("uuid", "User", "SET_NULL")
    assert "editor" not in post
    parent = post["parent_slug"]
    assert (parent.related_model, parent.references, parent.on_delete) == ("Post", ("slug",), "NO_ACTION")

    profile = _fields(models["Profile"])["userId"]
    assert (profile.primary_key, profile.relation_kind, profile.on_delete) == (True, "OneToOneField", "CASCADE")
    # The inverse side of a one-to-one has no column.
    assert "profileId" not in _fields(models["User"])

    join = models["posts_tags_tag"]
    # The join table is in its owner's schema, as TypeORM makes it.
    assert (join.table_name, join.meta) == (
        "blog.posts_tags_tag", {"joinTable": "Post.tags", "schema": "blog", "primaryKey": "postsId, tagName"},
    )
    rows = _fields(join)
    assert (rows["postsId"].type, rows["postsId"].related_model, rows["postsId"].on_delete) == ("uuid", "Post", "CASCADE")
    assert (rows["tagName"].type, rows["tagName"].related_model, rows["tagName"].references) == (
        "varchar", "Tag", ("name",),
    )


def test_single_table_inheritance(tmp_path: Path) -> None:
    content = _models(_write(tmp_path, FILES))["Content"]
    assert [f.name for f in content.fields] == ["id", "createdAt", "title", "kind", "body"]
    assert _row(content, "kind") == ("varchar", "NOT NULL", False, False)
    # A child's column is empty in the other types' rows.
    assert _row(content, "body") == ("varchar", "", True, False)


def test_typeorm_tree_strategy_columns(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, {
        "package.json": PACKAGE,
        "src/tree.ts": """
import { Column, Entity, PrimaryGeneratedColumn, Tree as EntityTree } from 'typeorm';

@Entity()
@EntityTree('materialized-path')
export class Dept {
  @PrimaryGeneratedColumn()
  id: number;
}

@Entity()
@EntityTree('nested-set')
export class Menu {
  @PrimaryGeneratedColumn()
  id: number;
}

@Entity()
@EntityTree('closure-table')
export class Category {
  @PrimaryGeneratedColumn()
  id: number;
}

@Entity()
@EntityTree('materialized-path')
export class ExplicitPath {
  @PrimaryGeneratedColumn()
  id: number;

  @Column({ name: 'mpath', type: 'varchar', length: 64 })
  path: string;
}
""",
    }))
    assert _row(models["Dept"], "mpath") == ("varchar", "DEFAULT ''", True, False)
    assert _row(models["Menu"], "nsleft") == ("integer", "NOT NULL DEFAULT 1", False, False)
    assert _row(models["Menu"], "nsright") == ("integer", "NOT NULL DEFAULT 2", False, False)
    assert set(_fields(models["Category"])) == {"id"}
    explicit = models["ExplicitPath"]
    assert [field.name for field in explicit.fields].count("mpath") == 1
    assert _row(explicit, "mpath") == ("varchar(64)", "NOT NULL", False, False)


def test_tree_preserves_explicit_child_column(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, {
        "package.json": PACKAGE,
        "src/tree.ts": """
import { ChildEntity, Column, Entity, PrimaryGeneratedColumn, TableInheritance, Tree } from 'typeorm';

@Entity()
@TableInheritance({ column: { name: 'kind', type: 'varchar' } })
@Tree('materialized-path')
export class Parent {
  @PrimaryGeneratedColumn()
  id: number;
}

@ChildEntity()
export class Child extends Parent {
  @Column({ name: 'mpath', type: 'varchar', length: 64 })
  path: string;
}
""",
    }))
    assert _row(models["Parent"], "mpath") == ("varchar(64)", "", True, False)


def test_project_decorators_named_tree_remain_discoverable(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, {
        "package.json": PACKAGE,
        "src/entity.ts": """
import { PrimaryGeneratedColumn } from 'typeorm';
import { Tree } from './wrapper';
import { Tree as Label } from './columns';

@Tree('wrapped_table')
export class Wrapped {
  @PrimaryGeneratedColumn()
  id: number;

  @Label()
  label: string;
}
""",
        "src/wrapper.ts": """
import { Entity } from 'typeorm';
export function Tree(name: string) { return Entity(name); }
""",
        "src/columns.ts": """
import { Column } from 'typeorm';
export function Tree() { return Column({ type: 'varchar' }); }
""",
    }))
    assert models["Wrapped"].table_name == "wrapped_table"
    assert _row(models["Wrapped"], "label") == ("varchar", "NOT NULL", False, False)


WRAPPERS = {
    "package.json": PACKAGE,
    "src/flags.ts": """import { Entity, EntityOptions } from 'typeorm';

export function FlaggedEntity(flag: string, name?: string, options?: EntityOptions): ClassDecorator {
  return function (target: Function): void {
    Entity(name, options)(target);
  };
}

export function PrimaryGeneratedId() {
  return (entity: any, propertyName: string) => {
    registry.push({ entity, propertyName });
  };
}
""",
    # No TypeORM decorator here, but its base class has some.
    "src/source.ts": """import { BaseRow } from './base-row';

export abstract class Source extends BaseRow {
  get label(): string {
    return 'source';
  }
}
""",
    "src/base-row.ts": """import { CreateDateColumn } from 'typeorm';
import { PrimaryGeneratedId } from './flags';

export abstract class BaseRow {
  @PrimaryGeneratedId()
  id: number;

  @CreateDateColumn()
  createdAt: Date;
}
""",
    "src/channel.ts": """import { Column, ManyToOne } from 'typeorm';
import { FlaggedEntity } from './flags';
import { Source } from './source';

@FlaggedEntity('channels_v2', 'sales_channel')
export class Channel extends Source {
  @Column()
  name: string;

  @ManyToOne(() => Channel)
  parent: Channel;
}
""",
}


def test_project_wrappers_and_plain_base_classes(tmp_path: Path) -> None:
    channel = _models(_write(tmp_path, WRAPPERS))["Channel"]
    # The wrapper passes its second argument on as the table's name.
    assert channel.table_name == "sales_channel"
    # A project's own ``Primary...`` decorator is the key, through a base class
    # whose file imports nothing from TypeORM.
    assert _row(channel, "id") == ("integer", "NOT NULL", False, True)
    assert [f.name for f in channel.fields] == ["id", "createdAt", "name", "parentId"]
    assert _fields(channel)["parentId"].type == "integer"


def test_only_typeorm_packages_and_imports(tmp_path: Path) -> None:
    _write(tmp_path, FILES)
    models = _models(tmp_path)
    assert "Invoice" not in models and "NotRead" not in models and "Fake" not in models
    assert has_typeorm_project(tmp_path)
    assert not has_typeorm_project(tmp_path / "apps" / "web")
    assert scan_typeorm_models(tmp_path / "apps" / "web") == ([], 0)


def test_django_analyses_do_not_see_typeorm(tmp_path: Path) -> None:
    _write(tmp_path, FILES)
    assert scan_workspace(str(tmp_path)).apps == []
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    assert [a.name for a in index.apps] == ["typeorm"]
    dbml = build_dbml(index)
    # Four keys and the two of the join table.
    assert dbml.count("Ref:") == 6
    assert "Ref: typeorm.Post.authorId > typeorm.User.id [delete: cascade]" in dbml
    assert "Ref: typeorm.Profile.userId - typeorm.User.id [delete: cascade]" in dbml


def test_cli_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path, FILES)
    assert main(["scan", "--path", str(tmp_path)]) == 0
    models = {m["name"]: m for m in json.loads(capsys.readouterr().out)["apps"][0]["models"]}
    assert (models["Post"]["orm"], models["Post"]["tableName"]) == ("typeorm", "blog.posts")

    assert main(["describe", "Post", "--path", str(tmp_path)]) == 0
    described = capsys.readouterr().out
    assert '_@Entity({ schema: "blog", name: "posts" }) class Post_' in described
    assert "| `authorId` | ForeignKey | **User** |" in described

    assert main(["hover", "Tag", "--path", str(tmp_path)]) == 0
    assert "_TypeORM_" in capsys.readouterr().out


def test_mcp_accepts_a_typeorm_only_workspace(tmp_path: Path) -> None:
    missing = harden_path(str(tmp_path))
    assert isinstance(missing, WorkspaceError)
    assert "TypeORM" in missing.message

    _write(tmp_path, FILES)
    assert harden_path(str(tmp_path)) == tmp_path.resolve()
    clear_cache()
    out = json.loads(TOOLS["find_relations"]["handler"]({"workspace_root": str(tmp_path), "model": "User"}))
    # A join column TypeORM adds comes after the declared ones, as in its DDL.
    assert [(r["from"], r["field"], r["on_delete"]) for r in out["inbound"]] == [
        ("typeorm.Post", "editorId", "SET_NULL"),
        ("typeorm.Post", "authorId", "CASCADE"),
        ("typeorm.Profile", "userId", "CASCADE"),
    ]


SHAPES = {
    "api/package.json": '{"dependencies": {"typeorm": "^0.3.28"}}',
    "api/member.ts": """import { Column, Entity, PrimaryGeneratedColumn } from "typeorm";

@Entity("us\\u0065rs")
export class Member {
  @PrimaryGeneratedColumn("uuid") id: string;
  clean(s: string) { return s.replace(/\\}/g, "").split(/[}{]/).length / 2; }
  @Column("varchar") status = "open";
  @Column() note: string;
}
""",
    "api/order.ts": """import { Column, Entity, JoinColumn, ManyToMany, ManyToOne, JoinTable, PrimaryColumn } from "typeorm";
import * as billing from "./billing";
import { Member } from "./member";
import { Tag } from "./tag";

@Entity("orders", { name: "legacy_orders", schema: "sales" })
export class Order {
  @PrimaryColumn() tenantId: string;
  @PrimaryColumn() number: number;

  @ManyToOne(() => Member)
  @JoinColumn({ name: "tenantId" })
  tenant: Member;

  @Column({ default: "not UNIQUE here" }) ownerId: string;
  @ManyToOne(() => Member)
  @JoinColumn({ name: "ownerId" })
  owner: Member;

  @ManyToOne(() => Member, { createForeignKeyConstraints: false })
  watcher: Member;

  @ManyToOne(() => billing.Account)
  account: billing.Account;

  @ManyToMany(() => Tag, (tag) => tag.orders, { onDelete: "RESTRICT" })
  @JoinTable({
    name: "order_tags",
    joinColumns: [
      { name: "order_tenant", referencedColumnName: "tenantId" },
      { name: "order_number", referencedColumnName: "number" },
    ],
    inverseJoinColumns: [{ name: "tag_ref", referencedColumnName: "id" }],
  })
  tags: Tag[];
}
""",
    "api/tag.ts": """import { Entity, ManyToMany, PrimaryGeneratedColumn } from "typeorm";
import { Order } from "./order";

@Entity()
export class Tag {
  @PrimaryGeneratedColumn() id: number;
  @ManyToMany(() => Order, (order) => order.tags) orders: Order[];
}
""",
    "api/account.ts": """import { Entity, PrimaryGeneratedColumn } from "typeorm";

@Entity()
export class Account {
  @PrimaryGeneratedColumn() id: number;
}
""",
    "api/billing.ts": """import { Entity, PrimaryGeneratedColumn } from "typeorm";

@Entity({ schema: "billing" })
export class Account {
  @PrimaryGeneratedColumn("uuid") id: string;
}
""",
}


def test_shapes_typeorm_reads_as_typeorm_does(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, SHAPES))
    member = models["Member"]
    # An escape in the name is decoded; a regular expression with a brace in a
    # method doesn't end the class; a property with an initializer and no type
    # is a column of the decorator's type.
    assert member.table_name == "users"
    assert _row(member, "status") == ("varchar", "NOT NULL", False, False)
    assert _row(member, "note") == ("varchar", "NOT NULL", False, False)

    order = models["Order"]
    # The positional name wins over the options' ``name``.
    assert (order.table_name, order.meta["schema"]) == ("sales.orders", "sales")
    rows = _fields(order)
    # One column of a composite primary key is not unique.
    assert (rows["tenantId"].related_model, rows["tenantId"].relation_kind) == ("Member", "ForeignKey")
    # UNIQUE inside a default is not a unique key.
    assert rows["ownerId"].relation_kind == "ForeignKey"
    # No constraint, no delete policy.
    assert (rows["watcherId"].related_model, rows["watcherId"].on_delete) == ("Member", None)
    # ``billing.Account`` is the namespace's class, not the other Account.
    assert rows["accountId"].related_model == "api_billing_Account"
    assert rows["accountId"].type == "uuid"

    join = models["order_tags"]
    # In the owner's schema, with the names joinColumns and inverseJoinColumns
    # give; the owner's key takes onDelete, the other key the inverse
    # relation's, NO ACTION as it has none.
    assert join.table_name == "sales.order_tags"
    keys = _fields(join)
    assert [f.name for f in join.fields] == ["order_tenant", "order_number", "tag_ref"]
    assert (keys["order_tenant"].on_delete, keys["order_tenant"].key_columns) == (
        "RESTRICT", ("order_tenant", "order_number"),
    )
    assert (keys["tag_ref"].related_model, keys["tag_ref"].on_delete) == ("Tag", "NO_ACTION")


def test_shapes_typeorm_display(tmp_path: Path) -> None:
    from orm_lens.formatters import format_model

    files = dict(SHAPES)
    files["api/report.ts"] = """import { ViewEntity, ViewColumn } from "typeorm";

@ViewEntity("order_report")
export class OrderReport {
  @ViewColumn() total: number;
}
"""
    models = _models(_write(tmp_path, files))
    assert '@Entity({ schema: "sales", name: "orders" }) class Order' in format_model(models["Order"])
    assert '@ViewEntity("order_report") class OrderReport' in format_model(models["OrderReport"])


def test_names_and_wrappers_follow_imports(tmp_path: Path) -> None:
    _write(tmp_path, {
        "api/package.json": '{"dependencies": {"typeorm": "^0.3.28"}}',
        # Two classes whose path names would be the same.
        "api/a-b/entry.ts": 'import { Entity, PrimaryColumn } from "typeorm";\n'
                            "@Entity() export class Entry { @PrimaryColumn() id: number; }\n",
        "api/a_b/entry.ts": 'import { Entity, PrimaryColumn } from "typeorm";\n'
                            "@Entity() export class Entry { @PrimaryColumn() id: number; }\n",
        # A class with the junction's name, and two junctions of that name.
        "api/links.ts": """import { Entity, JoinTable, ManyToMany, PrimaryColumn } from "typeorm";
@Entity() export class links { @PrimaryColumn() id: number; }
@Entity() export class Page {
  @PrimaryColumn() id: number;
  @ManyToMany(() => links) @JoinTable({ name: "links" }) items: links[];
}
@Entity() export class Book {
  @PrimaryColumn() id: number;
  @ManyToMany(() => links) @JoinTable({ name: "links" }) items: links[];
}
""",
        # Two functions named JsonColumn: only the one that calls Column() makes columns.
        "api/columns.ts": 'import { Column } from "typeorm";\n'
                          'export function JsonColumn() { return Column({ type: "json" }); }\n',
        "api/meta.ts": "export function JsonColumn() { return (target: object, key: string) => undefined; }\n",
        "api/doc.ts": 'import { Entity, PrimaryColumn } from "typeorm";\nimport { JsonColumn } from "./meta";\n'
                      "@Entity() export class Doc { @PrimaryColumn() id: number; @JsonColumn() extra: object; }\n",
        # An entity that imports only the project's Entity wrapper.
        "api/flags.ts": 'import { Entity } from "typeorm";\n'
                        "export function FlagEntity(flag: string, name: string) { return Entity(name); }\n",
        "api/flagged.ts": 'import { FlagEntity } from "./flags";\n'
                          '@FlagEntity("beta", "flagged_things") export class Flagged {}\n',
        # Order's Base is the imported one, not the other class named Base.
        "api/core.ts": 'import { CreateDateColumn, PrimaryGeneratedColumn } from "typeorm";\n'
                       "export abstract class Core { @PrimaryGeneratedColumn() id: number; "
                       "@CreateDateColumn() createdAt: Date; }\n",
        "api/order-base.ts": 'import { Core } from "./core";\nexport abstract class Base extends Core {}\n',
        "api/legacy.ts": 'import { Column } from "typeorm";\n'
                         "export abstract class Base { @Column() legacy: string; }\n",
        "api/order.ts": 'import { Entity } from "typeorm";\nimport { Base } from "./order-base";\n'
                        "@Entity() export class Order extends Base {}\n",
    })
    models = _models(tmp_path)
    assert {"api_a_b_entry_Entry", "api_a_b_entry_Entry_2"} <= set(models)
    assert sorted(n for n in models if n.startswith("links")) == ["links", "links_join", "links_join_2"]
    assert "extra" not in _fields(models["Doc"])
    assert models["Flagged"].table_name == "flagged_things"
    assert [f.name for f in models["Order"].fields] == ["id", "createdAt"]


def test_a_malformed_string_is_rejected_quickly() -> None:
    import time

    from orm_lens.typeorm_parser import _string

    start = time.perf_counter()
    assert _string('"' + "\\a" * 40) is None
    assert time.perf_counter() - start < 1


def test_deeply_nested_type_arguments_are_read_in_linear_time(tmp_path: Path) -> None:
    # The type arguments after ``extends`` used to come off one level per
    # regex pass. The bound is loose on purpose: the scan takes a fraction of
    # a second.
    depth = 64_000
    base = "Base<" + "A<" * depth + "X" + ">" * depth + ">"
    files = {
        "package.json": PACKAGE,
        "src/base.ts": BASE,
        "src/probe.ts": (
            "import { Column, Entity } from 'typeorm';\n"
            "import { Base } from './base';\n\n"
            f"@Entity()\nexport class Probe extends {base} {{\n  @Column()\n  label: string;\n}}\n"
        ),
    }
    started = time.perf_counter()
    models = _models(_write(tmp_path, files))
    assert time.perf_counter() - started < 10
    # ``id`` and ``createdAt`` come from Base: they are what proves the
    # nested ``extends`` was read, ``label`` is declared on Probe itself.
    assert {"id", "createdAt", "label"} <= set(_fields(models["Probe"]))


@pytest.mark.skipif(not hasattr(__import__("os"), "mkfifo"), reason="needs named pipes")
def test_a_package_json_pipe_is_skipped(tmp_path: Path) -> None:
    import os

    os.mkfifo(tmp_path / "package.json")
    assert not has_typeorm_project(tmp_path)


IMPORTS = {
    "api/package.json": '{"dependencies": {"typeorm": "^0.3.28"}}',
    # Names: a quote, a surrogate pair; ``of`` is a name, so ``of / 2`` divides.
    "api/report.ts": """import { Column, Entity, PrimaryColumn } from "typeorm";
@Entity('daily"report') export class Report {
  @PrimaryColumn() id: number;
  ratio() { const of = 8; return of / 2; } @Column() score: number = 8 / 2;
}
@Entity("orders_\\uD83D\\uDE00") export class Emoji { @PrimaryColumn() id: number; }
""",
    # A wrapper through ``import * as orm``, one re-exported by a barrel, and
    # one imported under a built-in's name.
    "api/columns/json.ts": 'import * as orm from "typeorm";\n'
                           'export function JsonColumn() { return orm.Column({ type: "json" }); }\n',
    "api/columns/index.ts": 'export * from "./json";\n',
    # ``./helpers`` is helpers.ts, which has a JsonColumn of its own.
    "api/helpers.ts": "export function JsonColumn() { return (target: object, key: string) => undefined; }\n",
    "api/helpers/index.ts": 'import { Column } from "typeorm";\n'
                            'export function JsonColumn() { return Column({ type: "json" }); }\n',
    "api/settings.ts": """import { Entity, PrimaryColumn } from "typeorm";
import { JsonColumn } from "./columns";
import { JsonColumn as Column } from "./columns/json.js";
import { JsonColumn as Other } from "./helpers";
@Entity() export class Settings {
  @PrimaryColumn() id: number;
  @JsonColumn() data: object;
  @Column() prefs: string;
  @Other() ignored: object;
}
""",
    # A key on a key: Order.profileId -> Profile.id -> User.id, read Order first.
    "api/a_order.ts": """import { Column, Entity, JoinColumn, ManyToOne, PrimaryColumn } from "typeorm";
import { Profile } from "./z_profile";
@Entity() export class Order {
  @PrimaryColumn() id: number;
  @Column() profileId: string;
  @ManyToOne(() => Profile) @JoinColumn({ name: "profileId" }) profile: Profile;
}
""",
    "api/z_profile.ts": """import { Column, Entity, JoinColumn, OneToOne, PrimaryColumn, PrimaryGeneratedColumn } from "typeorm";
@Entity() export class User { @PrimaryGeneratedColumn("uuid") id: string; }
@Entity() export class Profile {
  @PrimaryColumn("varchar") id: string;
  @OneToOne(() => User) @JoinColumn({ name: "id" }) user: User;
}
""",
    # A self-reference with a composite key, and an inverse in parentheses.
    "api/node.ts": """import { Entity, JoinTable, ManyToMany, PrimaryColumn } from "typeorm";
@Entity() export class Node {
  @PrimaryColumn() tenantId: number;
  @PrimaryColumn() id: number;
  @ManyToMany(() => Node) @JoinTable() children: Node[];
}
@Entity() export class Label {
  @PrimaryColumn() id: number;
  @ManyToMany(() => Card, (card) => (card.labels)) @JoinTable() cards: Card[];
}
@Entity() export class Card {
  @PrimaryColumn() id: number;
  @ManyToMany(() => Label, (label) => label.cards, { onDelete: "RESTRICT" }) labels: Label[];
}
""",
    # Its own package, without TypeORM: not read. One that lists no
    # dependencies lives on the root's and is read (PeerTube's server/).
    "api/server/package.json": '{"name": "server", "type": "module"}',
    "api/server/gadget.ts": 'import { Entity, PrimaryColumn } from "typeorm";\n'
                            "@Entity() export class Gadget { @PrimaryColumn() id: number; }\n",
    "api/web/package.json": '{"dependencies": {"react": "^19.0.0"}}',
    "api/web/widget.ts": 'import { Entity, PrimaryColumn } from "typeorm";\n'
                         "@Entity() export class Widget { @PrimaryColumn() id: number; }\n",
}


def test_imports_and_names_as_typescript_reads_them(tmp_path: Path) -> None:
    from orm_lens.formatters import format_model

    models = _models(_write(tmp_path, IMPORTS))
    assert "Widget" not in models
    assert "Gadget" in models
    report = models["Report"]
    assert [f.name for f in report.fields] == ["id", "score"]
    assert "@Entity(\"daily\\\"report\") class Report" in format_model(report)
    assert models["Emoji"].table_name == "orders_\U0001f600"

    settings = _fields(models["Settings"])
    assert (settings["data"].type, settings["prefs"].type) == ("json", "json")
    assert "ignored" not in settings

    assert _fields(models["Order"])["profileId"].type == "uuid"
    assert _fields(models["Profile"])["id"].type == "uuid"

    children = models["node_children_node"]
    assert [f.name for f in children.fields] == ["nodeTenantId_1", "nodeId_1", "nodeTenantId_2", "nodeId_2"]
    cards = _fields(models["label_cards_card"])
    assert (cards["labelId"].on_delete, cards["cardId"].on_delete) == ("CASCADE", "RESTRICT")


BARRELS = {
    "api/package.json": '{"dependencies": {"typeorm": "^0.3.28"}}',
    "api/columns.ts": 'import { Column } from "typeorm";\n'
                      'export function JsonColumn() { return Column({ type: "json" }); }\n',
    # A commented-out re-export is no export: Audit is the constant below.
    "api/helpers.ts": '// export { JsonColumn as Audit } from "./columns";\n'
                      "/* export * from \"./columns\"; */\n"
                      "export const Audit = makeAudit();\n",
    # Five barrels that re-export each other, and a name none declares.
    **{
        f"api/barrels/b{i}.ts": "".join(f'export * from "./b{j}";\n' for j in range(5) if j != i)
        for i in range(5)
    },
    "api/note.ts": """import { Entity, PrimaryColumn } from "typeorm";
import { Audit } from "./helpers";
import { Stamp } from "./barrels/b0";
@Entity() export class Note {
  @PrimaryColumn() id: number;
  @Audit() audit: object;
  @Stamp() stamp: Date;
}
""",
    # The join column TypeORM makes for Profile.user is registered under the
    # property "user", so referencedColumnName "user" names it.
    "api/user.ts": 'import { Entity, PrimaryColumn } from "typeorm";\n'
                   '@Entity() export class User { @PrimaryColumn("uuid") id: string; }\n',
    "api/profile.ts": """import { Entity, JoinColumn, OneToOne, PrimaryGeneratedColumn } from "typeorm";
import { User } from "./user";
@Entity() export class Profile {
  @PrimaryGeneratedColumn() id: number;
  @OneToOne(() => User) @JoinColumn() user: User;
}
""",
    "api/order.ts": """import { Column, Entity, JoinColumn, ManyToOne, PrimaryGeneratedColumn } from "typeorm";
import { Profile } from "./profile";
@Entity() export class Order {
  @PrimaryGeneratedColumn() id: number;
  @Column() profileUser: string;
  @ManyToOne(() => Profile) @JoinColumn({ name: "profileUser", referencedColumnName: "user" }) profile: Profile;
}
""",
}


def test_re_exports_and_generated_join_columns(tmp_path: Path) -> None:
    import time

    started = time.monotonic()
    models = _models(_write(tmp_path, BARRELS))
    assert time.monotonic() - started < 10
    assert set(_fields(models["Note"])) == {"id"}
    key = _fields(models["Order"])["profileUser"]
    assert (key.type, key.references, key.related_model) == ("uuid", ("userId",), "Profile")
    assert _fields(models["Profile"])["userId"].type == "uuid"


def test_a_long_re_export_chain_is_followed(tmp_path: Path) -> None:
    # Longer than Python's recursion limit, alternating both kinds of re-export.
    n = 1500
    files = {
        "api/package.json": '{"dependencies": {"typeorm": "^0.3.28"}}',
        f"api/chain/b{n}.ts": 'import { Column } from "typeorm";\n'
                              'export function Deep() { return Column({ type: "json" }); }\n',
        "api/deep.ts": 'import { Entity, PrimaryColumn } from "typeorm";\nimport { Deep } from "./chain/b0";\n'
                       "@Entity() export class Deep1 { @PrimaryColumn() id: number; @Deep() data: object; }\n",
    }
    for i in range(n):
        files[f"api/chain/b{i}.ts"] = (
            f'export * from "./b{i + 1}";\n' if i % 2 else f'export {{ Deep }} from "./b{i + 1}";\n'
        )
    models = _models(_write(tmp_path, files))
    assert _fields(models["Deep1"])["data"].type == "json"


def test_tree_parent_adds_self_referential_foreign_key(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, {
        "package.json": '{"dependencies": {"typeorm": "^0.3.28"}}',
        "src/category.entity.ts": """
import { Entity, Tree, Column, PrimaryGeneratedColumn, TreeChildren, TreeParent } from "typeorm";

@Entity()
@Tree("closure-table")
export class Category {
  @PrimaryGeneratedColumn() id: number;
  @Column() name: string;
  @TreeChildren() children: Category[];
  @TreeParent({ onDelete: "CASCADE" }) parent: Category;
}
""",
    }))
    parent_id = _fields(models["Category"])["parentId"]
    assert parent_id.nullable is True
    assert parent_id.type == "integer"
    assert parent_id.related_model == "Category"
    assert parent_id.on_delete == "CASCADE"
