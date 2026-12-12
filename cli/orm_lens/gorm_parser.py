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

import hashlib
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
_REQUIRE_RE = re.compile(r"(?m)^[ \t]*require\b[ \t]*(\([^)]*\)|[^\n]*)")
# ``module example.com/shop`` or ``module (`` with the path on a line of its own.
_MODULE_RE = re.compile(r"(?m)^[ \t]*module\b\s*(?:\(\s*([^\s()]+)\s*\)|([^\s()]+))")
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


# ``inflection`` v1.0.0's singular rules, in its order; they are tried last first.
_SINGULAR_RULES = (
    ("s$", ""), ("(ss)$", "${1}"), ("(n)ews$", "${1}ews"), ("([ti])a$", "${1}um"),
    ("((a)naly|(b)a|(d)iagno|(p)arenthe|(p)rogno|(s)ynop|(t)he)(sis|ses)$", "${1}sis"),
    ("(^analy)(sis|ses)$", "${1}sis"), ("([^f])ves$", "${1}fe"), ("(hive)s$", "${1}"), ("(tive)s$", "${1}"),
    ("([lr])ves$", "${1}f"), ("([^aeiouy]|qu)ies$", "${1}y"), ("(s)eries$", "${1}eries"), ("(m)ovies$", "${1}ovie"),
    ("(c)ookies$", "${1}ookie"), ("(x|ch|ss|sh)es$", "${1}"), ("^(m|l)ice$", "${1}ouse"), ("(bus)(es)?$", "${1}"),
    ("(o)es$", "${1}"), ("(shoe)s$", "${1}"), ("(cris|test)(is|es)$", "${1}is"), ("^(a)x[ie]s$", "${1}xis"),
    ("(octop|vir)(us|i)$", "${1}us"), ("(alias|status)(es)?$", "${1}"), ("^(ox)en", "${1}"),
    ("(vert|ind)ices$", "${1}ex"), ("(matr)ices$", "${1}ix"), ("(quiz)zes$", "${1}"), ("(database)s$", "${1}"),
)


def _singular(word: str) -> str:
    """``inflection.Singular``: ``Branches`` -> ``Branch``, ``People`` -> ``Person``.
    Each rule is tried in upper case, as written, and ignoring case."""
    if word.lower() in _UNCOUNTABLE:
        return word
    for single, many in _IRREGULAR:
        for find, replace in ((many.upper(), single.upper()), (many.title(), single.title()), (many, single)):
            if re.search(find + "$", word):
                return re.sub(find + "$", replace, word)
    for find, replace in reversed(_SINGULAR_RULES):
        for pattern, to, flags in ((find.upper(), replace.upper(), 0), (find, replace, 0), (find, replace, re.I)):
            if re.search(pattern, word, flags):
                return re.sub(pattern, to.replace("${1}", r"\g<1>"), word, flags=flags)
    return word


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


_ESCAPE_RE = re.compile(r"\\(x[0-9A-Fa-f]{2}|u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|[0-7]{3}|.)", re.S)
_ESCAPES = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}


def _unquote(body: str) -> str:
    """The value of an interpreted Go string literal with contents ``body``.
    A Go string is bytes: ``\\xc3\\xa9`` and ``\\u00e9`` are both ``é``."""
    out = bytearray()
    done = 0
    for m in _ESCAPE_RE.finditer(body):
        out += body[done:m.start()].encode("utf-8")
        done = m.end()
        s = m.group(1)
        if len(s) == 1:
            out += _ESCAPES.get(s, s).encode("utf-8")
            continue
        # ``\xNN`` and ``\NNN`` are one byte each; ``\uNNNN`` and ``\UNNNNNNNN`` a code point.
        value = int(s, 8) if s.isdigit() else int(s[1:], 16)
        if s[0] in "uU":
            if value <= 0x10FFFF and not 0xD800 <= value <= 0xDFFF:
                out += chr(value).encode("utf-8")
            else:
                out += m.group(0).encode("utf-8")
        elif value < 256:
            out.append(value)
        else:
            out += m.group(0).encode("utf-8")
    out += body[done:].encode("utf-8")
    return out.decode("utf-8", errors="replace")


def _settings(text: str) -> dict[str, str]:
    """``ParseTagSetting(text, ",")``, as the options of an index are read."""
    out: dict[str, str] = {}
    for part in text.split(","):
        key, sep, value = part.partition(":")
        key = key.strip().upper()
        if key:
            out[key] = value if sep else key
    return out


def _int(value: str) -> int | None:
    """``strconv.Atoi`` on 64 bits: ``None`` for what it rejects, superscript
    digits and numbers out of range included."""
    if not re.fullmatch(r"[+-]?[0-9]+", value):
        return None
    sign = value[0] if value[0] in "+-" else ""
    # Leading zeros don't count: ``Atoi`` reads ``000100`` as 100.
    digits = value[len(sign):].lstrip("0") or "0"
    if len(digits) > 19:
        return None
    number = int(sign + digits)
    return number if -(2**63) <= number < 2**63 else None


