"""Rails schemas, read from the ``db/schema.rb`` Active Record dumps.

``bin/rails db:schema:dump`` (run by every ``db:migrate``) writes the whole
database schema as Ruby: one ``create_table`` block per table, its columns and
indexes, then one ``add_foreign_key`` line per foreign key. The file is
generated, so its shape is regular enough to read without running Ruby.

Rails 8 apps keep a schema per database (``db/queue_schema.rb``,
``db/cache_schema.rb``, ...); each one is an app of its own. Associations
(``belongs_to``, ``has_many``) live in the model classes and are not read:
only the foreign keys the database has are, with what each does on delete.
A project that dumps ``db/structure.sql`` instead has no ``schema.rb`` and
shows nothing here.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from .models import ParsedField, ParsedModel

_SKIP_DIRS = frozenset(
    {
        "node_modules", "venv", "env", "__pycache__", "site-packages",
        "dist", "build", "coverage", "vendor", "tmp", "log",
        "test", "tests", "spec", "__tests__",
    }
)
_SCHEMA_FILE_RE = re.compile(r"^(?:(\w+)_)?schema\.rb$")
_HEADER_RE = re.compile(r"\bActiveRecord::Schema\b")
_CREATE_RE = re.compile(r'^\s*create_table\s+("(?:[^"\\]|\\.)*")(.*?)\s+do\s*\|\s*(\w+)\s*\|\s*$')
_END_RE = re.compile(r"^\s*end\s*$")
_FOREIGN_KEY_RE = re.compile(r"^\s*add_foreign_key\s+(.*)$")
_ON_DELETE = {"cascade": "CASCADE", "nullify": "SET_NULL", "restrict": "RESTRICT"}
# Words Active Support's inflector does not make singular by dropping an "s".
_IRREGULAR = {
    "people": "person", "men": "man", "women": "woman", "children": "child",
    "mice": "mouse", "geese": "goose", "feet": "foot", "teeth": "tooth",
    "oxen": "ox", "data": "datum", "media": "medium", "criteria": "criterion",
    "analyses": "analysis", "statuses": "status", "aliases": "alias",
    "indices": "index", "matrices": "matrix", "vertices": "vertex",
    "quizzes": "quiz", "buses": "bus", "moves": "move", "sexes": "sex",
}


# ---------------------------------------------------------------------------
# Ruby literals
# ---------------------------------------------------------------------------


def _split_args(text: str) -> list[str]:
    """Split a Ruby argument list on its top-level commas."""
    parts: list[str] = []
    depth = 0
    quote = ""
    start = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
        i += 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _string(text: str) -> str | None:
    """The value of a Ruby string literal, else ``None``."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return re.sub(r"\\(.)", r"\1", text[1:-1])
    return None


def _value(text: str) -> Any:
    """A Ruby literal as Python: strings, symbols, arrays, numbers, booleans
    and ``nil``; a lambda (``-> { "now()" }``) gives the SQL it returns."""
    text = text.strip()
    string = _string(text)
    if string is not None:
        return string
    if text.startswith(":"):
        return _string(text[1:]) or text[1:]
    if text.startswith("[") and text.endswith("]"):
        return [_value(part) for part in _split_args(text[1:-1])]
    if text.startswith("{") and text.endswith("}"):
        return _call(text[1:-1])[1]
    if text.startswith("->"):
        body = text[2:].strip().removeprefix("{").removesuffix("}").strip()
        inner = _string(body)
        return inner if inner is not None else body
    if text in ("true", "false"):
        return text == "true"
    if text == "nil":
        return None
    return text


def _call(text: str) -> tuple[list[Any], dict[str, Any]]:
    """Positional values and keyword options of a call's argument list.

    ``default`` keeps its Ruby text (``""``, ``0``, ``[]``), except that a
    lambda gives the SQL it returns: a string default is a value, not SQL.
    """
    positional: list[Any] = []
    options: dict[str, Any] = {}
    for part in _split_args(text):
        m = re.match(r"^(\w+):\s+(.*)$", part, re.S) or re.match(r'^"(\w+)"\s*=>\s*(.*)$', part, re.S)
        if m:
            key, raw = m.group(1), m.group(2).strip()
            if key == "default" and not raw.startswith("->"):
                options[key] = None if raw == "nil" else raw
            else:
                options[key] = _value(raw)
        else:
            positional.append(_value(part))
    return positional, options


