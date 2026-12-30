"""Schema diff — compare two ``orm-lens`` JSON dumps.

Pure stdlib. Takes two schema dumps in the shape produced by
``scan --format=json`` (``WorkspaceIndex.to_dict()``) or by
``list --format=json`` (a flat ``[{app, model}]`` array), and reports what
changed at the model, field, and relation level. The list format carries no
fields, so comparing two of those reports model additions and removals only.

Intended as a code-review aid: run ``list --format=json`` on the main
branch, again on the PR branch, then ``diff before.json after.json`` to
see the model delta at a glance.

The output data model is intentionally flat and JSON-friendly. Nothing
here reaches back into the parser — the diff only sees the serialised
schema, so it can be run in CI without the source tree.
"""

from __future__ import annotations

import ast
import json
import warnings
from dataclasses import asdict, dataclass, field
from typing import Any

# Field attributes that are treated as "constraints" for change detection.
# ``lineNumber`` is deliberately excluded — moving a field up or down in a
# ``models.py`` is not a schema change.
_CONSTRAINT_KEYS: tuple[str, ...] = (
    "type",
    "args",
    "onDelete",
    "relatedName",
    "throughModel",
)

# Attributes that identify a relation target — used to detect "the same
# relation now points somewhere else". ``args`` is compared without regard to
# layout, like field args, and covers what the other keys do not (blank, null,
# db_constraint).
_RELATION_TARGET_KEYS: tuple[str, ...] = (
    "relatedModel",
    "relationKind",
    "onDelete",
    "throughModel",
    "relatedName",
    "args",
)


@dataclass
class FieldChange:
    """One field whose constraints/type changed between old and new."""

    model: str
    name: str
    changes: dict[str, dict[str, Any]]

    def to_dict(self) -> dict:
        return {"model": self.model, "name": self.name, "changes": self.changes}


@dataclass
class RelationChange:
    """One relation whose target/kind/on_delete changed."""

    model: str
    name: str
    changes: dict[str, dict[str, Any]]

    def to_dict(self) -> dict:
        return {"model": self.model, "name": self.name, "changes": self.changes}


@dataclass
class ModelFieldRef:
    """A scalar field belonging to a model — used for add/remove lists."""

    model: str
    name: str
    type: str

    def to_dict(self) -> dict:
        return {"model": self.model, "name": self.name, "type": self.type}


@dataclass
class ModelRelationRef:
    """A relation field belonging to a model — used for add/remove lists."""

    model: str
    name: str
    kind: str
    target: str

    def to_dict(self) -> dict:
        return {
            "model": self.model,
            "name": self.name,
            "kind": self.kind,
            "target": self.target,
        }


@dataclass
class DiffResult:
    """The full delta between two schema dumps."""

    added_models: list[str] = field(default_factory=list)
    removed_models: list[str] = field(default_factory=list)
    added_fields: list[ModelFieldRef] = field(default_factory=list)
    removed_fields: list[ModelFieldRef] = field(default_factory=list)
    changed_fields: list[FieldChange] = field(default_factory=list)
    added_relations: list[ModelRelationRef] = field(default_factory=list)
    removed_relations: list[ModelRelationRef] = field(default_factory=list)
    changed_relations: list[RelationChange] = field(default_factory=list)

    def is_empty(self) -> bool:
        """True when the two schemas are functionally identical."""
        return not any(
            (
                self.added_models,
                self.removed_models,
                self.added_fields,
                self.removed_fields,
                self.changed_fields,
                self.added_relations,
                self.removed_relations,
                self.changed_relations,
            )
        )

    def to_dict(self) -> dict:
        return {
            "addedModels": list(self.added_models),
            "removedModels": list(self.removed_models),
            "addedFields": [f.to_dict() for f in self.added_fields],
            "removedFields": [f.to_dict() for f in self.removed_fields],
            "changedFields": [f.to_dict() for f in self.changed_fields],
            "addedRelations": [r.to_dict() for r in self.added_relations],
            "removedRelations": [r.to_dict() for r in self.removed_relations],
            "changedRelations": [r.to_dict() for r in self.changed_relations],
        }


