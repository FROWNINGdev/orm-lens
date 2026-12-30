"""Sequelize models, read from TypeScript and JavaScript source.

Two ways of declaring a model are read, as text, with no Node and no
database:

* sequelize-typescript classes: ``@Table`` with ``@Column``, ``@ForeignKey``,
  ``@BelongsTo``, ``@HasMany`` ... on their properties;
* ``Model.init({...}, { sequelize, ... })`` and ``sequelize.define("Name",
  {...})``, with the associations made by ``belongsTo``, ``hasMany``,
  ``hasOne`` and ``belongsToMany`` calls anywhere in the package.

Only packages whose ``package.json`` depends on ``sequelize`` or
``sequelize-typescript`` are read.

What Sequelize adds is added too: an ``id`` when no attribute is the primary
key, ``createdAt`` / ``updatedAt`` (and ``deletedAt`` for a paranoid model),
and the column of an association whose key the model doesn't declare. Names
follow Sequelize v6: a table is the model name in the plural unless
``tableName`` or ``freezeTableName`` says otherwise, the key of
``A.belongsTo(B)`` is ``BId``, and ``underscored`` gives the snake_case
column. Options set once for the whole connection (``define`` in ``new
Sequelize(...)``) come from configuration and are not read.

The delete policy is the one Sequelize gives the constraint: the attribute's
own ``onDelete``, else the association's, else ``SET NULL`` for a nullable key
(``NO ACTION`` for ``belongsTo`` and ``CASCADE`` for ``hasMany`` / ``hasOne``
when it isn't). All the models of a workspace are one app.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from .models import ParsedField, ParsedModel, ParsedRelationship
from .typeorm_parser import (
    _CLASS_RE,
    _IDENT,
    _MAX_BYTES,
    _class_at,
    _close,
    _Decorator,
    _decorators,
    _depths,
    _Member,
    _Source,
    _split,
    _string,
    _walk,
)

_PACKAGE_RE = re.compile(r"^sequelize(?:-typescript)?$")
_SOURCE_SUFFIXES = (".ts", ".js", ".mjs", ".cjs", ".mts", ".cts")
_TEST_FILE_RE = re.compile(r"[.](?:spec|test)[.][cm]?[jt]s$")
_DECORATOR_PACKAGE = "sequelize-typescript"
_ON_DELETE = {
    "CASCADE": "CASCADE",
    "SET NULL": "SET_NULL",
    "RESTRICT": "RESTRICT",
    "NO ACTION": "NO_ACTION",
    "SET DEFAULT": "SET_DEFAULT",
}
# The type sequelize-typescript gives ``@Column`` from the property's type.
_TS_TYPES = {"string": "STRING", "number": "INTEGER", "boolean": "BOOLEAN", "Date": "DATE", "bigint": "BIGINT"}
_STAMPS = ("CreatedAt", "UpdatedAt", "DeletedAt")
# The options a sequelize-typescript class passes on to its subclasses that
# change their columns; a table's name is its own.
_INHERITED_OPTIONS = (
    "createdAt", "updatedAt", "deletedAt", "timestamps", "paranoid", "underscored", "freezeTableName",
)
_ASSOCIATION_DECORATORS = {
    "BelongsTo": "belongsTo", "HasMany": "hasMany", "HasOne": "hasOne", "BelongsToMany": "belongsToMany",
}

_INIT_RE = re.compile(rf"(?<![\w$.])({_IDENT})\s*\.\s*init\s*\(")
_DEFINE_RE = re.compile(rf"(?:\b(?:const|let|var)\s+({_IDENT})\s*=\s*(?:await\s+)?)?(?<![\w$])([\w$.]*)\.\s*define\s*\(")
_TYPES_RE = re.compile(r"(?<![\w$.])(?:DataTypes?|Sequelize)\b")
_ASSOCIATION_RE = re.compile(rf"((?:{_IDENT}\s*\.\s*)*{_IDENT})\s*\.\s*(belongsToMany|belongsTo|hasMany|hasOne)\s*\(")
_IMPORT_RE = re.compile(r"\bimport\s+(?:type\s+)?([^;]*?)\s+from\s+(['\"])([^'\"]+)\2")
_REQUIRE_RE = re.compile(rf"\b(?:const|let|var)\s+(\{{[^}}]*\}}|{_IDENT})\s*=\s*require\s*\(\s*(['\"])([^'\"]+)\2\s*\)")
_EXPORT_LIST_RE = re.compile(r"\bexport\s*\{([^}]*)\}")
_EXPORT_DEFAULT_RE = re.compile(rf"\bexport\s+default\s+(?:class\s+)?({_IDENT})")
_MODULE_EXPORTS_RE = re.compile(rf"\bmodule\.exports\s*=\s*({_IDENT})\b")
_RELEVANT_RE = re.compile(r"sequelize|\.init\s*\(|\.define\s*\(|\.(?:belongsTo|hasMany|hasOne|belongsToMany)\s*\(")


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------

_UNCOUNTABLE = (
    "equipment", "information", "rice", "money", "species", "series", "fish", "sheep", "moose",
    "deer", "news", "data", "feedback", "jeans", "police",
)
_IRREGULAR = {
    "person": "people", "man": "men", "woman": "women", "child": "children", "sex": "sexes",
    "move": "moves", "foot": "feet", "tooth": "teeth", "goose": "geese", "mouse": "mice",
}
# The rules of the ``inflection`` package Sequelize pluralizes with, most
# specific first.
_PLURAL_RULES = [
    (r"(quiz)$", r"\1zes"), (r"^(ox)$", r"\1en"), (r"([ml])ouse$", r"\1ice"),
    (r"(matr|vert|ind)(?:ix|ex)$", r"\1ices"), (r"(x|ch|ss|sh)$", r"\1es"), (r"([^aeiouy]|qu)y$", r"\1ies"),
    (r"(hive)$", r"\1s"), (r"([lr])f$", r"\1ves"), (r"([^f])fe$", r"\1ves"), (r"sis$", "ses"),
    (r"([ti])um$", r"\1a"), (r"(buffal|tomat|potat|ech|her|vet)o$", r"\1oes"), (r"(bu)s$", r"\1ses"),
    (r"(alias|status)$", r"\1es"), (r"(octop|vir)us$", r"\1i"), (r"^(ax|test)is$", r"\1es"), (r"s$", "s"),
]


def pluralize(word: str) -> str:
    """Sequelize's plural of a model name: ``User`` -> ``Users``."""
    lower = word.lower()
    for single, plural in _IRREGULAR.items():
        if lower.endswith(single):
            start = len(word) - len(single)
            if start == 0 or not word[start - 1].isalpha() or word[start].isupper():
                return word[:start] + word[start] + plural[1:]
    if lower.endswith(_UNCOUNTABLE):
        return word
    for pattern, replacement in _PLURAL_RULES:
        if re.search(pattern, word, re.I):
            return re.sub(pattern, replacement, word, count=1, flags=re.I)
    return word + "s"


def _snake(name: str) -> str:
    """Sequelize's ``underscore``: ``userId`` -> ``user_id``."""
    name = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    return re.sub(r"([a-z\d])([A-Z])", r"\1_\2", name).replace("-", "_").lower()


