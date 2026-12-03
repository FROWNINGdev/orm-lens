"""GORM models, read from Go source.

GORM has no schema file: ``db.AutoMigrate`` builds the tables from the Go
structs. Those structs are read here as text, with no Go toolchain and no
database, and the tables are worked out the way GORM v1.31 does
(``schema/naming.go``, ``schema/field.go``, ``schema/relationship.go``):

* a table per model struct, named by its ``TableName()`` method when that
  returns a literal, else the struct name in snake_case and plural;
* a column per field, named by ``column:`` or the field name in snake_case,
  with the fields of embedded structs (``gorm.Model``, ``embedded``,
  ``embeddedPrefix``) in their place;
* foreign keys from belongs-to, has-one and has-many fields, found as GORM
  finds them, and a join table for each ``many2many``.

Only Go modules whose ``go.mod`` requires ``gorm.io/gorm`` are read. Column
types are GORM's own (``string``, ``int64``, ``time``...) unless ``type:``
gives the database one, since the SQL type is the dialect driver's choice.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

from .models import ParsedField, ParsedModel, ParsedRelationship

_MAX_BYTES = 2 * 1024 * 1024
_SKIP_DIRS = {"vendor", "testdata", "node_modules", "third_party"}
_IDENT = r"[A-Za-z_]\w*"
_GORM = "gorm.io/gorm"
_REQUIRES_GORM_RE = re.compile(r"(?m)^\s*(?:require\s+)?gorm\.io/gorm\s+v")
_MODULE_RE = re.compile(r"(?m)^\s*module\s+(\S+)")
_ON_DELETE = {
    "CASCADE": "CASCADE",
    "SET NULL": "SET_NULL",
    "RESTRICT": "RESTRICT",
    "NO ACTION": "NO_ACTION",
    "SET DEFAULT": "SET_DEFAULT",
}

# ---------------------------------------------------------------------------
# Names (schema/naming.go, jinzhu/inflection v1.0.0)
# ---------------------------------------------------------------------------

_INITIALISMS = (
    "API", "ASCII", "CPU", "CSS", "DNS", "EOF", "GUID", "HTML", "HTTP", "HTTPS", "ID", "IP", "JSON", "LHS",
    "QPS", "RAM", "RHS", "RPC", "SLA", "SMTP", "SSH", "TLS", "TTL", "UID", "UI", "UUID", "URI", "URL",
    "UTF8", "VM", "XML", "XSRF", "XSS",
)


def _replace_initialisms(name: str) -> str:
    """Go's ``strings.Replacer`` over the initialisms: at each position the
    first one in the list that matches is replaced by its title case."""
    out: list[str] = []
    i = 0
    while i < len(name):
        for word in _INITIALISMS:
            if name.startswith(word, i):
                out.append(word[0] + word[1:].lower())
                i += len(word)
                break
        else:
            out.append(name[i])
            i += 1
    return "".join(out)


def to_db_name(name: str) -> str:
    """GORM's ``toDBName``: ``UserID`` -> ``user_id``, ``HTTPServer`` -> ``http_server``."""
    if not name:
        return ""
    value = _replace_initialisms(name)

    def upper(c: str) -> bool:
        return "A" <= c <= "Z"

    buf: list[str] = []
    last_case = False
    cur_case = upper(value[0])
    for i, v in enumerate(value[:-1]):
        next_case = upper(value[i + 1])
        next_number = "0" <= value[i + 1] <= "9"
        if cur_case:
            if not (last_case and (next_case or next_number)) and i > 0 and value[i - 1] != "_" and value[i + 1] != "_":
                buf.append("_")
            buf.append(v.lower())
        else:
            buf.append(v)
        last_case = cur_case
        cur_case = next_case
    if cur_case:
        if not last_case and len(value) > 1:
            buf.append("_")
        buf.append(value[-1].lower())
    else:
        buf.append(value[-1])
    return "".join(buf)


_UNCOUNTABLE = ("equipment", "information", "rice", "money", "species", "series", "fish", "sheep", "jeans", "police")
_IRREGULAR = (("person", "people"), ("man", "men"), ("child", "children"), ("sex", "sexes"),
              ("move", "moves"), ("mombie", "mombies"))
# Last first, as ``inflection`` compiles them.
_PLURAL_RULES = [
    (r"(quiz)$", r"\1zes"), (r"^(oxen)$", r"\1"), (r"^(ox)$", r"\1en"), (r"^(m|l)ice$", r"\1ice"),
    (r"^(m|l)ouse$", r"\1ice"), (r"(matr|vert|ind)(?:ix|ex)$", r"\1ices"), (r"(x|ch|ss|sh)$", r"\1es"),
    (r"([^aeiouy]|qu)y$", r"\1ies"), (r"(hive)$", r"\1s"), (r"(?:([^f])fe|([lr])f)$", r"\1\2ves"),
    (r"sis$", "ses"), (r"([ti])a$", r"\1a"), (r"([ti])um$", r"\1a"), (r"(buffal|tomat)o$", r"\1oes"),
    (r"(bu)s$", r"\1ses"), (r"(alias|status)$", r"\1es"), (r"(octop|vir)i$", r"\1i"),
    (r"(octop|vir)us$", r"\1i"), (r"^(ax|test)is$", r"\1es"), (r"s$", "s"), (r"([a-z])$", r"\1s"),
]


def plural(word: str) -> str:
    """``inflection.Plural`` as GORM v1.31 uses it: ``user`` -> ``users``,
    ``category`` -> ``categories``; a name ending in a digit is left alone."""
    if word.lower() in _UNCOUNTABLE:
        return word
    for single, many in _IRREGULAR:
        if word.endswith(single):
            return word[: -len(single)] + many
    for pattern, replacement in _PLURAL_RULES:
        if re.search(pattern, word):
            return re.sub(pattern, replacement, word)
    return word