def _index_models(schema: Any) -> dict[str, dict]:
    """Flatten a schema dump to ``{app.Model: model_dict}``.

    ``schema`` accepts the full workspace dump, a bare ``{"apps": [...]}``
    payload, or the flat ``[{"app": ..., "model": ...}]`` list that
    ``list --format json`` writes. A list entry carries no fields, so a diff
    of two list dumps reports model additions and removals only — the only
    structural information that format contains. Unknown shapes yield an
    empty index rather than raising — the diff is deliberately forgiving so
    ``diff`` on an unrelated JSON file surfaces as "everything removed"
    instead of a traceback.
    """
    if isinstance(schema, list):
        out: dict[str, dict] = {}
        for entry in schema:
            if not isinstance(entry, dict):
                continue
            app_name = entry.get("app") or ""
            model_name = entry.get("model") or ""
            if not isinstance(app_name, str) or not isinstance(model_name, str):
                continue
            if not model_name:
                continue
            key = f"{app_name}.{model_name}" if app_name else model_name
            out[key] = {"name": model_name, "appName": app_name, "fields": []}
        return out
    out = {}
    apps = schema.get("apps") if isinstance(schema, dict) else None
    if not isinstance(apps, list):
        return out
    for app in apps:
        if not isinstance(app, dict):
            continue
        app_name = app.get("name") or ""
        for m in app.get("models", []) or []:
            if not isinstance(m, dict):
                continue
            model_name = m.get("name") or ""
            key = f"{app_name}.{model_name}" if app_name else model_name
            out[key] = m
    return out


def _split_fields(model: dict) -> tuple[dict[str, dict], dict[str, dict]]:
    """Return ``(scalars_by_name, relations_by_name)`` for a model dict."""
    scalars: dict[str, dict] = {}
    relations: dict[str, dict] = {}
    for f in model.get("fields", []) or []:
        if not isinstance(f, dict):
            continue
        name = f.get("name") or ""
        if f.get("isRelation"):
            relations[name] = f
        else:
            scalars[name] = f
    return scalars, relations


#: ORMs whose ``args`` are Python source. In the text of the other readers a
#: ``#`` is not a comment (Rails: ``DEFAULT -1 # 2``) and quotes can matter.
_PYTHON_ORMS = ("django", "sqlalchemy")


def _args_shape(args: Any, orm: str) -> str | None:
    """``args`` as the call it is, without its layout, or ``None``.

    ``args`` is the raw source between the field call's parentheses, so a
    formatter that wraps the call over several lines, adds a trailing comma or
    swaps ``'`` for ``"`` changes the text but not the field. The text is
    parsed as the argument list of a call and compared as a syntax tree;
    source that is not a Python argument list gives ``None``.
    """
    if not isinstance(args, str):
        return None
    try:
        # The newlines keep a trailing ``# comment`` from eating the ")".
        # The SQLAlchemy reader joins each argument onto one line, where a
        # ``#`` comment also swallows what follows: let it eat the ")".
        end = "" if orm == "sqlalchemy" else "\n"
        # ``'\d'`` in a validator is common: keep its SyntaxWarning quiet.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.dump(ast.parse(f"_(\n{args}{end})", mode="eval"))
    except (SyntaxError, ValueError, RecursionError):
        return None


def _same(key: str, ov: Any, nv: Any, orms: tuple[Any, Any]) -> bool:
    if ov == nv:
        return True
    if key != "args" or not all(orm in _PYTHON_ORMS for orm in orms):
        return False
    shape = _args_shape(ov, orms[0])
    return shape is not None and shape == _args_shape(nv, orms[1])


def _delta(
    old: dict, new: dict, keys: tuple[str, ...], orms: tuple[Any, Any]
) -> dict[str, dict[str, Any]]:
    """Return ``{key: {"old": ..., "new": ...}}`` for each key that differs.

    When both ``orms`` read Python, ``args`` that differ only in layout (line
    breaks, spacing, a trailing comma, quote style, comments) count as the
    same: like ``lineNumber``, reformatting a ``models.py`` is not a schema
    change.
    """
    out: dict[str, dict[str, Any]] = {}
    for k in keys:
        ov = old.get(k)
        nv = new.get(k)
        if not _same(k, ov, nv, orms):
            out[k] = {"old": ov, "new": nv}
    return out


