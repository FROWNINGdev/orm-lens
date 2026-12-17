"""Static migration-risk checks for plain-SQL migrations, whatever wrote them.

Prisma, Drizzle, Supabase, Flyway, golang-migrate (and the tools that share
its ``*.up.sql`` naming), goose and dbmate all keep migrations as SQL files.
One reader covers them: files are read as text, never run, no database is
touched, and every finding is a :class:`~.migrations_parser.MigrationRisk`,
so the text, JSON, SARIF, GitHub and GitLab formats work unchanged.

The rules are the Alembic rules (:mod:`.alembic_risk`) spelled in SQL, with
the same severities: only an operation that fails for certain on a table with
rows is critical, everything else is a warning. Where engines differ the
dialect decides: the migration tool records it (``migration_lock.toml``, the
Drizzle journal or snapshot), a directory below the scanned root names it
(``migrations/mysql``), or the SQL shows it (backquotes and ``ENGINE=`` are
MySQL, ``AUTOINCREMENT`` is SQLite); PostgreSQL is assumed otherwise.

Precision rules, as for Alembic: a table created earlier in the same
migration is empty, the first migration of a history runs on an empty
database, and a ``DELETE`` without ``WHERE`` or a ``TRUNCATE`` of the table
earlier in the same migration may have emptied it (a warning, not a certain critical). Prisma's
SQLite "redefine" (create ``new_t``, copy, drop ``t``, rename ``new_t`` to
``t``) is a rebuild, not a dropped table.
"""

from __future__ import annotations

import bisect
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .migrations_parser import MigrationRisk

_SKIP_DIRS = frozenset(
    {
        "node_modules", "venv", ".venv", "env", ".git", "__pycache__", "site-packages",
        "dist", "build", "vendor", "target", "coverage",
    }
)

POSTGRESQL, MYSQL, SQLITE = "postgresql", "mysql", "sqlite"

# Dialect spellings used by Prisma providers and Drizzle journals.
_DIALECTS = {
    "postgresql": POSTGRESQL, "postgres": POSTGRESQL, "pg": POSTGRESQL,
    "cockroachdb": POSTGRESQL, "sqlserver": POSTGRESQL,
    "mysql": MYSQL, "mariadb": MYSQL, "singlestore": MYSQL, "planetscale": MYSQL,
    "sqlite": SQLITE, "turso": SQLITE, "libsql": SQLITE, "d1": SQLITE,
}
# CockroachDB builds indexes online, like MySQL's InnoDB.
_ONLINE_INDEX_PROVIDERS = frozenset({"cockroachdb"})

_FLYWAY_RE = re.compile(r"^V(\d+(?:[._]\d+)*)__.+\.sql$", re.I)
_GOOSE_UP_RE = re.compile(r"^\s*--\s*\+goose\s+up\b", re.I | re.M)
_GOOSE_DOWN_RE = re.compile(r"^\s*--\s*\+goose\s+down\b", re.I | re.M)
_DBMATE_UP_RE = re.compile(r"^\s*--\s*migrate:up\b", re.I | re.M)
_DBMATE_DOWN_RE = re.compile(r"^\s*--\s*migrate:down\b", re.I | re.M)
_LEADING_NUMBER_RE = re.compile(r"^(\d+)")


# -- discovery ---------------------------------------------------------------


@dataclass
class _Migration:
    name: str
    path: Path
    text: str


@dataclass
class _History:
    tool: str
    dialect: str
    online_index: bool
    migrations: list[_Migration] = field(default_factory=list)
    #: The tool or a directory name gave the dialect; else the SQL did.
    named: bool = False


def _read(path: Path) -> str | None:
    try:
        # A named pipe would block the scan.
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None


def _inside(path: Path, root: Path) -> bool:
    """True when ``path``, links followed, is inside ``root``. ``os.walk``
    lists a linked directory without entering it, so its files are checked
    here before they are read."""
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _dialect_from_path(directory: Path, root: Path) -> str | None:
    """The dialect a directory name gives, if any. Only the scanned tree
    counts, with the root's own name (``--path db/migrations/mysql``): the
    directories a project happens to be checked out under don't."""
    try:
        below = directory.relative_to(root).parts
    except ValueError:
        below = ()
    parts = {p.lower() for p in (root.name, *below)}
    if parts & {"mysql", "mariadb"}:
        return MYSQL
    if parts & {"sqlite", "sqlite3"}:
        return SQLITE
    if parts & {"postgres", "postgresql"}:
        return POSTGRESQL
    return None


_DIALECT_HINTS = {
    MYSQL: re.compile(
        r"`[^`\n]+`|\bENGINE\s*=|\bAUTO_INCREMENT\b|\bUNSIGNED\b|\bMODIFY\s+COLUMN\b"
        r"|\bCHANGE\s+COLUMN\b|\bDEFAULT\s+CHARSET\b",
        re.I,
    ),
    SQLITE: re.compile(r"\bAUTOINCREMENT\b|\bPRAGMA\b|\bWITHOUT\s+ROWID\b", re.I),
    POSTGRESQL: re.compile(
        r"\b(?:BIG|SMALL)?SERIAL\b|::\s*\w|\bJSONB\b|\bTIMESTAMPTZ\b|\bCREATE\s+EXTENSION\b"
        r"|\$\$|\bCONCURRENTLY\b|\bUSING\s+(?:GIN|GIST|BRIN)\b",
        re.I,
    ),
}


