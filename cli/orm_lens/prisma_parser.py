"""Prisma schema files — static parser, standard library only.

Reads ``.prisma`` files without Node, the Prisma CLI or a database. Every
``model`` and ``view`` becomes a :class:`~orm_lens.models.ParsedModel` with
``orm = "prisma"``:

* Scalar, enum, composite-type and ``Unsupported("...")`` fields are columns.
* The column named in ``@relation(fields: [...])`` becomes the relation:
  ``ForeignKey``, or ``OneToOneField`` when the key columns are unique. A
  composite key is one relation, shown on one of its columns.
* Fields typed as another model (``author User``, ``posts Post[]``) are not
  columns and go to :attr:`ParsedModel.relationships`.
* A many-to-many without a model of its own is also listed once in
  ``fields`` as a ``ManyToManyField``, through its ``_AToB`` table in SQL
  databases. MongoDB keeps the ids in the documents and has no such table.

A relation without ``onDelete`` gets Prisma's own default, see
:func:`_default_on_delete`.

A schema can be split over several files. :func:`_group_files` decides which
files belong together, so two schemas in one repository keep their own
models even when the names are the same.
"""

from __future__ import annotations

import json
import os
import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

from .models import ParsedField, ParsedModel, ParsedRelationship

_SKIP_DIRS = frozenset(
    {
        "node_modules", "venv", "env", "__pycache__", "dist", "build",
        "test", "tests", "__tests__",
    }
)
# Directories that say nothing about which app a schema belongs to:
# ``apps/billing/prisma/schema/user.prisma`` is ``billing``. Directly under
# a monorepo container the name is the package's own (``packages/prisma``).
_GENERIC_DIRS = frozenset({"prisma", "schema", "schemas", "models", "src"})
_CONTAINER_DIRS = frozenset({"packages", "apps", "libs", "services", "internal-packages"})

_BLOCK_RE = re.compile(
    r"^[ \t]*(model|view|type|enum|datasource|generator)[ \t]+([A-Za-z]\w*)[ \t]*\{", re.M
)
_FIELD_RE = re.compile(
    r"([A-Za-z]\w*)\s+(Unsupported\s*\(\s*\"(?:[^\"\\]|\\.)*\"\s*\)|[A-Za-z]\w*)\s*(\[\s*\]|\?)?\s*(.*)",
    re.S,
)
_ATTRIBUTE_RE = re.compile(r"@@?([A-Za-z][\w.]*)")
_NAMED_ARG_RE = re.compile(r"([A-Za-z]\w*)\s*:\s*(.*)", re.S)
_STRING_RE = re.compile(r'"((?:[^"\\\n]|\\.)*)"')

_ON_DELETE = {
    "Cascade": "CASCADE",
    "Restrict": "RESTRICT",
    "NoAction": "NO_ACTION",
    "SetNull": "SET_NULL",
    "SetDefault": "SET_DEFAULT",
}


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------


def _string_end(text: str, start: int) -> int:
    """Index just past the string that opens at ``start``. A string never
    spans lines, so an unclosed one ends with its line."""
    i = start + 1
    while i < len(text) and text[i] != "\n":
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == '"':
            return i + 1
        i += 1
    return min(i, len(text))


def _blank_comments(source: str) -> str:
    """``source`` with comments replaced by spaces. Offsets and line numbers
    stay the same, and ``//`` inside a string is kept."""
    out: list[str] = []
    i = 0
    while i < len(source):
        if source[i] == '"':
            end = _string_end(source, i)
            out.append(source[i:end])
        elif source.startswith("//", i):
            newline = source.find("\n", i)
            end = len(source) if newline < 0 else newline
            out.append(" " * (end - i))
        elif source.startswith("/*", i):
            close = source.find("*/", i + 2)
            end = len(source) if close < 0 else close + 2
            out.append("".join("\n" if ch == "\n" else " " for ch in source[i:end]))
        else:
            end = i + 1
            out.append(source[i])
        i = end
    return "".join(out)


