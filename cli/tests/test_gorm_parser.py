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


REVIEW = {
    "go.mod": "module example.com/review\n\ngo 1.22\n\nrequire gorm.io/gorm v1.31.2 // ORM\n",
    "model/account.go": """package model

type Account struct {
\tID    uint
\tEmail string "gorm:\\"column:email_address\\""
}

func (Account) TableName() string {
\treturn "legacy_accounts" // kept from v1
}
""",
    "model/status.go": "package model\n\ntype Status string\n",
    "model/models.go": """package model

import (
\t"time"

\t"gorm.io/gorm"
)

type Gauge struct {
\tID    uint
\tLabel string    `gorm:"size:²"`
\tRatio float64   `gorm:"precision:10;scale:²"`
\tAvg   float64   `gorm:"type:double precision"`
\tCount int       `gorm:"serializer:json"`
\tSeen  time.Time `gorm:"serializer:json"`
}

type Audit struct {
\tgorm.Model `gorm:"embeddedPrefix:audit_"`
\tNote string
}

type Member struct {
\tgorm.Model
\tID   string `gorm:"size:36"`
\tName string
}

type Seat struct {
\tID       uint
\tTenantID uint   `gorm:"index:idx_tenant_name"`
\tName     string `gorm:"uniqueIndex:idx_tenant_name"`
\tCode     string `gorm:"uniqueIndex"`
}

type Company struct {
\tID       uint `gorm:"primaryKey"`
\tTenantID uint `gorm:"primaryKey"`
}

type Employee struct {
\tID        uint
\tCompanyID uint
\tCompany   Company `gorm:"foreignKey:CompanyID"`
}

type Role struct {
\tID uint `gorm:"primaryKey"`
}

type Player struct {
\tID    uint   `gorm:"primaryKey"`
\tRoles []Role `gorm:"many2many:player_roles;-:migration"`
}

type links struct {
\tID uint
}

func (links) TableName() string { return "link_rows" }

type Post struct {
\tID uint   `gorm:"primaryKey"`
\tA  []Role `gorm:"many2many:links_join"`
\tB  []Role `gorm:"many2many:links"`
}

type Ledger struct {
\tTenantID uint   `gorm:"primaryKey"`
\tNumber   string `gorm:"primaryKey;size:20"`
\tTags     []Role `gorm:"many2many:ledger_tags"`
}

type Shipment struct {
\tID     uint `gorm:"primaryKey"`
\tStatus Status
}
""",
    "model/db.go": """package model

import "gorm.io/gorm"

const example = "SingularTable: true"

var config = &gorm.Config{}
""",
}


def test_go_syntax_and_tags_read_as_go_does(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, REVIEW))
    # An interpreted string tag, and a comment after the returned literal.
    account = models["Account"]
    assert (account.table_name, [f.name for f in account.fields]) == ("legacy_accounts", ["id", "email_address"])
    # ``strconv.Atoi`` rejects ``²``: the defaults stay, and the scan goes on.
    gauge = models["Gauge"]
    assert (_row(gauge, "label")[0], _row(gauge, "ratio")[0]) == ("string", "decimal(10)")
    # The string in a constant is no setting.
    assert gauge.table_name == "gauges"
    # A serializer leaves a number and ``time.Time`` their types.
    assert (_row(gauge, "count")[0], _row(gauge, "seen")[0]) == ("int64", "time")
    # A type declared alone in its file is still read.
    assert _row(models["Shipment"], "status")[0] == "string"


def test_embedding_and_indexes_as_gorm_builds_them(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, REVIEW))
    audit = models["Audit"]
    assert [f.name for f in audit.fields] == [
        "audit_id", "audit_created_at", "audit_updated_at", "audit_deleted_at", "note",
    ]
    assert _row(audit, "audit_id")[3] is True
    # The field declared on the model wins over the embedded one, in its place.
    member = models["Member"]
    assert [f.name for f in member.fields] == ["id", "created_at", "updated_at", "deleted_at", "name"]
    assert _row(member, "id") == ("string(36)", "", False, True)
    # ``index`` and ``uniqueIndex`` with one name are one composite index.
    seat = models["Seat"]
    assert (_row(seat, "name")[1], _row(seat, "code")[1]) == ("", "UNIQUE")


