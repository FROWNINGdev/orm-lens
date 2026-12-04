"""Drizzle schemas, read from the snapshots ``drizzle-kit generate`` writes.

Next to every migration it generates, drizzle-kit keeps a JSON snapshot of
the whole schema: every table, column, key and index, already resolved. The
latest snapshot is the schema the migrations leave behind, so reading it
needs no TypeScript, no Node and no database.

Two layouts exist:

* drizzle-kit 0.x: ``<out>/meta/_journal.json`` lists the migrations and
  ``<out>/meta/<prefix>_snapshot.json`` holds each one's snapshot, with the
  tables keyed by name;
* drizzle-kit 1.x: ``<out>/<timestamp>_<name>/snapshot.json`` sits next to
  that migration's ``migration.sql``, with the schema as a flat ``ddl`` list.

Only the latest snapshot of each ``out`` directory is read, and each one is
an app of its own. Relations declared with ``relations()`` exist only in
TypeScript and are not read; foreign keys are, with what each does on
delete. A project that only runs ``drizzle-kit push`` has no snapshot and
shows nothing.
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
from typing import Any

from .models import ParsedField, ParsedModel

_SKIP_DIRS = frozenset(
    {
        "node_modules", "venv", "env", "__pycache__", "site-packages",
        "dist", "build", "coverage", "vendor", "test", "tests", "__tests__",
    }
)
# Directories that say nothing about which app a schema belongs to:
# ``packages/db/drizzle`` is ``db``. Directly under a monorepo container the
# name is the package's own.
_GENERIC_DIRS = frozenset(
    {"drizzle", "migrations", "migration", "db", "database", "src", "lib", "schema", "sql"}
)
_CONTAINER_DIRS = frozenset({"packages", "apps", "libs", "services", "internal-packages"})
#: ``parser.DEFAULT_EXCLUDES`` entries that only exist for Django migrations.
_MIGRATION_EXCLUDES = frozenset({"**/migrations/**"})
#: The schema a table is in when the snapshot names none.
_DEFAULT_SCHEMAS = frozenset({"", "public"})
_ON_DELETE = {
    "cascade": "CASCADE",
    "set null": "SET_NULL",
    "set default": "SET_DEFAULT",
    "restrict": "RESTRICT",
    "no action": "NO_ACTION",
}
#: The function that declares a table, by snapshot dialect.
TABLE_FUNCTIONS = {
    "postgresql": "pgTable",
    "postgres": "pgTable",
    "pg": "pgTable",
    "cockroach": "cockroachTable",
    "mysql": "mysqlTable",
    "singlestore": "singlestoreTable",
    "sqlite": "sqliteTable",
    "turso": "sqliteTable",
    "mssql": "mssqlTable",
}


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------


@dataclass
class _Column:
    name: str
    type: str
    not_null: bool
    default: str | None
    primary_key: bool
    unique: bool
    line: int


@dataclass
class _ForeignKey:
    name: str
    columns: tuple[str, ...]
    schema_to: str
    table_to: str
    columns_to: tuple[str, ...]
    on_delete: str
    line: int


@dataclass
class _Table:
    schema: str
    name: str
    line: int
    columns: dict[str, _Column] = field(default_factory=dict)
    primary_key: tuple[str, ...] = ()
    unique: list[frozenset[str]] = field(default_factory=list)
    foreign_keys: list[_ForeignKey] = field(default_factory=list)


@dataclass
class _Snapshot:
    path: Path
    dialect: str
    tables: list[_Table]


_DECODER = json.JSONDecoder()


class _Lines:
    """Zero-based line of an offset, with the line breaks found once per
    snapshot: a large flat snapshot has thousands of entities."""

    def __init__(self, text: str) -> None:
        self._breaks = [m.start() for m in re.finditer("\n", text)]

    def at(self, offset: int) -> int:
        return bisect_left(self._breaks, max(offset, 0))


def _value_end(text: str, position: int) -> int:
    """Offset just past the JSON value that starts at ``position``."""
    while position < len(text) and text[position] in " \t\r\n":
        position += 1
    try:
        return _DECODER.raw_decode(text, position)[1]
    except ValueError:
        return position


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _names(value: Any) -> tuple[str, ...]:
    """Column names from a list of names, of index columns, or ``"a,b"``."""
    if isinstance(value, str):
        return tuple(name.strip() for name in value.split(",") if name.strip())
    if not isinstance(value, list):
        return ()
    out: list[str] = []
    for item in value:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            if item.get("isExpression"):
                # An index on an expression is not a key of plain columns.
                return ()
            name = item.get("value", item.get("expression"))
            if not isinstance(name, str):
                return ()
            out.append(name)
    return tuple(out)


def _on_delete(value: Any) -> str:
    # Without ON DELETE the database takes no action.
    return _ON_DELETE.get(_text(value).strip().lower(), "NO_ACTION")


def _default(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _values(value: Any) -> list[Any]:
    if isinstance(value, dict):
        return list(value.values())
    if isinstance(value, list):
        return value
    return []


def _items(value: Any) -> list[tuple[str, Any]]:
    return list(value.items()) if isinstance(value, dict) else []


def _offsets(text: str, start: int, end: int, keys: Iterable[str]) -> dict[str, int]:
    """Offset of each ``"key":`` between ``start`` and ``end``, looked for in
    order. The search goes on after the value of the key just found, so a
    key that repeats inside a value (a column named ``type`` after the
    ``"type"`` of the one before) is not taken for it."""
    out: dict[str, int] = {}
    position = start
    for key in keys:
        # drizzle-kit writes "café" as is; an escaped "café" is valid too.
        found, token = -1, ""
        for candidate in dict.fromkeys((json.dumps(key, ensure_ascii=False) + ":", json.dumps(key) + ":")):
            at = text.find(candidate, position, end)
            if at >= 0 and (found < 0 or at < found):
                found, token = at, candidate
        out[key] = found if found >= 0 else position
        if found >= 0:
            position = _value_end(text, found + len(token))
    return out


def _legacy_tables(raw: dict[str, Any], text: str) -> list[_Table]:
    """Tables of a drizzle-kit 0.x snapshot (``tables`` keyed by name)."""
    entries = raw.get("tables")
    if not isinstance(entries, dict):
        return []
    keys = [k for k, t in entries.items() if isinstance(t, dict)]
    line_of = _Lines(text)
    starts = _offsets(text, max(text.find('"tables":'), 0), len(text), keys)
    out: list[_Table] = []
    for position, key in enumerate(keys):
        t = entries[key]
        start = starts[key]
        end = starts[keys[position + 1]] if position + 1 < len(keys) else len(text)
        table = _Table(
            schema=_text(t.get("schema")),
            name=_text(t.get("name")) or key.rsplit(".", 1)[-1],
            line=line_of.at(start),
        )
        columns = [(k, c) for k, c in _items(t.get("columns")) if isinstance(c, dict)]
        columns_at = text.find('"columns":', start, end)
        lines = _offsets(text, columns_at if columns_at >= 0 else start, end, [k for k, _ in columns])
        for key_name, c in columns:
            name = _text(c.get("name")) or key_name
            table.columns[name] = _Column(
                name=name,
                type=_text(c.get("type")),
                not_null=bool(c.get("notNull")),
                default=_default(c.get("default")),
                primary_key=bool(c.get("primaryKey")),
                unique=bool(c.get("isUnique") or c.get("unique")),
                line=line_of.at(lines[key_name]),
            )
        for pk in _values(t.get("compositePrimaryKeys")):
            names = _names(pk.get("columns") if isinstance(pk, dict) else pk)
            if names:
                table.primary_key = names
        for unique in _values(t.get("uniqueConstraints")):
            names = _names(unique.get("columns") if isinstance(unique, dict) else unique)
            if names:
                table.unique.append(frozenset(names))
        for index in _values(t.get("indexes")):
            if isinstance(index, dict) and index.get("isUnique") and not index.get("where"):
                names = _names(index.get("columns"))
                if names:
                    table.unique.append(frozenset(names))
        keys_at = text.find('"foreignKeys":', start, end)
        fks = [(k, fk) for k, fk in _items(t.get("foreignKeys")) if isinstance(fk, dict)]
        fk_lines = _offsets(text, keys_at if keys_at >= 0 else start, end, [k for k, _ in fks])
        for fk_key, fk in fks:
            table.foreign_keys.append(
                _ForeignKey(
                    name=_text(fk.get("name")) or fk_key,
                    columns=_names(fk.get("columnsFrom")),
                    schema_to=_text(fk.get("schemaTo")),
                    table_to=_text(fk.get("tableTo")),
                    columns_to=_names(fk.get("columnsTo")),
                    on_delete=_on_delete(fk.get("onDelete")),
                    line=line_of.at(fk_lines[fk_key]),
                )
            )
        out.append(table)
    return out


def _ddl_entities(text: str) -> list[tuple[dict[str, Any], int]]:
    """``(entity, line)`` for each entry of a 1.x snapshot's ``ddl`` list."""
    match = re.search(r'"ddl"\s*:\s*\[', text)
    if not match:
        return []
    line_of = _Lines(text)
    position = match.end()
    out: list[tuple[dict[str, Any], int]] = []
    while True:
        while position < len(text) and text[position] in " \t\r\n,":
            position += 1
        if position >= len(text) or text[position] == "]":
            return out
        try:
            entity, end = _DECODER.raw_decode(text, position)
        except ValueError:
            return out
        if isinstance(entity, dict):
            out.append((entity, line_of.at(position)))
        position = end