def _gorm_tag(tag: str) -> str | None:
    """The ``gorm:"..."`` value of a struct tag, unquoted as
    ``reflect.StructTag.Get`` unquotes it (``column:\\x65mail`` is ``email``)."""
    m = re.search(r'(?:^|\s)gorm:"((?:\\.|[^"\\])*)"', tag)
    return _unquote(m.group(1)) if m else None


def _index_clauses(tag: str) -> list[tuple[str, str]]:
    """``parseFieldIndexes``: every ``index`` / ``uniqueIndex`` clause of the
    tag in order, a repeated one included, with what follows its key."""
    out: list[tuple[str, str]] = []
    for part in (_gorm_tag(tag) or "").split(";"):
        key, _, rest = part.partition(":")
        key = key.strip().upper()
        if key in ("INDEX", "UNIQUEINDEX"):
            out.append((key, rest))
    return out


def _tag_settings(tag: str) -> dict[str, str]:
    """GORM's ``ParseTagSetting`` of the ``gorm:"..."`` part of a struct tag:
    keys upper-cased and trimmed, the value after the first ``:``."""
    value = _gorm_tag(tag)
    if value is None:
        return {}
    out: dict[str, str] = {}
    for part in re.split(r"(?<!\\);", value):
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
    module: Path | None = None
    """The directory of the Go module the file is in."""
    name: str = ""
    """The package clause: ``package catalog``."""
    bare: dict[str, str] = field(default_factory=dict)
    """Import path -> the name an import without an alias got from its path;
    rebound to the package clause once the package is read."""


_IMPORT_SPEC_RE = re.compile(r'^\s*(?:(' + _IDENT + r'|\.|_)\s+)?"([^"]+)"', re.M)
_TYPE_KEYWORD_RE = re.compile(r"\btype\b")
_METHOD_RE = re.compile(
    rf"\bfunc\s*\(\s*(?:{_IDENT}\s+)?\*?\s*({_IDENT})(?:\[[^\]]*\])?\s*\)\s*(TableName|GormDataType|Value)\s*\("
)
# Matched on masked code, so a comment after the literal is blank there.
_RETURN_RE = re.compile(r'^\s*return\s+("[^"\n]*"|`[^`]*`)\s*$', re.M)
_MIGRATE_RE = re.compile(r"\b(?:AutoMigrate|CreateTable)\s*\(")
# The type, with the type arguments of a generic one (``&Record[int]{}``) left out.
_MIGRATED_TYPE = rf"({_IDENT}(?:\.{_IDENT})?)(?:\s*\[[^{{}}()]*\])?"
_MIGRATED_ARG_RE = re.compile(
    rf"^\s*(?:&\s*{_MIGRATED_TYPE}\s*\{{|new\s*\(\s*{_MIGRATED_TYPE}\s*\)|{_MIGRATED_TYPE}\s*\{{)"
)


def _import_name(path: str) -> str:
    """The name a package is used by: its last element, without a ``/vN``
    major version or a ``go-`` prefix (``gorm.io/gorm`` -> ``gorm``)."""
    parts = path.split("/")
    last = parts[-1]
    if re.fullmatch(r"v\d+", last) and len(parts) > 1:
        last = parts[-2]
    return re.sub(r"^go-", "", last.split(".")[0]).replace("-", "_")


