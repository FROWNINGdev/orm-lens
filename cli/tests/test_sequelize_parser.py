"""Sequelize models: sequelize-typescript classes and ``init`` / ``define``,
the columns Sequelize adds, key names and delete policies, and the commands
that show them."""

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
from orm_lens.sequelize_parser import has_sequelize_project, pluralize, scan_sequelize_models
from orm_lens.workspace import WorkspaceError, clear_cache, harden_path

DECORATED = {
    "api/package.json": '{"dependencies": {"sequelize": "^6.37.0", "sequelize-typescript": "^2.1.6"}}',
    "api/models/base.ts": """import { Column, DataType, Default, PrimaryKey } from "sequelize-typescript";

export default abstract class IdModel {
  @PrimaryKey
  @Default(DataType.UUIDV4)
  @Column(DataType.UUID)
  id: string;
}
""",
    "api/models/User.ts": """import { AllowNull, Column, DataType, HasMany, Table, Unique } from "sequelize-typescript";
import IdModel from "./base";
import Document from "./Document";

@Table({ tableName: "users", modelName: "user" })
class User extends IdModel {
  @Unique
  @Column(DataType.STRING(255))
  email: string;

  @AllowNull(false)
  @Column
  name: string;

  @HasMany(() => Document, "createdById")
  documents: Document[];
}

export default User;
""",
    "api/models/Document.ts": """import {
  AllowNull, BelongsTo, BelongsToMany, Column, DataType, ForeignKey, Table,
} from "sequelize-typescript";
import IdModel from "./base";
import Tag from "./Tag";
import DocumentTag from "./DocumentTag";
import User from "./User";

@Table({ tableName: "documents", paranoid: true })
class Document extends IdModel {
  @Column(DataType.TEXT)
  text: string;

  @BelongsTo(() => User, { foreignKey: "createdById", onDelete: "cascade" })
  createdBy: User;

  @AllowNull(false)
  @ForeignKey(() => User)
  @Column(DataType.UUID)
  createdById: string;

  @BelongsTo(() => User, "updatedById")
  updatedBy: User;

  @ForeignKey(() => User)
  @Column(DataType.UUID)
  updatedById: string;

  @BelongsToMany(() => Tag, { through: () => DocumentTag })
  tags: Tag[];
}

export default Document;
""",
    "api/models/Tag.ts": """import { Column, Table } from "sequelize-typescript";

@Table({ timestamps: false })
export default class Tag {
  @Column
  label: string;
}
""",
    "api/models/DocumentTag.ts": """import { Column, ForeignKey, Table } from "sequelize-typescript";
import Document from "./Document";
import Tag from "./Tag";

@Table({ tableName: "document_tags", timestamps: false })
export default class DocumentTag {
  @ForeignKey(() => Document)
  @Column
  documentId: string;

  @ForeignKey(() => Tag)
  @Column
  tagId: number;
}
""",
}

INIT = {
    "shop/package.json": '{"dependencies": {"sequelize": "^6.37.0"}}',
    "shop/models/user.js": """const { DataTypes, Model } = require("sequelize");

class Person extends Model {
  static associate(models) {
    this.hasMany(models.Order, { foreignKey: { name: "buyerId", allowNull: false } });
  }
}

module.exports = (sequelize) => {
  Person.init(
    {
      email: { type: DataTypes.STRING, allowNull: false, unique: true },
      createdOn: { type: DataTypes.DATE, defaultValue: DataTypes.NOW },
    },
    { sequelize, timestamps: false },
  );
  return Person;
};
""",
    "shop/models/order.ts": """import { DataTypes, Model, Sequelize } from "sequelize";

export class Order extends Model {}
export class Category extends Model {}

export function init(sequelize: Sequelize) {
  Order.init(
    {
      id: { type: DataTypes.BIGINT, primaryKey: true, autoIncrement: true },
      buyerId: { type: DataTypes.INTEGER, allowNull: false },
      CategoryId: {
        type: DataTypes.INTEGER,
        references: { model: "Categories", key: "id" },
        onDelete: "RESTRICT",
      },
      total_cents: DataTypes.INTEGER,
    },
    { sequelize, tableName: "orders", underscored: true },
  );
  Category.init({ name: DataTypes.STRING(64) }, { sequelize });
  const Coupon = sequelize.define("Coupon", { code: DataTypes.STRING }, { freezeTableName: true });
  Order.belongsTo(Coupon);
  Order.belongsToMany(Category, { through: "order_categories" });
}
""",
}


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _models(root: Path) -> dict[str, ParsedModel]:
    return {m.name: m for _, m in scan_sequelize_models(root)[0]}


def _fields(model: ParsedModel) -> dict[str, Any]:
    return {f.name: f for f in model.fields}


def _row(model: ParsedModel, name: str) -> tuple[Any, ...]:
    f = _fields(model)[name]
    return (f.type, f.args, f.nullable, f.primary_key)


@pytest.mark.parametrize(
    ("single", "plural"),
    [("User", "Users"), ("Category", "Categories"), ("Person", "People"), ("Address", "Addresses"),
     ("Status", "Statuses"), ("Box", "Boxes"), ("Wolf", "Wolves"), ("Equipment", "Equipment"),
     ("Analysis", "Analyses"), ("SalesPerson", "SalesPeople")],
)
def test_pluralize(single: str, plural: str) -> None:
    assert pluralize(single) == plural