def _dialect_from_sql(migrations: list[_Migration]) -> str:
    """The dialect the SQL itself shows, for a history no tool file or
    directory name places: the one with the most of its own constructs,
    PostgreSQL when none shows. Comments and the text of strings don't count."""
    text = "\n".join(s.masked for m in migrations for s in _split(m.text))
    counts = {dialect: len(hint.findall(text)) for dialect, hint in _DIALECT_HINTS.items()}
    best = max(counts.values())
    if best == 0 or counts[POSTGRESQL] == best:
        return POSTGRESQL
    return MYSQL if counts[MYSQL] == best else SQLITE


def _version_key(name: str) -> tuple:
    """Natural order for ``1_x.up.sql`` < ``10_x.up.sql`` and timestamps."""
    m = _LEADING_NUMBER_RE.match(name)
    return (int(m.group(1)) if m else float("inf"), name)


def _prisma_history(
    directory: Path, filenames: list[str], dirnames: list[str], root: Path
) -> _History | None:
    provider = ""
    if "migration_lock.toml" in filenames:
        lock = _read(directory / "migration_lock.toml") or ""
        m = re.search(r'^\s*provider\s*=\s*"([^"]+)"', lock, re.M)
        provider = m.group(1).strip().lower() if m else ""
    migrations = []
    for sub in sorted(dirnames):
        sql = directory / sub / "migration.sql"
        if sql.is_file() and _inside(sql, root):
            text = _read(sql)
            if text is not None:
                migrations.append(_Migration(sub, sql, text))
    if not migrations:
        return None
    if not provider and directory.name != "migrations":
        return None
    named = _DIALECTS.get(provider) or _dialect_from_path(directory, root)
    dialect = named or _dialect_from_sql(migrations)
    return _History("prisma", dialect, provider in _ONLINE_INDEX_PROVIDERS, migrations, named is not None)


def _drizzle_history(meta_dir: Path, root: Path) -> _History | None:
    raw = _read(meta_dir / "_journal.json")
    if raw is None:
        return None
    try:
        journal = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(journal, dict) or not isinstance(journal.get("entries"), list):
        return None
    folder = meta_dir.parent
    entries = [e for e in journal["entries"] if isinstance(e, dict) and isinstance(e.get("tag"), str)]
    entries.sort(key=lambda e: e["idx"] if isinstance(e.get("idx"), int) else 0)
    migrations = []
    for entry in entries:
        sql = folder / f"{entry['tag']}.sql"
        text = _read(sql) if sql.is_file() else None
        if text is not None:
            migrations.append(_Migration(entry["tag"], sql, text))
    if not migrations:
        return None
    raw_dialect = str(journal.get("dialect") or "").lower()
    named = _DIALECTS.get(raw_dialect) or _dialect_from_path(folder, root)
    return _History("drizzle", named or _dialect_from_sql(migrations), False, migrations, named is not None)


def _drizzle_1_folder(folder: Path, root: Path) -> bool:
    """True for a drizzle-kit 1.x migration folder inside ``root``: it holds
    both ``migration.sql`` and ``snapshot.json``."""
    return all(
        (folder / name).is_file() and _inside(folder / name, root) for name in ("migration.sql", "snapshot.json")
    )


def _drizzle_folder_history(directory: Path, dirnames: list[str], root: Path) -> _History | None:
    """drizzle-kit 1.x keeps one folder per migration, ``<out>/<timestamp>_<name>/``
    with ``migration.sql`` beside its ``snapshot.json``. Folder names sort in the
    order the migrations were made, and the newest snapshot names the dialect."""
    migrations = []
    snapshot = None
    for sub in sorted(dirnames):
        sql = directory / sub / "migration.sql"
        if not sql.is_file() or not _inside(sql, root):
            continue
        text = _read(sql)
        if text is None:
            continue
        migrations.append(_Migration(sub, sql, text))
        if (directory / sub / "snapshot.json").is_file() and _inside(directory / sub / "snapshot.json", root):
            snapshot = directory / sub / "snapshot.json"
    if not migrations:
        return None
    raw_dialect = ""
    raw = _read(snapshot) if snapshot is not None else None
    if raw is not None:
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, dict):
            raw_dialect = str(data.get("dialect") or "").lower()
    named = _DIALECTS.get(raw_dialect) or _dialect_from_path(directory, root)
    return _History("drizzle", named or _dialect_from_sql(migrations), False, migrations, named is not None)


def _section(text: str, up: re.Pattern[str], down: re.Pattern[str]) -> str:
    """The up part of a goose or dbmate file; lines before it are blanked so
    line numbers still match the file."""
    start = up.search(text)
    if start is None:
        return text
    end = down.search(text, start.end())
    head = re.sub(r"[^\n]", " ", text[: start.start()])
    body = text[start.start(): end.start() if end else len(text)]
    return head + body


def _flyway_key(name: str) -> tuple:
    m = _FLYWAY_RE.match(name)
    return tuple(int(p) for p in re.split(r"[._]", m.group(1))) if m else ()