def _ddl_tables(text: str) -> list[_Table]:
    """Tables of a drizzle-kit 1.x snapshot (a flat ``ddl`` list)."""
    tables: dict[tuple[str, str], _Table] = {}
    rest: list[tuple[dict[str, Any], int]] = []
    for entity, line in _ddl_entities(text):
        if entity.get("entityType") == "tables":
            key = (_text(entity.get("schema")), _text(entity.get("name")))
            tables.setdefault(key, _Table(schema=key[0], name=key[1], line=line))
        else:
            rest.append((entity, line))
    for entity, line in rest:
        table = tables.get((_text(entity.get("schema")), _text(entity.get("table"))))
        if table is None:
            continue
        kind = entity.get("entityType")
        if kind == "columns":
            name = _text(entity.get("name"))
            table.columns[name] = _Column(
                name=name,
                type=_text(entity.get("type")),
                not_null=bool(entity.get("notNull")),
                default=_default(entity.get("default")),
                primary_key=False,
                unique=False,
                line=line,
            )
        elif kind == "pks":
            table.primary_key = _names(entity.get("columns"))
        elif kind == "uniques" or (
            kind == "indexes" and entity.get("isUnique") and not entity.get("where")
        ):
            names = _names(entity.get("columns"))
            if names:
                table.unique.append(frozenset(names))
        elif kind == "fks":
            table.foreign_keys.append(
                _ForeignKey(
                    name=_text(entity.get("name")),
                    columns=_names(entity.get("columns")),
                    schema_to=_text(entity.get("schemaTo")),
                    table_to=_text(entity.get("tableTo")),
                    columns_to=_names(entity.get("columnsTo")),
                    on_delete=_on_delete(entity.get("onDelete")),
                    line=line,
                )
            )
    return list(tables.values())