def test_decorated_models(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, DECORATED))
    assert sorted(models) == ["Document", "DocumentTag", "Tag", "User"]
    user = models["User"]
    assert (user.table_name, user.app_name) == ("users", "sequelize")
    # The base class's key, the class's own columns, then the timestamps Sequelize adds.
    assert [f.name for f in user.fields] == ["id", "email", "name", "createdAt", "updatedAt"]
    assert _row(user, "id") == ("UUID", "NOT NULL DEFAULT UUIDV4", False, True)
    assert _fields(user)["id"].inherited_from == "IdModel"
    assert _row(user, "email") == ("STRING(255)", "UNIQUE", True, False)
    assert _row(user, "name") == ("STRING", "NOT NULL", False, False)
    assert _row(user, "createdAt") == ("DATE", "NOT NULL", False, False)

    document = models["Document"]
    # ``paranoid`` adds deletedAt; Tag has no timestamps and gets an ``id``.
    assert [f.name for f in document.fields][-3:] == ["createdAt", "updatedAt", "deletedAt"]
    assert _row(document, "deletedAt") == ("DATE", "", True, False)
    assert [f.name for f in models["Tag"].fields] == ["id", "label"]
    assert models["Tag"].table_name == "Tags"
    assert [(r.name, r.target, r.collection) for r in document.relationships] == [
        ("createdBy", "User", False), ("updatedBy", "User", False), ("tags", "Tag", True),
    ]


def test_decorated_keys(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, DECORATED))
    document = _fields(models["Document"])
    created = document["createdById"]
    assert (created.related_model, created.on_delete, created.references) == ("User", "CASCADE", ("id",))
    # A declared key without ``allowNull: true`` gets NO ACTION from belongsTo.
    assert (document["updatedById"].related_model, document["updatedById"].on_delete) == ("User", "NO_ACTION")
    # The through model's @ForeignKey columns are the many-to-many keys.
    join = _fields(models["DocumentTag"])
    assert (join["documentId"].related_model, join["documentId"].on_delete) == ("Document", "CASCADE")
    assert (join["tagId"].related_model, join["tagId"].references) == ("Tag", ("id",))


def test_init_and_define(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, INIT))
    assert sorted(models) == ["Category", "Coupon", "Order", "Person", "order_categories"]
    person = models["Person"]
    assert person.table_name == "People"
    assert [f.name for f in person.fields] == ["id", "email", "createdOn"]
    assert _row(person, "email") == ("STRING", "NOT NULL UNIQUE", False, False)
    assert _row(person, "createdOn") == ("DATE", "DEFAULT NOW", True, False)
    order = models["Order"]
    # ``underscored`` names the columns Sequelize adds and the undeclared ones.
    assert order.table_name == "orders"
    assert [f.name for f in order.fields] == [
        "id", "buyer_id", "category_id", "total_cents", "created_at", "updated_at", "coupon_id",
    ]
    assert models["Category"].table_name == "Categories"
    assert _row(models["Category"], "name") == ("STRING(64)", "", True, False)
    # ``freezeTableName`` keeps the model name.
    assert models["Coupon"].table_name == "Coupon"


def test_init_keys(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, INIT))
    order = _fields(models["Order"])
    # ``this.hasMany`` in ``static associate``: the key is on Order, declared
    # NOT NULL, so CASCADE.
    buyer = order["buyer_id"]
    assert (buyer.related_model, buyer.on_delete, buyer.nullable) == ("Person", "CASCADE", False)
    # The attribute's own references win, with its onDelete.
    category = order["category_id"]
    assert (category.related_model, category.on_delete) == ("Category", "RESTRICT")
    # belongsTo adds ``CouponId`` (here ``coupon_id``), nullable, so SET NULL.
    coupon = order["coupon_id"]
    assert (coupon.type, coupon.related_model, coupon.on_delete, coupon.nullable) == (
        "INTEGER", "Coupon", "SET_NULL", True,
    )
    join = models["order_categories"]
    # Order is underscored, and the through model it defines is too (``mixin.js``).
    assert join.meta == {"through": "Order.Category", "primaryKey": "order_id, category_id"}
    rows = _fields(join)
    assert (rows["order_id"].type, rows["order_id"].related_model, rows["order_id"].on_delete) == (
        "BIGINT", "Order", "CASCADE",
    )


def test_only_sequelize_packages(tmp_path: Path) -> None:
    _write(tmp_path, {**INIT, "web/package.json": '{"dependencies": {"react": "^19.0.0"}}',
                      "web/model.js": 'Thing.init({ a: DataTypes.STRING }, { sequelize });\n'})
    assert "Thing" not in _models(tmp_path)
    assert has_sequelize_project(tmp_path)
    assert not has_sequelize_project(tmp_path / "web")


def test_scan_workspace_and_diagram(tmp_path: Path) -> None:
    _write(tmp_path, DECORATED)
    assert scan_workspace(str(tmp_path)).apps == []
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    assert [a.name for a in index.apps] == ["sequelize"]
    dbml = build_dbml(index)
    # Two keys on Document and two on DocumentTag.
    assert dbml.count("Ref:") == 4
    assert "Ref: sequelize.Document.createdById > sequelize.User.id [delete: cascade]" in dbml