def _closing(text: str, start: int) -> int:
    """Index of the bracket that closes the one at ``start``, or -1."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack: list[str] = []
    i = start
    while i < len(text):
        ch = text[i]
        if ch == '"':
            i = _string_end(text, i)
            continue
        if ch in pairs:
            stack.append(pairs[ch])
        elif stack and ch == stack[-1]:
            stack.pop()
            if not stack:
                return i
        i += 1
    return -1


def _split_top_level(text: str) -> list[str]:
    """``text`` split on the commas outside brackets and strings."""
    parts: list[str] = []
    depth = start = i = 0
    while i < len(text):
        ch = text[i]
        if ch == '"':
            i = _string_end(text, i)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
        i += 1
    parts.append(text[start:].strip())
    return [part for part in parts if part]


def _statements(text: str, start: int, end: int) -> Iterable[tuple[int, str]]:
    """``(offset, statement)`` for each entry of a block body. An attribute
    whose arguments span lines is one statement."""
    i = begin = start
    while i <= end:
        if i == end or text[i] == "\n":
            statement = text[begin:i]
            if statement.strip():
                yield begin + len(statement) - len(statement.lstrip()), statement.strip()
            begin = i + 1
        elif text[i] == '"':
            i = min(_string_end(text, i), end)
            continue
        elif text[i] in "([":
            close = _closing(text, i)
            if 0 <= close < end:
                i = close
        i += 1


@dataclass
class _Attribute:
    name: str
    raw: str = ""
    """The arguments as written, without the parentheses."""
    positional: list[str] = field(default_factory=list)
    named: dict[str, str] = field(default_factory=dict)

    def value(self, name: str) -> str | None:
        """Argument ``name``, which Prisma also accepts as the first one
        without its name (``@@id([a, b])``, ``@@map("users")``)."""
        if name in self.named:
            return self.named[name]
        return self.positional[0] if self.positional else None


def _attributes(text: str) -> list[_Attribute]:
    out: list[_Attribute] = []
    i = 0
    while i < len(text):
        if text[i] == '"':
            i = _string_end(text, i)
            continue
        match = _ATTRIBUTE_RE.match(text, i)
        if match is None:
            i += 1
            continue
        attribute = _Attribute(match.group(1))
        i = match.end()
        opening = i
        while opening < len(text) and text[opening] in " \t":
            opening += 1
        if text.startswith("(", opening):
            close = _closing(text, opening)
            if close < 0:
                close = len(text)
            attribute.raw = text[opening + 1 : close].strip()
            for arg in _split_top_level(attribute.raw):
                named = _NAMED_ARG_RE.fullmatch(arg)
                if named:
                    attribute.named[named.group(1)] = named.group(2).strip()
                else:
                    attribute.positional.append(arg)
            i = close + 1
        out.append(attribute)
    return out


def _string(text: str | None) -> str | None:
    """The value of a string literal. Prisma uses JSON's escapes; a literal
    with any other escape keeps its text as written."""
    match = _STRING_RE.fullmatch((text or "").strip())
    if match is None:
        return None
    try:
        return str(json.loads(match.group(0), strict=False))
    except ValueError:
        return match.group(1)


def _one_line(text: str) -> str:
    """``text`` with each run of whitespace outside strings as one space."""
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] == '"':
            end = _string_end(text, i)
            out.append(text[i:end])
        else:
            end = text.find('"', i)
            end = len(text) if end < 0 else end
            out.append(re.sub("[ \t\r\n]+", " ", text[i:end]))
        i = end
    return "".join(out).strip()


def _names(text: str | None) -> tuple[str, ...]:
    """Field names of a ``[a, b(sort: Desc)]`` list."""
    text = (text or "").strip()
    if not (text.startswith("[") and text.endswith("]")):
        return ()
    names = (re.match(r"[A-Za-z][\w.]*", part) for part in _split_top_level(text[1:-1]))
    return tuple(match.group(0) for match in names if match)


# ---------------------------------------------------------------------------
# One file
# ---------------------------------------------------------------------------


@dataclass
class _Field:
    name: str
    type: str
    arity: str
    """``""`` for a required field, ``"?"`` or ``"[]"``."""
    args: str
    line: int
    attributes: list[_Attribute]

    def attribute(self, name: str) -> _Attribute | None:
        return next((a for a in self.attributes if a.name == name), None)

    def relation_name(self) -> str | None:
        relation = self.attribute("relation")
        return _string(relation.value("name")) if relation is not None else None

    def references(self) -> tuple[str, ...]:
        """The fields in ``@relation(references: [...])``."""
        relation = self.attribute("relation")
        return _names(relation.named.get("references")) if relation is not None else ()

    def key_fields(self) -> tuple[str, ...]:
        """The fields in ``@relation(fields: [...])``."""
        relation = self.attribute("relation")
        return _names(relation.named.get("fields")) if relation is not None else ()


@dataclass
class _Model:
    name: str
    line: int
    path: str
    fields: list[_Field] = field(default_factory=list)
    attributes: list[_Attribute] = field(default_factory=list)

    def attribute(self, name: str) -> _Attribute | None:
        return next((a for a in self.attributes if a.name == name), None)

    def primary_key(self) -> tuple[str, ...]:
        block = self.attribute("id")
        if block is not None:
            return _names(block.value("fields"))
        return tuple(f.name for f in self.fields if f.attribute("id"))[:1]

    def unique_keys(self) -> list[frozenset[str]]:
        """Every set of fields that identifies at most one row."""
        keys = [frozenset(self.primary_key())]
        keys += [frozenset({f.name}) for f in self.fields if f.attribute("unique")]
        keys += [
            frozenset(_names(a.value("fields"))) for a in self.attributes if a.name == "unique"
        ]
        return [key for key in keys if key]


@dataclass
class _File:
    path: Path
    models: list[_Model] = field(default_factory=list)
    has_datasource: bool = False
    provider: str | None = None
    relation_mode: str | None = None


def _parse_file(path: Path, source: str) -> _File:
    out = _File(path)
    text = _blank_comments(source)
    newlines = [m.start() for m in re.finditer("\n", text)]
    pos = 0
    while True:
        block = _BLOCK_RE.search(text, pos)
        if block is None:
            return out
        body = block.end()
        close = _closing(text, body - 1)
        if close < 0:
            # A block that is still being typed must not swallow the next one.
            following = _BLOCK_RE.search(text, body)
            close = following.start() if following else len(text)
        pos = close
        kind = block.group(1)
        if kind == "datasource":
            out.has_datasource = True
            for _, statement in _statements(text, body, close):
                key, _, value = statement.partition("=")
                if key.strip() == "provider":
                    out.provider = _string(value)
                elif key.strip() == "relationMode":
                    out.relation_mode = _string(value)
        elif kind in ("model", "view"):
            model = _Model(block.group(2), bisect_left(newlines, block.start(1)), str(path))
            for offset, statement in _statements(text, body, close):
                if statement.startswith("@@"):
                    model.attributes.extend(_attributes(statement))
                    continue
                match = _FIELD_RE.fullmatch(statement)
                if match is None:
                    continue
                args = _one_line(match.group(4))
                model.fields.append(
                    _Field(
                        name=match.group(1),
                        type=match.group(2),
                        arity="".join((match.group(3) or "").split()),
                        args=args,
                        line=bisect_left(newlines, offset),
                        attributes=_attributes(args),
                    )
                )
            out.models.append(model)


# ---------------------------------------------------------------------------
# One schema
# ---------------------------------------------------------------------------


def _default_on_delete(required: bool, provider: str | None, relation_mode: str | None) -> str:
    """What Prisma does when a relation has no ``onDelete``.

    Same rule as ``default_on_delete_action`` in prisma-engines: ``SetNull``
    for an optional relation, ``Restrict`` for a required one, and
    ``NoAction`` where the database has no ``RESTRICT`` (SQL Server, unless
    Prisma emulates the foreign keys).
    """
    if not required:
        return "SET_NULL"
    if provider == "sqlserver" and relation_mode != "prisma":
        return "NO_ACTION"
    return "RESTRICT"


@dataclass
class _Key:
    """The side of a relation that holds the foreign key."""

    field: _Field
    columns: tuple[str, ...]
    on_delete: str
    unique: bool


def _keys(model: _Model, models: dict[str, _Model], schema: list[_File]) -> list[_Key]:
    provider = next((s.provider for s in schema if s.provider), None)
    relation_mode = next((s.relation_mode for s in schema if s.relation_mode), None)
    scalars = {f.name: f for f in model.fields if f.type not in models}
    unique = model.unique_keys()
    keys: list[_Key] = []
    for f in model.fields:
        columns = f.key_fields()
        if f.type not in models or f.arity == "[]" or not columns:
            continue
        if any(name not in scalars for name in columns):
            continue
        relation = f.attribute("relation")
        action = _ON_DELETE.get(relation.named.get("onDelete", "")) if relation else None
        # One required column makes the whole relation required, whatever
        # the relation field itself says.
        required = f.arity != "?" or any(scalars[name].arity == "" for name in columns)
        keys.append(
            _Key(
                field=f,
                columns=columns,
                on_delete=action or _default_on_delete(required, provider, relation_mode),
                unique=any(key <= frozenset(columns) for key in unique),
            )
        )
    return keys


def _apply_keys(model: ParsedModel, keys: list[_Key]) -> None:
    """Put each foreign key on one of its columns.

    Two composite keys often share a column (``[tenantId, userId]`` and
    ``[tenantId, projectId]``). Each is put on the column the fewest keys
    use, shortest keys first, so neither hides the other. When every column
    is taken, the relation gets a row of its own that is not drawn as a
    column.
    """
    columns = {f.name: f for f in model.fields}
    uses = Counter(name for key in keys for name in key.columns)
    for key in sorted(keys, key=lambda k: len(k.columns)):
        free = [name for name in key.columns if not columns[name].is_relation]
        if free:
            target = columns[min(free, key=lambda name: uses[name])]
            target.is_relation = True
        else:
            target = ParsedField(
                name=key.field.name,
                type="relationship",
                args=key.field.args,
                is_relation=True,
                line_number=key.field.line,
            )
            model.fields.append(target)
        target.related_model = key.field.type
        target.relation_kind = "OneToOneField" if key.unique else "ForeignKey"
        target.on_delete = key.on_delete
        target.key_columns = key.columns
        references = key.field.references()
        if len(references) == len(key.columns):
            target.references = references


def _is_many_to_many(model: _Model, f: _Field, target: _Model) -> bool:
    """True when both sides of ``f``'s relation are lists."""
    name = f.relation_name()
    sides = [g for g in target.fields if g.type == model.name and g.relation_name() == name]
    if model is target:
        # ``followers User[] @relation("Follows")`` and ``following User[]
        # @relation("Follows")`` are both in ``sides``.
        return len(sides) == 2 and all(g.arity == "[]" for g in sides)
    return f.arity == "[]" and len(sides) == 1 and sides[0].arity == "[]"