def _imports(text: str, code: str, bare: dict[str, str] | None = None) -> dict[str, str]:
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
                if not alias and bare is not None:
                    bare[path] = _import_name(path)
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
                if entry[-1] == '"':
                    # ``Email string "gorm:\"column:email_address\""``
                    tag = _unquote(tag)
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
        # A type parameter list names a parameter and its constraint
        # (``[T any]``, ``[K comparable, V any]``); ``[]`` and ``[16]`` start a
        # slice or array type (``type Payload []byte``).
        m = re.match(
            rf"\s*({_IDENT})\s*(\[\s*{_IDENT}(?:\s*,\s*{_IDENT})*\s+[A-Za-z_~(*][^\]]*\])?\s*(=\s*)?",
            code[begin:end],
        )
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
        returns = list(_RETURN_RE.finditer(code[brace + 1:close]))
        # Only a method that returns one literal, whatever happens, is read.
        literal: str | None = None
        if len(returns) == 1 and not re.search(r"\b(?:if|switch)\b", code[brace:close]):
            start, end = brace + 1 + returns[0].start(1), brace + 1 + returns[0].end(1)
            literal = text[start + 1:end - 1]
            if text[start] == '"':
                literal = _unquote(literal)
        methods[(m.group(1), m.group(2))] = literal

    migrated: list[str] = []
    for m in _MIGRATE_RE.finditer(code):
        paren = m.end() - 1
        for a, b in _split(code, paren + 1, _close(code, paren), ","):
            arg = _MIGRATED_ARG_RE.match(code[a:b])
            if arg:
                migrated.append(next(g for g in arg.groups() if g))
    bare: dict[str, str] = {}
    imports = _imports(text, code, bare)
    clause = re.search(rf"^\s*package\s+({_IDENT})", code, re.M)
    return _File(path, path.parent, imports, structs, defined, methods, migrated,
                 name=clause.group(1) if clause else "", bare=bare)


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
    keeps: bool = False
    """GORM sets this type after a ``serializer:`` has made it ``string``:
    ``time.Time`` (by the Go kind) or a ``GormDataType()``."""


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
        # Go binds an import without an alias to the imported package's own
        # ``package`` clause, which need not match the last path element
        # (``example.com/shop/store`` may say ``package catalog``).
        names: dict[Path, str] = {}
        for f in files:
            if f.name and not f.name.endswith("_test"):
                names.setdefault(f.package, f.name)
        for f in files:
            for path, guessed in f.bare.items():
                directory = packages.get(path)
                declared = names.get(directory) if directory is not None else None
                if declared and declared != guessed:
                    if f.imports.get(guessed) == path:
                        del f.imports[guessed]
                    f.imports.setdefault(declared, path)

    def lookup(self, f: _File, name: str) -> tuple[Path | None, str, str]:
        """(package directory, or ``None`` outside the modules read; import path; name)."""
        if "." in name:
            alias, short = name.split(".", 1)
            path = f.imports.get(alias, alias)
            return self.packages.get(path), path, short
        return f.package, "", name

    def kind(self, f: _File, raw: str, seen: frozenset[tuple[Path, str]] = frozenset()) -> _Kind:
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
                return _Kind(*_EXTERNAL[(import_path, name)], keeps=(import_path, name) == ("time", "Time"))
            if (import_path, name) == (_GORM, "Model"):
                return _Kind(gorm_model=True)
            # A type of another module: a column GORM stores through its methods.
            return _Kind(shown=t)
        literal = self.methods.get((directory, name, "GormDataType"))
        if literal:
            return _Kind(literal, keeps=True)
        valuer = (directory, name, "Value") in self.methods
        if (directory, name) in self.structs:
            return _Kind(shown=name) if valuer else _Kind(struct=self.structs[(directory, name)])
        key = (directory, name)
        if key in self.defined and key not in seen:
            owner, underlying = self.defined[(directory, name)]
            inner = self.kind(owner, underlying, seen | {key})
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
    depth: int = 0
    """How many embedded structs down the field is: GORM keeps the shallowest
    of the fields that share a column name (``schema.go``)."""
    indexes: list[tuple[str, str]] = field(default_factory=list)
    """The field's ``index`` / ``uniqueIndex`` clauses, as ``_index_clauses`` reads them."""
    bind: tuple[str, ...] = ()
    """The Go names of the embedded fields the field is in (``BindNames``
    without its own name)."""


@dataclass
class _Relation:
    name: str
    target: _Struct
    slice: bool
    tags: dict[str, str]
    line: int
    migrated: bool = True
    """``-:migration`` leaves the relation without a constraint."""
    bind: tuple[str, ...] = ()
    """The embedded fields the relation field is in, as for a column."""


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
    given = _int(tags.get("SIZE", ""))
    if given is not None and given >= 0:
        size = given
    if data_type in ("int", "uint"):
        return f"{data_type}{size or 64}"
    if data_type == "float":
        precision, scale = _int(tags.get("PRECISION", "")), _int(tags.get("SCALE", ""))
        if precision is not None and precision >= 0:
            return f"decimal({precision}, {scale})" if scale is not None and scale > 0 else f"decimal({precision})"
        return f"float{size or 64}"
    if data_type in ("string", "bytes") and size:
        return f"{data_type}({size})"
    return data_type


_MODEL_FIELDS: tuple[tuple[str, str, int, dict[str, str]], ...] = (
    ("ID", "uint", 64, {"PRIMARYKEY": "PRIMARYKEY"}), ("CreatedAt", "time", 0, {}),
                 ("UpdatedAt", "time", 0, {}), ("DeletedAt", "time", 0, {"INDEX": "INDEX"}))


