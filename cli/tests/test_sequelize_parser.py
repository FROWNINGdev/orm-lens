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
    assert join.meta == {"through": "Order.Category", "primaryKey": "OrderId, CategoryId"}
    rows = _fields(join)
    assert (rows["OrderId"].type, rows["OrderId"].related_model, rows["OrderId"].on_delete) == (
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