def _meta(model: _Model) -> dict[str, str]:
    """Block attributes as written. A repeated one, such as ``@@index``, is
    joined into one value."""
    out: dict[str, list[str]] = {}
    for attribute in model.attributes:
        out.setdefault(attribute.name, []).append(_one_line(attribute.raw) or "true")
    return {name: "; ".join(values) for name, values in out.items()}


def _build_model(
    m: _Model, models: dict[str, _Model], schema: list[_File], app_name: str
) -> ParsedModel:
    table = m.attribute("map")
    model = ParsedModel(
        name=m.name,
        app_name=app_name,
        file_path=m.path,
        line_number=m.line,
        base_classes=[],
        meta=_meta(m),
        orm="prisma",
        table_name=(_string(table.value("name")) if table is not None else None) or m.name,
    )
    primary_key = m.primary_key()
    many_to_many: dict[str, ParsedField] = {}
    for f in m.fields:
        if f.type not in models:
            model.fields.append(
                ParsedField(
                    name=f.name,
                    type=f.type + ("[]" if f.arity == "[]" else ""),
                    args=f.args,
                    is_relation=False,
                    line_number=f.line,
                    nullable=f.arity == "?",
                    primary_key=f.name in primary_key,
                )
            )
            continue
        through = None
        if _is_many_to_many(m, f, models[f.type]):
            first, second = sorted((m.name, f.type))
            name = f.relation_name() or f"{first}To{second}"
            # Only MongoDB writes ``fields`` here: the ids are in the document.
            through = None if f.key_fields() else f"_{name}"
            if m.name == first and name not in many_to_many:
                many_to_many[name] = ParsedField(
                    name=f.name,
                    type="relationship",
                    args=f.args,
                    is_relation=True,
                    line_number=f.line,
                    related_model=f.type,
                    relation_kind="ManyToManyField",
                    through_model=through,
                )
        model.relationships.append(
            ParsedRelationship(
                name=f.name,
                target=f.type,
                line_number=f.line,
                lazy=None,
                collection=f.arity == "[]",
                secondary=through,
            )
        )
    _apply_keys(model, _keys(m, models, schema))
    model.fields.extend(many_to_many.values())
    return model


