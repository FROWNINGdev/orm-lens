"""Schema drift — do the migrations still describe the models?

Django answers this with ``makemigrations --check``, which needs a working
settings module, an importable app registry, and every third-party dependency
installed. On a cold clone, a broken venv, or a CI job that deliberately does
not boot the project, that answer is unavailable exactly when it would be
cheapest to act on.

This module answers it from source. It replays each app's migrations in order
— ``CreateModel``, ``AddField``, ``RemoveField``, ``RenameField``,
``DeleteModel``, ``RenameModel`` — into the set of fields the migrations
believe each model has, then compares that against what ``models.py`` actually
declares.

Two kinds of drift come out, and they fail in opposite directions:

* **A field in models.py with no migration.** Someone edited a model and
  forgot ``makemigrations``. Deploy and the column is missing under a model
  that expects it — an error at runtime, on the first query that touches it.
* **A field in the migrations that no model declares.** The column exists and
  nothing reads it. Usually harmless, occasionally a half-finished removal
  still holding a ``NOT NULL`` constraint.

Being static, this cannot see what Django computes at import time — abstract
bases resolved through metaclasses, fields injected by third-party mixins,
swappable models. Those surface as drift that is not real, which is why the
report separates the two directions and never blocks on the "extra in
migrations" side alone.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Union

from .migrations_parser import (
    OPERATION_ARGS,
    _build_current_schema,
    _configured_app_label,
    _find_all_migration_apps,
    _find_migration_class,
    _iter_migration_files,
    _literal_or_none,
    _read_migration_tree,
    _replay_order,
)
from .parser import _dotted_name, _join_module, _module_files

# Operations that change which fields a model has. AlterField is absent on
# purpose: it changes a column's type or options, never the field's existence,
# so it cannot produce drift in the sense measured here.
_STRUCTURAL_OPS = frozenset(
    {
        "CreateModel",
        "DeleteModel",
        "RenameModel",
        "AddField",
        "RemoveField",
        "RenameField",
    }
)

# Django's argument order per operation (#303), shared with migration-risk.
_POSITIONAL = OPERATION_ARGS

# Django adds these itself unless told otherwise, so a migration that omits
# them is not drift.
_IMPLICIT_FIELDS = frozenset({"id"})

#: On every model django-simple-history generates for ``HistoricalRecords()``.
_HISTORY_FIELDS = frozenset({"history_id", "history_date", "history_type"})


@dataclass
class ModelDrift:
    """One model whose migrations and declaration disagree."""

    app: str
    model: str
    missing_in_migrations: list[str] = field(default_factory=list)
    """Declared in models.py, never migrated — the dangerous direction."""
    missing_in_models: list[str] = field(default_factory=list)
    """Migrated, but no longer declared."""
    only_in_models: bool = False
    """The model has no CreateModel anywhere."""
    only_in_migrations: bool = False
    """The migrations create it; models.py does not declare it."""

    @property
    def label(self) -> str:
        return f"{self.app}.{self.model}"

    @property
    def is_blocking(self) -> bool:
        """Only the "code expects a column that will not exist" direction.

        Extra columns are noise far more often than they are bugs, and static
        analysis cannot see mixin-injected fields — failing a build on those
        would train people to pass ``--exit-zero`` forever.
        """
        return bool(self.missing_in_migrations) or self.only_in_models

    def to_dict(self) -> dict[str, Any]:
        return {
            "app": self.app,
            "model": self.model,
            "missingInMigrations": sorted(self.missing_in_migrations),
            "missingInModels": sorted(self.missing_in_models),
            "onlyInModels": self.only_in_models,
            "onlyInMigrations": self.only_in_migrations,
            "blocking": self.is_blocking,
        }


@dataclass
class DriftReport:
    drifted: list[ModelDrift] = field(default_factory=list)
    apps_scanned: int = 0
    migrations_replayed: int = 0

    @property
    def blocking_count(self) -> int:
        return sum(1 for d in self.drifted if d.is_blocking)

    def to_dict(self) -> dict[str, Any]:
        return {
            "drifted": [d.to_dict() for d in self.drifted],
            "summary": {
                "apps": self.apps_scanned,
                "migrations": self.migrations_replayed,
                "drifted": len(self.drifted),
                "blocking": self.blocking_count,
            },
        }


def _op_name(call: ast.Call) -> str | None:
    """``migrations.AddField(...)`` → ``AddField``."""
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _overrides_operation_state(node: ast.ClassDef) -> bool:
    """Whether this class replaces ``state_forwards`` or ``__init__``.

    Class-body ``if`` branches use the same constant rules as the module
    walk. A method that sits in a branch that does not run is not the
    method the class has, so the operation can still be replayed. A branch
    that may run counts: the class is not known to keep Django's behaviour.
    """
    names = {"__init__", "state_forwards"}
    for stmt in _executed_statements(node.body, uncertain=True):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name in names:
            return True
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
        else:
            continue
        if any(
            isinstance(part, ast.Name) and isinstance(part.ctx, ast.Store) and part.id in names
            for target in targets
            for part in ast.walk(target)
        ):
            return True
    return False


@dataclass(frozen=True)
class _Imported:
    """A name bound by an import, not yet resolved to an operation.

    ``name`` is ``None`` when the binding is a module (``import helpers.ops``
    or ``import helpers.ops as ops``) rather than a class.
    """

    module: str
    name: str | None


# Module-level aliases are evaluated at import. ``str | None`` is a
# TypeError on Python 3.9, which this package still supports. Annotations
# under ``from __future__ import annotations`` (including ``_Imported.name``)
# are stored as strings and are not evaluated.
_OpBinding = Union[str, None, _Imported]
_OpMap = dict[str, _OpBinding]
_ImportMap = dict[str, tuple[str, Optional[str]]]

# A name a partially initialized module has not bound. Distinct from a
# stored None, which means the name is bound and is not structural.
_UNBOUND: Any = object()

def _django_migration_module(module: str) -> bool:
    """True for ``django.db.migrations`` and the modules under it."""
    return module == "django.db.migrations" or module.startswith("django.db.migrations.")


def _bound_django_migrations(ops: _OpMap, name: str) -> bool:
    """Whether ``name`` currently refers to the ``django.db.migrations`` module.

    ``from django.db import migrations`` and
    ``import django.db.migrations as migrations`` both do. Another module
    imported under the same spelling does not.
    """
    binding = ops.get(name)
    if not isinstance(binding, _Imported) or binding.module.startswith("."):
        return False
    if binding.name is None:
        return binding.module == "django.db.migrations"
    return _join_module(binding.module, binding.name) == "django.db.migrations"


def _class_operation(node: ast.ClassDef, ops: _OpMap) -> _OpBinding:
    """The operation ``node`` subclasses, using the bindings already in force.

    A base that this module bound — including an import — is that binding.
    Only a name nothing here bound may be Django's operation of the same
    spelling. An imported ``AddField`` stays an import until it is resolved,
    so a no-op class of that name is not replayed on the spelling alone.

    ``class Op(migrations.AddField)`` is Django's operation when that name is
    bound to ``django.db.migrations``, whatever the name is spelled. The same
    attribute on another imported module is that module's class: a subclass
    that does not override state stays structural, and one that does is
    excluded when the import is resolved.
    """
    if not (
        len(node.bases) == 1
        and not node.decorator_list
        and not node.keywords
        and not _overrides_operation_state(node)
    ):
        return None
    base = node.bases[0]
    if isinstance(base, ast.Name):
        if base.id in ops:
            return ops[base.id]
        return base.id if base.id in _STRUCTURAL_OPS else None
    if not (
        isinstance(base, ast.Attribute)
        and isinstance(base.value, ast.Name)
        and base.attr in _STRUCTURAL_OPS
    ):
        return None
    return _module_attribute(ops, base.value.id, base.attr)


def _module_attribute(ops: _OpMap, name: str, attr: str) -> _OpBinding:
    """``name.attr`` where ``name`` is an imported module, else ``None``."""
    if _bound_django_migrations(ops, name):
        return attr
    receiver = ops.get(name)
    if not isinstance(receiver, _Imported):
        return None
    module = receiver.module
    if receiver.name is not None:
        module = _join_module(module, receiver.name)
    return _Imported(module, attr)


def _django_operation_alias(node: ast.stmt, ops: _OpMap) -> _OpBinding:
    """``AddField = migrations.AddField`` as that operation, else None.

    A plain assignment of one or more names to Django's operation, or to a
    name already bound to it, keeps replaying. The receiver counts when it is
    bound to ``django.db.migrations``, including ``migrations`` imported as
    ``dm``. The same attribute of a project module is that module's class and
    is resolved like an import. An assignment from an import keeps it, so
    ``AddField = DjangoAddField`` still resolves, and a target that is not
    structural stays excluded. A function and every other assignment are not
    that alias.
    """
    if isinstance(node, ast.Assign):
        targets: list[ast.expr] = list(node.targets)
        value = node.value
    elif isinstance(node, ast.AnnAssign) and node.value is not None:
        targets = [node.target]
        value = node.value
    else:
        return None
    if not targets or not all(isinstance(target, ast.Name) for target in targets):
        return None
    if (
        isinstance(value, ast.Attribute)
        and isinstance(value.value, ast.Name)
        and value.attr in _STRUCTURAL_OPS
    ):
        return _module_attribute(ops, value.value.id, value.attr)
    if (
        ops.get("django") == _Imported("django", None)
        and _dotted_name(value) == "django.db.migrations"
    ):
        # ``import django.db.migrations`` and then a shorter name for it.
        return _Imported("django.db.migrations", None)
    if isinstance(value, ast.Name):
        bound = ops.get(value.id)
        if isinstance(bound, str) and bound in _STRUCTURAL_OPS:
            return bound
        # ``AddField = DjangoAddField`` after importing Django's operation
        # under the other name. A nonstructural import stays an import and
        # resolves to nothing later.
        if isinstance(bound, _Imported):
            return bound
    return None


def _bind_statement(node: ast.stmt, ops: _OpMap, imports: _ImportMap) -> None:
    """Record what one executed statement does to ``ops`` and ``imports``.

    A class replaces any earlier binding of its name. A function or
    assignment does too, the first time included, and stays in ``ops`` as
    not structural so another module cannot supply the name and a structural
    spelling is not replayed in its place. A plain assignment of Django's
    own operation (``AddField = migrations.AddField``), or of an imported
    operation, keeps that operation.
    An import becomes the binding: Django's operation and a project class
    are resolved later, and a name that is not structural is not put back.
    """
    if isinstance(node, ast.ClassDef):
        imports.pop(node.name, None)
        ops[node.name] = _class_operation(node, ops)
        return
    operation = _django_operation_alias(node, ops)
    for name in _rebound_names(node):
        imports.pop(name, None)
        ops[name] = operation
    if isinstance(node, ast.ImportFrom):
        module = "." * node.level + (node.module or "")
        for alias in node.names:
            if alias.name == "*":
                continue
            local = alias.asname or alias.name
            ops[local] = _Imported(module, alias.name)
            imports[local] = (module, alias.name)
    elif isinstance(node, ast.Import):
        for alias in node.names:
            if alias.asname:
                ops[alias.asname] = _Imported(alias.name, None)
                imports[alias.asname] = (alias.name, None)
            else:
                head = alias.name.split(".")[0]
                ops[head] = _Imported(head, None)
                imports[head] = (head, None)


def _body_contains(body: list[ast.stmt], stop: ast.stmt) -> bool:
    """Whether ``stop`` is a statement in ``body`` or nested in a class or ``if``."""
    for node in body:
        if node is stop:
            return True
        nested: list[ast.stmt] = []
        if isinstance(node, ast.ClassDef):
            nested = node.body
        elif isinstance(node, ast.If):
            nested = [*node.body, *node.orelse]
        if nested and _body_contains(nested, stop):
            return True
    return False


def _bindings_in(
    body: list[ast.stmt],
    stop: ast.stmt | None,
    ops: _OpMap,
    imports: _ImportMap,
    module: tuple[_OpMap, _ImportMap] | None = None,
) -> bool | None:
    """Walk ``body`` until ``stop``, updating the maps.

    ``True`` when ``stop`` was reached on a path that runs. ``None`` when
    ``stop`` sits in a constant-false branch: that statement never runs, and
    the caller skips it. ``False`` when ``stop`` is in a block this walk does
    not model (a non-constant condition, a loop, ``try``); the maps then hold
    what the executed statements bound. ``stop`` inside a class is resolved
    against the bindings in force when that class body runs: the module so
    far, then the class body up to the statement. The class's own name is not
    bound yet. A class nested in another one does not see the names of the
    enclosing class: ``module`` holds what it does see. ``stop is None`` reads
    the whole body and does not enter classes.
    """
    if stop is not None and _known_unreachable(body, stop):
        return None
    for node in _executed_statements(body):
        if stop is not None and node is stop:
            return True
        if stop is not None and isinstance(node, ast.ClassDef) and _body_contains(node.body, stop):
            visible = module or (dict(ops), dict(imports))
            nested_ops, nested_imports = dict(visible[0]), dict(visible[1])
            reached = _bindings_in(node.body, stop, nested_ops, nested_imports, visible)
            if reached is None:
                return None
            if reached:
                ops.clear()
                ops.update(nested_ops)
                imports.clear()
                imports.update(nested_imports)
                return True
        _bind_statement(node, ops, imports)
    return False


def _local_structural_ops(tree: ast.Module) -> _OpMap:
    """Final bindings of a helper module: what an import of it receives.

    Read in source order, and only through blocks that run at import. A later
    function or assignment replaces the class, so the name is no longer
    structural: ``class Op(AddField)`` followed by ``def Op(...)`` exports the
    function. A later import replaces it with that import. Django's own
    operation resolves directly; a project import is resolved by the lookup,
    and a replacement that is not structural stays excluded.
    """
    ops: _OpMap = {}
    _bindings_in(tree.body, None, ops, {})
    return ops


def _bindings_before(tree: ast.Module, stop: ast.stmt) -> tuple[_OpMap, _ImportMap] | None:
    """Bindings in force just before ``stop`` runs, or ``None`` if it never does.

    ``None`` means ``stop`` is in a branch a constant condition skips
    (``if False``), so there is no snapshot from inside that branch. A block
    this walk does not model still returns the snapshot of what did run: for
    the whole module, its final bindings.

    A migration builds ``operations`` where it is written. A function placed
    below that list rebinds the name too late to change the instance the list
    already holds; one placed above it is what the call runs.
    """
    ops: _OpMap = {}
    imports: _ImportMap = {}
    if _bindings_in(tree.body, stop, ops, imports) is None:
        return None
    return ops, imports


def _module_bindings(tree: ast.Module) -> tuple[_OpMap, _ImportMap]:
    """Bindings left by the statements that run when the module is imported."""
    ops: _OpMap = {}
    imports: _ImportMap = {}
    _bindings_in(tree.body, None, ops, imports)
    return ops, imports


def _rebound_names(node: ast.stmt) -> list[str]:
    """Names a module-level statement binds other than by import."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, ast.AnnAssign):
        # ``name: type`` alone keeps whatever the name was bound to.
        if node.value is None:
            return []
        targets = [node.target]
    elif isinstance(node, ast.AugAssign):
        targets = [node.target]
    else:
        return []
    # ``a, b = ...`` and ``[a, *b] = ...`` bind every name in the target;
    # ``x.attr = ...`` and ``x[0] = ...`` bind none.
    names: list[str] = []
    stack: list[ast.expr] = list(targets)
    while stack:
        target = stack.pop()
        if isinstance(target, ast.Name):
            names.append(target.id)
        elif isinstance(target, (ast.Tuple, ast.List)):
            stack.extend(target.elts)
        elif isinstance(target, ast.Starred):
            stack.append(target.value)
    return names