def singular_forms(word: str) -> list[str]:
    """Singular forms Active Support may give ``word``, most likely first."""
    lower = word.lower()
    if lower in _IRREGULAR:
        return [_IRREGULAR[lower], word]
    out: list[str] = []
    # Active Support matches an irregular plural at the end of the word too:
    # ``admin_people`` is ``admin_person``.
    for plural in sorted(_IRREGULAR, key=len, reverse=True):
        if lower.endswith(plural):
            out.append(word[: -len(plural)] + _IRREGULAR[plural])
            break
    # Active Support's ``-sis`` rules: ``diagnoses`` is ``diagnosis``, ``axes`` is ``axis``.
    for pattern, replacement in (
        (r"(analy|ba|diagno|parenthe|progno|synop|the)s[ie]s$", r"\1sis"),
        (r"(cris|test)(is|es)$", r"\1is"),
        (r"^ax[ie]s$", "axis"),
    ):
        if re.search(pattern, word, re.I):
            out.append(re.sub(pattern, replacement, word, flags=re.I))
    if word.endswith("ies") and len(word) > 3:
        out.append(word[:-3] + "y")
    if word.endswith("ves"):
        out += [word[:-3] + "f", word[:-3] + "fe"]
    if re.search(r"(ss|x|ch|sh|z|o|us)es$", word):
        out.append(word[:-2])
    if word.endswith("s") and not word.endswith("ss"):
        out.append(word[:-1])
    # Uncountable words (``news``, ``equipment``) stay as they are.
    out.append(word)
    return list(dict.fromkeys(out))


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


@dataclass
class _Column:
    name: str
    type: str
    not_null: bool
    default: str | None
    line: int
    primary_key: bool = False
    unique: bool = False


@dataclass
class _ForeignKey:
    from_table: str
    to_table: str
    columns: tuple[str, ...]
    references: tuple[str, ...]
    on_delete: str
    name: str
    line: int


@dataclass
class _Table:
    name: str
    line: int
    columns: dict[str, _Column] = field(default_factory=dict)
    primary_key: tuple[str, ...] = ()
    unique: list[frozenset[str]] = field(default_factory=list)


@dataclass
class _Schema:
    path: Path
    tables: list[_Table]
    foreign_keys: list[_ForeignKey]


def _default(value: Any) -> str | None:
    return None if value is None else str(value)


def _column_type(kind: str, options: dict[str, Any]) -> str:
    if kind == "virtual":
        kind = str(options.get("type", "virtual"))
    if options.get("limit") is not None and kind in ("string", "varchar", "char", "binary"):
        kind = f"{kind}({options['limit']})"
    elif options.get("precision") is not None and kind in ("decimal", "numeric"):
        scale = options.get("scale")
        kind = f"{kind}({options['precision']}{f', {scale}' if scale is not None else ''})"
    if options.get("array"):
        kind += "[]"
    return kind


def _id_column(name: str, options: dict[str, Any], line: int) -> _Column:
    """The primary key ``create_table`` adds when the block does not list it."""
    kind = options.get("id")
    # A key with more attributes is dumped as ``id: { type: :string, limit: 32 }``.
    spec = kind if isinstance(kind, dict) else {}
    if spec:
        kind = spec.get("type", "bigint")
    return _Column(
        name=name,
        type=_column_type(kind, spec) if isinstance(kind, str) else "bigint",
        not_null=True,
        default=_default(spec.get("default", options.get("default"))),
        line=line,
        primary_key=True,
    )


def parse_schema(path: Path, text: str) -> _Schema | None:
    """Read one ``schema.rb``; ``None`` when it is not an Active Record dump."""
    if not _HEADER_RE.search(text):
        return None
    tables: list[_Table] = []
    foreign_keys: list[_ForeignKey] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        create = _CREATE_RE.match(lines[i])
        if create:
            _, options = _call(create.group(2).lstrip().removeprefix(","))
            table = _Table(name=_string(create.group(1)) or "", line=i)
            block = create.group(3)
            i += 1
            while i < len(lines) and not _END_RE.match(lines[i]):
                _table_line(table, block, lines[i], i)
                i += 1
            _primary_key(table, options)
            tables.append(table)
            i += 1
            continue
        fk = _FOREIGN_KEY_RE.match(lines[i])
        if fk:
            positional, options = _call(fk.group(1))
            if len(positional) >= 2 and all(isinstance(p, str) for p in positional[:2]):
                column = options.get("column")
                reference = options.get("primary_key", "id")
                foreign_keys.append(
                    _ForeignKey(
                        from_table=positional[0],
                        to_table=positional[1],
                        columns=tuple(column) if isinstance(column, list) else ((str(column),) if column else ()),
                        references=tuple(reference) if isinstance(reference, list) else (str(reference),),
                        on_delete=_ON_DELETE.get(str(options.get("on_delete")), "NO_ACTION"),
                        name=str(options.get("name") or ""),
                        line=i,
                    )
                )
        i += 1
    return _Schema(path=path, tables=tables, foreign_keys=foreign_keys)