def parse_snapshot(path: Path, text: str) -> _Snapshot | None:
    """Read one snapshot; ``None`` when ``text`` is not a Drizzle snapshot."""
    try:
        raw = json.loads(text)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    if isinstance(raw.get("ddl"), list):
        tables = _ddl_tables(text)
    elif isinstance(raw.get("tables"), dict):
        tables = _legacy_tables(raw, text)
    else:
        return None
    for table in tables:
        if table.primary_key:
            for name in table.primary_key:
                if name in table.columns:
                    table.columns[name].primary_key = True
        else:
            table.primary_key = tuple(c.name for c in table.columns.values() if c.primary_key)
        table.unique.extend(frozenset({c.name}) for c in table.columns.values() if c.unique)
        for key in table.unique:
            if len(key) == 1:
                (name,) = key
                if name in table.columns:
                    table.columns[name].unique = True
    return _Snapshot(path=path, dialect=_text(raw.get("dialect")), tables=tables)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


def _args(column: _Column) -> str:
    parts = []
    if column.not_null:
        parts.append("NOT NULL")
    if column.unique:
        parts.append("UNIQUE")
    # Last, so a default's text is never read as one of the words above.
    if column.default is not None:
        parts.append(f"DEFAULT {column.default}")
    return " ".join(parts)


def is_unique_column(f: ParsedField) -> bool:
    """True when ``f``, a column of a Drizzle table, is unique on its own."""
    return "UNIQUE" in (f.args or "").split("DEFAULT ", 1)[0].split()


def _model_names(tables: list[_Table]) -> dict[tuple[str, str], str]:
    """Model name of each ``(schema, table)``: the table name, with the schema
    in front only when two schemas have a table of that name.

    ``app.Model`` reads the part after the last dot as the model, so a name
    such as ``pgTable("auth.users")`` becomes ``auth_users``, and a number
    tells it apart from a table that already has that name.
    """
    counts = Counter(t.name for t in tables)
    plain = {t.name for t in tables if counts[t.name] == 1 and re.fullmatch(r"\w+", t.name)}
    taken = set(plain)
    out: dict[tuple[str, str], str] = {}
    for t in tables:
        if t.name in plain:
            out[(t.schema, t.name)] = t.name
            continue
        name = t.name
        if counts[name] > 1 and t.schema not in _DEFAULT_SCHEMAS:
            name = f"{t.schema}_{t.name}"
        base = name = re.sub(r"\W+", "_", name).strip("_") or "table"
        number = 2
        while name in taken:
            name = f"{base}_{number}"
            number += 1
        taken.add(name)
        out[(t.schema, t.name)] = name
    return out


