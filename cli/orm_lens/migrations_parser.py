"""Static Django migration DAG parser — pure AST, no Django boot, no DB.

Standout MCP capability: agents debugging migration conflicts can inspect the
per-app dependency graph without importing user code or running
``manage.py showmigrations``. Every field is extracted from the AST of
``<app>/migrations/*.py``.

Returned shape (see :func:`describe_migration_dependency`):
``{app_label, migrations[{name, dependencies, operations}], roots, leaves,
cross_app_deps, [error]}``.

Semantics:
* ``roots``  — migrations with no dependency on the *same* app
* ``leaves`` — migrations no other migration in this app depends on (DAG tips)
* ``cross_app_deps`` — dedup'd list of ``[app_label, migration_name]`` pairs
  pointing at OTHER apps (flags risky cross-app coupling)

If the app has no ``migrations/`` folder anywhere in the workspace, a
structured ``error`` key is returned rather than raising — matches the tool
conventions used by ``describe_model`` / ``cascade_preview``.
"""

from __future__ import annotations

import ast
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .sqlalchemy_parser import parse_source

# Django's loader imports every module in the package whose name does not start
# with "_" or "~", so a numeric prefix is not a reliable filter: hand-inserted
# files such as ``0162b_auto_...py`` and legacy ``008_...py`` are real
# migrations even though they do not start with four digits.
MIGRATION_FILENAME_RE = re.compile(r"^[^_~].*\.py$")
# The digits Django's autogenerator would have produced, even when a human
# edited the rest of the name (``0162b_auto`` -> 162) or trimmed it (``008_x``).
_MIGRATION_PREFIX_RE = re.compile(r"^(\d+)")

# Skip patterns for filesystem walk (mirrors parser.py conventions).
_SKIP_DIRS = frozenset(
    {".git", "node_modules", "venv", ".venv", "env", "__pycache__", ".tox"}
)

# Operation types we recognize during risk analysis.
_KNOWN_OP_TYPES = frozenset(
    {
        "AddField",
        "RemoveField",
        "AlterField",
        "RenameField",
        "RenameModel",
        "DeleteModel",
        "CreateModel",
        "AddIndex",
        "AddIndexConcurrently",
        "RemoveIndex",
        "RunSQL",
        "RunPython",
        "AlterUniqueTogether",
        "AlterIndexTogether",
    }
)


def _find_migrations_dirs(root: str, app_label: str) -> list[Path]:
    """Walk ``root`` and return every migrations folder whose app is ``app_label``.

    An app's label is its literal ``AppConfig.label`` when the sibling
    ``apps.py`` sets one, the label its own migrations use in their
    dependency tuples when those settle it, and the folder name otherwise.
    Matching on the label rather than the folder name means an app living
    in a folder called ``tests`` with ``label = "mixins_tests"`` is found
    under ``mixins_tests`` — and not under ``tests``, where it used to be
    merged with every other folder of that name. One exception: when no
    app in the workspace actually carries the queried label, the folder
    name still addresses the app that lives there, so ``migration-deps
    threads`` finds the app whose configured label is ``forum_threads``
    (#327). A workspace may still contain the same app in multiple
    locations (mono-repos, vendored copies); those union, as before.
    """
    apps = _find_all_migration_apps(root)
    configured_by_dir = {
        mig_dir: _configured_app_label(mig_dir.parent) for _, mig_dir in apps
    }
    claimed = {
        configured_by_dir[mig_dir] or directory_label
        for directory_label, mig_dir in apps
    }
    matches: list[Path] = []
    for directory_label, mig_dir in apps:
        configured = configured_by_dir[mig_dir]
        if configured is not None:
            if configured == app_label or (
                directory_label == app_label and app_label not in claimed
            ):
                matches.append(mig_dir)
            continue
        if directory_label == app_label:
            matches.append(mig_dir)
            continue
        deps_by_name: dict[str, list[list[str]]] = {}
        for py in _iter_migration_files(mig_dir):
            tree = _read_migration_tree(py)
            if tree is None:
                continue
            cls = _find_migration_class(tree)
            if cls is not None:
                deps_by_name[py.stem] = _migration_dependencies(cls)
        if deps_by_name and _resolve_app_label(deps_by_name, directory_label) == app_label:
            matches.append(mig_dir)
    return matches


def _iter_migration_files(migrations_dir: Path) -> list[Path]:
    files: list[Path] = []
    try:
        for entry in migrations_dir.iterdir():
            if entry.is_file() and MIGRATION_FILENAME_RE.match(entry.name):
                files.append(entry)
    except OSError:
        return []
    files.sort(key=lambda p: p.name)
    return files


def _literal_or_none(node: ast.AST) -> Any:
    """Best-effort literal_eval; returns ``None`` if the node isn't a literal."""
    try:
        return ast.literal_eval(node)
    except (ValueError, SyntaxError):
        return None


def _extract_operation_names(operations_node: ast.AST) -> list[str]:
    """From ``operations = [...]`` return the class name of each element.

    Handles the two common Django conventions:
    * ``migrations.AddField(...)`` — ``Attribute`` on a ``Call``
    * ``AddField(...)`` (bare import) — ``Name`` on a ``Call``

    Anything more exotic (variable reference, unpacked list, computed) is
    silently dropped — this is a static best-effort extractor.
    """
    names: list[str] = []
    if not isinstance(operations_node, (ast.List, ast.Tuple)):
        return names
    for elt in operations_node.elts:
        if not isinstance(elt, ast.Call):
            continue
        func = elt.func
        if isinstance(func, ast.Attribute):
            names.append(func.attr)
        elif isinstance(func, ast.Name):
            names.append(func.id)
    return names


def _extract_dependency_pairs(deps_node: ast.AST) -> list[list[str]]:
    """Extract ``[(app, name), ...]`` from a ``dependencies = [...]`` node.

    Returns a list of ``[app, name]`` pairs (list not tuple, so it serialises
    cleanly to JSON via the MCP boundary).
    """
    pairs: list[list[str]] = []
    if not isinstance(deps_node, (ast.List, ast.Tuple)):
        return pairs
    for elt in deps_node.elts:
        value = _literal_or_none(elt)
        if (
            isinstance(value, (tuple, list))
            and len(value) == 2
            and all(isinstance(v, str) for v in value)
        ):
            pairs.append([value[0], value[1]])
    return pairs


def _find_migration_class(tree: ast.Module) -> ast.ClassDef | None:
    """The first ``class Migration`` in a parsed module, if there is one.

    Django's loader imports every module in the package; helper modules that
    only hold constants or mixins sit next to real migrations. They match the
    filename filter but carry no ``Migration`` class, so they are not
    migrations and must not join the graph.
    """
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "Migration":
            return node
    return None


def _migration_dependencies(cls: ast.ClassDef | None) -> list[list[str]]:
    """``dependencies = [(app, name), ...]`` out of a ``Migration`` class body.

    Python keeps the *last* assignment to a class attribute, so a file that
    rebinds ``dependencies`` is ordered by the value Django actually reads.
    Returning on the first assignment ordered such a migration as if it
    depended on nothing.
    """
    if cls is None:
        return []
    pairs: list[list[str]] = []
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign):
            targets = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            if "dependencies" in targets:
                pairs = _extract_dependency_pairs(stmt.value)
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "dependencies"
            and stmt.value is not None
        ):
            pairs = _extract_dependency_pairs(stmt.value)
    return pairs


def _is_swappable_dependency(node: ast.AST) -> bool:
    """True when a dependency element is swappable_dependency(...) or migrations.swappable_dependency(...).

    Django uses swappable dependencies to reference swappable models like
    AUTH_USER_MODEL across apps. Because it targets an external model rather
    than a same-app migration, it does not affect same-app leaf detection,
    but it is a recognized static construct and should not mark the migration's
    dependencies as unknown.
    """
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return (isinstance(func, ast.Attribute) and func.attr == "swappable_dependency") or (
        isinstance(func, ast.Name) and func.id == "swappable_dependency"
    )


def _dependencies_unknown(cls: ast.ClassDef | None) -> bool:
    """True when ``dependencies`` is assigned something other than a literal list of pairs.

    Some migrations compute it (e.g. ``dependencies = get_dependencies()`` or
    ``dependencies = [("shop", get_parent())]``) to depend on an optional app
    or dynamic branch. The static reader sees ``[]`` or drops the computed
    pairs, which is indistinguishable from "no dependencies" and makes the real
    parent look like a second leaf.

    ``swappable_dependency(...)`` / ``migrations.swappable_dependency(...)`` is
    treated as a known dependency element rather than an unknown computed one;
    it references an external model across apps and does not form same-app leaf
    edges.
    """
    if cls is None:
        return False
    last_value: ast.AST | None = None
    has_assignment = False
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign):
            targets = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            if "dependencies" in targets:
                last_value = stmt.value
                has_assignment = True
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "dependencies"
            and stmt.value is not None
        ):
            last_value = stmt.value
            has_assignment = True

    if not has_assignment or last_value is None:
        return False

    if not isinstance(last_value, (ast.List, ast.Tuple)):
        return True

    for elt in last_value.elts:
        if _is_swappable_dependency(elt):
            continue
        val = _literal_or_none(elt)
        if not (
            isinstance(val, (tuple, list))
            and len(val) == 2
            and all(isinstance(v, str) for v in val)
        ):
            return True

    return False


def _parse_migration_file(path: Path) -> dict[str, Any] | None:
    """Parse one migration file. Returns dict or ``None`` on unreadable/invalid.

    A file with no ``class Migration`` is a helper module, not a migration:
    returning ``None`` keeps it out of roots, leaves and the replay count.
    """
    tree = _read_migration_tree(path)
    if tree is None:
        return None
    return _describe_migration(path, tree)


def _read_migration_tree(path: Path) -> ast.Module | None:
    """The AST of one migration module, or ``None`` if it cannot be read."""
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        return parse_source(source, filename=str(path))
    except (OSError, SyntaxError):
        return None