def test_cli_and_mcp(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = harden_path(str(tmp_path))
    assert isinstance(missing, WorkspaceError)
    assert "Sequelize" in missing.message
    _write(tmp_path, DECORATED)
    assert main(["describe", "Document", "--path", str(tmp_path)]) == 0
    described = capsys.readouterr().out
    assert '_Document (table "documents")_' in described
    assert "| `createdById` | ForeignKey | **User** |" in described

    assert harden_path(str(tmp_path)) == tmp_path.resolve()
    clear_cache()
    out = json.loads(TOOLS["find_relations"]["handler"]({"workspace_root": str(tmp_path), "model": "User"}))
    assert [(r["from"], r["field"], r["on_delete"]) for r in out["inbound"]] == [
        ("sequelize.Document", "createdById", "CASCADE"),
        ("sequelize.Document", "updatedById", "NO_ACTION"),
    ]


REVIEW = {
    "api/package.json": '{"dependencies": {"sequelize": "^6.37.7", "sequelize-typescript": "^2.1.6"}}',
    "api/models.js": """const { DataTypes, Model } = require("sequelize");
class AuditLog extends Model {}
AuditLog.init({
  externalId: { type: DataTypes.STRING, field: "externalId" },
}, { sequelize, underscored: true, createdAt: "createdOn" });
class Event extends Model {}
Event.init({ createdOn: { type: DataTypes.DATE, field: "recorded_at" } }, { sequelize, createdAt: "createdOn" });
class Account extends Model {}
Account.init({ code: { type: DataTypes.STRING(12), unique: true, field: "account_code" } }, { sequelize });
class Invoice extends Model {}
Invoice.init({
  AccountId: { type: DataTypes.INTEGER, field: "account_fk", defaultValue: "not UNIQUE here" },
}, { sequelize });
Invoice.belongsTo(Account, { foreignKey: { field: "account_fk", allowNull: false } });
class Payment extends Model {}
Payment.init({ total: DataTypes.INTEGER }, { sequelize });
Payment.belongsTo(Account, { foreignKey: "accountCode", targetKey: "code" });
class Receipt extends Model {}
Receipt.init({ AccountId: { type: DataTypes.INTEGER, defaultValue: "not UNIQUE here" } }, { sequelize });
Receipt.belongsTo(Account);
class User extends Model {}
User.init({ name: DataTypes.STRING }, { sequelize });
class Role extends Model {}
Role.init({ name: DataTypes.STRING }, { sequelize });
class Membership extends Model {}
Membership.init({ level: DataTypes.STRING }, { sequelize });
User.belongsToMany(Role, { through: Membership });
User.belongsToMany(Role, { through: "user_roles", as: "grants" });
Role.belongsToMany(User, { through: "user_roles", as: "holders" });
User.belongsToMany(Account, { through: "user_accounts", constraints: false, timestamps: false });
featureRegistry.define("Checkout", { enabled: true });
""",
    # A base that is underscored and a child that is not.
    "api/a_base.ts": """import { Column, Model, Table } from "sequelize-typescript";
@Table({ underscored: true }) export class Tenanted extends Model { @Column tenantCode: string; }
""",
    "api/child.ts": """import { Table } from "sequelize-typescript";
import { Tenanted } from "./a_base";
@Table({ underscored: false }) export class Shop extends Tenanted {}
""",
    "api/posts.ts": """import { BelongsToMany, Column, Model, Table } from "sequelize-typescript";
@Table export class Post extends Model {
  @BelongsToMany(() => Tag, () => PostTag, "postRef", "tagRef") tags: Tag[];
}
@Table export class Tag extends Model {}
@Table export class PostTag extends Model { @Column postRef: number; @Column tagRef: number; }
""",
    # Two paths that give one name.
    "api/a-b/User.ts": 'import { Model, Table } from "sequelize-typescript";\n@Table export class Thing extends Model {}\n',
    "api/a_b/User.ts": 'import { Model, Table } from "sequelize-typescript";\n@Table export class Thing extends Model {}\n',
    # billing.User is billing's, though admin's sorts first.
    "api/admin/user.ts": """import { DataTypes, Model } from "sequelize";
export class Member extends Model {}
Member.init({ name: DataTypes.STRING }, { sequelize, tableName: "admin_members" });
""",
    "api/billing/user.ts": """import { DataTypes, Model } from "sequelize";
export class Member extends Model {}
Member.init({ name: DataTypes.STRING }, { sequelize, tableName: "billing_members" });
""",
    "api/charge.ts": """import { DataTypes, Model } from "sequelize";
import * as billing from "./billing/user";
export class Charge extends Model {}
Charge.init({ amount: DataTypes.INTEGER }, { sequelize });
Charge.belongsTo(billing.Member);
""",
}


def test_names_keys_and_join_tables_as_sequelize_makes_them(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, REVIEW))
    assert "Checkout" not in models

    audit = models["AuditLog"]
    assert audit.table_name == "audit_logs"
    assert {"externalId", "created_on", "updated_at"} <= set(_fields(audit))
    assert [f.name for f in models["Event"].fields] == ["id", "recorded_at", "updatedAt"]

    invoice = _fields(models["Invoice"])
    assert [f.name for f in models["Invoice"].fields] == ["id", "account_fk", "createdAt", "updatedAt"]
    assert (invoice["account_fk"].related_model, invoice["account_fk"].relation_kind) == ("Account", "ForeignKey")
    # The declared key takes foreignKey's allowNull; its delete policy is the declaration's.
    assert (invoice["account_fk"].nullable, invoice["account_fk"].on_delete) == (False, "NO_ACTION")
    assert _fields(models["Receipt"])["AccountId"].relation_kind == "ForeignKey"
    key = _fields(models["Payment"])["accountCode"]
    assert (key.type, key.references) == ("STRING(12)", ("account_code",))

    membership = models["Membership"]
    assert [f.name for f in membership.fields if f.primary_key] == ["UserId", "RoleId"]
    assert "id" not in _fields(membership)
    assert membership.meta["primaryKey"] == "UserId, RoleId"

    scanned = [m.name for _, m in scan_sequelize_models(tmp_path)[0]]
    assert [n for n in scanned if n.startswith("user_roles")] == ["user_roles"]
    roles = models["user_roles"]
    assert [f.name for f in roles.fields] == ["UserId", "RoleId", "createdAt", "updatedAt"]
    accounts = _fields(models["user_accounts"])
    assert set(accounts) == {"UserId", "AccountId"}
    assert accounts["UserId"].on_delete is None

    assert "tenant_code" in _fields(models["Tenanted"])
    assert "tenantCode" in _fields(models["Shop"])

    tags = _fields(models["PostTag"])
    assert (tags["postRef"].related_model, tags["tagRef"].related_model) == ("Post", "Tag")
    assert "TagId" not in tags

    assert {"api_a_b_User_Thing", "api_a_b_User_Thing_2"} <= set(models)
    charge = _fields(models["Charge"])["MemberId"]
    assert models[charge.related_model].table_name == "billing_members"


