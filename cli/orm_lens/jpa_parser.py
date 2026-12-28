"""JPA entities, read from Java source.

A JPA model is a class with ``@Entity``; its columns and relations are its
persistent fields (or getters, when the ``@Id`` is on a getter). They are read
as text, with no JDK, no build and no database, and the tables are worked out
the way Hibernate 6 builds them:

* a table per entity, named by ``@Table`` or the entity name, with the
  columns of its ``@MappedSuperclass`` bases and ``@Embedded`` values;
* ``SINGLE_TABLE``, ``JOINED`` and ``TABLE_PER_CLASS`` inheritance;
* foreign keys from ``@ManyToOne`` and owning ``@OneToOne`` fields, a join
  table for each owning ``@ManyToMany`` (and ``@OneToMany`` without
  ``mappedBy`` or ``@JoinColumn``), and a table for each
  ``@ElementCollection``.

Names follow ``ImplicitNamingStrategyJpaCompliantImpl`` with
``PhysicalNamingStrategyStandardImpl`` (names as written in Java), or, in a
Spring Boot application (``spring-boot-starter-data-jpa``), Spring Boot's
``SpringImplicitNamingStrategy`` with ``CamelCaseToUnderscoresNamingStrategy``
(snake_case in lower case; ``PhysicalNamingStrategySnakeCaseImpl`` under
Spring Boot 4 or Hibernate 7, where a digit counts as a lower-case letter),
unless the application's configuration names another strategy. EclipseLink
and OpenJPA modules keep the names as written.

Only Maven and Gradle modules that depend on JPA (``jakarta.persistence``,
``javax.persistence``, Hibernate or Spring Data JPA), directly or through
another module of the workspace, are read, and an annotation counts only when
its file imports it from ``jakarta.persistence`` or ``javax.persistence``
(``org.hibernate.annotations`` for Hibernate's own).

All the entities of a workspace are one app, since they usually share one
database and refer to each other across modules.
"""

from __future__ import annotations

import os
import re
import stat
from collections import Counter
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

from .models import ParsedField, ParsedModel, ParsedRelationship

_MAX_BYTES = 2_000_000
_BUILD_FILES = ("pom.xml", "build.gradle", "build.gradle.kts")
_SKIP_DIRS = frozenset({"target", "build", "out", "bin", "node_modules"})
#: Source sets under ``src`` that are not the application's.
_TEST_SOURCE_DIRS = frozenset(
    {"test", "tests", "it", "integrationtest", "integration-test", "testfixtures", "jmh", "e2e", "functionaltest"}
)
_JPA_MARKER_RE = re.compile(
    r"(?:jakarta|javax)[.-]persistence|persistence[.-]api|hibernate[.-](?:core|orm|entitymanager)"
    r"|hibernate-jpa|data[.-]jpa|eclipselink|openjpa",
    re.I,
)
_ECLIPSELINK_RE = re.compile(r"eclipselink|org\.eclipse\.persistence[.:]org\.eclipse\.persistence\.jpa|openjpa", re.I)
_SPRING_JPA_RE = re.compile(r"spring[.-]boot[.-]starter[.-]data[.-]jpa", re.I)
_PERSISTENCE_RE = re.compile(r"\b(?:jakarta|javax)\s*\.\s*persistence\b")
_CONFIG_RE = re.compile(
    r"^(?:application[\w.-]*\.(?:properties|ya?ml)|persistence\.xml|hibernate\.cfg\.xml|hibernate\.properties)$"
)
_STRATEGY_RE = re.compile(
    r"(physical|implicit)[-_.]?(?:naming[-_.]?)?strategy\b[\"']?\s*(?:[:=]|value\s*=)\s*[\"']?([A-Za-z_][\w.$]*)",
    re.I,
)

_JPA_PACKAGES = ("jakarta.persistence", "javax.persistence")
_HIBERNATE_PACKAGE = "org.hibernate.annotations"
_VALIDATION_PACKAGES = ("jakarta.validation.constraints", "javax.validation.constraints")
_JPA_NAMES = frozenset(
    {
        "Entity", "Table", "MappedSuperclass", "Embeddable", "Embedded", "EmbeddedId", "IdClass", "Id",
        "GeneratedValue", "Column", "Transient", "Enumerated", "Lob", "Version", "ElementCollection",
        "CollectionTable", "Inheritance", "DiscriminatorColumn", "DiscriminatorValue", "PrimaryKeyJoinColumn",
        "PrimaryKeyJoinColumns", "ManyToOne", "OneToOne", "OneToMany", "ManyToMany", "JoinColumn", "JoinColumns",
        "JoinTable", "MapsId", "AttributeOverride", "AttributeOverrides", "AssociationOverride",
        "AssociationOverrides", "Access", "Basic", "Convert", "OrderColumn", "MapKeyColumn", "ForeignKey",
        "UniqueConstraint", "Index",
    }
)
_HIBERNATE_NAMES = frozenset(
    {"OnDelete", "NaturalId", "Formula", "NotFound", "Type", "JdbcTypeCode", "JdbcType", "UuidGenerator",
     "ColumnDefault", "Any", "ManyToAny"}
)
_VALIDATION_NAMES = frozenset({"NotNull", "NotEmpty", "NotBlank"})
_ON_DELETE = {
    "CASCADE": "CASCADE",
    "SET_NULL": "SET_NULL",
    "SET_DEFAULT": "SET_DEFAULT",
    "RESTRICT": "RESTRICT",
    "NO_ACTION": "NO_ACTION",
}
_PRIMITIVES = frozenset({"boolean", "byte", "short", "int", "long", "float", "double", "char"})
_COLLECTIONS = frozenset(
    {"Collection", "List", "Set", "SortedSet", "NavigableSet", "Map", "SortedMap", "NavigableMap", "Iterable",
     "ArrayList", "LinkedList", "HashSet", "LinkedHashSet", "TreeSet", "HashMap", "LinkedHashMap", "TreeMap"}
)
_SETS = frozenset({"Set", "SortedSet", "NavigableSet", "HashSet", "LinkedHashSet", "TreeSet"})
_MAPS = frozenset({"Map", "SortedMap", "NavigableMap", "HashMap", "LinkedHashMap", "TreeMap"})
_MODIFIERS = frozenset(
    {"public", "protected", "private", "static", "final", "transient", "volatile", "abstract", "synchronized",
     "native", "strictfp", "default", "sealed", "non-sealed"}
)

_IDENT = r"[A-Za-z_$][\w$]*"
_QUALIFIED = rf"{_IDENT}(?:\s*\.\s*{_IDENT})*"
_ANN_RE = re.compile(rf"@\s*({_QUALIFIED})")
_WORD_RE = re.compile(r"[A-Za-z_$][\w$]*(?:-sealed)?")
_TYPE_RE = re.compile(rf"(class|interface|enum|record|@\s*interface)\s+({_IDENT})")
_KEY_RE = re.compile(rf"({_IDENT})\s*=(?!=)")
_ESCAPE_RE = re.compile(r"\\(u+[0-9a-fA-F]{4}|[0-7]{1,3}|[\s\S])")
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "s": " "}

# Spring Data JPA's base classes live outside the project; these are their
# mappings (spring-data-jpa 3.x ``AbstractPersistable`` and ``AbstractAuditable``).
_STUBS = {
    "org.springframework.data.jpa.domain": """
package org.springframework.data.jpa.domain;
import jakarta.persistence.*;
@MappedSuperclass
public abstract class AbstractPersistable<PK> {
    @Id @GeneratedValue private PK id;
}
@MappedSuperclass
public abstract class AbstractAuditable<U, PK> extends AbstractPersistable<PK> {
    @ManyToOne private U createdBy;
    private java.util.Date createdDate;
    @ManyToOne private U lastModifiedBy;
    private java.util.Date lastModifiedDate;
}
""",
}


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------


def _mask(text: str) -> str:
    """``text`` with comments blanked and the contents of strings, characters
    and text blocks replaced by ``_``, newlines kept, so that brackets inside
    them don't count and every offset and line is still that of ``text``."""
    out = list(text)
    i, n = 0, len(text)

    def fill(start: int, stop: int, char: str) -> None:
        for k in range(start, min(stop, n)):
            if out[k] != "\n":
                out[k] = char

    while i < n:
        ch = text[i]
        if ch == "/" and text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            fill(i, j, " ")
            i = j
        elif ch == "/" and text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            fill(i, j, " ")
            i = j
        elif text.startswith('"""', i):
            j = i + 3
            while j < n and not text.startswith('"""', j):
                j += 2 if text[j] == "\\" else 1
            fill(i + 3, j, "_")
            i = j + 3
        elif ch in "'\"":
            j = i + 1
            while j < n and text[j] != ch and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            fill(i + 1, j, "_")
            i = j + 1
        else:
            i += 1
    return "".join(out)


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


def _angle_end(code: str, start: int) -> int:
    """Offset of the ``>`` that closes the ``<`` at ``start``."""
    depth = 0
    for i in range(start, len(code)):
        c = code[i]
        if c == "<":
            depth += 1
        elif c == ">":
            depth -= 1
            if depth == 0:
                return i
        elif c in ";{}=":
            return i - 1
    return len(code) - 1