def _constant_truth(node: ast.expr) -> bool | None:
    """The bool a constant condition folds to, ``not`` of one included."""
    negated = False
    while isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        node, negated = node.operand, not negated
    return bool(node.value) != negated if isinstance(node, ast.Constant) else None


def _executed_statements(body: list[ast.stmt], uncertain: bool = False) -> list[ast.stmt]:
    """Statements that run when the module is imported.

    ``if True`` runs its body and ``if False`` runs its else, including an
    elif nested there, so an import in that branch binds the name. A
    condition that is not a constant is skipped: the import or assignment
    inside it might not run, and treating it as the binding would hide the
    one that does. ``uncertain`` includes both of its branches instead.
    """
    out: list[ast.stmt] = []
    for node in body:
        if isinstance(node, ast.If):
            truth = _constant_truth(node.test)
            if truth is not None:
                branch = node.body if truth else node.orelse
                out.extend(_executed_statements(branch, uncertain))
            elif uncertain:
                out.extend(_executed_statements([*node.body, *node.orelse], uncertain))
            continue
        out.append(node)
    return out


def _child_bodies(node: ast.AST) -> list[list[ast.stmt]]:
    """Statement lists nested in ``node``, other than an ``if``'s branches."""
    if isinstance(
        node,
        (
            ast.ClassDef,
            ast.FunctionDef,
            ast.AsyncFunctionDef,
            ast.For,
            ast.AsyncFor,
            ast.While,
            ast.With,
            ast.AsyncWith,
        ),
    ):
        return [node.body]
    if isinstance(node, ast.Try):
        return [node.body, node.orelse, node.finalbody, *[handler.body for handler in node.handlers]]
    return []


