"""Entity Framework Core schemas, read from ``*ModelSnapshot.cs``.

``dotnet ef migrations add`` keeps a C# snapshot of the whole model next to
the migrations: one ``modelBuilder.Entity("Ns.Blog", b => { ... })`` block per
entity with its properties, keys, indexes and table, then one more block per
entity for its relationships. The file is generated, so its shape is regular
enough to read without running .NET.

Each snapshot is an app of its own. The tables are those the database has:
an entity mapped to its base type's table (table-per-hierarchy) adds its
columns to that table, and keys that point at it point at that table.
Owned types are not read yet.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

from .models import ParsedField, ParsedModel

_SKIP_DIRS = frozenset(
    {
        "node_modules", "bin", "obj", "packages", "dist", "build", "artifacts",
        "test", "tests", "__tests__",
    }
)
_GENERIC_DIRS = frozenset({"migrations", "data", "src", "infrastructure", "database", "persistence"})
#: ``parser.DEFAULT_EXCLUDES`` entries that only exist for Django migrations.
_MIGRATION_EXCLUDES = frozenset({"**/migrations/**"})
_ENTITY_RE = re.compile(r'\bmodelBuilder\s*\.\s*Entity\s*\(\s*"((?:[^"\\]|\\.)*)"\s*,\s*(\w+)\s*=>\s*\{')
_INDEX_ARRAY_RE = re.compile(r"\.\s*HasIndex\s*\(\s*new\s*(?:string\s*)?\[\s*\]\s*\{")
_CALL_RE = re.compile(r"\.\s*(\w+)\s*(?:<((?:[^<>]|<[^<>]*>)*)>)?\s*\(")
#: A namespace import, also written as C# 10's ``global using`` or with ``global::``.
_USING_RE = re.compile(r"^[ \t]*(?:global[ \t]+)?using[ \t]+(?:global::)?([\w.]+)[ \t]*;", re.M)
_ON_DELETE = {
    "Cascade": "CASCADE",
    "SetNull": "SET_NULL",
    "Restrict": "RESTRICT",
    "NoAction": "NO_ACTION",
    # The client sets or deletes; the database itself takes no action.
    "ClientSetNull": "NO_ACTION",
    "ClientCascade": "NO_ACTION",
    "ClientNoAction": "NO_ACTION",
}
#: CLR types that are reference types, so optional unless ``IsRequired()``.
_REFERENCE_TYPES = frozenset({"string", "byte[]", "object"})
#: Common classes that EF Core providers and their plugins map to a column
#: (Npgsql, SQL Server, NetTopologySuite, NodaTime, Json.NET, pgvector), so
#: reference types too.
_PROVIDER_CLASSES = frozenset(
    {
        "System.Collections.BitArray",
        "System.Net.IPAddress",
        "System.Net.NetworkInformation.PhysicalAddress",
        "System.Text.Json.JsonDocument",
        "System.Text.Json.Nodes.JsonArray",
        "System.Text.Json.Nodes.JsonNode",
        "System.Text.Json.Nodes.JsonObject",
        "Microsoft.EntityFrameworkCore.HierarchyId",
        "Newtonsoft.Json.Linq.JArray",
        "Newtonsoft.Json.Linq.JObject",
        "Newtonsoft.Json.Linq.JToken",
        "NodaTime.DateInterval",
        "NodaTime.Period",
        "NpgsqlTypes.NpgsqlTsQuery",
        "NpgsqlTypes.NpgsqlTsVector",
        "NetTopologySuite.Geometries.Geometry",
        "NetTopologySuite.Geometries.GeometryCollection",
        "NetTopologySuite.Geometries.LineString",
        "NetTopologySuite.Geometries.MultiLineString",
        "NetTopologySuite.Geometries.MultiPoint",
        "NetTopologySuite.Geometries.MultiPolygon",
        "NetTopologySuite.Geometries.Point",
        "NetTopologySuite.Geometries.Polygon",
        "Pgvector.HalfVector",
        "Pgvector.SparseVector",
        "Pgvector.Vector",
    }
)
#: A snapshot writes the full name (``System.Net.IPAddress``) or the short one
#: with a ``using`` of its namespace, which EF Core writes for the type of every
#: property. So an enum that shares a short name (``App.Point``, or ``Point``
#: under ``using App;``) stays a value type.
_PROVIDER_NAMESPACES = {n.rsplit(".", 1)[1]: n.rsplit(".", 1)[0] for n in _PROVIDER_CLASSES}
_JSON = ("json", "jsonb")
#: What the JSON, NodaTime and HierarchyId classes are stored as. An app's own
#: PostgreSQL enum can have the same name: EF Core writes ``Period`` for both and
#: imports both namespaces, and then the column type tells them apart. It can't
#: for an own type that is stored as JSON as well.
#: EF Core 8 and later write ``SqlHierarchyId``, a struct, for ``HierarchyId``.
_COLUMN_TYPES = {
    "DateInterval": ("daterange",),
    "HierarchyId": ("hierarchyid",),
    "JArray": _JSON,
    "JObject": _JSON,
    "JToken": _JSON,
    "JsonArray": _JSON,
    "JsonNode": _JSON,
    "JsonObject": _JSON,
    "Period": ("interval",),
}
#: Generic types that are structs: Npgsql's ranges, ``cidr`` before Npgsql 8
#: (``ValueTuple<IPAddress, int>``) and SQL Server's ``SqlVector<float>``.
#: Any other generic type (``List<string>``, ``Dictionary<string, string>``) is
#: read as a class: the snapshot does not say which it is. An app's own struct
#: does not show up there, since a snapshot writes a value converter's provider
#: type, but a provider's generic struct missing here reads as nullable unless
#: ``IsRequired()``.
_GENERIC_STRUCTS = frozenset({"NpgsqlRange", "SqlVector", "ValueTuple"})


# ---------------------------------------------------------------------------
# C# text
# ---------------------------------------------------------------------------


def _closing(text: str, start: int) -> int:
    """Index just past the brace that closes the one before ``start``."""
    depth = 1
    i = start
    while i < len(text):
        ch = text[i]
        if ch in "\"'":
            i = _literal_end(text, i)
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(text)


def _string_end(text: str, start: int) -> int:
    """Index just past the string literal whose quote is at ``start``. In a
    verbatim string (``@"..."``) a backslash is a character and ``""`` a quote."""
    verbatim = start > 0 and text[start - 1] == "@"
    i = start + 1
    while i < len(text):
        if text[i] == "\\" and not verbatim:
            i += 2
            continue
        if text[i] == '"':
            if verbatim and text[i + 1 : i + 2] == '"':
                i += 2
                continue
            return i + 1
        i += 1
    return len(text)


def _literal_end(text: str, start: int) -> int:
    """Index just past the string or character literal at ``start``."""
    if text[start] == '"':
        return _string_end(text, start)
    # A character literal: ``'('``, ``'\\''`` or ``'\\u0041'``.
    if text[start + 1 : start + 2] == "\\":
        end = text.find("'", start + 3)
        return len(text) if end < 0 else end + 1
    return start + 3 if text[start + 2 : start + 3] == "'" else start + 1


#: Where a comment or a string or character literal starts.
_NOT_CODE_RE = re.compile(r"//|/\*|[\"']")


def _code(text: str) -> str:
    """``text`` with its comments and string and character literals blanked
    out (same length, line breaks kept), so a ``using`` line inside one is
    not read as a directive."""
    parts: list[str] = []
    end = 0
    m = _NOT_CODE_RE.search(text)
    while m:
        start = m.start()
        if m.group() == "//":
            stop = text.find("\n", start)
        elif m.group() == "/*":
            close = text.find("*/", start + 2)
            stop = -1 if close < 0 else close + 2
        else:
            stop = _literal_end(text, start)
        if stop < 0:
            stop = len(text)
        parts += [text[end:start], re.sub(r"[^\n]", " ", text[start:stop])]
        end = stop
        m = _NOT_CODE_RE.search(text, end)
    parts.append(text[end:])
    return "".join(parts)


_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}


def _unescape(text: str) -> str:
    """A regular C# string's escapes decoded: ``\\n``, ``\\u00e9``, ``\\"``."""

    def one(m: re.Match[str]) -> str:
        code = m.group(1)
        if code[0] in "uUx" and len(code) > 1:
            return chr(int(code[1:], 16))
        return _ESCAPES.get(code, code)

    return re.sub(r"\\(u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|x[0-9A-Fa-f]{1,4}|.)", one, text, flags=re.S)