def _apply_keys(model: ParsedModel, table: _Table, targets: dict[tuple[str, str], str]) -> None:
    """Put each foreign key on one of its columns.

    Two composite keys often share a column; each goes on the column the
    fewest keys use, shortest keys first, so neither hides the other. When
    every column is taken, the key gets a row of its own that is not drawn
    as a column.
    """
    columns = {f.name: f for f in model.fields}
    keys = [fk for fk in table.foreign_keys if fk.columns and all(c in columns for c in fk.columns)]
    uses = Counter(name for fk in keys for name in fk.columns)
    unique = [*table.unique, frozenset(table.primary_key)]
    for fk in sorted(keys, key=lambda k: len(k.columns)):
        free = [name for name in fk.columns if not columns[name].is_relation]
        if free:
            target = columns[min(free, key=lambda name: uses[name])]
            target.is_relation = True
        else:
            target = ParsedField(
                name=fk.name,
                type="relationship",
                args="",
                is_relation=True,
                line_number=fk.line,
            )
            model.fields.append(target)
        # A target missing from the snapshot keeps its schema, so it is shown
        # as written and never taken for a table of that name elsewhere.
        target.related_model = targets.get((fk.schema_to, fk.table_to)) or (
            f"{fk.schema_to}.{fk.table_to}" if fk.schema_to else fk.table_to
        )
        one_to_one = any(key and key <= frozenset(fk.columns) for key in unique)
        target.relation_kind = "OneToOneField" if one_to_one else "ForeignKey"
        target.on_delete = fk.on_delete
        target.key_columns = fk.columns
        if len(fk.columns_to) == len(fk.columns):
            target.references = fk.columns_to


def build_models(snapshot: _Snapshot, app_name: str) -> list[ParsedModel]:
    names = _model_names(snapshot.tables)
    # A key names its target's schema as written; "" and "public" are one.
    targets = dict(names)
    for (schema, table_name), name in names.items():
        if schema in _DEFAULT_SCHEMAS:
            for default in _DEFAULT_SCHEMAS:
                targets.setdefault((default, table_name), name)
    out: list[ParsedModel] = []
    for table in snapshot.tables:
        meta = {"dialect": snapshot.dialect} if snapshot.dialect else {}
        if len(table.primary_key) > 1:
            meta["primaryKey"] = ", ".join(table.primary_key)
        qualified = table.name
        if table.schema not in _DEFAULT_SCHEMAS:
            meta["schema"] = table.schema
            qualified = f"{table.schema}.{table.name}"
        model = ParsedModel(
            name=names[(table.schema, table.name)],
            app_name=app_name,
            file_path=str(snapshot.path),
            line_number=table.line,
            base_classes=[],
            meta=meta,
            orm="drizzle",
            table_name=qualified,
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
                    primary_key=column.name in table.primary_key,
                )
            )
        _apply_keys(model, table, targets)
        out.append(model)
    return out


# ---------------------------------------------------------------------------
# Workspace
# ---------------------------------------------------------------------------


def _is_regular_file_inside(path: Path, root: Path) -> bool:
    try:
        real = path.resolve()
        real.relative_to(root)
        # Reading a named pipe would block the scan.
        return real.is_file()
    except (OSError, RuntimeError, ValueError):
        return False


def _latest_legacy_snapshot(meta: Path, filenames: Collection[str], root: Path) -> Path | None:
    """The snapshot of the last migration in ``meta/_journal.json``.

    Snapshots are named after the migration's prefix (``0042_snapshot.json``,
    or a timestamp). The highest name stands in when the journal is
    unreadable or names a snapshot that is not there.
    """
    snapshots = sorted(n for n in filenames if n.endswith("_snapshot.json"))
    journal_path = meta / "_journal.json"
    # A named pipe or a link out of the workspace is not read.
    if _is_regular_file_inside(journal_path, root):
        try:
            journal = json.loads(journal_path.read_text(encoding="utf-8-sig"))
            entries = [e for e in journal["entries"] if isinstance(e, dict)]
            last = max(entries, key=lambda e: e["idx"] if isinstance(e.get("idx"), int) else -1)
            name = f"{_text(last.get('tag')).split('_', 1)[0]}_snapshot.json"
            if name in filenames:
                return meta / name
        except (OSError, ValueError, LookupError, TypeError):
            pass  # unreadable or malformed journal: the highest snapshot name stands in
    return meta / snapshots[-1] if snapshots else None