def _table_line(table: _Table, block: str, line: str, number: int) -> None:
    m = re.match(rf"^\s*{re.escape(block)}\.(\w+)\s+(.*)$", line)
    if not m:
        return
    kind, rest = m.groups()
    positional, options = _call(rest)
    if kind in ("index", "unique_constraint"):
        columns = positional[0] if positional else None
        unique = kind == "unique_constraint" or options.get("unique")
        # A partial index, or one on an expression, is not a unique key.
        if unique and isinstance(columns, list) and not options.get("where"):
            table.unique.append(frozenset(str(c) for c in columns))
        return
    if kind in ("check_constraint", "exclusion_constraint", "timestamps"):
        return
    if not positional or not isinstance(positional[0], str):
        return
    name = positional[0]
    # A type Rails has no method for is dumped as ``t.column "state", "enum('a','b')"``.
    if kind == "column" and len(positional) > 1 and isinstance(positional[1], str):
        kind = positional[1]
    table.columns[name] = _Column(
        name=name,
        type=_column_type(kind, options),
        not_null=options.get("null") is False,
        default=_default(options.get("default")),
        line=number,
    )


def _primary_key(table: _Table, options: dict[str, Any]) -> None:
    key = options.get("primary_key")
    if isinstance(key, list):
        table.primary_key = tuple(str(k) for k in key)
    elif options.get("id") is False and not key:
        table.primary_key = ()
    else:
        name = str(key or "id")
        if name not in table.columns:
            # Listed first, as the database has it.
            table.columns = {name: _id_column(name, options, table.line), **table.columns}
        table.primary_key = (name,)
    for name in table.primary_key:
        if name in table.columns:
            table.columns[name].primary_key = True
            table.columns[name].not_null = True
    for key_columns in table.unique:
        if len(key_columns) == 1:
            (name,) = key_columns
            if name in table.columns:
                table.columns[name].unique = True


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


def _args(column: _Column) -> str:
    """The words the Drizzle reader uses, so ``UNIQUE`` is found the same way."""
    parts = []
    if column.not_null:
        parts.append("NOT NULL")
    if column.unique:
        parts.append("UNIQUE")
    # Last, so a default's text is never read as one of the words above.
    if column.default is not None:
        parts.append(f"DEFAULT {column.default}")
    return " ".join(parts)


def _model_names(tables: list[_Table]) -> dict[str, str]:
    """Model name of each table: its name, with any character other than a
    letter, digit or ``_`` (``"audit.events"``) made ``_`` so ``app.Model``
    still names one table."""
    plain = {t.name for t in tables if re.fullmatch(r"\w+", t.name)}
    taken = set(plain)
    out: dict[str, str] = {}
    for t in tables:
        if t.name in plain:
            out[t.name] = t.name
            continue
        base = name = re.sub(r"\W+", "_", t.name).strip("_") or "table"
        number = 2
        while name in taken:
            name = f"{base}_{number}"
            number += 1
        taken.add(name)
        out[t.name] = name
    return out


def key_columns(fk: _ForeignKey, table: _Table) -> tuple[str, ...]:
    """The columns of ``fk``. ``schema.rb`` leaves out ``column:`` when it is
    the singular of the target table followed by ``_id``, so the singular
    forms are tried against the table's columns."""
    if fk.columns:
        return fk.columns
    target = fk.to_table.rsplit(".", 1)[-1]
    for singular in singular_forms(target):
        if f"{singular}_id" in table.columns:
            return (f"{singular}_id",)
    return ()


def build_models(schema: _Schema, app_name: str) -> list[ParsedModel]:
    names = _model_names(schema.tables)
    tables = {t.name: t for t in schema.tables}
    models: dict[str, ParsedModel] = {}
    for table in schema.tables:
        model = ParsedModel(
            name=names[table.name],
            app_name=app_name,
            file_path=str(schema.path),
            line_number=table.line,
            base_classes=[],
            meta={"primaryKey": ", ".join(table.primary_key)} if len(table.primary_key) > 1 else {},
            orm="rails",
            table_name=table.name,
        )
        for column in table.columns.values():
            model.fields.append(
                ParsedField(
                    name=column.name,
                    type=column.type,
                    args=_args(column),
                    is_relation=False,
                    line_number=column.line,
                    nullable=not column.not_null,
                    primary_key=column.primary_key,
                )
            )
        models[table.name] = model
    keys: dict[str, list[tuple[_ForeignKey, tuple[str, ...]]]] = {}
    for fk in schema.foreign_keys:
        source = tables.get(fk.from_table)
        if source is None:
            continue
        columns = key_columns(fk, source)
        if columns and all(c in source.columns for c in columns):
            keys.setdefault(fk.from_table, []).append((fk, columns))
    for table_name, table_keys in keys.items():
        _apply_keys(models[table_name], tables[table_name], table_keys, names)
    return list(models.values())