def _split(code: str, start: int, end: int, separator: str = ",") -> list[tuple[int, int]]:
    """Spans of the top-level parts of ``code[start:end]``, without their
    surrounding blanks."""
    spans: list[tuple[int, int]] = []
    depth = 0
    begin = start
    for i in range(start, end):
        c = code[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == separator and depth == 0:
            spans.append((begin, i))
            begin = i + 1
    spans.append((begin, end))
    out = []
    for s, e in spans:
        part = code[s:e]
        if part.strip():
            out.append((s + len(part) - len(part.lstrip()), e - len(part) + len(part.rstrip())))
    return out


def _java_string(raw: str) -> str | None:
    """The value of a Java string literal or text block, or ``None``."""
    raw = raw.strip()
    if raw.startswith('"""') and raw.endswith('"""') and len(raw) >= 6:
        body = raw[3:-3]
        body = body[body.find("\n") + 1:] if "\n" in body else body
    elif len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        body = raw[1:-1]
    else:
        return None
    return _ESCAPE_RE.sub(_unescape, body)


def _unescape(m: re.Match[str]) -> str:
    s = m.group(1)
    if s[0] == "u":
        return chr(int(s.lstrip("u"), 16))
    if s[0].isdigit():
        return chr(int(s, 8))
    if s[0] == "\n":
        return ""
    return _ESCAPES.get(s, s)


def _bool(raw: str | None) -> bool | None:
    return {"true": True, "false": False}.get((raw or "").strip())


def _int(raw: str | None) -> int | None:
    m = re.fullmatch(r"\s*(\d+)[lL]?\s*", raw or "")
    return int(m.group(1)) if m else None


def _enum(raw: str | None) -> str | None:
    """``InheritanceType.JOINED`` -> ``JOINED``."""
    names = re.findall(_IDENT, raw or "")
    return names[-1] if names else None


def _enums(raw: str | None) -> list[str]:
    """Each constant of ``{CascadeType.PERSIST, CascadeType.MERGE}`` or of one."""
    raw = (raw or "").strip()
    if raw.startswith("{"):
        inner = raw[1:-1]
        return [e for s, t in _split(_mask(inner), 0, len(inner)) if (e := _enum(inner[s:t]))]
    e = _enum(raw)
    return [e] if e else []


def _class_literal(raw: str | None) -> str | None:
    m = re.fullmatch(rf"\s*({_QUALIFIED})\s*\.\s*class\s*", raw or "")
    return re.sub(r"\s+", "", m.group(1)) if m else None


def _base_type(java_type: str) -> str:
    """``java.util.List<Order>[]`` -> ``java.util.List``."""
    t = java_type
    while True:
        stripped = re.sub(r"<[^<>]*>", "", t)
        if stripped == t:
            break
        t = stripped
    return re.sub(r"[\s\[\]]|\.\.\.", "", t)


def _type_args(java_type: str) -> list[str]:
    """``Map<String, List<Tag>>`` -> ``["String", "List<Tag>"]``."""
    start = java_type.find("<")
    if start < 0:
        return []
    end = java_type.rfind(">")
    inner = java_type[start + 1:end]
    out = []
    for s, e in _split(inner.replace("<", "(").replace(">", ")"), 0, len(inner)):
        arg = inner[s:e].strip()
        arg = re.sub(r"^\?\s*(?:extends|super)\s+", "", arg)
        out.append(arg)
    return out


def _short_type(java_type: str) -> str:
    """A type as shown: without package names (``java.util.UUID`` -> ``UUID``)."""
    t = re.sub(r"\b(?:[a-z_][\w$]*\s*\.\s*)+(?=[A-Za-z_$])", "", java_type)
    t = re.sub(r"\s*([<>\[\],])\s*", r"\1", t)
    return t.replace(",", ", ")


def _decapitalize(name: str) -> str:
    """``java.beans.Introspector.decapitalize``: ``Name`` -> ``name``, ``URL`` stays."""
    if len(name) > 1 and name[0].isupper() and name[1].isupper():
        return name
    return name[:1].lower() + name[1:]


def snake_case(name: str, digits: bool = False) -> str:
    """Hibernate's ``CamelCaseToUnderscoresNamingStrategy`` (6.x): ``.``
    becomes ``_``, an ``_`` goes before an upper-case letter between two
    lower-case ones, and the name is put in lower case (``OrderItem`` ->
    ``order_item``, ``HTTPServer`` -> ``httpserver``). With ``digits``, as
    ``PhysicalNamingStrategySnakeCaseImpl`` (Hibernate 7) has it, a digit
    counts as a lower-case letter (``address1Line`` -> ``address1_line``)."""
    chars = list(name.replace(".", "_"))

    def low(c: str) -> bool:
        return c.islower() or (digits and c.isdigit())

    i = 1
    while i < len(chars) - 1:
        if low(chars[i - 1]) and chars[i].isupper() and low(chars[i + 1]):
            chars.insert(i, "_")
            i += 1
        i += 1
    return "".join(chars).lower()


def _unquote(name: str) -> str:
    """A name without the backquotes or double quotes that quote it."""
    name = name.strip()
    if len(name) >= 2 and name[0] == name[-1] and name[0] in "`\"":
        return name[1:-1]
    return name


def _split_default(args: str) -> tuple[str, str]:
    """``args`` as its flags and the ``DEFAULT ...`` that ends it, kept verbatim
    (a default literal may hold any text, ``UNIQUE`` included)."""
    if args.startswith("DEFAULT "):
        return "", args
    at = args.find(" DEFAULT ")
    return (args, "") if at < 0 else (args[:at], args[at + 1:])


def _add_word(row: ParsedField, word: str) -> None:
    """Add ``UNIQUE`` to a row's ``args``, after ``NOT NULL`` and before the rest."""
    flags, default = _split_default(row.args)
    words = flags.split()
    if word in words:
        return
    at = 2 if flags.startswith("NOT NULL") else 0
    row.args = " ".join([*words[:at], word, *words[at:], *([default] if default else [])])


class _Source:
    def __init__(self, text: str) -> None:
        self.text = text
        self.code = _mask(text)

    def line(self, offset: int) -> int:
        return self.text.count("\n", 0, offset)


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


@dataclass
class _Ann:
    name: str
    args: dict[str, str]
    line: int
    kind: str | None = None
    """``Column`` for a JPA annotation, ``hibernate.OnDelete`` for one of
    Hibernate's, ``bv.NotNull`` for Bean Validation; ``None`` otherwise."""
    file: _File | None = field(default=None, repr=False, compare=False)
    """The file it is written in, for the annotations its values hold."""

    def nested(self, key: str, kind: str) -> list[_Ann]:
        """The ``kind`` annotations the value ``key`` holds."""
        if self.file is None:
            return []
        return [a for a in _nested(self.get(key), self.file) if a.kind == kind]

    def get(self, key: str) -> str | None:
        return self.args.get(key)


@dataclass
class _Member:
    name: str
    type: str
    anns: list[_Ann]
    mods: set[str]
    line: int
    method: bool = False
    params: str = ""
    init: str | None = None


@dataclass
class _Class:
    name: str
    fqn: str
    file: _File
    line: int
    kind: str
    anns: list[_Ann]
    type_params: list[str]
    extends: str | None
    implements: list[str]
    abstract: bool
    outer: _Class | None = None
    fields: list[_Member] = field(default_factory=list)
    methods: list[_Member] = field(default_factory=list)
    nested: dict[str, _Class] = field(default_factory=dict)

    def ann(self, kind: str) -> _Ann | None:
        return next((a for a in self.anns if a.kind == kind), None)

    def anns_of(self, kind: str) -> list[_Ann]:
        return [a for a in self.anns if a.kind == kind]


@dataclass
class _File:
    path: Path
    module: Path
    package: str = ""
    imports: dict[str, str] = field(default_factory=dict)
    """Simple name -> what ``import a.b.Name;`` names."""
    wildcards: list[str] = field(default_factory=list)
    static_imports: dict[str, str] = field(default_factory=dict)
    """Member name -> the class ``import static a.b.C.NAME;`` names."""
    classes: list[_Class] = field(default_factory=list)
    """Every class of the file, nested ones included."""


def _kind(f: _File, name: str) -> str | None:
    """What annotation ``name`` is in file ``f``: a JPA one (``Column``), a
    Hibernate one (``hibernate.OnDelete``), a Bean Validation one
    (``bv.NotNull``) or none."""
    if "." in name:
        package, simple = name.rsplit(".", 1)
    elif name in f.imports:
        package, simple = f.imports[name].rsplit(".", 1)
    else:
        simple = name
        package = next(
            (w for w in f.wildcards
             if (w in _JPA_PACKAGES and name in _JPA_NAMES)
             or (w == _HIBERNATE_PACKAGE and name in _HIBERNATE_NAMES)
             or (w in _VALIDATION_PACKAGES and name in _VALIDATION_NAMES)),
            "",
        )
    if package in _JPA_PACKAGES:
        return simple
    if package == _HIBERNATE_PACKAGE:
        return f"hibernate.{simple}"
    if package in _VALIDATION_PACKAGES:
        return f"bv.{simple}"
    return None


def _ann_args(src: _Source, start: int, end: int) -> dict[str, str]:
    args: dict[str, str] = {}
    for s, e in _split(src.code, start, end):
        m = _KEY_RE.match(src.code, s, e)
        if m:
            args[m.group(1)] = src.text[m.end():e].strip()
        else:
            args["value"] = src.text[s:e].strip()
    return args


def _prefix(src: _Source, f: _File, i: int, end: int) -> tuple[list[_Ann], set[str], int]:
    """The annotations and modifiers at ``i``, and where the rest starts."""
    code = src.code
    anns: list[_Ann] = []
    mods: set[str] = set()
    while True:
        while i < end and code[i].isspace():
            i += 1
        if i >= end:
            break
        if code[i] == "@":
            m = _ANN_RE.match(code, i, end)
            if not m or m.group(1) == "interface":
                break
            j = k = m.end()
            while k < end and code[k].isspace():
                k += 1
            args: dict[str, str] = {}
            if k < end and code[k] == "(":
                close = _close(code, k)
                args = _ann_args(src, k + 1, close)
                j = close + 1
            name = re.sub(r"\s+", "", m.group(1))
            anns.append(_Ann(name, args, src.line(i), _kind(f, name), f))
            i = j
            continue
        m = _WORD_RE.match(code, i, end)
        if m and m.group(0) in _MODIFIERS:
            mods.add(m.group(0))
            i = m.end()
            continue
        break
    return anns, mods, i


def _segments(code: str, start: int, end: int) -> Iterator[tuple[int, int, int]]:
    """The declarations between ``start`` and ``end``: ``(start, stop, body)``
    where ``body`` is the offset of the ``{`` of a body, or -1."""
    i = seg = start
    while i < end:
        c = code[i]
        if c == ";":
            yield seg, i, -1
            i += 1
            seg = i
        elif c in "([":
            i = _close(code, i) + 1
        elif c == "{":
            if _assigns(code, seg, i):
                # An array initializer or an anonymous class: the field goes on to ``;``.
                i = _close(code, i) + 1
                continue
            close = _close(code, i)
            yield seg, close, i
            i = close + 1
            seg = i
        else:
            i += 1
    if code[seg:end].strip():
        yield seg, end, -1


def _assigns(code: str, start: int, end: int) -> bool:
    """Whether ``code[start:end]`` has an ``=`` outside brackets."""
    depth = 0
    for i in range(start, end):
        c = code[i]
        if c in "([":
            depth += 1
        elif c in ")]":
            depth -= 1
        elif c == "=" and depth == 0 and code[i - 1] not in "=!<>" and code[i + 1:i + 2] != "=":
            return True
    return False


def _read_type(code: str, i: int, end: int) -> int:
    """End of the type that starts at ``i``, or -1."""
    m = re.compile(_QUALIFIED).match(code, i, end)
    if not m:
        return -1
    j = m.end()
    while True:
        k = j
        while k < end and code[k].isspace():
            k += 1
        if k < end and code[k] == "<":
            j = _angle_end(code, k) + 1
            continue
        if k < end and code[k] == "@":
            # ``List<@Valid Item>`` is inside the brackets; ``String @Nullable []`` is rare.
            break
        m2 = re.compile(r"\s*\[\s*\]|\s*\.\.\.").match(code, j, end)
        if m2:
            j = m2.end()
            continue
        break
    return j


def _parse_file(path: Path, text: str, module: Path) -> _File:
    src = _Source(text)
    f = _File(path, module)
    code = src.code
    for s, e, body in _segments(code, 0, len(code)):
        head = code[s:e]
        m = re.match(rf"\s*package\s+({_QUALIFIED})", head)
        if m:
            f.package = re.sub(r"\s+", "", m.group(1))
            continue
        m = re.match(rf"\s*import\s+(static\s+)?({_QUALIFIED})(\s*\.\s*\*)?", head)
        if m and body < 0:
            name = re.sub(r"\s+", "", m.group(2))
            if m.group(1):
                if not m.group(3):
                    owner, member = name.rsplit(".", 1)
                    f.static_imports[member] = owner
            elif m.group(3):
                f.wildcards.append(name)
            else:
                f.imports[name.rsplit(".", 1)[-1]] = name
            continue
        if body >= 0:
            _declaration(src, f, s, e, body, None)
    return f


def _declaration(src: _Source, f: _File, start: int, stop: int, body: int, outer: _Class | None) -> None:
    """Read the declaration at ``start`` into ``f`` (a class) or ``outer`` (a
    field or method); ``body`` is the offset of its ``{``, or -1."""
    code = src.code
    head_end = body if body >= 0 else stop
    anns, mods, i = _prefix(src, f, start, head_end)
    rest = code[i:head_end]
    m = _TYPE_RE.match(rest)
    if m:
        if body >= 0:
            _class(src, f, anns, mods, i, m, body, outer)
        return
    if outer is None or outer.kind in ("enum", "record"):
        return
    j = i
    if code[j:j + 1] == "<":
        j = _angle_end(code, j) + 1
        while j < head_end and code[j].isspace():
            j += 1
    type_end = _read_type(code, j, head_end)
    if type_end < 0:
        return
    k = type_end
    while k < head_end and code[k].isspace():
        k += 1
    if k < head_end and code[k] == "(":
        return  # a constructor
    name_m = re.compile(_IDENT).match(code, k, head_end)
    if not name_m:
        return
    java_type = re.sub(r"\s+", " ", src.text[j:type_end]).strip()
    after = name_m.end()
    while after < head_end and code[after].isspace():
        after += 1
    line = src.line(name_m.start())
    if after < head_end and code[after] == "(":
        close = _close(code, after)
        outer.methods.append(
            _Member(name_m.group(0), java_type, anns, mods, line, method=True, params=code[after + 1:close].strip())
        )
        return
    if body >= 0:
        return
    # A field: ``Type name [= init]``, or ``Type a, b``.
    extra = re.compile(r"\s*\[\s*\]").match(code, after, head_end)
    if extra:
        java_type += "[]"
        after = extra.end()
        while after < head_end and code[after].isspace():
            after += 1
    if after < head_end and code[after] == "=":
        init = src.text[after + 1:stop].strip()
        outer.fields.append(_Member(name_m.group(0), java_type, anns, mods, line, init=init))
        return
    outer.fields.append(_Member(name_m.group(0), java_type, anns, mods, line))
    for s, e in _split(code, after, stop)[1:] if code[after:after + 1] == "," else []:
        more = re.compile(_IDENT).match(code, s, e)
        if more:
            outer.fields.append(_Member(more.group(0), java_type, anns, mods, src.line(s)))


def _class(
    src: _Source, f: _File, anns: list[_Ann], mods: set[str], at: int, m: re.Match[str], body: int,
    outer: _Class | None,
) -> None:
    code = src.code
    kind = re.sub(r"\s+", "", m.group(1))
    name = m.group(2)
    i = at + m.end()
    type_params: list[str] = []
    while i < body and code[i].isspace():
        i += 1
    if code[i:i + 1] == "<":
        close = _angle_end(code, i)
        inner = code[i + 1:close]
        type_params = [
            p.group(0) for s, e in _split(inner.replace("<", "(").replace(">", ")"), 0, len(inner))
            if (p := re.compile(_IDENT).match(inner, s, e))
        ]
        i = close + 1
    header = src.text[i:body]
    masked = code[i:body]
    extends: str | None = None
    implements: list[str] = []
    ext = re.search(r"\bextends\b", masked)
    imp = re.search(r"\bimplements\b", masked)
    stops = [x.start() for x in (imp, re.search(r"\bpermits\b", masked)) if x]
    if ext and kind == "class":
        end = min([s for s in stops if s > ext.end()] or [len(masked)])
        extends = re.sub(r"\s+", " ", header[ext.end():end]).strip() or None
    if imp:
        permits = re.search(r"\bpermits\b", masked)
        end = permits.start() if permits and permits.start() > imp.end() else len(masked)
        raw = header[imp.end():end]
        implements = [raw[s:e].strip() for s, e in _split(_mask(raw).replace("<", "(").replace(">", ")"), 0, len(raw))]
    fqn = f"{outer.fqn}.{name}" if outer else (f"{f.package}.{name}" if f.package else name)
    cls = _Class(
        name=name, fqn=fqn, file=f, line=src.line(at + m.start(2)), kind=kind, anns=anns,
        type_params=type_params, extends=extends, implements=implements,
        abstract="abstract" in mods or kind == "interface", outer=outer,
    )
    f.classes.append(cls)
    if outer is not None:
        outer.nested[name] = cls
    close = _close(code, body)
    if kind == "enum":
        return
    for start, stop, opening in _segments(code, body + 1, close):
        _declaration(src, f, start, stop, opening, cls)


# ---------------------------------------------------------------------------
# Project
# ---------------------------------------------------------------------------


class _Project:
    def __init__(self, files: list[_File], lazy: dict[str, tuple[Path, Path]], root: Path) -> None:
        self.root = root
        self.files = files
        self.by_fqn: dict[str, _Class] = {}
        self.by_name: dict[str, list[_Class]] = {}
        self.lazy = dict(lazy)
        """``package.Name`` -> (file, module) of a file not parsed yet."""
        self.lazy_names: dict[str, list[str]] = {}
        for fqn in self.lazy:
            self.lazy_names.setdefault(fqn.rsplit(".", 1)[-1], []).append(fqn)
        self.stubs: dict[str, _Class] = {}
        for package, text in _STUBS.items():
            stub = _parse_file(Path(f"<{package}>"), text, root)
            for cls in stub.classes:
                self.stubs[cls.fqn] = cls
        for f in files:
            self._register(f)

    def _register(self, f: _File) -> None:
        for cls in f.classes:
            self.by_fqn.setdefault(cls.fqn, cls)
            self.by_name.setdefault(cls.name, []).append(cls)

    def _load(self, fqn: str) -> _Class | None:
        """The class ``fqn`` from a file not parsed yet (a constants class,
        an enum, a base class without JPA annotations)."""
        top = fqn
        while top and top not in self.lazy:
            if "." not in top:
                return None
            top = top.rsplit(".", 1)[0]
        if not top:
            return None
        path, module = self.lazy.pop(top)
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            return None
        f = _parse_file(path, text, module)
        self.files.append(f)
        self._register(f)
        return self.by_fqn.get(fqn)

    def fqn(self, fqn: str) -> _Class | None:
        return self.by_fqn.get(fqn) or self._load(fqn) or self.stubs.get(fqn)

    def resolve(self, ctx: _Class, name: str, depth: int = 0) -> _Class | None:
        """The class ``name`` (a type as written: ``Order``, ``List<Order>``
        names ``List``, ``billing.Account``) refers to inside ``ctx``."""
        base = _base_type(name)
        if not base or depth > 4:
            return None
        if "." in base:
            hit = self.fqn(base)
            if hit is not None:
                return hit
            head, _, tail = base.partition(".")
            outer = self.resolve(ctx, head, depth + 1)
            for part in tail.split(".") if outer else []:
                outer = outer.nested.get(part) if outer else None
            return outer
        c: _Class | None = ctx
        while c is not None:
            if base == c.name:
                return c
            if base in c.nested:
                return c.nested[base]
            # Nested classes of a base class are in scope too.
            parent = self.resolve(c, c.extends, depth + 1) if c.extends else None
            if parent is not None and base in parent.nested:
                return parent.nested[base]
            c = c.outer
        f = ctx.file
        if base in f.imports:
            return self.fqn(f.imports[base])
        same = f"{f.package}.{base}" if f.package else base
        hit = self.fqn(same)
        if hit is not None:
            return hit
        for w in f.wildcards:
            hit = self.fqn(f"{w}.{base}")
            if hit is not None:
                return hit
        if base in _COLLECTIONS or base in _PRIMITIVES or base in ("String", "Object", "Long", "Integer"):
            return None
        # A name that leads nowhere else: the one class of that name, if there is one.
        found = self.by_name.get(base, [])
        if not found:
            for fqn in self.lazy_names.get(base, []):
                self._load(fqn)
            found = self.by_name.get(base, [])
        found = [c for c in found if c.outer is None]
        return found[0] if len(found) == 1 else None

    def constant(self, ctx: _Class, ref: str, depth: int = 0) -> str | None:
        """The string a constant holds: ``TABLE`` of ``ctx`` (or its outer
        classes, bases and interfaces, or a static import), ``Tables.USERS``."""
        if depth > 8:
            return None
        ref = re.sub(r"\s+", "", ref)
        if "." in ref:
            head, name = ref.rsplit(".", 1)
            owner = self.resolve(ctx, head)
            return self._field_value(owner, name, depth) if owner else None
        seen: set[int] = set()
        stack: list[_Class] = [ctx]
        while stack:
            c = stack.pop()
            if id(c) in seen:
                continue
            seen.add(id(c))
            value = self._field_value(c, ref, depth, inherited=False)
            if value is not None:
                return value
            if c.outer is not None:
                stack.append(c.outer)
            for base in ([c.extends] if c.extends else []) + c.implements:
                hit = self.resolve(c, base)
                if hit is not None:
                    stack.append(hit)
        owner_name = ctx.file.static_imports.get(ref)
        owner = self.fqn(owner_name) if owner_name else None
        return self._field_value(owner, ref, depth) if owner else None

    def _field_value(self, cls: _Class | None, name: str, depth: int, inherited: bool = True) -> str | None:
        if cls is None:
            return None
        for member in cls.fields:
            if member.name == name and member.init is not None:
                return self.string(member.init, cls, depth + 1)
        if inherited:
            return self.constant(cls, name, depth + 1)
        return None

    def string(self, raw: str | None, ctx: _Class, depth: int = 0) -> str | None:
        """The string an annotation value holds: a literal, a constant, or
        both joined with ``+``."""
        if raw is None:
            return None
        raw = raw.strip()
        while raw.startswith("(") and raw.endswith(")") and _close(_mask(raw), 0) == len(raw) - 1:
            raw = raw[1:-1].strip()
        out = []
        for s, e in _split(_mask(raw), 0, len(raw), "+"):
            piece = raw[s:e].strip()
            literal = _java_string(piece)
            if literal is not None:
                out.append(literal)
                continue
            if re.fullmatch(_QUALIFIED, piece):
                value = self.constant(ctx, piece, depth + 1)
                if value is None:
                    return None
                out.append(value)
                continue
            return None
        return "".join(out)

    def strings(self, raw: str | None, ctx: _Class) -> list[str]:
        """Each string of ``{"a", "b"}`` or of one."""
        raw = (raw or "").strip()
        if raw.startswith("{"):
            inner = raw[1:-1]
            return [s for a, b in _split(_mask(inner), 0, len(inner)) if (s := self.string(inner[a:b], ctx)) is not None]
        value = self.string(raw, ctx) if raw else None
        return [value] if value is not None else []


def _nested(raw: str | None, f: _File) -> list[_Ann]:
    """The annotations an annotation value holds: ``@JoinColumn(...)`` or
    ``{@JoinColumn(...), @JoinColumn(...)}``."""
    raw = (raw or "").strip()
    if not raw:
        return []
    if raw.startswith("{"):
        inner = raw[1:-1]
        parts = [inner[s:e] for s, e in _split(_mask(inner), 0, len(inner))]
    else:
        parts = [raw]
    out: list[_Ann] = []
    for part in parts:
        src = _Source(part)
        anns, _, _ = _prefix(src, f, 0, len(part))
        out.extend(anns)
    return out


# ---------------------------------------------------------------------------
# Naming
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Naming:
    style: str
    """``standard``: names as written; ``camel``: Hibernate 6's
    ``CamelCaseToUnderscoresNamingStrategy``; ``snake``: Hibernate 7's
    ``PhysicalNamingStrategySnakeCaseImpl``."""
    spring_join_tables: bool
    """``SpringImplicitNamingStrategy``: a join table is ``<owner table>_<property>``."""
    label: str

    def name(self, logical: str) -> str:
        bare = _unquote(logical)
        if self.style == "camel":
            return snake_case(bare)
        if self.style == "snake":
            # A quoted name is kept as it is.
            return bare if bare != logical.strip() else snake_case(bare, digits=True)
        return bare


_STANDARD = _Naming("standard", False, "PhysicalNamingStrategyStandardImpl")


def _naming(spring: bool, manual_factory: bool, settings: dict[str, str], hibernate7: bool) -> _Naming:
    """The naming strategies of an application: Spring Boot's defaults when
    it builds the entity manager, Hibernate's otherwise, either one changed by
    the strategies its configuration names."""
    boot = spring and not manual_factory
    physical = settings.get("physical", "")
    implicit = settings.get("implicit", "")
    # Hibernate 7's ``CamelCaseToUnderscoresNamingStrategy`` is its snake_case one.
    snake = "snake" if hibernate7 else "camel"
    default = ("snake", "PhysicalNamingStrategySnakeCaseImpl") if hibernate7 else (
        "camel", "CamelCaseToUnderscoresNamingStrategy"
    )
    if physical.endswith("PhysicalNamingStrategyStandardImpl"):
        style, label = "standard", "PhysicalNamingStrategyStandardImpl"
    elif physical.endswith("PhysicalNamingStrategySnakeCaseImpl"):
        style, label = "snake", "PhysicalNamingStrategySnakeCaseImpl"
    elif physical.endswith(("CamelCaseToUnderscoresNamingStrategy", "SpringPhysicalNamingStrategy")):
        style, label = snake, physical.rsplit(".", 1)[-1]
    elif physical:
        # A strategy of the project's own: its names can't be worked out, so
        # the default ones are shown and the label says so.
        style = default[0] if boot else "standard"
        label = f"{physical} (not read; names as {default[1] if boot else 'PhysicalNamingStrategyStandardImpl'})"
    elif boot:
        style, label = default
    else:
        style, label = "standard", "PhysicalNamingStrategyStandardImpl"
    if implicit.endswith("SpringImplicitNamingStrategy"):
        spring_tables = True
    elif implicit:
        spring_tables = False
    else:
        spring_tables = boot
    return _Naming(style, spring_tables, label)


def _settings(texts: list[str]) -> dict[str, str]:
    """The naming strategies configuration files and Java code name."""
    out: dict[str, str] = {}
    for text in texts:
        lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith(("#", "!", "//", "import "))]
        for m in _STRATEGY_RE.finditer("\n".join(lines)):
            out.setdefault(m.group(1).lower(), m.group(2))
    return out


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