def diff_schemas(old: Any, new: Any) -> DiffResult:
    """Compute the delta between two schema dumps.

    Inputs are the shapes :func:`_index_models` accepts: a full
    ``WorkspaceIndex.to_dict()`` payload (``scan --format json``) or the flat
    ``[{app, model}]`` list ``list --format json`` writes. Both are treated as
    read-only. When either input is a flat list dump, only model additions and
    removals are reported: that format has no field data, and comparing it
    with a full dump would mark every field as removed. For two full dumps,
    models are matched by ``app.Model`` key; fields and relations are matched
    by name inside the containing model. Fields present in one side and absent
    from the other are reported as added/removed — this tool does not attempt
    to detect renames (that requires heuristics the caller may not want).
    """
    result = DiffResult()

    old_models = _index_models(old)
    new_models = _index_models(new)

    added_keys = sorted(set(new_models) - set(old_models))
    removed_keys = sorted(set(old_models) - set(new_models))
    common_keys = sorted(set(old_models) & set(new_models))

    result.added_models = added_keys
    result.removed_models = removed_keys

    # A flat list dump carries no fields. Comparing it with a full dump would
    # read every field on the full side as removed, so stop at the model-level
    # answer both shapes can give. Model additions/removals stay valid.
    if isinstance(old, list) or isinstance(new, list):
        return result

    for key in common_keys:
        old_scalars, old_relations = _split_fields(old_models[key])
        new_scalars, new_relations = _split_fields(new_models[key])
        orms = (
            old_models[key].get("orm", "django"),
            new_models[key].get("orm", "django"),
        )

        for name in sorted(set(new_scalars) - set(old_scalars)):
            f = new_scalars[name]
            result.added_fields.append(
                ModelFieldRef(model=key, name=name, type=str(f.get("type", "")))
            )
        for name in sorted(set(old_scalars) - set(new_scalars)):
            f = old_scalars[name]
            result.removed_fields.append(
                ModelFieldRef(model=key, name=name, type=str(f.get("type", "")))
            )
        for name in sorted(set(old_scalars) & set(new_scalars)):
            delta = _delta(old_scalars[name], new_scalars[name], _CONSTRAINT_KEYS, orms)
            if delta:
                result.changed_fields.append(
                    FieldChange(model=key, name=name, changes=delta)
                )

        for name in sorted(set(new_relations) - set(old_relations)):
            f = new_relations[name]
            result.added_relations.append(
                ModelRelationRef(
                    model=key,
                    name=name,
                    kind=str(f.get("relationKind", "")),
                    target=str(f.get("relatedModel", "")),
                )
            )
        for name in sorted(set(old_relations) - set(new_relations)):
            f = old_relations[name]
            result.removed_relations.append(
                ModelRelationRef(
                    model=key,
                    name=name,
                    kind=str(f.get("relationKind", "")),
                    target=str(f.get("relatedModel", "")),
                )
            )
        for name in sorted(set(old_relations) & set(new_relations)):
            delta = _delta(
                old_relations[name],
                new_relations[name],
                _RELATION_TARGET_KEYS,
                orms,
            )
            if delta:
                result.changed_relations.append(
                    RelationChange(model=key, name=name, changes=delta)
                )

    return result


def format_diff(result: DiffResult, fmt: str = "text") -> str:
    """Render a :class:`DiffResult` as either human-readable text or JSON."""
    fmt = fmt.lower()
    if fmt == "json":
        return json.dumps(result.to_dict(), indent=2, ensure_ascii=False)
    if fmt == "text":
        return _diff_text(result)
    raise ValueError(f"Unknown format: {fmt!r}. Use text | json.")


def _diff_text(result: DiffResult) -> str:
    if result.is_empty():
        return "No schema changes."

    lines: list[str] = []

    def section(title: str) -> None:
        if lines:
            lines.append("")
        lines.append(title)

    if result.added_models:
        section("Added models:")
        for name in result.added_models:
            lines.append(f"  + {name}")
    if result.removed_models:
        section("Removed models:")
        for name in result.removed_models:
            lines.append(f"  - {name}")

    if result.added_fields:
        section("Added fields:")
        for f in result.added_fields:
            lines.append(f"  + {f.model}.{f.name}: {f.type}")
    if result.removed_fields:
        section("Removed fields:")
        for f in result.removed_fields:
            lines.append(f"  - {f.model}.{f.name}: {f.type}")
    if result.changed_fields:
        section("Changed fields:")
        for c in result.changed_fields:
            lines.append(f"  ~ {c.model}.{c.name}")
            for key, delta in c.changes.items():
                lines.append(f"      {key}: {delta['old']!r} -> {delta['new']!r}")

    if result.added_relations:
        section("Added relations:")
        for r in result.added_relations:
            lines.append(f"  + {r.model}.{r.name} -> {r.target} ({r.kind})")
    if result.removed_relations:
        section("Removed relations:")
        for r in result.removed_relations:
            lines.append(f"  - {r.model}.{r.name} -> {r.target} ({r.kind})")
    if result.changed_relations:
        section("Changed relations:")
        for rc in result.changed_relations:
            lines.append(f"  ~ {rc.model}.{rc.name}")
            for key, delta in rc.changes.items():
                lines.append(f"      {key}: {delta['old']!r} -> {delta['new']!r}")

    return "\n".join(lines)


# ``asdict`` is re-exported so tests can round-trip a DiffResult without
# depending on our to_dict shape if they'd rather compare raw dataclass state.
__all__ = [
    "DiffResult",
    "FieldChange",
    "RelationChange",
    "ModelFieldRef",
    "ModelRelationRef",
    "diff_schemas",
    "format_diff",
    "asdict",
]