def _apply_keys(
    model: ParsedModel,
    table: _Table,
    keys: list[tuple[_ForeignKey, tuple[str, ...]]],
    names: dict[str, str],
) -> None:
    """Put each foreign key on one of its columns, as the Drizzle reader does:
    the column the fewest keys use, shortest keys first, and a row of its own
    when every column is taken."""
    columns = {f.name: f for f in model.fields}
    uses = Counter(name for _, cols in keys for name in cols)
    unique = [*table.unique, frozenset(table.primary_key)]
    for fk, cols in sorted(keys, key=lambda k: len(k[1])):
        free = [name for name in cols if not columns[name].is_relation]
        if free:
            target = columns[min(free, key=lambda name: uses[name])]
            target.is_relation = True
        else:
            target = ParsedField(
                name=fk.name or f"fk_{fk.to_table}_{'_'.join(cols)}",
                type="relationship",
                args="",
                is_relation=True,
                line_number=fk.line,
            )
            model.fields.append(target)
        target.related_model = names.get(fk.to_table, fk.to_table)
        one_to_one = any(key and key <= frozenset(cols) for key in unique)
        target.relation_kind = "OneToOneField" if one_to_one else "ForeignKey"
        target.on_delete = fk.on_delete
        target.key_columns = cols
        if len(fk.references) == len(cols):
            target.references = fk.references


# ---------------------------------------------------------------------------
# Workspace
# ---------------------------------------------------------------------------


def iter_rails_schemas(
    root: Path, exclude_globs: Sequence[str] = (), max_depth: int | None = None
) -> list[Path]:
    """Every ``db/schema.rb`` and ``db/<name>_schema.rb`` under ``root``, a
    resolved directory.

    Vendored, build, log, tmp and test directories (the ``spec/dummy`` apps of
    engines included) are skipped, and so is a symlink that leads outside
    ``root``. ``max_depth`` limits how many directories down the walk goes.
    """
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        if max_depth is not None and len(here.relative_to(root).parts) >= max_depth:
            dirnames[:] = []
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in _SKIP_DIRS)
        if here.name != "db":
            continue
        for name in sorted(filenames):
            if not _SCHEMA_FILE_RE.match(name):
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
    """Directory and name of the app a schema file belongs to: the directory
    that holds ``db/``, and for ``queue_schema.rb`` the database's name."""
    owner = path.parent.parent
    database = _SCHEMA_FILE_RE.match(path.name)
    extra = database.group(1) if database else None
    base = "rails" if owner == root else owner.name
    if extra:
        base = extra if owner == root else f"{base}_{extra}"
    return owner, base


def scan_rails_models(
    root: Path | str,
    exclude_globs: Sequence[str] = (),
    taken_names: Collection[str] = (),
) -> tuple[list[tuple[str, ParsedModel]], int]:
    """Return ``([(app_directory, model), ...], file_count)`` for ``root``.

    Every schema file gets an app name of its own, different from
    ``taken_names``.
    """
    root_path = Path(root).resolve()
    schemas: list[_Schema] = []
    read = 0
    for path in iter_rails_schemas(root_path, exclude_globs):
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        read += 1
        schema = parse_schema(path, text)
        if schema is not None and schema.tables:
            schemas.append(schema)

    apps = [(s, *_app_for(s.path, root_path)) for s in schemas]
    names = Counter(name for _, _, name in apps)
    reserved = {*taken_names, *names}
    out: list[tuple[str, ParsedModel]] = []
    for schema, directory, name in apps:
        if names[name] > 1 or name in taken_names:
            # The name is not this schema's alone; the path tells them apart,
            # and a number does when two paths differ only in punctuation.
            rel = schema.path.relative_to(root_path).with_suffix("").as_posix()
            base = name = re.sub(r"\W+", "_", rel).strip("_") or "rails"
            number = 2
            while name in reserved:
                name = f"{base}_{number}"
                number += 1
            reserved.add(name)
        out.extend((str(directory), model) for model in build_models(schema, name))
    return out, read


def has_rails_schema(root: Path | str, max_depth: int = 4) -> bool:
    """True when a ``db/schema.rb`` is at most ``max_depth`` directories below
    ``root``."""
    return bool(iter_rails_schemas(Path(root).resolve(), max_depth=max_depth))