@dataclass
class _Attr:
    name: str
    type: str
    anns: list[_Ann]
    line: int
    owner: _Class

    def ann(self, kind: str) -> _Ann | None:
        return next((a for a in self.anns if a.kind == kind), None)

    def has(self, *kinds: str) -> bool:
        return any(a.kind in kinds for a in self.anns)


@dataclass
class _Col:
    logical: str
    row: ParsedField
    attr: str = ""
    """Attribute path of the column (``address.street``)."""


@dataclass
class _Tbl:
    model: ParsedModel
    logical: str
    naming: _Naming
    entity: _Class | None = None
    cols: list[_Col] = field(default_factory=list)
    pk: list[_Col] = field(default_factory=list)
    cascade: list[str] = field(default_factory=list)

    def col(self, physical: str) -> _Col | None:
        return next((c for c in self.cols if c.row.name == physical), None)

    def add(self, col: _Col) -> _Col:
        existing = self.col(col.row.name)
        if existing is not None:
            return existing
        self.cols.append(col)
        self.model.fields.append(col.row)
        return col


@dataclass
class _Rel:
    table: _Tbl
    entity: _Class
    attr: _Attr
    kind: str
    force_null: bool
    joins: list[_Ann] | None = None
    """``@AssociationOverride`` join columns, which win over the attribute's."""
    primary: bool = False
    override: _Ann | None = None
    """The ``@AssociationOverride`` that applies: its ``foreignKey`` goes with its join columns."""