STAMPS = {
    "api/package.json": '{"dependencies": {"sequelize-typescript": "^2.1.6"}}',
    # The type arguments nest three deep, as in Outline.
    "api/base.ts": """import { Column, CreatedAt, DataType, DeletedAt, Model, PrimaryKey, UpdatedAt } from "sequelize-typescript";
export class IdModel<A extends {} = any, B extends {} = A> extends Model<A, B> {
  @PrimaryKey @Column(DataType.UUID) id: string;
  @CreatedAt createdAt: Date;
  @UpdatedAt updatedAt: Date;
}
export class ParanoidModel<A extends {} = any, B extends {} = A> extends IdModel<A, B> {
  @DeletedAt deletedAt: Date | null;
}
""",
    "api/event.ts": """import { Column, Table } from "sequelize-typescript";
import { IdModel } from "./base";
@Table({ tableName: "events", updatedAt: false })
export class Event extends IdModel<
  InferAttributes<Event>,
  Partial<InferCreationAttributes<Event>>
> { @Column name: string; }
""",
    "api/doc.ts": """import { Column, Table } from "sequelize-typescript";
import { ParanoidModel } from "./base";
@Table({ tableName: "docs" })
export class Doc extends ParanoidModel<Partial<InferAttributes<Doc>>> { @Column title: string; }
""",
}


def test_deep_generic_bases_and_inherited_timestamps(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, STAMPS))
    event = models["Event"]
    assert [f.name for f in event.fields] == ["id", "name", "createdAt"]
    assert _row(event, "id") == ("UUID", "NOT NULL", False, True)
    assert _row(event, "createdAt") == ("DATE", "NOT NULL", False, False)
    doc = models["Doc"]
    assert [f.name for f in doc.fields] == ["id", "title", "createdAt", "updatedAt", "deletedAt"]
    assert _row(doc, "deletedAt") == ("DATE", "", True, False)


PAIRS = {
    "api/package.json": '{"dependencies": {"sequelize": "^6.37.7", "sequelize-typescript": "^2.1.6"}}',
    "api/models.js": """const { DataTypes, Model } = require("sequelize");
class User extends Model {}
User.init({ name: DataTypes.STRING }, { sequelize });
class Role extends Model {}
Role.init({ name: DataTypes.STRING }, { sequelize });
User.belongsToMany(Role, { through: "grants", foreignKey: "userRef" });
Role.belongsToMany(User, { through: "grants", foreignKey: "roleRef" });
class Shopper extends Model {}
Shopper.init({ name: DataTypes.STRING }, { sequelize, underscored: true });
Shopper.belongsToMany(Role, { through: "shopper_roles" });
User.belongsToMany(Shopper, { through: "user_shoppers", constraints: false });
Shopper.belongsToMany(User, { through: "user_shoppers" });
User.belongsToMany(Role, { through: "memberships" });
class Tenant extends Model {}
Tenant.init({ name: DataTypes.STRING }, { sequelize });
class Seat extends Model {}
Seat.init({ UserId: { type: DataTypes.UUID, unique: true }, level: DataTypes.STRING }, { sequelize });
User.belongsToMany(Tenant, { through: Seat });
Seat.belongsTo(User, { foreignKey: "id" });
class Audit extends Model {}
Audit.init({ note: DataTypes.STRING }, { sequelize });
Audit.belongsTo(Seat, { foreignKey: "seatRef" });
class Invoice extends Model {}
Invoice.init({ total: DataTypes.INTEGER }, { sequelize });
Invoice.belongsTo(User, { foreignKey: { "name": "payerRef" } });
""",
    # A second package with its own connection and a join table of the same name.
    "web/package.json": '{"dependencies": {"sequelize": "^6.37.7"}}',
    "web/models.js": """const { DataTypes, Model } = require("sequelize");
class Team extends Model {}
Team.init({ name: DataTypes.STRING }, { sequelize });
class Player extends Model {}
Player.init({ name: DataTypes.STRING }, { sequelize });
Team.belongsToMany(Player, { through: "memberships" });
""",
    # billing.Member through a barrel that only re-exports.
    "api/admin/member.ts": """import { DataTypes, Model } from "sequelize";
export class Member extends Model {}
Member.init({ name: DataTypes.STRING }, { sequelize, tableName: "admin_members" });
""",
    "api/billing/customer.ts": """import { DataTypes, Model } from "sequelize";
export class Member extends Model {}
Member.init({ name: DataTypes.STRING }, { sequelize, tableName: "billing_members" });
""",
    "api/billing/index.ts": 'export { Member } from "./customer";\n',
    "api/charge.ts": """import { DataTypes, Model } from "sequelize";
import * as billing from "./billing";
export class Charge extends Model {}
Charge.init({ amount: DataTypes.INTEGER }, { sequelize });
Charge.belongsTo(billing.Member);
""",
    # A base with a function type argument, and a timestamp renamed in the child.
    "api/base.ts": """import { Column, DataType, Model, UpdatedAt } from "sequelize-typescript";
export class Stamped<T = () => string> extends Model {
  @Column code: string;
  @UpdatedAt @Column(DataType.DATE) updatedOn: Date;
}
""",
    "api/thing.ts": """import { Table } from "sequelize-typescript";
import { Stamped } from "./base";
@Table({ tableName: "things", updatedAt: "modifiedAt" })
export class Thing extends Stamped<() => string> {}
""",
}


