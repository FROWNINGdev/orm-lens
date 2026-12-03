"""GORM models read from Go source, checked against what GORM v1.31 builds."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from orm_lens.cli import main
from orm_lens.er_formats import build_dbml
from orm_lens.gorm_parser import has_gorm_project, plural, scan_gorm_models, to_db_name
from orm_lens.models import ParsedModel
from orm_lens.parser import scan_workspace

GO_MOD = "module example.com/shop\n\ngo 1.22\n\nrequire (\n\tgorm.io/gorm v1.31.2\n)\n"

SHOP = {
    "go.mod": GO_MOD,
    "model/base.go": """package model

import (
\t"time"

\t"github.com/google/uuid"
)

// Base is embedded, never a table of its own.
type Base struct {
\tID        uuid.UUID `gorm:"type:uuid;primaryKey"`
\tCreatedAt time.Time
}
""",
    "model/user.go": """package model

import "gorm.io/gorm"

type User struct {
\tgorm.Model
\tName        string  `gorm:"size:100;not null"`
\tEmail       *string `gorm:"uniqueIndex"`
\tCompanyID   int
\tCompany     Company
\tCreditCards []CreditCard `gorm:"constraint:OnDelete:CASCADE"`
\tLanguages   []Language   `gorm:"many2many:user_languages;"`
\tManagerID   *uint
\tManager     *User
\tProfile     Profile
\tsecret      string
\tNotes       string `gorm:"-"`
}

type Company struct {
\tID   int
\tName string
}

type CreditCard struct {
\tgorm.Model
\tNumber string
\tUserID uint
}

type Language struct {
\tCode string `gorm:"primaryKey;size:8"`
\tName string
}

type Profile struct {
\tID     uint
\tUserID uint
\tBio    string `gorm:"type:text"`
}

type Category struct {
\tID   uint
\tName string
}

func (Category) TableName() string {
\treturn "kinds"
}

type HTTPServer struct {
\tID     uint
\tAPIKey string `gorm:"column:api_token;default:'none'"`
\tPort   int32
}

type Order struct {
\tBase
\tTotal float64 `gorm:"precision:10;scale:2"`
}

type Dog struct {
\tID   uint
\tToys []Toy `gorm:"polymorphic:Owner;"`
}

type Toy struct {
\tID        uint
\tOwnerID   uint
\tOwnerType string
}

// UserForm has no gorm tag: a form, not a table.
type UserForm struct {
\tName string `json:"name"`
}

// Search has a gorm tag but no primary key: a query, not a table.
type Search struct {
\tName string `gorm:"column:name"`
}
""",
    "main.go": """package main

import (
\t"example.com/shop/model"
\t"gorm.io/gorm"
)

type Item struct {
\tID    uint
\tTitle string
}