def _drop_key_unique(model: ParsedModel) -> None:
    """A single-column primary key is unique already: no ``UNIQUE`` on it.
    A column of a composite key keeps the ``UNIQUE`` it was given, which the
    key alone does not make."""
    keys = [f for f in model.fields if f.primary_key]
    if len(keys) == 1:
        flags, default = _split_default(keys[0].args)
        if "UNIQUE" in flags.split():
            words = [w for w in flags.split() if w != "UNIQUE"]
            keys[0].args = " ".join([*words, *([default] if default else [])])


def _class_access(cls: _Class, default: str) -> str:
    """The access an ``@Access`` on ``cls`` names, or ``default``."""
    explicit = cls.ann("Access")
    if explicit is None:
        return default
    return "property" if _enum(explicit.get("value")) == "PROPERTY" else "field"


def _repeated(anns: list[_Ann], kind: str) -> list[_Ann]:
    """``@X`` annotations, given one by one or in their ``@Xs`` container."""
    out: list[_Ann] = []
    for a in anns:
        if a.kind == kind:
            out.append(a)
        elif a.kind == f"{kind}s":
            out.extend(a.nested("value", kind))
    return out


def _join_specs(attr: _Attr, f: _File, kind: str = "JoinColumn") -> list[_Ann]:
    return _repeated(attr.anns, kind)


def _no_constraint(specs: list[_Ann], attr: _Attr, f: _File, override: _Ann | None = None) -> bool:
    """Whether the key is made without a constraint: ``@ForeignKey(NO_CONSTRAINT)``
    (on the join columns, or the ``@AssociationOverride`` that gives them)
    or Hibernate's ``@NotFound``."""
    if attr.has("hibernate.NotFound"):
        return True
    holders = list(specs) + [a for a in attr.anns if a.kind in ("JoinColumns", "JoinTable", "CollectionTable")]
    if override is not None:
        holders.append(override)
    for a in holders:
        for fk in a.nested("foreignKey", "ForeignKey"):
            if _enum(fk.get("value")) == "NO_CONSTRAINT":
                return True
    return False