def test_keys_and_join_tables_as_gorm_makes_them(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, REVIEW))
    # One ``foreignKey`` points at the prioritized primary key of a composite one.
    company = _fields(models["Employee"])["company_id"]
    assert (company.related_model, company.key_columns, company.references) == ("Company", ("company_id",), ("id",))
    # ``-:migration`` keeps the relation and makes no join table.
    assert "player_roles" not in models
    assert [r.name for r in models["Player"].relationships] == ["Roles"]
    # A join table never takes the name another one has.
    assert {"links", "links_join", "links_join_2"} <= set(models)
    assert models["links_join_2"].table_name == "links"
    # A composite side is one constraint over its columns.
    ledger = _fields(models["ledger_tags"])
    assert [n for n, f in ledger.items() if f.is_relation] == ["ledger_tenant_id", "role_id"]
    first = ledger["ledger_tenant_id"]
    assert (first.key_columns, first.references) == (("ledger_tenant_id", "ledger_number"), ("tenant_id", "number"))
    assert not ledger["ledger_number"].is_relation and ledger["ledger_number"].primary_key


def test_dbml_quotes_types_with_spaces(tmp_path: Path) -> None:
    index = scan_workspace(str(_write(tmp_path, REVIEW)), include_other_orms=True)
    dbml = build_dbml(index)
    assert '  avg "double precision"' in dbml
    assert "  label string\n" in dbml
    assert dbml.count("Ref: gorm.ledger_tags.") == 2


def test_go_mod_must_require_gorm(tmp_path: Path) -> None:
    user = "package svc\n\ntype User struct {\n\tID uint `gorm:\"primaryKey\"`\n}\n"
    replaced = "module example.com/tool\n\ngo 1.22\n\nreplace (\n\tgorm.io/gorm v1.25.0 => ../gorm\n)\n"
    _write(tmp_path / "tool", {"go.mod": replaced, "user.go": user})
    assert not has_gorm_project(tmp_path)
    outside = _write(tmp_path / "outside", {"go.mod": GO_MOD})
    root = _write(tmp_path / "root", {"svc/user.go": user})
    try:
        (root / "svc" / "go.mod").symlink_to(outside / "go.mod")
    except OSError:
        pytest.skip("symlinks are not available")
    # A go.mod linked from outside the workspace is not read.
    assert not has_gorm_project(root)


def test_settings_stay_with_the_application_that_makes_them(tmp_path: Path) -> None:
    require = "\n\ngo 1.22\n\nrequire (\n\tgorm.io/gorm v1.31.2\n\texample.com/models v0.1.0\n)\n"
    model = "package {0}\n\nimport \"gorm.io/gorm\"\n\ntype {1} struct {{\n\tgorm.Model\n}}\n"
    _write(tmp_path, {
        "api/go.mod": "module example.com/api" + require,
        "api/db.go": "package api\n\nimport (\n\t\"gorm.io/gorm\"\n\t\"gorm.io/gorm/schema\"\n)\n\n"
                     "var config = &gorm.Config{NamingStrategy: schema.NamingStrategy{TablePrefix: \"api_\"}}\n",
        "api/user.go": model.format("api", "User"),
        "worker/go.mod": GO_MOD.replace("example.com/shop", "example.com/worker"),
        "worker/job.go": model.format("worker", "Job"),
        "models/go.mod": GO_MOD.replace("example.com/shop", "example.com/models"),
        "models/item.go": model.format("models", "Item"),
        # A plugin of its own module, built into the api by a third one (go-admin's e2e-apporder).
        "plugin/go.mod": GO_MOD.replace("example.com/shop", "example.com/plugin"),
        "plugin/order.go": model.format("plugin", "Order"),
        "bundle/go.mod": "module example.com/bundle\n\ngo 1.22\n\nrequire (\n\texample.com/api v0.0.0\n"
                         "\texample.com/plugin v0.0.0\n)\n",
    })
    tables = {name: m.table_name for name, m in _models(tmp_path).items()}
    # ``worker`` is an application of its own; ``models`` and ``plugin`` are built into ``api``.
    assert tables == {"User": "api_users", "Job": "jobs", "Item": "api_items", "Order": "api_orders"}