func migrate(db *gorm.DB) error {
\treturn db.AutoMigrate(&Item{}, &model.User{})
}
""",
    "vendor/gorm.io/gorm/model.go": "package gorm\n\ntype Model struct {\n\tID uint `gorm:\"primarykey\"`\n}\n",
    "model/user_test.go": "package model\n\ntype Fixture struct {\n\tID uint `gorm:\"primaryKey\"`\n}\n",
}


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _models(root: Path) -> dict[str, ParsedModel]:
    return {m.name: m for _, m in scan_gorm_models(root)[0]}


def _fields(model: ParsedModel) -> dict[str, Any]:
    return {f.name: f for f in model.fields}


def _row(model: ParsedModel, name: str) -> tuple[Any, ...]:
    f = _fields(model)[name]
    return (f.type, f.args, f.nullable, f.primary_key)


@pytest.mark.parametrize(
    ("name", "column"),
    [("ID", "id"), ("UserID", "user_id"), ("HTTPServer", "http_server"), ("APIKey", "api_key"),
     ("SHA256Hash", "sha256_hash"), ("OAuthToken", "o_auth_token"), ("ThisIsATest", "this_is_a_test"),
     ("UUID", "uuid"), ("HTTPURL", "http_url"), ("Address1", "address1")],
)
def test_to_db_name(name: str, column: str) -> None:
    assert to_db_name(name) == column


@pytest.mark.parametrize(
    ("single", "many"),
    [("user", "users"), ("category", "categories"), ("person", "people"), ("human", "humen"),
     ("index", "indices"), ("status", "statuses"), ("news", "news"), ("information", "information"),
     ("user_information", "user_informations"), ("item2", "item2"), ("quota", "quota"), ("box", "boxes")],
)
def test_plural(single: str, many: str) -> None:
    assert plural(single) == many


def test_tables_and_columns(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, SHOP))
    assert set(models) == {
        "User", "Company", "CreditCard", "Language", "Profile", "Category", "HTTPServer", "Order", "Dog", "Toy",
        "Item", "user_languages",
    }
    user = models["User"]
    assert user.table_name == "users"
    assert user.base_classes == ["gorm.Model"]
    assert [f.name for f in user.fields] == [
        "id", "created_at", "updated_at", "deleted_at", "name", "email", "company_id", "manager_id",
    ]
    assert _row(user, "id") == ("uint64", "", False, True)
    assert _row(user, "name") == ("string(100)", "NOT NULL", False, False)
    # Every column is nullable without ``not null``, a pointer or not.
    assert _row(user, "email") == ("string", "UNIQUE", True, False)
    assert _fields(user)["deleted_at"].inherited_from == "gorm.Model"

    assert models["Category"].table_name == "kinds"
    server = models["HTTPServer"]
    assert server.table_name == "http_servers"
    assert _row(server, "api_token") == ("string", "DEFAULT 'none'", True, False)
    assert _row(server, "port") == ("int32", "", True, False)
    assert _row(models["Profile"], "bio")[0] == "text"
    order = models["Order"]
    assert [f.name for f in order.fields] == ["id", "created_at", "total"]
    assert _row(order, "id") == ("uuid", "", False, True)
    assert _row(order, "total")[0] == "decimal(10, 2)"
    assert _row(models["Language"], "code") == ("string(8)", "", False, True)


def test_foreign_keys(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, SHOP))
    user = _fields(models["User"])
    # belongs to: the key takes the type of the column it points at.
    company = user["company_id"]
    assert (company.related_model, company.relation_kind, company.on_delete) == ("Company", "ForeignKey", "NO_ACTION")
    assert (company.type, company.references) == ("int64", ("id",))
    assert (user["manager_id"].related_model, user["manager_id"].on_delete) == ("User", "NO_ACTION")
    # has many, with its constraint; has one.
    card = _fields(models["CreditCard"])["user_id"]
    assert (card.related_model, card.relation_kind, card.on_delete, card.type) == (
        "User", "ForeignKey", "CASCADE", "uint64",
    )
    profile = _fields(models["Profile"])["user_id"]
    assert (profile.related_model, profile.relation_kind) == ("User", "OneToOneField")
    # A polymorphic relation has no constraint.
    assert not any(f.is_relation for f in models["Toy"].fields)
    assert [r.name for r in models["Dog"].relationships] == ["Toys"]

    join = models["user_languages"]
    assert [(f.name, f.type, f.related_model, f.primary_key) for f in join.fields] == [
        ("user_id", "uint64", "User", True), ("language_code", "string(8)", "Language", True),
    ]
    assert join.meta == {"joinTable": "User.Languages", "primaryKey": "user_id, language_code"}


def test_settings_in_code(tmp_path: Path) -> None:
    files = {
        **SHOP,
        "db.go": """package main

import (
\t"gorm.io/gorm"
\t"gorm.io/gorm/schema"
)

var config = &gorm.Config{
\tDisableForeignKeyConstraintWhenMigrating: true,
\tNamingStrategy: schema.NamingStrategy{SingularTable: true, TablePrefix: "t_"},
}
""",
    }
    models = _models(_write(tmp_path, files))
    assert models["User"].table_name == "t_user"
    assert models["Category"].table_name == "kinds"
    assert _fields(models["CreditCard"])["user_id"].on_delete is None
    assert _fields(models["CreditCard"])["user_id"].related_model == "User"


def test_only_gorm_modules(tmp_path: Path) -> None:
    _write(tmp_path / "svc", {"go.mod": "module example.com/svc\n\ngo 1.22\n",
                              "user.go": "package svc\n\ntype User struct {\n\tID uint `gorm:\"primaryKey\"`\n}\n"})
    assert scan_gorm_models(tmp_path)[0] == []
    assert not has_gorm_project(tmp_path)
    _write(tmp_path / "api", SHOP)
    assert has_gorm_project(tmp_path)
    assert "User" in _models(tmp_path)


def test_scan_workspace_and_diagram(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path, SHOP)
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    gorm = next(a for a in index.apps if a.name == "gorm")
    assert {m.orm for m in gorm.models} == {"gorm"}
    assert "Ref: gorm.CreditCard.user_id > gorm.User.id [delete: cascade]" in build_dbml(index)
    assert main(["describe", "User", "--path", str(tmp_path)]) == 0
    assert 'type User struct (table "users")' in capsys.readouterr().out
