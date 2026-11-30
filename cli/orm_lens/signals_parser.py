"""Static Django signal graph extractor — pure AST, no Django boot, no DB.

Walks every ``.py`` file in the workspace and extracts three things:

1. Every ``@receiver(signal[, sender=X])`` decorated function and every
   ``signal.connect(handler[, sender=X])`` call — captured as a
   ``sender → signal → handler`` edge. ``sender`` is normalised to
   ``app.Model`` when the class name resolves against the parsed workspace,
   or left as the raw source token when it doesn't (with a note).
2. Every ``foo = Signal(...)`` module-level assignment — captured as a
   custom signal definition with fully-qualified name.
3. Every ``<custom_signal>.send(...)`` / ``.send_robust(...)`` call — used
   to populate the ``sent_from`` list on each custom signal definition.

A separate ``orphan_handlers`` bucket lists receivers whose declared
``sender`` couldn't be resolved to any model in the workspace — a common
smell (typo, string reference to an app not imported, obsolete signal).

Directories skipped: ``migrations/``, ``node_modules/``, ``venv/``, ``env/``,
``.git/``, ``__pycache__/`` and any dot-prefixed folder.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from .models import WorkspaceIndex, find_user_model

# Django built-in signals we know about — used for tagging edges as "django-native".
_BUILTIN_SIGNALS = frozenset(
    {
        "pre_init", "post_init",
        "pre_save", "post_save",
        "pre_delete", "post_delete",
        "m2m_changed",
        "pre_migrate", "post_migrate",
        "request_started", "request_finished", "got_request_exception",
        "setting_changed",
        "user_logged_in", "user_logged_out", "user_login_failed",
    }
)

# Built-in signals whose sender is a model class: only for these does a missing
# ``sender=`` mean "fires for every model".
_MODEL_SIGNALS = frozenset(
    {
        "pre_init", "post_init",
        "pre_save", "post_save",
        "pre_delete", "post_delete",
        "m2m_changed",
    }
)


def _rel(root: Path, path: Path, line: int) -> str:
    try:
        rel = path.relative_to(root).as_posix()
    except ValueError:
        rel = path.as_posix()
    return f"{rel}:{line}"


def _module_path_from_file(root: Path, path: Path) -> str:
    """``root/notifications/signals.py`` → ``notifications.signals``."""
    try:
        rel = path.relative_to(root)
    except ValueError:
        rel = path
    parts = list(rel.parts)
    # Drop leading directories that aren't packages (src/ in a src layout):
    # the import path starts at the topmost directory, going up from the
    # file, that still has an __init__.py.
    first_package = len(parts) - 1
    folder = path.parent
    while first_package > 0 and (folder / "__init__.py").is_file():
        first_package -= 1
        folder = folder.parent
    if first_package < len(parts) - 1:
        parts = parts[first_package:]
    if parts and parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _name_of(node: ast.AST) -> str | None:
    """Best-effort textual dotted name of a Name/Attribute AST node."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _name_of(node.value)
        if base is None:
            return node.attr
        return f"{base}.{node.attr}"
    return None


def _collect_model_signal_aliases(tree: ast.AST) -> dict[str, str]:
    """Map local names bound by ``from django.db.models.signals import X as Y``
    to the model signal ``X`` they stand for.
    """
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "django.db.models.signals":
            for alias in node.names:
                if alias.asname and alias.name in _MODEL_SIGNALS:
                    aliases[alias.asname] = alias.name
    return aliases


def _collect_receiver_aliases(tree: ast.AST) -> set[str]:
    """Collect dotted names and bare identifiers in a module that resolve
    to ``django.dispatch.receiver``.
    """
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ("django.dispatch", "django.dispatch.dispatcher"):
                    bound = alias.asname or alias.name
                    aliases.add(f"{bound}.receiver")
                    if not alias.asname:
                        aliases.add("dispatch.receiver")
                elif alias.name == "django":
                    bound = alias.asname or alias.name
                    aliases.add(f"{bound}.dispatch.receiver")
        elif isinstance(node, ast.ImportFrom):
            if not node.module:
                continue
            if node.module in ("django.dispatch", "django.dispatch.dispatcher"):
                for alias in node.names:
                    if alias.name == "receiver":
                        aliases.add(alias.asname or alias.name)
                    elif alias.name == "*":
                        aliases.add("receiver")
            elif node.module == "django":
                for alias in node.names:
                    if alias.name == "dispatch":
                        bound = alias.asname or alias.name
                        aliases.add(f"{bound}.receiver")
                    elif alias.name == "*":
                        aliases.add("dispatch.receiver")
    return aliases