def _contains_stmt(body: list[ast.stmt], stop: ast.stmt) -> bool:
    """Whether ``stop`` is ``body`` or nested anywhere under it."""
    for node in body:
        if node is stop:
            return True
        if isinstance(node, ast.If):
            if _contains_stmt(node.body, stop) or _contains_stmt(node.orelse, stop):
                return True
        elif any(_contains_stmt(inner, stop) for inner in _child_bodies(node)):
            return True
    return False


def _known_unreachable(body: list[ast.stmt], stop: ast.stmt) -> bool:
    """Whether ``stop`` sits in a branch ``_constant_truth`` says does not run.

    A non-constant condition is not known-dead: the statement may still run,
    and the caller keeps the snapshot of the branch that did.
    """
    for node in body:
        if node is stop:
            return False
        if isinstance(node, ast.If):
            truth = _constant_truth(node.test)
            branches = ((node.body, truth is False), (node.orelse, truth is True))
            if truth is None:
                branches = ((node.body, False), (node.orelse, False))
            for branch, dead in branches:
                if dead and _contains_stmt(branch, stop):
                    return True
                if not dead and _known_unreachable(branch, stop):
                    return True
            continue
        for inner in _child_bodies(node):
            if _known_unreachable(inner, stop):
                return True
    return False


def _imported_class(
    func: ast.expr, imports: dict[str, tuple[str, str | None]]
) -> tuple[str, str] | None:
    """``(module, class_name)`` for an operation called through an import.

    ``AddFieldIfMissing(...)`` after ``from helpers.ops import
    AddFieldIfMissing``, ``helpers.ops.AddFieldIfMissing(...)`` after ``import
    helpers.ops``, and ``ops.AddFieldIfMissing(...)`` after ``import
    helpers.ops as ops`` or ``from helpers import ops`` all give
    ``("helpers.ops", "AddFieldIfMissing")``. ``None`` when the callee does not
    start with an imported name.
    """
    attrs: list[str] = []
    node = func
    while isinstance(node, ast.Attribute):
        attrs.insert(0, node.attr)
        node = node.value
    if not isinstance(node, ast.Name) or node.id not in imports:
        return None
    module, imported = imports[node.id]
    if not attrs:
        # Calling a name bound by ``import x`` would call a module.
        return (module, imported) if imported is not None else None
    if imported is not None:
        # ``from helpers import ops`` binds the submodule ``helpers.ops``.
        module = _join_module(module, imported)
    *submodules, name = attrs
    for part in submodules:
        module = _join_module(module, part)
    return module, name