def _camelize(name: str) -> str:
    """Sequelize's ``Utils.camelize``: ``User_id`` -> ``UserId``."""
    return re.sub(r"_(.)", lambda m: m.group(1).upper(), name)


def _type(raw: str) -> str:
    """``DataTypes.STRING(64)`` -> ``STRING(64)``."""
    raw = re.sub(r"\b(?:Sequelize\.)?DataTypes?\.|\bSequelize\.", "", raw.strip())
    raw = re.sub(r"\s+", " ", raw)
    if raw.startswith("ENUM"):
        return "ENUM"
    return raw if len(raw) <= 60 else raw.split("(", 1)[0]


def _on_delete(raw: str | None) -> str | None:
    literal = _string(raw or "")
    return _ON_DELETE.get(literal.upper()) if literal else None


def _bool(raw: str | None) -> bool | None:
    return {"true": True, "false": False}.get((raw or "").strip())


def _default(raw: str | None) -> str | None:
    """A default as written, or the SQL of ``Sequelize.fn("now")`` / ``literal``."""
    if raw is None:
        return None
    raw = raw.strip()
    m = re.fullmatch(r"(?:Sequelize\.)?(fn|literal)\s*\(\s*(['\"])(.*)\2\s*\)", raw, re.S)
    if m:
        return f"{m.group(3)}()" if m.group(1) == "fn" else m.group(3)
    return re.sub(r"\b(?:Sequelize\.)?DataTypes?\.", "", raw)


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


@dataclass
class _Attr:
    name: str
    field: str
    type: str
    line: int
    allow_null: bool | None = None
    primary: bool = False
    unique: bool = False
    default: str | None = None
    references: str | None = None
    """Model or table the attribute's own ``references`` names."""
    references_key: str | None = None
    on_delete: str | None = None
    declared: bool = True
    stamp: str | None = None
    """``CreatedAt``, ``UpdatedAt`` or ``DeletedAt`` for a decorated timestamp."""
    inherited_from: str | None = None
    field_given: bool = False
    """``field`` was written, so ``underscored`` leaves the column alone."""


@dataclass
class _Model:
    name: str
    path: Path
    line: int
    options: dict[str, str]
    attrs: dict[str, _Attr] = field(default_factory=dict)
    base: str | None = None
    names: set[str] = field(default_factory=set)
    """Identifiers that refer to the model: its class, aliases, variables."""
    foreign_keys: dict[str, str] = field(default_factory=dict)
    """The model's own ``@ForeignKey(() => Target)`` attributes: attribute -> target identifier."""
    abstract: bool = False
    decorated: bool = False
    """A sequelize-typescript class, whose options its subclasses inherit."""

    @property
    def model_name(self) -> str:
        return _string(self.options.get("modelName", "")) or self.name

    @property
    def underscored(self) -> bool:
        return bool(_bool(self.options.get("underscored")))

    @property
    def table(self) -> str:
        explicit = _string(self.options.get("tableName", ""))
        if explicit:
            return explicit
        if _bool(self.options.get("freezeTableName")):
            return self.model_name
        # ``Utils.underscoredIf(Utils.pluralize(name), underscored)``.
        plural = pluralize(self.model_name)
        return _snake(plural) if self.underscored else plural

    def primary(self) -> list[_Attr]:
        return [a for a in self.attrs.values() if a.primary]

    def key_name(self) -> str:
        keys = self.primary()
        return keys[0].name if keys else "id"


@dataclass
class _Association:
    kind: str
    source: str
    target: str
    options: dict[str, str]
    """Raw texts; ``foreignKey`` may be a string literal or an object."""
    line: int
    path: Path
    through: str | None = None
    decorated: bool = False
    """Made by a sequelize-typescript decorator (``@BelongsTo``), which reads ``@ForeignKey``."""


@dataclass
class _File:
    path: Path
    source: _Source
    imports: dict[str, tuple[str, str]]
    exports: dict[str, str]
    """Exported name -> local name."""
    models: list[_Model]
    associations: list[_Association]


def _options(src: _Source, span: tuple[int, int] | None) -> dict[str, str]:
    """Raw texts of the object literal at ``span``."""
    if span is None:
        return {}
    return {k: src.raw(v) for k, v in (src.obj(span) or {}).items()}


def _imports(text: str) -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    for m in _IMPORT_RE.finditer(text):
        clause, module = m.group(1), m.group(3)
        named = re.search(r"\{([^}]*)\}", clause)
        for part in named.group(1).split(",") if named else []:
            part = re.sub(r"^\s*type\s+", "", part).strip()
            if part:
                imported, _, local = part.partition(" as ")
                out[(local or imported).strip()] = (module, imported.strip())
        default = re.match(rf"\s*({_IDENT})\s*(?:,|$)", clause)
        if default:
            out[default.group(1)] = (module, "default")
        star = re.search(rf"\*\s+as\s+({_IDENT})", clause)
        if star:
            out[star.group(1)] = (module, "*")
    for m in _REQUIRE_RE.finditer(text):
        target, module = m.group(1), m.group(3)
        if target.startswith("{"):
            for part in target.strip("{}").split(","):
                imported, _, local = part.partition(":")
                if imported.strip():
                    out[(local or imported).strip()] = (module, imported.strip())
        else:
            out[target] = (module, "default")
    return out


_REEXPORT_RE = re.compile(r"""\bexport\s*(?:type\s*)?(?:\{([^}]*)\}|\*)\s*from\s*['"]([^'"]+)['"]""")


def _reexports(text: str) -> list[tuple[dict[str, str] | None, str]]:
    """A barrel's ``export { A as B } from "./m"`` ({"B": "A"}) and
    ``export * from "./m"`` (``None``), outside comments."""
    code = re.sub(r"//[^\n]*|/\*.*?\*/", " ", text, flags=re.S)
    out: list[tuple[dict[str, str] | None, str]] = []
    for m in _REEXPORT_RE.finditer(code):
        if m.group(1) is None:
            out.append((None, m.group(2)))
            continue
        names: dict[str, str] = {}
        for part in m.group(1).split(","):
            original, _, exported = part.strip().partition(" as ")
            if original.strip():
                names[(exported or original).strip()] = original.strip()
        out.append((names, m.group(2)))
    return out