ROUND2 = {
    "go.mod": "module (\n\texample.com/blocky\n)\n\ngo 1.22\n\nrequire gorm.io/gorm v1.31.2\n",
    "main.go": """package main

import (
\t"example.com/blocky/model"
\t"gorm.io/gorm"
)

func migrate(db *gorm.DB) error {
\treturn db.AutoMigrate(&model.Thing{})
}
""",
    "model/models.go": """package model

type Thing struct {
\tID uint
}

type Cafe struct {
\tID uint `gorm:"primaryKey"`
}

func (Cafe) TableName() string { return "caf\\xc3\\xa9_\\u00e9" }

type Gauge struct {
\tID    uint   `gorm:"primaryKey"`
\tLabel string `gorm:"size:""" + "9" * 5000 + """"`
}

type Profile struct {
\tID    uint
\tEmail string `gorm:"uniqueIndex"`
\tOrgID uint   `gorm:"index:idx_profiles_email"`
}

type Member struct {
\tID       uint
\tEmail    string `gorm:"uniqueIndex:ux_tenant_email;uniqueIndex:ux_org_email"`
\tTenantID uint   `gorm:"uniqueIndex:ux_tenant_email"`
}

type Firm struct {
\tID           uint
\tCode         string `gorm:"column:legacy_code"`
\tExternalCode string `gorm:"column:Code;unique"`
}

type Staff struct {
\tID       uint
\tFirmCode string
\tFirm     Firm `gorm:"foreignKey:FirmCode;references:Code"`
}

type Person struct {
\tID     uint     `gorm:"primaryKey"`
\tPerson []Person `gorm:"many2many:person_links"`
}

type Ledger struct {
\tTenantID uint   `gorm:"primaryKey"`
\tNumber   string `gorm:"primaryKey"`
}
""",
}


def test_go_strings_numbers_and_module_blocks(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, ROUND2))
    # ``module (...)``: imports of the module's packages still resolve.
    assert "Thing" in models
    # A Go string is bytes: ``\\xc3\\xa9`` and ``\\u00e9`` are both ``é``.
    assert models["Cafe"].table_name == "café_é"
    # A number ``Atoi`` can't hold is ignored, not a crash.
    assert _row(models["Gauge"], "label")[0] == "string"


def test_indexes_named_as_gorm_names_them(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, ROUND2))
    # An unnamed ``uniqueIndex`` is ``idx_profiles_email``, which ``OrgID`` names too.
    assert _row(models["Profile"], "email")[1] == ""
    # Two ``uniqueIndex`` clauses on one field are two indexes.
    member = models["Member"]
    assert (_row(member, "email")[1], _row(member, "tenant_id")[1]) == ("UNIQUE", "")


def test_lookups_and_join_fields_as_gorm(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, ROUND2))
    # ``references:Code`` is the column ``Code`` before the field ``Code``.
    firm = _fields(models["Staff"])["firm_code"]
    assert (firm.related_model, firm.references) == ("Firm", ("Code",))
    # A self-relation named after its own type: ``PersonIDReference``.
    assert [f.name for f in models["person_links"].fields] == ["person_id", "person_id_reference"]
    # A composite primary key is one DBML index.
    dbml = build_dbml(scan_workspace(str(tmp_path), include_other_orms=True))
    assert "  tenant_id uint64\n  number string\n  indexes {\n    (tenant_id, number) [pk]\n  }" in dbml