def _merge_flyway(histories: list[_History]) -> list[_History]:
    """Flyway scans a location recursively, so ``db/migration/releases/V2__x.sql``
    belongs to the history of ``db/migration/V1__init.sql``. Sibling folders
    (``db/migration/mysql`` and ``db/migration/postgresql``, one per vendor)
    stay apart: a history joins an earlier one only when that one's directory
    holds it. ``os.walk`` goes top-down, so a parent always comes first."""
    roots: list[tuple[Path, _History]] = []
    out: list[_History] = []
    for history in histories:
        if history.tool != "flyway":
            out.append(history)
            continue
        directory = history.migrations[0].path.parent
        # The closest enclosing history joins it, unless a folder name gave it
        # another database; then the next one out is tried.
        ancestors = sorted(
            ((d, h) for d, h in roots if d in directory.parents), key=lambda r: len(r[0].parts), reverse=True
        )
        parent = next(
            (
                h for _, h in ancestors
                if not (history.named and h.named and history.dialect != h.dialect)
            ),
            None,
        )
        if parent is not None:
            parent.migrations.extend(history.migrations)
            if history.named and not parent.named:
                parent.dialect, parent.named = history.dialect, True
        else:
            roots.append((directory, history))
            out.append(history)
    for _, history in roots:
        history.migrations.sort(key=lambda m: _flyway_key(m.path.name))
        if not history.named:
            history.dialect = _dialect_from_sql(history.migrations)
    return out


def _file_histories(directory: Path, filenames: list[str], root: Path) -> list[_History]:
    """Flyway, ``*.up.sql``, Supabase, goose and dbmate files in one directory."""
    histories = _read_file_histories(directory, filenames)
    named = _dialect_from_path(directory, root)
    for history in histories:
        if history.tool != "supabase":
            history.dialect = named or _dialect_from_sql(history.migrations)
            history.named = named is not None
    return histories


def _read_file_histories(directory: Path, filenames: list[str]) -> list[_History]:
    sql_files = sorted(f for f in filenames if f.lower().endswith(".sql"))
    if not sql_files:
        return []
    # Set by _file_histories once the files are read.
    dialect = POSTGRESQL
    parts = [p.lower() for p in directory.parts]
    if len(parts) >= 2 and parts[-1] == "migrations" and parts[-2] == "supabase":
        history = _History("supabase", POSTGRESQL, False)
        for name in sql_files:
            text = _read(directory / name)
            if text is not None:
                history.migrations.append(_Migration(Path(name).stem, directory / name, text))
        return [history] if history.migrations else []

    flyway = [f for f in sql_files if _FLYWAY_RE.match(f)]
    if flyway:
        history = _History("flyway", dialect, False)
        for name in sorted(flyway, key=_flyway_key):
            text = _read(directory / name)
            if text is not None:
                history.migrations.append(_Migration(Path(name).stem, directory / name, text))
        return [history] if history.migrations else []

    ups = [f for f in sql_files if f.lower().endswith(".up.sql")]
    if ups:
        history = _History("golang-migrate", dialect, False)
        for name in sorted(ups, key=_version_key):
            text = _read(directory / name)
            if text is not None:
                history.migrations.append(_Migration(name[: -len(".up.sql")], directory / name, text))
        return [history] if history.migrations else []

    goose = _History("goose", dialect, False)
    dbmate = _History("dbmate", dialect, False)
    for name in sorted(sql_files, key=_version_key):
        text = _read(directory / name)
        if text is None:
            continue
        if _GOOSE_UP_RE.search(text):
            goose.migrations.append(
                _Migration(Path(name).stem, directory / name, _section(text, _GOOSE_UP_RE, _GOOSE_DOWN_RE))
            )
        elif _DBMATE_UP_RE.search(text):
            dbmate.migrations.append(
                _Migration(Path(name).stem, directory / name, _section(text, _DBMATE_UP_RE, _DBMATE_DOWN_RE))
            )
    return [h for h in (goose, dbmate) if h.migrations]


def _iter_histories(root: Path) -> list[_History]:
    root_resolved = root.resolve()
    histories: list[_History] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in _SKIP_DIRS)
        directory = Path(dirpath)
        try:
            directory.resolve().relative_to(root_resolved)
        except (OSError, ValueError):
            dirnames[:] = []
            continue
        if directory.name == "meta" and "_journal.json" in filenames:
            drizzle = _drizzle_history(directory, root)
            if drizzle is not None:
                histories.append(drizzle)
            continue
        # Prisma's lock file names its history outright, snapshot or not.
        if "migration_lock.toml" not in filenames and any(
            _drizzle_1_folder(directory / d, root) for d in dirnames
        ):
            drizzle = _drizzle_folder_history(directory, dirnames, root)
            if drizzle is not None:
                histories.append(drizzle)
                # Its migration folders are read already; drizzle-kit 1.x
                # replaces the 0.x journal, so an old one left beside is skipped.
                dirnames[:] = [
                    d for d in dirnames if d != "meta" and not (directory / d / "migration.sql").is_file()
                ]
                continue
        if "migration_lock.toml" in filenames or (
            directory.name == "migrations"
            and any((directory / d / "migration.sql").is_file() for d in dirnames)
        ):
            prisma = _prisma_history(directory, filenames, dirnames, root)
            if prisma is not None:
                histories.append(prisma)
                # Its migration folders are read already.
                dirnames[:] = [d for d in dirnames if not (directory / d / "migration.sql").is_file()]
                continue
        if (directory / "meta" / "_journal.json").is_file():
            # Drizzle's SQL files are read through the journal, in its order.
            continue
        histories.extend(_file_histories(directory, filenames, root))
    return _merge_flyway(histories)


def _has_goose_or_dbmate_file(directory: Path, sql_files: list[str], limit: int = 20) -> bool:
    """Whether a numbered ``.sql`` file in ``directory`` is a goose or dbmate
    migration. Both tools number their files; at most ``limit`` of them are
    opened, and only the start of each is read."""
    for name in sorted(f for f in sql_files if _LEADING_NUMBER_RE.match(f))[:limit]:
        path = directory / name
        try:
            # Reading a named pipe would block.
            if not path.is_file():
                continue
            with path.open(encoding="utf-8-sig", errors="replace") as handle:
                head = handle.read(65536)
        except OSError:
            continue
        if _GOOSE_UP_RE.search(head) or _DBMATE_UP_RE.search(head):
            return True
    return False