def _literal(part: str) -> str | None:
    """The value of ``part`` when it is one string literal, else ``None``."""
    if part.startswith('@"') and len(part) > 2 and _string_end(part, 1) == len(part):
        return part[2:-1].replace('""', '"')
    if part.startswith('"') and _string_end(part, 0) == len(part):
        return _unescape(part[1:-1])
    return None


def _statements(body: str, base: int) -> list[tuple[int, str]]:
    """``(offset, text)`` of each top-level statement of a lambda body."""
    out: list[tuple[int, str]] = []
    depth = 0
    start = 0
    i = 0
    while i < len(body):
        ch = body[i]
        if ch in "\"'":
            i = _literal_end(body, i)
            continue
        if ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth -= 1
        elif ch == ";" and depth == 0:
            text = body[start:i].strip()
            if text:
                out.append((base + start + (len(body[start:i]) - len(body[start:i].lstrip())), text))
            start = i + 1
        i += 1
    return out


def _calls(statement: str) -> list[tuple[str, str, list[str]]]:
    """``(method, generic argument, string arguments)`` of each call in a
    fluent chain, in order. Only the string literals of the top level of each
    argument list are kept, so a nested lambda's strings stay out."""
    out: list[tuple[str, str, list[str]]] = []
    for m in _CALL_RE.finditer(statement):
        start = m.end()
        depth = 1
        i = start
        while i < len(statement) and depth:
            ch = statement[i]
            if ch in "\"'":
                i = _literal_end(statement, i)
                continue
            if ch in "({[":
                depth += 1
            elif ch in ")}]":
                depth -= 1
            i += 1
        out.append((m.group(1), m.group(2) or "", _string_args(statement[start : i - 1])))
    return out