def test_pairs_packages_and_ordering(tmp_path: Path) -> None:
    scanned = [m for _, m in scan_sequelize_models(_write(tmp_path, PAIRS))[0]]
    models = {m.name: m for m in scanned}
    # The pair's foreignKeys are each other's otherKey.
    assert [f.name for f in models["grants"].fields if f.is_relation] == ["userRef", "roleRef"]
    # The source's underscored names the implicit through model's columns.
    assert [f.name for f in models["shopper_roles"].fields] == ["shopper_id", "role_id", "created_at", "updated_at"]
    # A constrained side gives a reused key its default policy.
    assert {f.name: f.on_delete for f in models["user_shoppers"].fields if f.is_relation} == {
        "UserId": "CASCADE", "ShopperId": "CASCADE",
    }
    # One join table per package.
    assert sorted(m.name for m in scanned if m.table_name == "memberships") == ["memberships", "memberships_join"]
    # The through model loses its generated id before other keys are added.
    seat = _fields(models["Seat"])
    assert (seat["id"].primary_key, seat["id"].related_model) == (False, "User")
    audit = _fields(models["Audit"])["seatRef"]
    assert (audit.type, audit.references) == ("UUID", ("UserId",))
    assert "payerRef" in _fields(models["Invoice"])
    charge = _fields(models["Charge"])["MemberId"]
    assert models[charge.related_model].table_name == "billing_members"
    thing = _fields(models["Thing"])
    assert {"code", "updatedOn", "modifiedAt"} <= set(thing)


SELF = {
    "a/package.json": '{"dependencies": {"sequelize": "^6.37.7"}}',
    "a/models.js": """const { DataTypes, Model } = require("sequelize");
class Role extends Model {}
Role.init({ name: DataTypes.STRING }, { sequelize, tableName: "a_roles" });
""",
    "b/package.json": '{"dependencies": {"sequelize": "^6.37.7"}}',
    "b/models.js": """const { DataTypes, Model } = require("sequelize");
class Role extends Model {}
Role.init({ name: DataTypes.STRING }, { sequelize, tableName: "b_roles" });
""",
    "b/user.js": """const { DataTypes, Model } = require("sequelize");
class User extends Model {
  static associate(models) {
    this.belongsTo(models.Role);
  }
}
User.init({ name: DataTypes.STRING }, { sequelize });
User.belongsToMany(User, { as: "Friends", through: "friendships" });
User.belongsToMany(Role, { through: { model: "user_roles", paranoid: true } });
// Two self associations through one model pair up, as Open Collective's
// Collective.belongsToMany(Collective, { through: Member }) twice do.
class Link extends Model {}
Link.init({ kind: DataTypes.STRING }, { sequelize });
User.belongsToMany(User, { as: "followers", through: Link });
User.belongsToMany(User, { as: "following", through: Link });
""",
}


def test_self_pairs_paranoid_joins_and_own_package(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, SELF))
    assert [f.name for f in models["friendships"].fields if f.is_relation] == ["UserId", "FriendId"]
    assert "deletedAt" in _fields(models["user_roles"])
    assert [f.name for f in models["Link"].fields if f.is_relation] == ["UserId"]
    role = _fields(models["User"])["RoleId"]
    assert models[role.related_model].table_name == "b_roles"