class _Builder:
    def __init__(self, project: _Project, namings: dict[Path, _Naming], app_name: str) -> None:
        self.p = project
        self.namings = namings
        self.app = app_name
        files = sorted(project.files, key=lambda f: str(f.path))
        self.entities = [c for f in files for c in f.classes if c.ann("Entity") is not None]
        self.tables: dict[int, _Tbl | None] = {}
        self.relations: list[_Rel] = []
        self.junctions: list[ParsedModel] = []
        self.keys: dict[tuple[int, str], tuple[ParsedField, bool]] = {}
        """(table, attribute) -> its key row and whether ``@OnDelete`` set its policy."""
        self.mapped_by_cascades: list[tuple[_Class, str, str]] = []
        counts = Counter(c.name for c in self.entities)
        # A class name used once is the model's name; the others take their
        # full name, with a number when that is someone's name too.
        self.names: dict[int, str] = {id(c): c.name for c in self.entities if counts[c.name] == 1}
        used = set(self.names.values())
        for c in self.entities:
            if counts[c.name] == 1:
                continue
            base = re.sub(r"\W+", "_", c.fqn)
            name, number = base, 2
            while name in used:
                name, number = f"{base}_{number}", number + 1
            used.add(name)
            self.names[id(c)] = name
        self.declared: dict[int, _Class] = {}
        """``@AttributeOverride`` -> the class it is written in, whose constants it uses."""
        self.navigation: dict[int, ParsedRelationship] = {}
        """Collection table -> the owner's navigation to it."""
        self.joined: list[_Class] = []
        """``JOINED`` subclasses whose key waits for their parent's."""

    # -- hierarchy --------------------------------------------------------

    def chain(self, cls: _Class) -> list[tuple[_Class, dict[str, str]]]:
        """``cls`` and the classes it extends that the project has, base
        first, each with the type arguments its subclass gives it."""
        out: list[tuple[_Class, dict[str, str]]] = []
        seen: set[int] = set()
        c: _Class | None = cls
        mapping: dict[str, str] = {}
        while c is not None and id(c) not in seen:
            seen.add(id(c))
            out.insert(0, (c, mapping))
            if not c.extends:
                break
            parent = self.p.resolve(c, c.extends)
            if parent is None:
                break
            args = [self.subst(a, mapping) for a in _type_args(c.extends)]
            mapping = dict(zip(parent.type_params, args))
            c = parent
        return out

    @staticmethod
    def subst(java_type: str, mapping: dict[str, str]) -> str:
        if not mapping:
            return java_type
        return re.sub(_IDENT, lambda m: mapping.get(m.group(0), m.group(0)), java_type)

    def is_entity(self, c: _Class | None) -> bool:
        return c is not None and c.ann("Entity") is not None

    def parent_entity(self, cls: _Class) -> _Class | None:
        for c, _ in reversed(self.chain(cls)[:-1]):
            if self.is_entity(c):
                return c
        return None

    def root(self, cls: _Class) -> _Class:
        while True:
            parent = self.parent_entity(cls)
            if parent is None:
                return cls
            cls = parent

    def strategy(self, cls: _Class) -> str:
        a = self.root(cls).ann("Inheritance")
        return (_enum(a.get("strategy")) if a else None) or "SINGLE_TABLE"

    def depth(self, cls: _Class) -> int:
        n = 0
        c = self.parent_entity(cls)
        while c is not None and n < 50:
            n += 1
            c = self.parent_entity(c)
        return n

    def access(self, cls: _Class) -> str:
        """``field`` or ``property``: where the ``@Id`` of the hierarchy is."""
        explicit = cls.ann("Access")
        if explicit is not None:
            return "property" if _enum(explicit.get("value")) == "PROPERTY" else "field"
        for c, _ in self.chain(self.root(cls)) + self.chain(cls):
            for m in c.fields:
                if any(a.kind in ("Id", "EmbeddedId") for a in m.anns):
                    return "field"
            for m in c.methods:
                if any(a.kind in ("Id", "EmbeddedId") for a in m.anns):
                    return "property"
        return "field"

    def own_attrs(self, cls: _Class, mapping: dict[str, str], access: str) -> list[_Attr]:
        """The persistent attributes ``cls`` declares: its fields or its
        getters, as ``access`` says, and the members of the other side that
        carry an ``@Access`` of their own. Such a member is mapped by its own
        annotations whichever way it is accessed (Keycloak's
        ``@Id @Access(PROPERTY) String id`` field), and wins over the member
        of the same name on the default side."""
        access = _class_access(cls, access)

        def own_access(m: _Member) -> str | None:
            if not any(x.kind == "Access" for x in m.anns):
                return None
            return "property" if m.method else "field"

        getters: list[_Attr] = []
        for m in cls.methods:
            if m.params or "static" in m.mods:
                continue
            if m.name.startswith("get") and len(m.name) > 3:
                name = _decapitalize(m.name[3:])
            elif m.name.startswith("is") and len(m.name) > 2 and m.type in ("boolean", "Boolean"):
                name = _decapitalize(m.name[2:])
            else:
                continue
            if m.type == "void" or any(a.kind == "Transient" for a in m.anns):
                continue
            if (own_access(m) or access) == "property":
                getters.append(_Attr(name, self.subst(m.type, mapping), m.anns, m.line, cls))
        fields: list[_Attr] = []
        for m in cls.fields:
            if "static" in m.mods or "transient" in m.mods or any(a.kind == "Transient" for a in m.anns):
                continue
            if (own_access(m) or access) == "field":
                fields.append(_Attr(m.name, self.subst(m.type, mapping), m.anns, m.line, cls))
        # The side ``@Access`` names on the attribute itself wins over the default one.
        if access == "property":
            moved = {a.name for a in fields}
            return [a for a in getters if a.name not in moved] + fields
        moved = {a.name for a in getters}
        return [a for a in fields if a.name not in moved] + getters

    def segment(self, cls: _Class, access: str) -> list[_Attr]:
        """The attributes ``cls`` adds to what its parent entity has: its own
        and those of the mapped superclasses between them."""
        chain = self.chain(cls)
        start = 0
        for i, (c, _) in enumerate(chain[:-1]):
            if self.is_entity(c):
                start = i + 1
        out: list[_Attr] = []
        for c, mapping in chain[start:]:
            if c is cls or c.ann("MappedSuperclass") is not None:
                out.extend(self.own_attrs(c, mapping, access))
        return out

    def overrides(self, cls: _Class, kind: str) -> dict[str, _Ann]:
        """``@AttributeOverride`` (``kind``) of a class, by attribute path."""
        out: dict[str, _Ann] = {}
        for c, _ in self.chain(cls):
            for o in _repeated(c.anns, kind):
                name = self.p.string(o.get("name"), c)
                if name:
                    out[name] = o
                    self.declared[id(o)] = c
        return out

    # -- tables -----------------------------------------------------------

    def naming(self, cls: _Class) -> _Naming:
        return self.namings.get(cls.file.module, _STANDARD)

    def entity_name(self, cls: _Class) -> str:
        a = cls.ann("Entity")
        return (self.p.string(a.get("name"), cls) if a else None) or cls.name

    def table_of(self, cls: _Class) -> _Tbl | None:
        return self.tables.get(id(cls))

    def build(self) -> list[ParsedModel]:
        ordered = sorted(self.entities, key=self.depth)
        for e in ordered:
            strategy = self.strategy(e)
            root = self.root(e)
            if strategy == "SINGLE_TABLE" and e is not root:
                self.tables[id(e)] = self.tables.get(id(root))
                continue
            if strategy == "TABLE_PER_CLASS" and e.abstract:
                self.tables[id(e)] = None
                continue
            self.tables[id(e)] = self.new_table(e)
        for e in ordered:
            self.columns(e)
        for t in self.unique_tables():
            if t.entity is not None:
                self.table_constraints(t)
        self.primary_keys()
        for rel in self.relations:
            if rel.kind in ("ManyToOne", "OneToOne") and not self.derives_key(rel):
                self.to_one(rel)
        for rel in self.relations:
            if rel.kind in ("OneToMany", "ManyToMany", "ElementCollection"):
                self.to_many(rel)
        for target, prop, policy in self.mapped_by_cascades:
            owner = self.table_of(target)
            hit = self.keys.get((id(owner), prop)) if owner else None
            if hit is not None and not hit[1] and hit[0].on_delete is not None:
                hit[0].on_delete = policy
        models = []
        for t in self.unique_tables():
            if len(t.pk) > 1:
                t.model.meta["primaryKey"] = ", ".join(c.row.name for c in t.pk)
            if t.cascade:
                t.model.meta["ormCascade"] = "; ".join(t.cascade)
            _drop_key_unique(t.model)
            models.append(t.model)
        taken = {m.name for m in models}
        junction_by_table: dict[str, ParsedModel] = {}
        for junction in self.junctions:
            table_key = (junction.table_name or junction.name).casefold()
            existing = junction_by_table.get(table_key)
            if existing is not None:
                _drop_key_unique(junction)
                by_name = {f.name.casefold(): f for f in existing.fields}
                copied: list[ParsedField] = []
                for f in junction.fields:
                    kept = by_name.get(f.name.casefold())
                    if kept is None:
                        existing.fields.append(f)
                        by_name[f.name.casefold()] = f
                    else:
                        if f.is_relation and not kept.is_relation:
                            kept.is_relation = True
                            kept.related_model = f.related_model
                            kept.relation_kind = f.relation_kind
                            kept.on_delete = f.on_delete
                            kept.key_columns = f.key_columns
                            kept.references = f.references
                            copied.append(kept)
                        if f.primary_key:
                            kept.primary_key = True
                            kept.nullable = False
                            flags, default = _split_default(kept.args)
                            if not (flags == "NOT NULL" or flags.startswith("NOT NULL ")):
                                kept.args = " ".join(
                                    ["NOT", "NULL", *flags.split(), *([default] if default else [])]
                                )
                for kept in copied:
                    kept.key_columns = tuple(
                        by_name[c.casefold()].name if c.casefold() in by_name else c
                        for c in kept.key_columns
                    )
                pk_fields = [f.name for f in existing.fields if f.primary_key]
                if len(pk_fields) > 1:
                    existing.meta["primaryKey"] = ", ".join(pk_fields)
                have_rels = {
                    (r.name, r.target, r.collection) for r in existing.relationships
                }
                for r in junction.relationships:
                    rel_key = (r.name, r.target, r.collection)
                    if rel_key not in have_rels:
                        existing.relationships.append(r)
                        have_rels.add(rel_key)
                navigation = self.navigation.get(id(junction))
                if navigation is not None:
                    navigation.target = existing.name
                continue
            base, number = junction.name, 1
            while junction.name in taken:
                junction.name = f"{base}_join" if number == 1 else f"{base}_join_{number}"
                number += 1
            taken.add(junction.name)
            navigation = self.navigation.get(id(junction))
            if navigation is not None:
                navigation.target = junction.name
            _drop_key_unique(junction)
            junction_by_table[table_key] = junction
            models.append(junction)
        return models

    @staticmethod
    def derives_key(rel: _Rel) -> bool:
        """A to-one key that is (part of) its table's primary key: ``@Id``
        or ``@MapsId`` on the association."""
        return rel.kind in ("ManyToOne", "OneToOne") and (rel.primary or rel.attr.has("MapsId"))

    def primary_keys(self) -> None:
        """Build the keys that make a primary key, and the keys of ``JOINED``
        subclasses, each once the table it points at has its final primary
        key, so that no key points at a column ``@MapsId`` later replaces."""
        pending = [r for r in self.relations if self.derives_key(r)]
        joined = list(self.joined)

        def busy(t: _Tbl | None) -> bool:
            return t is not None and (
                any(r.table is t for r in pending) or any(self.table_of(e) is t for e in joined)
            )

        while pending or joined:
            progress = False
            for e in list(joined):
                parent = self.parent_entity(e)
                if not busy(self.table_of(parent) if parent else None):
                    joined.remove(e)
                    self.joined_key(e)
                    progress = True
            for rel in list(pending):
                target = self.target(rel)
                tt = self.table_of(target) if target is not None else None
                if tt is rel.table or not busy(tt):
                    pending.remove(rel)
                    self.to_one(rel)
                    progress = True
            if not progress:
                # Keys that wait on each other: built in the order read.
                if joined:
                    self.joined_key(joined.pop(0))
                else:
                    self.to_one(pending.pop(0))

    def unique_tables(self) -> list[_Tbl]:
        out: list[_Tbl] = []
        seen: set[int] = set()
        for e in self.entities:
            t = self.tables.get(id(e))
            if t is not None and id(t) not in seen:
                seen.add(id(t))
                out.append(t)
        return out

    def new_table(self, e: _Class) -> _Tbl:
        naming = self.naming(e)
        table = e.ann("Table")
        logical = (self.p.string(table.get("name"), e) if table else None) or self.entity_name(e)
        schema = self.p.string(table.get("schema"), e) if table else None
        physical = naming.name(logical)
        full = f"{naming.name(schema)}.{physical}" if schema else physical
        meta: dict[str, str] = {}
        if schema:
            meta["schema"] = naming.name(schema)
        if self.entity_name(e) != e.name:
            meta["entityName"] = self.entity_name(e)
        meta["namingStrategy"] = naming.label
        model = ParsedModel(
            name=self.names[id(e)],
            app_name=self.app,
            file_path=str(e.file.path),
            line_number=e.line,
            base_classes=[_base_type(e.extends).rsplit(".", 1)[-1]] if e.extends else [],
            meta=meta,
            orm="jpa",
            table_name=full,
        )
        return _Tbl(model, logical, naming, e)

    def columns(self, e: _Class) -> None:
        t = self.table_of(e)
        if t is None:
            return
        strategy = self.strategy(e)
        root = self.root(e)
        access = self.access(e)
        child = e is not root
        overrides = self.overrides(e, "AttributeOverride")
        associations = self.overrides(e, "AssociationOverride")
        if strategy == "TABLE_PER_CLASS":
            attrs: list[_Attr] = []
            for c, mapping in self.chain(e):
                if self.is_entity(c) or c.ann("MappedSuperclass") is not None:
                    attrs.extend(self.own_attrs(c, mapping, access))
        else:
            attrs = self.segment(e, access)
        if strategy == "JOINED" and child:
            self.joined.append(e)
        force_null = strategy == "SINGLE_TABLE" and child
        id_class = e.ann("IdClass") or next((c.ann("IdClass") for c, _ in self.chain(e) if c.ann("IdClass")), None)
        for attr in attrs:
            self.attribute(
                t, e, attr, "", force_null, overrides, associations, False, False, id_class is not None, access
            )
        if not child and strategy == "SINGLE_TABLE":
            self.discriminator(e, t, required=any(self.root(o) is e and o is not e for o in self.entities))
        elif not child:
            self.discriminator(e, t, required=False)
        if child and strategy == "SINGLE_TABLE":
            subclasses = t.model.meta.get("subclasses")
            t.model.meta["subclasses"] = f"{subclasses}, {self.entity_name(e)}" if subclasses else self.entity_name(e)
        if not child and (e.ann("Inheritance") is not None or any(
            self.root(o) is e and o is not e for o in self.entities
        )):
            t.model.meta["inheritance"] = strategy

    def joined_key(self, e: _Class) -> None:
        """The primary key of a ``JOINED`` subclass: its parent's key columns,
        named by ``@PrimaryKeyJoinColumn``, each a key to the parent's table,
        ahead of the subclass's own columns."""
        t = self.table_of(e)
        parent = self.parent_entity(e)
        pt = self.table_of(parent) if parent else None
        if t is None or pt is None or not pt.pk:
            return
        specs = _repeated(e.anns, "PrimaryKeyJoinColumn")
        rows: list[ParsedField] = []
        for i, ref in enumerate(pt.pk):
            spec = next(
                (s for s in specs if self.p.string(s.get("referencedColumnName"), e) in (ref.logical, ref.row.name)),
                specs[i] if i < len(specs) and not specs[i].get("referencedColumnName") else None,
            )
            logical = (self.p.string(spec.get("name"), e) if spec else None) or ref.logical
            row = ParsedField(
                name=t.naming.name(logical), type=ref.row.type, args="NOT NULL", is_relation=False,
                line_number=e.line, nullable=False, primary_key=True,
            )
            col = t.add(_Col(logical, row))
            if col.row is not row:
                # The subclass maps the key column itself (read-only): it is the key all the same.
                col.row.primary_key = True
                col.row.nullable = False
                words = [w for w in col.row.args.split(" ") if w]
                if words[:2] != ["NOT", "NULL"]:
                    words[:0] = ["NOT", "NULL"]
                col.row.args = " ".join(words)
            # Built after the subclass's own columns, put back in front.
            t.cols.remove(col)
            t.cols.insert(i, col)
            t.model.fields.remove(col.row)
            t.model.fields.insert(i, col.row)
            if col not in t.pk:
                t.pk.insert(i, col)
            rows.append(col.row)
        head = rows[0]
        head.is_relation = True
        head.related_model = pt.model.name
        head.relation_kind = "OneToOneField"
        head.on_delete = self.on_delete(e.anns) or "NO_ACTION"
        head.key_columns = tuple(r.name for r in rows)
        head.references = tuple(c.row.name for c in pt.pk)

    def discriminator(self, e: _Class, t: _Tbl, required: bool) -> None:
        a = e.ann("DiscriminatorColumn")
        if a is None and not required:
            return
        logical = (self.p.string(a.get("name"), e) if a else None) or "DTYPE"
        kind = (_enum(a.get("discriminatorType")) if a else None) or "STRING"
        definition = self.p.string(a.get("columnDefinition"), e) if a else None
        length = (_int(a.get("length")) if a else None) or 31
        java_type = definition or {"CHAR": "Character", "INTEGER": "Integer"}.get(kind, f"String({length})")
        row = ParsedField(t.naming.name(logical), java_type, "NOT NULL", False, e.line, nullable=False)
        t.add(_Col(logical, row, "class"))
        t.model.meta["discriminator"] = row.name

    def attribute(
        self, t: _Tbl, e: _Class, attr: _Attr, path: str, force_null: bool, overrides: dict[str, _Ann],
        associations: dict[str, _Ann], component: bool, embedded_id: bool, id_class: bool, access: str = "field",
    ) -> None:
        if attr.has("hibernate.Formula", "hibernate.Any", "hibernate.ManyToAny"):
            return
        full = f"{path}{attr.name}"
        for kind in ("ManyToOne", "OneToOne", "OneToMany", "ManyToMany", "ElementCollection"):
            if attr.has(kind):
                override = associations.get(full)
                joins = override.nested("joinColumns", "JoinColumn") if override is not None else []
                primary = embedded_id or attr.has("Id")
                self.relations.append(_Rel(t, e, attr, kind, force_null, joins or None, primary, override))
                return
        target = self.p.resolve(attr.owner, attr.type)
        embeddable = target is not None and target.ann("Embeddable") is not None
        if attr.has("Embedded", "EmbeddedId") or (embeddable and not attr.has("Column", "Convert", "hibernate.Type")):
            if target is None:
                return
            # The outer override wins: an entity's over its embedded value's.
            for o in _repeated(attr.anns, "AttributeOverride"):
                name = self.p.string(o.get("name"), attr.owner)
                if name:
                    overrides.setdefault(f"{full}.{name}", o)
                    self.declared.setdefault(id(o), attr.owner)
            for o in _repeated(attr.anns, "AssociationOverride"):
                name = self.p.string(o.get("name"), attr.owner)
                if name:
                    associations.setdefault(f"{full}.{name}", o)
            # An embeddable takes the access of the class it is embedded in
            # (an entity, a mapped superclass or another embeddable), unless
            # it has an ``@Access`` of its own.
            access = _class_access(attr.owner, access)
            ident = embedded_id or attr.has("EmbeddedId") or (attr.has("Id") and not id_class)
            for c, mapping in self.chain(target):
                if c is target or c.ann("MappedSuperclass") is not None or c.ann("Embeddable") is not None:
                    for sub in self.own_attrs(c, mapping, access):
                        self.attribute(
                            t, e, sub, f"{full}.", force_null, overrides, associations, True, ident, id_class, access
                        )
            return
        base = _base_type(attr.type).rsplit(".", 1)[-1]
        typed = attr.has("Column", "Basic", "Convert", "Lob", "Enumerated", "hibernate.Type", "hibernate.JdbcTypeCode",
                         "hibernate.JdbcType", "Id", "Version")
        if not typed and (base in _COLLECTIONS or self.is_entity(target)):
            return  # not a column JPA maps without an annotation
        self.basic(t, e, attr, full, force_null, overrides.get(full), component, embedded_id, target)

    def basic(
        self, t: _Tbl, e: _Class, attr: _Attr, full: str, force_null: bool, override: _Ann | None,
        component: bool, embedded_id: bool, target: _Class | None,
    ) -> None:
        column = attr.ann("Column")
        ctx = attr.owner
        if override is not None:
            column = next(iter(override.nested("column", "Column")), None)
            # The override's constants are those of the class it is written in.
            ctx = self.declared.get(id(override), attr.owner)
        logical = (self.p.string(column.get("name"), ctx) if column else None) or attr.name
        definition = self.p.string(column.get("columnDefinition"), ctx) if column else None
        java_type = _short_type(attr.type)
        shown = definition or java_type
        if not definition and column is not None:
            length = _int(column.get("length"))
            precision = _int(column.get("precision"))
            scale = _int(column.get("scale"))
            if length and _base_type(attr.type).rsplit(".", 1)[-1] in ("String", "char[]", "Character[]"):
                shown = f"{java_type}({length})"
            elif precision:
                shown = f"{java_type}({precision}, {scale or 0})"
        primary = embedded_id or attr.has("Id")
        explicit = _bool(column.get("nullable")) if column is not None else None
        nullable = True if explicit is None else explicit
        basic = attr.ann("Basic")
        optional = _bool(basic.get("optional")) if basic is not None else None
        if optional is None:
            optional = component or _base_type(attr.type) not in _PRIMITIVES
        if not optional and not force_null:
            nullable = False
        if not force_null and not component and attr.has("bv.NotNull", "bv.NotEmpty", "bv.NotBlank"):
            nullable = False
        if primary:
            nullable = False
        unique = bool(_bool(column.get("unique")) if column is not None else False) or attr.has("hibernate.NaturalId")
        args: list[str] = []
        if not nullable:
            args.append("NOT NULL")
        if unique:
            args.append("UNIQUE")
        generated = attr.ann("GeneratedValue")
        if generated is not None:
            args.append(f"GENERATED {_enum(generated.get('strategy')) or 'AUTO'}")
        elif attr.has("hibernate.UuidGenerator"):
            args.append("GENERATED UUID")
        if attr.has("Version"):
            args.append("VERSION")
        if attr.has("Lob"):
            args.append("LOB")
        if target is not None and target.kind == "enum" and not attr.has("Convert"):
            enumerated = attr.ann("Enumerated")
            args.append(f"ENUM({(_enum(enumerated.get('value')) if enumerated else None) or 'ORDINAL'})")
        default = attr.ann("hibernate.ColumnDefault")
        if default is not None:
            args.append(f"DEFAULT {self.p.string(default.get('value'), attr.owner) or default.get('value')}")
        row = ParsedField(
            name=t.naming.name(logical), type=shown, args=" ".join(args), is_relation=False,
            line_number=attr.line, nullable=nullable, primary_key=primary,
        )
        if t.entity is not None and attr.owner is not t.entity:
            row.inherited_from = attr.owner.name
            row.declaration_file = str(attr.owner.file.path)
        if t.col(row.name) is not None:
            return
        col = t.add(_Col(logical, row, full))
        if primary:
            t.pk.append(col)

    def table_constraints(self, t: _Tbl) -> None:
        """Columns a ``@Table`` unique constraint or unique index covers alone."""
        e = t.entity
        assert e is not None
        table = e.ann("Table")
        if table is None:
            return
        names: list[list[str]] = []
        for u in table.nested("uniqueConstraints", "UniqueConstraint"):
            names.append(self.p.strings(u.get("columnNames"), e))
        for i in table.nested("indexes", "Index"):
            if _bool(i.get("unique")):
                columns = self.p.string(i.get("columnList"), e) or ""
                names.append([re.sub(r"\s+(?:asc|desc)\s*$", "", c.strip(), flags=re.I) for c in columns.split(",")])
        for group in names:
            if len(group) != 1:
                continue
            wanted = {group[0], t.naming.name(group[0])}
            for col in t.cols:
                if col.logical in wanted or col.row.name in wanted:
                    _add_word(col.row, "UNIQUE")

    # -- relations --------------------------------------------------------

    def target(self, rel: _Rel) -> _Class | None:
        attr = rel.attr
        ann = next((a for a in attr.anns if a.kind == rel.kind), None)
        explicit = _class_literal(ann.get("targetEntity")) if ann else None
        if explicit:
            return self.p.resolve(attr.owner, explicit)
        java_type = attr.type
        if rel.kind in ("OneToMany", "ManyToMany", "ElementCollection"):
            args = _type_args(java_type)
            if args:
                java_type = args[-1]
            elif java_type.endswith("[]"):
                java_type = java_type[:-2]
        return self.p.resolve(attr.owner, java_type)

    def relationship(self, rel: _Rel, target: _Class | None, collection: bool) -> None:
        tt = self.table_of(target) if target is not None and self.is_entity(target) else None
        rel.table.model.relationships.append(
            ParsedRelationship(
                name=rel.attr.name,
                target=tt.model.name if tt is not None else (target.name if target else _base_type(rel.attr.type)),
                line_number=rel.attr.line,
                lazy=None,
                collection=collection,
                inherited_from=rel.attr.owner.name if rel.table.entity is not None and rel.attr.owner is not rel.table.entity else None,
            )
        )

    def cascade(self, rel: _Rel) -> None:
        ann = next((a for a in rel.attr.anns if a.kind == rel.kind), None)
        if ann is None:
            return
        kinds = [k for k in _enums(ann.get("cascade")) if k in ("ALL", "REMOVE")]
        if _bool(ann.get("orphanRemoval")):
            kinds.append("orphanRemoval")
        if kinds:
            rel.table.cascade.append(f"{rel.attr.name}: {', '.join(kinds)}")

    def on_delete(self, anns: list[_Ann]) -> str | None:
        a = next((x for x in anns if x.kind == "hibernate.OnDelete"), None)
        if a is None:
            return None
        return _ON_DELETE.get(_enum(a.get("action") or a.get("value")) or "", "NO_ACTION")

    def pairs(
        self, specs: list[_Ann], prefix: str, target: _Tbl, ctx: _Class,
    ) -> list[tuple[str, _Col | None, _Ann | None]]:
        """Each column of a key and the column of ``target`` it points at:
        named by ``@JoinColumn``, else ``<prefix>_<referenced column>``."""
        out: list[tuple[str, _Col | None, _Ann | None]] = []
        if not specs:
            return [(f"{prefix}_{ref.logical}", ref, None) for ref in target.pk]
        for i, spec in enumerate(specs):
            name = self.p.string(spec.get("name"), ctx)
            referenced = self.p.string(spec.get("referencedColumnName"), ctx)
            if referenced:
                ref = next(
                    (c for c in target.cols if referenced in (c.logical, c.row.name)
                     or target.naming.name(referenced) == c.row.name),
                    None,
                )
                out.append((name or f"{prefix}_{referenced}", ref, spec))
            else:
                ref = target.pk[i] if i < len(target.pk) else None
                out.append((name or f"{prefix}_{ref.logical if ref else 'id'}", ref, spec))
        if len(specs) == 1 and not specs[0].get("referencedColumnName") and len(target.pk) > 1:
            # One unnamed column against a composite key: one per key column.
            return [(f"{prefix}_{ref.logical}", ref, None) for ref in target.pk]
        return out

    def to_one(self, rel: _Rel) -> None:
        attr, t = rel.attr, rel.table
        ann = next(a for a in attr.anns if a.kind == rel.kind)
        target = self.target(rel)
        self.relationship(rel, target, False)
        self.cascade(rel)
        if self.p.string(ann.get("mappedBy"), attr.owner):
            return
        tt = self.table_of(target) if target is not None else None
        f = attr.owner.file
        specs = rel.joins if rel.joins is not None else _join_specs(attr, f)
        if tt is None or not tt.pk:
            # The target isn't among the sources read: the columns it names
            # are kept, without a key.
            for join in specs:
                logical = self.p.string(join.get("name"), attr.owner)
                if logical and t.col(t.naming.name(logical)) is None:
                    t.add(_Col(logical, ParsedField(
                        name=t.naming.name(logical), type="unknown", args="", is_relation=False,
                        line_number=attr.line, nullable=_bool(join.get("nullable")) is not False,
                    ), attr.name))
            return
        primary_join = not specs and attr.has("PrimaryKeyJoinColumn", "PrimaryKeyJoinColumns")
        if primary_join:
            pairs: list[tuple[str, _Col | None, _Ann | None]] = [
                (c.logical, ref, None) for c, ref in zip(t.pk, tt.pk)
            ]
        else:
            pairs = self.pairs(specs, attr.name, tt, attr.owner)
        maps_id = attr.ann("MapsId")
        primary = rel.primary or primary_join
        if maps_id is not None:
            primary = True
            mapped = self.p.string(maps_id.get("value"), attr.owner)
            for col in list(t.pk):
                if not mapped or col.attr.endswith(f".{mapped}") or col.attr == mapped:
                    if col.row.is_relation:
                        continue
                    t.pk.remove(col)
                    t.cols.remove(col)
                    t.model.fields.remove(col.row)
        explicit = _bool(ann.get("optional"))
        not_null = (explicit is False and not rel.force_null) or (
            attr.has("bv.NotNull") and not rel.force_null
        ) or primary
        constrained = not _no_constraint(specs, attr, f, rel.override)
        given = self.on_delete(attr.anns)
        policy = (given or "NO_ACTION") if constrained else None
        rows: list[ParsedField] = []
        for logical, ref, spec in pairs:
            physical = t.naming.name(logical)
            existing = t.col(physical)
            spec_null = _bool(spec.get("nullable")) if spec is not None else None
            nullable = not (not_null or spec_null is False)
            unique = bool(_bool(spec.get("unique"))) if spec is not None else False
            if existing is None:
                words = (["NOT NULL"] if not nullable else []) + (["UNIQUE"] if unique else [])
                row = ParsedField(
                    name=physical, type=ref.row.type if ref else "unknown", args=" ".join(words),
                    is_relation=False, line_number=attr.line, nullable=nullable, primary_key=primary,
                )
                if t.entity is not None and attr.owner is not t.entity:
                    row.inherited_from = attr.owner.name
                    row.declaration_file = str(f.path)
                existing = t.add(_Col(logical, row, attr.name))
                if primary and existing not in t.pk:
                    t.pk.append(existing)
            elif ref is not None and not existing.row.is_relation:
                existing.row.type = ref.row.type
            rows.append(existing.row)
        free = [r for r in rows if not r.is_relation]
        if free:
            row = free[0]
        else:
            row = ParsedField(
                name=f"FK_{t.model.name}_{attr.name}", type="relationship", args="", is_relation=True,
                line_number=attr.line,
            )
            t.model.fields.append(row)
        one = rel.kind == "OneToOne" or (
            len(rows) == 1 and ("UNIQUE" in rows[0].args.split() or (rows[0].primary_key and len(t.pk) == 1))
        )
        if rel.kind == "OneToOne" and len(rows) == 1 and not rows[0].primary_key:
            # Hibernate 6.2 and later make the key of a one-to-one unique.
            _add_word(rows[0], "UNIQUE")
        row.is_relation = True
        row.related_model = tt.model.name
        row.relation_kind = "OneToOneField" if one else "ForeignKey"
        row.on_delete = policy
        row.key_columns = tuple(r.name for r in rows)
        if all(ref is not None for _, ref, _ in pairs):
            row.references = tuple(ref.row.name for _, ref, _ in pairs if ref is not None)
        self.keys[(id(t), attr.name)] = (row, given is not None)

    def to_many(self, rel: _Rel) -> None:
        attr, t = rel.attr, rel.table
        ann = next(a for a in attr.anns if a.kind == rel.kind)
        target = self.target(rel)
        f = attr.owner.file
        if rel.kind == "ElementCollection":
            self.element_collection(rel, target)
            return
        self.relationship(rel, target, True)
        self.cascade(rel)
        mapped_by = self.p.string(ann.get("mappedBy"), attr.owner)
        tt = self.table_of(target) if target is not None else None
        if mapped_by:
            given = self.on_delete(attr.anns)
            if given and rel.kind == "OneToMany" and target is not None:
                self.mapped_by_cascades.append((target, mapped_by, given))
            return
        if tt is None or not t.pk:
            return
        specs = rel.joins if rel.joins is not None else _join_specs(attr, f)
        if rel.kind == "OneToMany" and specs and not attr.has("JoinTable"):
            # The key is in the target's table.
            pairs = self.pairs(specs, attr.name, t, attr.owner)
            given = self.on_delete(attr.anns)
            policy = (given or "NO_ACTION") if not _no_constraint(specs, attr, f, rel.override) else None
            rows = []
            for logical, ref, spec in pairs:
                physical = tt.naming.name(logical)
                existing = tt.col(physical)
                if existing is None:
                    nullable = not (spec is not None and _bool(spec.get("nullable")) is False)
                    row = ParsedField(
                        name=physical, type=ref.row.type if ref else "unknown", args="" if nullable else "NOT NULL",
                        is_relation=False, line_number=attr.line, nullable=nullable,
                    )
                    existing = tt.add(_Col(logical, row))
                rows.append(existing.row)
            free = [r for r in rows if not r.is_relation]
            if not free:
                return
            head = free[0]
            head.is_relation = True
            head.related_model = t.model.name
            head.relation_kind = "ForeignKey"
            head.on_delete = policy
            head.key_columns = tuple(r.name for r in rows)
            if all(ref is not None for _, ref, _ in pairs):
                head.references = tuple(ref.row.name for _, ref, _ in pairs if ref is not None)
            return
        self.join_table(rel, target, tt)

    def inverse_property(self, owner: _Class, prop: str, target: _Class) -> str | None:
        """The attribute of ``target`` that is ``mappedBy`` ``prop``."""
        for c, _ in self.chain(target):
            for m in c.fields + c.methods:
                for a in m.anns:
                    if a.kind in ("ManyToMany", "OneToMany") and self.p.string(a.get("mappedBy"), c) == prop:
                        name = m.name
                        if m.method:
                            name = _decapitalize(re.sub(r"^(?:get|is)", "", name))
                        return name
        return None

    def join_table(self, rel: _Rel, target: _Class | None, tt: _Tbl) -> None:
        """The join table of an owning ``@ManyToMany``, or of a ``@OneToMany``
        without ``mappedBy`` or ``@JoinColumn``."""
        attr, t = rel.attr, rel.table
        owner = t.entity or rel.entity
        spec = attr.ann("JoinTable")
        naming = t.naming
        logical = self.p.string(spec.get("name"), attr.owner) if spec else None
        if not logical:
            # JPA: both tables; Spring Boot: the owner's table and the property.
            logical = f"{t.logical}_{attr.name}" if naming.spring_join_tables else f"{t.logical}_{tt.logical}"
        schema = self.p.string(spec.get("schema"), attr.owner) if spec else None
        name = naming.name(logical)
        # The owner's key is named after the property on the other side, or
        # after the owning entity when there is none.
        inverse = self.inverse_property(owner, attr.name, target) if target is not None and rel.kind == "ManyToMany" else None
        key_specs = spec.nested("joinColumns", "JoinColumn") if spec else []
        element_specs = spec.nested("inverseJoinColumns", "JoinColumn") if spec else []
        if rel.joins is not None:
            key_specs = rel.joins
        left = self.pairs(key_specs, inverse or self.entity_name(rel.entity), t, attr.owner)
        right = self.pairs(element_specs, attr.name, tt, attr.owner)
        model = self.collection_model(name, logical, schema, naming, rel, "joinTable")

        def unconstrained(specs: list[_Ann], key: str) -> bool:
            # ``@ForeignKey(NO_CONSTRAINT)`` on that side's join columns, or
            # ``foreignKey`` / ``inverseForeignKey`` of the ``@JoinTable``.
            holders = [fk for s in specs for fk in s.nested("foreignKey", "ForeignKey")]
            holders += spec.nested(key, "ForeignKey") if spec else []
            return any(_enum(fk.get("value")) == "NO_CONSTRAINT" for fk in holders)

        owner_side = not unconstrained(key_specs + ([rel.override] if rel.override else []), "foreignKey")
        # ``@NotFound`` concerns the target: the key to it has no constraint.
        target_side = not unconstrained(element_specs, "inverseForeignKey") and not attr.has("hibernate.NotFound")
        given = self.on_delete(attr.anns)
        key_rows = self.key_rows(model, left, t, attr, (given or "NO_ACTION") if owner_side else None, False, naming)
        # A one-to-many join table holds each target once.
        element_rows = self.key_rows(
            model, right, tt, attr, "NO_ACTION" if target_side else None, rel.kind == "OneToMany", naming
        )
        index_rows = self.extra_columns(model, attr, naming)
        self.collection_key(model, attr, key_rows, index_rows, element_rows)
        self.junctions.append(model)

    def collection_model(
        self, name: str, logical: str, schema: str | None, naming: _Naming, rel: _Rel, kind: str,
    ) -> ParsedModel:
        attr = rel.attr
        meta = {kind: f"{rel.table.model.name}.{attr.name}"}
        if schema:
            meta["schema"] = naming.name(schema)
        meta["namingStrategy"] = naming.label
        return ParsedModel(
            name=name,
            app_name=self.app,
            file_path=str(attr.owner.file.path),
            line_number=attr.line,
            base_classes=[],
            meta=meta,
            orm="jpa",
            table_name=f"{naming.name(schema)}.{name}" if schema else name,
        )

    def key_rows(
        self, model: ParsedModel, pairs: list[tuple[str, _Col | None, _Ann | None]], other: _Tbl, attr: _Attr,
        policy: str | None, unique: bool, naming: _Naming,
    ) -> list[ParsedField]:
        """The columns of one key of a join or collection table, the first
        one carrying the key."""
        rows: list[ParsedField] = []
        for column, ref, _ in pairs:
            physical = naming.name(column)
            if any(r.name == physical for r in model.fields):
                continue
            row = ParsedField(
                name=physical, type=ref.row.type if ref else "unknown",
                args="NOT NULL UNIQUE" if unique and len(pairs) == 1 else "NOT NULL", is_relation=False,
                line_number=attr.line, nullable=False,
            )
            model.fields.append(row)
            rows.append(row)
        if rows:
            head = rows[0]
            head.is_relation = True
            head.related_model = other.model.name
            head.relation_kind = "OneToOneField" if unique and len(rows) == 1 else "ForeignKey"
            head.on_delete = policy
            head.key_columns = tuple(r.name for r in rows)
            if all(ref is not None for _, ref, _ in pairs):
                head.references = tuple(ref.row.name for _, ref, _ in pairs if ref is not None)
        return rows

    def extra_columns(self, model: ParsedModel, attr: _Attr, naming: _Naming) -> list[ParsedField]:
        """The order column of an ``@OrderColumn`` list and the key column of
        a map: the index Hibernate puts in the primary key."""
        rows: list[ParsedField] = []
        order = attr.ann("OrderColumn")
        if order is not None:
            logical = self.p.string(order.get("name"), attr.owner) or f"{attr.name}_ORDER"
            rows.append(ParsedField(naming.name(logical), "Integer", "NOT NULL", False, attr.line, nullable=False))
        if _base_type(attr.type).rsplit(".", 1)[-1] in _MAPS:
            key = attr.ann("MapKeyColumn")
            logical = (self.p.string(key.get("name"), attr.owner) if key else None) or f"{attr.name}_KEY"
            args = _type_args(attr.type)
            rows.append(
                ParsedField(naming.name(logical), _short_type(args[0]) if args else "unknown", "NOT NULL", False,
                            attr.line, nullable=False)
            )
        model.fields.extend(rows)
        return rows

    @staticmethod
    def collection_key(
        model: ParsedModel, attr: _Attr, key_rows: list[ParsedField], index_rows: list[ParsedField],
        element_rows: list[ParsedField],
    ) -> None:
        """The primary key Hibernate gives a collection table: the owner's key
        and the index of a list or map, or the owner's key and the element of
        a set when no element column is nullable; a bag has none."""
        if index_rows:
            keys = key_rows + index_rows
        elif _base_type(attr.type).rsplit(".", 1)[-1] in _SETS and element_rows and all(
            not r.nullable for r in element_rows
        ):
            keys = key_rows + element_rows
        else:
            keys = []
        for r in keys:
            r.primary_key = True
        if len(keys) > 1:
            model.meta["primaryKey"] = ", ".join(r.name for r in keys)

    def element_collection(self, rel: _Rel, target: _Class | None) -> None:
        """The table of an ``@ElementCollection``: the owner's key and the
        value's columns."""
        attr, t = rel.attr, rel.table
        f = attr.owner.file
        spec = attr.ann("CollectionTable")
        naming = t.naming
        owner = rel.entity
        logical = (self.p.string(spec.get("name"), attr.owner) if spec else None) or f"{self.entity_name(owner)}_{attr.name}"
        schema = self.p.string(spec.get("schema"), attr.owner) if spec else None
        name = naming.name(logical)
        navigation = ParsedRelationship(name=attr.name, target=name, line_number=attr.line, lazy=None, collection=True)
        t.model.relationships.append(navigation)
        if not t.pk:
            return
        model = self.collection_model(name, logical, schema, naming, rel, "collectionTable")
        # The table may be renamed when its name is taken; the navigation follows it.
        self.navigation[id(model)] = navigation
        specs = spec.nested("joinColumns", "JoinColumn") if spec else []
        pairs = self.pairs(specs, self.entity_name(owner), t, attr.owner)
        policy = (self.on_delete(attr.anns) or "NO_ACTION") if not _no_constraint(specs, attr, f) else None
        key_rows = self.key_rows(model, pairs, t, attr, policy, False, naming)
        index_rows = self.extra_columns(model, attr, naming)
        before = len(model.fields)
        java_type = (_type_args(attr.type) or [attr.type])[-1]
        if target is not None and target.ann("Embeddable") is not None:
            holder = _Tbl(model, logical, naming, None)
            holder.cols = [_Col(r.name, r) for r in model.fields]
            # ``value.city`` names the value's attribute in a map, ``city`` in other collections.
            overrides: dict[str, _Ann] = {}
            for o in _repeated(attr.anns, "AttributeOverride"):
                key = self.p.string(o.get("name"), attr.owner)
                if key:
                    overrides[re.sub(r"^value\.", "", key)] = o
            associations: dict[str, _Ann] = {}
            for o in _repeated(attr.anns, "AssociationOverride"):
                key = self.p.string(o.get("name"), attr.owner)
                if key:
                    associations[re.sub(r"^value\.", "", key)] = o
            # The value takes the access of the class with the collection, unless it has an ``@Access`` of its own.
            access = _class_access(attr.owner, self.access(owner))
            start = len(self.relations)
            for c, mapping in self.chain(target):
                if c is target or c.ann("MappedSuperclass") is not None or c.ann("Embeddable") is not None:
                    for sub in self.own_attrs(c, mapping, access):
                        self.attribute(holder, owner, sub, "", False, overrides, associations, True, False, False, access)
            # The value's own to-one keys (``@ManyToOne Role role``) are columns
            # of the collection table, built now that the other keys are done.
            added = self.relations[start:]
            del self.relations[start:]
            for sub_rel in added:
                if sub_rel.kind in ("ManyToOne", "OneToOne"):
                    self.to_one(sub_rel)
        else:
            column = attr.ann("Column")
            value = (self.p.string(column.get("name"), attr.owner) if column else None) or attr.name
            args = []
            if column is not None and _bool(column.get("nullable")) is False:
                args.append("NOT NULL")
            if target is not None and target.kind == "enum" and not attr.has("Convert"):
                enumerated = attr.ann("Enumerated")
                args.append(f"ENUM({(_enum(enumerated.get('value')) if enumerated else None) or 'ORDINAL'})")
            model.fields.append(
                ParsedField(naming.name(value), _short_type(java_type), " ".join(args), False, attr.line,
                            nullable="NOT NULL" not in args)
            )
        self.collection_key(model, attr, key_rows, index_rows, model.fields[before:])
        self.junctions.append(model)