def _singular(word: str) -> str:
    for single, many in _IRREGULAR:
        if word.endswith(many):
            return word[: -len(many)] + single
    if word.endswith("ies"):
        return word[:-3] + "y"
    return word[:-1] if word.endswith("s") and not word.endswith("ss") else word


# ---------------------------------------------------------------------------
# Go source
# ---------------------------------------------------------------------------

_LEXEME_RE = re.compile(r"//[^\n]*|/\*.*?\*/|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`[^`]*`", re.S)


def _mask(text: str) -> str:
    """``text`` with comments blanked and string contents replaced by spaces,
    quotes and newlines kept, so every offset is still that of ``text``."""

    def blank(m: re.Match[str]) -> str:
        s = m.group(0)
        if s[0] == "/":
            return re.sub(r"[^\n]", " ", s)
        return s[0] + re.sub(r"[^\n]", " ", s[1:-1]) + s[-1]

    return _LEXEME_RE.sub(blank, text)


_PAIRS = {"{": "}", "(": ")", "[": "]"}


def _close(code: str, i: int) -> int:
    """The offset of the bracket that closes the one at ``i``."""
    stack = [_PAIRS[code[i]]]
    j = i + 1
    while j < len(code) and stack:
        c = code[j]
        if c in _PAIRS:
            stack.append(_PAIRS[c])
        elif c == stack[-1]:
            stack.pop()
        j += 1
    return j - 1


def _depths(code: str) -> list[int]:
    """Brace-and-paren depth at each offset."""
    depths = [0] * (len(code) + 1)
    depth = 0
    for i, c in enumerate(code):
        if c in "{(":
            depth += 1
        elif c in "})":
            depth -= 1
        depths[i + 1] = depth
    return depths


def _split(code: str, start: int, end: int, separators: str) -> list[tuple[int, int]]:
    """Spans of ``code[start:end]`` split at ``separators`` outside brackets."""
    spans: list[tuple[int, int]] = []
    depth = 0
    begin = start
    for i in range(start, end):
        c = code[i]
        if c in "{([":
            depth += 1
        elif c in "})]":
            depth -= 1
        elif depth == 0 and c in separators:
            spans.append((begin, i))
            begin = i + 1
    spans.append((begin, end))
    return [(a, b) for a, b in spans if code[a:b].strip()]


def _tag_settings(tag: str) -> dict[str, str]:
    """GORM's ``ParseTagSetting`` of the ``gorm:"..."`` part of a struct tag:
    keys upper-cased and trimmed, the value after the first ``:``."""
    m = re.search(r'(?:^|\s)gorm:"((?:\\.|[^"\\])*)"', tag)
    if not m:
        return {}
    out: dict[str, str] = {}
    for part in re.split(r"(?<!\\);", m.group(1).replace('\\"', '"')):
        key, sep, value = part.replace("\\;", ";").partition(":")
        key = key.strip().upper()
        if key:
            out[key] = value if sep else key
    return out


def _truth(value: str | None) -> bool:
    """``utils.CheckTruth``."""
    return value is not None and value != "" and value.lower() != "false"


def _names(tags: dict[str, str], key: str) -> list[str]:
    return [n.strip() for n in tags.get(key, "").split(",") if n.strip()]


@dataclass
class _Field:
    name: str
    """The Go field name; empty for an embedded field."""
    type: str
    tag: str
    line: int
    embedded: bool = False


@dataclass
class _Struct:
    name: str
    path: Path
    package: Path
    """The directory of the package."""
    line: int
    fields: list[_Field]


@dataclass
class _File:
    path: Path
    package: Path
    imports: dict[str, str]
    """Local name -> import path."""
    structs: list[_Struct]
    defined: dict[str, str]
    """``type Status string`` -> {"Status": "string"}."""
    methods: dict[tuple[str, str], str | None]
    """(receiver type, method) -> the literal it returns, for ``TableName``,
    ``GormDataType`` and ``Value``."""
    migrated: list[str]
    """Types passed to ``AutoMigrate``: ``model.User``, ``User``."""


_IMPORT_SPEC_RE = re.compile(r'^\s*(?:(' + _IDENT + r'|\.|_)\s+)?"([^"]+)"', re.M)
_TYPE_KEYWORD_RE = re.compile(r"\btype\b")
_METHOD_RE = re.compile(
    rf"\bfunc\s*\(\s*(?:{_IDENT}\s+)?\*?\s*({_IDENT})(?:\[[^\]]*\])?\s*\)\s*(TableName|GormDataType|Value)\s*\("
)
_RETURN_RE = re.compile(r'^\s*return\s+("(?:\\.|[^"\\])*"|`[^`]*`)\s*$', re.M)
_MIGRATE_RE = re.compile(r"\b(?:AutoMigrate|CreateTable)\s*\(")
_MIGRATED_ARG_RE = re.compile(
    rf"^\s*(?:&\s*({_IDENT}(?:\.{_IDENT})?)\s*\{{|new\s*\(\s*({_IDENT}(?:\.{_IDENT})?)\s*\)|({_IDENT}(?:\.{_IDENT})?)\s*\{{)"
)


def _import_name(path: str) -> str:
    """The name a package is used by: its last element, without a ``/vN``
    major version or a ``go-`` prefix (``gorm.io/gorm`` -> ``gorm``)."""
    parts = path.split("/")
    last = parts[-1]
    if re.fullmatch(r"v\d+", last) and len(parts) > 1:
        last = parts[-2]
    return re.sub(r"^go-", "", last.split(".")[0]).replace("-", "_")