def _columns(project: _Project, struct: _Struct, prefix: str = "", seen: frozenset[int] = frozenset(),
             owner: str | None = None, bind: tuple[str, ...] = (),
             ) -> tuple[list[_Column], list[_Relation], list[str]]:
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
            inner_prefix = prefix + tags.get("EMBEDDEDPREFIX", "")
            if kind.gorm_model:
                bases.append("gorm.Model")
                for name, data_type, size, model_tags in _MODEL_FIELDS:
                    columns.append(_Column(name, inner_prefix + to_db_name(name), _shown_type(data_type, size, {}),
                                           fld.line, dict(model_tags), inherited_from="gorm.Model", depth=1,
                                           indexes=[(k, "") for k in model_tags if k == "INDEX"],
                                           bind=(*bind, go_name)))
                continue
            if kind.shown and "." in kind.shown and "TYPE" not in tags and "SERIALIZER" not in tags:
                # A struct of another module: its columns can't be read.
                bases.append(kind.shown)
                continue
            if kind.struct is not None and not kind.slice and id(kind.struct) not in seen:
                inner, inner_relations, inner_bases = _columns(
                    project, kind.struct, inner_prefix, seen | {id(struct)}, kind.struct.name, (*bind, go_name),
                )
                for column in inner:
                    column.declaration_file = column.declaration_file or str(kind.struct.path)
                    column.depth += 1
                columns.extend(inner)
                relations.extend(inner_relations)
                bases.extend([kind.struct.name, *inner_bases])
                continue
        if ignored == "migration":
            # Not a column of the table; a relation still is one, without a constraint.
            if kind.struct is not None and not kind.data_type:
                relations.append(_Relation(go_name, kind.struct, kind.slice, tags, fld.line, migrated=False,
                                           bind=bind))
            continue
        if "SERIALIZER" in tags and kind.data_type not in ("int", "uint", "float", "bool") and not kind.keeps:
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
                indexes=_index_clauses(fld.tag),
                bind=bind,
            ))
        elif kind.struct is not None:
            relations.append(_Relation(go_name, kind.struct, kind.slice, tags, fld.line, bind=bind))
    return columns, relations, bases


def _index_name(table: str, column: str) -> str:
    """``NamingStrategy.IndexName``: ``idx_<table>_<column>``, cut to 64
    characters with a hash at the end when longer (``formatName``)."""
    name = "_".join(("idx", table, to_db_name(column))).replace(".", "_")
    if len(name) > 64:
        name = name[:56] + hashlib.sha1(name.encode("utf-8"), usedforsecurity=False).hexdigest()[:8]
    return name


def _settle_columns(columns: list[_Column], table: str = "") -> list[_Column]:
    """One column per name, at the first field's place, from the field the
    fewest embedded structs down (the first of those); the primary key is
    the tagged fields, else ``id`` / ``ID`` (``schema.go``)."""
    out: list[_Column] = []
    at: dict[str, int] = {}
    for column in columns:
        i = at.get(column.name)
        if i is None:
            at[column.name] = len(out)
            out.append(column)
        elif column.depth < out[i].depth:
            out[i] = column
    tagged = [c for c in out if _truth(c.tags.get("PRIMARYKEY")) or _truth(c.tags.get("PRIMARY_KEY"))]
    if not tagged:
        pk = next((c for c in out if c.name == "id"), None) or next((c for c in out if c.go_name in ("ID", "Id")), None)
        tagged = [pk] if pk is not None else []
    for c in out:
        c.primary = any(c is t for t in tagged)
    # ``ParseIndexes``: ``index`` and ``uniqueIndex`` tags with one name are
    # one index, of the first class given; a unique index of one field makes it unique.
    members: dict[str, list[_Column]] = {}
    classes: dict[str, str] = {}
    for c in out:
        for key, value in c.indexes:
            name, _, options = value.partition(",")
            settings = _settings(options)
            # No name: GORM names it ``idx_<table>_<field or composite>``.
            name = name or _index_name(table, settings.get("COMPOSITE") or c.go_name)
            members.setdefault(name, []).append(c)
            index_class = "UNIQUE" if key == "UNIQUEINDEX" or settings.get("UNIQUE") else settings.get("CLASS", "")
            if not classes.get(name):
                classes[name] = index_class.upper()
    for name, columns_of in members.items():
        if classes[name] == "UNIQUE" and len(columns_of) == 1:
            columns_of[0].unique = True
    return out


@dataclass
class _Config:
    singular: bool = False
    prefix: str = ""
    no_constraints: bool = False
    no_relationships: bool = False
    programs: frozenset[str] = field(default=frozenset(), compare=False)
    """The module paths of the programs the module is built into: the scope
    in which one table name is one table."""
    differs: tuple[str, ...] = field(default=(), compare=False)
    """The programs whose settings differ, when there are several; then only
    the module's own settings are applied."""


_CONFIG_KEYS = (
    "DisableForeignKeyConstraintWhenMigrating",
    "IgnoreRelationshipsWhenMigrating",
    "SingularTable",
    "TablePrefix",
)


