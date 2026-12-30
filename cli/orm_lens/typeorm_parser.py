"""TypeORM entities, read from TypeScript source.

A TypeORM model is a class with an ``@Entity()`` decorator; its columns and
relations are decorated properties. They are read as text, with no Node and
no TypeScript compiler. Only packages whose ``package.json`` depends on
``typeorm`` (or a fork such as ``@n8n/typeorm``) are read, and a decorator
counts only when its file imports it from such a module.

Names follow TypeORM's ``DefaultNamingStrategy``: a table is the class name in
snake_case unless ``@Entity`` names it, a column is the property name unless
its decorator names it, and the column of a ``@ManyToOne`` without
``@JoinColumn`` is the property name followed by the target's key
(``author`` -> ``authorId``). A project with a naming strategy of its own may
have other names in the database.

Columns come from the base classes and mixins an entity extends, base first.
Single-table inheritance (``@TableInheritance`` / ``@ChildEntity``) adds a
child's columns to its parent's table, where they are nullable. The join table
of a ``@ManyToMany`` with ``@JoinTable`` is a model of its own.

All the entities of a workspace are one app, since they share one database
and refer to each other across packages.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from typing import TypeVar

from ._text import strip_angle_groups
from .models import ParsedField, ParsedModel, ParsedRelationship

_K = TypeVar("_K")

_SKIP_DIRS = frozenset(
    {
        "node_modules", "dist", "build", "out", "coverage", "vendor", "tmp",
        "test", "tests", "__tests__", "__mocks__", "e2e", "fixtures",
    }
)
_MAX_BYTES = 2_000_000
_TYPEORM_PACKAGE_RE = re.compile(r"(^|/)typeorm$")

_COLUMN_DECORATORS = frozenset(
    {
        "Column", "PrimaryColumn", "PrimaryGeneratedColumn", "CreateDateColumn",
        "UpdateDateColumn", "DeleteDateColumn", "VersionColumn", "ObjectIdColumn", "ViewColumn",
    }
)
_RELATION_DECORATORS = frozenset({"ManyToOne", "OneToOne", "OneToMany", "ManyToMany", "TreeParent"})
_ENTITY_DECORATORS = frozenset({"Entity", "ChildEntity", "ViewEntity"})
_WRAPPER_EXCLUSIONS = _COLUMN_DECORATORS | _RELATION_DECORATORS | _ENTITY_DECORATORS | {
    "JoinColumn", "JoinTable", "Index", "Unique", "TableInheritance",
}
_TYPEORM_NAMES = _WRAPPER_EXCLUSIONS | {"Tree"}
_ON_DELETE = {
    "CASCADE": "CASCADE",
    "SET NULL": "SET_NULL",
    "RESTRICT": "RESTRICT",
    "NO ACTION": "NO_ACTION",
    "SET DEFAULT": "SET_DEFAULT",
    "DEFAULT": "SET_DEFAULT",
}
# The column type TypeORM gives a property when the decorator names none.
_TS_TYPES = {"string": "varchar", "number": "integer", "boolean": "boolean", "Date": "timestamp"}
_CONSTRUCTOR_TYPES = {"String": "varchar", "Number": "integer", "Boolean": "boolean", "Date": "timestamp"}
_DATE_COLUMNS = frozenset({"CreateDateColumn", "UpdateDateColumn", "DeleteDateColumn"})
_MODIFIERS = frozenset(
    {"public", "private", "protected", "readonly", "static", "declare", "override", "abstract", "accessor"}
)

_IDENT = r"[A-Za-z_$][\w$]*"
_CLASS_RE = re.compile(rf"\b(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?class\s+({_IDENT})")
_DECORATOR_RE = re.compile(rf"@\s*({_IDENT}(?:\s*\.\s*{_IDENT})*)")
_FUNCTION_RE = re.compile(rf"\b(?:export\s+)?(?:async\s+)?function\s+({_IDENT})")
_ARROW_RE = re.compile(rf"\b(?:export\s+)?(?:const|let)\s+({_IDENT})\s*(?::[^=]+)?=\s*(?:async\s*)?(?:<[^>]*>\s*)?\(")
_CONST_CALL_RE = re.compile(rf"\b(?:export\s+)?const\s+({_IDENT})\s*=\s*({_IDENT}\s*\()")
_CONST_VALUE_RE = re.compile(rf"\b(?:export\s+)?const\s+({_IDENT})\s*(?::[^=]+)?=\s*([^;\n]+)")
_IMPORT_RE = re.compile(r"\bimport\s+(?:type\s+)?([^;]*?)\s+from\s+(['\"])([^'\"]+)\2")
# The two branches never take the same character, so a failed match is linear.
_STRING_RE = re.compile(r"""(['"`])((?:\\[\s\S]|(?!\1)[^\\\n])*)\1""")
_ESCAPE_RE = re.compile(r"\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|\r\n|[\s\S])")
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
#: After these a ``/`` starts a regular expression, not a division.
_REGEX_AFTER = frozenset("(,=:[!&|?{};+-*%<>~^")
#: Reserved words only: ``of`` and the like are names as well (``of / 2``).
_REGEX_KEYWORDS = frozenset(
    {"return", "typeof", "case", "in", "delete", "void", "throw", "new", "instanceof", "yield", "await", "else", "do"}
)
_CALL_RE = re.compile(rf"\b({_IDENT}(?:\s*\.\s*{_IDENT})*)\s*\(")
_ARROW_TARGET_RE = re.compile(rf"^\(?\s*(?:{_IDENT}\s*(?::\s*[^)]*)?)?\)?\s*=>\s*\(?\s*({_IDENT}(?:\.{_IDENT})*)")
_TEST_FILE_RE = re.compile(r"[.](?:spec|test)[.]ts$")
_OWN_PRIMARY_RE = re.compile(r"Primary[A-Z]\w*")
_MEMBER_NAME_RE = re.compile(rf"\s*({_IDENT}|'[^']*'|\"[^\"]*\")")


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------


def _mask(text: str) -> str:
    """``text`` with comments blanked and the contents of strings replaced by
    ``_``, newlines kept, so that brackets inside them don't count and every
    offset and line is still that of ``text``."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "/" and text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            out[i:j] = " " * (j - i)
            i = j
        elif ch == "/" and text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
        elif ch == "/" and _regex_starts(out, i):
            j = _regex_end(text, i)
            if j < 0:
                i += 1
                continue
            for k in range(i + 1, j):
                out[k] = "_"
            i = j + 1
        elif ch in "'\"":
            j = i + 1
            while j < n and text[j] != ch and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            for k in range(i + 1, min(j, n)):
                if out[k] != "\n":
                    out[k] = "_"
            i = j + 1
        elif ch == "`":
            j, depth = i + 1, 0
            while j < n:
                c = text[j]
                if c == "\\":
                    j += 2
                    continue
                if depth == 0 and c == "`":
                    break
                if c == "$" and text.startswith("${", j):
                    depth += 1
                    j += 2
                    continue
                if depth and c == "{":
                    depth += 1
                elif depth and c == "}":
                    depth -= 1
                j += 1
            for k in range(i + 1, min(j, n)):
                if out[k] != "\n":
                    out[k] = "_"
            i = j + 1
        else:
            i += 1
    return "".join(out)


def _regex_starts(out: list[str], i: int) -> bool:
    """Whether the ``/`` at ``i`` opens a regular expression: it follows an
    operator, an opening bracket or a keyword, not a value it would divide.
    ``out`` is the text masked so far, so comments before it are blanks."""
    k = i - 1
    while k >= 0 and out[k].isspace():
        k -= 1
    if k < 0 or out[k] in _REGEX_AFTER:
        return True
    end = k + 1
    while k >= 0 and (out[k].isalnum() or out[k] in "_$"):
        k -= 1
    return "".join(out[k + 1:end]) in _REGEX_KEYWORDS


def _regex_end(text: str, i: int) -> int:
    """Offset of the ``/`` that closes the regular expression opened at
    ``i``, or -1 when the line ends first (it was a division after all)."""
    j, n, in_class = i + 1, len(text), False
    while j < n:
        c = text[j]
        if c == "\n":
            return -1
        if c == "\\":
            j += 2
            continue
        if c == "[":
            in_class = True
        elif c == "]":
            in_class = False
        elif c == "/" and not in_class:
            return j
        j += 1
    return -1


def _close(code: str, start: int) -> int:
    """Offset of the bracket that closes the one at ``start``."""
    depth = 0
    for i in range(start, len(code)):
        c = code[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth == 0:
                return i
    return len(code) - 1


def _split(code: str, start: int, end: int) -> list[tuple[int, int]]:
    """Spans of the top-level, comma-separated parts of ``code[start:end]``,
    without their surrounding blanks."""
    spans: list[tuple[int, int]] = []
    depth = 0
    begin = start
    for i in range(start, end):
        c = code[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0:
            spans.append((begin, i))
            begin = i + 1
    spans.append((begin, end))
    out = []
    for s, e in spans:
        part = code[s:e]
        if part.strip():
            out.append((s + len(part) - len(part.lstrip()), e - len(part) + len(part.rstrip())))
    return out


def _string(raw: str) -> str | None:
    """The value of a string literal, or ``None``."""
    raw = raw.strip()
    m = _STRING_RE.fullmatch(raw)
    if not m or "${" in raw:
        return None
    value = _ESCAPE_RE.sub(_unescape, m.group(2))
    try:
        # ``😀`` is one character written as two halves.
        return value.encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeDecodeError:
        return value


def _unescape(m: re.Match[str]) -> str:
    """One escape of a string literal; a backslash before a line break is a
    line continuation and gives nothing."""
    s = m.group(1)
    if s[0] in "\r\n  ":
        return ""
    if s[0] in "ux" and len(s) > 1:
        code = int(s[2:-1] if s.startswith("u{") else s[1:], 16)
        return chr(code) if code <= 0x10FFFF else s
    return _ESCAPES.get(s, s)


def _snake(name: str) -> str:
    """TypeORM's ``snakeCase``."""
    name = re.sub(r"([A-Z])([A-Z])([a-z])", r"\1_\2\3", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()


def _camel(name: str) -> str:
    """TypeORM's ``camelCase``: ``author_id`` -> ``authorId``."""
    return re.sub(
        r"^([A-Z])|[\s\-_](\w)", lambda m: m.group(2).upper() if m.group(2) else m.group(1).lower(), name
    )


class _Source:
    def __init__(self, path: Path, text: str) -> None:
        self.path = path
        self.text = text
        self.code = _mask(text)

    def line(self, offset: int) -> int:
        return self.text.count("\n", 0, offset)

    def raw(self, span: tuple[int, int]) -> str:
        return self.text[span[0]:span[1]].strip()

    def obj(self, span: tuple[int, int]) -> dict[str, tuple[int, int]] | None:
        """Keys of the object literal at ``span`` and the spans of their values."""
        start, end = span
        if self.code[start:end].strip()[:1] != "{":
            return None
        start = self.code.index("{", start)
        close = _close(self.code, start)
        out: dict[str, tuple[int, int]] = {}
        for s, e in _split(self.code, start + 1, close):
            m = re.match(rf"(?:({_IDENT})|(['\"])(.+?)\2)\s*:\s*", self.text[s:e])
            if m:
                out[m.group(1) or m.group(3)] = (s + m.end(), e)
            elif re.fullmatch(_IDENT, self.text[s:e].strip()):
                out[self.text[s:e].strip()] = (s, e)
        return out


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


@dataclass
class _Decorator:
    name: str
    args: list[tuple[int, int]]
    start: int
    end: int


@dataclass
class _Member:
    name: str
    line: int
    decorators: list[_Decorator]
    ts_type: str
    source: _Source


@dataclass
class _Class:
    name: str
    source: _Source
    line: int
    decorators: list[_Decorator]
    base: str | None
    mixins: list[str] = field(default_factory=list)
    members: list[_Member] = field(default_factory=list)


@dataclass
class _File:
    source: _Source
    classes: list[_Class]
    imports: dict[str, tuple[str, str]]
    """Local name -> (module, imported name)."""
    typeorm: dict[str, str]
    """Local name of a decorator imported from TypeORM -> its TypeORM name."""
    functions: dict[str, tuple[int, int]]
    """Top-level functions and arrow functions -> span of their body."""
    mixins: dict[str, _Class]
    compositions: dict[str, tuple[list[str], str]]
    """``const X = a(b(Base))`` -> (["b", "a"], "Base")."""
    constants: dict[str, str]
    params: dict[str, list[str]]
    """Parameter names of the functions."""


def _decorators(src: _Source, start: int, end: int) -> list[_Decorator]:
    out = []
    code = src.code
    for m in _DECORATOR_RE.finditer(code, start, end):
        name = re.sub(r"\s+", "", m.group(1))
        i = m.end()
        while i < end and code[i].isspace():
            i += 1
        args: list[tuple[int, int]] = []
        stop = m.end()
        if i < end and code[i] == "(":
            close = _close(code, i)
            args = _split(code, i + 1, close)
            stop = close + 1
        out.append(_Decorator(name, args, m.start(), stop))
    return out


def _depths(code: str) -> list[int]:
    out = [0] * (len(code) + 1)
    depth = 0
    for i, c in enumerate(code):
        out[i] = depth
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth = max(depth - 1, 0)
    out[len(code)] = depth
    return out


def _type_end(code: str, start: int, end: int) -> int:
    """End of a property's type annotation that starts at ``start``."""
    depth = 0
    i = start
    while i < end:
        c = code[i]
        if c in "([{<":
            depth += 1
        elif c in ")]}>" and not (c == ">" and code[i - 1] == "="):
            depth -= 1
            if depth < 0:
                return i
        elif depth == 0 and (c == ";" or (c == "=" and code[i + 1:i + 2] != ">")):
            return i
        elif depth == 0 and c == "\n":
            before = code[start:i].rstrip()
            after = code[i:end].lstrip()
            if before and before[-1] not in "|&,:" and after[:1] not in ("|", "&", "."):
                return i
        i += 1
    return end


def _members(src: _Source, depths: list[int], start: int, end: int) -> list[_Member]:
    """Decorated properties of the class body between the braces at
    ``start`` and ``end``."""
    code = src.code
    level = depths[start] + 1
    decorators = [d for d in _decorators(src, start, end) if depths[d.start] == level]
    groups: list[list[_Decorator]] = []
    for d in decorators:
        if groups and not code[groups[-1][-1].end:d.start].strip():
            groups[-1].append(d)
        else:
            groups.append([d])
    out = []
    for group in groups:
        i = group[-1].end
        while True:
            m = _MEMBER_NAME_RE.match(code, i)
            if not m:
                break
            word = src.text[m.start(1):m.end(1)]
            if word in _MODIFIERS and re.match(r"\s*[A-Za-z_$'\"]", code[m.end():m.end() + 80]):
                i = m.end()
                continue
            j = m.end()
            while j < end and code[j] in " \t?!":
                j += 1
            if j < end and code[j] == "=" and code[j + 1:j + 2] not in ("=", ">"):
                # ``@Column("varchar") status = "open"``: no annotation; the
                # initializer is TypeScript's, not a database default.
                out.append(_Member(word.strip("'\""), src.line(m.start(1)), group, "", src))
                break
            if j >= end or code[j] != ":":
                break
            stop = _type_end(code, j + 1, end)
            out.append(_Member(word.strip("'\""), src.line(m.start(1)), group, src.text[j + 1:stop].strip(), src))
            break
    return out


def _composition(expr: str) -> tuple[str | None, list[str]]:
    """``a(b(Base))`` -> ("Base", ["b", "a"]), innermost first; ``Base`` -> ("Base", [])."""
    expr = expr.strip()
    calls: list[str] = []
    while True:
        m = re.match(rf"({_IDENT}(?:\s*\.\s*{_IDENT})*)\s*\((.*)\)$", expr, re.S)
        if not m:
            break
        calls.insert(0, re.sub(r"\s+", "", m.group(1)).rsplit(".", 1)[-1])
        inner = m.group(2)
        args = _split(_mask(inner), 0, len(inner))
        if not args:
            return None, calls
        expr = inner[args[0][0]:args[0][1]].strip()
    m = re.fullmatch(rf"({_IDENT}(?:\s*\.\s*{_IDENT})*)", expr)
    return (re.sub(r"\s+", "", m.group(1)).rsplit(".", 1)[-1] if m else None), calls


def _class_at(src: _Source, depths: list[int], m: re.Match[str], ends: dict[int, _Decorator]) -> _Class | None:
    code = src.code
    i = m.end()
    angle = paren = 0
    body = extends_at = implements_at = -1
    while i < len(code):
        c = code[i]
        if c == "<":
            angle += 1
        elif c == ">" and code[i - 1] != "=":
            angle -= 1
        elif c == "(":
            paren += 1
        elif c == ")":
            paren -= 1
        elif c == "{" and angle <= 0 and paren == 0:
            body = i
            break
        elif angle <= 0 and paren == 0 and not re.match(r"[\w$]", code[i - 1]):
            if code.startswith("extends", i) and not re.match(r"[\w$]", code[i + 7:i + 8]):
                extends_at = i + len("extends")
            elif code.startswith("implements", i) and not re.match(r"[\w$]", code[i + 10:i + 11]):
                implements_at = i
        i += 1
    if body < 0:
        return None
    base: str | None = None
    mixins: list[str] = []
    if extends_at >= 0:
        stop = implements_at if implements_at > extends_at else body
        # Type arguments go innermost first, however deep:
        # ``IdModel<A<X>, Partial<B<X>>>`` -> ``IdModel``. The ``>`` of an
        # arrow (``Base<() => string>``) closes nothing.
        expr = strip_angle_groups(src.text[extends_at:stop].replace("=>", "\0"))
        base, mixins = _composition(expr.replace("\0", "=>"))
    # The decorators right before ``class`` (or ``export``).
    decorators: list[_Decorator] = []
    p = m.start()
    while True:
        q = p
        while q > 0 and code[q - 1].isspace():
            q -= 1
        d = ends.get(q)
        if d is None:
            break
        decorators.insert(0, d)
        p = d.start
    cls = _Class(m.group(1), src, src.line(m.start(1)), decorators, base, mixins)
    cls.members = _members(src, depths, body, _close(code, body))
    return cls


def _skip_type_parameters(code: str, i: int) -> int:
    """Offset of the first non-blank character after ``<...>`` at ``i``, or
    after the blanks at ``i`` when there are no type parameters."""
    while i < len(code) and code[i].isspace():
        i += 1
    if code[i:i + 1] != "<":
        return i
    depth = 0
    while i < len(code):
        c = code[i]
        if c == "<":
            depth += 1
        elif c == ">" and code[i - 1] != "=":
            depth -= 1
            if depth == 0:
                i += 1
                break
        i += 1
    while i < len(code) and code[i].isspace():
        i += 1
    return i if i < len(code) else -1


def _parse_file(path: Path, text: str) -> _File:
    src = _Source(path, text)
    code = src.code
    depths = _depths(code)
    imports: dict[str, tuple[str, str]] = {}
    typeorm: dict[str, str] = {}
    for m in _IMPORT_RE.finditer(code):
        module = text[m.start(3):m.end(3)]
        clause = text[m.start(1):m.end(1)]
        is_typeorm = bool(_TYPEORM_PACKAGE_RE.search(module))
        named = re.search(r"\{([^}]*)\}", clause)
        for part in (named.group(1).split(",") if named else []):
            part = re.sub(r"^\s*type\s+", "", part).strip()
            if not part:
                continue
            imported, _, local = part.partition(" as ")
            imported, local = imported.strip(), (local or imported).strip()
            imports[local] = (module, imported)
            if is_typeorm and imported in _TYPEORM_NAMES:
                typeorm[local] = imported
        star = re.search(rf"\*\s+as\s+({_IDENT})", clause)
        if star:
            imports[star.group(1)] = (module, "*")
            if is_typeorm:
                for name in _TYPEORM_NAMES:
                    typeorm[f"{star.group(1)}.{name}"] = name

    ends = {d.end: d for d in _decorators(src, 0, len(code))}

    functions: dict[str, tuple[int, int]] = {}
    params: dict[str, list[str]] = {}
    mixins: dict[str, _Class] = {}
    for regex in (_FUNCTION_RE, _ARROW_RE):
        for m in regex.finditer(code):
            if depths[m.start()] != 0:
                continue
            # Past type parameters, which can hold parentheses of their own:
            # ``function mixin<T extends new (...args: any[]) => {}>(base: T)``.
            paren = _skip_type_parameters(code, m.end() - 1 if code[m.end() - 1] == "(" else m.end())
            if paren < 0 or code[paren] != "(":
                continue
            after = _close(code, paren) + 1
            arrow = re.match(r"\s*(?::[^{=]*)?=>\s*", code[after:after + 400])
            if regex is _ARROW_RE:
                if not arrow:
                    continue
                begin = after + arrow.end()
                if code[begin:begin + 1] in ("(", "{"):
                    stop = _close(code, begin) + 1
                else:
                    stop = code.find("\n", begin)
            else:
                begin = code.find("{", after)
                if begin < 0:
                    continue
                stop = _close(code, begin) + 1
            if stop <= 0:
                stop = len(code)
            functions[m.group(1)] = (begin, stop)
            params[m.group(1)] = [
                p.group(1)
                for s, e in _split(code, paren + 1, after - 1)
                if (p := re.match(rf"(?:\.\.\.)?\s*({_IDENT})", code[s:e]))
            ]
            inner = _CLASS_RE.search(code, begin, stop)
            if inner:
                cls = _class_at(src, depths, inner, ends)
                if cls is not None and cls.members:
                    # Named after the mixin: its class is a local ``Derived``.
                    cls.name = m.group(1)
                    mixins[m.group(1)] = cls

    classes = []
    for m in _CLASS_RE.finditer(code):
        if depths[m.start()] == 0:
            cls = _class_at(src, depths, m, ends)
            if cls is not None:
                classes.append(cls)

    compositions: dict[str, tuple[list[str], str]] = {}
    for m in _CONST_CALL_RE.finditer(code):
        if depths[m.start()] != 0:
            continue
        paren = code.find("(", m.start(2))
        base, calls = _composition(text[m.start(2):_close(code, paren) + 1])
        if base and calls:
            compositions[m.group(1)] = (calls, base)

    constants = {
        m.group(1): text[m.start(2):m.end(2)].strip().rstrip(";")
        for m in _CONST_VALUE_RE.finditer(code)
        if depths[m.start()] == 0
    }
    return _File(src, classes, imports, typeorm, functions, mixins, compositions, constants, params)


# ---------------------------------------------------------------------------
# Project
# ---------------------------------------------------------------------------


@dataclass
class _ColumnKind:
    """A decorator that makes a column: TypeORM's own, or a function of the
    project that calls one (``@JsonColumn()``)."""

    builtin: str
    type: str | None = None


@dataclass
class _Column:
    member: _Member
    name: str
    type: str
    nullable: bool
    primary: bool
    unique: bool
    default: str | None


def _module_path(path: Path, module: str, among: Collection[Path]) -> Path | None:
    """The file of ``among`` that a relative import in ``path`` names."""
    if not module.startswith("."):
        return None
    base = Path(os.path.normpath(path.parent / module))
    candidates = [base.with_name(base.name + ".ts"), base / "index.ts", base]
    # ``./order-base.js`` names ``order-base.ts`` in TypeScript.
    for js, ts in ((".js", ".ts"), (".mjs", ".mts"), (".cjs", ".cts")):
        if base.name.endswith(js):
            candidates.insert(0, base.with_name(base.name[: -len(js)] + ts))
    for candidate in candidates:
        if candidate in among:
            return candidate
    return None


@dataclass
class _Exports:
    """What a file declares and passes on, for following an import."""

    declared: set[str]
    named: dict[str, tuple[str, str]]
    """``export { A as B } from "./m"`` -> {"B": ("./m", "A")}."""
    star: list[str]
    """``export * from "./m"``."""


_EXPORT_STAR_RE = re.compile(r"""\bexport\s*\*\s*from\s*['"]([^'"]+)['"]""")
_EXPORT_NAMED_RE = re.compile(r"""\bexport\s*(?:type\s*)?\{([^}]*)\}\s*from\s*['"]([^'"]+)['"]""")


def _exports(text: str) -> _Exports:
    # Matched on the masked text, so a commented-out export counts for
    # nothing; module names are read at the same offsets of ``text``.
    code = _mask(text)
    declared = {m.group(1) for regex in (_FUNCTION_RE, _ARROW_RE) for m in regex.finditer(code)}
    named: dict[str, tuple[str, str]] = {}
    for m in _EXPORT_NAMED_RE.finditer(code):
        module = text[m.start(2):m.end(2)]
        for part in m.group(1).split(","):
            names = re.split(r"\s+as\s+", part.strip())
            if names[0]:
                named[names[-1].strip()] = (module, names[0].strip())
    star = [text[m.start(1):m.end(1)] for m in _EXPORT_STAR_RE.finditer(code)]
    return _Exports(declared, named, star)


class _Project:
    def __init__(
        self, files: list[_File], root: Path, sources: Collection[Path] = (),
        exports: dict[Path, _Exports] | None = None,
    ) -> None:
        self.files = files
        self.root = root
        self.by_path = {f.source.path: f for f in files}
        self.sources = set(sources) | set(self.by_path)
        """Every TypeScript file read, parsed or not."""
        self.exports = dict(exports or {})
        for f in files:
            self.exports.setdefault(f.source.path, _exports(f.source.text))
        self.classes: dict[str, list[tuple[_File, _Class]]] = {}
        for f in files:
            for cls in f.classes:
                self.classes.setdefault(cls.name, []).append((f, cls))
        self.mixins = {name: (f, cls) for f in files for name, cls in f.mixins.items()}
        self.compositions = {name: (f, c) for f in files for name, c in f.compositions.items()}
        self.kinds: dict[tuple[Path, str], _ColumnKind] = {}
        """Column decorators of the project, by file and function name."""
        self.kind_names: dict[str, _ColumnKind] = {}
        self._column_kinds()
        self.entity_kinds: dict[tuple[Path, str], int] = {}
        """Entity decorators of the project -> index of the parameter they
        pass on as the table's name, -1 for none."""
        self.entity_kind_names: dict[str, int] = {}
        self._entity_kinds()

    def _entity_kinds(self) -> None:
        """Functions of the project that call ``Entity()``
        (``FeatureFlagEntity(flag, name)``)."""
        for f in self.files:
            for name, (start, stop) in f.functions.items():
                if name in _WRAPPER_EXCLUSIONS or f.typeorm.get(name) == "Tree":
                    continue
                # ``Entity(...)`` or ``orm.Entity(...)`` after ``import * as orm``.
                for m in _CALL_RE.finditer(f.source.code[start:stop]):
                    if f.typeorm.get(re.sub(r"\s+", "", m.group(1))) != "Entity":
                        continue
                    paren = start + m.end() - 1
                    args = _split(f.source.code, paren + 1, _close(f.source.code, paren))
                    first = f.source.raw(args[0]) if args else ""
                    params = f.params.get(name, [])
                    index = params.index(first) if first in params else -1
                    self.entity_kinds[(f.source.path, name)] = index
                    self.entity_kind_names.setdefault(name, index)
                    break

    def _column_kinds(self) -> None:
        """Functions of the project whose body calls a column decorator."""
        changed = True
        while changed:
            changed = False
            for f in self.files:
                for name, (start, stop) in f.functions.items():
                    if (f.source.path, name) in self.kinds or name in _WRAPPER_EXCLUSIONS:
                        continue
                    if f.typeorm.get(name) == "Tree":
                        continue
                    for m in _CALL_RE.finditer(f.source.code[start:stop]):
                        called = re.sub(r"\s+", "", m.group(1))
                        builtin = f.typeorm.get(called)
                        inner = self.column_kind(f, called) if called != name else None
                        if builtin in _COLUMN_DECORATORS:
                            kind = _ColumnKind(builtin)
                        elif inner is not None:
                            kind = _ColumnKind(inner.builtin, inner.type)
                        else:
                            continue
                        t = re.search(r"\btype\s*:\s*([^,}\n]+)", f.source.text[start:stop])
                        if t:
                            kind.type = self.type_value(f, t.group(1)) or kind.type
                        self.kinds[(f.source.path, name)] = kind
                        self.kind_names.setdefault(name, kind)
                        changed = True
                        break

    def _lookup(self, f: _File, local: str, table: dict[tuple[Path, str], _K], by_name: dict[str, _K]) -> _K | None:
        """What ``table`` has for the function that ``local`` names in file
        ``f``, followed through its import (``import { JsonColumn } from
        "./columns"``, ``cols.JsonColumn`` from ``import * as cols``). Only a
        name that leads nowhere the project can read (a package alias) falls
        back to any function of that name."""
        head, _, short = local.rpartition(".")
        module: str | None = None
        if head:
            imported = f.imports.get(head.split(".")[0])
            if imported is not None and imported[1] == "*":
                module = imported[0]
            name = short
        elif local in f.imports:
            module, name = f.imports[local]
        else:
            name = local
            if (f.source.path, name) in table:
                return table[(f.source.path, name)]
            if name in f.functions:
                return None
        if module is not None and module.startswith("."):
            path = self.module_path(f, module)
            found = self.origin(path, name) if path is not None else None
            if found is not None:
                # The file that declares it, through ``export * from`` and
                # ``export { X } from``: a wrapper there, or not one at all.
                return table.get(found)
        return by_name.get(name)

    def origin(self, path: Path, name: str) -> tuple[Path, str] | None:
        """The file that declares the function ``name`` that ``path``
        exports, and its name there, following re-exports; ``None`` when the
        trail leaves the files read. Each binding is visited once, so barrels
        that re-export each other cost no more than their count, and the walk
        keeps its own stack, so a long chain of them can't overflow Python's."""
        seen: set[tuple[Path, str]] = set()
        stack = [(path, name)]
        while stack:
            path, name = stack.pop()
            exports = self.exports.get(path)
            if exports is None or (path, name) in seen:
                continue
            seen.add((path, name))
            if name in exports.declared:
                return path, name
            if name in exports.named:
                # ``export { A as B } from`` names one place; the stars don't count.
                module, original = exports.named[name]
                target = _module_path(path, module, self.sources)
                if target is not None:
                    stack.append((target, original))
                continue
            # The first ``export * from`` that has it wins, so the first is
            # taken off the stack first.
            for module in reversed(exports.star):
                target = _module_path(path, module, self.sources)
                if target is not None:
                    stack.append((target, name))
        return None

    def column_kind(self, f: _File, local: str) -> _ColumnKind | None:
        return self._lookup(f, local, self.kinds, self.kind_names)

    def entity_kind(self, f: _File, local: str) -> int | None:
        return self._lookup(f, local, self.entity_kinds, self.entity_kind_names)

    def type_value(self, f: _File, raw: str) -> str | None:
        """A column type written as a literal, or as a constant that holds
        one (``"simple-json | json"`` for a choice between two)."""
        raw = raw.strip()
        literal = _string(raw)
        if literal is not None:
            return literal
        if not re.fullmatch(_IDENT, raw):
            return None
        # ``type: String`` names the type by its constructor.
        if raw in _CONSTRUCTOR_TYPES:
            return _CONSTRUCTOR_TYPES[raw]
        value = f.constants.get(raw)
        if value is None and raw in f.imports:
            module = self.module(f, f.imports[raw][0])
            value = module.constants.get(f.imports[raw][1]) if module else None
        if value is not None:
            # ``cond ? 'simple-json' : 'json'``: the choices, not the condition.
            choices = _split(_mask(value), 0, len(value))
            value = value.split("?", 1)[1] if "?" in _mask(value) and len(choices) == 1 else value
            found = [s for s in (_string(m.group(0)) for m in _STRING_RE.finditer(value)) if s]
            if found and len(set(found)) <= 3:
                return " | ".join(dict.fromkeys(found))
        return raw

    def module(self, f: _File, module: str) -> _File | None:
        """The parsed file a relative import names."""
        # Resolved among every file, as TypeScript does: ``./helpers`` is
        # ``helpers.ts`` even when only ``helpers/index.ts`` was parsed.
        path = self.module_path(f, module)
        return self.by_path.get(path) if path is not None else None

    def module_path(self, f: _File, module: str, among: Collection[Path] | None = None) -> Path | None:
        """The file of the project a relative import names."""
        return _module_path(f.source.path, module, self.sources if among is None else among)

    def resolve(self, f: _File, name: str) -> tuple[_File, _Class] | None:
        """The class ``name`` refers to in file ``f``; ``billing.Account``
        goes through ``import * as billing``."""
        head, _, short = name.rpartition(".")
        if head:
            namespace = f.imports.get(head.split(".")[0])
            if namespace is not None and namespace[1] == "*":
                target = self.module(f, namespace[0])
                if target is not None:
                    for cls in target.classes:
                        if cls.name == short:
                            return target, cls
            name = short
        for g, cls in self.classes.get(name, []):
            if g is f:
                return g, cls
        if name in f.imports:
            module, imported = f.imports[name]
            target = self.module(f, module)
            if target is not None:
                for cls in target.classes:
                    if cls.name == imported:
                        return target, cls
            if imported != "*":
                name = imported
        found = self.classes.get(name, [])
        if not found:
            return None
        return sorted(found, key=lambda fc: (not self.is_entity(*fc), str(fc[0].source.path)))[0]

    def decorator(self, f: _File, d: _Decorator) -> str | None:
        """TypeORM's name for decorator ``d`` of file ``f``, the name of a
        column decorator of the project, or ``None``."""
        if d.name in f.typeorm:
            return f.typeorm[d.name]
        if self.entity_kind(f, d.name) is not None:
            return "Entity"
        return d.name.rsplit(".", 1)[-1] if self.column_kind(f, d.name) is not None else None

    def is_entity(self, f: _File, cls: _Class) -> bool:
        return any(self.decorator(f, d) in _ENTITY_DECORATORS for d in cls.decorators)

    def ancestors(self, f: _File, cls: _Class) -> list[tuple[_File, _Class]]:
        """The classes and mixins whose members ``cls`` has, base first and
        ``cls`` last."""
        out: list[tuple[_File, _Class]] = []
        seen: set[int] = set()

        def visit(g: _File, c: _Class) -> None:
            if id(c) in seen:
                return
            seen.add(id(c))
            if c.base:
                visit_name(g, c.base)
            for mixin in c.mixins:
                add_mixin(mixin)
            out.append((g, c))

        def add_mixin(name: str) -> None:
            hit = self.mixins.get(name)
            if hit is not None and id(hit[1]) not in seen:
                seen.add(id(hit[1]))
                out.append(hit)

        def visit_name(g: _File, name: str) -> None:
            hit = self.resolve(g, name)
            if hit is not None:
                visit(*hit)
                return
            composed = self.compositions.get(name)
            if composed is None and name in g.imports:
                composed = self.compositions.get(g.imports[name][1])
            if composed is not None and name not in seen_names:
                seen_names.add(name)
                h, (calls, base) = composed
                visit_name(h, base)
                for call in calls:
                    add_mixin(call)

        seen_names: set[str] = set()
        visit(f, cls)
        return out


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


def _entity_options(project: _Project, f: _File, cls: _Class) -> tuple[str, dict[str, str]]:
    """The entity decorator of ``cls`` and its string options."""
    for d in cls.decorators:
        name = project.decorator(f, d)
        if name not in _ENTITY_DECORATORS:
            continue
        options: dict[str, str] = {}
        if d.name not in f.typeorm:
            # A project's own wrapper: the table is the argument it passes on.
            index = project.entity_kind(f, d.name)
            literal = _string(f.source.raw(d.args[index])) if index is not None and 0 <= index < len(d.args) else None
            if literal:
                options["name"] = literal
            return name, options
        for span in d.args:
            literal = _string(f.source.raw(span))
            if literal is not None:
                options.setdefault("name", literal)
                continue
            for key, value in (f.source.obj(span) or {}).items():
                text = _string(f.source.raw(value))
                # ``@Entity("orders", { name: "x" })``: the positional name wins.
                if text is not None and not (key == "name" and "name" in options):
                    options[key] = text
        return name, options
    return "", {}


def _options(src: _Source, d: _Decorator) -> dict[str, str]:
    """Raw texts of the options object among a decorator's arguments."""
    for span in reversed(d.args):
        obj = src.obj(span)
        if obj is not None:
            return {k: src.raw(v) for k, v in obj.items()}
    return {}


def _bool(raw: str | None) -> bool | None:
    return {"true": True, "false": False}.get((raw or "").strip())


def _default(raw: str) -> str:
    """A default as written, or the SQL a ``() => "now()"`` returns."""
    raw = raw.strip()
    m = re.match(r"^\(\s*\)\s*=>\s*(.+)$", raw, re.S)
    if m:
        inner = m.group(1).strip()
        literal = _string(inner)
        return literal if literal is not None else inner
    return raw


def _column(project: _Project, f: _File, member: _Member, decorator: str, d: _Decorator) -> _Column:
    src = member.source
    options = _options(src, d)
    # Built in only when imported from TypeORM: ``JsonColumn as Column`` is the wrapper.
    kind = None if d.name in f.typeorm else project.column_kind(f, d.name)
    builtin = kind.builtin if kind else decorator
    positional = [_string(src.raw(span)) for span in d.args if src.obj(span) is None]
    column_type: str | None = None
    if "type" in options:
        column_type = project.type_value(f, options["type"])
    if column_type is None:
        column_type = next((p for p in positional if p), None)
        if builtin == "PrimaryGeneratedColumn":
            column_type = "uuid" if column_type == "uuid" else "integer"
    if column_type is None and kind is not None and kind.type:
        column_type = kind.type
    if column_type is None and builtin in _DATE_COLUMNS:
        column_type = "timestamp"
    if column_type is None and builtin == "VersionColumn":
        column_type = "integer"
    if column_type is None:
        ts = re.sub(r"\s*\|\s*(?:null|undefined)\b", "", member.ts_type).strip()
        # A union of string literals is a string to TypeORM.
        if re.fullmatch(r"""(?:'[^']*'|"[^"]*")(?:\s*\|\s*(?:'[^']*'|"[^"]*"))*""", ts):
            ts = "string"
        column_type = _TS_TYPES.get(ts, ts or "unknown")
    length = options.get("length")
    if length and "(" not in column_type:
        column_type = f"{column_type}({_string(length) or length})"
    elif options.get("precision") and "(" not in column_type:
        scale = options.get("scale")
        column_type = f"{column_type}({options['precision']}{f', {scale}' if scale else ''})"
    if _bool(options.get("array")):
        column_type += "[]"
    primary = builtin in ("PrimaryColumn", "PrimaryGeneratedColumn") or bool(_bool(options.get("primary")))
    nullable = _bool(options.get("nullable"))
    if nullable is None:
        nullable = builtin == "DeleteDateColumn"
    default = options.get("default")
    return _Column(
        member=member,
        name=_string(options.get("name", "")) or member.name,
        type=column_type,
        nullable=bool(nullable) and not primary,
        primary=primary,
        unique=bool(_bool(options.get("unique"))),
        default=_default(default) if default is not None else None,
    )


def _target(src: _Source, d: _Decorator) -> str | None:
    """Class name a relation decorator points at."""
    if not d.args:
        return None
    raw = src.raw(d.args[0])
    literal = _string(raw)
    if literal is not None:
        return literal
    m = _ARROW_TARGET_RE.match(raw)
    if m:
        # ``() => billing.Account`` keeps its namespace for ``resolve``.
        return m.group(1)
    return raw if re.fullmatch(_IDENT, raw) else None


@dataclass
class _Table:
    """A table: an entity class, or the join table of a ``@ManyToMany``."""

    table: str
    model: ParsedModel
    bare: str = ""
    """The table's name without its schema."""
    schema: str | None = None
    columns: dict[str, _Column] = field(default_factory=dict)
    """By property name."""
    fields: dict[str, ParsedField] = field(default_factory=dict)
    """By column name."""

    def primary_columns(self) -> list[_Column]:
        return [c for c in self.columns.values() if c.primary]


def _args(column: _Column) -> str:
    parts = []
    if not column.nullable:
        parts.append("NOT NULL")
    if column.unique:
        parts.append("UNIQUE")
    if column.default is not None:
        parts.append(f"DEFAULT {column.default}")
    return " ".join(parts)


def _unique_properties(project: _Project, f: _File, cls: _Class, members: list[tuple[_File, _Member]]) -> set[str]:
    """Properties a unique key covers alone: ``@Unique()`` or
    ``@Index({ unique: true })`` on the property, or on the class with one
    column. A partial index (``where``) doesn't count."""
    out: set[str] = set()
    for g, member in members:
        for d in member.decorators:
            name = project.decorator(g, d)
            options = _options(member.source, d)
            if name == "Unique" or (name == "Index" and _bool(options.get("unique")) and "where" not in options):
                out.add(member.name)
    for d in cls.decorators:
        name = project.decorator(f, d)
        if name not in ("Unique", "Index"):
            continue
        options = _options(f.source, d)
        if name == "Index" and (not _bool(options.get("unique")) or "where" in options):
            continue
        for span in d.args:
            raw = f.source.raw(span)
            if raw.startswith("["):
                names = [_string(m.group(0)) for m in _STRING_RE.finditer(raw)]
                if len(names) == 1 and names[0]:
                    out.add(names[0])
    return out


def build_models(project: _Project, app_name: str) -> list[ParsedModel]:
    entities = [(f, cls) for f in project.files for cls in f.classes if project.is_entity(f, cls)]
    counts = Counter(cls.name for _, cls in entities)
    # A class name shared by two entities gets the file's path in front, and a
    # number when even that is taken (``a-b/entry.ts`` and ``a_b/entry.ts``).
    names: dict[int, str] = {id(cls): cls.name for _, cls in entities if counts[cls.name] == 1}
    used = set(names.values())
    for f, cls in entities:
        if id(cls) in names:
            continue
        rel = f.source.path.relative_to(project.root).with_suffix("").as_posix()
        base = re.sub(r"\W+", "_", f"{rel}_{cls.name}").strip("_")
        candidate, number = base, 2
        while candidate in used:
            candidate = f"{base}_{number}"
            number += 1
        names[id(cls)] = candidate
        used.add(candidate)

    # Single-table inheritance: a @ChildEntity lives in its parent's table.
    owner: dict[int, tuple[_File, _Class]] = {}
    for f, cls in entities:
        if _entity_options(project, f, cls)[0] != "ChildEntity":
            owner[id(cls)] = (f, cls)
    for f, cls in entities:
        if id(cls) not in owner:
            for _, parent in reversed(project.ancestors(f, cls)[:-1]):
                if id(parent) in owner:
                    owner[id(cls)] = owner[id(parent)]
                    break

    tables: dict[int, _Table] = {}
    for f, cls in entities:
        if owner.get(id(cls)) != (f, cls):
            continue
        decorator, options = _entity_options(project, f, cls)
        bare = options.get("name") or _snake(cls.name)
        schema = options.get("schema") or None
        full = f"{schema}.{bare}" if schema else bare
        meta = {"view": "true"} if decorator == "ViewEntity" else {}
        if schema:
            meta["schema"] = schema
        model = ParsedModel(
            name=names[id(cls)],
            app_name=app_name,
            file_path=str(f.source.path),
            line_number=cls.line,
            base_classes=[cls.base] if cls.base else [],
            meta=meta,
            orm="typeorm",
            table_name=full,
        )
        tables[id(cls)] = _Table(full, model, bare, schema)

    relations: list[tuple[_Table, _File, _Member, _Decorator, str]] = []
    for f, cls in entities:
        hit = owner.get(id(cls))
        if hit is None:
            continue
        table = tables[id(hit[1])]
        child = (f, cls) != hit
        chain = project.ancestors(f, cls)
        if child:
            # Only what the child adds: its parent's columns are there already.
            inherited = {id(c) for _, c in project.ancestors(*hit)}
            chain = [(g, c) for g, c in chain if id(c) not in inherited]
        members: dict[str, tuple[_File, _Member, _Class]] = {}
        for g, c in chain:
            for member in c.members:
                members[member.name] = (g, member, c)
        unique = _unique_properties(project, f, cls, [(g, m) for g, m, _ in members.values()])
        for g, member, declared in members.values():
            for d in member.decorators:
                name = project.decorator(g, d)
                if name in _RELATION_DECORATORS:
                    relations.append((table, g, member, d, name))
                    break
                # A project's own primary-key decorator that adds the column
                # at run time (Vendure's ``@PrimaryGeneratedId()``).
                if name is None and _OWN_PRIMARY_RE.fullmatch(d.name.rsplit(".", 1)[-1]):
                    name = "PrimaryColumn"
                if name is None or (name not in _COLUMN_DECORATORS and project.column_kind(g, d.name) is None):
                    continue
                # ``@Column(() => Name)`` embeds another class's columns; not read yet.
                first = d.args[0] if d.args else None
                if first and member.source.obj(first) is None and "=>" in member.source.code[first[0]:first[1]]:
                    break
                column = _column(project, g, member, name, d)
                column.unique = column.unique or member.name in unique
                if child and not column.primary:
                    column.nullable = True
                if member.name in table.columns or column.name in table.fields:
                    break
                table.columns[member.name] = column
                row = ParsedField(
                    name=column.name,
                    type=column.type,
                    args=_args(column),
                    is_relation=False,
                    line_number=member.line,
                    nullable=column.nullable,
                    primary_key=column.primary,
                )
                if declared is not cls:
                    row.inherited_from = declared.name
                    row.declaration_file = str(member.source.path)
                table.fields[column.name] = row
                table.model.fields.append(row)
                break
        if not child:
            _discriminator(project, f, cls, table)

    # Explicit columns from single-table children take priority over defaults.
    for f, cls in entities:
        tree_table = tables.get(id(cls))
        if tree_table is not None:
            _tree_columns(project, f, cls, tree_table)

    for t in tables.values():
        if len(t.primary_columns()) > 1:
            t.model.meta["primaryKey"] = ", ".join(c.name for c in t.primary_columns())

    by_class = {id(cls): tables[id(owner[id(cls)][1])] for _, cls in entities if id(cls) in owner}
    keys: list[tuple[_Table, _Table, _Member, list[_Decorator]]] = []
    for table, g, member, d, kind in relations:
        target: _Table | None
        if kind == "TreeParent":
            target = table
            kind = "ManyToOne"
        else:
            name = _target(member.source, d)
            hit = project.resolve(g, name) if name else None
            target = by_class.get(id(hit[1])) if hit else None
        joins = [x for x in member.decorators if project.decorator(g, x) == "JoinColumn"]
        if target is not None and (kind == "ManyToOne" or (kind == "OneToOne" and joins)):
            keys.append((table, target, member, joins))
    _generated_keys(keys)
    _settle_types(keys)
    junctions: list[ParsedModel] = []
    for table, g, member, d, kind in relations:
        src = member.source
        target = None
        if kind == "TreeParent":
            name = table.model.name
            target = table
            kind = "ManyToOne"
        else:
            name = _target(src, d)
            hit = project.resolve(g, name) if name else None
            target = by_class.get(id(hit[1])) if hit else None
        table.model.relationships.append(
            ParsedRelationship(
                name=member.name,
                target=target.model.name if target else (name or "").rsplit(".", 1)[-1] or None,
                line_number=member.line,
                lazy=None,
                collection=kind in ("OneToMany", "ManyToMany"),
            )
        )
        if target is None:
            continue
        joins = [x for x in member.decorators if project.decorator(g, x) == "JoinColumn"]
        join_tables = [x for x in member.decorators if project.decorator(g, x) == "JoinTable"]
        options = _options(src, d)
        # ``createForeignKeyConstraints: false``: the columns, but no constraint
        # and so no delete policy.
        constrained = _bool(options.get("createForeignKeyConstraints")) is not False
        given = _on_delete(options)
        if kind == "ManyToOne" or (kind == "OneToOne" and joins):
            _foreign_key(table, target, member, kind, joins, options, (given or "NO_ACTION") if constrained else None)
        elif kind == "ManyToMany" and join_tables:
            inverse = _inverse_options(project, g, d, hit)
            junction = _join_table(table, target, member, join_tables[0], app_name)
            _junction_policies(junction, given, inverse, constrained)
            junctions.append(junction)

    models = [t.model for t in tables.values()]
    taken = {m.name for m in models}
    for junction in junctions:
        base, number = junction.name, 1
        while junction.name in taken:
            junction.name = f"{base}_join" if number == 1 else f"{base}_join_{number}"
            number += 1
        taken.add(junction.name)
        models.append(junction)
    return models


def _on_delete(options: dict[str, str]) -> str | None:
    """A relation's ``onDelete``, ``None`` when it gives none."""
    given = (_string(options.get("onDelete", "")) or "").upper()
    return _ON_DELETE.get(given) if given else None


def _inverse_options(
    project: _Project, f: _File, d: _Decorator, hit: tuple[_File, _Class] | None,
) -> dict[str, str] | None:
    """Options of the relation on the other side of a many-to-many, the
    property its second argument names (``(tag) => tag.posts``), or ``None``
    when there is no such relation."""
    if hit is None or len(d.args) < 2:
        return None
    raw = f.source.raw(d.args[1])
    # ``(tag) => tag.orders``, ``(tag) => (tag.orders)`` or ``"orders"``.
    m = re.search(rf"\.\s*({_IDENT})[\s)]*$", raw) or re.fullmatch(r"""\s*['"]([^'"]+)['"]\s*""", raw)
    if not m:
        return None
    prop = m.group(1)
    for g, cls in project.ancestors(*hit):
        for other in cls.members:
            if other.name != prop:
                continue
            for x in other.decorators:
                if project.decorator(g, x) == "ManyToMany":
                    return _options(other.source, x)
    return None


def _junction_policies(
    junction: ParsedModel, on_delete: str | None, inverse: dict[str, str] | None, constrained: bool,
) -> None:
    """What the join table's two keys do on delete, as TypeORM makes them: the
    owner's key takes the relation's ``onDelete`` or CASCADE; the other key
    takes the inverse relation's (none: NO ACTION), or CASCADE when there is
    no inverse relation."""
    heads = [f for f in junction.fields if f.is_relation]
    policies = [on_delete or "CASCADE", "CASCADE" if inverse is None else (_on_delete(inverse) or "NO_ACTION")]
    for head, policy in zip(heads, policies):
        head.on_delete = policy if constrained else None


def _discriminator(project: _Project, f: _File, cls: _Class, table: _Table) -> None:
    """The column ``@TableInheritance`` adds, ``type`` unless it names one."""
    for d in cls.decorators:
        if project.decorator(f, d) != "TableInheritance":
            continue
        column = (f.source.obj(d.args[0]) or {}).get("column") if d.args else None
        spec = f.source.obj(column) if column else None
        # ``column`` is the column's name, or its options.
        name = _string(f.source.raw(column)) if column and spec is None else None
        if spec and "name" in spec:
            name = _string(f.source.raw(spec["name"]))
        kind = _string(f.source.raw(spec["type"])) if spec and "type" in spec else None
        name = name or "type"
        if name not in table.fields:
            row = ParsedField(name, kind or "varchar", "NOT NULL", False, cls.line, nullable=False)
            table.fields[name] = row
            table.model.fields.append(row)



def _tree_columns(project: _Project, f: _File, cls: _Class, table: _Table) -> None:
    """Add TypeORM's default columns for tree strategies on the entity's own table."""
    for decorator in cls.decorators:
        if project.decorator(f, decorator) != "Tree" or not decorator.args:
            continue
        strategy = _string(f.source.raw(decorator.args[0]))
        columns: tuple[tuple[str, str, str, bool], ...]
        if strategy == "materialized-path":
            columns = (("mpath", "varchar", "DEFAULT ''", True),)
        elif strategy == "nested-set":
            columns = (
                ("nsleft", "integer", "NOT NULL DEFAULT 1", False),
                ("nsright", "integer", "NOT NULL DEFAULT 2", False),
            )
        else:
            # Closure-table uses a separate table, not columns on this entity.
            return
        for name, kind, args, nullable in columns:
            if name not in table.fields:
                row = ParsedField(name, kind, args, False, cls.line, nullable=nullable)
                table.fields[name] = row
                table.model.fields.append(row)
        return


def _join_specs(src: _Source, joins: list[_Decorator]) -> list[dict[str, str]]:
    """``{name, referencedColumnName}`` of each column a ``@JoinColumn`` names."""
    specs: list[dict[str, str]] = []
    for d in joins:
        for span in d.args:
            spans = [span]
            if src.raw(span).startswith("["):
                start = src.code.index("[", span[0])
                spans = _split(src.code, start + 1, _close(src.code, start))
            for s in spans:
                obj = src.obj(s)
                if obj is not None:
                    specs.append({k: _string(src.raw(v)) or src.raw(v) for k, v in obj.items()})
    return specs


def _generated_keys(keys: list[tuple[_Table, _Table, _Member, list[_Decorator]]]) -> None:
    """Add the join column TypeORM makes for a one-column key the class
    doesn't declare (``Profile.user`` -> ``userId``) to the table's columns,
    under the relation's property, as TypeORM registers it, so that another
    key's ``referencedColumnName: "user"`` finds it and takes its type."""
    for table, target, member, joins in keys:
        pairs = _key_pairs(target, member, joins)
        if len(pairs) != 1 or member.name in table.columns:
            continue
        name, referenced = pairs[0]
        if any(c.name == name for c in table.columns.values()):
            continue
        table.columns[member.name] = _Column(
            member=member,
            name=name,
            type=referenced.type if referenced else "unknown",
            nullable=True,
            primary=False,
            unique=False,
            default=None,
        )


def _settle_types(keys: list[tuple[_Table, _Table, _Member, list[_Decorator]]]) -> None:
    """Give every declared join column the type of the column it points at,
    until nothing changes, so a key on a key (``Order.profileId`` ->
    ``Profile.id`` -> ``User.id``) gets the type at the end of the chain
    whatever order the relations come in."""
    for _ in range(len(keys) + 1):
        changed = False
        for table, target, member, joins in keys:
            for name, referenced in _key_pairs(target, member, joins):
                local = next((c for c in table.columns.values() if c.name == name), None)
                if local is not None and referenced is not None and local.type != referenced.type:
                    local.type = referenced.type
                    if name in table.fields:
                        table.fields[name].type = referenced.type
                    changed = True
        if not changed:
            return


def _key_pairs(target: _Table, member: _Member, joins: list[_Decorator]) -> list[tuple[str, _Column | None]]:
    """Each column of a relation's key and the column of ``target`` it points at."""
    target_keys = target.primary_columns()
    specs = _join_specs(member.source, joins)
    if not specs or (len(specs) == 1 and not specs[0].get("referencedColumnName") and len(target_keys) > 1):
        given = specs[0].get("name") if specs else None
        specs = [{"name": given} if given and len(target_keys) <= 1 else {} for _ in range(max(len(target_keys), 1))]
    by_property = {c.member.name: c for c in target.columns.values()}
    by_name = {c.name: c for c in target.columns.values()}
    pairs: list[tuple[str, _Column | None]] = []
    for i, spec in enumerate(specs):
        ref_name = spec.get("referencedColumnName")
        if ref_name:
            referenced = by_property.get(ref_name) or by_name.get(ref_name)
        else:
            referenced = target_keys[i] if i < len(target_keys) else None
        ref_property = referenced.member.name if referenced else (ref_name or "id")
        pairs.append((spec.get("name") or _camel(f"{member.name}_{ref_property}"), referenced))
    return pairs


def _foreign_key(
    table: _Table, target: _Table, member: _Member, kind: str,
    joins: list[_Decorator], options: dict[str, str], on_delete: str | None,
) -> None:
    pairs = _key_pairs(target, member, joins)
    nullable = _bool(options.get("nullable"))
    key_fields: list[ParsedField] = []
    for name, referenced in pairs:
        row = table.fields.get(name)
        if row is None:
            row = ParsedField(
                name=name,
                type=referenced.type if referenced else "unknown",
                args="NOT NULL" if nullable is False else "",
                is_relation=False,
                line_number=member.line,
                nullable=nullable is not False,
            )
            table.fields[name] = row
            table.model.fields.append(row)
        elif referenced is not None:
            # TypeORM gives a declared join column the type of the column it
            # points at.
            row.type = referenced.type
        key_fields.append(row)
    free = [f for f in key_fields if not f.is_relation]
    if free:
        row = free[0]
    else:
        row = ParsedField(
            name=f"FK_{table.model.name}_{member.name}",
            type="relationship",
            args="",
            is_relation=True,
            line_number=member.line,
        )
        table.model.fields.append(row)
    row.is_relation = True
    # One key column is unique when a unique key covers it alone, or when it is
    # the whole primary key; one column of a composite primary key is not.
    single = key_fields[0] if len(key_fields) == 1 else None
    declared = next((c for c in table.columns.values() if single is not None and c.name == single.name), None)
    unique = kind == "OneToOne" or (
        declared is not None and (declared.unique or (declared.primary and len(table.primary_columns()) == 1))
    )
    row.related_model = target.model.name
    row.relation_kind = "OneToOneField" if unique else "ForeignKey"
    row.on_delete = on_delete
    row.key_columns = tuple(f.name for f in key_fields)
    if all(r is not None for _, r in pairs):
        row.references = tuple(r.name for _, r in pairs if r is not None)


def _join_table(owner: _Table, target: _Table, member: _Member, d: _Decorator, app_name: str) -> ParsedModel:
    """The join table of a ``@ManyToMany`` with ``@JoinTable``."""
    src = member.source
    spec = src.obj(d.args[0]) if d.args else None
    spec = spec or {}
    name = (_string(src.raw(spec["name"])) if "name" in spec else None) or _snake(
        f"{owner.bare}_{member.name.replace('.', '_')}_{target.bare}"
    )
    # The owner's schema unless the join table names its own.
    schema = (_string(src.raw(spec["schema"])) if "schema" in spec else None) or owner.schema

    def side(single: str, plural: str, table: _Table) -> list[tuple[str, _Column]]:
        """The join table's columns for one side: ``joinColumn`` or
        ``joinColumns``, matched to the referenced columns as TypeORM does."""
        if single in spec:
            spans = [spec[single]]
        elif plural in spec and src.raw(spec[plural]).startswith("["):
            start = src.code.index("[", spec[plural][0])
            spans = _split(src.code, start + 1, _close(src.code, start))
        else:
            spans = []
        given = [
            {k: _string(src.raw(v)) or src.raw(v) for k, v in obj.items()}
            for obj in (src.obj(s) for s in spans) if obj is not None
        ]
        if any(g.get("referencedColumnName") for g in given):
            keys = [
                c for g in given for c in table.columns.values()
                if c.member.name == g.get("referencedColumnName")
            ]
        else:
            keys = table.primary_columns()
        out = []
        for ref in keys:
            named = next(
                (g["name"] for g in given
                 if g.get("name") and g.get("referencedColumnName") in (None, ref.member.name)),
                None,
            )
            out.append((named or _camel(f"{table.bare}_{ref.name}"), ref))
        return out

    left = side("joinColumn", "joinColumns", owner)
    right = side("inverseJoinColumn", "inverseJoinColumns", target)
    # A name both sides give (a self-reference) becomes ``_1`` and ``_2``, pair
    # by pair, as TypeORM's ``changeDuplicatedColumnNames`` does.
    for i in range(len(left)):
        for j in range(len(right)):
            if left[i][0] == right[j][0]:
                left[i] = (left[i][0] + "_1", left[i][1])
                right[j] = (right[j][0] + "_2", right[j][1])
    model = ParsedModel(
        name=name,
        app_name=app_name,
        file_path=owner.model.file_path,
        line_number=member.line,
        base_classes=[],
        meta={"joinTable": f"{owner.model.name}.{member.name}", **({"schema": schema} if schema else {})},
        orm="typeorm",
        table_name=f"{schema}.{name}" if schema else name,
    )
    for cols, other in ((left, owner), (right, target)):
        key_fields = []
        for column_name, ref in cols:
            row = ParsedField(
                name=column_name, type=ref.type, args="NOT NULL", is_relation=False,
                line_number=member.line, nullable=False, primary_key=True,
            )
            model.fields.append(row)
            key_fields.append(row)
        if not key_fields:
            continue
        head = key_fields[0]
        head.is_relation = True
        head.related_model = other.model.name
        head.relation_kind = "ForeignKey"
        head.on_delete = "CASCADE"
        head.key_columns = tuple(f.name for f in key_fields)
        head.references = tuple(ref.name for _, ref in cols)
    if len(model.fields) > 1:
        model.meta["primaryKey"] = ", ".join(f.name for f in model.fields)
    return model


# ---------------------------------------------------------------------------
# Workspace
# ---------------------------------------------------------------------------


def _depends_on_typeorm(package_json: Path) -> bool:
    data = _manifest(package_json)
    if data is None:
        return False
    for key in ("dependencies", "devDependencies", "peerDependencies"):
        deps = data.get(key)
        if isinstance(deps, dict) and any(_TYPEORM_PACKAGE_RE.search(str(name)) for name in deps):
            return True
    return False


def _manifest(package_json: Path | str) -> dict | None:  # type: ignore[type-arg]
    """The object a ``package.json`` holds, or ``None``."""
    try:
        # A named pipe would block the read.
        if not stat.S_ISREG(os.stat(package_json).st_mode):
            return None
        data = json.loads(Path(package_json).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _declares_dependencies(package_json: Path | str) -> bool:
    """Whether a ``package.json`` lists dependencies of its own. One that
    doesn't (PeerTube's ``server/``) lives on the workspace root's."""
    data = _manifest(package_json)
    return data is not None and any(
        isinstance(data.get(key), dict) and data[key]
        for key in ("dependencies", "devDependencies", "peerDependencies")
    )


def _walk(root: Path, max_depth: int | None = None, own_package: bool = False):  # type: ignore[no-untyped-def]
    """Directories under ``root`` and their files. With ``own_package``, a
    directory whose ``package.json`` lists dependencies of its own is another
    package and is left out."""
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        if max_depth is not None and len(here.relative_to(root).parts) >= max_depth:
            dirnames[:] = []
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d.lower() not in _SKIP_DIRS)
        if own_package:
            dirnames[:] = [d for d in dirnames if not _declares_dependencies(os.path.join(dirpath, d, "package.json"))]
        yield here, filenames


def typeorm_packages(root: Path, max_depth: int | None = None) -> list[Path]:
    """Directories under ``root`` whose ``package.json`` depends on TypeORM."""
    return [
        here for here, filenames in _walk(root, max_depth)
        if "package.json" in filenames and _depends_on_typeorm(here / "package.json")
    ]


def iter_typeorm_sources(root: Path, exclude_globs: Sequence[str] = ()) -> list[Path]:
    """TypeScript files of the TypeORM packages under ``root``, a resolved
    directory. Declaration files, tests and symlinks out of ``root`` are skipped."""
    out: list[Path] = []
    packages = typeorm_packages(root)
    prefix = len(str(root)) + 1
    # Each package is read up to the packages inside it, which are read on
    # their own when they depend on TypeORM too.
    for package in packages:
        for here, filenames in _walk(package, own_package=True):
            directory = str(here)
            for name in filenames:
                if not name.endswith(".ts") or name.endswith(".d.ts") or _TEST_FILE_RE.search(name):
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


def _imports_typeorm_decorators(text: str) -> bool:
    if "typeorm" not in text:
        return False
    for m in _IMPORT_RE.finditer(text):
        if not _TYPEORM_PACKAGE_RE.search(m.group(3)):
            continue
        clause = m.group(1)
        if "*" in clause or any(re.search(rf"\b{name}\b", clause) for name in _TYPEORM_NAMES):
            return True
    return False


def scan_typeorm_models(
    root: Path | str,
    exclude_globs: Sequence[str] = (),
    taken_names: Collection[str] = (),
) -> tuple[list[tuple[str, ParsedModel]], int]:
    """Return ``([(app_directory, model), ...], file_count)`` for ``root``.

    The entities of the workspace are one app, ``typeorm`` unless
    ``taken_names`` has that name.
    """
    root_path = Path(root).resolve()
    files: list[_File] = []
    others: dict[Path, str] = {}
    sources: set[Path] = set()
    exports: dict[Path, _Exports] = {}
    read = 0
    for path in iter_typeorm_sources(root_path, exclude_globs):
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        read += 1
        sources.add(path)
        if "export" in text:
            exports[path] = _exports(text)
        # Entities, most of their base classes and mixins, and a project's own
        # column decorators all import a decorator from TypeORM.
        if _imports_typeorm_decorators(text):
            files.append(_parse_file(path, text))
        elif "class " in text:
            others[path] = text
    if not files:
        return [], read
    # An entity that imports only a project's own ``Entity`` wrapper
    # (``@FeatureFlagEntity(...)``), from its file or through re-exports.
    probe = _Project(files, root_path, sources, exports)
    for p, text in list(others.items()):
        if "@" not in text:
            continue
        for m in _IMPORT_RE.finditer(text):
            target = _module_path(p, m.group(3), sources)
            names = {re.split(r"\s+as\s+", part.strip())[0].strip() for part in re.split(r"[{},]", m.group(1))}
            origins = [probe.origin(target, name) for name in names if name] if target is not None else []
            if any(o is not None and o in probe.entity_kinds for o in origins):
                files.append(_parse_file(p, others.pop(p)))
                break
    # A base class with no decorator of its own (``abstract class Source
    # extends BaseEntity``) still passes on its base's columns. An imported
    # base is read from the file it is imported from, whatever else is named
    # like it; a name that isn't imported is looked for in every file.
    known = {cls.name for f in files for cls in f.classes}
    while others:
        found: list[Path] = []
        wanted: set[str] = set()
        parsed_paths = {f.source.path for f in files}
        for f in files:
            bases = [cls.base for cls in f.classes if cls.base] + [b for _, b in f.compositions.values()]
            for base in bases:
                imported = f.imports.get(base.split(".")[0])
                if imported is not None:
                    source = _module_path(f.source.path, imported[0], others)
                    if source is not None:
                        found.append(source)
                        continue
                    if _module_path(f.source.path, imported[0], parsed_paths) is not None:
                        continue
                    if imported[1] != "*":
                        base = imported[1]
                if base not in known:
                    wanted.add(base)
        if wanted:
            pattern = re.compile(rf"\bclass\s+(?:{'|'.join(map(re.escape, sorted(wanted)))})\b")
            found += [p for p, text in others.items() if pattern.search(text)]
        if not found:
            break
        for p in dict.fromkeys(found):
            if p in others:
                parsed = _parse_file(p, others.pop(p))
                files.append(parsed)
                known |= {cls.name for cls in parsed.classes}
    project = _Project(files, root_path, sources, exports)
    name = "typeorm"
    number = 2
    while name in taken_names:
        name = f"typeorm_{number}"
        number += 1
    return [(str(root_path), m) for m in build_models(project, name)], read


def has_typeorm_project(root: Path | str, max_depth: int = 4) -> bool:
    """True when a ``package.json`` that depends on TypeORM is at most
    ``max_depth`` directories below ``root``."""
    return bool(typeorm_packages(Path(root).resolve(), max_depth=max_depth))