def _names_bound_by(node: ast.stmt) -> list[str]:
    """Names ``node`` binds in the module or class namespace."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.ImportFrom):
        return [alias.asname or alias.name for alias in node.names if alias.name != "*"]
    if isinstance(node, ast.Import):
        return [alias.asname or alias.name.split(".")[0] for alias in node.names]
    return _rebound_names(node)


def _statement_binds(node: ast.stmt, name: str) -> bool:
    """Whether ``node`` binds ``name`` in the module namespace."""
    return name in _names_bound_by(node)


def _established_binding(tree: ast.Module | None, name: str) -> Any:
    """The binding of ``name`` just before the statement that binds it last.

    A circular import reads the module while that statement is still running,
    so it sees this earlier binding. ``_UNBOUND`` when nothing has bound the
    name yet — not the same as a stored None, which is a nonstructural binding.
    """
    if tree is None:
        return _UNBOUND
    ops: _OpMap = {}
    imports: _ImportMap = {}
    prior: Any = _UNBOUND
    for stmt in _executed_statements(tree.body):
        if _statement_binds(stmt, name):
            prior = ops.get(name, _UNBOUND)
        _bind_statement(stmt, ops, imports)
    return prior


def _import_statement(tree: ast.Module, module: str, name: str | None) -> ast.stmt | None:
    """The executed ``from module import name`` in ``tree``, if there is one."""
    for stmt in _executed_statements(tree.body):
        if not isinstance(stmt, ast.ImportFrom):
            continue
        spelled = "." * stmt.level + (stmt.module or "")
        if spelled != module:
            continue
        if name is None or any(alias.name == name for alias in stmt.names):
            return stmt
    return None


class _HelperModules:
    """Operation subclasses defined in the modules migrations import (#463).

    A migration can call a subclass of a structural operation that lives in a
    helper module, such as PostHog's ``AddFieldIfMissing(migrations.AddField)``.
    The module is found the way the parser follows imports, parsed without
    being run, and read with the same rules as a class defined in the
    migration itself, so a subclass that overrides ``state_forwards()`` or
    ``__init__()`` is still skipped. Only files that resolve inside ``root``
    are read, each at most once for the lifetime of this object (one drift
    run). A module that cannot be found or parsed leaves the operation
    ignored: nothing is guessed from the class name.
    """

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self._ops: dict[Path, _OpMap | None] = {}
        self._trees: dict[Path, ast.Module | None] = {}
        # Files whose import bindings are in the middle of being resolved.
        # A back edge into one of them sees the binding already executed,
        # not the import that has not finished.
        self._initializing: set[Path] = set()
        # ``(file, module, imported name)`` for the import each initializing
        # file is currently executing. A back edge reads bindings from before
        # that statement. The innermost suspension is last.
        self._suspending: list[tuple[Path, str, str | None]] = []
        # ``(operation, bound)``. ``bound`` is true when one or more project
        # modules bind the name, including a class that is not structural.
        # Keyed by the import spelling and the importing file's directory.
        self._found: dict[tuple[str, str, Path], tuple[str | None, bool]] = {}
        # Completed exports, keyed by the resolved defining file and the name
        # it binds. Two spellings of one export share this. A partial read is
        # not written here, so the finished module can still export a
        # different object under the same name.
        self._exports: dict[tuple[Path, str], tuple[str | None, bool]] = {}
        # Lookups currently being resolved. A re-export cycle uses the
        # binding already executed, or stays unresolved when nothing has
        # bound the name, and is not cached over the outer result.
        self._resolving: set[tuple[str, str, Path]] = set()
        # Cycle keys whose established binding is already being resolved.
        self._unwinding: set[tuple[str, str, Path]] = set()

    def _module_ops(self, path: Path) -> _OpMap | None:
        if path in self._ops:
            return self._ops[path]
        if not path.is_file():
            # Most candidates do not exist; the miss is cached like a hit,
            # before paying for ``resolve()`` (see ``_WorkspaceResolver.load``).
            self._ops[path] = None
            return None
        # A symlink can lead outside the project: read the file it resolves
        # to, only when that is inside the root, and cache by that path so two
        # links to one file parse it once.
        resolved = path.resolve()
        if resolved not in self._ops:
            if resolved != self.root and self.root not in resolved.parents:
                self._ops[resolved] = None
                self._trees[resolved] = None
            else:
                tree = _read_migration_tree(resolved)
                self._trees[resolved] = tree
                self._ops[resolved] = None if tree is None else _local_structural_ops(tree)
        self._ops[path] = self._ops[resolved]
        return self._ops[path]

    def prime_imports(self, tree: ast.Module, from_file: Path) -> None:
        """Resolve project imports in the order ``tree`` executes them.

        Replay then reads calls from the operations list, which may name a
        later import first. For two helpers that import each other, that
        order caches the back edge before the class the earlier import
        captured. Python bound the names when the imports ran.
        """
        _ops, imports = _module_bindings(tree)
        for module, imported in imports.values():
            if imported is None or _django_migration_module(module):
                continue
            if module == "django" or module.startswith("django."):
                continue
            self.operation(module, imported, from_file)

    def operation(self, module: str, name: str, from_file: Path) -> str | None:
        """The structural operation that ``name`` in ``module`` subclasses.

        ``module`` is spelled as ``from_file`` imports it, relative or
        absolute. ``None`` when no module inside the root defines ``name``,
        more than one does, or the one that does is not a structural
        operation by ``_local_structural_ops``'s rules.
        """
        return self._lookup(module, name, from_file)[0]

    def binds(self, module: str, name: str, from_file: Path) -> bool:
        """Whether a module inside the root binds ``name``.

        True for one binding and for several. Several are not Django's own
        operation of that name, so the caller must not fall back to it.
        """
        return self._lookup(module, name, from_file)[1]

    def _lookup(self, module: str, name: str, from_file: Path) -> tuple[str | None, bool]:
        """``(operation, bound)`` for ``name`` imported as ``module``.

        Cached by the resolved directory of ``from_file``. A symlinked
        migration shares a lexical folder with a sibling, but a relative
        import such as ``..ops`` follows the real directory, and the two
        must not share an answer. Files in one real directory do: they see
        the same modules.

        An absolute import is tried from every directory between the file
        and the root. When more than one of those binds ``name``, the
        operation stays unresolved. The nearer file is not the one Python
        loads when the import root is further out. Two paths that resolve
        to the same file count once, so a helper package linked into the
        app is not ambiguous; two different files still are.
        """
        resolved = from_file.resolve()
        key = (module, name, resolved.parent)
        if key in self._resolving:
            # The same spelling is already on the stack. The module that
            # suspended may have bound the name before that import. A cycle
            # with nothing bound yet stays unresolved.
            return self._established_on_cycle(key, module, name, resolved)
        # A hit for the module that is still initializing may be the other
        # side of that import. The binding seen mid-import and the export
        # that module has once it finishes must not share an entry.
        # Initialization of some other file must not bypass the cache: a
        # completed export, such as the class a circular import captured,
        # stays the answer for a later import of the same name.
        if key in self._found and not self._imports_initializing(module, name, resolved):
            return self._found[key]
        self._resolving.add(key)
        try:
            matches: list[str | None] = []
            seen: set[Path] = set()
            partial = False
            for candidate in _module_files(module, str(resolved), self.root):
                ops = self._module_ops(candidate)
                if ops is None or name not in ops:
                    continue
                real = candidate.resolve()
                if real in seen:
                    continue
                seen.add(real)
                if real in self._initializing:
                    # The import that suspended this module is still running.
                    # Python sees the bindings from before that statement,
                    # including a class that a later assignment replaces.
                    # That partial read is not the file's completed export.
                    # A name nothing has bound yet stays unresolved.
                    partial = True
                    established = self._binding_at_suspension(real, name)
                    if established is _UNBOUND:
                        matches.append(None)
                        continue
                    matches.append(self._stored_operation(established, real))
                    continue
                # The file has finished. Its export is fixed, whichever
                # spelling the next import uses to reach this file.
                completed = self._exports.get((real, name))
                if completed is None:
                    completed = (self._stored_operation(ops[name], real), True)
                    self._exports[(real, name)] = completed
                matches.append(completed[0])
            # One binding is that module's operation. None means nothing
            # defines the name; several stay unresolved, since a nearer file
            # is not the one Python loads from the import root.
            found = (matches[0], True) if len(matches) == 1 else (None, bool(matches))
            if not partial:
                self._found[key] = found
            return found
        finally:
            self._resolving.discard(key)

    def _established_on_cycle(
        self, key: tuple[str, str, Path], module: str, name: str, from_file: Path
    ) -> tuple[str | None, bool]:
        """The binding a repeated lookup of ``key`` can already see.

        ``(None, True)`` when the cycle has not bound the name: the caller
        must not fall back to Django's operation of that spelling.
        """
        if key in self._unwinding:
            return (None, True)
        defining = {
            candidate.resolve()
            for candidate in _module_files(module, str(from_file), self.root)
            if name in (self._module_ops(candidate) or {})
        }
        # Two files that define the name are as ambiguous here as in _lookup.
        origin = defining.pop() if len(defining) == 1 else None
        if origin is None or origin not in self._initializing:
            return (None, True)
        established = self._binding_at_suspension(origin, name)
        if established is _UNBOUND:
            return (None, True)
        self._unwinding.add(key)
        try:
            return (self._stored_operation(established, origin), True)
        finally:
            self._unwinding.discard(key)

    def _imports_initializing(self, module: str, name: str, from_file: Path) -> bool:
        """Whether this import names a file that is still initializing.

        A candidate that does not bind ``name`` is not the module being
        read. ``b/__init__.py`` sitting beside ``b.py`` must not discard a
        cached export of ``b.py``.
        """
        if not self._initializing:
            return False
        for candidate in _module_files(module, str(from_file), self.root):
            if candidate.resolve() not in self._initializing:
                continue
            ops = self._module_ops(candidate)
            if ops is not None and name in ops:
                return True
        return False

    def _binding_at_suspension(self, path: Path, name: str) -> Any:
        """The binding of ``name`` when ``path``'s current import suspended it.

        That is the binding already executed, not the last assignment in the
        file and not the export the file has after the import returns.
        ``_UNBOUND`` when nothing has bound the name yet.
        """
        tree = self._trees.get(path)
        module: str | None = None
        imported: str | None = None
        for token, mod, imp in reversed(self._suspending):
            if token == path:
                module, imported = mod, imp
                break
        if tree is None or module is None:
            return _established_binding(tree, name)
        stmt = _import_statement(tree, module, imported)
        if stmt is None:
            return _established_binding(tree, name)
        found = _bindings_before(tree, stmt)
        if found is None:
            return _UNBOUND
        return found[0].get(name, _UNBOUND)

    def _stored_operation(self, value: _OpBinding, from_file: Path) -> str | None:
        """Resolve one helper binding to a structural operation, or ``None``."""
        if isinstance(value, _Imported):
            return self._resolve_imported(value, from_file)
        return value

    def _resolve_imported(self, binding: _Imported, from_file: Path) -> str | None:
        """The operation an import binds. No fallback to the imported spelling.

        Django's own structural operations resolve directly. A project module
        goes through :meth:`operation`, with the same root limit and the same
        cycle cut. A missing module, an ambiguous one, or a class that is not
        structural stays unresolved: an imported base named ``AddField`` is
        not replayed just because of the name.
        """
        if binding.name is None:
            return None
        if _django_migration_module(binding.module):
            return binding.name if binding.name in _STRUCTURAL_OPS else None
        token = from_file.resolve()
        # A helper we have parsed is mid-import. A migration that subclasses
        # an imported base is not a partial module, so it is not tracked.
        # Re-entering a file that is already suspended must not drop it from
        # ``_initializing`` when the inner import returns.
        track = self._trees.get(token) is not None
        started = track and token not in self._initializing
        if track:
            self._initializing.add(token)
            self._suspending.append((token, binding.module, binding.name))
        try:
            return self.operation(binding.module, binding.name, from_file)
        finally:
            if track:
                self._suspending.pop()
                if started:
                    self._initializing.discard(token)


def _arg_node(call: ast.Call, op: str | None, name: str) -> ast.expr | None:
    """The AST node bound to ``name``, keyword or positional.

    Keywords win, matching Python: an explicit ``name=`` overrides any value
    that happens to sit in that position. Only then is the argument looked up
    by Django's declared order for ``op``.
    """
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    names = _POSITIONAL.get(op or "", ())
    if name in names:
        index = names.index(name)
        if index < len(call.args):
            return call.args[index]
    return None


def _arg(call: ast.Call, op: str | None, name: str) -> Any:
    node = _arg_node(call, op, name)
    return _literal_or_none(node) if node is not None else None


def _create_model_fields(call: ast.Call, op: str | None = None) -> list[str]:
    """Field names out of ``CreateModel(fields=[("title", ...), ...])``.

    The second element of each pair is a field *constructor call*, which
    ``ast.literal_eval`` cannot touch — so the names are read positionally
    rather than by evaluating the list. ``fields`` itself may be keyword or
    positional (#303).
    """
    node = _arg_node(call, op, "fields")
    if not isinstance(node, (ast.List, ast.Tuple)):
        return []
    names: list[str] = []
    for item in node.elts:
        if isinstance(item, (ast.Tuple, ast.List)) and item.elts:
            first = item.elts[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                names.append(first.value)
    return names


@dataclass
class _ListBinding:
    """A ``NAME = [...]`` value and the bindings it could see when built.

    A list is built once, so names inside it resolve against the bindings
    made before the assignment — never whatever the body later rebinds them
    to.
    """

    value: ast.List | ast.Tuple
    env: dict[str, _ListBinding]


def _body_lists(
    body: list[ast.stmt],
    before: ast.stmt | None = None,
    base: dict[str, _ListBinding] | None = None,
) -> dict[str, _ListBinding]:
    """Resolvable ``NAME = [...]`` bindings visible in a body, by name.

    With ``before``, only the bindings made before that statement. Python
    evaluates the right-hand side where it is written, so ``state_operations=
    STATE`` keeps the list ``STATE`` named at that point: a later ``STATE = []``
    (bound to keep the list away from the next migration) is not what the
    wrapper holds, and must not decide what the wrapper replays.

    Each list keeps the bindings it was built with, so a nested wrapper
    resolves the names it captured even when they are rebound afterwards. A
    later assignment to a name wins even when its value cannot be resolved,
    and shadows an enclosing binding of the same spelling rather than falling
    back to it. ``base`` seeds the bindings visible from the enclosing scope.
    """
    lists: dict[str, _ListBinding] = dict(base or {})
    for node in body:
        if node is before:
            break
        if before is not None:
            # An assignment inside ``if`` sees what its branch bound so far,
            # and nothing written below it.
            branch = next((b for b in _branches(node) if _contains(b, before)), None)
            if branch is not None:
                return _body_lists(branch, before, lists)
        binding: _ListBinding | None = None
        names: list[str] = []
        if isinstance(node, ast.Assign):
            binding = _list_value(node.value, lists)
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None:
            names = [node.target.id] if isinstance(node.target, ast.Name) else []
            binding = _list_value(node.value, lists)
            if isinstance(node, ast.AugAssign):
                # ``STATE += [...]`` adds to the list; a value that cannot be
                # resolved leaves at least what was there.
                current = lists.get(names[0]) if names else None
                if not isinstance(node.op, ast.Add):
                    current = binding = None
                binding = _joined(current, binding, lists) if binding else current
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                lists.pop(alias.asname or alias.name.split(".")[0], None)
        # ``def STATE`` and ``STATE, = ([],)`` rebind a name to something that
        # is not resolved here. The earlier list is still reachable through a
        # binding that captured it.
        for name in _rebound_names(node):
            if binding is None or name not in names:
                lists.pop(name, None)
            else:
                lists[name] = binding
    return lists


def _branches(node: ast.stmt) -> list[list[ast.stmt]]:
    """Bodies nested in ``node`` that run in the same scope."""
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return []
    bodies = [getattr(node, part, []) for part in ("body", "orelse", "finalbody")]
    # ``except`` handlers and ``match`` cases.
    parts = [*getattr(node, "handlers", []), *getattr(node, "cases", [])]
    return bodies + [part.body for part in parts]


def _contains(body: list[ast.stmt], stmt: ast.stmt) -> bool:
    return any(node is stmt for node in _scope_statements(body))


def _scope_statements(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Statements of one scope in source order, without nested scopes.

    Branches are included: ``if connection.vendor == ...:`` around an
    ``operations`` list runs in the class body like any other statement.
    """
    for node in body:
        yield node
        for branch in _branches(node):
            yield from _scope_statements(branch)


def _joined(
    left: _ListBinding | None, right: _ListBinding | None, lists: dict[str, _ListBinding]
) -> _ListBinding | None:
    if left is None or right is None:
        return None
    value = ast.List(elts=[*left.value.elts, *right.value.elts], ctx=ast.Load())
    return _ListBinding(value, {**lists, **right.env, **left.env})


def _list_value(value: ast.expr, lists: dict[str, _ListBinding]) -> _ListBinding | None:
    """The list ``value`` builds, or ``None`` when it cannot be resolved."""
    if isinstance(value, (ast.List, ast.Tuple)):
        return _ListBinding(value, dict(lists))
    if isinstance(value, ast.Name):
        # ``STATE = EMPTY`` keeps the same list object, and that list resolved
        # its own names when it was built.
        return lists.get(value.id)
    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
        # ``a + b + c`` nests to the left, once per term, so a long constant
        # would run out of stack if each term were a call.
        terms: list[ast.expr] = []
        while isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
            terms.append(value.right)
            value = value.left
        joined = _list_value(value, lists)
        while terms and joined is not None:
            joined = _joined(joined, _list_value(terms.pop(), lists), lists)
        return joined
    return None


_STATE_OPERATIONS_POSITION = {"SeparateDatabaseAndState": 1, "RunSQL": 2}


def _state_operations(
    elts: list[ast.expr],
    constants: dict[str, _ListBinding],
    seen: frozenset[int] = frozenset(),
) -> list[ast.Call]:
    """Flatten ``SeparateDatabaseAndState`` and ``RunSQL`` into the state they carry.

    Django builds project state from ``state_operations`` only; the wrapper
    is the standard way to move a model between apps or to change state
    without touching the table, and ``RunSQL`` takes the same argument to say
    what its raw SQL changed. ``database_operations`` is SQL-only and must
    not seed fields.

    A literal list, a tuple, or a name bound to one is replayed; anything else
    (a call, a comprehension, a name we cannot resolve) is skipped, like every
    other construct this parser cannot evaluate. A name resolves against the
    bindings its list saw when it was built, and ``seen`` stops a binding that
    somehow points back into itself instead of recursing forever.
    """
    out: list[ast.Call] = []
    for elt in elts:
        if not isinstance(elt, ast.Call):
            continue
        # Positional index of ``state_operations``:
        # SeparateDatabaseAndState(database_operations, state_operations) and
        # RunSQL(sql, reverse_sql, state_operations). Real projects use the
        # keyword form, but the positional one is cheap.
        position = _STATE_OPERATIONS_POSITION.get(_op_name(elt) or "")
        if position is None:
            out.append(elt)
            continue
        state_node = elt.args[position] if len(elt.args) > position else None
        for kw in elt.keywords:
            if kw.arg == "state_operations":
                state_node = kw.value
        env = constants
        if isinstance(state_node, ast.Name):
            binding = constants.get(state_node.id)
            if binding is None:
                continue
            state_node, env = binding.value, binding.env
        if isinstance(state_node, (ast.List, ast.Tuple)) and id(state_node) not in seen:
            out.extend(_state_operations(state_node.elts, env, seen | {id(state_node)}))
    return out


def _binds_operations(node: ast.AST) -> bool:
    if isinstance(node, ast.Assign):
        return any(isinstance(t, ast.Name) and t.id == "operations" for t in node.targets)
    if isinstance(node, (ast.AnnAssign, ast.AugAssign)):
        return (
            node.value is not None
            and isinstance(node.target, ast.Name)
            and node.target.id == "operations"
        )
    return False


def _mentions_operations(value: ast.expr | None) -> bool:
    return value is not None and any(
        isinstance(node, ast.Name) and node.id == "operations" for node in ast.walk(value)
    )


def _migration_classes(tree: ast.AST) -> list[ast.ClassDef]:
    """``Migration`` and the classes of this file it refers to.

    ``class Migration(Base)`` and ``operations = Holder.operations`` take the
    list from another class. A class ``Migration`` never mentions does not
    reach Django.
    """
    classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
    used = [cls for cls in classes if cls.name == "Migration"]
    if not used:
        return classes
    for cls in used:
        names = {node.id for node in ast.walk(cls) if isinstance(node, ast.Name)}
        inner = {id(node) for node in ast.walk(cls)} - {id(cls)}
        used.extend(
            other
            for other in classes
            if (other.name in names or id(other) in inner) and all(other is not u for u in used)
        )
    return used


def _class_operations(
    cls: ast.ClassDef, outer: dict[str, _ListBinding]
) -> list[ast.Call]:
    """Calls in the lists ``cls`` binds to ``operations``.

    A later list replaces an earlier one. When some assignment builds the
    value in a way this scanner cannot evaluate (``list(operations)``), an
    earlier list may still be part of it, so every list is read instead.
    """
    out: list[ast.Call] = []
    assigned = [node for node in _scope_statements(cls.body) if _binds_operations(node)]
    scopes = [_body_lists(cls.body, before=node, base=outer) for node in assigned]
    values: list[_ListBinding | None] = []
    for node, lists in zip(assigned, scopes):
        value = getattr(node, "value", None)
        starred = isinstance(value, (ast.List, ast.Tuple)) and any(
            isinstance(elt, ast.Starred) for elt in value.elts
        )
        values.append(None if value is None or starred else _list_value(value, lists))
    if all(binding is not None for binding in values):
        start = 0
        in_branch = False
        for i, node in enumerate(assigned):
            if not any(node is stmt for stmt in cls.body):
                in_branch = True
            elif not isinstance(node, ast.AugAssign) and not (
                in_branch and _mentions_operations(getattr(node, "value", None))
            ):
                # Unconditional, and not built on a list picked in a branch.
                start, in_branch = i, False
        if assigned and isinstance(assigned[0], ast.AugAssign):
            # ``operations += [...]`` first in the class extends the module's.
            current = outer.get("operations")
            if start == 0 and current is not None:
                out.extend(_state_operations(current.value.elts, current.env))
        for binding in values[start:]:
            if binding is not None:
                out.extend(_state_operations(binding.value.elts, binding.env))
        return out
    for node, lists, binding in zip(assigned, scopes, values):
        value = getattr(node, "value", None)
        if binding is None and value is not None:
            if isinstance(value, (ast.List, ast.Tuple)):
                binding = _ListBinding(value, lists)
            elif _mentions_operations(value):
                # ``list(operations)`` in the class still starts from the
                # module's list when the class has not bound its own.
                binding = outer.get("operations")
                if binding is not lists.get("operations"):
                    binding = None
        if binding is not None:
            out.extend(_state_operations(binding.value.elts, binding.env))
    return out


def _operations(tree: ast.AST) -> list[ast.Call]:
    """Every call in the ``operations`` list Django reads from ``Migration``.

    A module-level ``operations = [...]`` counts when the class uses it
    (``operations = operations``) and not otherwise.
    """
    body: list[ast.stmt] = getattr(tree, "body", [])
    out: list[ast.Call] = []
    for cls in _migration_classes(tree):
        # A class body reads the module names bound by the time it runs.
        out.extend(_class_operations(cls, _body_lists(body, before=cls)))
    module_lists = _body_lists(body)
    for function in ast.walk(tree):
        # ``operations = build()``: the list is put together in a function.
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in _scope_statements(function.body):
                value = getattr(node, "value", None)
                if _binds_operations(node) and isinstance(value, (ast.List, ast.Tuple)):
                    out.extend(_state_operations(value.elts, module_lists))
    return out


def _surface_bindings(tree: ast.Module) -> tuple[_OpMap, _ImportMap]:
    """Bindings from the module body, without entering an ``if``.

    A dead operations list has no snapshot of its own. The import map main
    uses for that list does not enter ``if`` either, so a helper imported
    inside ``if True`` does not make a call in ``if False`` replayable. A
    Django operation in the dead list is still recognized from the call.
    """
    ops: _OpMap = {}
    imports: _ImportMap = {}
    for node in tree.body:
        if isinstance(node, ast.If):
            continue
        _bind_statement(node, ops, imports)
    return ops, imports


def _list_bindings(tree: ast.Module | None, stmt: ast.stmt) -> tuple[_OpMap, _ImportMap]:
    """Operation bindings in force where ``stmt`` builds a list.

    A constant-false branch has no snapshot of its own. Names bound in the
    module body still count. An import that is only visible because an
    ``if True`` block ran does not: the dead list must not replay that helper.
    """
    if tree is None:
        return {}, {}
    found = _bindings_before(tree, stmt)
    if found is None:
        return _surface_bindings(tree)
    return found


def _call_statements(tree: ast.AST) -> dict[int, ast.stmt]:
    """The statement each call is written in, by the call's ``id``.

    An operation is built where it is written, so the names it uses are the
    ones bound just before that statement, whichever list later holds it.
    """
    out: dict[int, ast.stmt] = {}
    stack: list[tuple[ast.AST, ast.stmt | None]] = [(tree, None)]
    while stack:
        node, stmt = stack.pop()
        if isinstance(node, ast.stmt):
            stmt = node
        elif isinstance(node, ast.Call) and stmt is not None:
            out[id(node)] = stmt
        stack.extend((child, stmt) for child in ast.iter_child_nodes(node))
    return out


def _call_operation(
    call: ast.Call,
    ops: _OpMap,
    imports: _ImportMap,
    helpers: _HelperModules,
    path: Path,
) -> str | None:
    """The structural operation ``call`` runs, or ``None`` when it does not.

    A local class uses the binding it had when the list was built. A class
    whose base is an import resolves that import, with no fallback to the
    base's spelling. A call of an imported name goes through the import, and
    a structural name that no project module binds is still Django's own.
    """
    op = _op_name(call)
    func = call.func
    if isinstance(func, ast.Name) and func.id in ops:
        binding = ops[func.id]
        if isinstance(binding, _Imported):
            # The class copied an imported base. The name itself is not imported.
            if func.id not in imports:
                return helpers._resolve_imported(binding, path)
        else:
            return binding
    target = _imported_class(func, imports)
    if target is not None and _django_migration_module(target[0]):
        return target[1] if target[1] in _STRUCTURAL_OPS else None
    if target is not None and (op not in _STRUCTURAL_OPS or helpers.binds(*target, path)):
        return helpers.operation(*target, path)
    return op


def _apply(state: dict[str, set[str]], op: str, call: ast.Call) -> None:
    if op == "CreateModel":
        name = _arg(call, op, "name")
        if isinstance(name, str):
            state[name.lower()] = set(_create_model_fields(call, op)) - _IMPLICIT_FIELDS
        return
    if op == "DeleteModel":
        name = _arg(call, op, "name")
        if isinstance(name, str):
            state.pop(name.lower(), None)
        return
    if op == "RenameModel":
        old, new = _arg(call, op, "old_name"), _arg(call, op, "new_name")
        if isinstance(old, str) and isinstance(new, str):
            state[new.lower()] = state.pop(old.lower(), set())
        return

    model = _arg(call, op, "model_name")
    if not isinstance(model, str):
        return
    fields = state.setdefault(model.lower(), set())
    if op == "AddField":
        name = _arg(call, op, "name")
        if isinstance(name, str):
            fields.add(name)
    elif op == "RemoveField":
        name = _arg(call, op, "name")
        if isinstance(name, str):
            fields.discard(name)
    elif op == "RenameField":
        old, new = _arg(call, op, "old_name"), _arg(call, op, "new_name")
        if isinstance(old, str) and isinstance(new, str):
            fields.discard(old)
            fields.add(new)


def replay_app(
    migrations_dir: Path,
    *,
    app_label: str | None = None,
    infer_label: bool = True,
    helpers: _HelperModules | None = None,
) -> tuple[dict[str, set[str]], int]:
    """Replay one app's migrations into ``{model_lower: {field_names}}``.

    :param app_label: the app's label, when the caller already resolved it
        (a configured ``AppConfig.label``, say). Defaults to the package
        folder name, which is Django's default label.
    :param infer_label: let the migrations' dependency tuples override a
        folder-derived label. Off when ``app_label`` came from ``apps.py``:
        a configured label is authoritative, not a guess to second-guess.
    :param helpers: where operation subclasses imported by the migrations are
        looked up. Shared across the apps of one run so each helper module is
        parsed once; defaults to the directory holding the app's package.
    :returns: the state, and how many migration files contributed to it.
    """
    if helpers is None:
        helpers = _HelperModules(migrations_dir.parent.parent)
    state: dict[str, set[str]] = {}
    parsed: list[tuple[Path, ast.Module]] = []
    for path in _iter_migration_files(migrations_dir):
        tree = _read_migration_tree(path)
        if tree is None:
            # A migration we cannot parse is skipped rather than fatal: one
            # bad file must not blank out the whole app's state.
            continue
        if _find_migration_class(tree) is None:
            # Helper modules (constants, mixins) match the filename filter but
            # are not migrations, so they contribute no operations.
            continue
        parsed.append((path, tree))
    replayed = len(parsed)
    # The directory name is the app's package, which is its label unless
    # `AppConfig.label` overrides it; `_replay_order` checks the dependency
    # tuples before trusting a folder-derived label.
    for path, tree in _replay_order(
        parsed,
        app_label=app_label if app_label is not None else migrations_dir.parent.name,
        infer_label=infer_label,
    ):
        helpers.prime_imports(tree, path)
        statements = _call_statements(tree)
        bindings: dict[int, tuple[_OpMap, _ImportMap]] = {}
        for call in _operations(tree):
            # The call may name a subclass imported from a helper (#463), and
            # a helper can export a subclass literally named AddField that
            # overrides state_forwards, so the bindings are read before the
            # name is trusted.
            stmt = statements[id(call)]
            if id(stmt) not in bindings:
                bindings[id(stmt)] = _list_bindings(tree, stmt)
            op = _call_operation(call, *bindings[id(stmt)], helpers, path)
            if op in _STRUCTURAL_OPS:
                _apply(state, op, call)
    return state, replayed


def detect_drift(
    project_root: str | Path,
    *,
    declared: dict[str, dict[str, set]] | None = None,
) -> DriftReport:
    """Compare replayed migration state against declared models.

    :param declared: pre-built ``{app: {model_lower: {fields}}}``; mostly for
        tests. Built from the workspace parser when omitted.
    """
    root = str(Path(project_root).resolve())
    parent_links: dict[str, dict[str, set[str]]] = {}

    # Group by the app's label, not its folder name: a literal
    # `AppConfig.label` wins and the folder name is the fallback, exactly as
    # `analyze_migration_risks` groups. The declared side gets the same
    # package -> label mapping, so a model declared in `lib/mixins/tests`
    # is compared against the migrations of `mixins_tests`. Without this,
    # every app in a folder called `tests` merged into one `tests` app on
    # the replayed side while its models stayed split by package, and the
    # two sides could never agree (#308).
    app_labels_by_package: dict[Path, str] = {}
    resolved: list[tuple[str, Path, bool]] = []
    for directory_label, migrations_dir in _find_all_migration_apps(root):
        configured = _configured_app_label(migrations_dir.parent)
        app_label = configured or directory_label
        app_labels_by_package[migrations_dir.parent.resolve()] = app_label
        resolved.append((app_label, migrations_dir, configured is not None))

    if declared is None:
        declared = _build_current_schema(
            root,
            app_labels_by_package=app_labels_by_package,
            parent_links=parent_links,
        )

    report = DriftReport()
    seen_apps: set[str] = set()

    # Several directories can carry the same app — django-guardian ships
    # example_project/core and example_project_custom_group/core, and any
    # monorepo has the same shape. The declared side is merged by label, so
    # replaying each migrations directory separately compared one project's
    # migrations against both projects' models: core.customuser was printed
    # twice, and core.customgroup came out as "no migration creates it" *and*
    # "migrated but no longer declared" at once. Merge the replayed state
    # per label so both sides agree.
    merged: dict[str, dict[str, set[str]]] = {}
    helpers = _HelperModules(Path(root))
    for app_label, migrations_dir, has_configured_label in resolved:
        migrated, replayed = replay_app(
            migrations_dir,
            app_label=app_label,
            infer_label=not has_configured_label,
            helpers=helpers,
        )
        report.migrations_replayed += replayed
        into = merged.setdefault(app_label, {})
        for model, fields in migrated.items():
            into.setdefault(model, set()).update(fields)

    for app_label, migrated in merged.items():
        seen_apps.add(app_label)
        declared_app = declared.get(app_label, {})
        inferred_links = parent_links.get(app_label, {})

        for model, migrated_fields in migrated.items():
            declared_fields = declared_app.get(model)
            if declared_fields is None:
                if migrated_fields >= _HISTORY_FIELDS:
                    continue  # generated at runtime, so never in models.py
                report.drifted.append(
                    ModelDrift(app=app_label, model=model, only_in_migrations=True)
                )
                continue
            declared_set = set(declared_fields) - _IMPLICIT_FIELDS
            missing_in_migrations = sorted(declared_set - migrated_fields)
            # The parser can infer the wrong parent if an import is conditional.
            # Its suggested link can suppress an advisory, but cannot fail CI.
            missing_in_models = sorted(
                migrated_fields - _IMPLICIT_FIELDS - declared_set - inferred_links.get(model, set())
            )
            if missing_in_migrations or missing_in_models:
                report.drifted.append(
                    ModelDrift(
                        app=app_label,
                        model=model,
                        missing_in_migrations=missing_in_migrations,
                        missing_in_models=missing_in_models,
                    )
                )

        for model in declared_app:
            if model not in migrated:
                report.drifted.append(
                    ModelDrift(app=app_label, model=model, only_in_models=True)
                )

    report.apps_scanned = len(seen_apps)
    report.drifted.sort(key=lambda d: (not d.is_blocking, d.label))
    return report


BLOCKING_MARK = "!!"
ADVISORY_MARK = " ~"

#: Reported in #57: the marks were only discoverable by reading the source.
#: Kept next to the marks themselves so the two cannot drift apart, and
#: asserted against them in the tests.
LEGEND_LINES = (
    f"{BLOCKING_MARK} blocking — models declare something no migration creates;"
    " it will not exist at runtime",
    f"{ADVISORY_MARK} advisory — migrations keep something models no longer"
    " declare; harmless at runtime",
    "",
)


def format_drift(report: DriftReport) -> str:
    """Human-readable text. JSON is serialised by the caller."""
    if not report.drifted:
        return (
            f"no drift — {report.migrations_replayed} migration(s) across "
            f"{report.apps_scanned} app(s) match the declared models."
        )
    out: list[str] = list(LEGEND_LINES)
    for d in report.drifted:
        mark = BLOCKING_MARK if d.is_blocking else ADVISORY_MARK
        if d.only_in_models:
            out.append(f"{mark} {d.label}: declared, but no migration creates it")
            out.append("     run makemigrations, or the table will not exist")
            continue
        if d.only_in_migrations:
            out.append(
                f"{mark} {d.label}: migrated, but models.py does not declare it"
            )
            out.append("     stale table, or the model lives outside the parsed tree")
            continue
        out.append(f"{mark} {d.label}:")
        if d.missing_in_migrations:
            out.append(
                "     declared but never migrated: "
                + ", ".join(d.missing_in_migrations)
            )
            out.append("       the column will be missing at runtime")
        if d.missing_in_models:
            out.append(
                "     migrated but no longer declared: "
                + ", ".join(d.missing_in_models)
            )
    out.append("")
    out.append(
        f"summary: {len(report.drifted)} model(s) drifted, "
        f"{report.blocking_count} blocking, "
        f"{report.migrations_replayed} migration(s) replayed"
    )
    return "\n".join(out)