# ---------------------------------------------------------------------------
# Workspace
# ---------------------------------------------------------------------------


@dataclass
class _Module:
    path: Path
    build: str
    artifact: str | None
    parent: tuple[str | None, str] | None
    """``(groupId, artifactId)`` of the Maven parent."""
    depends: set[tuple[str | None, str]]
    """``(groupId, artifactId)`` of Maven dependencies; the group is ``None`` when not given."""
    projects: set[Path]
    """Directories of Gradle ``project(':x')`` dependencies."""
    marker: bool
    spring: bool
    group: str | None = None

    @property
    def eclipselink(self) -> bool:
        return bool(_ECLIPSELINK_RE.search(self.build))


def _strip_xml(text: str, *tags: str) -> str:
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    for tag in tags:
        text = re.sub(rf"<{tag}\b[^>]*>.*?</{tag}>", "", text, flags=re.S)
    return text


def _read(path: Path) -> str | None:
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_BYTES:
            return None
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None


def _inside(path: Path, root: Path) -> bool:
    """Whether ``path``, links followed, is in the workspace."""
    try:
        path.resolve().relative_to(root)
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _xml_tag(block: str, tag: str) -> str | None:
    m = re.search(rf"<{tag}>\s*([^<\s]+)\s*</{tag}>", block)
    return m.group(1) if m else None