def _describe_migration(path: Path, tree: ast.Module) -> dict[str, Any] | None:
    """Summarise an already-parsed module; ``None`` when it is not a migration.

    Django imports every module in the package; helper modules that only hold
    constants or mixins match the filename filter but carry no ``Migration``
    class, so they are not nodes of the migration graph.
    """
    name = path.stem  # e.g. "0042_add_user_email"
    cls = _find_migration_class(tree)
    if cls is None:
        return None
    dependencies: list[list[str]] = _migration_dependencies(cls)
    operations: list[str] = []
    replaces: list[list[str]] = []

    for stmt in cls.body:
        if not isinstance(stmt, ast.Assign):
            continue
        targets = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
        if "operations" in targets:
            operations = _extract_operation_names(stmt.value)
        elif "replaces" in targets:
            replaces = _extract_dependency_pairs(stmt.value)

    out: dict[str, Any] = {
        "name": name,
        "dependencies": dependencies,
        "operations": operations,
    }
    if replaces:
        out["replaces"] = replaces
    if _dependencies_unknown(cls):
        out["dependencies_unknown"] = True
    return out


def _collapse_squashed(
    migrations: list[dict[str, Any]], app_label: str | None
) -> list[dict[str, Any]]:
    """Model Django's loader: a squashed migration stands in for its replaces.

    When both a squashed migration and the migrations it ``replaces`` are on
    disk, Django drops the replaced nodes from the graph and points every
    dependency on them at the squash. Counting leaves without doing the same
    calls the last replaced migration a second leaf and reports a conflict
    that Django never raises.
    """
    replaced_by: dict[str, str] = {}
    for m in migrations:
        for dep in m.get("replaces", []):
            if dep[0] == app_label:
                replaced_by[dep[1]] = m["name"]
    if not replaced_by:
        return migrations

    def resolve(name: str) -> str:
        seen: set = set()
        while name in replaced_by and name not in seen:
            seen.add(name)
            name = replaced_by[name]
        return name

    out: list[dict[str, Any]] = []
    for m in migrations:
        if m["name"] in replaced_by:
            continue
        deps: list[list[str]] = []
        for dep in m["dependencies"]:
            if dep[0] == app_label and dep[1] in replaced_by:
                target = resolve(dep[1])
                if target == m["name"]:
                    continue  # the squash depending on what it replaces
                dep = [dep[0], target]
            if dep not in deps:
                deps.append(dep)
        out.append({**m, "dependencies": deps})
    return out


def _compute_roots_leaves_cross(
    migrations: list[dict[str, Any]], app_label: str
) -> tuple[list[str], list[str], list[list[str]]]:
    names = {m["name"] for m in migrations}
    roots: list[str] = []
    depended_on_within_app: set = set()
    cross_seen: set = set()
    cross_app_deps: list[list[str]] = []

    for m in migrations:
        in_app_deps = [
            dep for dep in m["dependencies"] if dep[0] == app_label
        ]
        if not in_app_deps:
            roots.append(m["name"])
        for dep in in_app_deps:
            if dep[1] in names:
                depended_on_within_app.add(dep[1])
        for dep in m["dependencies"]:
            if dep[0] != app_label:
                key = (dep[0], dep[1])
                if key not in cross_seen:
                    cross_seen.add(key)
                    cross_app_deps.append([dep[0], dep[1]])

    leaves = [m["name"] for m in migrations if m["name"] not in depended_on_within_app]
    return roots, leaves, cross_app_deps


def describe_migration_dependency(app_label: str, root: str) -> dict[str, Any]:
    """Return the migration DAG for a Django app, extracted via pure AST parse.

    :param app_label: the Django app label (``AppConfig.label``; the folder
        name that contains ``migrations/`` when no label is configured)
    :param root: workspace root to scan
    :returns: dict per module docstring. On missing folder, includes ``error``.
    """
    dirs = _find_migrations_dirs(root, app_label)
    if not dirs:
        return {
            "app_label": app_label,
            "migrations": [],
            "error": "no migrations folder found",
        }

    seen_names: set = set()
    migrations: list[dict[str, Any]] = []
    for migrations_dir in dirs:
        for py in _iter_migration_files(migrations_dir):
            parsed = _parse_migration_file(py)
            if parsed is None:
                continue
            if parsed["name"] in seen_names:
                continue
            seen_names.add(parsed["name"])
            migrations.append(parsed)

    migrations.sort(key=lambda m: m["name"])
    # Dependency tuples carry the app label, which AppConfig.label can set
    # apart from the folder name. apps.py comes first: the tuples alone stay
    # silent when another app has a migration of the same name.
    label = (
        _configured_app_label(dirs[0].parent)
        or _resolve_app_label({m["name"]: m["dependencies"] for m in migrations}, app_label)
        or app_label
    )
    roots, leaves, cross_app_deps = _compute_roots_leaves_cross(
        _collapse_squashed(migrations, label), label
    )

    return {
        "app_label": app_label,
        "migrations": migrations,
        "roots": roots,
        "leaves": leaves,
        "cross_app_deps": cross_app_deps,
    }


# ---------------------------------------------------------------------------
# Migration risk analysis
# ---------------------------------------------------------------------------

Severity = str  # "critical" | "warning" | "info"
Confidence = str  # "high" | "medium" | "low"