def iter_drizzle_snapshots(
    root: Path, exclude_globs: Sequence[str] = (), max_depth: int | None = None
) -> list[Path]:
    """The latest snapshot of every Drizzle ``out`` directory under ``root``,
    a resolved directory.

    Vendored, build and test directories are skipped, and so is a symlink
    that leads outside ``root``. ``max_depth`` limits how many directories
    down the walk goes.
    """
    legacy: dict[Path, Path] = {}
    folders: dict[Path, list[Path]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        if max_depth is not None and len(here.relative_to(root).parts) >= max_depth:
            dirnames[:] = []
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in _SKIP_DIRS)
        names = set(filenames)
        if here.name == "meta" and "_journal.json" in names:
            snapshot = _latest_legacy_snapshot(here, names, root)
            if snapshot is not None:
                legacy[here.parent] = snapshot
        elif "snapshot.json" in names and "migration.sql" in names:
            folders.setdefault(here.parent, []).append(here / "snapshot.json")
    # A 1.x folder wins over the 0.x meta it was upgraded from.
    chosen = {**legacy, **{out: max(paths) for out, paths in folders.items()}}
    result: list[Path] = []
    for _, path in sorted(chosen.items()):
        rel = path.relative_to(root).as_posix()
        if any(fnmatch(rel, pattern) for pattern in exclude_globs):
            continue
        if _is_regular_file_inside(path, root):
            result.append(path)
    return result


def _out_dir(snapshot: Path) -> Path:
    """The ``out`` directory of a snapshot: ``meta/`` or the migration's
    folder sits right below it."""
    return snapshot.parent.parent


def _app_for(out: Path, root: Path) -> tuple[Path, str]:
    """Directory and name of the app that owns an ``out`` directory."""
    directory = out
    while (
        directory != root
        and directory.name in _GENERIC_DIRS
        and directory.parent.name not in _CONTAINER_DIRS
    ):
        directory = directory.parent
    # The name of the checkout directory differs between machines.
    return directory, "drizzle" if directory == root else directory.name


def scan_drizzle_models(
    root: Path | str,
    exclude_globs: Sequence[str] = (),
    taken_names: Collection[str] = (),
) -> tuple[list[tuple[str, ParsedModel]], int]:
    """Return ``([(app_directory, model), ...], file_count)`` for ``root``.

    Every snapshot gets an app name of its own, different from ``taken_names``.
    The default exclude of ``migrations`` directories, which keeps Django
    migrations out of the model scan, is not applied: drizzle-kit writes its
    snapshots there.
    """
    root_path = Path(root).resolve()
    excludes = [g for g in exclude_globs if g not in _MIGRATION_EXCLUDES]
    snapshots: list[_Snapshot] = []
    read = 0
    for path in iter_drizzle_snapshots(root_path, excludes):
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        read += 1
        snapshot = parse_snapshot(path, text)
        if snapshot is not None and snapshot.tables:
            snapshots.append(snapshot)

    apps = [(s, *_app_for(_out_dir(s.path), root_path)) for s in snapshots]
    names = Counter(name for _, _, name in apps)
    reserved = {*taken_names, *names}
    out: list[tuple[str, ParsedModel]] = []
    for snapshot, directory, name in apps:
        if names[name] > 1 or name in taken_names:
            # The name is not this schema's alone; the path tells them apart,
            # and a number does when two paths differ only in punctuation.
            rel = _out_dir(snapshot.path).relative_to(root_path).as_posix()
            base = name = re.sub(r"\W+", "_", rel).strip("_") or "drizzle"
            number = 2
            while name in reserved:
                name = f"{base}_{number}"
                number += 1
            reserved.add(name)
        out.extend((str(directory), model) for model in build_models(snapshot, name))
    return out, read


def has_drizzle_snapshot(root: Path | str, max_depth: int = 4) -> bool:
    """True when a Drizzle snapshot is at most ``max_depth`` directories below
    ``root``, deep enough for ``packages/db/drizzle/meta/``."""
    return bool(iter_drizzle_snapshots(Path(root).resolve(), max_depth=max_depth))