def _config(texts: list[str]) -> _Config:
    """The literal settings of ``gorm.Config`` and ``schema.NamingStrategy``.
    Any ``DisableForeignKeyConstraintWhenMigrating: true`` in the modules
    read means the keys are made without constraints."""
    config = _Config()
    for text in texts:
        # Comments and the contents of strings are blank in ``code``.
        code = _mask(text)
        if re.search(r"\bDisableForeignKeyConstraintWhenMigrating\s*:\s*true\b", code):
            config.no_constraints = True
        if re.search(r"\bIgnoreRelationshipsWhenMigrating\s*:\s*true\b", code):
            config.no_relationships = True
        if re.search(r"\bSingularTable\s*:\s*true\b", code):
            config.singular = True
        prefix = re.search(r'\bTablePrefix\s*:\s*(["`])', code)
        if prefix:
            start = prefix.end()
            value = text[start:code.find(prefix.group(1), start)]
            config.prefix = _unquote(value) if prefix.group(1) == '"' else value
    return config


def _table(project: _Project, struct: _Struct, config: _Config) -> str:
    literal = project.methods.get((struct.package, struct.name, "TableName"))
    if literal:
        # ``TablePrefix`` is not added to a ``TableName()``.
        return literal
    name = to_db_name(struct.name)
    return config.prefix + (name if config.singular else plural(name))


def _lookup(model: _Model, name: str) -> _Column | None:
    """``LookUpField``: a column by column name, then by Go name."""
    return next((c for c in model.columns if c.name == name), None) or next(
        (c for c in model.columns if c.go_name == name), None
    )


def _prioritized(model: _Model) -> _Column | None:
    """``PrioritizedPrimaryField``: ``id`` / ``ID`` when it is a primary key,
    else the only primary key, else the auto-increment one of several."""
    primaries = [c for c in model.columns if c.primary]
    named = _lookup(model, "id") or _lookup(model, "ID")
    if named is not None and named.primary:
        return named
    if len(primaries) == 1:
        return primaries[0]
    return next((c for c in primaries if _truth(c.tags.get("AUTOINCREMENT"))), None)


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
    if rel.tags.get("BELONGSTO"):
        # ``belongsTo:`` starts at the belongs side, then falls back to has.
        levels = ["belongs", "has"]
    elif rel.slice:
        levels = ["has"]
    elif target is model:
        levels = ["belongs", "has"]
    else:
        levels = ["has", "belongs"]
    for level in levels:
        # has: the key is in the target and points at this model; belongs: the other way round.
        holder, primary_side = (target, model) if level == "has" else (model, target)
        stem = model.struct.name if level == "has" else rel.name
        on_delete = _on_delete(rel.tags) if rel.migrated else False
        one, has = level == "has" and not rel.slice, level == "has"
        if foreign:
            # ``foreignKey:`` names the keys; without ``references:`` one key
            # points at the prioritized primary key, several at all of them.
            named = [_lookup(holder, n) for n in foreign]
            keys = [k for k in named if k is not None]
            if len(keys) != len(named):
                continue
            all_primary = [c for c in primary_side.columns if c.primary]
            prioritized = _prioritized(primary_side)
            if references:
                looked = [_lookup(primary_side, r) for r in references]
                targets = [p for p in looked if p is not None]
                if len(targets) != len(looked) or len(targets) < len(keys):
                    continue
                targets = targets[:len(keys)]
            elif len(keys) == 1 and prioritized is not None:
                targets = [prioritized]
            elif len(all_primary) == len(keys):
                targets = all_primary
            elif not all_primary and len(keys) == 1 and any("." in b for b in primary_side.bases):
                # A primary key from a struct of another module is not seen.
                targets = []
            else:
                continue
            return _Key(holder, keys, primary_side, targets, on_delete, one=one, has=has, named=True)
        found = [_lookup(primary_side, r) for r in references]
        primaries = [p for p in found if p is not None] if references else [c for c in primary_side.columns if c.primary]
        if references and len(primaries) != len(references):
            continue
        # A primary key from a struct of another module is not seen: the key
        # is still found by its name, and points at an unknown column.
        unseen = not primaries and any("." in b for b in primary_side.bases)
        if not primaries and not unseen:
            continue
        keys = []
        for go_name in [p.go_name for p in primaries] or ["ID"]:
            candidates = [stem + go_name]
            if len(primaries) <= 1:
                candidates += [stem + "ID", stem + "Id", to_db_name(stem + "ID")]
            # The relation's own embedded struct is searched first, then the model.
            hit = next((c for c in (_bound(holder, rel.bind, n) for n in candidates) if c is not None), None) or next(
                (c for c in map(lambda n: _lookup(holder, n), candidates) if c is not None), None)
            if hit is not None:
                keys.append(hit)
        if keys:
            # A key found for some of a composite primary key is kept, and the
            # n-th one found points at the n-th primary field (``primaryFields[idx]``).
            return _Key(holder, keys, primary_side, primaries[:len(keys)], on_delete, one=one, has=has)
    return None