def _toml_uncomment(line: str) -> str:
    """A TOML line without its comment: a ``#`` outside quotes to the end."""
    quote = ""
    escaped = False
    for i, ch in enumerate(line):
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            return line[:i]
    return line


def _catalog(path: Path, root: Path) -> dict[str, list[str]]:
    """A Gradle version catalog: each accessor (``orm.core`` for the alias
    ``orm-core``, ``bundles.persistence``) and the coordinates it stands for."""
    text = _read(path) if path.is_file() and _inside(path, root) else None
    if not text:
        return {}
    text = "\n".join(_toml_uncomment(line) for line in text.splitlines())
    # An array may run over several lines.
    text = re.sub(r"\[([^\[\]]*)\]", lambda m: "[" + " ".join(m.group(1).split()) + "]", text)
    section = ""
    versions: dict[str, str] = {}
    # alias -> (module, version, version.ref); the ``[versions]`` table may come later.
    entries: dict[str, tuple[str, str, str]] = {}
    bundles: dict[str, list[str]] = {}

    def key(alias: str) -> str:
        return re.sub(r"[-_.]", ".", alias.strip().strip("\"'")).lower()

    for line in text.splitlines():
        head = re.match(r"\s*\[\s*([\w.-]+)\s*\]\s*$", line)
        if head:
            section = head.group(1)
            continue
        m = re.match(r"\s*(\"[^\"]+\"|[\w.-]+)\s*=\s*(.+?)\s*$", line)
        if not m:
            continue
        alias, value = key(m.group(1)), m.group(2)
        if section == "versions":
            plain = re.match(r"[\"']([^\"']*)[\"']", value)
            if plain:
                versions[alias] = plain.group(1)
        elif section == "libraries":
            plain = re.match(r"[\"']([^\"']*)[\"']", value)
            if plain:
                entries[alias] = (plain.group(1), "", "")
                continue
            fields = dict(re.findall(r"([\w.]+)\s*=\s*[\"']([^\"']*)[\"']", value))
            module = fields.get("module") or (
                f"{fields['group']}:{fields['name']}" if "group" in fields and "name" in fields else None
            )
            if module:
                entries[alias] = (module, fields.get("version", ""), fields.get("version.ref", ""))
        elif section == "bundles":
            bundles[alias] = [key(x) for x in re.findall(r"[\"']([^\"']+)[\"']", value)]
    libraries: dict[str, str] = {}
    for alias, (module, version, ref) in entries.items():
        version = version or (versions.get(key(ref), "") if ref else "")
        libraries[alias] = f"{module}:{version}" if version else module
    out = {alias: [coordinates] for alias, coordinates in libraries.items()}
    for alias, members in bundles.items():
        out[f"bundles.{alias}"] = [libraries[x] for x in members if x in libraries]
    return out