ROUND4 = {
    "api/package.json": '{"dependencies": {"sequelize": "^6.37.7", "sequelize-typescript": "^2.1.6"}}',
    "api/models.js": """const { DataTypes, Model } = require("sequelize");
class User extends Model {}
User.init({ code: { type: DataTypes.UUID, unique: true } }, { sequelize });
class Profile extends Model {}
Profile.init({ bio: DataTypes.STRING }, { sequelize });
User.hasOne(Profile, { as: "billingProfile" });
User.belongsToMany(User, { as: "Followers", through: "links" });
User.belongsToMany(User, { as: "Following", through: "links" });
User.belongsToMany(User, { as: "Statuses", through: "status_links" });
User.belongsToMany(User, { as: { singular: "Pal", plural: "Friends" }, through: "friend_links" });
class Role extends Model {}
Role.init({ name: DataTypes.STRING }, { sequelize });
Role.belongsToMany(User, { through: "grants", foreignKey: "roleId", otherKey: "userCode" });
User.belongsToMany(Role, { through: "grants", foreignKey: "userCode", sourceKey: "code" });
class Seat extends Model {}
Seat.init({
  seatNo: { type: DataTypes.INTEGER, primaryKey: true },
  userId: { type: DataTypes.INTEGER, allowNull: true },
}, { sequelize });
User.belongsToMany(Role, { through: Seat, foreignKey: { name: "userId", allowNull: false } });
""",
    # The base reads the target under an alias the child doesn't import.
    "api/account.ts": """import { Column, Model, Table } from "sequelize-typescript";
@Table export class Account extends Model { @Column name: string; }
""",
    "api/owned.ts": """import { Column, ForeignKey, Model } from "sequelize-typescript";
import { Account as Owner } from "./account";
export class Owned extends Model { @ForeignKey(() => Owner) @Column ownerId: number; }
""",
    "api/doc.ts": """import { BelongsTo, Table } from "sequelize-typescript";
import { Account } from "./account";
import { Owned } from "./owned";
@Table export class Doc extends Owned { @BelongsTo(() => Account) account: Account; }
""",
    # The base's key points at Account; an association with a subclass uses it too.
    "api/business.ts": """import { BelongsTo, Table } from "sequelize-typescript";
import { Account } from "./account";
import { Owned } from "./owned";
@Table export class BusinessAccount extends Account {}
@Table export class Ledger extends Owned { @BelongsTo(() => BusinessAccount) business: BusinessAccount; }
""",
}


def test_aliases_pairs_and_inherited_keys(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, ROUND4))
    assert "billingProfileId" in _fields(models["Profile"])
    assert [f.name for f in models["links"].fields if f.is_relation] == ["UserId"]
    assert [f.name for f in models["status_links"].fields if f.is_relation] == ["UserId", "StatusId"]
    assert [f.name for f in models["friend_links"].fields if f.is_relation] == ["UserId", "FriendId"]
    code = _fields(models["grants"])["userCode"]
    assert (code.type, code.references) == ("UUID", ("code",))
    assert _fields(models["Seat"])["userId"].nullable is False
    doc = _fields(models["Doc"])
    assert doc["ownerId"].related_model == "Account"
    assert "accountId" not in doc
    ledger = _fields(models["Ledger"])
    assert ledger["ownerId"].related_model == "BusinessAccount"
    assert "businessId" not in ledger


ROUND6 = {
    "api/package.json": '{"dependencies": {"sequelize": "^6.37.7", "sequelize-typescript": "^2.1.6"}}',
    "api/account.ts": """import { Column, Model, Table } from "sequelize-typescript";
@Table export class Account extends Model { @Column name: string; }
@Table export class BusinessAccount extends Account {}
""",
    # Two keys match a BusinessAccount association; the first one declared is used.
    "api/ledger.ts": """import { BelongsTo, Column, ForeignKey, Model, Table } from "sequelize-typescript";
import { Account, BusinessAccount } from "./account";
@Table export class Ledger extends Model {
  @ForeignKey(() => BusinessAccount) @Column businessRef: number;
  @ForeignKey(() => Account) @Column accountRef: number;
  @BelongsTo(() => BusinessAccount) business: BusinessAccount;
}
""",
    # A base's @ForeignKey comes before its subclass's own.
    "api/vault.ts": """import { BelongsTo, Column, ForeignKey, Model, Table } from "sequelize-typescript";
import { Account } from "./account";
export class Owned extends Model { @ForeignKey(() => Account) @Column ownerId: number; }
@Table export class Vault extends Owned {
  @ForeignKey(() => Account) @Column keeperId: number;
  @BelongsTo(() => Account) account: Account;
}
""",
    "api/club.ts": """import { BelongsToMany, Column, ForeignKey, Model, Table } from "sequelize-typescript";
import { Account } from "./account";
@Table export class Club extends Model {
  @Column title: string;
  @BelongsToMany(() => Account, { through: () => Member }) members: Account[];
}
@Table export class Member extends Model {
  @ForeignKey(() => Club) @Column clubRef: number;
  @ForeignKey(() => Club) @Column formerClubRef: number;
  @ForeignKey(() => Account) @Column accountRef: number;
}
""",
    # The source's ``createdAt: false`` reaches the join table it defines.
    "api/teams.js": """const { DataTypes, Model } = require("sequelize");
class Team extends Model {}
Team.init({ name: DataTypes.STRING }, { sequelize, createdAt: false });
class Player extends Model {}
Player.init({ name: DataTypes.STRING }, { sequelize });
Team.belongsToMany(Player, { through: "team_players" });
""",
}


def test_first_matching_foreign_key_in_declaration_order(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, ROUND6))
    ledger = _fields(models["Ledger"])
    assert ledger["businessRef"].related_model == "BusinessAccount"
    assert "businessId" not in ledger
    vault = _fields(models["Vault"])
    assert vault["ownerId"].related_model == "Account"
    assert "accountId" not in vault
    member = _fields(models["Member"])
    assert member["clubRef"].related_model == "Club"
    assert "ClubId" not in member
    assert set(_fields(models["team_players"])) >= {"TeamId", "PlayerId", "updatedAt"}
    assert "createdAt" not in _fields(models["team_players"])