def has_sql_migrations(root: Path, max_depth: int = 4) -> bool:
    """Whether ``root`` looks like it keeps SQL migrations, at most
    ``max_depth`` directories down, so the MCP server can accept a Node, Go
    or Supabase project without walking a home directory. File names decide,
    except for goose and dbmate, whose files are told by their markers."""
    root = Path(root)
    base = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        directory = Path(dirpath)
        depth = len(directory.parts) - base
        dirnames[:] = [] if depth >= max_depth else [
            d for d in dirnames if not d.startswith(".") and d not in _SKIP_DIRS
        ]
        name = directory.name.lower()
        if (
            "migration_lock.toml" in filenames
            or (name == "meta" and "_journal.json" in filenames)
            or ("snapshot.json" in filenames and "migration.sql" in filenames)
        ):
            return True
        sql = [f for f in filenames if f.lower().endswith(".sql")]
        if sql and (
            name in ("migration", "migrations")
            or any(_FLYWAY_RE.match(f) or f.lower().endswith(".up.sql") for f in sql)
            or _has_goose_or_dbmate_file(directory, sql)
        ):
            return True
    return False


# -- SQL text ----------------------------------------------------------------


@dataclass
class _Statement:
    offset: int
    masked: str
    """Comments blanked, string and dollar-quoted contents blanked, so a
    keyword inside a default or a function body never matches."""
    raw: str


_DOLLAR_TAG_RE = re.compile(r"\$([A-Za-z_][A-Za-z_0-9]*)?\$")


def _blank(segment: str) -> str:
    return re.sub(r"[^\n]", " ", segment)