def test_programs_keep_their_own_tables(tmp_path: Path) -> None:
    def module(name: str, requires: str = "") -> str:
        return f"module example.com/{name}\n\ngo 1.22\n\nrequire (\n\tgorm.io/gorm v1.31.2\n{requires})\n"

    roles = ("package {0}\n\ntype User struct {{\n\tID    uint   `gorm:\"primaryKey\"`\n"
             "\tRoles []Role `gorm:\"many2many:user_roles\"`\n}}\n\ntype Role struct {{\n\tID uint `gorm:\"primaryKey\"`\n}}\n")
    prefix = ("package {0}\n\nimport (\n\t\"gorm.io/gorm\"\n\t\"gorm.io/gorm/schema\"\n)\n\n"
              "var config = &gorm.Config{{NamingStrategy: schema.NamingStrategy{{TablePrefix: \"{0}_\"}}}}\n")
    shared = "\texample.com/models v0.1.0\n"
    _write(tmp_path, {
        "a/go.mod": module("a"), "a/models.go": roles.format("a"),
        "b/go.mod": module("b"), "b/models.go": roles.format("b"),
        # ``models`` is migrated by two programs that name its tables differently.
        "models/go.mod": module("models"), "models/item.go": "package models\n\ntype Item struct {\n\tID uint `gorm:\"primaryKey\"`\n}\n",
        "api/go.mod": module("api", shared), "api/db.go": prefix.format("api"),
        "web/go.mod": module("web", shared), "web/db.go": prefix.format("web"),
    })
    models = _models(tmp_path)
    # Each program has its own ``user_roles``.
    joins = sorted(m.meta["joinTable"] for m in models.values() if "joinTable" in m.meta)
    assert joins == ["a_User.Roles", "b_User.Roles"]
    item = models["Item"]
    assert item.table_name == "items"
    assert item.meta["gormSettings"] == (
        "differ between example.com/api, example.com/web; only its module's own are applied"
    )


ROUND3 = {
    "go.mod": GO_MOD,
    "model/models.go": """package model

type Gauge struct {
\tID    uint   `gorm:"primaryKey"`
\tLabel string `gorm:"size:00000000000000000000100"`
\tNote  string `gorm:"size:""" + "0" * 50000 + """x"`
}

type Mail struct {
\tID    uint   `gorm:"primaryKey"`
\tEmail string `gorm:"column:\\x65mail"`
}

type Node struct {
\tID       uint    `gorm:"primaryKey"`
\tBranches []*Node `gorm:"many2many:node_branches"`
}

type Account struct {
\tTenantID uint    `gorm:"primaryKey"`
\tID       uint    `gorm:"primaryKey"`
\tGrants   []Grant `gorm:"many2many:account_grants;joinForeignKey:TenantID,AccountID;joinReferences:TenantID,GrantID"`
}

type Grant struct {
\tTenantID uint `gorm:"primaryKey"`
\tID       uint `gorm:"primaryKey"`
}
""",
}


def test_tag_values_and_names_as_go_reads_them(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, ROUND3))
    # ``Atoi`` reads past leading zeros, and a long run of them is no slower to reject.
    assert _row(models["Gauge"], "label")[0] == "string(100)"
    assert _row(models["Gauge"], "note")[0] == "string"
    # ``StructTag.Get`` unquotes the value of a backquoted tag too.
    assert [f.name for f in models["Mail"].fields] == ["id", "email"]
    # ``inflection.Singular("Branches")`` is ``Branch``.
    assert [f.name for f in models["node_branches"].fields] == ["node_id", "branch_id"]


def test_join_columns_both_sides_name_are_one(tmp_path: Path) -> None:
    join = _models(_write(tmp_path, ROUND3))["account_grants"]
    assert [f.name for f in join.fields] == ["tenant_id", "account_id", "grant_id"]
    assert join.meta["primaryKey"] == "tenant_id, account_id, grant_id"
    keys = [(f.name, f.related_model, f.key_columns, f.references) for f in join.fields if f.is_relation]
    assert keys == [
        ("tenant_id", "Account", ("tenant_id", "account_id"), ("tenant_id", "id")),
        ("grant_id", "Grant", ("tenant_id", "grant_id"), ("tenant_id", "id")),
    ]