def _build_schema(schema: list[_File], app_name: str) -> list[ParsedModel]:
    models: dict[str, _Model] = {}
    for parsed in schema:
        for m in parsed.models:
            models.setdefault(m.name, m)
    return [_build_model(m, models, schema, app_name) for m in models.values()]


# ---------------------------------------------------------------------------
# Workspace
# ---------------------------------------------------------------------------


def iter_prisma_files(
    root: Path, exclude_globs: Sequence[str] = (), max_depth: int | None = None
) -> Iterable[Path]:
    """Yield every ``.prisma`` file under ``root``, a resolved directory.

    Vendored, build and test directories are skipped, and so is a symlink
    that leads outside ``root``. ``max_depth`` limits how many directories
    down the walk goes.
    """
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        if max_depth is not None and len(here.relative_to(root).parts) >= max_depth:
            dirnames[:] = []
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and d not in _SKIP_DIRS
        )
        for name in sorted(filenames):
            if not name.endswith(".prisma"):
                continue
            path = here / name
            rel = path.relative_to(root).as_posix()
            if any(fnmatch(rel, pattern) for pattern in exclude_globs):
                continue
            try:
                real = path.resolve()
                real.relative_to(root)
                # Reading a named pipe would block the scan.
                if not real.is_file():
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            yield path