def _string_args(inner: str) -> list[str]:
    """The arguments of a call that are string literals, up to the first
    lambda: ``ToTable("Posts", "content", t => { ... })`` gives both names.
    ``(string)null`` stands for a missing schema; it is not a string."""
    parts: list[tuple[str, bool]] = []
    depth = 0
    start = 0
    lambda_ = False
    i = 0
    while i < len(inner):
        ch = inner[i]
        if ch in "\"'":
            i = _literal_end(inner, i)
            continue
        if ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth -= 1
        elif ch == "=" and inner[i + 1 : i + 2] == ">":
            # Outside a string: ``days => 1`` in a SQL default is no lambda.
            lambda_ = True
        elif ch == "," and depth == 0:
            parts.append((inner[start:i], lambda_))
            start = i + 1
            lambda_ = False
        i += 1
    parts.append((inner[start:], lambda_))
    args: list[str] = []
    for part, is_lambda in parts:
        if is_lambda:
            break
        value = _literal(part.strip())
        if value is not None:
            args.append(value)
    return args


def _line_at(text: str, offset: int) -> int:
    return text.count("\n", 0, offset)


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


@dataclass
class _Property:
    name: str
    clr_type: str
    column: str
    column_type: str
    required: bool
    default: str | None
    line: int


@dataclass
class _Relationship:
    target: str
    dependent: str
    properties: tuple[str, ...]
    principal: tuple[str, ...]
    one_to_one: bool
    on_delete: str
    line: int


@dataclass
class _Entity:
    name: str
    line: int
    properties: dict[str, _Property] = field(default_factory=dict)
    key: tuple[str, ...] = ()
    unique: list[tuple[str, ...]] = field(default_factory=list)
    table: str | None = None
    schema: str | None = None
    view: bool = False
    base: str | None = None


@dataclass
class _Snapshot:
    path: Path
    entities: dict[str, _Entity]
    relationships: list[_Relationship]


