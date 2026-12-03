"""TypeORM entities: columns and their names, base classes and mixins, keys,
join tables, single-table inheritance, and the commands that show them."""

from __future__ import annotations

import json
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
    # @JoinColumn names a column the class declares: the key goes on it.
    editor = post["editorId"]
    assert (editor.type, editor.related_model, editor.on_delete) == ("varchar", "User", "SET_NULL")
    assert "editor" not in post
    parent = post["parent_slug"]
    assert (parent.related_model, parent.references, parent.on_delete) == ("Post", ("slug",), "NO_ACTION")

    profile = _fields(models["Profile"])["userId"]
    assert (profile.primary_key, profile.relation_kind, profile.on_delete) == (True, "OneToOneField", "CASCADE")
    # The inverse side of a one-to-one has no column.
    assert "profileId" not in _fields(models["User"])

    join = models["posts_tags_tag"]
    assert (join.table_name, join.meta) == (
        "posts_tags_tag", {"joinTable": "Post.tags", "primaryKey": "postsId, tagName"},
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
    assert '_@Entity("blog.posts") class Post_' in described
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