def _imports(text: str, code: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in re.finditer(r"\bimport\s*(\(|\"|" + _IDENT + r"|\.|_)", code):
        start = m.start(1)
        if code[start] == "(":
            block = text[start + 1:_close(code, start)]
        else:
            end = code.find("\n", start)
            block = text[start:end if end >= 0 else len(text)]
        for spec in _IMPORT_SPEC_RE.finditer(block):
            alias, path = spec.group(1), spec.group(2)
            if alias not in ("_", "."):
                out[alias or _import_name(path)] = path
    return out


def _struct_fields(text: str, code: str, start: int, end: int) -> list[_Field]:
    fields: list[_Field] = []
    for a, b in _split(code, start, end, "\n;"):
        entry = code[a:b].rstrip()
        b = a + len(entry)
        tag = ""
        if entry.endswith(("`", '"')):
            opening = entry.rfind(entry[-1], 0, len(entry) - 1)
            if opening > 0:
                tag = text[a + opening + 1:b - 1]
                entry = entry[:opening].rstrip()
        line = text.count("\n", 0, a + len(entry) - len(entry.lstrip()))
        head = entry.strip()
        named = re.match(rf"^((?:{_IDENT}\s*,\s*)*{_IDENT})\s+(\S.*)$", head, re.S)
        if named:
            for name in re.split(r"\s*,\s*", named.group(1)):
                fields.append(_Field(name, re.sub(r"\s+", " ", named.group(2)).strip(), tag, line))
        else:
            fields.append(_Field("", re.sub(r"\s+", "", head), tag, line, embedded=True))
    return fields


def _parse_file(path: Path, text: str) -> _File:
    code = _mask(text)
    depths = _depths(code)
    structs: list[_Struct] = []
    defined: dict[str, str] = {}

    def spec(begin: int, end: int) -> None:
        """One type spec: ``Name[T any] struct {...}``, ``Name = X`` or ``Name X``."""
        m = re.match(rf"\s*({_IDENT})\s*(\[[^\]]*\])?\s*(=\s*)?", code[begin:end])
        if not m:
            return
        rest = begin + m.end()
        body = re.match(r"struct\s*\{", code[rest:end])
        if body:
            brace = rest + body.end() - 1
            structs.append(_Struct(m.group(1), path, path.parent, text.count("\n", 0, begin + m.start(1)),
                                   _struct_fields(text, code, brace + 1, _close(code, brace))))
        else:
            defined[m.group(1)] = re.sub(r"\s+", " ", code[rest:end]).strip()

    for m in _TYPE_KEYWORD_RE.finditer(code):
        if depths[m.start()] != 0:
            continue
        after = m.end()
        while after < len(code) and code[after] in " \t":
            after += 1
        if after < len(code) and code[after] == "(":
            for a, b in _split(code, after + 1, _close(code, after), "\n;"):
                spec(a, b)
            continue
        line_end = code.find("\n", after)
        line_end = len(code) if line_end < 0 else line_end
        # A struct body runs past the line.
        brace = code.find("{", after, line_end)
        struct = brace >= 0 and re.search(r"\bstruct\s*\{$", code[after:brace + 1])
        spec(after, _close(code, brace) + 1 if struct else line_end)

    methods: dict[tuple[str, str], str | None] = {}
    for m in _METHOD_RE.finditer(code):
        brace = code.find("{", m.end())
        if brace < 0:
            continue
        close = _close(code, brace)
        returns = _RETURN_RE.findall(text[brace + 1:close])
        # Only a method that returns one literal, whatever happens, is read.
        plain = len(returns) == 1 and not re.search(r"\b(?:if|switch)\b", code[brace:close])
        methods[(m.group(1), m.group(2))] = returns[0][1:-1] if plain else None

    migrated: list[str] = []
    for m in _MIGRATE_RE.finditer(code):
        paren = m.end() - 1
        for a, b in _split(code, paren + 1, _close(code, paren), ","):
            arg = _MIGRATED_ARG_RE.match(code[a:b])
            if arg:
                migrated.append(next(g for g in arg.groups() if g))
    return _File(path, path.parent, _imports(text, code), structs, defined, methods, migrated)


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

# Go type -> (GORM data type, default size), ``schema/field.go``.
_BUILTINS = {
    "bool": ("bool", 0), "string": ("string", 0),
    "int": ("int", 64), "int64": ("int", 64), "int32": ("int", 32), "int16": ("int", 16), "int8": ("int", 8),
    "rune": ("int", 32),
    "uint": ("uint", 64), "uint64": ("uint", 64), "uint32": ("uint", 32), "uint16": ("uint", 16),
    "uint8": ("uint", 8), "byte": ("uint", 8), "uintptr": ("uint", 64),
    "float64": ("float", 64), "float32": ("float", 32),
    "[]byte": ("bytes", 0), "[]uint8": ("bytes", 0),
}
# Types of other packages that GORM stores in one column, by import path and
# name, with the type their ``Value()`` / ``GormDataType()`` give.
_EXTERNAL = {
    ("time", "Time"): ("time", 0), ("time", "Duration"): ("int", 64),
    ("database/sql", "NullString"): ("string", 0), ("database/sql", "NullInt64"): ("int", 64),
    ("database/sql", "NullInt32"): ("int", 32), ("database/sql", "NullInt16"): ("int", 16),
    ("database/sql", "NullByte"): ("uint", 8), ("database/sql", "NullBool"): ("bool", 0),
    ("database/sql", "NullFloat64"): ("float", 64), ("database/sql", "NullTime"): ("time", 0),
    ("gorm.io/gorm", "DeletedAt"): ("time", 0),
    ("gorm.io/datatypes", "JSON"): ("json", 0), ("gorm.io/datatypes", "JSONMap"): ("json", 0),
    ("gorm.io/datatypes", "JSONType"): ("json", 0), ("gorm.io/datatypes", "JSONSlice"): ("json", 0),
    ("gorm.io/datatypes", "Date"): ("date", 0), ("gorm.io/datatypes", "Time"): ("time", 0),
    ("gorm.io/datatypes", "UUID"): ("uuid", 0), ("gorm.io/datatypes", "BinUUID"): ("bytes", 0),
    ("github.com/google/uuid", "UUID"): ("string", 0), ("github.com/gofrs/uuid", "UUID"): ("string", 0),
    ("github.com/satori/go.uuid", "UUID"): ("string", 0),
    ("github.com/shopspring/decimal", "Decimal"): ("string", 0),
    ("github.com/shopspring/decimal", "NullDecimal"): ("string", 0),
}
_ABSTRACT = {"bool", "int", "uint", "float", "string", "time", "bytes"}


@dataclass
class _Kind:
    """What a field's Go type is to GORM."""

    data_type: str = ""
    """GORM's data type (``string``, ``int``...) or a name such as ``json``;
    empty for a relation, an embedded struct, or a type GORM can't store."""
    size: int = 0
    struct: _Struct | None = None
    """The project struct that a relation or an embedded field names."""
    slice: bool = False
    gorm_model: bool = False
    shown: str | None = None
    """A column type GORM learns from the type's own methods, shown by its Go name."""


class _Project:
    def __init__(self, files: list[_File], packages: dict[str, Path], root: Path) -> None:
        self.files = files
        self.root = root
        self.packages = packages
        """Import path -> directory."""
        self.structs: dict[tuple[Path, str], _Struct] = {}
        self.file_of: dict[int, _File] = {}
        self.defined: dict[tuple[Path, str], tuple[_File, str]] = {}
        self.methods: dict[tuple[Path, str, str], str | None] = {}
        for f in files:
            for s in f.structs:
                self.structs.setdefault((f.package, s.name), s)
                self.file_of[id(s)] = f
            for name, underlying in f.defined.items():
                self.defined.setdefault((f.package, name), (f, underlying))
            for (receiver, method), literal in f.methods.items():
                self.methods[(f.package, receiver, method)] = literal

    def lookup(self, f: _File, name: str) -> tuple[Path | None, str, str]:
        """(package directory, or ``None`` outside the modules read; import path; name)."""
        if "." in name:
            alias, short = name.split(".", 1)
            path = f.imports.get(alias, alias)
            return self.packages.get(path), path, short
        return f.package, "", name

    def kind(self, f: _File, raw: str, seen: frozenset[str] = frozenset()) -> _Kind:
        """GORM's view of the Go type ``raw`` written in file ``f``."""
        t = raw.strip().lstrip("*").strip()
        if t in _BUILTINS:
            return _Kind(*_BUILTINS[t])
        if re.fullmatch(r"\[\d*\]\s*(?:byte|uint8)", t):
            return _Kind("bytes")
        if t.startswith("[]"):
            inner = self.kind(f, t[2:], seen)
            if inner.struct is not None:
                return _Kind(struct=inner.struct, slice=True)
            return _Kind()
        if t.startswith(("map[", "chan", "func", "interface", "any", "struct", "[")):
            return _Kind()
        base = re.sub(r"\[.*\]$", "", t)
        directory, import_path, name = self.lookup(f, base)
        if directory is None:
            if (import_path, name) in _EXTERNAL:
                return _Kind(*_EXTERNAL[(import_path, name)])
            if (import_path, name) == (_GORM, "Model"):
                return _Kind(gorm_model=True)
            # A type of another module: a column GORM stores through its methods.
            return _Kind(shown=t)
        literal = self.methods.get((directory, name, "GormDataType"))
        if literal:
            return _Kind(literal)
        valuer = (directory, name, "Value") in self.methods
        if (directory, name) in self.structs:
            return _Kind(shown=name) if valuer else _Kind(struct=self.structs[(directory, name)])
        if (directory, name) in self.defined and name not in seen:
            owner, underlying = self.defined[(directory, name)]
            inner = self.kind(owner, underlying, seen | {name})
            if valuer and not inner.data_type:
                return _Kind(shown=name)
            return inner
        return _Kind(shown=name) if valuer else _Kind()


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


@dataclass
class _Column:
    go_name: str
    name: str
    type: str
    """As shown: GORM's type and size, or ``type:`` as written."""
    line: int
    tags: dict[str, str]
    primary: bool = False
    not_null: bool = False
    unique: bool = False
    default: str | None = None
    inherited_from: str | None = None
    declaration_file: str | None = None


@dataclass
class _Relation:
    name: str
    target: _Struct
    slice: bool
    tags: dict[str, str]
    line: int
    migrated: bool = True
    """``-:migration`` leaves the relation without a constraint."""


@dataclass
class _Model:
    struct: _Struct
    columns: list[_Column] = field(default_factory=list)
    relations: list[_Relation] = field(default_factory=list)
    bases: list[str] = field(default_factory=list)
    table: str = ""


def _shown_type(data_type: str, size: int, tags: dict[str, str]) -> str:
    explicit = tags.get("TYPE")
    if explicit and explicit.lower() not in _ABSTRACT:
        return explicit
    if explicit:
        data_type = explicit.lower()
    given = tags.get("SIZE", "")
    size = int(given) if given.isdigit() else size
    if data_type in ("int", "uint"):
        return f"{data_type}{size or 64}"
    if data_type == "float":
        precision, scale = tags.get("PRECISION", ""), tags.get("SCALE", "")
        if precision.isdigit():
            return f"decimal({precision}, {scale})" if scale.isdigit() and int(scale) else f"decimal({precision})"
        return f"float{size or 64}"
    if data_type in ("string", "bytes") and size:
        return f"{data_type}({size})"
    return data_type


_MODEL_FIELDS: tuple[tuple[str, str, int, dict[str, str]], ...] = (
    ("ID", "uint", 64, {"PRIMARYKEY": "PRIMARYKEY"}), ("CreatedAt", "time", 0, {}),
                 ("UpdatedAt", "time", 0, {}), ("DeletedAt", "time", 0, {"INDEX": "INDEX"}))


def _columns(project: _Project, struct: _Struct, prefix: str = "", seen: frozenset[int] = frozenset(),
             owner: str | None = None) -> tuple[list[_Column], list[_Relation], list[str]]:
    """The columns and relation fields of ``struct``, with those of its
    embedded structs in their place, and the names of those structs."""
    f = project.file_of[id(struct)]
    columns: list[_Column] = []
    relations: list[_Relation] = []
    bases: list[str] = []
    for fld in struct.fields:
        tags = _tag_settings(fld.tag)
        ignored = tags.get("-", "").lower()
        if ignored in ("-", "all"):
            continue
        go_name = fld.name or re.sub(r"\[.*\]$", "", fld.type.lstrip("*")).rsplit(".", 1)[-1]
        if not go_name[:1].isupper():
            # Unexported, an embedded unexported type included.
            continue
        kind = project.kind(f, fld.type)
        if fld.embedded or "EMBEDDED" in tags:
            if kind.gorm_model:
                bases.append("gorm.Model")
                for name, data_type, size, model_tags in _MODEL_FIELDS:
                    columns.append(_Column(name, prefix + to_db_name(name), _shown_type(data_type, size, {}),
                                           fld.line, dict(model_tags), inherited_from="gorm.Model"))
                continue
            if kind.shown and "." in kind.shown and "TYPE" not in tags and "SERIALIZER" not in tags:
                # A struct of another module: its columns can't be read.
                bases.append(kind.shown)
                continue
            if kind.struct is not None and not kind.slice and id(kind.struct) not in seen:
                inner, inner_relations, inner_bases = _columns(
                    project, kind.struct, prefix + tags.get("EMBEDDEDPREFIX", ""), seen | {id(struct)},
                    kind.struct.name,
                )
                for column in inner:
                    column.declaration_file = column.declaration_file or str(kind.struct.path)
                columns.extend(inner)
                relations.extend(inner_relations)
                bases.extend([kind.struct.name, *inner_bases])
                continue
        if ignored == "migration":
            # Not a column of the table; a relation still is one, without a constraint.
            if kind.struct is not None and not kind.data_type:
                relations.append(_Relation(go_name, kind.struct, kind.slice, tags, fld.line, migrated=False))
            continue
        if "SERIALIZER" in tags and kind.data_type not in ("int", "uint", "float", "bool"):
            kind = _Kind("string")
        if "TYPE" in tags and not kind.data_type:
            kind = _Kind(tags["TYPE"].lower() if tags["TYPE"].lower() in _ABSTRACT else tags["TYPE"])
        if kind.data_type or kind.shown:
            columns.append(_Column(
                go_name, prefix + (tags["COLUMN"] if "COLUMN" in tags else to_db_name(go_name)),
                _shown_type(kind.data_type, kind.size, tags) if kind.data_type else (kind.shown or ""),
                fld.line, tags,
                not_null=_truth(tags.get("NOT NULL")) or _truth(tags.get("NOTNULL")),
                unique=_truth(tags.get("UNIQUE")),
                default=tags.get("DEFAULT"),
                inherited_from=owner,
            ))
        elif kind.struct is not None:
            relations.append(_Relation(go_name, kind.struct, kind.slice, tags, fld.line))
    return columns, relations, bases


def _settle_columns(columns: list[_Column]) -> list[_Column]:
    """One column per name, at the first field's place; the primary key is
    the tagged fields, else ``id`` / ``ID`` (``schema.go``)."""
    out: list[_Column] = []
    names: set[str] = set()
    for column in columns:
        if column.name not in names:
            names.add(column.name)
            out.append(column)
    tagged = [c for c in out if _truth(c.tags.get("PRIMARYKEY")) or _truth(c.tags.get("PRIMARY_KEY"))]
    if not tagged:
        pk = next((c for c in out if c.name == "id"), None) or next((c for c in out if c.go_name in ("ID", "Id")), None)
        tagged = [pk] if pk is not None else []
    for c in out:
        c.primary = any(c is t for t in tagged)
    # A unique index on one field alone makes it unique; one shared by name is composite.
    counts: dict[str, int] = {}
    for c in out:
        for key in ("UNIQUEINDEX", "INDEX"):
            if key in c.tags:
                name = c.tags[key].split(",")[0]
                counts[f"{key}:{name}"] = counts.get(f"{key}:{name}", 0) + 1
    for c in out:
        index = c.tags.get("UNIQUEINDEX")
        if index is not None and (index == "UNIQUEINDEX" or counts[f"UNIQUEINDEX:{index.split(',')[0]}"] == 1):
            c.unique = True
        index = c.tags.get("INDEX")
        if index is not None and re.search(r",\s*unique\b", index, re.I):
            name = index.split(",")[0]
            if not name or name == "INDEX" or counts[f"INDEX:{name}"] == 1:
                c.unique = True
    return out


@dataclass
class _Config:
    singular: bool = False
    prefix: str = ""
    no_constraints: bool = False
    no_relationships: bool = False


def _config(texts: list[str]) -> _Config:
    """The literal settings of ``gorm.Config`` and ``schema.NamingStrategy``.
    Any ``DisableForeignKeyConstraintWhenMigrating: true`` in the modules
    read means the keys are made without constraints."""
    config = _Config()
    for text in texts:
        code = re.sub(r"//[^\n]*|/\*.*?\*/", " ", text, flags=re.S)
        if re.search(r"\bDisableForeignKeyConstraintWhenMigrating\s*:\s*true\b", code):
            config.no_constraints = True
        if re.search(r"\bIgnoreRelationshipsWhenMigrating\s*:\s*true\b", code):
            config.no_relationships = True
        if re.search(r"\bSingularTable\s*:\s*true\b", code):
            config.singular = True
        prefix = re.search(r'\bTablePrefix\s*:\s*"([^"]*)"', code)
        if prefix:
            config.prefix = prefix.group(1)
    return config


def _table(project: _Project, struct: _Struct, config: _Config) -> str:
    literal = project.methods.get((struct.package, struct.name, "TableName"))
    if literal:
        # ``TablePrefix`` is not added to a ``TableName()``.
        return literal
    name = to_db_name(struct.name)
    return config.prefix + (name if config.singular else plural(name))


def _lookup(model: _Model, name: str) -> _Column | None:
    """``LookUpField``: a column by Go name, then by column name."""
    return next((c for c in model.columns if c.go_name == name), None) or next(
        (c for c in model.columns if c.name == name), None
    )


def _on_delete(tags: dict[str, str]) -> str | bool | None:
    """The ``constraint:`` delete policy; ``False`` for ``constraint:-``."""
    raw = tags.get("CONSTRAINT")
    if raw is None:
        return None
    if raw.strip() == "-":
        return False
    m = re.search(r"OnDelete\s*:\s*([A-Za-z ]+)", raw, re.I)
    return _ON_DELETE.get(m.group(1).strip().upper()) if m else None


@dataclass
class _Key:
    holder: _Model
    columns: list[_Column]
    target: _Model
    references: list[_Column]
    on_delete: str | bool | None
    one: bool
    has: bool
    named: bool = False
    """Found by ``foreignKey:`` rather than by GORM's default names."""


def _guess(models: dict[int, _Model], model: _Model, rel: _Relation) -> _Key | None:
    """The key of a belongs-to, has-one or has-many field, found the way
    ``guessRelation`` finds it: has before belongs for a struct field (belongs
    first for its own type), only has for a slice."""
    target = models.get(id(rel.target))
    if target is None:
        return None
    foreign = _names(rel.tags, "FOREIGNKEY")
    references = _names(rel.tags, "REFERENCES")
    if rel.slice:
        levels = ["has"]
    elif target is model:
        levels = ["belongs", "has"]
    else:
        levels = ["has", "belongs"]
    for level in levels:
        # has: the key is in the target and points at this model; belongs: the other way round.
        holder, primary_side = (target, model) if level == "has" else (model, target)
        stem = model.struct.name if level == "has" else rel.name
        found = [_lookup(primary_side, r) for r in references]
        primaries = [p for p in found if p is not None] if references else [c for c in primary_side.columns if c.primary]
        if references and len(primaries) != len(references):
            continue
        # A primary key from a struct of another module is not seen: the key
        # is still found by its name, and points at an unknown column.
        unseen = not primaries and any("." in b for b in primary_side.bases)
        if not primaries and not unseen:
            continue
        keys: list[_Column] = []
        for i, go_name in enumerate([p.go_name for p in primaries] or ["ID"]):
            if foreign:
                candidates = [foreign[i]] if i < len(foreign) else []
            else:
                candidates = [stem + go_name]
                if len(primaries) <= 1:
                    candidates += [stem + "ID", stem + "Id", to_db_name(stem + "ID")]
            hit = next((c for c in map(lambda n: _lookup(holder, n), candidates) if c is not None), None)
            if hit is None:
                break
            keys.append(hit)
        if len(keys) == max(len(primaries), 1):
            return _Key(holder, keys, primary_side, primaries, _on_delete(rel.tags) if rel.migrated else False,
                        one=level == "has" and not rel.slice, has=level == "has", named=bool(foreign))
    return None


def build_models(project: _Project, structs: list[_Struct], config: _Config, app_name: str) -> list[ParsedModel]:
    models: dict[int, _Model] = {}
    for struct in structs:
        columns, relations, bases = _columns(project, struct)
        models[id(struct)] = _Model(struct, _settle_columns(columns), relations, bases,
                                    _table(project, struct, config))

    names = _model_names(project, structs)
    keys: dict[tuple[int, tuple[str, ...], int], _Key] = {}
    relationships: dict[int, list[ParsedRelationship]] = {}
    joins: list[tuple[_Model, _Relation]] = []
    for model in models.values():
        for rel in model.relations:
            target = models.get(id(rel.target))
            if target is None:
                continue
            relationships.setdefault(id(model.struct), []).append(ParsedRelationship(
                name=rel.name, target=names[id(target.struct)], line_number=rel.line, lazy=None,
                collection=rel.slice,
            ))
            if "POLYMORPHIC" in rel.tags or "POLYMORPHICTYPE" in rel.tags:
                # GORM makes no constraint for a polymorphic relation.
                continue
            if "MANY2MANY" in rel.tags:
                joins.append((model, rel))
                continue
            key = _guess(models, model, rel)
            if key is None:
                continue
            ident = (id(key.holder), tuple(c.name for c in key.columns), id(key.target))
            # A belongs-to and the has-one / has-many on the other side are one
            # constraint, the has side's (``ParseConstraint``).
            if ident not in keys or (key.has and not keys[ident].has):
                keys[ident] = key

    out: list[ParsedModel] = []
    rows_of: dict[int, dict[str, ParsedField]] = {}
    for struct in structs:
        model = models[id(struct)]
        parsed = ParsedModel(
            name=names[id(struct)], app_name=app_name, file_path=str(struct.path), line_number=struct.line,
            base_classes=model.bases, meta={}, orm="gorm", table_name=model.table,
        )
        rows: dict[str, ParsedField] = {}
        for column in model.columns:
            rows[column.name] = _row(column)
            parsed.fields.append(rows[column.name])
        primary = [c.name for c in model.columns if c.primary]
        if len(primary) > 1:
            parsed.meta["primaryKey"] = ", ".join(primary)
        parsed.relationships = relationships.get(id(struct), [])
        rows_of[id(struct)] = rows
        out.append(parsed)

    # When two keys use one column, the one GORM's default names give comes first.
    for key in sorted(keys.values(), key=lambda k: k.named):
        rows = rows_of[id(key.holder.struct)]
        if any(rows[c.name].is_relation for c in key.columns[:1]):
            # One column, two keys (``SysBaseMenu.Parameters`` and
            # ``SysMenu.Parameters`` on one ``sys_base_menu_id``): the first is shown.
            continue
        for column, referenced in zip(key.columns, key.references):
            # GORM gives the key the data type of the column it points at.
            if "TYPE" not in column.tags:
                rows[column.name].type = referenced.type
        row = rows[key.columns[0].name]
        row.is_relation = True
        row.related_model = names[id(key.target.struct)]
        single = key.columns[0] if len(key.columns) == 1 else None
        unique = single is not None and (single.unique or (
            single.primary and sum(c.primary for c in key.holder.columns) == 1))
        row.relation_kind = "OneToOneField" if key.one or unique else "ForeignKey"
        row.on_delete = _policy(key.on_delete, config)
        row.key_columns = tuple(c.name for c in key.columns)
        row.references = tuple(c.name for c in key.references)

    if not config.no_relationships:
        taken = {m.name for m in out}
        # A join table a model declares itself is that model (``CREATE TABLE``
        # only runs for a table that isn't there).
        tables: dict[str, ParsedModel] = {m.table_name or "": m for m in out}
        for model, rel in joins:
            table = _join_table_name(rel.tags["MANY2MANY"], config)
            if table not in tables:
                tables[table] = _join_table(table, model, models[id(rel.target)], rel, names, config, app_name, taken)
                out.append(tables[table])
    return out


def _policy(on_delete: str | bool | None, config: _Config) -> str | None:
    if config.no_constraints or config.no_relationships or on_delete is False:
        return None
    # Without ``constraint:OnDelete`` GORM writes no ON DELETE: the database's NO ACTION.
    return on_delete if isinstance(on_delete, str) else "NO_ACTION"


def _row(column: _Column) -> ParsedField:
    nullable = not column.not_null and not column.primary
    parts = ["NOT NULL"] if column.not_null else []
    if column.unique:
        parts.append("UNIQUE")
    if column.default is not None:
        parts.append(f"DEFAULT {column.default}")
    row = ParsedField(
        name=column.name, type=column.type, args=" ".join(parts), is_relation=False,
        line_number=column.line, nullable=nullable, primary_key=column.primary,
    )
    row.inherited_from = column.inherited_from
    row.declaration_file = column.declaration_file
    return row


def _join_table_name(value: str, config: _Config) -> str:
    """``JoinTableName``: a name all in lower case as it is, else snake_case and plural."""
    if value == value.lower():
        return config.prefix + value
    name = to_db_name(value)
    return config.prefix + (name if config.singular else plural(name))


def _join_table(table: str, owner: _Model, target: _Model, rel: _Relation, names: dict[int, str],
                config: _Config, app_name: str, taken: set[str]) -> ParsedModel:
    """The table of a ``many2many``: a key to each side, together its primary key."""
    model = ParsedModel(
        name=table if table not in taken else f"{table}_join", app_name=app_name,
        file_path=str(owner.struct.path), line_number=rel.line, base_classes=[],
        meta={"joinTable": f"{names[id(owner.struct)]}.{rel.name}"}, orm="gorm", table_name=table,
    )
    taken.add(model.name)

    def keys(side: _Model, option: str) -> list[_Column]:
        given = _names(rel.tags, option)
        found = [_lookup(side, n) for n in given]
        return [k for k in found if k is not None] if given else [c for c in side.columns if c.primary]

    on_delete = _policy(_on_delete(rel.tags), config)
    owner_names: list[str] = []
    for side, option, join_names, is_owner in ((owner, "FOREIGNKEY", _names(rel.tags, "JOINFOREIGNKEY"), True),
                                               (target, "REFERENCES", _names(rel.tags, "JOINREFERENCES"), False)):
        for i, key in enumerate(keys(side, option)):
            name = to_db_name(join_names[i]) if i < len(join_names) else to_db_name(side.struct.name + key.go_name)
            if not is_owner and name in owner_names:
                # A self-reference: ``Friends []*User`` -> ``friend_id``.
                name = to_db_name(_singular(rel.name) + key.go_name)
            if is_owner:
                owner_names.append(name)
            row = ParsedField(name=name, type=key.type, args="NOT NULL", is_relation=True, line_number=rel.line,
                              nullable=False, primary_key=True)
            row.related_model = names[id(side.struct)]
            row.relation_kind = "ForeignKey"
            row.on_delete = on_delete
            row.key_columns = (name,)
            row.references = (key.name,)
            model.fields.append(row)
    model.meta["primaryKey"] = ", ".join(f.name for f in model.fields)
    return model


def _model_names(project: _Project, structs: list[_Struct]) -> dict[int, str]:
    """A struct's name, with its package directory in front when two share
    one, and a number after that when even those are the same."""
    counts: dict[str, int] = {}
    for s in structs:
        counts[s.name] = counts.get(s.name, 0) + 1
    names: dict[int, str] = {}
    seen: set[str] = set()
    for s in structs:
        name = s.name
        if counts[name] > 1:
            rel = s.package.relative_to(project.root).as_posix() if s.package.is_relative_to(project.root) else s.package.name
            name = re.sub(r"\W+", "_", f"{rel}_{name}").strip("_")
        unique, number = name, 2
        while unique in seen:
            unique = f"{name}_{number}"
            number += 1
        seen.add(unique)
        names[id(s)] = unique
    return names


def _model_structs(project: _Project) -> list[_Struct]:
    """The structs that are tables: the ones passed to ``AutoMigrate`` or
    with a ``gorm`` tag, ``gorm.Model`` or a ``TableName`` method, and the
    structs they relate to. A struct only embedded in others is part of them."""
    embedded: set[int] = set()
    signals: set[int] = set()
    for (directory, name), s in project.structs.items():
        f = project.file_of[id(s)]
        if (directory, name, "TableName") in project.methods:
            signals.add(id(s))
        for fld in s.fields:
            if 'gorm:"' in fld.tag:
                signals.add(id(s))
            if fld.embedded or "EMBEDDED" in _tag_settings(fld.tag):
                kind = project.kind(f, fld.type)
                if kind.gorm_model:
                    signals.add(id(s))
                elif kind.struct is not None:
                    embedded.add(id(kind.struct))
    migrated: set[int] = set()
    for f in project.files:
        for name in f.migrated:
            where, _, short = project.lookup(f, name)
            hit = project.structs.get((where, short)) if where is not None else None
            if hit is not None:
                migrated.add(id(hit))
    by_id = {id(s): s for s in project.structs.values()}

    def table_like(i: int) -> bool:
        """A struct with only a ``gorm`` tag to go by is taken for a table when
        its name is exported and it has a primary key, so that query results
        and search forms (``gorm:"column:..."`` without an ``id``) are not."""
        s = by_id[i]
        if (s.package, s.name, "TableName") in project.methods:
            return True
        if not s.name[:1].isupper():
            return False
        columns, _, bases = _columns(project, s)
        return "gorm.Model" in bases or any(c.primary for c in _settle_columns(columns))

    def own_table(i: int) -> bool:
        s = by_id[i]
        return (s.package, s.name, "TableName") in project.methods

    chosen = {i for i in signals if (i not in embedded or own_table(i)) and table_like(i)} | migrated
    queue = list(chosen)
    while queue:
        _, relations, _ = _columns(project, by_id[queue.pop()])
        for rel in relations:
            # What a relation points at is a table, embedded elsewhere or not.
            if id(rel.target) not in chosen:
                chosen.add(id(rel.target))
                queue.append(id(rel.target))
    return sorted((by_id[i] for i in chosen), key=lambda s: (str(s.path), s.line))


# ---------------------------------------------------------------------------
# Workspace
# ---------------------------------------------------------------------------


def _requires_gorm(go_mod: Path) -> str | None:
    """The module path of ``go_mod`` when it requires GORM."""
    try:
        # A named pipe would block the read.
        if not stat.S_ISREG(os.stat(go_mod).st_mode):
            return None
        text = go_mod.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    module = _MODULE_RE.search(text)
    return module.group(1) if module and _REQUIRES_GORM_RE.search(text) else None


def _walk(root: Path, max_depth: int | None = None, own_module: bool = False) -> Iterator[tuple[Path, list[str]]]:
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        if max_depth is not None and len(here.relative_to(root).parts) >= max_depth:
            dirnames[:] = []
        dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "_")) and d.lower() not in _SKIP_DIRS)
        if own_module:
            # A directory with a go.mod of its own is another module.
            dirnames[:] = [d for d in dirnames if not os.path.isfile(os.path.join(dirpath, d, "go.mod"))]
        yield here, filenames