def _is_reference(clr_type: str, column_type: str, usings: Collection[str]) -> bool:
    """Whether ``clr_type`` (without ``?``) is an array or a class. A value
    type (``int``, an enum such as ``App.Status``, ``NpgsqlRange<int>``) is
    never null without ``?``. ``usings`` are the namespaces the snapshot
    imports."""
    if clr_type.endswith("[]"):
        return True
    name, generic, _ = clr_type.partition("<")
    name = name.strip()
    if generic:
        return name.rsplit(".", 1)[-1] not in _GENERIC_STRUCTS
    if name in _REFERENCE_TYPES:
        return True
    if name not in _PROVIDER_CLASSES and _PROVIDER_NAMESPACES.get(name) not in usings:
        return False
    short = name.rsplit(".", 1)[-1]
    # ``interval (3)`` and ``INTERVAL`` are intervals too.
    stored_as = column_type.partition("(")[0].strip().lower()
    return short not in _COLUMN_TYPES or stored_as in _COLUMN_TYPES[short]


def _property(statement: str, line: int, usings: Collection[str]) -> _Property | None:
    calls = _calls(statement)
    if not calls or calls[0][0] != "Property" or not calls[0][2]:
        return None
    _, clr_type, (name, *_) = calls[0]
    column, column_type, default = name, "", None
    required = False
    for method, _, args in calls[1:]:
        if method == "HasColumnName" and args:
            column = args[0]
        elif method == "HasColumnType" and args:
            column_type = args[0]
        elif method == "IsRequired":
            required = "false" not in statement[statement.find("IsRequired") :].split(")", 1)[0]
        elif method == "HasDefaultValueSql" and args:
            default = args[0]
        elif method == "HasDefaultValue":
            m = re.search(r"HasDefaultValue\s*\((.*?)\)\s*(?:\.|$)", statement, re.S)
            default = m.group(1).strip() if m else None
    nullable_type = clr_type.endswith("?")
    reference = _is_reference(clr_type.rstrip("?"), column_type, usings)
    if nullable_type:
        required = False
    elif not reference:
        # A value type (int, Guid, DateTime, an enum) is never null.
        required = True
    return _Property(
        name=name,
        clr_type=clr_type,
        column=column,
        column_type=column_type or clr_type.rstrip("?"),
        required=required,
        default=default,
        line=line,
    )


def _relationship(entity: str, statement: str, line: int, entities: Collection[str]) -> _Relationship | None:
    calls = _calls(statement)
    if not calls or calls[0][0] != "HasOne" or not calls[0][2]:
        return None
    target = calls[0][2][0]
    one_to_one = False
    dependent = entity
    properties: tuple[str, ...] = ()
    principal: tuple[str, ...] = ()
    on_delete = "NO_ACTION"
    for method, _, args in calls[1:]:
        if method == "WithOne":
            one_to_one = True
        elif method == "HasForeignKey" and args:
            # With WithOne the first argument names the dependent entity.
            if one_to_one and len(args) > 1 and args[0] in entities:
                dependent, args = args[0], args[1:]
            properties = tuple(args)
        elif method == "HasPrincipalKey" and args:
            if one_to_one and len(args) > 1 and args[0] in entities:
                args = args[1:]
            principal = tuple(args)
        elif method == "OnDelete":
            m = re.search(r"DeleteBehavior\.(\w+)", statement)
            on_delete = _ON_DELETE.get(m.group(1), "NO_ACTION") if m else "NO_ACTION"
    if not properties:
        return None
    if dependent != entity:
        # The other side holds the key: the relationship points back here.
        target = entity
    return _Relationship(target, dependent, properties, principal, one_to_one, on_delete, line)