def _bound(model: _Model, bind: tuple[str, ...], name: str) -> _Column | None:
    """``LookUpFieldByBindName``: the field ``name`` in the embedded struct
    ``bind`` leads to, else in the ones around it, not at the top."""
    for depth in range(len(bind), 0, -1):
        hit = next((c for c in model.columns if c.bind == bind[:depth] and c.go_name == name), None)
        if hit is not None:
            return hit
    return None


def build_models(project: _Project, structs: list[_Struct], configs: dict[Path, _Config],
                 app_name: str) -> list[ParsedModel]:
    """The models of ``structs``, each named and keyed with the settings
    ``configs`` gives its Go module."""

    def config_of(struct: _Struct) -> _Config:
        module = project.file_of[id(struct)].module
        return configs.get(module, _Config()) if module is not None else _Config()

    models: dict[int, _Model] = {}
    for struct in structs:
        columns, relations, bases = _columns(project, struct)
        table = _table(project, struct, config_of(struct))
        models[id(struct)] = _Model(struct, _settle_columns(columns, table), relations, bases, table)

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
                if rel.migrated:
                    # ``-:migration`` keeps the relation but GORM creates no join table for it.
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
        differs = config_of(struct).differs
        if differs:
            # One struct, migrated by programs that name its table differently.
            parsed.meta["gormSettings"] = f"differ between {', '.join(differs)}; only its module's own are applied"
        parsed.relationships = relationships.get(id(struct), [])
        rows_of[id(struct)] = rows
        out.append(parsed)

    # A row holds one relation. Single-column keys go first, since they have
    # no other column to use; a composite key is then held by one of its
    # columns still free (``(tenant_id, scope_id)`` next to a ``Tenant`` key on
    # ``tenant_id`` is held by ``scope_id``) and keeps its full tuples. When
    # two keys use one column, the one GORM's default names give comes first.
    by_holder: dict[int, list[_Key]] = {}
    for key in sorted(keys.values(), key=lambda k: (len(k.columns) > 1, k.named)):
        by_holder.setdefault(id(key.holder.struct), []).append(key)
    for group in by_holder.values():
        for key, carrier in zip(group, _carriers([[c.name for c in k.columns] for k in group])):
            if carrier is None:
                # One column, two keys (``SysBaseMenu.Parameters`` and
                # ``SysMenu.Parameters`` on one ``sys_base_menu_id``): the first is shown.
                continue
            _hold(key, carrier, rows_of[id(key.holder.struct)], names, config_of(key.holder.struct))

    taken = {m.name for m in out}
    # A join table a model declares itself is that model (``CREATE TABLE``
    # only runs for a table that isn't there), within the programs that migrate it.
    tables: dict[tuple[frozenset[str], str], ParsedModel] = {
        (config_of(struct).programs, parsed.table_name or ""): parsed for struct, parsed in zip(structs, out)
    }
    for model, rel in joins:
        config = config_of(model.struct)
        if config.no_relationships:
            continue
        table = _join_table_name(rel.tags["MANY2MANY"], config)
        if (config.programs, table) not in tables:
            join = _join_table(table, model, models[id(rel.target)], rel, names, config, app_name, taken)
            tables[(config.programs, table)] = join
            out.append(join)
    return out


def _carriers(keys: list[list[str]]) -> list[str | None]:
    """The column each key is shown on, one key per column: the first of its
    columns still free, else one freed by moving an earlier key to another of
    its own (``(a, b)``, ``(b, c)`` and ``(a, b)`` are held by ``a``, ``c``
    and ``b``). ``None`` for a key whose columns are all held."""
    held: dict[str, int] = {}
    out: list[str | None] = []

    def free(k: int, visited: set[str]) -> bool:
        for column in keys[k]:
            if column in visited:
                continue
            visited.add(column)
            holder = held.get(column)
            if holder is None or free(holder, visited):
                held[column], out[k] = k, column
                return True
        return False

    for k, columns in enumerate(keys):
        out.append(None)
        first = next((c for c in columns if c not in held), None)
        if first is not None:
            held[first], out[k] = k, first
        else:
            free(k, set())
    return out