def gorm_modules(root: Path, max_depth: int | None = None) -> dict[Path, str]:
    """Directories under ``root`` whose ``go.mod`` requires GORM, with their module paths."""
    out: dict[Path, str] = {}
    for here, filenames in _walk(root, max_depth):
        if "go.mod" in filenames:
            module = _requires_gorm(here / "go.mod")
            if module:
                out[here] = module
    return out


def iter_gorm_sources(root: Path, exclude_globs: Sequence[str] = (),
                      modules: Collection[Path] | None = None) -> dict[Path, list[Path]]:
    """The Go files of each GORM module under ``root``, a resolved directory.
    Tests, ``vendor``, ``testdata`` and links out of ``root`` are skipped."""
    out: dict[Path, list[Path]] = {}
    prefix = len(str(root)) + 1
    for module in gorm_modules(root) if modules is None else modules:
        files: list[Path] = []
        for here, filenames in _walk(module, own_module=True):
            for name in filenames:
                if not name.endswith(".go") or name.endswith("_test.go"):
                    continue
                path = os.path.join(str(here), name)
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
                if stat.S_ISREG(st.st_mode) and st.st_size <= _MAX_BYTES:
                    files.append(Path(path))
        out[module] = sorted(files)
    return out


def scan_gorm_models(
    root: Path | str,
    exclude_globs: Sequence[str] = (),
    taken_names: Collection[str] = (),
) -> tuple[list[tuple[str, ParsedModel]], int]:
    """Return ``([(app_directory, model), ...], file_count)`` for ``root``.

    The models of the workspace are one app, ``gorm`` unless ``taken_names``
    has that name."""
    root_path = Path(root).resolve()
    modules = gorm_modules(root_path)
    files: list[_File] = []
    settings: list[str] = []
    packages: dict[str, Path] = {}
    read = 0
    for module, paths in iter_gorm_sources(root_path, exclude_globs, modules).items():
        for path in paths:
            try:
                text = path.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            read += 1
            rel = path.parent.relative_to(module).as_posix()
            packages[modules[module] if rel == "." else f"{modules[module]}/{rel}"] = path.parent
            if "Config{" in text or "NamingStrategy" in text:
                settings.append(text)
            if "struct" in text or "AutoMigrate" in text or "func (" in text:
                files.append(_parse_file(path, text))
    if not files:
        return [], read
    project = _Project(files, packages, root_path)
    structs = _model_structs(project)
    if not structs:
        return [], read
    name = "gorm"
    number = 2
    while name in taken_names:
        name = f"gorm_{number}"
        number += 1
    return [(str(root_path), m) for m in build_models(project, structs, _config(settings), name)], read


def has_gorm_project(root: Path | str, max_depth: int = 4) -> bool:
    """True when a ``go.mod`` that requires GORM is at most ``max_depth``
    directories below ``root``."""
    return bool(gorm_modules(Path(root).resolve(), max_depth=max_depth))