def _extract_receiver_call(
    dec: ast.AST, receiver_aliases: set[str] | frozenset[str] | None = None
) -> ast.Call | None:
    """Return the ``receiver(...)`` Call node if ``dec`` is one, else None.

    Matches decorators whose dotted name resolves to ``django.dispatch.receiver``.
    When ``receiver_aliases`` is omitted, falls back to the canonical forms
    ``{"receiver", "dispatch.receiver", "django.dispatch.receiver"}``.
    """
    if not isinstance(dec, ast.Call):
        return None
    func_name = _name_of(dec.func)
    if not func_name:
        return None
    if receiver_aliases is None:
        receiver_aliases = {"receiver", "dispatch.receiver", "django.dispatch.receiver"}
    if func_name not in receiver_aliases:
        return None
    return dec


def _signal_arg_names(call: ast.Call) -> list[str]:
    """Signal names in the positional argument or ``signal=`` keyword.

    Django accepts one signal (``post_save``) or a list/tuple of them
    (``[post_save, post_delete]``). Unreadable elements are skipped; when
    none can be read, returns an empty list and the caller records
    ``<unknown>`` once.
    """
    first = call.args[0] if call.args else next(
        (kw.value for kw in call.keywords if kw.arg == "signal"), None
    )
    if first is None:
        return []
    nodes = first.elts if isinstance(first, (ast.List, ast.Tuple)) else [first]
    names = [_name_of(node) for node in nodes]
    return [name for name in names if name is not None]