@dataclass
class MigrationRisk:
    """A single flagged risk in a migration file.

    Attributes are camelCase-friendly on serialization to match the shape
    used by other analyzers in this package.
    """

    file_path: str
    line_number: int
    app: str
    migration: str
    operation: str
    model: str | None
    field: str | None
    rule: str
    description: str
    mitigation: str
    confidence: Confidence
    severity: Severity
    old_name: str | None = None
    """For RenameField / RenameModel: the name before the rename, which is
    what code that has not been updated still uses."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "filePath": self.file_path,
            "lineNumber": self.line_number,
            "app": self.app,
            "migration": self.migration,
            "operation": self.operation,
            "model": self.model,
            "field": self.field,
            "rule": self.rule,
            "description": self.description,
            "mitigation": self.mitigation,
            "confidence": self.confidence,
            "severity": self.severity,
        }


# Django binds these operation arguments in the order below. ``makemigrations``
# spells them out as keywords, but hand-written migrations often pass them
# positionally, and both forms must land in the same slots (#303).
OPERATION_ARGS: dict[str, tuple[str, ...]] = {
    "CreateModel": ("name", "fields", "options", "bases", "managers"),
    "DeleteModel": ("name",),
    "RenameModel": ("old_name", "new_name"),
    "AlterModelTable": ("name", "table"),
    "AlterModelTableComment": ("name", "table_comment"),
    "AlterUniqueTogether": ("name", "unique_together"),
    "AlterIndexTogether": ("name", "index_together"),
    "AlterModelOptions": ("name", "options"),
    "AlterModelManagers": ("name", "managers"),
    "AlterOrderWithRespectTo": ("name", "order_with_respect_to"),
    "AddField": ("model_name", "name", "field", "preserve_default"),
    "RemoveField": ("model_name", "name"),
    "AlterField": ("model_name", "name", "field", "preserve_default"),
    "RenameField": ("model_name", "old_name", "new_name"),
    "AddIndex": ("model_name", "index"),
    "RemoveIndex": ("model_name", "name"),
    "RenameIndex": ("model_name", "new_name", "old_name", "old_fields"),
    "AddConstraint": ("model_name", "constraint"),
    "RemoveConstraint": ("model_name", "name"),
    "RunSQL": ("sql", "reverse_sql", "state_operations", "hints", "elidable"),
    "RunPython": ("code", "reverse_code", "atomic", "hints", "elidable"),
}


def _get_kwarg(call: ast.Call, name: str) -> ast.AST | None:
    """The argument bound to ``name``, keyword or positional.

    Keywords win, matching Python. Positions are only read for the Django
    operations in :data:`OPERATION_ARGS`, never for field constructors, whose
    first positional argument is ``verbose_name``.
    """
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    names = OPERATION_ARGS.get(_call_op_name(call) or "", ())
    if name in names:
        index = names.index(name)
        if index < len(call.args) and not any(
            isinstance(a, ast.Starred) for a in call.args[: index + 1]
        ):
            return call.args[index]
    return None


def _kwarg_literal(call: ast.Call, name: str) -> Any:
    node = _get_kwarg(call, name)
    if node is None:
        return None
    return _literal_or_none(node)


def _has_kwarg(call: ast.Call, name: str) -> bool:
    return _get_kwarg(call, name) is not None


def _call_op_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _field_call(node: ast.AST | None) -> ast.Call | None:
    """Return the underlying field constructor Call node, if any.

    ``AddField(field=models.CharField(max_length=10))`` — we want the
    ``models.CharField(...)`` Call.
    """
    if isinstance(node, ast.Call):
        return node
    return None


def _field_type(call: ast.Call) -> str | None:
    """Return the constructor name of a field call (e.g. ``CharField``)."""
    return _call_op_name(call)


# Field classes that add no column to the model's own table: a join table
# (M2M and its third-party twins) or nothing at all (GenericRelation,
# GenericForeignKey).
_NO_COLUMN_FIELDS = frozenset(
    {
        "ManyToManyField",
        "TaggableManager",
        "GenericRelation",
        "GenericForeignKey",
        "ParentalManyToManyField",
        "SortedManyToManyField",
        "TreeManyToManyField",
    }
)

# Fields Django fills with "" (b"" for BinaryField) when they are blank=True
# and get no explicit default: BaseDatabaseSchemaEditor._effective_default
# does that for every field with empty_strings_allowed. Numeric, date, bool,
# UUID and FK fields do not allow empty strings and are not here.
_EMPTY_STRING_FIELDS = frozenset(
    {
        "CharField",
        "TextField",
        "SlugField",
        "EmailField",
        "URLField",
        "FileField",
        "ImageField",
        "FilePathField",
        "BinaryField",
        "CICharField",
        "CIEmailField",
        "CITextField",
    }
)

# Suffixes, so subclasses like django-extensions' ModificationDateTimeField match too.
_AUTO_NOW_SUFFIXES = ("DateField", "DateTimeField", "TimeField")

_STRING_FIELD_SUFFIXES = ("CharField", "TextField", "SlugField", "EmailField", "URLField")

# The varchar fields: CharField and Django's subclasses of it.
_CHAR_FIELD_SUFFIXES = ("CharField", "SlugField", "EmailField", "URLField")


def _is_string_field(field_call: ast.Call, field_type: str) -> bool:
    """A field that stores text, including project subclasses of one.

    Migrations reference custom fields by their own class name
    (``utilities.fields.ColorField``, ``LowercaseSlugField``), which no list
    can know in advance. Two signals stand in: a name ending in a text field's
    name, or a ``max_length`` argument, which only CharField and its
    subclasses take among the fields that reach a migration.
    """
    return (
        field_type in _EMPTY_STRING_FIELDS
        or field_type.endswith(_STRING_FIELD_SUFFIXES)
        or _has_kwarg(field_call, "max_length")
    )


def _is_none_literal(node: ast.AST | None) -> bool:
    """True when the node is the literal ``None``."""
    return isinstance(node, ast.Constant) and node.value is None


def _has_effective_default(field_call: ast.Call, field_type: str) -> bool:
    """True when Django fills existing rows without an explicit ``default=``.

    Mirrors ``BaseDatabaseSchemaEditor._effective_default`` and the other
    ways a column gets a value on ADD COLUMN:

    * ``db_default=`` (Django 5.0+) is a database-side default;
    * ``blank=True`` on a field that allows empty strings gets ``""``;
    * ``auto_now`` / ``auto_now_add`` date fields get the current time;
    * ``GeneratedField`` is computed by the database.

    A literal ``None`` in ``default`` or ``db_default`` settles the question
    before any of the fills below: ``_effective_default`` reads ``default``
    first, and ``db_default`` replaces it, so a ``None`` there is what the
    column gets and the blank-string and ``auto_now`` fills never run.
    """
    db_default = _get_kwarg(field_call, "db_default")
    if db_default is not None:
        # ``db_default`` replaces ``default``: Django writes the database default
        # and fills existing rows from it, so only a literal None there is what
        # the column gets. A ``default=None`` beside it never reaches the column.
        # JSONField is the exception: its ``db_default=None`` is JSON ``null``,
        # a value the NOT NULL column accepts, not SQL NULL.
        return not _is_none_literal(db_default) or field_type.endswith("JSONField")
    if _is_none_literal(_get_kwarg(field_call, "default")):
        return False
    if field_type == "GeneratedField":
        return True
    if _kwarg_literal(field_call, "blank") is True and _is_string_field(field_call, field_type):
        return True
    return field_type.endswith(_AUTO_NOW_SUFFIXES) and (
        _kwarg_literal(field_call, "auto_now") is True
        or _kwarg_literal(field_call, "auto_now_add") is True
    )


# Fields that are nullable by definition. ``NullBooleanField.__init__`` sets
# ``null=True`` itself, so migrations never write the keyword for it. Django
# 4.0 removed the field from models but keeps it for old migrations. The same
# holds for project and third-party fields that exist to store empty values as
# NULL, such as django-oscar's ``NullCharField``, which forces ``null=True`` in
# its own ``__init__``. A migration shows only the class name, so each such
# class is listed here by name: a ``Null`` prefix on its own does not promise
# NULL, and reading one as nullable would hide a real finding.
_NULLABLE_BY_DEFINITION = frozenset({"NullBooleanField", "NullCharField"})


def _is_nullable_by_definition(field_type: str) -> bool:
    """True for a field class that sets ``null=True`` itself."""
    return field_type in _NULLABLE_BY_DEFINITION


def _is_nullable(field_call: ast.Call, field_type: str) -> bool:
    """True when the column accepts NULL: ``null=True`` or a nullable-by-definition field."""
    return (
        _kwarg_literal(field_call, "null") is True
        or _is_nullable_by_definition(field_type)
    )


def _is_not_null(field_call: ast.Call, field_type: str) -> bool:
    """True when the column is NOT NULL: ``null=False`` or no ``null=`` at all.

    A ``null=`` that is not a literal (a variable, a call) is neither: its
    value is unknown here, so no NOT NULL finding is claimed for it.
    """
    if _is_nullable_by_definition(field_type):
        return False
    if not _has_kwarg(field_call, "null"):
        return True
    return _kwarg_literal(field_call, "null") is False


def _migration_prefix(name: str) -> int:
    """Return the numeric prefix of a migration filename stem, or -1."""
    m = _MIGRATION_PREFIX_RE.match(name)
    if not m:
        return -1
    try:
        return int(m.group(1))
    except ValueError:
        return -1


def _resolve_app_label(deps_by_name: dict[str, list[list[str]]], app_label: str) -> str | None:
    """The label this app's migrations use in their ``dependencies`` tuples.

    Dependency tuples carry the app *label*, which is the package name by
    default but can be overridden through ``AppConfig.label``, so the directory
    name is only a guess. Every dependency that points at a file present in
    this directory was written by this app (Django refuses to apply an app's
    migration before a dependency that does not exist), so the labels on those
    tuples are the candidates. Prefer the directory name when it appears, take
    a lone alternative, and stay silent when the evidence is ambiguous.

    A dependency whose name equals the depending file's own name is not a
    candidate: a migration cannot depend on itself, so such a tuple points
    at another app's same-named migration (the common case is a lone
    ``0001_initial`` depending on another app's ``0001_initial``) and says
    nothing about this app's label.
    """
    local = set(deps_by_name)
    labels = {
        dep[0]
        for own_name, pairs in deps_by_name.items()
        for dep in pairs
        if len(dep) > 1 and dep[1] in local and dep[1] != own_name
    }
    if app_label in labels:
        return app_label
    if len(labels) == 1:
        return next(iter(labels))
    return None


def _replay_order(
    parsed: list[tuple[Path, ast.Module]],
    *,
    app_label: str | None = None,
    infer_label: bool = True,
) -> list[tuple[Path, ast.Module]]:
    """Order parsed migrations the way Django applies them.

    Django orders an app's migrations by their ``dependencies``; the numeric
    prefix only breaks ties between files that do not depend on each other.
    Sorting by prefix alone replayed a hand-renamed ``0001b_add_session_key``
    (prefix 1) or a dependency-only name such as ``add_slug.py`` (prefix -1)
    *before* ``0001_initial``, so their ``AddField`` landed on a model the
    later ``CreateModel`` then reset.

    :param app_label: directory-derived label used to tell an in-app dependency
        from a cross-app one whose migration happens to share a local file's
        name. Without it every name that matches a local file is an edge.
    :param infer_label: allow dependencies to override a directory-derived label.
    """
    by_stem = {path.stem: (path, tree) for path, tree in parsed}
    local = set(by_stem)
    deps_by_name = {
        stem: _migration_dependencies(_find_migration_class(tree))
        for stem, (_path, tree) in by_stem.items()
    }
    label = app_label
    if app_label is not None and infer_label:
        label = _resolve_app_label(deps_by_name, app_label)

    deps: dict[str, list[str]] = {}
    for stem, pairs in deps_by_name.items():
        names: list[str] = []
        for dep in pairs:
            if len(dep) < 2:
                continue
            dep_app, name = dep[0], dep[1]
            if name not in local or name == stem:
                continue
            # A dependency on another app is not an edge in this app's graph,
            # even when a migration here happens to share its name.
            if label is not None and dep_app != label:
                continue
            names.append(name)
        # A name listed twice must not make the file wait forever.
        deps[stem] = list(dict.fromkeys(names))

    dependents: dict[str, list[str]] = {stem: [] for stem in by_stem}
    waiting = {stem: len(names) for stem, names in deps.items()}
    for stem, names in deps.items():
        for name in names:
            dependents[name].append(stem)

    def order_key(stem: str) -> tuple[int, str]:
        return (_migration_prefix(stem), stem)

    ready = sorted((stem for stem, count in waiting.items() if not count), key=order_key)
    ordered: list[tuple[Path, ast.Module]] = []
    while ready:
        stem = ready.pop(0)
        ordered.append(by_stem[stem])
        for dependent in dependents[stem]:
            waiting[dependent] -= 1
            if not waiting[dependent]:
                ready.append(dependent)
                ready.sort(key=order_key)
    if len(ordered) != len(by_stem):
        # A dependency cycle is invalid for Django too; replay the remainder in
        # filename order instead of dropping those files.
        placed = {path.stem for path, _tree in ordered}
        ordered.extend(
            sorted(
                (by_stem[stem] for stem in local - placed),
                key=lambda item: order_key(item[0].stem),
            )
        )
    return ordered


def _find_all_migration_apps(project_root: str) -> list[tuple[str, Path]]:
    """Walk ``project_root`` and yield ``(app_label, migrations_dir)`` pairs.

    Skips hidden, virtualenv-ish, and vendored trees.
    """
    out: list[tuple[str, Path]] = []
    root_path = Path(project_root)
    for dirpath, dirnames, _filenames in os.walk(root_path):
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith(".") and d not in _SKIP_DIRS
        ]
        if os.path.basename(dirpath) == "migrations":
            parent = os.path.basename(os.path.dirname(dirpath))
            if parent and parent not in _SKIP_DIRS:
                out.append((parent, Path(dirpath)))
    return out


def _configured_app_label(package: Path) -> str | None:
    """Read a literal label from an unambiguous AppConfig in ``apps.py``."""
    tree = _read_migration_tree(package / "apps.py")
    if tree is None:
        return None
    app_config_names = {"AppConfig"}
    for imp in tree.body:
        if isinstance(imp, ast.ImportFrom) and imp.module in ("django.apps", "django.apps.config"):
            app_config_names.update(
                alias.asname or alias.name for alias in imp.names if alias.name == "AppConfig"
            )
    local_configs: dict[str, dict[str, Any]] = {}
    configs: list[dict[str, Any]] = []
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef) or not cls.bases:
            continue
        # Prefer dependency inference when a class hierarchy cannot be read.
        if len(cls.bases) != 1:
            return None
        base = cls.bases[0]
        if isinstance(base, ast.Name):
            base_name = base.id
        elif isinstance(base, ast.Attribute):
            base_name = base.attr
        else:
            return None
        inherited = local_configs.get(base_name)
        if inherited is None and base_name not in app_config_names and not base_name.endswith("AppConfig"):
            return None

        attrs = inherited.copy() if inherited is not None else {}
        for stmt in cls.body:
            if isinstance(stmt, ast.Assign):
                attrs.update(
                    (target.id, _literal_or_none(stmt.value))
                    for target in stmt.targets
                    if isinstance(target, ast.Name)
                )
            elif (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.value is not None
            ):
                attrs[stmt.target.id] = _literal_or_none(stmt.value)
        default = attrs.get("default", True)
        if not isinstance(default, bool):
            return None
        local_configs[cls.name] = attrs
        if default:
            configs.append(attrs)
    if len(configs) != 1:
        configs = [attrs for attrs in configs if attrs.get("default") is True]
    if len(configs) != 1:
        return None
    name = configs[0].get("name")
    label = configs[0].get("label")
    if not isinstance(name, str) or name.rsplit(".", 1)[-1] != package.name:
        return None
    return label if isinstance(label, str) and label.isidentifier() else None


def _build_current_schema(
    project_root: str,
    *,
    app_labels_by_package: dict[Path, str] | None = None,
    parent_links: dict[str, dict[str, set[str]]] | None = None,
) -> dict[str, dict[str, set]]:
    """Return declared fields and optionally collect inferred parent links separately.

    Failures are swallowed — cross-reference rule is best-effort.
    """
    try:
        from .parser import scan_workspace  # local import to avoid cycles
    except ImportError:
        return {}
    schema: dict[str, dict[str, set]] = {}
    try:
        index = scan_workspace(project_root)
    except (OSError, ValueError, SyntaxError):
        # Narrow to error classes scan_workspace realistically raises: OSError
        # for missing/unreadable files, ValueError/SyntaxError from the parser.
        # Anything else (MemoryError, RecursionError, KeyboardInterrupt) must
        # propagate — swallowing them hides bugs and abuse patterns.
        return schema
    for app in index.apps:
        for model in app.models:
            app_label = app.name
            if app_labels_by_package:
                for package in Path(model.file_path).parents:
                    if package in app_labels_by_package:
                        app_label = app_labels_by_package[package]
                        break
            app_map = schema.setdefault(app_label, {})
            # all_fields(), not fields: an abstract base's columns live on the
            # concrete child's table, so a migration that creates them is not
            # drift. Reported as #58 against django-guardian, where four such
            # fields read as "migrated but no longer declared".
            name = model.name.lower()
            # A GenericForeignKey is a private field: Django never writes it
            # to a migration, so it is not a declared column.
            app_map[name] = {
                f.name for f in model.all_fields() if f.type != "GenericForeignKey"
            }
            if parent_links is not None:
                parent_links.setdefault(app_label, {})[name] = model.implicit_parent_links
    return schema


def _module_string_constants(tree: ast.Module) -> dict[str, str]:
    """Module-level ``NAME = "sql"`` assigns, so RunSQL(SOME_SQL) is readable."""
    out: dict[str, str] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    out[t.id] = node.value.value
    return out


_ROW_CHANGE_VERB_RE = re.compile(r"^(INSERT|UPDATE|DELETE|TRUNCATE)\b", re.I)

_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z_0-9]*)?\$")


def _leading_row_change_verb(stmt: str) -> bool:
    stripped = stmt.lstrip()
    while stripped.startswith("("):
        stripped = stripped[1:].lstrip()
    return bool(_ROW_CHANGE_VERB_RE.match(stripped))


def _mask_sql_text(sql: str) -> str:
    """Blank quoted literals and comments to spaces, keeping SQL structure.

    PostgreSQL allows arbitrary characters inside quotes, so ``--`` in a
    string literal is data, not a comment — and a ``;`` or ``(`` inside one
    is data too. Dollar-quoted bodies (``$$...$$``) are opaque for the same
    reason. With every literal and comment reduced to spaces, verb
    classification, ``;`` splitting and paren matching only ever see real
    statement structure.
    """
    out = list(sql)
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in ("'", '"'):
            quote = ch
            out[i] = " "
            i += 1
            while i < n:
                if sql[i] == quote:
                    if sql[i + 1 : i + 2] == quote:  # doubled quote stays inside
                        out[i] = out[i + 1] = " "
                        i += 2
                        continue
                    out[i] = " "
                    i += 1
                    break
                out[i] = " "
                i += 1
            continue
        if ch == "$":
            tag = _DOLLAR_TAG_RE.match(sql, i)
            if tag:
                end = sql.find(tag.group(), tag.end())
                end = n if end == -1 else end + len(tag.group())
                for j in range(i, end):
                    out[j] = " "
                i = end
                continue
        if ch == "-" and sql[i + 1 : i + 2] == "-":
            while i < n and sql[i] != "\n":  # keep the newline as structure
                out[i] = " "
                i += 1
            continue
        if ch == "/" and sql[i + 1 : i + 2] == "*":
            end = sql.find("*/", i + 2)
            end = n if end == -1 else end + 2
            for j in range(i, end):
                out[j] = " "
            i = end
            continue
        i += 1
    return "".join(out)


def _sql_changes_rows_sql(sql: str) -> bool:
    """SQL whose statements insert, delete, truncate or update rows.

    Classify each ``;``-separated statement by its leading verb, so a
    locking ``SELECT ... FOR UPDATE`` is not mistaken for a row change.
    Literals and comments are blanked first, so ``'--'`` inside a string
    never reads as a comment; a data-modifying CTE body (``WITH x AS
    (INSERT ...) SELECT ...``) is classified as well as the statement
    that follows it, since PostgreSQL runs it even for a SELECT tail.
    """
    masked = _mask_sql_text(sql)
    for stmt in masked.split(";"):
        if _leading_row_change_verb(stmt):
            return True
        if re.match(r"\s*WITH\b", stmt, re.I):
            # The action verb may live inside a CTE body rather than after
            # the last group, so classify each top-level parenthesized body
            # and the tail that follows it.
            depth = 0
            body_start = None
            for match in re.finditer(r"[()]", stmt):
                if match.group() == "(":
                    if depth == 0:
                        body_start = match.end()
                    depth += 1
                elif depth > 0:
                    depth -= 1
                    if depth == 0 and body_start is not None:
                        if _leading_row_change_verb(stmt[body_start:match.start()]):
                            return True
                        if _leading_row_change_verb(stmt[match.end():]):
                            return True
                        body_start = None
    return False


def _tree_has_data_op(tree: ast.Module) -> bool:
    """RunPython or row-changing RunSQL anywhere in this migration file.

    Read by the per-app replay loop: a data operation in an earlier
    migration means the tables this app seeds are not guaranteed empty
    when a later ``initial = True`` migration executes.
    """
    strings = _module_string_constants(tree)
    cls = _find_migration_class(tree)
    if cls is None:
        return False
    for stmt in cls.body:
        if not isinstance(stmt, ast.Assign):
            continue
        targets = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
        if "operations" not in targets or not isinstance(stmt.value, (ast.List, ast.Tuple)):
            continue
        for elt in stmt.value.elts:
            if not isinstance(elt, ast.Call):
                continue
            op = _call_op_name(elt)
            if op == "RunPython":
                return True
            if op != "RunSQL":
                continue
            node = _get_kwarg(elt, "sql") or (elt.args[0] if elt.args else None)
            parts = node.elts if isinstance(node, (ast.List, ast.Tuple)) else [node]
            for part in parts:
                if isinstance(part, ast.Tuple) and part.elts:
                    # Django also accepts query/parameter pairs; the first
                    # element is the SQL statement.
                    part = part.elts[0]
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    if _sql_changes_rows_sql(part.value):
                        return True
                elif isinstance(part, ast.Name) and _sql_changes_rows_sql(
                    strings.get(part.id, "")
                ):
                    return True
    return False


class MigrationRiskAnalyzer:
    """AST-walk one migration file and emit :class:`MigrationRisk` findings.

    Construct with the enclosing context (app label, migration index within
    its app, current schema, replayed field lengths) and call
    :meth:`analyze`. The analyzer does not import Django, does not execute
    the migration; it only inspects the ``operations = [...]`` list of the
    ``Migration`` class via ``ast``.
    """

    def __init__(
        self,
        file_path: Path,
        app: str,
        migration_name: str,
        migration_index: int,
        current_schema: dict[str, dict[str, set]] | None = None,
        earlier_data_ops: bool = False,
        field_lengths: dict[tuple[str, str], int] | None = None,
    ) -> None:
        self.file_path = file_path
        self.app = app
        self.migration_name = migration_name
        # 0 == first migration in the app (0001_initial). Any value > 0 is
        # our heuristic that the table is already populated in production.
        self.migration_index = migration_index
        self.current_schema = current_schema or {}
        self.findings: list[MigrationRisk] = []
        # Tables this migration creates itself: still empty when a later
        # operation in the same file alters them (makemigrations splits FKs
        # out of CreateModel into AddField exactly like that).
        self.created_models: set[str] = set()
        # A squashed migration (``replaces = [...]``) only ever runs on a fresh
        # database. Where the replaced migrations are applied, Django marks it
        # applied without running it, so it never touches populated tables.
        self.is_squashed = False
        # A second ``initial = True`` migration (makemigrations splits cross-app
        # FKs into one) also only ever runs on a fresh database — as long as no
        # earlier migration of the app runs a data operation. A 0001 that seeds
        # rows leaves the table populated when 0002 executes, so the fresh-
        # database exemption must not apply then.
        self.is_initial = False
        # A data operation in any earlier migration of the same app (replay
        # order): it may have seeded or emptied the table before this file
        # runs, so a second ``initial = True`` migration is not automatically
        # fresh either.
        self.earlier_data_ops = earlier_data_ops
        # (line, model, field-or-None) for every operation that brings a field
        # or a whole model (back) into existence. A RemoveField followed by an
        # AddField or a RenameField onto the same name, or a DeleteModel
        # followed by a CreateModel, leaves the name in place; the
        # still-referenced rules check this list, in this file and later ones.
        self.introduced: list[tuple[int, str, str | None]] = []
        # A data operation earlier in the file that may empty or backfill the
        # table before a NOT NULL column arrives.
        self.data_op_before = False
        # Operation positions replayed by _walk_operations: where each model
        # was created and where data operations ran, so a data operation that
        # precedes a model's creation cannot suppress its emptiness exemption.
        self.data_op_positions: list[int] = []
        self.created_at: dict[str, int] = {}
        self.module_strings: dict[str, str] = {}
        self.field_lengths = field_lengths if field_lengths is not None else {}

    # ------------------------------------------------------------------
    # Entry
    # ------------------------------------------------------------------
    def analyze(self) -> list[MigrationRisk]:
        tree = _read_migration_tree(self.file_path)
        if tree is None:
            return []

        # Module-level string constants, so RunSQL(SOME_SQL) can be read.
        self.module_strings = _module_string_constants(tree)

        for node in tree.body:
            if not isinstance(node, ast.ClassDef) or node.name != "Migration":
                continue
            assigns = [stmt for stmt in node.body if isinstance(stmt, ast.Assign)]
            # `replaces` and `initial` can sit before or after `operations`;
            # read them first.
            for stmt in assigns:
                targets = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
                if "replaces" in targets and isinstance(stmt.value, (ast.List, ast.Tuple)):
                    self.is_squashed = bool(stmt.value.elts)
                if "initial" in targets and isinstance(stmt.value, ast.Constant):
                    self.is_initial = stmt.value.value is True
            # An independent assignment replaces earlier operations. A value
            # that builds on them must retain their findings; compound values
            # still invalidate length history in _walk_operations.
            values: list[ast.expr] = []
            for operation_stmt in node.body:
                if isinstance(operation_stmt, ast.Assign):
                    operation_targets = operation_stmt.targets
                    value = operation_stmt.value
                elif isinstance(operation_stmt, ast.AnnAssign) and operation_stmt.value is not None:
                    operation_targets = [operation_stmt.target]
                    value = operation_stmt.value
                else:
                    continue
                if any(isinstance(t, ast.Name) and t.id == "operations" for t in operation_targets):
                    if not any(isinstance(n, ast.Name) and n.id == "operations" for n in ast.walk(value)):
                        values.clear()
                    values.append(value)
            for value in values:
                self._walk_operations(value)
            break  # only first Migration class
        return self.findings

    # ------------------------------------------------------------------
    # Operation dispatch
    # ------------------------------------------------------------------
    def _walk_operations(self, ops_node: ast.AST) -> None:
        if not isinstance(ops_node, (ast.List, ast.Tuple)):
            self.field_lengths.clear()
            return
        for position, elt in enumerate(ops_node.elts):
            if not isinstance(elt, ast.Call):
                self.field_lengths.clear()
                continue
            op = _call_op_name(elt)
            if op == "SeparateDatabaseAndState":
                # State-only operations bring fields back in the historical
                # state without touching the database. Record introductions
                # from state_operations so a later RemoveField is not reported
                # as "still referenced" when the field was re-introduced. Do
                # not run the other checks: these ops never hit the database.
                state_ops = _get_kwarg(elt, "state_operations")
                if isinstance(state_ops, (ast.List, ast.Tuple)):
                    for inner in state_ops.elts:
                        if isinstance(inner, ast.Call):
                            inner_op = _call_op_name(inner)
                            if inner_op is not None:
                                self._record_introduction(inner_op, inner)
                self.field_lengths.clear()
                continue
            if op is None or op not in _KNOWN_OP_TYPES:
                self.field_lengths.clear()
                continue
            if op == "CreateModel":
                created = _kwarg_literal(elt, "name")
                if created is None and elt.args:
                    created = _literal_or_none(elt.args[0])
                if isinstance(created, str):
                    created = created.lower()
                    self.created_models.add(created)
                    self.created_at[created] = position
            handler = getattr(self, f"_check_{op}", None)
            self._record_introduction(op, elt)
            if op == "RunPython" or (op == "RunSQL" and self._sql_changes_rows(elt)):
                # Read only by operations later in the list; this element's own
                # handler does not look at it.
                self.data_op_before = True
                self.data_op_positions.append(position)
            if handler is not None:
                try:
                    handler(elt)
                except (AttributeError, TypeError, ValueError, KeyError, IndexError):
                    # Narrow to error classes a malformed AST-node walk might
                    # realistically raise. Never let a single malformed op sink
                    # the run — but propagate MemoryError, KeyboardInterrupt,
                    # SystemExit, or any unexpected class so real bugs surface.
                    self.field_lengths.clear()
                    continue
            self._record_field_lengths(op, elt)

    def _record_field_lengths(self, op: str, call: ast.Call) -> None:
        """Replay known varchar lengths after checking the operation's old state."""
        if op == "RunSQL":
            state_ops = _get_kwarg(call, "state_operations")
            if state_ops is not None and (
                not isinstance(state_ops, (ast.List, ast.Tuple)) or state_ops.elts
            ):
                self.field_lengths.clear()
            return
        if op in ("CreateModel", "DeleteModel", "RenameModel"):
            model = _kwarg_literal(call, "old_name" if op == "RenameModel" else "name")
            if not isinstance(model, str):
                self.field_lengths.clear()
                return
            model = model.lower()
            previous = {key: value for key, value in self.field_lengths.items() if key[0] == model}
            for key in previous:
                del self.field_lengths[key]
            if op == "RenameModel":
                new_name = _kwarg_literal(call, "new_name")
                if isinstance(new_name, str):
                    for (_, name), length in previous.items():
                        self.field_lengths[new_name.lower(), name] = length
            elif op == "CreateModel":
                fields = _get_kwarg(call, "fields")
                if isinstance(fields, (ast.List, ast.Tuple)):
                    for item in fields.elts:
                        if isinstance(item, (ast.List, ast.Tuple)) and len(item.elts) == 2:
                            name = _literal_or_none(item.elts[0])
                            if isinstance(name, str):
                                self._set_field_length(model, name, item.elts[1])
            return

        if op not in ("AddField", "AlterField", "RemoveField", "RenameField"):
            return
        model = _kwarg_literal(call, "model_name")
        name = _kwarg_literal(call, "old_name" if op == "RenameField" else "name")
        if not isinstance(model, str) or not isinstance(name, str):
            self.field_lengths.clear()
            return
        model = model.lower()
        if op in ("AddField", "AlterField"):
            self._set_field_length(model, name, _get_kwarg(call, "field"))
        elif op in ("RemoveField", "RenameField"):
            previous_length = self.field_lengths.pop((model, name), None)
            if op == "RenameField":
                new_name = _kwarg_literal(call, "new_name")
                if isinstance(new_name, str) and previous_length is not None:
                    self.field_lengths[model, new_name] = previous_length

    def _set_field_length(self, model: str, name: str, node: ast.AST | None) -> None:
        self.field_lengths.pop((model, name), None)
        field = _field_call(node)
        if field is not None and (_field_type(field) or "").endswith(_CHAR_FIELD_SUFFIXES):
            length = _kwarg_literal(field, "max_length")
            if isinstance(length, int):
                self.field_lengths[model, name] = length

    # ------------------------------------------------------------------
    # Helpers to record findings
    # ------------------------------------------------------------------
    def _add(
        self,
        call: ast.Call,
        operation: str,
        rule: str,
        description: str,
        mitigation: str,
        confidence: Confidence,
        severity: Severity,
        model: str | None = None,
        field: str | None = None,
        old_name: str | None = None,
    ) -> None:
        self.findings.append(
            MigrationRisk(
                file_path=str(self.file_path),
                line_number=getattr(call, "lineno", 0),
                app=self.app,
                migration=self.migration_name,
                operation=operation,
                model=model,
                field=field,
                rule=rule,
                description=description,
                mitigation=mitigation,
                confidence=confidence,
                severity=severity,
                old_name=old_name,
            )
        )

    def _record_introduction(self, op: str, call: ast.Call) -> None:
        line = getattr(call, "lineno", 0)
        if op == "AddField":
            model, name = _kwarg_literal(call, "model_name"), _kwarg_literal(call, "name")
        elif op == "RenameField":
            model, name = _kwarg_literal(call, "model_name"), _kwarg_literal(call, "new_name")
        elif op == "CreateModel":
            model, name = _kwarg_literal(call, "name"), None
            if model is None and call.args:
                model = _literal_or_none(call.args[0])
        elif op == "RenameModel":
            model, name = _kwarg_literal(call, "new_name"), None
        else:
            return
        if isinstance(model, str):
            self.introduced.append((line, model.lower(), name if isinstance(name, str) else None))

    def _sql_changes_rows(self, call: ast.Call) -> bool:
        """RunSQL whose forward SQL inserts, deletes, truncates or updates rows."""
        node = _get_kwarg(call, "sql") or (call.args[0] if call.args else None)
        parts = node.elts if isinstance(node, (ast.List, ast.Tuple)) else [node]
        for part in parts:
            if isinstance(part, ast.Tuple) and part.elts:
                # Django also accepts query/parameter pairs; the first
                # element is the SQL statement.
                part = part.elts[0]
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                sql = part.value
            elif isinstance(part, ast.Name):
                sql = self.module_strings.get(part.id, "")
            else:
                continue
            if _sql_changes_rows_sql(sql):
                return True
        return False

    def _table_likely_non_empty(self, model: Any = None) -> bool:
        """Heuristic: anything after 0001_initial → assume the table has rows.

        Except a table this same migration created, anything in a squashed
        migration, or a second ``initial = True`` migration with no earlier
        data operation — all of which only ever run on a fresh database. An
        initial migration that runs a data operation first may populate the
        table before the NOT NULL column arrives, so it is not exempt — and
        neither is one whose app ran a data operation in an earlier migration
        (a seeded 0001 leaves rows behind when 0002 executes). Nor is a table
        created in this migration still empty once a data operation has run
        against it.
        """
        if self.is_squashed or (
            self.is_initial
            and not self.data_op_before
            and not self.earlier_data_ops
        ):
            return False
        if (
            isinstance(model, str)
            and model.lower() in self.created_models
            and not self._data_op_after_creation(model.lower())
        ):
            return False
        return self.migration_index > 0

    def _data_op_after_creation(self, model_lower: str) -> bool:
        """True when a data operation runs after this migration created the model.

        A data operation placed before ``CreateModel`` cannot have populated
        the table, so it must not reject the creation-based emptiness
        exemption; only one that runs against the created table can.
        """
        created = self.created_at.get(model_lower)
        if created is None:
            return self.data_op_before
        return any(position > created for position in self.data_op_positions)

    def _model_field_names(self, model_lower: str) -> set | None:
        app_schema = self.current_schema.get(self.app)
        if not app_schema:
            return None
        return app_schema.get(model_lower)

    # ------------------------------------------------------------------
    # Rule 1 + 7: AddField risks
    # ------------------------------------------------------------------
    def _check_AddField(self, call: ast.Call) -> None:
        model = _kwarg_literal(call, "model_name")
        name = _kwarg_literal(call, "name")
        field_node = _get_kwarg(call, "field")
        field_call = _field_call(field_node)
        if field_call is None:
            return

        # A ``default`` or ``db_default`` that is literally ``None`` fills
        # nothing: the schema editor hands None to ``_effective_default`` and
        # the ADD COLUMN then fails on a populated table exactly as it does
        # with no default written at all.
        default_node = _get_kwarg(field_call, "default")
        default_is_none = _is_none_literal(default_node)
        db_default_node = _get_kwarg(field_call, "db_default")
        has_db_default = db_default_node is not None
        db_default_is_none = _is_none_literal(db_default_node)
        # ``db_default`` replaces ``default`` entirely, and a literal None in
        # either is what the column gets, so neither one fills existing rows.
        has_default = (
            default_node is not None and not default_is_none and not db_default_is_none
        )
        unique_val = _kwarg_literal(field_call, "unique")
        field_type = _field_type(field_call) or "Field"
        if field_type in _NO_COLUMN_FIELDS:
            # M2M and generic relations add a join table or nothing at all,
            # never a column on this table.
            return
        populated = self._table_likely_non_empty(model)

        # Rule 1: NOT NULL with no default on a populated table.
        # ``null=True`` explicit means nullable → no risk.
        # No null kwarg means default False (NOT NULL) → risk if no default and
        # the table already exists. NullBooleanField is the exception: it is
        # nullable without the keyword (see _is_not_null).
        is_not_null = _is_not_null(field_call, field_type)
        if (
            is_not_null
            and not has_default
            and not _has_effective_default(field_call, field_type)
            and populated
            and field_type not in ("AutoField", "BigAutoField", "SmallAutoField")
        ):
            if default_is_none or db_default_is_none:
                written = "default" if default_is_none else "db_default"
                description = (
                    f"Adds NOT NULL column '{name}' to '{model}' with "
                    f"{written}=None; existing rows will raise IntegrityError."
                )
            else:
                description = (
                    f"Adds NOT NULL column '{name}' to '{model}' without a "
                    f"default; existing rows will raise IntegrityError."
                )
            nn_confidence, nn_severity = "high", "critical"
            if any(kw.arg is None for kw in field_call.keywords):
                # ``**options`` can hide null=True or a default. An explicit
                # null=False fixes nullability, so only the default is
                # uncertain; otherwise either option may be in the mapping.
                # The mapping was not read, so this is warning/low rather
                # than the warning/medium used for an earlier data operation.
                uncertain = (
                    "a default"
                    if _kwarg_literal(field_call, "null") is False
                    else "null=True or a default"
                )
                description = (
                    f"May add a NOT NULL column '{name}' to '{model}' without a "
                    f"default: ** may supply {uncertain}."
                )
                nn_confidence, nn_severity = "low", "warning"
            elif self.data_op_before:
                # A RunPython, or a RunSQL that deletes or updates rows, runs
                # first. It may empty or backfill the table; say so instead of
                # calling it certain.
                description += (
                    " A data operation runs earlier in this migration; if it "
                    "empties the table, this is safe."
                )
                nn_confidence, nn_severity = "medium", "warning"
            elif self.is_initial and self.earlier_data_ops:
                # Only an ``initial = True`` migration gets this historical
                # soften: it normally runs on a fresh database, so an earlier
                # data operation is the only thing that could have put rows
                # there. An ordinary later migration keeps critical severity
                # — seeded rows persist until something deletes them, so a
                # past data operation says nothing about the table now.
                description += (
                    " A data operation runs in an earlier migration of this "
                    "app; if it emptied the table, this is safe."
                )
                nn_confidence, nn_severity = "medium", "warning"
            self._add(
                call,
                "AddField",
                rule="add_field_not_null_no_default",
                description=description,
                mitigation=(
                    "Add null=True first, backfill via RunPython, then a "
                    "third migration to set null=False. Or provide default=."
                ),
                confidence=nn_confidence,
                severity=nn_severity,
                model=model,
                field=name,
            )

        # Rule 7: unique=True on a populated table without a per-row default.
        # A nullable column with no default (or default=None) fills existing
        # rows with NULL, and NULLs never collide in a unique constraint, so
        # that form is safe.
        # When ``db_default=`` is present, Django's schema editor fills
        # existing rows from it and ignores any Python ``default=``. Rows get
        # NULL only with ``db_default=None``; any other value replaces the
        # NULL fill.
        if has_db_default:
            nulls_fill_rows = _is_nullable(field_call, field_type) and db_default_is_none
        else:
            nulls_fill_rows = _is_nullable(field_call, field_type) and (
                not has_default or default_is_none
            )
        if unique_val is True and populated and not nulls_fill_rows:
            default_node = _get_kwarg(field_call, "default")
            # A callable default (e.g. ``default=uuid.uuid4``) can produce
            # unique values per row → medium. Anything else (literal or
            # missing) will fail on duplicates → high.
            default_is_callable = isinstance(default_node, (ast.Name, ast.Attribute))
            # A database expression in ``db_default=`` (e.g. ``RandomUUID()``)
            # may be evaluated per row (PostgreSQL evaluates volatile
            # defaults for each existing row), so it is uncertain rather than
            # a certain collision. A literal ``db_default=True`` still copies
            # one value to every row and stays critical. When adding the
            # column, Django's schema editor uses ``db_default`` and ignores
            # any Python ``default=``, so the Python default does not matter
            # here.
            db_default_is_expression = isinstance(db_default_node, ast.Call)
            if db_default_is_expression:
                confidence: Confidence = "medium"
                severity: Severity = "warning"
                desc = (
                    f"Adds UNIQUE column '{name}' to '{model}' with a database "
                    f"expression as db_default; verify it produces unique "
                    f"values per row."
                )
            elif default_is_callable and not has_db_default:
                confidence = "medium"
                severity = "warning"
                desc = (
                    f"Adds UNIQUE column '{name}' to '{model}' with a callable "
                    f"default; verify it produces unique values per row."
                )
            else:
                confidence = "high"
                severity = "critical"
                desc = (
                    f"Adds UNIQUE column '{name}' to '{model}' without a "
                    f"per-row default; existing duplicates will fail the "
                    f"constraint."
                )
            self._add(
                call,
                "AddField",
                rule="add_field_unique_no_row_default",
                description=desc,
                mitigation=(
                    "Add the column nullable first, populate unique values "
                    "via data migration, then apply the unique constraint."
                ),
                confidence=confidence,
                severity=severity,
                model=model,
                field=name,
            )

    # ------------------------------------------------------------------
    # Rule 2a: RemoveField still referenced in current models.py
    # ------------------------------------------------------------------
    def _check_RemoveField(self, call: ast.Call) -> None:
        model = _kwarg_literal(call, "model_name")
        name = _kwarg_literal(call, "name")
        model_lower = (model or "").lower()
        fields = self._model_field_names(model_lower)
        if fields is not None and name in fields:
            self._add(
                call,
                "RemoveField",
                rule="remove_field_still_referenced",
                description=(
                    f"Removes field '{name}' from '{model}' but a field with "
                    f"the same name still exists in the current models.py."
                ),
                mitigation=(
                    "Confirm no code path still reads/writes the field. "
                    "Deploy the code change first, then run this migration."
                ),
                confidence="high",
                severity="critical",
                model=model,
                field=name,
            )
        else:
            # Schema unknown or field genuinely gone. Still info-flag it so
            # reviewers see removed columns at a glance.
            if fields is None:
                self._add(
                    call,
                    "RemoveField",
                    rule="remove_field_unverified",
                    description=(
                        f"Removes field '{name}' from '{model}'. Could not "
                        f"cross-reference current models.py."
                    ),
                    mitigation=(
                        "Manually confirm no code paths still access "
                        f"'{model}.{name}'."
                    ),
                    confidence="low",
                    severity="info",
                    model=model,
                    field=name,
                )
            else:
                # The normal post-``makemigrations`` state. Emitting a risk
                # here is also what makes blast_radius scan for code that
                # still reads the dropped column.
                self._add(
                    call,
                    "RemoveField",
                    rule="remove_field",
                    description=(
                        f"Removes field '{name}' from '{model}'; it is no "
                        f"longer in the current models.py."
                    ),
                    mitigation=(
                        "Confirm no queries, serializers or templates still "
                        f"reference '{model}.{name}'."
                    ),
                    confidence="high",
                    severity="info",
                    model=model,
                    field=name,
                )

    # ------------------------------------------------------------------
    # Rule 2b: DeleteModel still referenced
    # ------------------------------------------------------------------
    def _check_DeleteModel(self, call: ast.Call) -> None:
        model = _kwarg_literal(call, "name")
        model_lower = (model or "").lower()
        fields = self._model_field_names(model_lower)
        if fields is not None:
            self._add(
                call,
                "DeleteModel",
                rule="delete_model_still_referenced",
                description=(
                    f"Deletes model '{model}' but a class with the same name "
                    f"is still defined in models.py."
                ),
                mitigation=(
                    "Remove the model class from models.py in a prior "
                    "deploy, or drop this operation."
                ),
                confidence="high",
                severity="critical",
                model=model,
            )
        else:
            self._add(
                call,
                "DeleteModel",
                rule="delete_model_unverified",
                description=(
                    f"Deletes model '{model}'. Could not cross-reference "
                    f"current models.py."
                ),
                mitigation=(
                    f"Manually confirm no code paths still import/query "
                    f"'{model}'."
                ),
                confidence="low",
                severity="info",
                model=model,
            )

    # ------------------------------------------------------------------
    # Rule 3: Renames break rolling deploys
    # ------------------------------------------------------------------
    def _check_RenameField(self, call: ast.Call) -> None:
        model = _kwarg_literal(call, "model_name")
        old = _kwarg_literal(call, "old_name")
        new = _kwarg_literal(call, "new_name")
        self._add(
            call,
            "RenameField",
            rule="rename_field_rolling_deploy",
            description=(
                f"Renames '{model}.{old}' -> '{new}'. Old app instances "
                f"during a rolling deploy will query the old column and fail."
            ),
            mitigation=(
                "Use a 3-step migration: add new column, dual-write and "
                "backfill, then drop the old column after all instances "
                "have restarted."
            ),
            confidence="medium",
            severity="warning",
            model=model,
            field=new or old,
            old_name=old,
        )

    def _check_RenameModel(self, call: ast.Call) -> None:
        old = _kwarg_literal(call, "old_name")
        new = _kwarg_literal(call, "new_name")
        self._add(
            call,
            "RenameModel",
            rule="rename_model_rolling_deploy",
            description=(
                f"Renames model '{old}' -> '{new}'. Old app instances during "
                f"a rolling deploy will query the old table and fail."
            ),
            mitigation=(
                "Use db_table on the new model to keep the same table name, "
                "or stage rename via new model + data copy + old model drop."
            ),
            confidence="medium",
            severity="warning",
            model=new or old,
            old_name=old,
        )

    # ------------------------------------------------------------------
    # Rule 4: AddIndex without CONCURRENTLY
    # ------------------------------------------------------------------
    def _check_AddIndex(self, call: ast.Call) -> None:
        model = _kwarg_literal(call, "model_name")
        if not self._table_likely_non_empty(model):
            return
        self._add(
            call,
            "AddIndex",
            rule="add_index_locks_table",
            description=(
                f"AddIndex on '{model}' takes a SHARE lock on Postgres for "
                f"the index build and, in an atomic migration, until the "
                f"enclosing transaction commits, blocking writes while reads continue."
            ),
            mitigation=(
                "Use AddIndexConcurrently (Django 3.0+) inside a non-atomic "
                "migration, or wrap CREATE INDEX CONCURRENTLY in RunSQL with "
                "SET LOCAL lock_timeout to bail early."
            ),
            confidence="medium",
            severity="warning",
            model=model,
        )

    # ------------------------------------------------------------------
    # Rule 5: AlterField type change
    # ------------------------------------------------------------------
    def _check_AlterField(self, call: ast.Call) -> None:
        model = _kwarg_literal(call, "model_name")
        name = _kwarg_literal(call, "name")
        field_node = _get_kwarg(call, "field")
        field_call = _field_call(field_node)
        if field_call is None:
            return
        field_type = _field_type(field_call) or ""
        max_len = _kwarg_literal(field_call, "max_length")

        # Narrowing a CharField is always high-confidence lossy. SlugField,
        # EmailField and URLField are CharFields too (a varchar column), and
        # so are project subclasses named like them.
        if field_type.endswith(_CHAR_FIELD_SUFFIXES) and isinstance(max_len, int):
            previous_length = (
                self.field_lengths.get((model.lower(), name))
                if isinstance(model, str) and isinstance(name, str)
                else None
            )
            if previous_length is not None and max_len >= previous_length:
                return
            if previous_length is not None:
                description = (
                    f"Narrows '{model}.{name}' to {field_type}(max_length={max_len}), "
                    f"{previous_length} → {max_len}; rows longer than {max_len} chars "
                    "will fail. Postgres may rewrite the table under an ACCESS EXCLUSIVE lock."
                )
            else:
                description = (
                    f"Alters '{model}.{name}' to {field_type}(max_length="
                    f"{max_len}); if this narrows the column, rows longer "
                    f"than {max_len} chars will fail; either way Postgres "
                    f"may rewrite the table under an ACCESS EXCLUSIVE lock."
                )
            self._add(
                call,
                "AlterField",
                rule="alter_field_char_length",
                description=description,
                mitigation=(
                    "Verify no existing row exceeds the new length. Use "
                    "ALTER TABLE ... ALTER COLUMN ... TYPE with USING and "
                    "run out of hours if the table is large."
                ),
                confidence="medium",
                severity="warning",
                model=model,
                field=name,
            )
            return

        # Numeric widening / narrowing across integer types.
        int_widths = {
            "SmallIntegerField": 16,
            "IntegerField": 32,
            "BigIntegerField": 64,
            "PositiveSmallIntegerField": 16,
            "PositiveIntegerField": 32,
            "PositiveBigIntegerField": 64,
        }
        if field_type in int_widths:
            self._add(
                call,
                "AlterField",
                rule="alter_field_int_type",
                description=(
                    f"Alters '{model}.{name}' to {field_type}. A column "
                    f"type change on Postgres < 12 rewrites the whole table "
                    f"under an ACCESS EXCLUSIVE lock."
                ),
                mitigation=(
                    "On PG12+ widening is metadata-only; narrowing still "
                    "rewrites. Stage via new column + backfill + swap for "
                    "large tables."
                ),
                confidence="medium",
                severity="warning",
                model=model,
                field=name,
            )

    # ------------------------------------------------------------------
    # Rule 6: RunSQL without reverse_sql
    # ------------------------------------------------------------------
    @staticmethod
    def _lacks_reverse(call: ast.Call, name: str) -> bool:
        """True when ``reverse_sql`` / ``reverse_code`` is missing or ``None``.

        Django treats an explicit ``None`` exactly like a missing argument:
        ``reversible`` is ``reverse_sql is not None`` (``reverse_code`` for
        RunPython) and the backwards step raises ``NotImplementedError``.
        """
        reverse_node = _get_kwarg(call, name)
        if reverse_node is None:
            # A starred positional, e.g. ``RunSQL(sql, *rest)``, may carry it.
            return len(call.args) < 2
        return isinstance(reverse_node, ast.Constant) and reverse_node.value is None

    def _check_RunSQL(self, call: ast.Call) -> None:
        # positional args: (sql, reverse_sql=None, ...)
        if self._lacks_reverse(call, "reverse_sql"):
            self._add(
                call,
                "RunSQL",
                rule="runsql_no_reverse",
                description=(
                    "RunSQL without reverse_sql cannot be rolled back; "
                    "migrate zero-back will fail."
                ),
                mitigation=(
                    "Pass reverse_sql=... (or migrations.RunSQL.noop if the "
                    "operation is genuinely irreversible) so the migration "
                    "is reversible in CI/rollback."
                ),
                confidence="medium",
                severity="warning",
            )

    # ------------------------------------------------------------------
    # Rule: RunPython without reverse_code
    # ------------------------------------------------------------------
    def _check_RunPython(self, call: ast.Call) -> None:
        # Signature: RunPython(code, reverse_code=None, ...). A data
        # migration without a reverse makes ``migrate <app> zero`` /
        # rollback deploys fail at exactly the wrong moment.
        if self._lacks_reverse(call, "reverse_code"):
            self._add(
                call,
                "RunPython",
                rule="runpython_no_reverse",
                description=(
                    "RunPython without reverse_code cannot be rolled back; "
                    "migrating backwards past this data migration will fail."
                ),
                mitigation=(
                    "Pass reverse_code=migrations.RunPython.noop when the "
                    "forward step is safe to leave in place, or a real "
                    "inverse function when it is not."
                ),
                confidence="medium",
                severity="warning",
            )

    # ------------------------------------------------------------------
    # Rule: AlterUniqueTogether on a populated table
    # ------------------------------------------------------------------
    def _check_AlterUniqueTogether(self, call: ast.Call) -> None:
        if not self._table_likely_non_empty(_kwarg_literal(call, "name")):
            return
        # Removing the constraint is safe. Django's MigrationWriter emits the
        # cleared form as ``unique_together=set()`` (a Call node), hand-written
        # migrations use ``[]`` / ``()`` / ``{}`` literals — accept all four.
        ut_node = _get_kwarg(call, "unique_together")
        if isinstance(ut_node, (ast.Set, ast.List, ast.Tuple)) and not ut_node.elts:
            return
        if (
            isinstance(ut_node, ast.Call)
            and isinstance(ut_node.func, ast.Name)
            and ut_node.func.id == "set"
            and not ut_node.args
            and not ut_node.keywords
        ):
            return
        model = _kwarg_literal(call, "name")
        self._add(
            call,
            "AlterUniqueTogether",
            rule="alter_unique_together_lock",
            description=(
                f"AlterUniqueTogether on '{model}' builds and validates a "
                f"unique index under an ACCESS EXCLUSIVE lock; existing "
                f"duplicate rows make the migration fail mid-deploy."
            ),
            mitigation=(
                "Deduplicate rows first, then prefer "
                "AddConstraint(UniqueConstraint) — on Postgres create the "
                "unique index CONCURRENTLY (RunSQL + SeparateDatabaseAndState) "
                "for large tables. unique_together is soft-deprecated in "
                "favour of UniqueConstraint."
            ),
            confidence="medium",
            severity="warning",
            model=model,
        )

    # ------------------------------------------------------------------
    # Rule: AlterIndexTogether is removed in Django 5.1
    # ------------------------------------------------------------------
    def _check_AlterIndexTogether(self, call: ast.Call) -> None:
        model = _kwarg_literal(call, "name")
        self._add(
            call,
            "AlterIndexTogether",
            rule="alter_index_together_deprecated",
            description=(
                f"AlterIndexTogether on '{model}' uses index_together, "
                f"deprecated since Django 4.2 and removed in 5.1 — this "
                f"migration will not run on modern Django."
            ),
            mitigation=(
                "Squash or rewrite the operation as Meta.indexes with "
                "AddIndex / RenameIndex (see the Django 4.2 release notes "
                "migration path)."
            ),
            confidence="high",
            severity="info",
            model=model,
        )

    # ------------------------------------------------------------------
    # No-op stubs so dispatch never AttributeErrors on known ops.
    # CreateModel introduces a brand-new (empty) table, and
    # AddIndexConcurrently / RemoveIndex are the *safe* variants — none of
    # them warrants a finding.
    # ------------------------------------------------------------------
    def _check_CreateModel(self, call: ast.Call) -> None:
        return

    def _check_AddIndexConcurrently(self, call: ast.Call) -> None:
        return

    def _check_RemoveIndex(self, call: ast.Call) -> None:
        return


def _reintroduced_later(
    idx: int,
    finding: MigrationRisk,
    introduced: list[tuple[int, int, str, str | None]],
) -> bool:
    """True when a still-referenced finding is undone later in the history.

    ``remove_field_still_referenced`` / ``delete_model_still_referenced``
    compare a historical RemoveField / DeleteModel against today's models.py.
    The name is legitimately still there when a later operation brought it
    back: an AddField or a RenameField onto the same name, or a CreateModel
    of the same model, in the same file or any later migration of the app.
    """
    if finding.rule not in ("remove_field_still_referenced", "delete_model_still_referenced"):
        return False
    model = (finding.model or "").lower()
    here = (idx, finding.line_number)
    for i2, line2, m2, f2 in introduced:
        if (i2, line2) <= here or m2 != model:
            continue
        if finding.rule == "delete_model_still_referenced" and f2 is None:
            return True
        if finding.rule == "remove_field_still_referenced" and f2 in (None, finding.field):
            return True
    return False


def analyze_migration_risks(
    project_root: str,
    current_schema: dict[str, dict[str, set]] | None = None,
) -> list[MigrationRisk]:
    """Walk every ``<app>/migrations/*.py`` under ``project_root`` and return
    all flagged risks.

    :param project_root: workspace root to scan.
    :param current_schema: optional pre-built schema
        ``{app: {model_lower: {field_names}}}``. When ``None``, we call
        :func:`_build_current_schema` which invokes ``scan_workspace`` from
        :mod:`.parser`. Pass an empty dict to explicitly skip cross-reference
        rules.
    :returns: sorted list of :class:`MigrationRisk`.
    """
    findings: list[MigrationRisk] = []
    apps = _find_all_migration_apps(project_root)

    # Group by app so we know each migration's numeric index within its app.
    by_app: dict[str, list[tuple[Path, list[Path]]]] = {}
    configured_labels: set[str] = set()
    app_labels_by_package: dict[Path, str] = {}
    for directory_label, mig_dir in apps:
        configured = _configured_app_label(mig_dir.parent)
        app_label = configured or directory_label
        if configured:
            configured_labels.add(configured)
        app_labels_by_package[mig_dir.parent.resolve()] = app_label
        files = _iter_migration_files(mig_dir)
        by_app.setdefault(app_label, []).append((mig_dir, files))

    if current_schema is None:
        current_schema = _build_current_schema(
            project_root, app_labels_by_package=app_labels_by_package
        )

    for app_label, dirs in by_app.items():
        # Flatten + dedupe by filename (mono-repos may vendor the same app).
        seen: set = set()
        candidates: list[Path] = []
        for _mig_dir, files in dirs:
            for f in files:
                if f.name in seen:
                    continue
                seen.add(f.name)
                candidates.append(f)

        # Parse once: replay order needs the trees, and a module without a
        # `Migration` class is not a migration at all. Dropping those here
        # keeps them from taking a migration index — the risky-operation
        # heuristic treats index 0 as "the table is still empty", so a helper
        # module sorted first used to hide every finding behind it. The order
        # itself is Django's: dependencies first, the numeric prefix only
        # breaks ties.
        trees: list[tuple[Path, ast.Module]] = []
        unreadable = False
        for path in candidates:
            tree = _read_migration_tree(path)
            if tree is None:
                unreadable = True
            elif _find_migration_class(tree) is not None:
                trees.append((path, tree))
        has_configured_label = app_label in configured_labels
        ordered = _replay_order(trees, app_label=app_label, infer_label=not has_configured_label)
        ordered_files = [path for path, _tree in ordered]
        parsed = [m for m in (_describe_migration(p, t) for p, t in ordered) if m]
        effective_label = (
            app_label
            if has_configured_label
            else _resolve_app_label({m["name"]: m["dependencies"] for m in parsed}, app_label)
        )
        deps_unknown = unreadable or any(m.get("dependencies_unknown") for m in parsed)
        known_migrations = {m["name"] for m in parsed}
        # Missing/opaque migrations and replacement histories cannot safely
        # share lengths. Only operations within the same file share knowledge.
        complete_history = (
            bool(effective_label)
            and not deps_unknown
            and not any(m.get("replaces") for m in parsed)
            and all(
                app != effective_label or name in known_migrations
                for migration in parsed
                for app, name in migration["dependencies"]
            )
        )

        app_findings: list[tuple[int, MigrationRisk]] = []
        # (migration index, line, model, field-or-None) for every operation in
        # the app that brings a name (back) into existence.
        introduced: list[tuple[int, int, str, str | None]] = []
        seen_data_op = False
        field_lengths: dict[tuple[str, str], int] = {}
        for idx, (path, tree) in enumerate(ordered):
            analyzer = MigrationRiskAnalyzer(
                file_path=path,
                app=app_label,
                migration_name=path.stem,
                migration_index=idx,
                current_schema=current_schema,
                earlier_data_ops=seen_data_op,
                field_lengths=field_lengths if complete_history else None,
            )
            app_findings.extend((idx, f) for f in analyzer.analyze())
            introduced.extend((idx, line, m, fl) for line, m, fl in analyzer.introduced)
            # Accumulate after analyzing: only earlier migrations count.
            seen_data_op = seen_data_op or _tree_has_data_op(tree)
        findings.extend(
            f for idx, f in app_findings if not _reintroduced_later(idx, f, introduced)
        )

        # Graph-level rule, so it lives here rather than in the per-file
        # analyzer: Django refuses to run an app whose migration graph has more
        # than one leaf, with "Conflicting migrations detected; multiple leaf
        # nodes in the migration graph". It happens whenever two branches each
        # add a migration on the same parent and both get merged.
        #
        # Catching it statically is the point: `makemigrations --merge` only
        # reports this once you have a working settings module and database,
        # which is exactly what nobody has on a fresh clone or in a CI job that
        # has not booted Django yet.
        if len(parsed) > 1:
            # If the label comes from the directory name, try to recover the
            # configured label from dependencies. Using the wrong label would
            # treat in-app dependencies as foreign edges and produce extra leaves.
            #
            # Same reasoning when a migration computes its `dependencies`
            # (`dependencies = get_dependencies()`): we read them as `[]`, so
            # its parent looks like a leaf. We cannot tell the graph's shape,
            # so stay silent for the app. A file that does not parse (e.g.
            # Python 3.14 syntax on an older interpreter) leaves the same hole.
            leaves = (
                _compute_roots_leaves_cross(
                    _collapse_squashed(parsed, effective_label), effective_label
                )[1]
                if effective_label and not deps_unknown
                else []
            )
            if len(leaves) > 1:
                by_name = {p.stem: p for p in ordered_files}
                others = sorted(leaves)
                for leaf in others:
                    rest = [n for n in others if n != leaf]
                    leaf_path = by_name.get(leaf)
                    findings.append(
                        MigrationRisk(
                            file_path=str(leaf_path) if leaf_path else "",
                            line_number=1,
                            app=app_label,
                            migration=leaf,
                            operation="(migration graph)",
                            model=None,
                            field=None,
                            rule="conflicting_migration_leaves",
                            description=(
                                f"App '{app_label}' has {len(others)} leaf migrations "
                                f"({', '.join(others)}). Django will refuse to migrate "
                                f"this app: 'Conflicting migrations detected; multiple "
                                f"leaf nodes in the migration graph'. This one conflicts "
                                f"with {', '.join(rest)}."
                            ),
                            mitigation=(
                                "Run `python manage.py makemigrations --merge` to "
                                "generate a merge migration that depends on every leaf. "
                                "If the branches touched the same table, review the "
                                "merged result by hand before applying it."
                            ),
                            confidence="high",
                            severity="critical",
                        )
                    )

    # Deterministic order for consumers (formatters, CI diff, tests).
    severity_order = {"critical": 0, "warning": 1, "info": 2}
    findings.sort(
        key=lambda r: (
            severity_order.get(r.severity, 99),
            r.app,
            r.migration,
            r.line_number,
            r.rule,
        )
    )
    return findings