def _hold(key: _Key, carrier: str, rows: dict[str, ParsedField], names: dict[int, str], config: _Config) -> None:
    for column, referenced in zip(key.columns, key.references):
        # GORM gives the key the data type of the column it points at.
        if "TYPE" not in column.tags:
            rows[column.name].type = referenced.type
    row = rows[carrier]
    row.is_relation = True
    row.related_model = names[id(key.target.struct)]
    single = key.columns[0] if len(key.columns) == 1 else None
    unique = single is not None and (single.unique or (
        single.primary and sum(c.primary for c in key.holder.columns) == 1))
    row.relation_kind = "OneToOneField" if key.one or unique else "ForeignKey"
    row.on_delete = _policy(key.on_delete, config)
    row.key_columns = tuple(c.name for c in key.columns)
    row.references = tuple(c.name for c in key.references)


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
    name, number = table if table not in taken else f"{table}_join", 2
    while name in taken:
        name = f"{table}_join_{number}"
        number += 1
    model = ParsedModel(
        name=name, app_name=app_name,
        file_path=str(owner.struct.path), line_number=rel.line, base_classes=[],
        meta={"joinTable": f"{names[id(owner.struct)]}.{rel.name}"}, orm="gorm", table_name=table,
    )
    taken.add(model.name)

    def keys(side: _Model, option: str) -> list[_Column]:
        given = _names(rel.tags, option)
        found = [_lookup(side, n) for n in given]
        return [k for k in found if k is not None] if given else [c for c in side.columns if c.primary]

    def title(name: str) -> str:
        """``cases.Title(..., cases.NoLower)`` of one word."""
        return name[:1].upper() + name[1:]

    on_delete = _policy(_on_delete(rel.tags), config)
    owner_names: set[str] = set()
    # GORM adds a join field only once: a name both sides give (``TenantID``)
    # is one column, and so are two names with one column name (``TenantId``).
    by_name: dict[str, ParsedField] = {}
    sides: list[tuple[_Model, list[ParsedField], list[_Column]]] = []
    for side, option, join_names, is_owner in ((owner, "FOREIGNKEY", _names(rel.tags, "JOINFOREIGNKEY"), True),
                                               (target, "REFERENCES", _names(rel.tags, "JOINREFERENCES"), False)):
        side_keys = keys(side, option)
        side_rows: list[ParsedField] = []
        for i, key in enumerate(side_keys):
            # The Go names of the join struct's fields (``schema/relationship.go``):
            # a clash with the owner's is resolved first, ``joinReferences`` wins after.
            go_name = title(side.struct.name) + key.go_name
            if not is_owner and go_name in owner_names:
                # A self-reference: ``Friends []*User`` -> ``FriendID``; ``User []User`` -> ``UserIDReference``.
                go_name = _singular(rel.name) + key.go_name if rel.name != side.struct.name else go_name + "Reference"
            if i < len(join_names):
                go_name = title(join_names[i])
            if is_owner:
                owner_names.add(go_name)
            column = to_db_name(go_name)
            row = by_name.get(column)
            if row is None:
                row = ParsedField(name=column, type=key.type, args="NOT NULL", is_relation=False,
                                  line_number=rel.line, nullable=False, primary_key=True)
                by_name[column] = row
                model.fields.append(row)
            side_rows.append(row)
        sides.append((side, side_rows, side_keys))
    # One constraint per side, over all its columns, as for a composite key of a
    # model, held by a row that holds no other. The side with fewer columns
    # picks first: with ``(tenant_id, account_id)`` on the owner and
    # ``tenant_id`` alone on the target, the target's goes on ``tenant_id`` and
    # the owner's on ``account_id``, so both are shown.
    ordered = sorted(sides, key=lambda s: len(s[1]))
    carriers = _carriers([[r.name for r in side_rows] for _, side_rows, _ in ordered])
    for (side, side_rows, side_keys), carrier in zip(ordered, carriers):
        first = by_name.get(carrier) if carrier is not None else None
        if first is not None:
            first.is_relation = True
            first.related_model = names[id(side.struct)]
            first.relation_kind = "ForeignKey"
            first.on_delete = on_delete
            first.key_columns = tuple(r.name for r in side_rows)
            first.references = tuple(k.name for k in side_keys)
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
            # What a relation points at is a table, embedded elsewhere or not,
            # unless the relation is ``-:migration``, which GORM doesn't follow
            # (``ReorderModels``).
            if rel.migrated and id(rel.target) not in chosen:
                chosen.add(id(rel.target))
                queue.append(id(rel.target))
    return sorted((by_id[i] for i in chosen), key=lambda s: (str(s.path), s.line))


# ---------------------------------------------------------------------------
# Workspace
# ---------------------------------------------------------------------------