def _sender_node(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return _name_of(node)


def _sender_kwarg(call: ast.Call) -> str | None:
    for kw in call.keywords:
        if kw.arg == "sender":
            return _sender_node(kw.value)
    return None


def _connect_call(
    call: ast.Call, known_signals: set[str]
) -> tuple[str, str, str | None] | None:
    """Read ``<signal>.connect(<handler>[, <sender> | sender=X])`` as
    (signal, handler, raw sender), or None if ``call`` is not one.

    ``.connect`` is a common method name (sockets, database clients), so the
    call only counts when the signal is a Django built-in or a ``Signal()``
    defined in the workspace, or when it passes ``sender=``.
    """
    func = call.func
    if not isinstance(func, ast.Attribute) or func.attr != "connect":
        return None
    signal_name = _name_of(func.value)
    if not signal_name:
        return None
    handler_node: ast.AST | None = call.args[0] if call.args else None
    for kw in call.keywords:
        if kw.arg == "receiver":
            handler_node = kw.value
    handler = _name_of(handler_node) if handler_node is not None else None
    if not handler:
        return None
    sender_kw = _sender_kwarg(call)
    tail = signal_name.rsplit(".", 1)[-1]
    if (
        tail not in _BUILTIN_SIGNALS
        and tail not in known_signals
        and sender_kw is None
    ):
        return None
    sender_raw = sender_kw
    if sender_raw is None and len(call.args) >= 2:
        sender_raw = _sender_node(call.args[1])
    return signal_name, handler, sender_raw


def _iter_signal_definitions(tree: ast.Module) -> list[tuple[str, int]]:
    """Yield (var_name, lineno) for every module-level ``x = Signal(...)``."""
    out: list[tuple[str, int]] = []
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not isinstance(node.value, ast.Call):
            continue
        func_name = _name_of(node.value.func)
        if not func_name:
            continue
        if func_name.rsplit(".", 1)[-1] != "Signal":
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                out.append((target.id, node.lineno))
    return out


def _resolve_sender(
    raw: str | None,
    model_index: dict[str, str],
    user_model_name: str | None = None,
) -> tuple[str | None, str | None]:
    """Turn a raw sender token into (canonical, note).

    * ``None`` → (None, None) → fires for all models (caller adds a note).
    * ``"Order"`` → look up in model_index; return (``"orders.Order"``, None)
      or (raw, "sender model not found in workspace") on miss.
    * dotted / string forms (``"orders.Order"``, ``"MyApp.Model"``) →
      normalise via model_index tail lookup.
    * ``"settings.AUTH_USER_MODEL"`` / bare ``"AUTH_USER_MODEL"`` →
      resolve to the workspace's User model when known; otherwise
      surface as an orphan (helps flag misconfigured signal receivers).
    """
    if raw is None:
        return None, None
    tail = raw.rsplit(".", 1)[-1]
    if tail == "AUTH_USER_MODEL":
        if user_model_name:
            canonical = model_index.get(user_model_name)
            if canonical:
                return canonical, None
        return raw, "sender model not found in workspace"
    canonical = model_index.get(tail)
    if canonical:
        return canonical, None
    return raw, "sender model not found in workspace"


def _build_model_index(workspace: WorkspaceIndex) -> dict[str, str]:
    """``Order`` → ``orders.Order``. Last write wins on collisions (rare in
    real Django projects — model names are usually unique per project)."""
    out: dict[str, str] = {}
    for app in workspace.apps:
        for m in app.models:
            out[m.name] = f"{app.name}.{m.name}"
    return out


def signal_graph(
    root: str, index: WorkspaceIndex | None = None
) -> dict[str, Any]:
    """Return the sender→signal→handler graph for the workspace.

    Shape matches the MCP tool spec: ``edges``, ``custom_signals``,
    ``orphan_handlers``. Pure AST parse — no Django import, no DB.
    """
    from .parser import DEFAULT_EXCLUDES, scan_workspace

    if index is None:
        index = scan_workspace(root, DEFAULT_EXCLUDES)
    model_index = _build_model_index(index)
    user_model = find_user_model(index)
    user_model_name = user_model.name if user_model else None

    root_path = Path(root).resolve()

    edges: list[dict[str, Any]] = []
    orphan_handlers: list[dict[str, Any]] = []
    # custom_signal FQN → definition metadata
    custom_signals: dict[str, dict[str, Any]] = {}
    # short var name → FQN, per module (populated pass 1, consumed pass 2)
    signal_defs_by_module: dict[str, dict[str, str]] = {}

    from .parser import iter_workspace_py_files  # local to avoid cycles
    py_files: list[Path] = list(iter_workspace_py_files(root_path))
    candidate_sources: list[tuple[Path, str, str]] = []

    # Pass 1 — collect Signal() definitions so pass 2 can resolve .send()
    # against them.
    for py in py_files:
        try:
            source = py.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Python normalizes Unicode identifiers; ASCII token checks alone
        # could miss spellings such as Ｓｉｇｎａｌ or ｓｅｎｄ.
        non_ascii = not source.isascii()
        module_path = _module_path_from_file(root_path, py)
        if non_ascii or any(token in source for token in ("receiver", "connect", "send")):
            candidate_sources.append((py, source, module_path))
        if not non_ascii and "Signal" not in source:
            continue
        try:
            tree = ast.parse(source, filename=str(py))
        except SyntaxError:
            continue
        module_defs: dict[str, str] = {}
        for var_name, lineno in _iter_signal_definitions(tree):
            fqn = f"{module_path}.{var_name}" if module_path else var_name
            custom_signals[fqn] = {
                "name": var_name,
                "defined_in": _rel(root_path, py, lineno),
                "sent_from": [],
            }
            module_defs[var_name] = fqn
        if module_defs:
            signal_defs_by_module[module_path] = module_defs

    # Also build a bare-name → FQN map for cross-module short refs
    # (only used when a name is unambiguous across the workspace).
    bare_signal_map: dict[str, list[str]] = {}
    for fqn, meta in custom_signals.items():
        bare_signal_map.setdefault(meta["name"], []).append(fqn)
    known_signals = set(bare_signal_map)

    def add_edge(
        signal_name: str,
        sender_raw: str | None,
        handler: str,
        file: str,
        via: str,
        model_signal_aliases: dict[str, str] | None = None,
    ) -> None:
        sender, note = _resolve_sender(sender_raw, model_index, user_model_name)
        edge: dict[str, Any] = {
            "signal": signal_name,
            "sender": sender,
            "handler": handler,
            "file": file,
        }
        if sender_raw is None:
            resolved = (model_signal_aliases or {}).get(signal_name, signal_name)
            if resolved.rsplit(".", 1)[-1] in _MODEL_SIGNALS:
                edge["note"] = "no sender = fires for all models"
        elif note:
            edge["note"] = note
            orphan_handlers.append(
                {
                    "handler": handler,
                    "reason": f"{via} but sender model not found in workspace",
                }
            )
        if signal_name in _BUILTIN_SIGNALS or signal_name.rsplit(".", 1)[-1] in _BUILTIN_SIGNALS:
            edge["builtin"] = True
        edges.append(edge)

    # Pass 2 — decorators, .connect() and .send() calls.
    for py, source, module_path in candidate_sources:
        try:
            tree = ast.parse(source, filename=str(py))
        except SyntaxError:
            continue
        receiver_aliases = _collect_receiver_aliases(tree)
        model_signal_aliases = _collect_model_signal_aliases(tree)
        # Walk all functions (module-level + nested) for @receiver decorators.
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    rcall = _extract_receiver_call(dec, receiver_aliases)
                    if rcall is None:
                        continue
                    handler_fqn = (
                        f"{module_path}.{node.name}" if module_path else node.name
                    )
                    signal_names = _signal_arg_names(rcall) or ["<unknown>"]
                    for signal_name in signal_names:
                        add_edge(
                            signal_name,
                            _sender_kwarg(rcall),
                            handler_fqn,
                            _rel(root_path, py, node.lineno),
                            "@receiver",
                            model_signal_aliases,
                        )

            if isinstance(node, ast.Call):
                # <signal>.connect(handler, sender=...) — the handler is
                # recorded as written; it is often imported from elsewhere.
                connected = _connect_call(node, known_signals)
                if connected is not None:
                    signal_name, handler, sender_raw = connected
                    add_edge(
                        signal_name,
                        sender_raw,
                        handler,
                        _rel(root_path, py, node.lineno),
                        ".connect()",
                        model_signal_aliases,
                    )
                    continue

                # Custom signal .send() / .send_robust() call collection.
                func = node.func
                if not isinstance(func, ast.Attribute):
                    continue
                if func.attr not in ("send", "send_robust"):
                    continue
                base_name = _name_of(func.value)
                if not base_name:
                    continue
                # Try local-module resolution first, then bare-name lookup.
                local_defs = signal_defs_by_module.get(module_path, {})
                sig_fqn = local_defs.get(base_name)
                if sig_fqn is None:
                    candidates = bare_signal_map.get(base_name.rsplit(".", 1)[-1], [])
                    if len(candidates) == 1:
                        sig_fqn = candidates[0]
                if sig_fqn is None:
                    continue
                custom_signals[sig_fqn]["sent_from"].append(
                    _rel(root_path, py, node.lineno)
                )

    # Dedup orphan_handlers on (handler,) — a receiver decorated twice for
    # different missing senders shouldn't spam the list.
    seen_orphans: set[str] = set()
    dedup_orphans: list[dict[str, Any]] = []
    for row in orphan_handlers:
        key = row["handler"]
        if key in seen_orphans:
            continue
        seen_orphans.add(key)
        dedup_orphans.append(row)

    return {
        "edges": edges,
        "custom_signals": [
            {"name": meta["name"], "fqn": fqn, **{k: v for k, v in meta.items() if k != "name"}}
            for fqn, meta in sorted(custom_signals.items())
        ],
        "orphan_handlers": dedup_orphans,
    }


_DELETE_SIGNALS = frozenset({"pre_delete", "post_delete"})


def skipped_delete_receivers(
    cascade: dict[str, Any], root: str, index: WorkspaceIndex | None = None
) -> dict[str, Any]:
    """Mark DB_CASCADE rows whose delete receivers will not run.

    Django 6.1's ``on_delete=DB_CASCADE`` deletes the child rows inside the
    database, so the ORM never collects them and sends no ``pre_delete`` /
    ``post_delete`` for them. A receiver registered for that model, or for
    every model, silently stops firing for those rows: audit logs, file
    cleanup and cache invalidation just stop. Adds ``skipped_receivers``
    (``signal``, ``handler``, ``file``) to each such entry of
    ``cascade["cascade_kills"]`` in place, and returns ``cascade``.

    Sees ``@receiver`` decorators and ``signal.connect(...)`` calls, the same
    scope as :func:`signal_graph`. The signal graph is only
    built when a ``DB_CASCADE`` relation exists, so plain schemas pay nothing.
    """
    targets = [e for e in cascade.get("cascade_kills", []) if e.get("db_level")]
    if not targets:
        return cascade
    edges = signal_graph(root, index)["edges"]
    for entry in targets:
        hits: list[dict[str, Any]] = []
        for edge in edges:
            signal = (edge.get("signal") or "").rsplit(".", 1)[-1]
            if signal not in _DELETE_SIGNALS:
                continue
            if edge.get("sender") not in (None, entry["model"]):
                continue
            hits.append(
                {"signal": signal, "handler": edge["handler"], "file": edge["file"]}
            )
        if hits:
            entry["skipped_receivers"] = hits
    return cascade