def parse_snapshot(path: Path, text: str) -> _Snapshot | None:
    """Read one snapshot; ``None`` when ``text`` has no ``BuildModel``."""
    if "ModelSnapshot" not in text or "modelBuilder" not in text:
        return None
    usings = frozenset(_USING_RE.findall(_code(text)))
    blocks: list[tuple[str, int, str, int]] = []
    for m in _ENTITY_RE.finditer(text):
        end = _closing(text, m.end())
        blocks.append((m.group(1), m.start(), text[m.end() : end - 1], m.end()))
    entities: dict[str, _Entity] = {}
    for name, start, _, _ in blocks:
        entities.setdefault(name, _Entity(name=name, line=_line_at(text, start)))
    relationships: list[_Relationship] = []
    for name, _, body, base in blocks:
        entity = entities[name]
        for offset, statement in _statements(body, base):
            line = _line_at(text, offset)
            calls = _calls(statement)
            if not calls:
                continue
            method, _, args = calls[0]
            if method == "Property":
                prop = _property(statement, line, usings)
                if prop is not None:
                    entity.properties[prop.name] = prop
            elif method == "HasKey" and args:
                entity.key = tuple(args)
            elif method == "HasAlternateKey" and args:
                entity.unique.append(tuple(args))
            elif method == "HasIndex" and args:
                names = [c for c, _, _ in calls]
                # A named index lists its properties in an array:
                # ``HasIndex(new[] { "Url" }, "UX_Url")``.
                array = _INDEX_ARRAY_RE.search(statement)
                if array:
                    # The array ends at its own brace, not at one inside a name.
                    end = _closing(statement, array.end())
                    columns = _string_args(statement[array.end() : end - 1])
                else:
                    columns = args
                if "IsUnique" in names and "HasFilter" not in names and columns:
                    entity.unique.append(tuple(columns))
            elif method in ("ToTable", "ToView") and args:
                entity.table = args[0]
                entity.schema = args[1] if len(args) > 1 else None
                entity.view = method == "ToView"
            elif method == "HasBaseType" and args:
                entity.base = args[0]
            elif method == "HasOne":
                rel = _relationship(name, statement, line, entities)
                if rel is not None:
                    relationships.append(rel)
    return _Snapshot(path=path, entities=entities, relationships=relationships)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


def _root(entity: _Entity, entities: dict[str, _Entity]) -> _Entity:
    """The entity whose table ``entity`` lives in: itself, or the base it
    shares a table with (table-per-hierarchy)."""
    # Base first, so each type is compared with its base's table once.
    chain = [entity, *_ancestors(entity, entities)]
    root = chain[-1]
    for e in reversed(chain[:-1]):
        # A table of its own (table-per-type), or one in another schema.
        if e.table and (e.table != root.table or (e.schema is not None and e.schema != root.schema)):
            root = e
    return root


def _ancestors(entity: _Entity, entities: dict[str, _Entity]) -> list[_Entity]:
    """The base types of ``entity``, nearest first."""
    out: list[_Entity] = []
    seen = {entity.name}
    while entity.base and entity.base in entities and entity.base not in seen:
        entity = entities[entity.base]
        seen.add(entity.name)
        out.append(entity)
    return out


def _column_of(entity: _Entity, prop: str, entities: dict[str, _Entity]) -> str:
    """Column of property ``prop`` of ``entity``, declared there or on a base type."""
    for e in (entity, *_ancestors(entity, entities)):
        if prop in e.properties:
            return e.properties[prop].column
    return prop