def _go_mod(go_mod: Path, root: Path) -> tuple[str, set[str]] | None:
    """The module path of ``go_mod`` and the modules its ``require``
    directives name; ``None`` for a link out of ``root`` or a file that can't be read."""
    try:
        if os.path.islink(go_mod):
            go_mod.resolve().relative_to(root)
        # A named pipe would block the read.
        if not stat.S_ISREG(os.stat(go_mod).st_mode):
            return None
        text = go_mod.read_text(encoding="utf-8", errors="replace")
    except (OSError, RuntimeError, ValueError):
        return None
    code = re.sub(r"//[^\n]*", "", text)
    module = _MODULE_RE.search(code)
    if not module:
        return None
    required: set[str] = set()
    for m in _REQUIRE_RE.finditer(code):
        for line in m.group(1).strip().strip("()").splitlines():
            parts = line.split()
            if len(parts) >= 2:
                required.add(parts[0].strip('"'))
    return (module.group(1) or module.group(2)).strip('"'), required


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


def _go_mods(root: Path, max_depth: int | None = None) -> dict[Path, tuple[str, set[str]]]:
    """Every Go module under ``root``: its directory, module path and requires."""
    out: dict[Path, tuple[str, set[str]]] = {}
    for here, filenames in _walk(root, max_depth):
        if "go.mod" in filenames:
            found = _go_mod(here / "go.mod", root)
            if found:
                out[here] = found
    return out


def gorm_modules(root: Path, max_depth: int | None = None) -> dict[Path, str]:
    """Directories under ``root`` whose ``go.mod`` requires GORM, with their module paths."""
    return {here: path for here, (path, required) in _go_mods(root, max_depth).items() if _GORM in required}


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
    go_mods = _go_mods(root_path)
    modules = {here: path for here, (path, required) in go_mods.items() if _GORM in required}
    files: list[_File] = []
    settings: dict[Path, list[str]] = {}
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
            # The settings ``_config`` reads, whatever spacing the literal has
            # (``&gorm.Config {...}``).
            if any(key in text for key in _CONFIG_KEYS):
                settings.setdefault(module, []).append(text)
            # ``type Status string`` alone in a file is still a type of the package.
            if any(word in text for word in ("type", "func", "AutoMigrate", "CreateTable")):
                parsed = _parse_file(path, text)
                parsed.module = module
                files.append(parsed)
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
    configs = _module_configs(go_mods, modules, settings, files)
    return [(str(root_path), m) for m in build_models(project, structs, configs, name)], read


def _module_configs(go_mods: dict[Path, tuple[str, set[str]]], modules: dict[Path, str],
                    settings: dict[Path, list[str]], files: list[_File]) -> dict[Path, _Config]:
    """The settings each GORM module's tables are made with. A program is
    what a module of the workspace depends on (requires or imports), itself
    included, when no other module's takes it in; its settings are those of
    all its modules. A module in one program, or in several that agree,
    takes theirs. One in programs whose settings differ (a shared ``models``
    module) takes only its own, and the programs are named in ``differs``."""
    by_path = {path: here for here, (path, _) in go_mods.items()}
    longest_first = sorted(by_path, key=len, reverse=True)
    uses: dict[Path, set[Path]] = {
        here: {by_path[r] for r in required if r in by_path} for here, (_, required) in go_mods.items()
    }
    for f in files:
        for imported in f.imports.values():
            owner = next((p for p in longest_first if imported == p or imported.startswith(p + "/")), None)
            if f.module is not None and owner is not None and by_path[owner] != f.module:
                uses.setdefault(f.module, set()).add(by_path[owner])

    def closure(start: Path) -> set[Path]:
        seen = {start}
        stack = [start]
        while stack:
            for nxt in uses.get(stack.pop(), ()):
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return seen

    closures = {here: closure(here) for here in go_mods}
    # The largest ones: a closure inside another is part of that program.
    programs: dict[str, set[Path]] = {}
    for here, members in closures.items():
        if not any(members < other for other in closures.values()) and members not in programs.values():
            programs[go_mods[here][0]] = members

    def settings_of(members: set[Path]) -> _Config:
        return _config([text for user, texts in settings.items() if user in members for text in texts])

    program_configs = {name: settings_of(members) for name, members in programs.items()}
    configs: dict[Path, _Config] = {}
    for module in modules:
        mine = sorted(name for name, members in programs.items() if module in members)
        distinct = {program_configs[name] == program_configs[mine[0]] for name in mine}
        if mine and distinct == {True}:
            config = program_configs[mine[0]]
            configs[module] = _Config(config.singular, config.prefix, config.no_constraints, config.no_relationships,
                                      programs=frozenset(mine))
        else:
            own = settings_of({module})
            configs[module] = _Config(own.singular, own.prefix, own.no_constraints, own.no_relationships,
                                      programs=frozenset(mine), differs=tuple(mine))
    return configs


def has_gorm_project(root: Path | str, max_depth: int = 4) -> bool:
    """True when a ``go.mod`` that requires GORM is at most ``max_depth``
    directories below ``root``."""
    return bool(gorm_modules(Path(root).resolve(), max_depth=max_depth))
