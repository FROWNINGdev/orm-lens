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
from typing import Any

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
from .parser import _join_module, _module_files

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
    names = {"__init__", "state_forwards"}
    for stmt in node.body:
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


def _local_structural_ops(tree: ast.Module) -> dict[str, str | None]:
    """Recognize simple local subclasses of structural migration operations."""
    resolved: dict[str, str | None] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        operation = None
        if (
            len(node.bases) == 1
            and not node.decorator_list
            and not node.keywords
            and not _overrides_operation_state(node)
        ):
            base = node.bases[0]
            if isinstance(base, ast.Name):
                operation = resolved.get(base.id, base.id if base.id in _STRUCTURAL_OPS else None)
            elif (
                isinstance(base, ast.Attribute)
                and isinstance(base.value, ast.Name)
                and base.value.id == "migrations"
                and base.attr in _STRUCTURAL_OPS
            ):
                operation = base.attr
        resolved[node.name] = operation
    return resolved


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


def _import_bindings(tree: ast.Module) -> dict[str, tuple[str, str | None]]:
    """Map each name a migration binds by import to ``(module, imported_name)``.

    The same shape as ``_parse_imports`` in the parser:
    ``from helpers.ops import AddFieldIfMissing as Add`` gives
    ``Add -> ("helpers.ops", "AddFieldIfMissing")``, ``import helpers.ops as
    ops`` gives ``ops -> ("helpers.ops", None)``, and a bare ``import
    helpers.ops`` binds its head, ``helpers -> ("helpers", None)``. Only
    module-level statements count, and the latest binding of a name wins, as
    it does when Python runs the module: a later ``def``, ``class`` or
    assignment to an imported name drops it, since a call through that name
    no longer reaches the imported class.
    """
    out: dict[str, tuple[str, str | None]] = {}
    for node in tree.body:
        for name in _rebound_names(node):
            out.pop(name, None)
        if isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            for alias in node.names:
                if alias.name != "*":
                    out[alias.asname or alias.name] = (module, alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    out[alias.asname] = (alias.name, None)
                else:
                    head = alias.name.split(".")[0]
                    out[head] = (head, None)
    return out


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
        self._ops: dict[Path, dict[str, str | None] | None] = {}
        self._found: dict[tuple[str, str, Path], str | None] = {}

    def _module_ops(self, path: Path) -> dict[str, str | None] | None:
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
            else:
                tree = _read_migration_tree(resolved)
                self._ops[resolved] = None if tree is None else _local_structural_ops(tree)
        self._ops[path] = self._ops[resolved]
        return self._ops[path]

    def operation(self, module: str, name: str, from_file: Path) -> str | None:
        """The structural operation that ``name`` in ``module`` subclasses.

        ``module`` is spelled as ``from_file`` imports it, relative or
        absolute. ``None`` when no module inside the root defines ``name``,
        or it is not a structural operation by ``_local_structural_ops``'s
        rules.
        """
        # Every call that is not a structural operation by name comes through
        # here, ``migrations.RunPython`` included, so remember the answer for
        # the directory: its files all see the same modules.
        key = (module, name, from_file.parent)
        if key not in self._found:
            found = None
            for candidate in _module_files(module, str(from_file.resolve()), self.root):
                ops = self._module_ops(candidate)
                if ops is not None and name in ops:
                    found = ops[name]
                    break
            self._found[key] = found
        return self._found[key]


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
        return _joined(_list_value(value.left, lists), _list_value(value.right, lists), lists)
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
        local_ops = _local_structural_ops(tree)
        imports: dict[str, tuple[str, str | None]] | None = None
        for call in _operations(tree):
            op = _op_name(call)
            if isinstance(call.func, ast.Name) and call.func.id in local_ops:
                op = local_ops[call.func.id]
            elif op not in _STRUCTURAL_OPS:
                # Not a structural operation by name, nor a class defined
                # here: it may be a subclass imported from a helper (#463).
                if imports is None:
                    imports = _import_bindings(tree)
                target = _imported_class(call.func, imports)
                if target is not None:
                    op = helpers.operation(*target, path)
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