def _module(here: Path, filenames: list[str], root: Path) -> _Module | None:
    # A build file linked from outside the workspace is not read.
    filenames = [
        n for n in filenames
        if not (n == "pom.xml" or n.endswith((".gradle", ".gradle.kts"))) or _inside(here / n, root)
    ]
    if "pom.xml" in filenames:
        text = _read(here / "pom.xml")
        if text is None:
            return None
        clean = _strip_xml(text, "dependencyManagement", "build", "exclusions", "reporting", "pluginRepositories")
        parent_block = re.search(r"<parent>(.*?)</parent>", clean, re.S)
        parent_artifact = _xml_tag(parent_block.group(1), "artifactId") if parent_block else None
        parent_group = _xml_tag(parent_block.group(1), "groupId") if parent_block else None
        own = _strip_xml(clean, "parent", "dependencies", "profiles", "modules", "properties")
        # The POM's own ``<properties>`` (not a profile's), for ``${core.group}``.
        properties_block = re.search(r"<properties>(.*?)</properties>", _strip_xml(clean, "profiles"), re.S)
        properties = dict(
            re.findall(r"<([\w.-]+)>\s*([^<]*?)\s*</\1>", properties_block.group(1))
        ) if properties_block else {}

        def expand(raw: str | None) -> str | None:
            """``raw`` with the local properties it uses filled in, or ``None`` when one is unknown."""
            if raw is None:
                return None
            for _ in range(5):
                if "${" not in raw:
                    return raw
                raw = re.sub(
                    r"\$\{([\w.-]+)\}", lambda m: properties.get(m.group(1), m.group(0)), raw
                )
            return None if "${" in raw else raw

        artifact = _xml_tag(own, "artifactId")
        own_group = _xml_tag(own, "groupId")
        group = expand(own_group) if own_group else parent_group

        def dependency_group(raw: str | None) -> str | None:
            if raw in ("${project.groupId}", "${pom.groupId}", "${groupId}"):
                return group
            if raw == "${project.parent.groupId}":
                return parent_group
            return expand(raw)

        depends = {
            (dependency_group(_xml_tag(block, "groupId")), a)
            for block in re.findall(r"<dependency>(.*?)</dependency>", clean, re.S)
            for a in [expand(_xml_tag(block, "artifactId"))] if a
        }
        dependencies = "\n".join(re.findall(r"<dependencies>(.*?)</dependencies>", clean, re.S))
        return _Module(
            here, text, artifact, (parent_group, parent_artifact) if parent_artifact else None, depends, set(),
            bool(_JPA_MARKER_RE.search(dependencies)), bool(_SPRING_JPA_RE.search(dependencies)), group,
        )
    # ``build.gradle`` and the scripts it applies (Fineract's ``dependencies.gradle``).
    scripts = [n for n in sorted(filenames) if n.endswith((".gradle", ".gradle.kts")) and not n.startswith("settings.")]
    if not scripts:
        return None
    text = "\n".join(_read(here / n) or "" for n in scripts)
    clean = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    clean = "\n".join(re.sub(r"//.*$", "", ln) for ln in clean.splitlines() if not re.match(r"\s*exclude\b", ln))
    base = here
    for parent_dir in [here, *here.parents]:
        if (parent_dir / "settings.gradle").exists() or (parent_dir / "settings.gradle.kts").exists():
            base = parent_dir
            break
        if parent_dir == root:
            base = root
            break
    projects = {
        base.joinpath(*[p for p in m.group(1).split(":") if p])
        for m in re.finditer(r"project\s*\(\s*(?:path\s*[:=]\s*)?[\"']:?([\w.:-]+)[\"']", clean)
    }
    # ``implementation(libs.orm.core)``: the coordinates the version catalog
    # gives the alias stand in its place, so the module is classified by
    # them and not by how the alias is spelled. An alias the catalog does not
    # have stays as written.
    catalog = _catalog(base / "gradle" / "libs.versions.toml", root)
    if catalog:
        def coordinates(m: re.Match[str]) -> str:
            accessor = re.sub(r"\.(?:get|asProvider)$", "", m.group(1)).lower()
            found = catalog.get(accessor)
            return m.group(0) if found is None else " ".join(found)

        accessor_re = re.compile(r"\blibs\.((?:[A-Za-z]\w*)(?:\.[A-Za-z]\w*)*)")
        clean = accessor_re.sub(coordinates, clean)
        text = accessor_re.sub(coordinates, text)
    return _Module(
        here, text, here.name, None, set(), projects,
        bool(_JPA_MARKER_RE.search(clean)), bool(_SPRING_JPA_RE.search(clean)),
    )


def _walk(root: Path, max_depth: int | None = None) -> Iterator[tuple[Path, list[str]]]:
    """Directories under ``root`` that may hold a module, and their files."""
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        if max_depth is not None and len(here.relative_to(root).parts) >= max_depth:
            dirnames[:] = []
        dirnames[:] = sorted(
            d for d in dirnames
            if not d.startswith(".") and d.lower() not in _SKIP_DIRS and d != "src"
        )
        yield here, filenames


def _modules(root: Path, max_depth: int | None = None) -> dict[Path, _Module]:
    modules: dict[Path, _Module] = {}
    for here, filenames in _walk(root, max_depth):
        if any(b in filenames for b in _BUILD_FILES):
            try:
                if os.path.islink(here):
                    here.resolve().relative_to(root)
            except (OSError, ValueError):
                continue
            m = _module(here, filenames, root)
            if m is not None:
                modules[here] = m
    return modules


def _graph(modules: dict[Path, _Module]) -> dict[Path, set[Path]]:
    """What each module depends on in the workspace: its Maven parent and the
    modules it names as dependencies."""
    by_coordinates: dict[tuple[str | None, str], Path] = {}
    by_artifact: dict[str, list[Path]] = {}
    for here, m in sorted(modules.items()):
        if m.artifact:
            by_coordinates.setdefault((m.group, m.artifact), here)
            by_artifact.setdefault(m.artifact, []).append(here)

    def find(group: str | None, artifact: str) -> Path | None:
        # ``groupId:artifactId`` when both are known; else an artifactId only
        # one module of a matching (or unknown) group has.
        if group is not None and (group, artifact) in by_coordinates:
            return by_coordinates[(group, artifact)]
        found = [
            p for p in by_artifact.get(artifact, [])
            if group is None or modules[p].group is None or modules[p].group == group
        ]
        return found[0] if len(found) == 1 else None

    uses: dict[Path, set[Path]] = {}
    for here, m in modules.items():
        out = {p for p in (find(g, a) for g, a in m.depends) if p is not None}
        if m.parent:
            parent = find(*m.parent)
            if parent is not None:
                out.add(parent)
        out |= {p for p in m.projects if p in modules}
        out.discard(here)
        uses[here] = out
    return uses


def _closure(uses: dict[Path, set[Path]], start: Path) -> set[Path]:
    seen = {start}
    stack = [start]
    while stack:
        for nxt in uses.get(stack.pop(), ()):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen


def jpa_modules(root: Path, max_depth: int | None = None) -> dict[Path, _Module]:
    """Modules under ``root`` that depend on JPA, directly or through another
    module of the workspace."""
    modules = _modules(root, max_depth)
    uses = _graph(modules)
    return {
        here: m for here, m in modules.items()
        if any(modules[p].marker for p in _closure(uses, here))
    }


def _sources(module: Path, others: set[Path], root: Path, exclude_globs: Sequence[str]) -> Iterator[Path]:
    """Java sources and configuration files of ``module``, up to the modules inside it."""
    prefix = len(str(root)) + 1
    for dirpath, dirnames, filenames in os.walk(module):
        here = Path(dirpath)
        keep = []
        for d in sorted(dirnames):
            if d.startswith(".") or d.lower() in _SKIP_DIRS or here / d in others:
                continue
            if here.name == "src" and d.lower() in _TEST_SOURCE_DIRS:
                continue
            keep.append(d)
        dirnames[:] = keep
        for name in filenames:
            if not (name.endswith(".java") or _CONFIG_RE.match(name)) or name in ("package-info.java", "module-info.java"):
                continue
            path = os.path.join(dirpath, name)
            rel = path[prefix:].replace(os.sep, "/")
            if exclude_globs and any(fnmatch(rel, g) for g in exclude_globs):
                continue
            try:
                if os.path.islink(path):
                    Path(path).resolve().relative_to(root)
            except (OSError, RuntimeError, ValueError):
                continue
            yield Path(path)


_PACKAGE_RE = re.compile(rf"^\s*package\s+({_QUALIFIED})\s*;", re.M)
#: Spring Boot 4 or Hibernate 7, whose default snake_case strategy differs a little.
_HIBERNATE7_RE = re.compile(
    r"spring-boot-starter-parent</artifactId>\s*<version>\s*[4-9]\."
    r"|org\.springframework\.boot[\"']?\)?\s*version\s*[\"'][4-9]\."
    r"|<spring-boot\.version>\s*[4-9]\.|<hibernate(?:-core)?\.version>\s*7\.|hibernate-core:7\."
)
_MANUAL_FACTORY_RE = re.compile(r"\bnew\s+LocalContainerEntityManagerFactoryBean\s*\(")


def scan_jpa_models(
    root: Path | str,
    exclude_globs: Sequence[str] = (),
    taken_names: Collection[str] = (),
) -> tuple[list[tuple[str, ParsedModel]], int]:
    """Return ``([(app_directory, model), ...], file_count)`` for ``root``.

    The entities of the workspace are one app, ``jpa`` unless ``taken_names``
    has that name."""
    root_path = Path(root).resolve()
    modules = _modules(root_path)
    uses = _graph(modules)
    closures = {here: _closure(uses, here) for here in modules}
    jpa = {here for here in modules if any(modules[p].marker for p in closures[here])}
    if not jpa:
        return [], 0
    files: list[_File] = []
    lazy: dict[str, tuple[Path, Path]] = {}
    configs: dict[Path, list[str]] = {}
    manual: set[Path] = set()
    read = 0
    others = set(modules)
    for here in sorted(jpa):
        for path in _sources(here, others - {here}, root_path, exclude_globs):
            text = _read(path)
            if text is None:
                continue
            if not path.name.endswith(".java"):
                configs.setdefault(here, []).append(text)
                continue
            read += 1
            code = _mask(text) if ("NamingStrategy" in text or "EntityManagerFactoryBean" in text) else ""
            if "NamingStrategy" in code:
                # ``properties.put("hibernate.physical_naming_strategy", CamelCase...)`` or a bean.
                found = re.findall(r"\b(PhysicalNamingStrategyStandardImpl|CamelCaseToUnderscoresNamingStrategy"
                                   r"|SpringPhysicalNamingStrategy|PhysicalNamingStrategySnakeCaseImpl)\b", code)
                if found:
                    configs.setdefault(here, []).append(f"physical-strategy={found[0]}")
            if code and _MANUAL_FACTORY_RE.search(code):
                manual.add(here)
            if _PERSISTENCE_RE.search(text):
                files.append(_parse_file(path, text, here))
            else:
                m = _PACKAGE_RE.search(text[:4000])
                package = re.sub(r"\s+", "", m.group(1)) if m else ""
                stem = path.name[:-5]
                lazy.setdefault(f"{package}.{stem}" if package else stem, (path, here))
    if not files:
        return [], read
    dependents: dict[Path, set[Path]] = {here: set() for here in modules}
    for here, members in closures.items():
        for p in members:
            dependents[p].add(here)
    namings: dict[Path, _Naming] = {}
    for here in jpa:
        related = closures[here] | dependents[here]
        if any(modules[p].eclipselink for p in related):
            # EclipseLink and OpenJPA don't read Hibernate's naming strategies.
            namings[here] = _Naming("standard", False, "names as written (EclipseLink or OpenJPA)")
            continue
        spring = any(modules[p].spring for p in related)
        texts = [t for p in sorted(related) for t in configs.get(p, [])]
        builds = "\n".join(modules[p].build for p in related)
        hibernate7 = bool(_HIBERNATE7_RE.search(builds))
        namings[here] = _naming(spring, any(p in manual for p in related), _settings(texts), hibernate7)
    project = _Project(files, lazy, root_path)
    name = "jpa"
    number = 2
    while name in taken_names:
        name = f"jpa_{number}"
        number += 1
    models = _Builder(project, namings, name).build()
    return [(str(root_path), m) for m in models], read


def has_jpa_project(root: Path | str, max_depth: int = 4) -> bool:
    """True when a Maven or Gradle module that depends on JPA is at most
    ``max_depth`` directories below ``root``."""
    return bool(jpa_modules(Path(root).resolve(), max_depth=max_depth))