def _exports(code: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _EXPORT_LIST_RE.finditer(code):
        for part in m.group(1).split(","):
            local, _, exported = part.strip().partition(" as ")
            if local.strip():
                out[(exported or local).strip()] = local.strip()
    for regex in (_EXPORT_DEFAULT_RE, _MODULE_EXPORTS_RE):
        found = regex.search(code)
        if found:
            out["default"] = found.group(1)
    return out


def _attribute(src: _Source, name: str, span: tuple[int, int], line: int) -> _Attr:
    """An attribute of ``init`` / ``define``: ``DataTypes.X`` or its options."""
    options = _options(src, span)
    if not options:
        return _Attr(name, name, _type(src.raw(span)), line)
    references = None
    references_key = None
    if "references" in options:
        ref = _options(src, (src.obj(span) or {}).get("references"))
        model = ref.get("model") or options["references"]
        references = _string(model) or re.sub(r"\s+", "", model).rsplit(".", 1)[-1]
        references_key = _string(ref.get("key", "")) or None
    unique = options.get("unique")
    given = _string(options.get("field", ""))
    return _Attr(
        name=name,
        field=given or name,
        field_given=bool(given),
        type=_type(options.get("type", "")) or "unknown",
        line=line,
        allow_null=_bool(options.get("allowNull")),
        primary=bool(_bool(options.get("primaryKey"))),
        unique=bool(_bool(unique)) or (unique is not None and _string(unique) is not None),
        default=_default(options.get("defaultValue")),
        references=references,
        references_key=references_key,
        on_delete=_on_delete(options.get("onDelete")),
    )


def _decorated_attribute(src: _Source, member: _Member, kinds: dict[str | None, _Decorator]) -> _Attr:
    """An attribute of a sequelize-typescript class."""
    column = kinds.get("Column")
    attr = _Attr(member.name, member.name, "", member.line)
    if column is not None and column.args:
        span = column.args[0]
        if src.obj(span) is not None:
            attr = _attribute(src, member.name, span, member.line)
            if attr.type == "unknown":
                attr.type = ""
        else:
            attr.type = _type(src.raw(span))
    stamp = next((s for s in _STAMPS if s in kinds), None)
    if not attr.type:
        ts = re.sub(r"\s*\|\s*(?:null|undefined)\b", "", member.ts_type).strip()
        attr.type = "DATE" if stamp else _TS_TYPES.get(ts, ts or "unknown")
    attr.stamp = stamp
    if "PrimaryKey" in kinds:
        attr.primary = True
    if "AllowNull" in kinds:
        args = kinds["AllowNull"].args
        attr.allow_null = _bool(src.raw(args[0])) if args else True
    if "Unique" in kinds:
        attr.unique = True
    default = kinds.get("Default")
    if default is not None and default.args:
        attr.default = _default(src.raw(default.args[0]))
    return attr


_DOTTED = rf"{_IDENT}(?:\.{_IDENT})*"


def _sequelize_define(receiver: str, attributes: str, imports: dict[str, tuple[str, str]]) -> bool:
    """Whether ``receiver.define(name, attributes)`` is Sequelize's: the
    receiver is a Sequelize instance by name, or the attributes use its data
    types, so that ``featureRegistry.define("Checkout", { enabled: true })``
    is not taken for a model."""
    if "sequelize" in receiver.lower() or _TYPES_RE.search(attributes):
        return True
    names = [local for local, (module, _) in imports.items() if _PACKAGE_RE.match(module)]
    return any(re.search(rf"(?<![\w$.]){re.escape(n)}\b", attributes) for n in names)


def _arrow_target(raw: str) -> str | None:
    """``() => User`` -> ``User``."""
    m = re.match(rf"^\(?\s*(?:{_IDENT})?\s*\)?\s*=>\s*\(?\s*((?:{_IDENT}\.)*{_IDENT})", raw.strip())
    return m.group(1).rsplit(".", 1)[-1] if m else None


def _enclosing_class(code: str, offset: int) -> str | None:
    """The class whose body holds ``offset`` (``static associate()`` uses ``this``)."""
    best = None
    for m in _CLASS_RE.finditer(code, 0, offset):
        brace = code.find("{", m.end())
        if 0 <= brace < offset and _close(code, brace) > offset:
            best = m.group(1)
    return best


def _parse_file(path: Path, text: str) -> _File:
    src = _Source(path, text)
    code = src.code
    depths = _depths(code)
    imports = _imports(text)
    exports = _exports(code)
    decorators = {local: name for local, (module, name) in imports.items() if module == _DECORATOR_PACKAGE}
    models: list[_Model] = []
    associations: list[_Association] = []

    # sequelize-typescript classes, and the base classes they extend.
    ends = {d.end: d for d in _decorators(src, 0, len(code))}
    for m in _CLASS_RE.finditer(code):
        if depths[m.start()] != 0:
            continue
        cls = _class_at(src, depths, m, ends)
        if cls is None:
            continue
        table = next((d for d in cls.decorators if decorators.get(d.name) == "Table"), None)
        columns = any(
            decorators.get(d.name) in ("Column", *_STAMPS) for member in cls.members for d in member.decorators
        )
        if table is None and not columns:
            continue
        # ``@CreatedAt``, ``@UpdatedAt`` and ``@DeletedAt`` only set options
        # (``createdAt: "<property>"``), which ``@Table``'s own override.
        stamped: dict[str, str] = {}
        for member in cls.members:
            for dec in member.decorators:
                stamp = decorators.get(dec.name)
                if stamp in _STAMPS:
                    stamped[stamp[0].lower() + stamp[1:]] = json.dumps(member.name)
                    stamped["timestamps"] = "true"
                    if stamp == "DeletedAt":
                        stamped["paranoid"] = "true"
        options = {**stamped, **(_options(src, table.args[0]) if table is not None and table.args else {})}
        model = _Model(cls.name, path, cls.line, options, base=cls.base, names={cls.name}, abstract=table is None,
                       decorated=True)
        for member in cls.members:
            kinds: dict[str | None, _Decorator] = {decorators.get(d.name): d for d in member.decorators}
            if "Column" in kinds:
                model.attrs[member.name] = _decorated_attribute(src, member, kinds)
            fk = kinds.get("ForeignKey")
            if fk is not None and fk.args:
                target = _arrow_target(src.raw(fk.args[0]))
                if target:
                    model.foreign_keys[member.name] = target
            for decorator, kind in _ASSOCIATION_DECORATORS.items():
                d = kinds.get(decorator)
                target = _arrow_target(src.raw(d.args[0])) if d is not None and d.args else None
                if d is None or not target:
                    continue
                assoc_options: dict[str, str] = {"as": json.dumps(member.name)}
                through = None
                rest = d.args[1:]
                # ``@BelongsToMany(() => Tag, () => VideoTag)``, or the through
                # model in the options.
                if kind == "belongsToMany" and rest and src.obj(rest[0]) is None:
                    through = _arrow_target(src.raw(rest[0])) or _string(src.raw(rest[0]))
                    rest = rest[1:]
                # Strings are keys by position: ``foreignKey``, then (for
                # ``@BelongsToMany``) ``otherKey``.
                positional = iter(("foreignKey", "otherKey") if kind == "belongsToMany" else ("foreignKey",))
                for span in rest:
                    raw = src.raw(span)
                    if _string(raw) is not None:
                        option = next(positional, None)
                        if option is not None:
                            assoc_options[option] = raw
                    else:
                        assoc_options.update(_options(src, span))
                if through is None and "through" in assoc_options:
                    through = _arrow_target(assoc_options["through"]) or _string(assoc_options["through"])
                associations.append(
                    _Association(kind, cls.name, target, assoc_options, member.line, path, through, decorated=True)
                )
        models.append(model)

    # Model.init({...}, { sequelize, ... })
    for m in _INIT_RE.finditer(code):
        paren = m.end() - 1
        args = _split(code, paren + 1, _close(code, paren))
        if len(args) < 2 or src.obj(args[0]) is None:
            continue
        options = _options(src, args[1])
        if not any(k in options for k in ("sequelize", "tableName", "modelName")):
            continue
        model = _Model(m.group(1), path, src.line(m.start()), options, names={m.group(1)})
        for name, value in (src.obj(args[0]) or {}).items():
            if not name.startswith("..."):
                model.attrs[name] = _attribute(src, name, value, src.line(value[0]))
        models.append(model)

    # sequelize.define("Name", {...}, {...})
    for m in _DEFINE_RE.finditer(code):
        paren = code.index("(", m.end() - 1)
        args = _split(code, paren + 1, _close(code, paren))
        defined = _string(src.raw(args[0])) if args else None
        if not defined or len(args) < 2 or src.obj(args[1]) is None:
            continue
        if not _sequelize_define(m.group(2), src.raw(args[1]), imports):
            continue
        options = _options(src, args[2]) if len(args) > 2 else {}
        options.setdefault("modelName", json.dumps(defined))
        aliases = {defined, *([m.group(1)] if m.group(1) else [])}
        model = _Model(defined, path, src.line(m.start()), options, names=aliases)
        for attr_name, value in (src.obj(args[1]) or {}).items():
            if not attr_name.startswith("..."):
                model.attrs[attr_name] = _attribute(src, attr_name, value, src.line(value[0]))
        models.append(model)

    # A.belongsTo(B, {...}) and the like.
    for m in _ASSOCIATION_RE.finditer(code):
        paren = m.end() - 1
        args = _split(code, paren + 1, _close(code, paren))
        if not args:
            continue
        # ``billing.User`` keeps its qualifier, so that it can be followed
        # through ``import * as billing``.
        source = re.sub(r"\s+", "", m.group(1))
        if source == "this":
            source = _enclosing_class(code, m.start()) or ""
        target = re.sub(r"\s+", "", src.raw(args[0]))
        if not re.fullmatch(_DOTTED, source) or not re.fullmatch(_DOTTED, target):
            continue
        options = _options(src, args[1]) if len(args) > 1 else {}
        through = None
        if m.group(2) == "belongsToMany" and "through" in options:
            raw = options["through"]
            if raw.startswith("{"):
                raw = _options(src, (src.obj(args[1]) or {}).get("through")).get("model", raw)
            through = _string(raw) or re.sub(r"\s+", "", raw).rsplit(".", 1)[-1]
        associations.append(_Association(m.group(2), source, target, options, src.line(m.start()), path, through))
    return _File(path, src, imports, exports, models, associations)


# ---------------------------------------------------------------------------
# Project
# ---------------------------------------------------------------------------


class _Project:
    def __init__(self, files: list[_File], root: Path, packages: Sequence[Path] = (),
                 reexports: dict[Path, list[tuple[dict[str, str] | None, str]]] | None = None) -> None:
        self.files = files
        self.root = root
        self.packages = sorted(packages, key=lambda p: len(p.parts), reverse=True)
        self.reexports = reexports or {}
        """``export { A as B } from "./m"`` -> ({"B": "A"}, "./m"); ``None`` for ``export *``."""
        self.by_path = {f.path: f for f in files}
        self.models = [m for f in files for m in f.models]
        self.by_name: dict[str, list[_Model]] = {}
        for f in files:
            for model in f.models:
                for exported, local in f.exports.items():
                    if local in model.names and exported != "default":
                        model.names.add(exported)
                for name in model.names | {model.model_name}:
                    self.by_name.setdefault(name, []).append(model)

    def package_of(self, path: Path) -> Path | None:
        return next((p for p in self.packages if path.is_relative_to(p)), None)

    def _module_path(self, origin: Path, module: str) -> Path | None:
        if not module.startswith("."):
            return None
        base = Path(os.path.normpath(origin.parent / module))
        stem = base.with_suffix("") if base.suffix in _SOURCE_SUFFIXES else base
        candidates = [stem.with_name(stem.name + s) for s in _SOURCE_SUFFIXES]
        candidates += [stem / f"index{s}" for s in _SOURCE_SUFFIXES]
        known = self.by_path.keys() | self.reexports.keys()
        return next((c for c in candidates if c in known), None)

    def exported(self, path: Path, name: str, seen: set[tuple[Path, str]] | None = None) -> _Model | None:
        """The model a module exports as ``name``, followed through
        ``export { ... } from`` and ``export * from`` barrels."""
        stack = [(path, name)]
        seen = set() if seen is None else seen
        while stack:
            here, wanted = stack.pop()
            if (here, wanted) in seen:
                continue
            seen.add((here, wanted))
            f = self.by_path.get(here)
            if f is not None:
                local = f.exports.get(wanted, wanted)
                hit = next((m for m in f.models if local in m.names), None)
                if hit is not None:
                    return hit
            for names, module in reversed(self.reexports.get(here, [])):
                target = self._module_path(here, module)
                if target is None:
                    continue
                if names is None:
                    stack.append((target, wanted))
                elif wanted in names:
                    stack.append((target, names[wanted]))
        return None

    def resolve(self, f: _File, name: str) -> _Model | None:
        """The model ``name`` refers to in file ``f``: a qualified one
        (``billing.User``) through the import of its namespace, then by its
        last part."""
        if "." in name:
            head, last = name.split(".", 1)[0], name.rsplit(".", 1)[-1]
            binding = f.imports.get(head)
            namespace = (
                self._module_path(f.path, binding[0]) if binding and binding[1] in ("*", "default") else None
            )
            if namespace is not None:
                # The module, or what a barrel (``billing/index.ts``) re-exports.
                hit = self.exported(namespace, last)
                if hit is None:
                    # A barrel that sets up its models some other way: a
                    # model of that name below its directory.
                    below = [
                        m for m in self.by_name.get(last, [])
                        if m.path.is_relative_to(namespace.parent) and not m.abstract
                    ]
                    hit = sorted(below, key=lambda m: str(m.path))[0] if below else None
                if hit is not None:
                    return hit
            name = last
        for model in f.models:
            if name in model.names:
                return model
        if name in f.imports:
            module, imported = f.imports[name]
            # The module, or what a barrel it names re-exports.
            target = self._module_path(f.path, module)
            if target is not None:
                hit = self.exported(target, imported)
                if hit is not None:
                    return hit
            if imported not in ("default", "*"):
                name = imported
        found = self.by_name.get(name, [])
        # A name with no import to follow (``models.Role`` in ``associate``)
        # is looked for in the file's own package first.
        package = self.package_of(f.path)
        own = [m for m in found if self.package_of(m.path) == package]
        candidates = own or found
        concrete = [m for m in candidates if not m.abstract]
        return sorted(concrete or candidates, key=lambda m: str(m.path))[0] if candidates else None

    def file_of(self, model: _Model) -> _File:
        return self.by_path[model.path]


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


def _complete(project: _Project, model: _Model) -> None:
    """Inherited attributes, then the ones Sequelize adds: ``id`` and the
    timestamps."""
    if model.base:
        own = dict(model.attrs)
        inherited: dict[str, _Attr] = {}
        seen = {id(model)}
        base = project.resolve(project.file_of(model), model.base)
        while base is not None and id(base) not in seen:
            seen.add(id(base))
            for name, attr in base.attrs.items():
                # Only what the base declares; ``id`` and the timestamps are added below.
                # The declaration, not the base's column: the model's own
                # ``underscored`` names it below.
                if attr.declared and name not in own and name not in inherited:
                    inherited[name] = _Attr(**{
                        **attr.__dict__, "inherited_from": base.name,
                        "field": attr.field if attr.field_given else attr.name,
                    })
            # sequelize-typescript merges a base's options into its
            # subclass's, which override them (``@Table({ updatedAt: false })``).
            if model.decorated and base.decorated:
                for option in _INHERITED_OPTIONS:
                    if option in base.options:
                        model.options.setdefault(option, base.options[option])
            base = project.resolve(project.file_of(base), base.base) if base.base else None
        model.attrs = {**inherited, **own}
    for attr in model.attrs.values():
        if not attr.field_given:
            attr.field = _column(model, attr.name)
    if model.abstract:
        return
    if not model.primary():
        model.attrs = {"id": _Attr("id", "id", "INTEGER", model.line, allow_null=False, primary=True,
                                   declared=False), **model.attrs}
    _timestamps(model, model.options, model.line)


def _column(model: _Model, name: str) -> str:
    """The column of an attribute with no ``field``."""
    return _snake(name) if model.underscored else name


def _timestamps(model: _Model, options: dict[str, str], line: int) -> None:
    """``createdAt`` / ``updatedAt`` (and ``deletedAt`` when paranoid), under
    the attribute names the options give, added when the model doesn't
    declare them."""
    if _bool(options.get("timestamps")) is False:
        return
    stamps = ["createdAt", "updatedAt"] + (["deletedAt"] if _bool(options.get("paranoid")) else [])
    for key in stamps:
        raw = options.get(key)
        if _bool(raw) is False:
            continue
        name = _string(raw or "") or key
        if name in model.attrs:
            continue
        model.attrs[name] = _Attr(
            name, _column(model, name), "DATE", line, allow_null=key == "deletedAt", declared=False,
        )


@dataclass
class _GivenKey:
    """What a ``foreignKey`` / ``otherKey`` option says: ``"userId"``, or
    ``{ name: "userId", field: "user_fk", allowNull: false }``."""

    name: str | None = None
    """The attribute (``name`` or ``fieldName``); Sequelize's default when ``None``."""
    field: str | None = None
    """Its column, when ``field`` gives one."""
    allow_null: bool | None = None


def _given_key(raw: str | None) -> _GivenKey:
    if not raw:
        return _GivenKey()
    literal = _string(raw)
    if literal:
        return _GivenKey(literal)
    obj = dict(re.findall(rf"['\"]?({_IDENT})['\"]?\s*:\s*([^,}}]+)", raw))
    return _GivenKey(
        _string(obj.get("name", "")) or _string(obj.get("fieldName", "")) or None,
        _string(obj.get("field", "")) or None,
        _bool(obj.get("allowNull")),
    )


def _key_attribute(project: _Project, assoc: _Association, holder: _Model, other: _Model) -> _GivenKey:
    """The attribute an association keys on, with the column and the
    ``allowNull`` its ``foreignKey`` object gives. ``holder`` has the key,
    ``other`` is the model it points at. The default name is made from the
    primary key even when ``targetKey`` / ``sourceKey`` names another one."""
    key = other.key_name()
    given = _given_key(assoc.options.get("foreignKey"))
    if given.name:
        return given
    pointing = _pointing(project, assoc, holder, other)
    if pointing:
        given.name = pointing
    elif assoc.kind == "belongsTo":
        alias = _string(assoc.options.get("as", "")) or other.model_name
        given.name = _camelize(f"{alias}_{key}")
    elif assoc.kind == "hasOne":
        # ``singularize(as || source.name)`` (has-one.js): ``billingProfileId``.
        given.name = _camelize(f"{_singular_alias(assoc.options.get('as')) or other.model_name}_{key}")
    else:
        given.name = _camelize(f"{other.model_name}_{key}")
    return given


def _extends(project: _Project, model: _Model, target: _Model | None) -> bool:
    """``model`` is ``target`` or a subclass of it, as sequelize-typescript
    matches a ``@ForeignKey`` to an association."""
    seen: set[int] = set()
    current: _Model | None = model
    while current is not None and id(current) not in seen:
        if current is target:
            return True
        seen.add(id(current))
        current = project.resolve(project.file_of(current), current.base) if current.base else None
    return False


def _pointing(project: _Project, assoc: _Association, holder: _Model, other: _Model) -> str | None:
    """The attribute sequelize-typescript keys a decorator association on:
    ``holder``'s first ``@ForeignKey`` whose target is ``other`` or a base of
    it. The declarations are in the order it keeps them: a base's first
    (it copies the inherited list and appends), an attribute a subclass
    declares again listed twice, each target read in the file that declares
    it. ``A.belongsTo(B)`` called directly is plain Sequelize, which never
    reads them."""
    if not assoc.decorated:
        return None
    chain: list[_Model] = []
    current: _Model | None = holder
    while current is not None and all(current is not m for m in chain):
        chain.append(current)
        current = project.resolve(project.file_of(current), current.base) if current.base else None
    for level in reversed(chain):
        f = project.file_of(level)
        for attr, target in level.foreign_keys.items():
            if _extends(project, other, project.resolve(f, target)):
                return attr
    return None


@dataclass
class _Key:
    holder: _Model
    attr: str
    target: _Model
    line: int
    allow_null: bool | None = None
    rules: list[tuple[str, str | None, bool]] = field(default_factory=list)
    """(association kind, its onDelete, whether it adds default constraints)."""
    own: str | None = None
    """The attribute's own ``onDelete``, which wins."""
    forced: bool = False
    """An association's ``onUpdate`` or ``foreignKeyConstraint`` makes the
    constraint even with ``constraints: false``."""
    own_reference: bool = False
    """Whether the attribute itself declares ``references``."""
    field: str | None = None
    """The column a ``foreignKey`` object's ``field`` gives the key."""
    ref: str | None = None
    """The attribute of ``target`` it points at: ``targetKey`` / ``sourceKey``,
    else the primary key."""
    declared_null: bool | None = None
    """A declared attribute's own ``allowNull``, before ``foreignKey``'s fills it."""


def _policy(key: _Key, attr: _Attr) -> str | None:
    """What the database does on delete, as Sequelize creates the key."""
    if key.own is not None:
        return key.own
    # For direct associations, Sequelize v5/v6 skips the defaults when
    # constraints is false, but still passes an explicit onDelete to its
    # foreign-key helper. Join-table associations skip both.
    for kind, on_delete, constraints in key.rules:
        if on_delete and (constraints or kind != "belongsToMany"):
            return on_delete
    if not any(constraints for _, _, constraints in key.rules):
        # The attribute's own ``references``, or an association's ``onUpdate``
        # or ``foreignKeyConstraint``, still makes the constraint, with no
        # delete action: the database's NO ACTION.
        return "NO_ACTION" if key.own_reference or key.forced else None
    # A declared attribute is nullable only with ``allowNull: true``; one the
    # association adds is nullable unless its ``foreignKey`` says otherwise.
    nullable = key.declared_null is True if attr.declared else attr.allow_null is not False
    if nullable:
        return "SET_NULL"
    return "NO_ACTION" if any(kind == "belongsTo" for kind, _, _ in key.rules) else "CASCADE"


def _row(attr: _Attr) -> ParsedField:
    nullable = attr.allow_null is not False and not attr.primary
    parts = [] if nullable else ["NOT NULL"]
    if attr.unique:
        parts.append("UNIQUE")
    if attr.default is not None:
        parts.append(f"DEFAULT {attr.default}")
    row = ParsedField(
        name=attr.field,
        type=attr.type,
        args=" ".join(parts),
        is_relation=False,
        line_number=attr.line,
        nullable=nullable,
        primary_key=attr.primary,
    )
    row.inherited_from = attr.inherited_from
    return row


def _model_names(project: _Project, concrete: list[_Model]) -> dict[int, str]:
    """Each model's name in the app: its class (or ``define``) name, with its
    path in front when two share one, and a number after that when even
    those are the same (``a-b/User.ts`` and ``a_b/User.ts``)."""
    counts: dict[str, int] = {}
    for model in concrete:
        counts[model.name] = counts.get(model.name, 0) + 1
    names: dict[int, str] = {}
    seen: set[str] = set()
    for model in concrete:
        name = model.name
        if counts[name] > 1:
            rel = model.path.relative_to(project.root).with_suffix("").as_posix()
            name = re.sub(r"\W+", "_", f"{rel}_{name}").strip("_")
        unique, number = name, 2
        while unique in seen:
            unique = f"{name}_{number}"
            number += 1
        seen.add(unique)
        names[id(model)] = unique
    return names


def _referenced(k: _Key, attr: _Attr | None) -> tuple[str | None, _Attr | None]:
    """The attribute of ``k.target`` a key points at: the one its own
    ``references`` names, else ``targetKey`` / ``sourceKey``, else the
    primary key; with its name when the model doesn't have it."""
    keys = k.target.primary()
    name = (attr.references_key if attr else None) or k.ref or (keys[0].name if keys else None)
    if name is None:
        return None, None
    hit = k.target.attrs.get(name) or next((a for a in k.target.attrs.values() if a.field == name), None)
    return name, hit


def build_models(project: _Project, app_name: str) -> list[ParsedModel]:
    for model in project.models:
        _complete(project, model)
    # Listed under the class (or ``define``) name; ``modelName`` names the
    # table and the default keys.
    concrete = [m for m in project.models if not m.abstract]
    names = _model_names(project, concrete)

    keys: dict[tuple[int, str], _Key] = {}
    relationships: dict[int, list[ParsedRelationship]] = {}
    junctions: list[tuple[_Model, _Model, _Association]] = []
    through_keys: dict[int, tuple[_Model, list[str]]] = {}

    def key(holder: _Model, attr: str, target: _Model, line: int) -> _Key:
        return keys.setdefault((id(holder), attr), _Key(holder, attr, target, line))

    # Every belongsToMany with its models, to find the other side of a pair.
    many: list[tuple[_File, _Association, _Model | None, _Model | None, _Model | None]] = [
        (f, a, project.resolve(f, a.source), project.resolve(f, a.target),
         project.resolve(f, a.through) if a.through else None)
        for f in project.files for a in f.associations if a.kind == "belongsToMany"
    ]

    for f in project.files:
        for assoc in f.associations:
            source = project.resolve(f, assoc.source)
            target = project.resolve(f, assoc.target)
            if source is None or target is None or id(source) not in names or id(target) not in names:
                continue
            relationships.setdefault(id(source), []).append(
                ParsedRelationship(
                    name=_string(assoc.options.get("as", "")) or names[id(target)],
                    target=names[id(target)],
                    line_number=assoc.line,
                    lazy=None,
                    collection=assoc.kind in ("hasMany", "belongsToMany"),
                )
            )
            constraints = _bool(assoc.options.get("constraints")) is not False
            on_delete = _on_delete(assoc.options.get("onDelete"))
            if assoc.kind == "belongsTo":
                given = _key_attribute(project, assoc, source, target)
                k = key(source, given.name or "", target, assoc.line)
                k.ref = k.ref or _string(assoc.options.get("targetKey", "")) or None
            elif assoc.kind in ("hasMany", "hasOne"):
                given = _key_attribute(project, assoc, target, source)
                k = key(target, given.name or "", source, assoc.line)
                k.ref = k.ref or _string(assoc.options.get("sourceKey", "")) or None
            else:
                through = project.resolve(f, assoc.through) if assoc.through else None
                if through is None or id(through) not in names:
                    if assoc.through:
                        junctions.append((source, target, assoc))
                    continue
                # The other side of a pair through the same model: an omitted
                # otherKey is its foreignKey (``paired`` in belongs-to-many.js).
                paired = next((p[1] for p in many if p[1] is not assoc and p[2] is target and p[3] is source
                               and p[4] is through), None)
                sides: list[tuple[str, _Model, _GivenKey, str | None]] = []
                for option, other, ref_option in (("foreignKey", source, "sourceKey"), ("otherKey", target, "targetKey")):
                    given = _given_key(assoc.options.get(option))
                    ref = _string(assoc.options.get(ref_option, "")) or None
                    if option == "otherKey" and not given.name and paired is not None:
                        # The pair's source is this target, and its target this source.
                        name = _through_key(project, paired, target, source, through, "foreignKey")
                    else:
                        name = _through_key(project, assoc, source, target, through, option)
                    sides.append((name, other, given, ref))
                for name, other, given, ref in sides:
                    k = key(through, name, other, assoc.line)
                    k.field = k.field or given.field
                    k.ref = k.ref or ref
                    if k.allow_null is None:
                        k.allow_null = given.allow_null
                    k.rules.append(("belongsToMany", on_delete or "CASCADE", constraints))
                through_keys.setdefault(id(through), (through, []))[1].extend(s[0] for s in sides)
                continue
            k.rules.append((assoc.kind, on_delete, constraints))
            if _string(assoc.options.get("onUpdate", "")) or _bool(assoc.options.get("foreignKeyConstraint")) is True:
                k.forced = True
            k.field = k.field or given.field
            if k.allow_null is None:
                k.allow_null = given.allow_null

    # An attribute's own ``references`` makes a key too, and its delete policy wins.
    for model in concrete:
        for attr in model.attrs.values():
            if not attr.references:
                continue
            target = project.resolve(project.file_of(model), attr.references) or next(
                (m for m in concrete if m.table == attr.references), None
            )
            if target is not None and id(target) in names:
                k = key(model, attr.name, target, attr.line)
                k.target = target
                k.own_reference = True
                if attr.on_delete is not None:
                    k.own = attr.on_delete

    def materialize(k: _Key) -> None:
        """Add the key when the model doesn't declare it, with the type of the
        attribute it points at; a declared one takes the ``allowNull`` of
        ``foreignKey`` when it has none (the delete policy was already set
        from the declaration, as Sequelize sets it before merging)."""
        holder = k.holder
        attr = holder.attrs.get(k.attr)
        if attr is None:
            _, referenced = _referenced(k, None)
            holder.attrs[k.attr] = _Attr(
                k.attr, k.field or _column(holder, k.attr),
                referenced.type if referenced else "INTEGER", k.line,
                allow_null=k.allow_null, declared=False, field_given=bool(k.field),
            )
            return
        k.declared_null = attr.allow_null
        # A join key is overwritten by ``foreignKey``'s options
        # (``Object.assign`` in belongs-to-many.js); any other only filled in.
        joins = any(kind == "belongsToMany" for kind, _, _ in k.rules)
        if k.allow_null is not None and (joins or attr.allow_null is None):
            attr.allow_null = k.allow_null

    # The join keys come first: a through model whose primary key Sequelize
    # generated loses it for them (``belongs-to-many.js``), before any other
    # key is typed by it or added to it.
    joining = [k for k in keys.values() if any(kind == "belongsToMany" for kind, _, _ in k.rules)]
    for k in joining:
        materialize(k)
    for through, key_names in through_keys.values():
        generated = through.primary()
        if not generated or any(a.declared for a in generated):
            continue
        for a in generated:
            if a.name in key_names:
                a.primary = False
            else:
                del through.attrs[a.name]
        for name in key_names:
            through.attrs[name].primary = True
            through.attrs[name].allow_null = False
    for k in keys.values():
        if not any(k is j for j in joining):
            materialize(k)

    out: list[ParsedModel] = []
    for model in concrete:
        parsed = ParsedModel(
            name=names[id(model)],
            app_name=app_name,
            file_path=str(model.path),
            line_number=model.line,
            base_classes=[model.base] if model.base else [],
            meta={},
            orm="sequelize",
            table_name=model.table,
        )
        rows: dict[str, ParsedField] = {}
        for attr in model.attrs.values():
            if re.match(r"(?:new\s+)?VIRTUAL(?:\s*\(|$)", attr.type):
                continue
            rows[attr.name] = _row(attr)
            parsed.fields.append(rows[attr.name])
        primary = model.primary()
        if len(primary) > 1:
            parsed.meta["primaryKey"] = ", ".join(a.field for a in primary)
        for (holder_id, attr_name), k in keys.items():
            if holder_id != id(model) or attr_name not in rows:
                continue
            attr = model.attrs[attr_name]
            row = rows[attr_name]
            row.is_relation = True
            row.related_model = names[id(k.target)]
            # One column of a composite primary key is not unique on its own.
            one = (attr.primary and len(primary) == 1) or attr.unique or (
                bool(k.rules) and all(kind == "hasOne" for kind, _, _ in k.rules)
            )
            row.relation_kind = "OneToOneField" if one else "ForeignKey"
            row.on_delete = _policy(k, attr)
            row.key_columns = (row.name,)
            ref_name, hit = _referenced(k, attr)
            if ref_name:
                row.references = (hit.field if hit else ref_name,)
        parsed.relationships = relationships.get(id(model), [])
        out.append(parsed)

    # ``belongsToMany(..., { through: "name" })`` defines that model once, so
    # the two sides of a pair share one table.
    # Each package has its own connection, so a name is one table per package.
    taken = {m.name for m in out}
    tables: dict[tuple[Path | None, str], ParsedModel] = {}
    defined: dict[tuple[Path | None, str], dict[str, str]] = {}
    """The options each join table was defined with, by its first association."""

    def group(entry: tuple[_Model, _Model, _Association]) -> tuple[Path | None, str]:
        return project.package_of(entry[2].path), entry[2].through or "through"

    for entry in junctions:
        source, target, assoc = entry
        # The other side of a pair: its foreignKey is this side's otherKey.
        pair = next((e for e in junctions if e is not entry and group(e) == group(entry)
                     and e[0] is target and e[1] is source), None)
        options = _through_options(source, assoc)
        if pair is not None:
            # ``paired`` in belongs-to-many.js: an omitted otherKey is the
            # pair's foreignKey, given or derived, and an omitted targetKey
            # its sourceKey.
            if "otherKey" not in assoc.options:
                options["otherKey"] = pair[2].options.get("foreignKey") or json.dumps(
                    _camelize(f"{pair[0].model_name}_{_string(pair[2].options.get('sourceKey', '')) or pair[0].key_name()}")
                )
            if "targetKey" not in assoc.options and "sourceKey" in pair[2].options:
                options["targetKey"] = pair[2].options["sourceKey"]
        if group(entry) not in tables:
            tables[group(entry)] = _junction(group(entry)[1], source, target, assoc, options, names, app_name, taken)
            defined[group(entry)] = options
            out.append(tables[group(entry)])
        _junction_keys(tables[group(entry)], source, target, assoc, options,
                       _bool(defined[group(entry)].get("underscored")) is True, names)
    for junction in tables.values():
        junction.meta["primaryKey"] = ", ".join(f.name for f in junction.fields if f.primary_key)
    return out


def _through_key(project: _Project, assoc: _Association, source: _Model, target: _Model, through: _Model,
                 option: str) -> str:
    """The attribute a ``belongsToMany`` keys its through model on, for its
    ``foreignKey`` or ``otherKey``: the one the options name, else the
    through model's first ``@ForeignKey`` to that side (sequelize-typescript),
    else Sequelize's default."""
    other = source if option == "foreignKey" else target
    given = _given_key(assoc.options.get(option))
    if given.name:
        return given.name
    pointing = _pointing(project, assoc, through, other)
    if pointing:
        return pointing
    ref = _string(assoc.options.get("sourceKey" if option == "foreignKey" else "targetKey", "")) or None
    return _camelize(f"{_key_stem(source, target, assoc, option == 'otherKey')}_{ref or other.key_name()}")


def singularize(word: str) -> str:
    """The singular of a plural ``as``: ``Friends`` -> ``Friend``."""
    lower = word.lower()
    for single, plural in _IRREGULAR.items():
        if lower.endswith(plural):
            start = len(word) - len(plural)
            return word[:start] + word[start] + single[1:]
    if lower.endswith(_UNCOUNTABLE):
        return word
    rules = (
        (r"(quiz)zes$", r"\1"), (r"(alias|status)es$", r"\1"), (r"(bu)ses$", r"\1s"), (r"ies$", "y"),
        (r"(x|ch|ss|sh)es$", r"\1"), (r"([^s])s$", r"\1"),
    )
    for pattern, replacement in rules:
        if re.search(pattern, word, re.I):
            return re.sub(pattern, replacement, word, count=1, flags=re.I)
    return word


def _key_stem(source: _Model, target: _Model, assoc: _Association, other_side: bool) -> str:
    """What a join key's default name starts with: the model name, or for the
    target side of a self association the singular of ``as``
    (``belongs-to-many.js``: ``User`` with ``as: "Friends"`` -> ``FriendId``)."""
    model = target if other_side else source
    singular = _singular_alias(assoc.options.get("as"))
    if other_side and source is target and singular:
        return singular
    return model.model_name


def _singular_alias(raw: str | None) -> str | None:
    """The singular of ``as``: ``"Friends"`` -> ``Friend``; an object ``as``
    is its ``plural``, singularized as belongs-to-many.js does
    (``{ singular: "Pal", plural: "Friends" }`` -> ``Friend``)."""
    if not raw:
        return None
    if raw.lstrip().startswith("{"):
        m = re.search(r"""['"]?plural['"]?\s*:\s*(['"`])([^'"`]+)\1""", raw)
        return singularize(m.group(2)) if m else None
    alias = _string(raw)
    return singularize(alias) if alias else None


def _through_options(source: _Model, assoc: _Association) -> dict[str, str]:
    """The options the implicit through model is defined with: the
    association's, with the source model's laid over them (``mixin.js``)."""
    passed = {k: v for k, v in source.options.items()
              if k not in ("hooks", "timestamps", "scopes", "defaultScope", "tableName", "modelName", "name")}
    # The join model is paranoid only when ``through: { paranoid: true }`` says so.
    through = assoc.options.get("through", "")
    paranoid = re.search(r"\bparanoid\s*:\s*(true|false)\b", through) if through.lstrip().startswith("{") else None
    return {**assoc.options, **passed, "paranoid": paranoid.group(1) if paranoid else "false"}


def _junction(table: str, source: _Model, target: _Model, assoc: _Association, options: dict[str, str],
              names: dict[int, str], app_name: str, taken: set[str]) -> ParsedModel:
    """The model ``belongsToMany(..., { through: "name" })`` defines, with the
    timestamps Sequelize gives it unless the association's options say otherwise."""
    model = ParsedModel(
        name=table if table not in taken else f"{table}_join",
        app_name=app_name,
        file_path=str(assoc.path),
        line_number=assoc.line,
        base_classes=[],
        meta={"through": f"{names[id(source)]}.{_string(assoc.options.get('as', '')) or names[id(target)]}"},
        orm="sequelize",
        table_name=table,
    )
    taken.add(model.name)
    stamped = _Model(table, assoc.path, assoc.line, options)
    _timestamps(stamped, options, assoc.line)
    model.fields.extend(_row(a) for a in stamped.attrs.values())
    return model


def _junction_keys(model: ParsedModel, source: _Model, target: _Model, assoc: _Association,
                   options: dict[str, str], underscored: bool, names: dict[int, str]) -> None:
    """The two keys one ``belongsToMany`` adds to its join table. A key the
    other side of the pair added already keeps its column; for the source
    side the association's ``onDelete`` wins, for the target side the one
    already there, as in ``belongs-to-many.js``."""
    constraints = _bool(assoc.options.get("constraints")) is not False
    on_delete = _on_delete(assoc.options.get("onDelete"))
    sides = (("foreignKey", "sourceKey", source, True), ("otherKey", "targetKey", target, False))
    position = sum(1 for f in model.fields if f.is_relation)
    for option, ref_option, other, own_wins in sides:
        given = _given_key(options.get(option))
        keys = other.primary()
        # ``options``: a pair's sourceKey may have become this side's targetKey.
        ref = _string(options.get(ref_option, "")) or (keys[0].name if keys else "id")
        name = given.name or _camelize(f"{_key_stem(source, target, assoc, not own_wins)}_{ref}")
        # Named by the options the join table was defined with.
        column = given.field or (_snake(name) if underscored else name)
        referenced = other.attrs.get(ref)
        existing = next((f for f in model.fields if f.name == column), None)
        if existing is not None:
            # The source side's own action wins, the target side keeps the one
            # set; either way a constrained key deletes on cascade by default.
            if constraints:
                first, second = (on_delete, existing.on_delete) if own_wins else (existing.on_delete, on_delete)
                existing.on_delete = first or second or "CASCADE"
            continue
        row = ParsedField(
            name=column, type=referenced.type if referenced else "INTEGER", args="NOT NULL", is_relation=True,
            line_number=assoc.line, nullable=False, primary_key=True,
        )
        row.related_model = names[id(other)]
        row.relation_kind = "ForeignKey"
        row.on_delete = (on_delete or "CASCADE") if constraints else None
        row.key_columns = (column,)
        row.references = (referenced.field if referenced else ref,)
        # The keys come before the timestamps.
        model.fields.insert(position, row)
        position += 1


# ---------------------------------------------------------------------------
# Workspace
# ---------------------------------------------------------------------------


def _depends_on_sequelize(package_json: Path) -> bool:
    try:
        # A named pipe would block the read.
        if not stat.S_ISREG(os.stat(package_json).st_mode):
            return False
        data: Any = json.loads(package_json.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    for key in ("dependencies", "devDependencies", "peerDependencies"):
        deps = data.get(key)
        if isinstance(deps, dict) and any(_PACKAGE_RE.match(str(name)) for name in deps):
            return True
    return False


def sequelize_packages(root: Path, max_depth: int | None = None) -> list[Path]:
    """Directories under ``root`` whose ``package.json`` depends on Sequelize."""
    return [
        here for here, filenames in _walk(root, max_depth)
        if "package.json" in filenames and _depends_on_sequelize(here / "package.json")
    ]


def iter_sequelize_sources(root: Path, exclude_globs: Sequence[str] = ()) -> list[Path]:
    """Source files of the Sequelize packages under ``root``, a resolved
    directory. Declaration files, tests and links out of ``root`` are skipped."""
    out: list[Path] = []
    packages = sequelize_packages(root)
    prefix = len(str(root)) + 1
    # Each package is read up to the packages inside it, which are read on
    # their own when they depend on Sequelize too.
    for package in packages:
        for here, filenames in _walk(package, own_package=True):
            directory = str(here)
            for name in filenames:
                if not name.endswith(_SOURCE_SUFFIXES) or name.endswith(".d.ts") or _TEST_FILE_RE.search(name):
                    continue
                path = os.path.join(directory, name)
                rel = path[prefix:].replace(os.sep, "/")
                if exclude_globs and any(fnmatch(rel, g) for g in exclude_globs):
                    continue
                try:
                    # ``os.walk`` does not enter a linked directory, so only a
                    # linked file can lead outside ``root``.
                    if os.path.islink(path):
                        Path(path).resolve().relative_to(root)
                    st = os.stat(path)
                except (OSError, RuntimeError, ValueError):
                    continue
                # Reading a named pipe would block the scan.
                if stat.S_ISREG(st.st_mode) and st.st_size <= _MAX_BYTES:
                    out.append(Path(path))
    return sorted(out)


def scan_sequelize_models(
    root: Path | str,
    exclude_globs: Sequence[str] = (),
    taken_names: Collection[str] = (),
) -> tuple[list[tuple[str, ParsedModel]], int]:
    """Return ``([(app_directory, model), ...], file_count)`` for ``root``.

    The models of the workspace are one app, ``sequelize`` unless
    ``taken_names`` has that name.
    """
    root_path = Path(root).resolve()
    files: list[_File] = []
    reexports: dict[Path, list[tuple[dict[str, str] | None, str]]] = {}
    read = 0
    for path in iter_sequelize_sources(root_path, exclude_globs):
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        read += 1
        if "export" in text and "from" in text:
            found = _reexports(text)
            if found:
                reexports[path] = found
        if _RELEVANT_RE.search(text):
            parsed = _parse_file(path, text)
            if parsed.models or parsed.associations:
                files.append(parsed)
    if not any(f.models for f in files):
        return [], read
    project = _Project(files, root_path, sequelize_packages(root_path), reexports)
    name = "sequelize"
    number = 2
    while name in taken_names:
        name = f"sequelize_{number}"
        number += 1
    return [(str(root_path), m) for m in build_models(project, name)], read


def has_sequelize_project(root: Path | str, max_depth: int = 4) -> bool:
    """True when a ``package.json`` that depends on Sequelize is at most
    ``max_depth`` directories below ``root``."""
    return bool(sequelize_packages(Path(root).resolve(), max_depth=max_depth))