ROUND5 = {
    "go.mod": GO_MOD,
    "store/item.go": """package catalog

type Item struct {
\tID   uint
\tName string
}
""",
    "main.go": """package main

import (
\t"example.com/shop/model"
\t"example.com/shop/store"
\t"gorm.io/gorm"
)

func migrate() {
\tdb, _ := gorm.Open(nil, &gorm.Config {DisableForeignKeyConstraintWhenMigrating: true})
\tdb.AutoMigrate(&catalog.Item{}, &model.Blob{})
}
""",
    "model/models.go": """package model

type Payload []byte

type Hash [32]byte

type Blob struct {
\tID   uint `gorm:"primaryKey"`
\tData Payload
\tSum  Hash
}

type Company struct {
\tID        uint `gorm:"primaryKey"`
\tCompanyID uint
}

type Employee struct {
\tID        uint `gorm:"primaryKey"`
\tCompanyID uint
\tCompany   Company `gorm:"belongsTo:Company;foreignKey:CompanyID"`
}

type Tenant struct {
\tID uint `gorm:"primaryKey"`
}

type Scope struct {
\tTenantID uint `gorm:"primaryKey"`
\tID       uint `gorm:"primaryKey"`
}

type Assignment struct {
\tID       uint `gorm:"primaryKey"`
\tTenantID uint
\tScopeID  uint
\tTenant   Tenant
\tScope    Scope `gorm:"foreignKey:TenantID,ScopeID;references:TenantID,ID"`
}

type Role struct {
\tTenantID uint `gorm:"primaryKey"`
}

type Account struct {
\tTenantID uint   `gorm:"primaryKey"`
\tID       uint   `gorm:"primaryKey"`
\tRoles    []Role `gorm:"many2many:account_roles;joinForeignKey:TenantID,AccountID;joinReferences:TenantID"`
}
""",
}


def _keys(model: ParsedModel) -> list[tuple[Any, ...]]:
    return [(f.name, f.related_model, f.key_columns, f.references) for f in model.fields if f.is_relation]


def test_scalar_type_chain_can_repeat_a_name_in_another_package(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, {
        "go.mod": GO_MOD,
        "core/status.go": "package core\n\ntype Status string\n",
        "model/user.go": """package model

import "example.com/shop/core"

type Status core.Status
type Stage core.Status

type User struct {
    ID uint `gorm:"primaryKey"`
    Status Status `gorm:"size:24"`
    Direct core.Status
    Stage Stage
}
""",
    }))
    user = models["User"]
    assert set(_fields(user)) == {"id", "status", "direct", "stage"}
    assert _row(user, "status")[0] == "string(24)"
    assert _row(user, "direct")[0] == _row(user, "stage")[0] == "string"


def test_package_clause_types_and_keys_as_gorm(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, ROUND5))
    # An import without an alias is bound to the package clause, not the path.
    assert "Item" in models
    # ``type Payload []byte`` is a slice, not a type parameter list.
    assert _row(models["Blob"], "data")[0] == "bytes"
    assert _row(models["Blob"], "sum")[0] == "bytes"
    # ``belongsTo:`` starts at the belongs side, though ``Company`` has a ``CompanyID`` too.
    assert _keys(models["Employee"]) == [("company_id", "Company", ("company_id",), ("id",))]
    assert _keys(models["Company"]) == []
    # ``&gorm.Config {...}`` with a space is still read.
    assert _fields(models["Assignment"])["tenant_id"].on_delete is None
    # A composite key whose first column holds another key goes on a free one.
    assert _keys(models["Assignment"]) == [
        ("tenant_id", "Tenant", ("tenant_id",), ("id",)),
        ("scope_id", "Scope", ("tenant_id", "scope_id"), ("tenant_id", "id")),
    ]
    # The join side with fewer columns picks first, so both constraints are shown.
    assert _keys(models["account_roles"]) == [
        ("tenant_id", "Role", ("tenant_id",), ("tenant_id",)),
        ("account_id", "Account", ("tenant_id", "account_id"), ("tenant_id", "id")),
    ]