def _split(text: str, base: int = 0, backslash_escapes: bool = False) -> list[_Statement]:
    """Top-level statements, split on ``;`` outside strings and comments.

    A backslash escapes a quote in PostgreSQL's ``E'...'`` strings, and in
    every MySQL string (``backslash_escapes``).
    """
    out: list[_Statement] = []
    masked: list[str] = []
    start = 0
    i, n = 0, len(text)

    def flush(end: int) -> None:
        stmt = "".join(masked)
        if stmt.strip():
            lead = len(stmt) - len(stmt.lstrip())
            out.append(_Statement(base + start + lead, stmt, text[start + lead:end]))

    while i < n:
        c = text[i]
        if c == "-" and text.startswith("--", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            masked.append(_blank(text[i:j]))
            i = j
        elif c == "/" and text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            masked.append(_blank(text[i:j]))
            i = j
        elif c == "'":
            escapes = backslash_escapes or (i > 0 and text[i - 1] in "eE")
            j = i + 1
            while j < n:
                if text[j] == "'":
                    if j + 1 < n and text[j + 1] == "'":
                        j += 2
                        continue
                    break
                if text[j] == "\\" and escapes:
                    j += 2
                    continue
                j += 1
            j = min(j + 1, n)
            masked.append("'" + _blank(text[i + 1:j - 1]) + "'")
            i = j
        elif c in "\"`":
            j = text.find(c, i + 1)
            j = n if j < 0 else j + 1
            masked.append(text[i:j])
            i = j
        elif c == "$":
            m = _DOLLAR_TAG_RE.match(text, i)
            if m is not None and not (i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_")):
                tag = m.group(0)
                close = text.find(tag, m.end())
                if close < 0:
                    masked.append(tag + _blank(text[m.end():]))
                    i = n
                else:
                    masked.append(tag + _blank(text[m.end():close]) + tag)
                    i = close + len(tag)
            else:
                masked.append(c)
                i += 1
        elif c == ";":
            flush(i)
            masked = []
            i += 1
            start = i
        else:
            masked.append(c)
            i += 1
    flush(n)
    return out


_IDENT = r'(?:"(?:[^"]|"")+"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][\w$]*)'
_NAME = rf"{_IDENT}(?:\s*\.\s*{_IDENT})*"


def _ident(part: str) -> str:
    if part[0] in "\"`[":
        return part[1:-1].replace('""', '"')
    return part.lower()


def _unquote(name: str) -> str:
    """Last part of a qualified name; unquoted names fold to lower case."""
    parts = re.findall(_IDENT, name)
    return _ident(parts[-1]) if parts else name


# The schema an unqualified name lands in, so "public"."User" and "User" are
# one table while scratch.users and users are two.
_DEFAULT_SCHEMAS = frozenset({"public", "dbo", "main"})


def _table(name: str) -> str:
    parts = [_ident(p) for p in re.findall(_IDENT, name)]
    if not parts:
        return name
    if len(parts) >= 2 and parts[-2].lower() not in _DEFAULT_SCHEMAS:
        return f"{parts[-2]}.{parts[-1]}"
    return parts[-1]


def _collapse(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip()


def _split_top_level(clause: str) -> list[str]:
    """``ALTER TABLE`` actions: split on commas outside parentheses and
    quoted identifiers (strings are already blanked)."""
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    quote = ""
    for ch in clause:
        if quote:
            if ch == quote:
                quote = ""  # a doubled "" closes and reopens: same result
            cur.append(ch)
            continue
        if ch in "\"`":
            quote = ch
        elif ch == "[":
            quote = "]"
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(depth - 1, 0)
        if ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        parts.append("".join(cur).strip())
    return parts


_AS_QUERY_RE = re.compile(r"\bAS\s*\(?\s*(?:SELECT|WITH|TABLE|VALUES|EXECUTE)\b", re.I)
_NO_DATA_RE = re.compile(r"\bWITH\s+NO\s+DATA\s*$", re.I)
_SELECT_INTO_RE = re.compile(
    rf"^SELECT\b.*?\bINTO\s+(?:(?:TEMP|TEMPORARY|UNLOGGED)\s+)?(?:TABLE\s+)?"
    rf"(?!OUTFILE\b|DUMPFILE\b)({_NAME})\s+FROM\b",
    re.I | re.S,
)
_CREATE_TABLE_RE = re.compile(
    rf"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:GLOBAL|LOCAL)\s+)?(?:TEMP(?:ORARY)?\s+|UNLOGGED\s+)?"
    rf"TABLE\s+(IF\s+NOT\s+EXISTS\s+)?({_NAME})",
    re.I,
)
_INSERT_RE = re.compile(rf"^(?:INSERT|REPLACE)\s+(?:IGNORE\s+)?INTO\s+({_NAME})", re.I)
_COPY_FROM_RE = re.compile(rf"^COPY\s+({_NAME})(?:\s*\([^)]*\))?\s+FROM\b", re.I)
_CREATE_INDEX_RE = re.compile(
    rf"^CREATE\s+(UNIQUE\s+)?(?:CLUSTERED\s+|NONCLUSTERED\s+)?INDEX\s+(CONCURRENTLY\s+)?"
    rf"(?:IF\s+NOT\s+EXISTS\s+)?(?:(?!ON\b)({_NAME})\s+)?ON\s+(?:ONLY\s+)?({_NAME})",
    re.I,
)
_DROP_TABLE_RE = re.compile(rf"^DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?({_NAME}(?:\s*,\s*{_NAME})*)", re.I)
_ALTER_TABLE_RE = re.compile(rf"^ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({_NAME})\s+(.+)$", re.I | re.S)
_RENAME_TABLE_RE = re.compile(rf"^RENAME\s+TABLE\s+({_NAME})\s+TO\s+({_NAME})", re.I)
_DELETE_RE = re.compile(rf"^DELETE\s+FROM\s+(?:ONLY\s+)?({_NAME})", re.I)
_TRUNCATE_RE = re.compile(rf"^TRUNCATE\s+(?:TABLE\s+)?(?:ONLY\s+)?({_NAME}(?:\s*,\s*{_NAME})*)", re.I)
_DO_RE = re.compile(r"^DO\b", re.I)

_CONSTRAINT_WORDS = r"(?:CONSTRAINT|PRIMARY|UNIQUE|FOREIGN|CHECK|INDEX|KEY|EXCLUDE|FULLTEXT|SPATIAL)\b"
# Only shorthand actions are ambiguous. After COLUMN even KEY is an identifier.
_ADD_COLUMN_RE = re.compile(
    rf"^ADD\s+(?:COLUMN\s+|(?!{_CONSTRAINT_WORDS}))(?:IF\s+NOT\s+EXISTS\s+)?({_NAME})\s*(.*)$",
    re.I | re.S,
)
_ADD_CONSTRAINT_RE = re.compile(
    rf"^ADD\s+(?:CONSTRAINT\s+(?:IF\s+NOT\s+EXISTS\s+)?{_NAME}\s+)?"
    r"(UNIQUE|PRIMARY\s+KEY|FOREIGN\s+KEY|CHECK|EXCLUDE|INDEX|KEY)\b(.*)$",
    re.I | re.S,
)
_ALTER_COLUMN_RE = re.compile(rf"^ALTER\s+(?:COLUMN\s+)?({_NAME})\s+(.*)$", re.I | re.S)
_MODIFY_RE = re.compile(rf"^MODIFY\s+(?:COLUMN\s+)?({_NAME})", re.I)
_CHANGE_RE = re.compile(rf"^CHANGE\s+(?:COLUMN\s+)?({_NAME})\s+({_NAME})", re.I)
_RENAME_TO_RE = re.compile(rf"^RENAME\s+TO\s+({_NAME})", re.I)
_RENAME_OTHER_RE = re.compile(r"^RENAME\s+(?:CONSTRAINT|INDEX|KEY)\b", re.I)
_RENAME_COLUMN_RE = re.compile(rf"^RENAME\s+(?:COLUMN\s+)?({_NAME})\s+TO\s+({_NAME})", re.I)
_DROP_COLUMN_RE = re.compile(
    rf"^DROP\s+(?:COLUMN\s+|(?!(?:CONSTRAINT|INDEX|KEY|PRIMARY|FOREIGN|CHECK|DEFAULT)\b))"
    rf"(?:IF\s+EXISTS\s+)?({_NAME})",
    re.I,
)

_NOT_NULL_RE = re.compile(r"\bNOT\s+NULL\b|\bPRIMARY\s+KEY\b", re.I)
# DEFAULT NULL fills nothing: a NOT NULL column with it still fails.
_DEFAULT_RE = re.compile(r"\bDEFAULT\s+(?!NULL\b)", re.I)
_FILLED_BY_DB_RE = re.compile(
    r"\bGENERATED\b|\bAS\s*\(|\bIDENTITY\b|\bAUTO_INCREMENT\b|\bAUTOINCREMENT\b", re.I
)
_SERIAL_RE = re.compile(r"^(?:SMALL|BIG)?SERIAL\d?\b", re.I)


# -- analysis ----------------------------------------------------------------


@dataclass
class _Op:
    kind: str
    line: int
    table: str | None
    column: str | None = None
    new_name: str | None = None
    detail: str = ""


def _ops(text: str, backslash_escapes: bool = False) -> list[_Op]:
    """Every schema operation in one migration, in file order."""
    ops: list[_Op] = []
    # Found once, so a seed file of many statements is not rescanned for each.
    newlines = [m.start() for m in re.finditer("\n", text)]
    for stmt in _split(text, 0, backslash_escapes):
        _collect(newlines, stmt, ops, backslash_escapes)
    return ops


def _collect(newlines: list[int], stmt: _Statement, ops: list[_Op], backslash_escapes: bool) -> None:
    sql = _collapse(stmt.masked)
    line = bisect.bisect_left(newlines, stmt.offset) + 1
    if _DO_RE.match(sql):
        # Drizzle wraps foreign keys in DO $$ BEGIN ... EXCEPTION ... END $$.
        m = _DOLLAR_TAG_RE.search(stmt.raw)
        if m is None:
            return
        body_start = m.end()
        body_end = stmt.raw.find(m.group(0), body_start)
        if body_end < 0:
            return
        body = stmt.raw[body_start:body_end]
        inner = re.sub(r"^\s*BEGIN\b", lambda b: " " * len(b.group(0)), body, flags=re.I)
        cut = re.search(r"\bEXCEPTION\b|\bEND\s*;?\s*$", inner, re.I)
        if cut is not None:
            inner = inner[: cut.start()]
        for sub in _split(inner, stmt.offset + body_start, backslash_escapes):
            _collect(newlines, sub, ops, backslash_escapes)
        return
    m = _CREATE_TABLE_RE.match(sql)
    if m:
        table = _table(m.group(2))
        ops.append(_Op("create_table", line, table, detail="if_not_exists" if m.group(1) else ""))
        # CREATE TABLE ... AS SELECT copies rows into the new table, unless
        # WITH NO DATA asks for the structure only.
        if _AS_QUERY_RE.search(sql, m.end()) and not _NO_DATA_RE.search(sql):
            ops.append(_Op("fill", line, table))
        return
    m = _SELECT_INTO_RE.match(sql)
    if m:
        table = _table(m.group(1))
        ops.append(_Op("create_table", line, table))
        ops.append(_Op("fill", line, table))
        return
    m = _CREATE_INDEX_RE.match(sql)
    if m:
        ops.append(
            _Op(
                "create_index", line, _table(m.group(4)),
                new_name=_unquote(m.group(3)) if m.group(3) else None,
                detail=("unique " if m.group(1) else "") + ("concurrently" if m.group(2) else ""),
            )
        )
        return
    m = _DROP_TABLE_RE.match(sql)
    if m:
        for name in re.findall(_NAME, m.group(1)):
            ops.append(_Op("drop_table", line, _table(name)))
        return
    m = _RENAME_TABLE_RE.match(sql)
    if m:
        ops.append(_Op("rename_table", line, _table(m.group(1)), new_name=_table(m.group(2))))
        return
    m = _DELETE_RE.match(sql)
    if m:
        # Only a DELETE without WHERE empties the table. One with a WHERE may
        # leave rows behind, so the table keeps what it had.
        if not re.search(r"\bWHERE\b", sql[m.end():], re.I):
            ops.append(_Op("empty", line, _table(m.group(1))))
        return
    m = _INSERT_RE.match(sql) or _COPY_FROM_RE.match(sql)
    if m:
        ops.append(_Op("fill", line, _table(m.group(1))))
        return
    m = _TRUNCATE_RE.match(sql)
    if m:
        for name in re.findall(_NAME, m.group(1)):
            ops.append(_Op("empty", line, _table(name)))
        return
    m = _ALTER_TABLE_RE.match(sql)
    if m:
        table = _table(m.group(1))
        for action in _split_top_level(m.group(2)):
            _alter_action(table, action, line, ops)


def _alter_action(table: str, action: str, line: int, ops: list[_Op]) -> None:
    m = _ADD_CONSTRAINT_RE.match(action)
    if m:
        kind = re.sub(r"\s+", " ", m.group(1).upper())
        rest = m.group(2)
        if kind in ("INDEX", "KEY"):
            ops.append(_Op("create_index", line, table))
        elif kind in ("UNIQUE", "PRIMARY KEY", "EXCLUDE"):
            if not re.search(r"\bUSING\s+INDEX\b", rest, re.I):
                ops.append(_Op("add_unique", line, table, detail=kind.lower()))
        elif not re.search(r"\bNOT\s+VALID\b", rest, re.I):
            ops.append(_Op("add_foreign_key" if kind == "FOREIGN KEY" else "add_check", line, table))
        return
    m = _ADD_COLUMN_RE.match(action)
    if m:
        column, definition = _unquote(m.group(1)), m.group(2)
        if (
            _NOT_NULL_RE.search(definition)
            and not _DEFAULT_RE.search(definition)
            and not _FILLED_BY_DB_RE.search(definition)
            and not _SERIAL_RE.match(definition.strip())
        ):
            ops.append(_Op("add_not_null", line, table, column))
        return
    m = _ALTER_COLUMN_RE.match(action)
    if m:
        column, rest = _unquote(m.group(1)), m.group(2)
        if re.match(r"SET\s+NOT\s+NULL\b", rest, re.I):
            ops.append(_Op("set_not_null", line, table, column))
        elif re.match(r"(?:SET\s+DATA\s+)?TYPE\b", rest, re.I):
            ops.append(_Op("alter_type", line, table, column))
        return
    m = _CHANGE_RE.match(action)
    if m:
        old, new = _unquote(m.group(1)), _unquote(m.group(2))
        if old != new:
            ops.append(_Op("rename_column", line, table, old, new_name=new))
        ops.append(_Op("alter_type", line, table, new))
        return
    m = _MODIFY_RE.match(action)
    if m:
        ops.append(_Op("alter_type", line, table, _unquote(m.group(1))))
        return
    if _RENAME_OTHER_RE.match(action):
        return
    m = _RENAME_TO_RE.match(action)
    if m:
        # RENAME TO keeps the schema: a bare new name stays next to the old one.
        new = _unquote(m.group(1))
        schema = table.rsplit(".", 1)[0] if "." in table else ""
        ops.append(_Op("rename_table", line, table, new_name=f"{schema}.{new}" if schema else new))
        return
    m = _RENAME_COLUMN_RE.match(action)
    if m:
        ops.append(_Op("rename_column", line, table, _unquote(m.group(1)), new_name=_unquote(m.group(2))))
        return
    m = _DROP_COLUMN_RE.match(action)
    if m:
        ops.append(_Op("drop_column", line, table, _unquote(m.group(1))))


def _risk(
    history: _History, migration: _Migration, op: _Op, operation: str, rule: str,
    description: str, mitigation: str, severity: str = "warning", confidence: str = "medium",
    field_name: str | None = None, old_name: str | None = None,
) -> MigrationRisk:
    return MigrationRisk(
        file_path=str(migration.path),
        line_number=op.line,
        app=history.tool,
        migration=migration.name,
        operation=operation,
        model=op.table,
        field=field_name if field_name is not None else op.column,
        rule=rule,
        description=description,
        mitigation=mitigation,
        confidence=confidence,  # type: ignore[arg-type]
        severity=severity,  # type: ignore[arg-type]
        old_name=old_name,
    )


def _analyze_migration(
    history: _History, migration: _Migration, is_base: bool, known: set[str] | None = None,
) -> list[MigrationRisk]:
    """Findings for one migration. ``known`` holds the tables earlier
    migrations of the history created, and is brought up to date."""
    known = set() if known is None else known
    ops = _ops(migration.text, history.dialect == MYSQL)
    dialect = history.dialect
    created: set[str] = set()  # new in this migration, so nobody uses it yet
    filled: set[str] = set()  # new, but rows were inserted
    emptied: set[str] = set()
    # Old copies of tables being rebuilt: t renamed to t_old, a new t created.
    set_aside: dict[str, str] = {}
    findings: list[MigrationRisk] = []

    for index, op in enumerate(ops):
        t = op.table
        if op.kind == "create_table":
            # CREATE TABLE IF NOT EXISTS of a table an earlier migration
            # created does nothing; Drizzle writes every new table that way.
            if t and not (op.detail == "if_not_exists" and t in known):
                created.add(t)
                filled.discard(t)
            if t:
                known.add(t)
            continue
        if op.kind == "empty":
            if t:
                emptied.add(t)
                filled.discard(t)
            continue
        if op.kind == "fill":
            if t:
                filled.add(t)
                emptied.discard(t)
            continue
        if op.kind == "drop_table" and t:
            known.discard(t)
        if op.kind == "rename_table" and t and op.new_name:
            known.discard(t)
            known.add(op.new_name)
        if is_base:
            continue
        if t and t in created:
            if op.kind == "rename_table" and op.new_name:
                # The new table moves to its new name (Prisma's redefine:
                # new_t, filled from t, takes t's name).
                created.discard(t)
                created.add(op.new_name)
                if t in filled:
                    filled.discard(t)
                    filled.add(op.new_name)
                continue
            if not (op.kind == "add_not_null" and t in filled):
                continue
        if op.kind == "add_not_null":
            if dialect != POSTGRESQL:
                # MySQL fills existing rows with the type's implicit default;
                # SQLite refuses the statement on any table, so it never ships.
                continue
            description = (
                f"Adds NOT NULL column '{op.column}' to '{t}' without a default; "
                f"existing rows get NULL and the ALTER fails."
            )
            severity, confidence = "critical", "high"
            if t in created:
                description += " The table is new, but rows are inserted into it earlier in this migration."
            elif t in emptied:
                description += " The table is emptied earlier in this migration; if it stays empty, this is safe."
                severity, confidence = "warning", "medium"
            findings.append(_risk(
                history, migration, op, "ADD COLUMN", "sql_add_column_not_null_no_default", description,
                "Add the column nullable, backfill it, then set NOT NULL in a later migration. "
                "Or give it a DEFAULT.",
                severity, confidence,
            ))
        elif op.kind == "create_index":
            if dialect != POSTGRESQL or history.online_index or "concurrently" in op.detail:
                continue
            kind = "unique index" if "unique" in op.detail else "index"
            if op.new_name:
                what = f"{kind} '{op.new_name}'"
            else:
                what = f"an {kind}" if kind == "index" else f"a {kind}"
            findings.append(_risk(
                history, migration, op, "CREATE INDEX", "sql_create_index_locks_table",
                f"Builds {what} on '{t}' without CONCURRENTLY; PostgreSQL blocks writes to the "
                f"table for the whole build.",
                "Use CREATE INDEX CONCURRENTLY, in a migration of its own: it cannot run inside a "
                "transaction.",
            ))
        elif op.kind == "set_not_null":
            if dialect != POSTGRESQL:
                continue
            findings.append(_risk(
                history, migration, op, "ALTER COLUMN", "sql_set_not_null_scans_table",
                f"Sets '{t}.{op.column}' NOT NULL: PostgreSQL scans the whole table under an "
                f"exclusive lock, and the ALTER fails if any row is still NULL.",
                "Backfill first. On large tables add CHECK (col IS NOT NULL) NOT VALID, VALIDATE it, "
                "then set NOT NULL.",
            ))
        elif op.kind == "alter_type":
            if dialect == SQLITE:
                continue
            findings.append(_risk(
                history, migration, op, "ALTER COLUMN", "sql_alter_column_type_rewrites",
                f"Changes the type of '{t}.{op.column}'; most type changes rewrite the table under "
                f"an exclusive lock.",
                "Add a column of the new type and keep it in step with a trigger on the old "
                "one; backfill with batched UPDATE ... SET new = old (with the cast the "
                "migration uses), which reads and writes each row under its lock so no newer "
                "write is overwritten; move reads and writes to the new column, then drop the "
                "old one once no instance of the previous release is left.",
            ))
        elif op.kind == "rename_column":
            findings.append(_risk(
                history, migration, op, "RENAME COLUMN", "sql_rename_column_breaks_running_code",
                f"Renames '{t}.{op.column}' to '{op.new_name}'; code still running from the previous "
                f"release keeps using the old name until it is replaced.",
                "Add the new column and keep it in step with a trigger on the old one; "
                "backfill with batched UPDATE ... SET new = old, which reads and writes each "
                "row under its lock; move reads and writes to the new column, then drop the "
                "old one once no instance of the previous release is left.",
                field_name=op.new_name, old_name=op.column,
            ))
        elif op.kind == "drop_column":
            findings.append(_risk(
                history, migration, op, "DROP COLUMN", "sql_drop_column_breaks_running_code",
                f"Drops '{t}.{op.column}'; the previous release still selects it until every instance "
                f"is replaced.",
                "Remove the column from the code and deploy first; drop it in a later release.",
            ))
        elif op.kind == "drop_table":
            later = ops[index + 1:]
            if any(
                (o.kind == "rename_table" and o.new_name == t) or (o.kind == "create_table" and o.table == t)
                for o in later
            ):
                continue  # rebuilt under the same name
            if t in set_aside:
                continue  # the old copy of a table recreated in this migration
            findings.append(_risk(
                history, migration, op, "DROP TABLE", "sql_drop_table_breaks_running_code",
                f"Drops table '{t}'; the previous release still queries it, so every remaining "
                f"instance fails until it is replaced.",
                "Remove the table from the code and deploy first; drop it in a later release.",
            ))
        elif op.kind == "rename_table":
            if op.new_name:
                # A table that already had rows now answers to this name.
                created.discard(op.new_name)
                filled.discard(op.new_name)
                emptied.discard(op.new_name)
            if t and any(o.kind == "create_table" and o.table == t for o in ops[index + 1:]):
                # Set aside to be rebuilt: a new table takes the old name.
                if op.new_name:
                    set_aside[op.new_name] = t
                continue
            findings.append(_risk(
                history, migration, op, "RENAME TABLE", "sql_rename_table_breaks_running_code",
                f"Renames '{t}' to '{op.new_name}'; code still running from the previous release "
                f"keeps querying '{t}'.",
                "Create the new table and mirror every insert, update and delete on the old "
                "one into it with a trigger, in the same transaction; backfill in batches that "
                "lock the rows they copy (SELECT ... FOR SHARE) and skip rows already there, "
                "so an update or delete waits for the batch and is then mirrored; move reads "
                "and writes to the new table and point foreign keys that reference the old one "
                "at it, then drop the old one once no instance of the previous release is left.",
                old_name=t,
            ))
        elif op.kind == "add_unique":
            if dialect == SQLITE:
                continue
            findings.append(_risk(
                history, migration, op, "ADD CONSTRAINT", "sql_add_unique_constraint_locks_and_may_fail",
                f"Adds a {op.detail} constraint on '{t}': the index is built while writes are blocked, "
                f"and existing duplicates make it fail.",
                (
                    "USING INDEX does not work for an exclusion constraint: its index is built under "
                    "the lock, so add it while the table is small or writes can wait."
                    if op.detail == "exclude"
                    else "Set NOT NULL on the key columns first if it is a primary key, then CREATE "
                    "UNIQUE INDEX CONCURRENTLY and ADD CONSTRAINT ... USING INDEX."
                ),
            ))
        elif op.kind == "add_foreign_key":
            if dialect == SQLITE:
                continue
            findings.append(_risk(
                history, migration, op, "ADD CONSTRAINT", "sql_add_foreign_key_validates_rows",
                f"Adds a foreign key on '{t}': every existing row is checked while both tables are "
                f"locked against writes.",
                "Add it NOT VALID, then VALIDATE CONSTRAINT in a separate migration.",
            ))
        elif op.kind == "add_check":
            if dialect == SQLITE:
                continue
            findings.append(_risk(
                history, migration, op, "ADD CONSTRAINT", "sql_add_check_constraint_validates_rows",
                f"Adds a check constraint on '{t}': every existing row is checked under an exclusive lock.",
                "Add it NOT VALID, then VALIDATE CONSTRAINT in a separate migration.",
            ))
    return findings


def analyze_sql_migration_risks(project_root: str) -> list[MigrationRisk]:
    """Walk every SQL migration history under ``project_root``."""
    findings: list[MigrationRisk] = []
    for history in _iter_histories(Path(project_root)):
        known: set[str] = set()
        for position, migration in enumerate(history.migrations):
            findings.extend(_analyze_migration(history, migration, position == 0, known))
    return findings