ROUND7 = {
    "api/package.json": '{"dependencies": {"sequelize": "^6.37.7", "sequelize-typescript": "^2.1.6"}}',
    "api/account.ts": """import { Column, Model, Table } from "sequelize-typescript";
@Table export class Account extends Model { @Column name: string; }
@Table export class Project extends Model { @Column title: string; }
""",
    # The subclass declares ``ownerId`` again for another target; the base's entry still counts.
    "api/asset.ts": """import { BelongsTo, BelongsToMany, Column, ForeignKey, Model, Table } from "sequelize-typescript";
import { Account, Project } from "./account";
export class Owned extends Model { @ForeignKey(() => Account) @Column ownerId: number; }
@Table export class Asset extends Owned {
  @ForeignKey(() => Project) @Column ownerId: number;
  @BelongsTo(() => Account) account: Account;
}
@Table export class Guild extends Model {
  @Column title: string;
  @BelongsToMany(() => Account, { through: () => Seat }) members: Account[];
}
export class SeatBase extends Model { @ForeignKey(() => Guild) @Column holderRef: number; }
@Table export class Seat extends SeatBase {
  @ForeignKey(() => Project) @Column holderRef: number;
  @ForeignKey(() => Account) @Column accountRef: number;
}
""",
    # A direct call is plain Sequelize: it doesn't read ``@ForeignKey``.
    "api/order.ts": """import { Column, ForeignKey, Model, Table } from "sequelize-typescript";
import { Account } from "./account";
@Table export class Order extends Model { @ForeignKey(() => Account) @Column accountRef: number; }
Order.belongsTo(Account);
""",
    # A ``through`` name that is a model's uses that model.
    "api/roles.js": """const { DataTypes, Model } = require("sequelize");
class Member extends Model {}
Member.init({ name: DataTypes.STRING }, { sequelize });
class Role extends Model {}
Role.init({ name: DataTypes.STRING }, { sequelize });
sequelize.define("member_roles", { id: { type: DataTypes.INTEGER, primaryKey: true } });
Member.belongsToMany(Role, { through: "member_roles" });
""",
}


def test_redeclared_keys_direct_calls_and_named_through_models(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, ROUND7))
    asset = _fields(models["Asset"])
    assert asset["ownerId"].related_model == "Account"
    assert "accountId" not in asset
    seat = _fields(models["Seat"])
    assert seat["holderRef"].related_model == "Guild"
    assert "GuildId" not in seat
    order = _fields(models["Order"])
    assert order["AccountId"].related_model == "Account"
    assert not order["accountRef"].is_relation
    join = _fields(models["member_roles"])
    assert join["id"].primary_key
    assert not join["MemberId"].primary_key and not join["RoleId"].primary_key


ROUND8 = {
    "api/package.json": '{"dependencies": {"sequelize": "^6.37.7", "sequelize-typescript": "^2.1.6"}}',
    "api/admin/account.ts": """import { Column, Model, Table } from "sequelize-typescript";
@Table export class Account extends Model { @Column login: string; }
""",
    "api/billing/account.ts": """import { Column, Model, Table } from "sequelize-typescript";
@Table export class Account extends Model { @Column iban: string; }
""",
    "api/billing/index.ts": """export { Account } from "./account";
""",
    # The base names the billing Account through the barrel, under an alias.
    "api/owned.ts": """import { Column, ForeignKey, Model } from "sequelize-typescript";
import { Account as Owner } from "./billing";
export class Owned extends Model { @ForeignKey(() => Owner) @Column ownerId: number; }
""",
    "api/doc.ts": """import { BelongsTo, Table } from "sequelize-typescript";
import { Account } from "./billing/account";
import { Owned } from "./owned";
@Table export class Doc extends Owned { @BelongsTo(() => Account) account: Account; }
""",
}


def test_named_imports_through_barrels(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, ROUND8))
    doc = _fields(models["Doc"])
    assert doc["ownerId"].is_relation
    assert "accountId" not in doc


@pytest.mark.parametrize("declaration", [
    '''const { DataTypes } = require("sequelize");
const User = sequelize.define("User", {
  firstName: { type: DataTypes.STRING, get() { return this.getDataValue("firstName"); } },
  virtuality: DataTypes.STRING,
  fullName: { type: DataTypes.VIRTUAL },
}, { timestamps: false });''',
    '''const { DataTypes, Model } = require("sequelize");
class User extends Model {}
User.init({
  firstName: DataTypes.STRING,
  virtuality: DataTypes.STRING,
  fullName: { type: DataTypes.VIRTUAL(DataTypes.STRING, ["firstName"]) },
}, { sequelize, timestamps: false });''',
    '''import { Column, DataType, Model, Table } from "sequelize-typescript";
class Base extends Model {
  @Column(DataType.STRING) fullName: string;
  @Column(DataType.VIRTUAL) inheritedVirtual: string;
}
@Table({ timestamps: false })
class User extends Base {
  @Column(DataType.STRING) firstName: string;
  @Column(DataType.STRING) virtuality: string;
  @Column(new DataType.VIRTUAL(DataType.STRING)) fullName: string;
}''',
], ids=["define", "init", "decorated-override"])
def test_virtual_attributes_are_not_columns(tmp_path: Path, declaration: str) -> None:
    _write(tmp_path, {
        "package.json": '{"dependencies": {"sequelize": "^6.37.7", "sequelize-typescript": "^2.1.6"}}',
        "models.ts": declaration,
    })
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    user = next(m for app in index.apps for m in app.models if m.name == "User")
    assert [f.name for f in user.fields] == ["id", "firstName", "virtuality"]
    assert "fullName" not in build_dbml(index)