def _short(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def _model_names(tables: list[_Entity]) -> dict[str, str]:
    counts = Counter(_short(e.name) for e in tables)
    out: dict[str, str] = {}
    for e in tables:
        short = _short(e.name)
        out[e.name] = short if counts[short] == 1 and re.fullmatch(r"\w+", short) else re.sub(r"\W+", "_", e.name)
    return out


def _args(prop: _Property, unique: bool) -> str:
    parts = []
    if prop.required:
        parts.append("NOT NULL")
    if unique:
        parts.append("UNIQUE")
    if prop.default is not None:
        parts.append(f"DEFAULT {prop.default}")
    return " ".join(parts)


def build_models(snapshot: _Snapshot, app_name: str) -> list[ParsedModel]:
    entities = snapshot.entities
    roots = {name: _root(e, entities) for name, e in entities.items()}
    tables = [e for e in entities.values() if roots[e.name] is e]
    names = _model_names(tables)
    # Every entity of a table, base first, so derived columns come after.
    members: dict[str, list[_Entity]] = {e.name: [e] for e in tables}
    for e in entities.values():
        if roots[e.name] is not e:
            members[roots[e.name].name].append(e)

    models: dict[str, ParsedModel] = {}
    columns: dict[str, dict[str, ParsedField]] = {}
    # By (entity, property): sibling types may map one property name to
    # columns of their own.
    owned: dict[str, dict[tuple[str, str], ParsedField]] = {}
    table_keys: dict[str, tuple[str, ...]] = {}
    unique_columns: dict[str, set[frozenset[str]]] = {}
    for table in tables:
        keys = table.key or next((e.key for e in members[table.name] if e.key), ())
        ancestors = _ancestors(table, entities)
        # Table-per-type: the snapshot declares the key on the base type, and
        # the derived table has its columns too.
        inherited: list[_Property] = []
        if not keys:
            keys = next((a.key for a in ancestors if a.key), ())
        for k in keys:
            if not any(k in e.properties for e in members[table.name]):
                prop = next((a.properties[k] for a in ancestors if k in a.properties), None)
                if prop is not None:
                    inherited.append(prop)
        table_keys[table.name] = keys
        # Columns, not property names: siblings may share a property name.
        # Sets: a key's column order doesn't change what it makes unique.
        unique = {
            frozenset(_column_of(e, p, entities) for p in u) for e in members[table.name] for u in e.unique
        }
        unique_columns[table.name] = unique
        model = ParsedModel(
            name=names[table.name],
            app_name=app_name,
            file_path=str(snapshot.path),
            line_number=table.line,
            base_classes=[_short(table.base)] if table.base else [],
            meta={},
            orm="efcore",
            table_name=(f"{table.schema}.{table.table}" if table.schema else table.table) or _short(table.name),
        )
        if table.view:
            model.meta["view"] = "true"
        by_property: dict[str, ParsedField] = {}
        by_entity: dict[tuple[str, str], ParsedField] = {}
        by_column: dict[str, ParsedField] = {}
        declared = [(table, prop) for prop in inherited] + [
            (e, prop) for e in members[table.name] for prop in e.properties.values()
        ]
        for e, prop in declared:
            f = by_column.get(prop.column)
            if f is None:
                # A derived type's column is empty in the other types' rows.
                if prop.required and e is not table and prop.name not in keys:
                    prop = _Property(**{**prop.__dict__, "required": False})
                # A key column is never null, whatever its CLR type.
                if prop.name in keys and not prop.required:
                    prop = _Property(**{**prop.__dict__, "required": True})
                f = ParsedField(
                    name=prop.column,
                    type=prop.column_type,
                    args=_args(prop, frozenset({prop.column}) in unique),
                    is_relation=False,
                    line_number=prop.line,
                    nullable=not prop.required and prop.name not in keys,
                    primary_key=prop.name in keys,
                )
                by_column[prop.column] = f
                model.fields.append(f)
            by_entity[(e.name, prop.name)] = f
            by_property.setdefault(prop.name, f)
        if len(keys) > 1:
            model.meta["primaryKey"] = ", ".join(by_property[k].name if k in by_property else k for k in keys)
        models[table.name] = model
        columns[table.name] = by_property
        owned[table.name] = by_entity

    uses: dict[str, Counter[str]] = {}
    for rel in snapshot.relationships:
        if rel.dependent in roots:
            uses.setdefault(roots[rel.dependent].name, Counter()).update(rel.properties)
    for rel in sorted(snapshot.relationships, key=lambda r: len(r.properties)):
        if rel.dependent not in roots or rel.target not in roots:
            continue
        source, target = roots[rel.dependent], roots[rel.target]
        # The dependent type's own column first, then its base types'.
        lookup = [rel.dependent, *(a.name for a in _ancestors(entities[rel.dependent], entities))]
        props = dict(columns[source.name])
        for p in rel.properties:
            hit = next((owned[source.name][(n, p)] for n in lookup if (n, p) in owned[source.name]), None)
            if hit is not None:
                props[p] = hit
        if not all(p in props for p in rel.properties):
            continue
        key_fields = [props[p] for p in rel.properties]
        free = [p for p in rel.properties if not props[p].is_relation]
        if free:
            row = props[min(free, key=lambda p: uses[source.name][p])]
            row.is_relation = True
        else:
            row = ParsedField(
                name=f"FK_{_short(rel.dependent)}_{_short(rel.target)}_{'_'.join(rel.properties)}",
                type="relationship",
                args="",
                is_relation=True,
                line_number=rel.line,
            )
            models[source.name].fields.append(row)
        source_key = table_keys[source.name]
        is_unique = (
            rel.one_to_one
            or set(rel.properties) == set(source_key)
            or frozenset(f.name for f in key_fields) in unique_columns[source.name]
        )
        row.related_model = names[target.name]
        row.relation_kind = "OneToOneField" if is_unique else "ForeignKey"
        row.on_delete = rel.on_delete
        row.key_columns = tuple(f.name for f in key_fields)
        principal = rel.principal or table_keys[target.name]
        target_columns = columns[target.name]
        if len(principal) == len(rel.properties) and all(p in target_columns for p in principal):
            row.references = tuple(target_columns[p].name for p in principal)
    return list(models.values())


# ---------------------------------------------------------------------------
# Workspace
# ---------------------------------------------------------------------------


def iter_efcore_snapshots(
    root: Path, exclude_globs: Sequence[str] = (), max_depth: int | None = None
) -> list[Path]:
    """Every ``*ModelSnapshot.cs`` under ``root``, a resolved directory.

    ``bin``, ``obj``, vendored, build and test directories are skipped, and so
    is a symlink that leads outside ``root``.
    """
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        if max_depth is not None and len(here.relative_to(root).parts) >= max_depth:
            dirnames[:] = []
        dirnames[:] = sorted(
            d for d in dirnames
            if not d.startswith(".") and d.lower() not in _SKIP_DIRS and not d.lower().endswith((".tests", ".test"))
        )
        for name in sorted(filenames):
            if not name.endswith("ModelSnapshot.cs"):
                continue
            path = here / name
            if any(fnmatch(path.relative_to(root).as_posix(), g) for g in exclude_globs):
                continue
            try:
                real = path.resolve()
                real.relative_to(root)
                # Reading a named pipe would block the scan.
                if real.is_file():
                    out.append(path)
            except (OSError, RuntimeError, ValueError):
                continue
    return out


def _app_for(path: Path, root: Path) -> tuple[Path, str]:
    """Directory and name of the app a snapshot belongs to: the project that
    holds its ``Migrations`` folder."""
    directory = path.parent
    while directory != root and directory.name.lower() in _GENERIC_DIRS:
        directory = directory.parent
    return directory, "efcore" if directory == root else re.sub(r"\W+", "_", directory.name).strip("_")


def scan_efcore_models(
    root: Path | str,
    exclude_globs: Sequence[str] = (),
    taken_names: Collection[str] = (),
) -> tuple[list[tuple[str, ParsedModel]], int]:
    """Return ``([(app_directory, model), ...], file_count)`` for ``root``.

    Every snapshot gets an app name of its own, different from ``taken_names``.
    The default exclude of ``migrations`` directories, which keeps Django
    migrations out of the model scan, is not applied: the snapshot always sits
    in ``Migrations/``.
    """
    root_path = Path(root).resolve()
    excludes = [g for g in exclude_globs if g not in _MIGRATION_EXCLUDES]
    snapshots: list[_Snapshot] = []
    read = 0
    for path in iter_efcore_snapshots(root_path, excludes):
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        read += 1
        snapshot = parse_snapshot(path, text)
        if snapshot is not None and snapshot.entities:
            snapshots.append(snapshot)

    apps = [(s, *_app_for(s.path, root_path)) for s in snapshots]
    names = Counter(name for _, _, name in apps)
    reserved = {*taken_names, *names}
    out: list[tuple[str, ParsedModel]] = []
    for snapshot, directory, name in apps:
        if names[name] > 1 or name in taken_names:
            rel = snapshot.path.relative_to(root_path).with_suffix("").as_posix()
            base = name = re.sub(r"\W+", "_", rel).strip("_") or "efcore"
            number = 2
            while name in reserved:
                name = f"{base}_{number}"
                number += 1
            reserved.add(name)
        out.extend((str(directory), model) for model in build_models(snapshot, name))
    return out, read


def has_efcore_snapshot(root: Path | str, max_depth: int = 5) -> bool:
    """True when a ``*ModelSnapshot.cs`` is at most ``max_depth`` directories
    below ``root``, deep enough for ``src/App.Data/Migrations/``."""
    return bool(iter_efcore_snapshots(Path(root).resolve(), max_depth=max_depth))