ROUND6 = {
    "go.mod": GO_MOD,
    "main.go": """package main

import "gorm.io/gorm"

type Record[T any] struct {
\tID   uint
\tData T
}

type Country struct {
\tID   uint
\tCode string `gorm:"column:country code"`
}

type Billing struct {
\tCountryID uint
}

type Shipping struct {
\tCountryID uint
\tCountry   Country
}

type Order struct {
\tID       uint
\tBilling  Billing  `gorm:"embedded;embeddedPrefix:billing_"`
\tShipping Shipping `gorm:"embedded;embeddedPrefix:shipping_"`
}

type Company struct {
\tID       uint `gorm:"primaryKey"`
\tTenantID uint `gorm:"primaryKey"`
}

type Employee struct {
\tID        uint
\tCompanyID uint
\tCompany   Company
}

type One struct {
\tA uint `gorm:"primaryKey"`
\tB uint `gorm:"primaryKey"`
}

type Two struct {
\tB uint `gorm:"primaryKey"`
\tC uint `gorm:"primaryKey"`
}

type Three struct {
\tA uint `gorm:"primaryKey"`
\tB uint `gorm:"primaryKey"`
}

type Link struct {
\tID    uint
\tA     uint
\tB     uint
\tC     uint
\tOne   One   `gorm:"foreignKey:A,B"`
\tTwo   Two   `gorm:"foreignKey:B,C"`
\tThree Three `gorm:"foreignKey:A,B"`
}

type Acct struct {
\tTenantID uint   `gorm:"primaryKey"`
\tID       uint   `gorm:"primaryKey"`
\tRoles    []Role `gorm:"many2many:acct_roles;joinForeignKey:TenantID,AcctID;joinReferences:TenantId,RoleID"`
}

type Role struct {
\tTenantID uint `gorm:"primaryKey"`
\tID       uint `gorm:"primaryKey"`
}

type Badge struct {
\tID uint
}

type Player struct {
\tID    uint
\tBadge Badge `gorm:"-:migration"`
}

func migrate(db *gorm.DB) {
\tdb.AutoMigrate(&Record[int]{}, &Order{}, &Employee{}, &Link{}, &Acct{}, &Player{})
}
""",
}


def test_generics_bind_names_partial_keys_and_carriers_as_gorm(tmp_path: Path) -> None:
    models = _models(_write(tmp_path, ROUND6))
    # ``&Record[int]{}`` is a migrated literal of ``Record``.
    assert "Record" in models
    # ``Shipping.Country`` finds its key in ``Shipping`` first (``LookUpFieldByBindName``).
    assert _keys(models["Order"]) == [("shipping_country_id", "Country", ("shipping_country_id",), ("id",))]
    # ``CompanyID`` alone against ``(id, tenant_id)``: GORM keeps the pair it found.
    assert _keys(models["Employee"]) == [("company_id", "Company", ("company_id",), ("id",))]
    # ``(a, b)``, ``(b, c)`` and ``(a, b)`` fit on three columns, so all three are shown.
    assert sorted(k[1] for k in _keys(models["Link"])) == ["One", "Three", "Two"]
    # ``TenantID`` and ``TenantId`` are one column of the join table.
    join = models["acct_roles"]
    assert [f.name for f in join.fields] == ["tenant_id", "acct_id", "role_id"]
    assert sorted(k[1] for k in _keys(join)) == ["Acct", "Role"]
    # A ``-:migration`` relation doesn't make its target a table.
    assert "Badge" not in models


def test_dbml_quotes_column_names(tmp_path: Path) -> None:
    _write(tmp_path, ROUND6)
    dbml = build_dbml(scan_workspace(str(tmp_path), include_other_orms=True))
    assert '  "country code" string' in dbml


def test_scan_workspace_and_diagram(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path, SHOP)
    index = scan_workspace(str(tmp_path), include_other_orms=True)
    gorm = next(a for a in index.apps if a.name == "gorm")
    assert {m.orm for m in gorm.models} == {"gorm"}
    assert "Ref: gorm.CreditCard.user_id > gorm.User.id [delete: cascade]" in build_dbml(index)
    assert main(["describe", "User", "--path", str(tmp_path)]) == 0
    assert 'type User struct (table "users")' in capsys.readouterr().out