def test_virtual_references_are_not_database_keys(tmp_path: Path) -> None:
    _write(tmp_path, {
        "package.json": '{"dependencies": {"sequelize": "^6.37.7"}}',
        "models.js": '''const { DataTypes } = require("sequelize");
const User = sequelize.define("User", {}, { tableName: "users", timestamps: false });
const Post = sequelize.define("Post", {
  authorRef: { type: DataTypes.VIRTUAL, references: { model: "users", key: "id" } },
  authorId: { type: DataTypes.INTEGER, references: { model: "users", key: "id" } },
}, { timestamps: false });''',
    })
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    post = next(m for app in index.apps for m in app.models if m.name == "Post")
    fields = _fields(post)
    assert set(fields) == {"id", "authorId"}
    assert (fields["authorId"].related_model, fields["authorId"].references) == ("User", ("id",))
    dbml = build_dbml(index)
    assert "authorRef" not in dbml
    assert dbml.count("Ref:") == 1


@pytest.mark.parametrize(
    ("association", "options", "holder", "expected"),
    [
        ("belongsTo", 'onDelete: "CASCADE"', "Child", "CASCADE"),
        ("hasOne", 'onDelete: "RESTRICT"', "Child", "RESTRICT"),
        ("hasMany", 'onDelete: "SET NULL"', "Child", "SET_NULL"),
        # The constraint is still made, with no delete action of its own.
        ("belongsTo", 'onUpdate: "CASCADE"', "Child", "NO_ACTION"),
        ("belongsTo", "foreignKeyConstraint: true", "Child", "NO_ACTION"),
        ("hasMany", 'onUpdate: "CASCADE"', "Child", "NO_ACTION"),
        ("belongsTo", "", "Child", None),
    ],
    ids=["belongs-to", "has-one", "has-many", "update-only", "constraint-only", "has-many-update-only", "no-options"],
)
def test_constraints_false_drops_only_the_default_delete_action(
    tmp_path: Path, association: str, options: str, holder: str, expected: str | None,
) -> None:
    source, target = ("Child", "Parent") if association == "belongsTo" else ("Parent", "Child")
    models = _models(_write(tmp_path, {
        "package.json": '{"dependencies": {"sequelize": "^6.37.7"}}',
        "models.js": f"""
const Parent = sequelize.define("Parent", {{}}, {{ timestamps: false }});
const Child = sequelize.define("Child", {{}}, {{ timestamps: false }});
{source}.{association}({target}, {{ foreignKey: "linkId", constraints: false, {options} }});
""",
    }))
    key = _fields(models[holder])["linkId"]
    assert key.on_delete == expected


def test_constraints_false_keeps_synthetic_join_keys_without_a_delete_policy(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, {
        "package.json": '{"dependencies": {"sequelize": "^6.37.7"}}',
        "models.js": """
const User = sequelize.define("User", {}, { timestamps: false });
const Role = sequelize.define("Role", {}, { timestamps: false });
User.belongsToMany(Role, {
  through: "grants", foreignKey: "userId", otherKey: "roleId",
  constraints: false, onDelete: "CASCADE",
});
""",
    }))
    fields = _fields(models["grants"])
    assert fields["userId"].on_delete is None
    assert fields["roleId"].on_delete is None


def test_attribute_references_without_on_delete_falls_back_to_association_policy(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, {
        "package.json": '{"dependencies": {"sequelize": "^6.37.0"}}',
        "models/room.js": """
module.exports = (sequelize, DataTypes) => sequelize.define("Room", { name: DataTypes.STRING });
""",
        "models/device.js": """
module.exports = (sequelize, DataTypes) => {
  const Device = sequelize.define("Device", {
    roomId: { type: DataTypes.INTEGER, references: { model: "Rooms", key: "id" } },
    nullableRoomId: { type: DataTypes.INTEGER, allowNull: true, references: { model: "Rooms", key: "id" } },
    standaloneRoomId: { type: DataTypes.INTEGER, references: { model: "Rooms", key: "id" } },
    explicitRoomId: { type: DataTypes.INTEGER, references: { model: "Rooms", key: "id" }, onDelete: "RESTRICT" },
  });
  Device.associate = (models) => {
    Device.belongsTo(models.Room, { foreignKey: "roomId", onDelete: "CASCADE" });
    Device.belongsTo(models.Room, { foreignKey: "nullableRoomId" });
    Device.belongsTo(models.Room, { foreignKey: "explicitRoomId", onDelete: "CASCADE" });
  };
  return Device;
};
""",
    }))
    fields = _fields(models["Device"])
    assert fields["roomId"].on_delete == "CASCADE"
    assert fields["nullableRoomId"].on_delete == "SET_NULL"
    assert fields["standaloneRoomId"].on_delete == "NO_ACTION"
    assert fields["explicitRoomId"].on_delete == "RESTRICT"