def _group_files(files: list[_File]) -> list[list[_File]]:
    """Split ``files`` into schemas.

    Prisma needs exactly one ``datasource`` per schema, so each file that
    declares one starts a schema. A file without it belongs to the nearest
    directory at or above it that holds such a file. When that directory
    holds several (``schema.postgres.prisma`` next to
    ``schema.sqlite.prisma``), nothing says which one the file is part of,
    so it is grouped with the other leftover files of its own directory.
    """
    heads: dict[Path, list[_File]] = {}
    for parsed in files:
        if parsed.has_datasource:
            heads.setdefault(parsed.path.parent, []).append(parsed)
    groups: dict[Path, list[_File]] = {
        head.path: [head] for same_dir in heads.values() for head in same_dir
    }
    for parsed in files:
        if parsed.has_datasource:
            continue
        nearest = next((heads[d] for d in parsed.path.parents if d in heads), [])
        key = nearest[0].path if len(nearest) == 1 else parsed.path.parent
        groups.setdefault(key, []).append(parsed)
    return [group for group in groups.values() if any(f.models for f in group)]


def _app_for(group: list[_File], root: Path) -> tuple[Path, str]:
    """Directory and name of the app that owns a schema."""
    directory = group[0].path.parent
    while (
        directory != root
        and directory.name in _GENERIC_DIRS
        and directory.parent.name not in _CONTAINER_DIRS
    ):
        directory = directory.parent
    # The name of the checkout directory differs between machines.
    return directory, "prisma" if directory == root else directory.name


def scan_prisma_models(
    root: Path | str,
    exclude_globs: Sequence[str] = (),
    taken_names: Collection[str] = (),
) -> tuple[list[tuple[str, ParsedModel]], int]:
    """Return ``([(app_directory, model), ...], file_count)`` for ``root``.

    Every schema gets an app name of its own, different from ``taken_names``.
    """
    root_path = Path(root).resolve()
    files: list[_File] = []
    for path in iter_prisma_files(root_path, exclude_globs):
        try:
            source = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        files.append(_parse_file(path, source))

    schemas = [(group, *_app_for(group, root_path)) for group in _group_files(files)]
    names = Counter(name for _, _, name in schemas)
    reserved = {*taken_names, *names}
    out: list[tuple[str, ParsedModel]] = []
    for group, directory, name in schemas:
        if names[name] > 1 or name in taken_names:
            # The name is not this schema's alone; the path tells them apart,
            # and a number does when two paths differ only in punctuation.
            rel = group[0].path.relative_to(root_path).with_suffix("")
            base = name = re.sub(r"\W+", "_", rel.as_posix())
            number = 2
            while name in reserved:
                name = f"{base}_{number}"
                number += 1
            reserved.add(name)
        out.extend((str(directory), model) for model in _build_schema(group, name))
    return out, len(files)


def has_prisma_schema(root: Path | str, max_depth: int = 4) -> bool:
    """True when there is a ``.prisma`` file at most ``max_depth`` directories
    below ``root``, deep enough for ``packages/db/prisma/schema/``."""
    files = iter_prisma_files(Path(root).resolve(), max_depth=max_depth)
    return next(iter(files), None) is not None
