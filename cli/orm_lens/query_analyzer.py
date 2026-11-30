"""Static QuerySet usage analyzer — pure AST, no Django boot, no DB.

Walks every ``.py`` file in the workspace (skipping ``migrations/``, ``venv/``,
``node_modules/``, ``.git/`` and other hidden dirs) and extracts every call
of the form ``<ModelClassName>.objects.<qs_method>(...)`` where ``qs_method``
is one of ``filter``, ``exclude``, ``get``, ``order_by``, ``aggregate``.

Captured signals per usage site:
* keyword-arg names (field names, dropping ``__lookup`` suffixes)
* positional ``order_by`` string args (preserving the ``-`` prefix)
* ``advanced=True`` flag when the call contains a positional non-string
  arg (typically ``Q()``/``F()`` expressions) that we don't statically
  decompose

The analyzer proposes ``Meta.indexes`` entries by frequency:
* every field used in >=2 filter/exclude sites → single-field index candidate
* every co-occurrence in the SAME filter/exclude call → composite candidate
* every field appearing in >=2 order_by sites → order_by index candidate

Existing ``Meta.indexes`` are read from the parser output and returned so
callers can dedupe suggestions the user has already covered.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .models import (
    WorkspaceIndex,
    find_user_model,
    find_user_model_from_dict,
    resolve_related_tail,
)

QS_METHODS = frozenset({"filter", "exclude", "get", "order_by", "aggregate"})


def _iter_py_files(root: Path) -> Iterable[Path]:
    from .parser import iter_workspace_py_files  # local to avoid cycles
    return iter_workspace_py_files(root)


def _root_field(kwarg: str) -> str:
    """``user__email__iexact`` → ``user``. Plain ``user`` stays ``user``."""
    return kwarg.split("__", 1)[0]


def _canonical_pk(field: str, pk_name: str) -> str:
    """Fold the ``pk`` alias onto the real primary-key field name.

    Keeps any ``-`` prefix so ``order_by("-pk")`` stays a descending sort.
    """
    prefix, body = ("-", field[1:]) if field.startswith("-") else ("", field)
    return prefix + (pk_name if body == "pk" else body)


def _fk_column_aliases(model: Any) -> dict[str, str]:
    """``{"category_id": "category"}`` for each ForeignKey / OneToOneField.

    Django resolves a relation's column name and its field name to the same
    column, in ``filter()`` and in ``Meta.indexes`` alike. Only real relations
    of this model are mapped, and never over a field that is itself declared
    with the ``_id`` name, so a plain ``external_id`` keeps its own name.
    """
    declared = {f.name for f in model.all_fields()}
    return {
        f"{f.name}_id": f.name
        for f in model.all_fields()
        if f.relation_kind in _SELF_INDEXED_RELATIONS and f"{f.name}_id" not in declared
    }


def _canonical_field(field: str, pk_name: str, fk_aliases: dict[str, str]) -> str:
    """Fold ``pk`` and ``<fk>_id`` onto the field they name, keeping a ``-``."""
    field = _canonical_pk(field, pk_name)
    prefix, body = ("-", field[1:]) if field.startswith("-") else ("", field)
    return prefix + fk_aliases.get(body, body)


def _order_field(raw: str) -> str:
    """Normalise ``-created_at`` / ``created_at`` — keep the ``-`` prefix but
    strip any ``__`` lookup tail (rare but appears in ``order_by`` on JSONField)."""
    prefix = ""
    body = raw
    if body.startswith("-"):
        prefix = "-"
        body = body[1:]
    body = body.split("__", 1)[0]
    return prefix + body


def _unwrap_call_chain(node: ast.Call) -> list[ast.Call]:
    """For ``Foo.objects.filter(a=1).filter(b=2).order_by('c')`` return every
    Call node in the chain, outermost last. The receiver root (``Foo.objects``)
    must be identified separately via :func:`_chain_root`.
    """
    chain: list[ast.Call] = []
    cursor: ast.AST = node
    while isinstance(cursor, ast.Call):
        chain.append(cursor)
        func = cursor.func
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Call):
            cursor = func.value
        else:
            break
    chain.reverse()
    return chain


def _chain_root(outermost: ast.Call) -> tuple[str, ast.Attribute] | None:
    """Return ``(ModelClassName, .objects_attr_node)`` for the leftmost
    ``<Model>.objects`` in the chain, or ``None`` if the chain doesn't start
    with a ``<Name>.objects`` / ``<module>.<Name>.objects`` pattern.
    """
    cursor: ast.AST = outermost
    while isinstance(cursor, ast.Call):
        func = cursor.func
        if not isinstance(func, ast.Attribute):
            return None
        inner = func.value
        if isinstance(inner, ast.Call):
            cursor = inner
            continue
        # inner should be <Model>.objects
        if isinstance(inner, ast.Attribute) and inner.attr == "objects":
            model = _manager_owner_name(inner.value)
            if model is not None:
                return model, inner
        return None
    return None


def _manager_owner_name(node: ast.expr) -> str | None:
    """Class name in front of ``.objects``: ``Nap`` for ``Nap.objects`` and
    for ``models.Nap.objects`` / ``core.models.Nap.objects`` (projects that
    import the models module instead of the classes).
    """
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _kwarg_names(call: ast.Call) -> list[str]:
    return [kw.arg for kw in call.keywords if kw.arg is not None]


def _order_by_positionals(call: ast.Call) -> tuple[list[str], bool]:
    """Return (list of order_by strings, has_non_string_positional)."""
    strings: list[str] = []
    has_expr = False
    for arg in call.args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            strings.append(arg.value)
        else:
            has_expr = True
    return strings, has_expr


def _has_positional_expr(call: ast.Call) -> bool:
    """True if any positional arg exists that isn't a plain string constant
    — flags Q() / F() / subquery style advanced usage."""
    for arg in call.args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            continue
        return True
    return False


def _rel(root: Path, path: Path, line: int) -> str:
    try:
        rel = path.relative_to(root).as_posix()
    except ValueError:
        rel = path.as_posix()
    return f"{rel}:{line}"


def _existing_meta_indexes(meta: dict[str, str]) -> list[list[str]]:
    """Best-effort parse of ``Meta.indexes = [models.Index(fields=[...]), ...]``.

    ``meta`` values are raw source snippets (see parser). We regex the
    ``fields=[...]`` bit and pull each quoted field name. Returns a list of
    field-name lists (order preserved). Non-parseable entries are skipped.

    ``fields`` may be written as a list or a tuple, and both forms appear in
    real code — ``models.Index(fields=("a", "b"))`` is as common as the list.
    """
    raw = meta.get("indexes")
    if not raw:
        return []
    return _field_tuples(raw)


def _field_tuples(raw: str) -> list[list[str]]:
    """Every ``fields=[...]`` / ``fields=(...)`` group in a source snippet."""
    out: list[list[str]] = []
    for m in re.finditer(r"fields\s*=\s*[\[(]([^\])]*)[\])]", raw):
        fields = re.findall(r"['\"]([^'\"]+)['\"]", m.group(1))
        if fields:
            out.append(fields)
    return out


def _unique_constraint_tuples(meta: dict[str, str]) -> list[list[str]]:
    """Field groups from ``Meta.constraints`` that create a unique index.

    Only ``UniqueConstraint`` is counted. ``CheckConstraint`` creates no index,
    and a ``UniqueConstraint`` carrying ``expressions=`` indexes an expression
    rather than the bare columns, so it cannot satisfy a column lookup either.
    """
    raw = meta.get("constraints")
    if not raw:
        return []
    out: list[list[str]] = []
    for m in re.finditer(r"UniqueConstraint\s*\(", raw):
        out.extend(_field_tuples(_balanced_call_args(raw, m.end() - 1)))
    return out


def _balanced_call_args(raw: str, open_paren: int) -> str:
    """Text between ``raw[open_paren]`` and its matching ``)``.

    A regex cannot do this: a constraint's arguments contain their own
    parentheses (``fields=("a", "b")``, ``condition=Q(x=1)``), so any
    ``\\(.*?\\)`` stops at the first inner close and truncates the very
    ``fields=`` group we are here to read.
    """
    depth = 0
    for i in range(open_paren, len(raw)):
        ch = raw[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return raw[open_paren + 1 : i]
    return raw[open_paren + 1 :]


def _innermost_bracket_spans(raw: str) -> list[str]:
    """Contents of every bracket group that holds no further bracket.

    ``(("a", "b"), ("c",))`` yields the two inner groups; ``("a", "b")``
    yields itself. Written as a single left-to-right scan rather than a
    regex on purpose: the pattern this replaces nested a quantifier inside a
    quantifier and CodeQL flagged it as a ReDoS (alert #35, high). A scan is
    linear in the input no matter how the snippet is shaped.
    """
    spans: list[str] = []
    stack: list[tuple[int, bool]] = []  # (content start, saw a nested group)
    for i, ch in enumerate(raw):
        if ch in "([":
            for j in range(len(stack)):
                stack[j] = (stack[j][0], True)
            stack.append((i + 1, False))
        elif ch in ")]" and stack:
            start, had_child = stack.pop()
            if not had_child:
                spans.append(raw[start:i])
    return spans


def _unique_together_tuples(meta: dict[str, str]) -> list[list[str]]:
    """``Meta.unique_together`` groups — each one is backed by a unique index.

    Accepts both the single-group shorthand (``("a", "b")``) and the nested
    form (``(("a", "b"), ("c",))``) Django also allows.
    """
    raw = meta.get("unique_together")
    if not raw:
        return []
    out: list[list[str]] = []
    for span in _innermost_bracket_spans(raw):
        names = re.findall(r"['\"]([^'\"]+)['\"]", span)
        if names:
            out.append(names)
    if out:
        return out
    flat = re.findall(r"['\"]([^'\"]+)['\"]", raw)
    return [flat] if flat else []


_PK_TRUE_RE = re.compile(r"\bprimary_key\s*=\s*True\b")
_UNIQUE_TRUE_RE = re.compile(r"\bunique\s*=\s*True\b")
_DB_INDEX_TRUE_RE = re.compile(r"\bdb_index\s*=\s*True\b")
_DB_INDEX_FALSE_RE = re.compile(r"\bdb_index\s*=\s*False\b")

#: Django gives these their own index on the referencing column unless the
#: field explicitly opts out with ``db_index=False``. ManyToManyField is absent
#: on purpose — its indexes live on the through table, not on this model.
_SELF_INDEXED_RELATIONS = frozenset({"ForeignKey", "OneToOneField"})


def primary_key_field(model: Any) -> str:
    """The model's primary-key field name — the explicit one, or ``id``."""
    for f in model.all_fields():
        if _PK_TRUE_RE.search(f.args or ""):
            return f.name
    return "id"


def _indexed_single_fields(model: Any) -> set[str]:
    """Field names that already sit behind an index, so needing no proposal.

    Covers what Django indexes without being asked (#60): the primary key,
    ``db_index=True``, ``unique=True``, and the referencing column of a
    ForeignKey / OneToOneField. Leading columns of a composite index count
    too — a B-tree on ``(a, b)`` answers a lookup on ``a`` alone.
    """
    pk = primary_key_field(model)
    # ``pk`` is an alias Django resolves to whatever the primary key is, so a
    # filter written either way hits the same already-indexed column.
    out: set[str] = {pk, "pk"}
    for f in model.all_fields():
        args = f.args or ""
        has_own_index = (
            _PK_TRUE_RE.search(args)
            or _UNIQUE_TRUE_RE.search(args)
            or _DB_INDEX_TRUE_RE.search(args)
            or (
                f.relation_kind in _SELF_INDEXED_RELATIONS
                and not _DB_INDEX_FALSE_RE.search(args)
            )
        )
        if has_own_index:
            out.add(f.name)
    for group in _covered_field_groups(model):
        if group:
            out.add(group[0])
    return out


def _unique_single_fields(model: Any) -> set[str]:
    """Columns whose equality lookup already returns at most one row.

    The primary key, ``primary_key=True`` / ``unique=True`` fields and
    ``OneToOneField`` columns. A composite index led by one of these earns
    nothing: the equality on that column alone has already narrowed the scan
    to a single row, so the remaining columns never see a second row (#269).
    ``db_index=True`` and plain ``ForeignKey`` columns are *not* here — they
    are indexed but not unique, so a composite over them can still pay.

    ``<field>_id`` spellings are folded onto the relation name, like the
    lookups (#225), so a combo written either way is recognised.
    """
    out: set[str] = {primary_key_field(model), "pk"}
    aliases = _fk_column_aliases(model)
    for f in model.all_fields():
        args = f.args or ""
        if (
            _PK_TRUE_RE.search(args)
            or _UNIQUE_TRUE_RE.search(args)
            or f.relation_kind == "OneToOneField"
        ):
            out.add(f.name)
            out.add(aliases.get(f.name, f.name))
    return out


def _covered_field_groups(model: Any) -> list[list[str]]:
    """Every multi-column index the model already declares, in Meta.

    ``<fk>_id`` column names are folded onto the relation's field name so a
    group written either way matches the lookups (#225).
    """
    meta = model.index_options()
    aliases = _fk_column_aliases(model)
    return [
        [aliases.get(f, f) for f in (name.lstrip("-") for name in group)]
        for group in (
            *_existing_meta_indexes(meta),
            *_unique_together_tuples(meta),
            *_unique_constraint_tuples(meta),
        )
    ]


class _Collector(ast.NodeVisitor):
    def __init__(self, target_name: str, file_path: Path, root: Path) -> None:
        self.target = target_name
        self.file_path = file_path
        self.root = root
        # per-method usage rows
        self.filter_sites: list[dict[str, Any]] = []
        self.exclude_sites: list[dict[str, Any]] = []
        self.get_sites: list[dict[str, Any]] = []
        self.order_by_sites: list[dict[str, Any]] = []
        self.aggregate_sites: list[dict[str, Any]] = []
        # visited call-node ids so we don't double-count nested chain calls
        self._visited: set[int] = set()

    def visit_Call(self, node: ast.Call) -> None:
        if id(node) not in self._visited:
            self._maybe_process_chain(node)
        self.generic_visit(node)

    def _maybe_process_chain(self, outermost: ast.Call) -> None:
        root = _chain_root(outermost)
        if root is None:
            return
        model_name, _root_attr = root
        if model_name != self.target:
            return
        chain = _unwrap_call_chain(outermost)
        for call in chain:
            self._visited.add(id(call))
        for call in chain:
            self._record(call)

    def _record(self, call: ast.Call) -> None:
        func = call.func
        if not isinstance(func, ast.Attribute):
            return
        method = func.attr
        if method not in QS_METHODS:
            return
        site = _rel(self.root, self.file_path, call.lineno)

        if method in ("filter", "exclude", "get"):
            kwargs = _kwarg_names(call)
            fields = [_root_field(k) for k in kwargs]
            advanced = _has_positional_expr(call)
            row: dict[str, Any] = {
                "site": site,
                "fields": fields,
            }
            if advanced:
                row["advanced"] = True
            if method == "filter":
                self.filter_sites.append(row)
            elif method == "exclude":
                self.exclude_sites.append(row)
            else:
                self.get_sites.append(row)
        elif method == "order_by":
            strings, has_expr = _order_by_positionals(call)
            row = {
                "site": site,
                "fields": [_order_field(s) for s in strings],
            }
            if has_expr:
                row["advanced"] = True
            self.order_by_sites.append(row)
        elif method == "aggregate":
            kwargs = _kwarg_names(call)
            row = {
                "site": site,
                "fields": [_root_field(k) for k in kwargs if k],
            }
            if _has_positional_expr(call):
                row["advanced"] = True
            self.aggregate_sites.append(row)


def _summarise_filter_like(
    sites: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (single_field_usages, composite_usages) for filter/exclude/get.

    * single_field_usages: one row per distinct field, with occurrence count
      across all sites (each field counted once per site).
    * composite_usages: one row per distinct multi-field combo that appears
      in a single call, with occurrence count across sites.
    """
    single_counts: dict[str, int] = defaultdict(int)
    single_example: dict[str, str] = {}
    composite_counts: dict[tuple[str, ...], int] = defaultdict(int)
    composite_example: dict[tuple[str, ...], str] = {}

    for row in sites:
        fields = row["fields"]
        seen_this_site: set[str] = set()
        for f in fields:
            if f in seen_this_site:
                continue
            seen_this_site.add(f)
            single_counts[f] += 1
            single_example.setdefault(f, row["site"])
        if len(seen_this_site) >= 2:
            combo = tuple(sorted(seen_this_site))
            composite_counts[combo] += 1
            composite_example.setdefault(combo, row["site"])

    singles = [
        {"field": field, "sites": count, "example": single_example[field]}
        for field, count in sorted(
            single_counts.items(), key=lambda kv: (-kv[1], kv[0])
        )
    ]
    composites = [
        {
            "field": list(combo),
            "sites": count,
            "example": composite_example[combo],
            "composite": True,
        }
        for combo, count in sorted(
            composite_counts.items(), key=lambda kv: (-kv[1], kv[0])
        )
    ]
    return singles, composites


def _summarise_order_by(sites: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts: dict[str, int] = defaultdict(int)
    example: dict[str, str] = {}
    for row in sites:
        for f in row["fields"]:
            counts[f] += 1
            example.setdefault(f, row["site"])
    return [
        {"field": f, "sites": c, "example": example[f]}
        for f, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


def _propose_indexes(
    filter_singles: list[dict[str, Any]],
    filter_composites: list[dict[str, Any]],
    order_by_summary: list[dict[str, Any]],
    existing: list[list[str]],
    already_indexed: set[str] | None = None,
    covered_groups: list[list[str]] | None = None,
    unique_fields: set[str] | None = None,
    *,
    indexable_fields: set[str],
) -> list[dict[str, Any]]:
    """Turn the frequency tables into concrete ``Meta.indexes`` suggestions.

    Rules:
    * every field in a proposal must be a column on the target model's table.
    * composite filter combos with >=2 sites take priority over their
      individual-field siblings (a composite index covers single-field
      lookups on the leading column too).
    * single-field filter usage needs >=2 sites to warrant its own index.
    * a composite combo containing a unique single column — the primary key,
      a ``unique=True`` field, a ``OneToOneField`` — is dropped: the equality
      on that column already returns at most one row (#269).
    * every order_by field with >=2 sites gets a proposal (unless an
      existing or already-proposed index covers the same column; direction
      does not distinguish them, since a B-tree serves both).

    Existing ``Meta.indexes`` are dedup'd by exact field-list match, and
    ``already_indexed`` drops anything Django indexes on its own — primary
    key, ``db_index=True``, ``unique=True``, foreign keys, unique constraints
    (#60). Suggesting an index that exists is worse than silence: it teaches
    people the tool has not read their model.
    """
    covered = already_indexed or set()
    unique = unique_fields or set()
    existing_set = {tuple(x) for x in existing}
    # Every column group already backed by an index, whichever Meta option
    # declared it — indexes, unique_together or a UniqueConstraint. Kept in
    # declared order, because a B-tree is usable by any leftmost prefix of
    # its columns and that order is what says which prefixes exist (#426).
    existing_groups = [list(x) for x in (covered_groups or existing)]
    proposed: list[dict[str, Any]] = []
    covered_leaders: set[str] = set()
    # Bare column names already proposed as a single-column index. ``-field``
    # and ``field`` are the same index to a B-tree, so the sign must not make
    # the order_by pass propose a second one.
    proposed_singles: set[str] = set()

    for combo in filter_composites:
        if combo["sites"] < 2:
            continue
        fields = combo["field"]
        if not indexable_fields.issuperset(fields):
            continue
        key = tuple(fields)
        if key in existing_set:
            continue
        # An existing index answers this combo when the combo's columns are
        # a leftmost prefix of it: (city, status, total) already serves a
        # filter on city and status. Within the prefix the order is free —
        # these are all equalities — so compare the prefix as a set (#426).
        if any(set(fields) == set(grp[: len(fields)]) for grp in existing_groups):
            continue
        # The equality on a unique column already narrows the scan to one row,
        # so the columns after it are never reached.
        if unique.intersection(fields):
            continue
        proposed.append(
            {
                "fields": fields,
                "reason": f"{combo['sites']} composite filter sites",
            }
        )
        covered_leaders.add(fields[0])

    for single in filter_singles:
        if single["sites"] < 2:
            continue
        field = single["field"]
        if field not in indexable_fields:
            continue
        key = (field,)
        if key in existing_set:
            continue
        if field in covered_leaders or field in covered:
            continue
        proposed.append(
            {
                "fields": [field],
                "reason": f"{single['sites']} filter sites",
            }
        )
        proposed_singles.add(field)

    for row in order_by_summary:
        if row["sites"] < 2:
            continue
        field = row["field"]
        bare_field = field.lstrip("-")
        if bare_field not in indexable_fields:
            continue
        key = (field,)
        if key in existing_set:
            continue
        # order_by keeps its ``-`` prefix; the index behind it is the same one
        # either direction, so strip it before asking whether it exists.
        if bare_field in covered:
            continue
        # Don't duplicate a filter proposal, or the opposite sort direction,
        # on the same column.
        if bare_field in proposed_singles:
            continue
        proposed.append(
            {
                "fields": [field],
                "reason": f"{row['sites']} order_by sites",
            }
        )
        proposed_singles.add(bare_field)

    return proposed


def suggest_indexes(
    app_label: str,
    model_name: str,
    root: str,
    index: WorkspaceIndex | None = None,
    include_tests: bool = False,
) -> dict[str, Any]:
    """Analyse the workspace for QuerySet usage of ``app_label.model_name``.

    Returns the dict shape documented in the MCP tool spec. If the model
    isn't found in the parsed workspace, returns an ``error`` key rather
    than raising — matches the existing tool conventions.
    """
    from .parser import DEFAULT_EXCLUDES, scan_workspace

    if index is None:
        index = scan_workspace(root, DEFAULT_EXCLUDES)

    # Resolve target model (case-sensitive on class name, case-sensitive app).
    target_model = None
    for app in index.apps:
        if app.name != app_label:
            continue
        for m in app.models:
            if m.name == model_name:
                target_model = m
                break
        if target_model:
            break

    if target_model is None:
        return {
            "target": f"{app_label}.{model_name}",
            "error": "model not found in workspace",
        }

    root_path = Path(root).resolve()
    collector = None

    all_filter: list[dict[str, Any]] = []
    all_exclude: list[dict[str, Any]] = []
    all_get: list[dict[str, Any]] = []
    all_order_by: list[dict[str, Any]] = []
    all_aggregate: list[dict[str, Any]] = []

    for py in _iter_py_files(root_path):
        if not include_tests:
            try:
                rel = py.relative_to(root_path)
            except ValueError:
                rel = py
            if _is_test_file(rel):
                continue
        try:
            source = py.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Cheap textual pre-filter — skip files that don't mention the model
        # name at all. Massive speed-up on large workspaces.
        if model_name not in source:
            continue
        try:
            tree = ast.parse(source, filename=str(py))
        except SyntaxError:
            continue
        collector = _Collector(model_name, py, root_path)
        collector.visit(tree)
        all_filter.extend(collector.filter_sites)
        all_exclude.extend(collector.exclude_sites)
        all_get.extend(collector.get_sites)
        all_order_by.extend(collector.order_by_sites)
        all_aggregate.extend(collector.aggregate_sites)

    # ``pk`` is an alias for the real primary-key column, so ``filter(pk=…)``
    # and ``filter(id=…)`` are the same lookup and must not be counted as two
    # different fields (#60). ``category_id`` and ``category`` are the same
    # foreign-key column in the same way (#225).
    pk_name = primary_key_field(target_model)
    fk_aliases = _fk_column_aliases(target_model)
    for bucket in (all_filter, all_exclude, all_get, all_order_by, all_aggregate):
        for row in bucket:
            row["fields"] = [_canonical_field(f, pk_name, fk_aliases) for f in row["fields"]]

    filter_singles, filter_composites = _summarise_filter_like(
        all_filter + all_exclude + all_get
    )
    order_by_summary = _summarise_order_by(all_order_by)
    aggregate_summary = _summarise_order_by(all_aggregate)  # same shape

    existing = _existing_meta_indexes(target_model.index_options())
    already_indexed = _indexed_single_fields(target_model)
    # Reverse lookups aren't declared fields; many-to-many fields use another
    # table, and a key lookup inside a JSON value needs a GIN or expression
    # index, not a plain one. Keep all three in the usage counts, but never
    # suggest indexing them.
    indexable_fields = {pk_name} | {
        f.name
        for f in target_model.all_fields()
        if f.relation_kind != "ManyToManyField" and f.type != "JSONField"
    }
    proposed = _propose_indexes(
        filter_singles,
        filter_composites,
        order_by_summary,
        [[fk_aliases.get(f, f) for f in group] for group in existing],
        already_indexed,
        _covered_field_groups(target_model),
        _unique_single_fields(target_model),
        indexable_fields=indexable_fields,
    )

    filter_usages: list[dict[str, Any]] = list(filter_singles)
    filter_usages.extend(filter_composites)

    return {
        "target": f"{app_label}.{model_name}",
        "filter_usages": filter_usages,
        "exclude_usages": _sites_to_summary(all_exclude),
        "get_usages": _sites_to_summary(all_get),
        "order_by_usages": order_by_summary,
        "aggregate_usages": aggregate_summary,
        "proposed_indexes": proposed,
        "existing_meta_indexes": existing,
        # Why a hot field may carry no proposal. Without this the output is
        # indistinguishable from the analyzer having missed the usage.
        "already_indexed": sorted(already_indexed),
    }


def _sites_to_summary(sites: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compact per-field summary of an exclude/get bucket."""
    counts: dict[str, int] = defaultdict(int)
    example: dict[str, str] = {}
    for row in sites:
        seen: set[str] = set()
        for f in row["fields"]:
            if f in seen:
                continue
            seen.add(f)
            counts[f] += 1
            example.setdefault(f, row["site"])
    return [
        {"field": f, "sites": c, "example": example[f]}
        for f, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


# ---------------------------------------------------------------------------
# N+1 detector
# ---------------------------------------------------------------------------
#
# The detector walks every ``.py`` file in the workspace (skipping the same
# directories the index analyzer skips), finds ``for ... in <queryset>:``
# loops, and flags attribute-chain accesses against the loop target that
# hit a related object (ForeignKey / OneToOne / ManyToMany / reverse FK)
# without a corresponding ``select_related`` / ``prefetch_related`` clause
# on the source queryset.
#
# Heuristic: if the schema is provided, only known relation attributes on
# the loop-target's model trigger high-confidence findings. Without a
# schema (or when the source model can't be resolved) the detector falls
# back to structural cues (``.all()`` / ``_set`` suffix / long attribute
# chains) at medium confidence.

# QuerySet source methods that (a) commonly return a lazily-evaluated
# queryset iterated in a for-loop, and (b) accept ``select_related`` /
# ``prefetch_related`` chains after them.
_QS_SOURCE_METHODS = frozenset({
    "all", "filter", "exclude", "annotate", "distinct", "order_by",
    "values", "values_list", "reverse", "none", "iterator",
    "only", "defer", "using",
})

_PROJECTION_METHODS = frozenset({"values", "values_list"})

_SUBQUERY_EXPRESSIONS = ("Subquery", "Exists")
_LAZY_QS_METHODS = (_QS_SOURCE_METHODS - {"iterator"}) | {
    "alias", "dates", "datetimes", "difference", "extra", "intersection", "prefetch_related",
    "select_for_update", "select_related", "union",
}

# Documented QuerySet operations; manager factories and create/get-or-create/raw are excluded.
_MANAGER_METHODS = frozenset({
    "aaggregate", "abulk_create", "abulk_update", "acontains", "acount", "adelete",
    "aearliest", "aexists", "aexplain", "afirst", "aget", "aggregate", "ain_bulk", "aiterator",
    "alast", "alatest", "alias", "all", "annotate", "aupdate", "aupdate_or_create",
    "bulk_create", "bulk_update", "contains", "count", "dates", "datetimes", "defer", "delete",
    "difference", "distinct", "earliest", "exclude", "exists", "explain", "extra", "filter",
    "first", "get", "in_bulk", "intersection", "iterator", "last", "latest", "none", "only",
    "order_by", "prefetch_related", "reverse", "select_for_update", "select_related", "union",
    "update", "update_or_create", "using", "values", "values_list",
})


# RelatedManager-only mutators. _MANAGER_METHODS leaves them out on purpose
# (no QuerySet has them, and no eager loading serves them), but the
# attribute-chain fallback used to catch ``interface.vdcs.set(...)`` as a
# relation read and suggest a prefetch. QuerySet writes such as update() and
# delete() stay findings: they are documented manager operations that bypass
# the prefetch cache.
_RELATED_WRITE_METHODS = frozenset({
    "add", "remove", "set", "clear", "create", "get_or_create",
    "aadd", "aremove", "aset", "aclear", "acreate", "aget_or_create",
})

# Django model instance internals and dunders are never ORM relations.
_MODEL_INTERNALS = frozenset({"_meta", "_state", "_prefetched_objects_cache"})


def _is_test_file(rel: Path) -> bool:
    """Test modules and anything under a ``tests`` / ``test`` directory.

    A query per row in a test is not a production N+1, and these files were
    a steady source of noise on real projects.
    """
    name = rel.name
    if name in ("tests.py", "conftest.py") or name.startswith("test_") or name.endswith("_test.py"):
        return True
    return any(part in ("tests", "test") for part in rel.parts[:-1])


def _manager_chain_uses_prefetch_cache(operations: tuple[str, ...]) -> bool:
    """Only cache readers preserve coverage; a queryset's second all() clones."""
    return all(
        operation in ("count", "exists", "contains", "acount", "aexists", "acontains")
        or index == 0 and operation == "all"
        for index, operation in enumerate(operations)
    )


def _manager_bypass_fix(path: str, operations: tuple[str, ...]) -> str:
    """Suggest a stored list for simple filtered reads with a list equivalent."""
    if operations[0] == "all":
        operations = operations[1:]
    takes_first = operations[-1] in ("first", "afirst")
    filters = operations[:-1] if takes_first else operations
    if filters and all(operation in ("filter", "exclude") for operation in filters):
        fix = (
            f'Batch the filtered `{path}` with `Prefetch("{path}", queryset=..., to_attr=...)`'
            ' and read the stored list in the loop.'
        )
        if takes_first:
            fix += " Preserve the original ordering and use None if the list is empty."
        return fix
    return f"Move or batch the per-row operation on `{path}`."


# When the attribute name matches this suffix pattern we treat it as a
# reverse FK / M2M reverse manager (``post.comment_set.all()`` etc.) so
# even without a schema we can confidently flag it.
_REVERSE_MANAGER_SUFFIX = re.compile(r"_set$")
# ``null=True`` among a field's arguments.
_NULL_TRUE = re.compile(r"\bnull\s*=\s*True\b")


@dataclass
class NPlusOneFinding:
    """A single N+1 anti-pattern finding.

    All paths are project-root relative (POSIX separators) so tools can
    render clickable ``path:line`` links irrespective of the host OS.
    """

    file: str
    line: int
    loop_var: str
    queryset_var: str
    accessed: list[str]
    suggested_fix: str
    confidence: str  # "high" | "medium"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _rel_posix(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _iter_py_files_broad(root: Path) -> Iterable[Path]:
    """Like :func:`_iter_py_files` but also skips ``site-packages`` and any
    directory named after a common vendored-dep root. Used by the N+1
    scanner which walks every ``.py`` file, not just ``models.py``.
    """
    from .parser import iter_workspace_py_files  # local to avoid cycles
    return iter_workspace_py_files(
        root, extra_skip=frozenset({"site-packages", "dist", "build", "eggs"})
    )


def _attr_chain(node: ast.AST) -> list[str] | None:
    """Flatten an ``ast.Attribute`` chain rooted at an ``ast.Name`` into a
    ``[name, attr1, attr2, ...]`` list. Returns ``None`` when the root
    isn't a plain ``ast.Name``.
    """
    parts: list[str] = []
    cursor: ast.AST = node
    while isinstance(cursor, ast.Attribute):
        parts.append(cursor.attr)
        cursor = cursor.value
    if not isinstance(cursor, ast.Name):
        return None
    parts.append(cursor.id)
    parts.reverse()
    return parts


def _call_method_name(node: ast.Call) -> str | None:
    """Return the method name of a method-call ``x.y(...)`` — i.e. the
    ``y``. Returns ``None`` for bare-function calls (``f(...)``).
    """
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _collect_call_chain_methods(node: ast.AST) -> list[tuple[str, ast.Call]]:
    """Walk backwards through a method-chain ``a.b().c().d()`` and yield
    ``(method_name, call_node)`` tuples in call order (innermost first).

    This is a superset of :func:`_unwrap_call_chain` — it handles chains
    where the root isn't a ``Call`` (e.g. ``qs.filter(x=1).all()`` where
    ``qs`` is a bare Name). Used by the N+1 scanner to walk any chain
    hanging off a queryset variable.
    """
    out: list[tuple[str, ast.Call]] = []
    cursor: ast.AST = node
    while True:
        # QuerySet slicing preserves laziness and the underlying method chain.
        # Unwrap slices wherever they occur in the chain, while leaving indexed
        # access alone because it resolves to a model instance.
        while isinstance(cursor, ast.Subscript) and isinstance(cursor.slice, ast.Slice):
            cursor = cursor.value
        if not isinstance(cursor, ast.Call):
            break
        method = _call_method_name(cursor)
        if method is None:
            break
        out.append((method, cursor))
        func = cursor.func
        if isinstance(func, ast.Attribute):
            cursor = func.value
        else:
            break
    out.reverse()
    return out


def _prefetch_queryset_paths(prefetch: ast.Call, lookup: str) -> set[str]:
    """Eager paths that ``Prefetch(lookup, queryset=...)`` loads below ``lookup``.

    ``Prefetch("items", queryset=OrderItem.objects.select_related("product"))``
    also loads ``items__product``: a loop over ``order.items.all()`` reading
    ``item.product`` is served from the cache. Only an inline queryset chain is
    read; a queryset held in a variable is not followed.
    """
    queryset = next((kw.value for kw in prefetch.keywords if kw.arg == "queryset"), None)
    if queryset is None and len(prefetch.args) > 1:
        queryset = prefetch.args[1]
    if not isinstance(queryset, ast.Call):
        return set()
    select, nested = _chain_prefetch_args(_collect_call_chain_methods(queryset), full_paths=True)
    return {f"{lookup}__{path}" for path in select | nested if path != "*"}


def _chain_prefetch_args(
    chain: list[tuple[str, ast.Call]],
    *,
    full_paths: bool = False,
) -> tuple[set[str], set[str]]:
    """Collect all string literal args passed to ``select_related`` /
    ``prefetch_related`` calls in ``chain``. Returns ``(select, prefetch)``.
    ``full_paths`` retains lookup tails for nested coverage checks.

    ``.select_related()`` with no args is a "follow every FK" spanner —
    represented by the wildcard token ``"*"``. An empty ``prefetch_related()``
    adds no lookups.
    """
    select_set: set[str] = set()
    prefetch_set: set[str] = set()
    for method, call in chain:
        if method == "select_related":
            if not call.args and not call.keywords:
                select_set.add("*")
            for arg in call.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    select_set.add(arg.value if full_paths else arg.value.split("__", 1)[0])
        elif method == "prefetch_related":
            for arg in call.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    prefetch_set.add(arg.value if full_paths else arg.value.split("__", 1)[0])
                # Prefetch("comments", queryset=...) → first positional arg is the lookup
                elif isinstance(arg, ast.Call):
                    for inner in arg.args:
                        if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                            lookup = inner.value
                            has_alias = any(
                                keyword.arg == "to_attr" and not (
                                    isinstance(keyword.value, ast.Constant) and not keyword.value.value
                                )
                                for keyword in arg.keywords
                            )
                            if full_paths and has_alias:
                                # Only the final lookup is stored on the alias.
                                lookup = lookup.rpartition("__")[0]
                            if lookup:
                                prefetch_set.add(lookup if full_paths else lookup.split("__", 1)[0])
                            if full_paths and lookup and not has_alias:
                                prefetch_set |= _prefetch_queryset_paths(arg, lookup)
                            break
    return select_set, prefetch_set


def _chain_model_root(chain: list[tuple[str, ast.Call]]) -> str | None:
    """If the chain begins at ``<Model>.objects.<method>(...)`` return
    ``Model``, else ``None``.
    """
    if not chain:
        return None
    _method, first_call = chain[0]
    func = first_call.func
    if not isinstance(func, ast.Attribute):
        return None
    inner = func.value
    if isinstance(inner, ast.Attribute) and inner.attr == "objects":
        return _manager_owner_name(inner.value)
    return None


def _chain_source_method(chain: list[tuple[str, ast.Call]]) -> str | None:
    """First method name in the chain (``all`` / ``filter`` / ...)."""
    if not chain:
        return None
    return chain[0][0]


def _projects_rows(chain: list[tuple[str, ast.Call]]) -> bool:
    return any(method in _PROJECTION_METHODS for method, _ in chain)


def _assignment_values(
    target: ast.expr, value: ast.expr | None,
) -> Iterable[tuple[str, ast.expr | None]]:
    """Pair assigned names with their values when unpacking is statically known."""
    if isinstance(target, ast.Name):
        yield target.id, value
    elif isinstance(target, ast.Starred):
        yield from _assignment_values(target.value, None)
    elif isinstance(target, (ast.Tuple, ast.List)):
        if (
            isinstance(value, (ast.Tuple, ast.List))
            and len(target.elts) == len(value.elts)
            and not any(isinstance(item, ast.Starred) for item in (*target.elts, *value.elts))
        ):
            for item, item_value in zip(target.elts, value.elts):
                yield from _assignment_values(item, item_value)
        else:
            for item in target.elts:
                yield from _assignment_values(item, None)


class _QuerySetTracker(ast.NodeVisitor):
    """Collects assignments of the form ``qs = <Model>.objects.<chain>``
    within a single AST. Later loops that iterate ``qs`` are cross-checked
    against the captured chain to see if it already has select/prefetch.

    Bindings follow source order and account for branches of an if statement.
    Assignments inside nested scopes are tracked separately by the scanner.
    """

    def __init__(self) -> None:
        # name -> (chain, model_root_name_or_None)
        self.bindings: dict[str, tuple[list[tuple[str, ast.Call]], str | None]] = {}
        self.model_assignments: dict[str, tuple[int, list[tuple[str, ast.Call]], str | None]] = {}

    def chain_for(self, node: ast.AST) -> list[tuple[str, ast.Call]]:
        chain = _collect_call_chain_methods(node)
        receiver = node
        if chain:
            func = chain[0][1].func
            assert isinstance(func, ast.Attribute)
            receiver = func.value
        while isinstance(receiver, ast.Subscript) and isinstance(receiver.slice, ast.Slice):
            receiver = receiver.value
        # Aliases and slices preserve model bindings. A projected receiver also
        # stays projected through queryset chaining; otherwise new calls extend
        # the bound chain, so `qs = qs.order_by(...)` keeps its select_related.
        if isinstance(receiver, ast.Name):
            binding = self.bindings.get(receiver.id)
            if binding is not None:
                if not chain or _projects_rows(binding[0]):
                    return binding[0]
                # An unrooted binding with no preload, such as `self.get_queryset()`,
                # adds nothing to check against; the new calls alone keep the loop checked.
                if (
                    binding[1] is None
                    and _chain_source_method(binding[0]) not in _QS_SOURCE_METHODS
                    and not any(_chain_prefetch_args(binding[0]))
                ):
                    return chain
                return binding[0] + chain
        return chain

    def visit_Assign(self, node: ast.Assign) -> None:
        # Resolve each right-hand side before rebinding any target, e.g. a, b = b, a.
        assignments = [
            (name, self.chain_for(value) if value is not None else [])
            for target in node.targets
            for name, value in _assignment_values(target, node.value)
        ]
        for name, chain in assignments:
            self._bind(name, chain, node.lineno)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None and isinstance(node.target, ast.Name):
            self._bind(node.target.id, self.chain_for(node.value), node.lineno)

    def _bind(self, name: str, chain: list[tuple[str, ast.Call]], lineno: int) -> None:
        if chain:
            model_root = _chain_model_root(chain)
            self.bindings[name] = (chain, model_root)
            if not _projects_rows(chain) and (
                model_root is not None or _chain_source_method(chain) in _QS_SOURCE_METHODS
            ):
                self.model_assignments[name] = (lineno, chain, model_root)
        else:
            self.bindings.pop(name, None)

    def visit_If(self, node: ast.If) -> None:
        self.walk_if(node, self)

    def walk_if(self, node: ast.If, visitor: ast.NodeVisitor) -> bool:
        """Visit each branch and keep only the bindings that can reach the join."""
        visitor.visit(node.test)
        before = self.bindings
        continuing = []
        for branch in (node.body, node.orelse):
            self.bindings = before.copy()
            for stmt in branch:
                if isinstance(stmt, ast.If):
                    if not self.walk_if(stmt, visitor):
                        break
                else:
                    visitor.visit(stmt)
                    if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                        break
            else:
                continuing.append(self.bindings)
        if not continuing:
            self.bindings = before
            return False
        self.bindings = continuing[0]
        if len(continuing) == 2:
            left, right = continuing
            self.bindings = {}
            for name in left.keys() | right.keys():
                first, second = left.get(name), right.get(name)
                # Suppress the loop only when both continuing paths project.
                if second is not None and _projects_rows(second[0]):
                    binding = first
                elif (
                    (first is not None and _projects_rows(first[0]))
                    or (second is not None and (second != before.get(name) or first is None))
                ):
                    binding = second
                else:
                    binding = first
                if binding is not None:
                    self.bindings[name] = binding
        return True

    # A prepass for global bindings and helper returns stays in its own scope.
    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        pass

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        pass

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        pass


class _LocalReturnTracker(_QuerySetTracker):
    """Resolve return expressions against the bindings visible at each return."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[tuple[list[tuple[str, ast.Call]], str | None]] = []

    def visit_Return(self, node: ast.Return) -> None:
        if node.value is None:
            return
        chain = self.chain_for(node.value)
        model_root = _chain_model_root(chain)
        if chain and (
            isinstance(node.value, ast.Name)
            or model_root is not None
            or _chain_source_method(chain) in _QS_SOURCE_METHODS
        ):
            self.results.append((chain, model_root))


def _helper_call_name(node: ast.AST) -> tuple[str | None, bool]:
    """Innermost callee of a call chain, when it is a plain helper.

    Returns ``(name, already_in_chain)``:

    * ``recent()`` / ``recent().select_related(...)`` → ``("recent", False)``.
      A bare-``Name`` call has no attribute to name it, so
      :func:`_collect_call_chain_methods` never records it — the caller must
      not drop a chain element for it.
    * ``self.get_queryset()`` → ``("get_queryset", True)``. This one *is*
      recorded as the first chain element, so the caller drops it before
      splicing the helper's own chain in.
    * ``Post.objects.filter()`` → ``(None, False)``. Model-rooted chains are
      resolved the normal way and must not come through here.
    """
    cursor: ast.AST = node
    while isinstance(cursor, ast.Call):
        func = cursor.func
        if isinstance(func, ast.Name):
            return func.id, False
        if isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name) and func.value.id in ("self", "cls"):
                return func.attr, True
            cursor = func.value
            continue
        break
    return None, False


class _ReturnedQuerySetTracker(ast.NodeVisitor):
    """Maps a function or method name to the QuerySet chain it returns.

    This is what lifts the detector out of one function at a time. The shape
    it exists for is ordinary Django::

        def recent():
            return Post.objects.filter(published=True)

        for post in recent():          # <- source is a call, not a chain
            print(post.author.name)    # <- still an N+1

    Resolution is by bare name and deliberately shallow: one hop, same
    module, one representative return chain. ``self.get_queryset()`` matches
    a ``get_queryset`` defined anywhere in the file, which is right for the
    overwhelmingly common one-view-per-name case.
    """

    def __init__(self) -> None:
        # name -> (chain, model_root_name_or_None, formal_parameters)
        self.returns: dict[str, tuple[list[tuple[str, ast.Call]], str | None, ast.arguments]] = {}
        self.model_assignments: dict[
            ast.FunctionDef, dict[str, tuple[int, list[tuple[str, ast.Call]], str | None]]
        ] = {}

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        local = _LocalReturnTracker()
        for stmt in node.body:
            local.visit(stmt)
        self.model_assignments[node] = local.model_assignments
        if node.name not in self.returns and local.results:
            # A projected return cannot rule out a model returned on another branch.
            chain, model_root = next(
                (result for result in reversed(local.results) if not _projects_rows(result[0])),
                local.results[-1],
            )
            self.returns[node.name] = (chain, model_root, node.args)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)  # type: ignore[arg-type]


class _RelationSchema(dict[str, dict[str, str]]):
    """Keep the flat kind map compatible while retaining relation identities."""

    def __init__(self) -> None:
        super().__init__()
        self.targets: dict[tuple[str, str], str] = {}
        self.inverse_fields: dict[tuple[str, str], str] = {}
        # ``(model, field)`` of every ForeignKey and OneToOneField declared
        # with ``null=True``: a no-argument ``select_related()`` skips them.
        self.nullable: set[tuple[str, str]] = set()


def _loaded_prefix(parts: list[str], eager_paths: set[str]) -> int:
    """Number of leading hops loaded, including prefixes of deeper lookups."""
    for length in range(len(parts), 0, -1):
        prefix = "__".join(parts[:length])
        if any(p == prefix or p.startswith(prefix + "__") for p in eager_paths):
            return length
    return 0


class NPlusOneScanner(ast.NodeVisitor):
    """AST scanner that emits :class:`NPlusOneFinding` records for a file.

    Usage::

        scanner = NPlusOneScanner(file_path, project_root, models_schema)
        scanner.visit(tree)
        findings = scanner.findings

    ``models_schema``, when provided, is a mapping ``{ModelName: {attr: kind}}``
    where ``kind`` is one of ``"fk"``, ``"o2o"``, ``"m2m"``, ``"reverse"``,
    ``"scalar"``. Used to promote medium -> high confidence and to filter out
    scalar-attribute false positives.
    """

    def __init__(
        self,
        file_path: Path,
        project_root: Path,
        models_schema: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self.file_path = file_path
        self.project_root = project_root
        self.models_schema = models_schema or {}
        self._relation_targets = (
            models_schema.targets if isinstance(models_schema, _RelationSchema) else {}
        )
        self._inverse_fields = (
            models_schema.inverse_fields if isinstance(models_schema, _RelationSchema) else {}
        )
        self._nullable = (
            models_schema.nullable if isinstance(models_schema, _RelationSchema) else set()
        )
        self._loops: list[tuple[ast.For | ast.AsyncFor, str | None, set[str]]] = []
        self.findings: list[NPlusOneFinding] = []
        self._tracker = _QuerySetTracker()
        self._module_tracker = _QuerySetTracker()
        self._function_tracker: _QuerySetTracker | None = None
        self._function_node: ast.FunctionDef | None = None
        self._subquery_wrappers: set[tuple[str, ...]] = set()
        # Module-wide map of helper name -> the QuerySet chain it returns, so
        # `for p in recent():` is analysable and not silently skipped.
        self._returns = _ReturnedQuerySetTracker()

    # -- entry points ------------------------------------------------------

    def visit_Module(self, node: ast.Module) -> None:
        self._module_tracker.visit(node)
        # Whole-module pass first: a loop may call a helper defined further
        # down the file, and textual order must not decide what we can see.
        self._returns.visit(node)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        local_tracker = _QuerySetTracker()
        # A function can see globals defined below it. Its own assignments
        # take effect as we walk the body, so a later projection cannot turn
        # an earlier loop over model instances into a projected loop.
        local_tracker.bindings = dict((self._function_tracker or self._module_tracker).bindings)
        if self._function_node is not None:
            # A closure reads the value at call time. If a captured projection
            # can become a model queryset later, analyze that model binding.
            assignments = self._returns.model_assignments.get(self._function_node, {})
            for name, (lineno, chain, model_root) in assignments.items():
                binding = local_tracker.bindings.get(name)
                if lineno > node.lineno and binding is not None and _projects_rows(binding[0]):
                    local_tracker.bindings[name] = (chain, model_root)
        wrappers = self._subquery_wrappers
        args = node.args
        parameters = set()
        for parameter in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
            if parameter is not None:
                local_tracker.bindings.pop(parameter.arg, None)
                parameters.add(parameter.arg)
        prev = self._tracker
        prev_function = self._function_tracker
        prev_node = self._function_node
        prev_loops = self._loops
        self._tracker = self._function_tracker = local_tracker
        self._function_node = node
        self._loops = []
        self._subquery_wrappers = {path for path in wrappers if path[0] not in parameters}
        try:
            self.generic_visit(node)
        finally:
            self._tracker = prev
            self._function_tracker = prev_function
            self._function_node = prev_node
            self._loops = prev_loops
            self._subquery_wrappers = wrappers

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)  # type: ignore[arg-type]

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        previous = self._tracker
        wrappers = self._subquery_wrappers
        self._subquery_wrappers = wrappers.copy()
        self._tracker = _QuerySetTracker()
        self._tracker.bindings = dict(previous.bindings)
        try:
            self.generic_visit(node)
        finally:
            self._tracker = previous
            self._subquery_wrappers = wrappers

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level:
            return
        for alias in node.names:
            name = alias.asname or alias.name
            if node.module == "django.db.models" and alias.name in _SUBQUERY_EXPRESSIONS:
                self._subquery_wrappers.add((name,))
            elif node.module == "django.db" and alias.name == "models":
                self._subquery_wrappers.update((name, wrapper) for wrapper in _SUBQUERY_EXPRESSIONS)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name == "django.db.models":
                module = (alias.asname,) if alias.asname else ("django", "db", "models")
                self._subquery_wrappers.update((*module, wrapper) for wrapper in _SUBQUERY_EXPRESSIONS)

    def visit_Assign(self, node: ast.Assign) -> None:
        self._tracker.visit_Assign(node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._tracker.visit_AnnAssign(node)
        self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        self._tracker.walk_if(node, self)

    def visit_For(self, node: ast.For) -> None:
        self._loops.append((node, None, set()))
        try:
            self._process_loop(node)
            self.generic_visit(node)
        finally:
            self._loops.pop()

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self.visit_For(node)  # type: ignore[arg-type]

    # -- core --------------------------------------------------------------

    def _process_loop(self, loop: ast.For | ast.AsyncFor) -> None:
        target = getattr(loop, "target", None)
        iter_node = getattr(loop, "iter", None)
        body = getattr(loop, "body", [])
        if not isinstance(target, ast.Name) or iter_node is None:
            return
        loop_var = target.id

        # A QuerySet slice is still lazily evaluated and iterable, but the
        # AST wraps its source in ``Subscript`` (``qs[:50]``) rather than the
        # ``Name`` / ``Call`` shapes handled below.  Indexed QuerySets are
        # deliberately excluded: they resolve to one model instance, not an
        # iterable QuerySet.  A slice of a slice (``qs[:50][:10]``) is still
        # a lazy QuerySet, so unwrap every layer.
        while isinstance(iter_node, ast.Subscript):
            if not isinstance(iter_node.slice, ast.Slice):
                return
            iter_node = iter_node.value

        # 1. Resolve the queryset source: either a bare Name (look up in
        #    tracker) or an inline chain (``for x in Foo.objects.all():``).
        chain: list[tuple[str, ast.Call]] = []
        qs_var = "<inline>"
        model_root: str | None = None
        receiver_bindings: dict[str, str] | None = None
        if isinstance(iter_node, ast.Name):
            binding = self._tracker.bindings.get(iter_node.id)
            if binding is None:
                return
            chain, model_root = binding
            qs_var = iter_node.id
        elif isinstance(iter_node, ast.Call):
            chain = self._tracker.chain_for(iter_node)
            model_root = _chain_model_root(chain)
            if model_root is None:
                # The chain does not root at a model, so it may be a call to a
                # helper that returns one: `for p in recent():` or
                # `for p in self.get_queryset():`. Splice the helper's chain in
                # front of whatever the caller appended, so a
                # `.select_related()` added on either side still counts and we
                # do not report an N+1 the caller already fixed.
                helper, in_chain = _helper_call_name(iter_node)
                resolved = self._returns.returns.get(helper) if helper else None
                if resolved is not None:
                    helper_chain, model_root, parameters = resolved
                    call = iter_node
                    while isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Call):
                        call = call.func.value
                    actuals = ([call.func.value] if in_chain and isinstance(call.func, ast.Attribute) else []) + call.args
                    # Bind only explicit positional names; spreads have unknown positions.
                    receiver_bindings = {}
                    if not any(isinstance(arg, ast.Starred) for arg in actuals) and not any(
                        keyword.arg is None for keyword in call.keywords
                    ):
                        receiver_bindings = {
                            formal.arg: actual.id
                            for formal, actual in zip(parameters.posonlyargs + parameters.args, actuals)
                            if isinstance(actual, ast.Name)
                        }
                    chain = helper_chain + (chain[1:] if in_chain else chain)
                    qs_var = f"{helper}()"
        else:
            return

        # dict.values() and projected QuerySets don't yield Django model instances.
        if _projects_rows(chain):
            return

        source_method = _chain_source_method(chain)
        # Only flag chains that actually root at ``<Model>.objects.<method>``
        # OR that begin with a queryset-producing method. Anything else
        # (dicts, lists, ranges) isn't in scope.
        if source_method is None:
            return
        if model_root is None and source_method not in _QS_SOURCE_METHODS:
            return

        select_set, prefetch_set = _chain_prefetch_args(chain)
        select_paths, prefetch_paths = _chain_prefetch_args(chain, full_paths=True)
        related_model, inherited_paths = self._inherited_paths(chain, receiver_bindings)
        model_root = model_root or related_model
        eager_paths = select_paths | prefetch_paths | inherited_paths
        self._loops[-1] = (loop, model_root, eager_paths)

        # 2. Collect attribute-chain accesses against ``loop_var`` in body.
        accesses = _collect_target_accesses(body, loop_var, self._subquery_wrappers)
        if not accesses:
            return

        # 3. Classify each access: is it a relation? Is it already covered?
        uncovered_fk: list[str] = []
        uncovered_m2m: list[tuple[str, tuple[str, ...]]] = []
        confidence = "medium"
        unloaded: dict[str, str] = {}
        for access, kind_hint, manager_ops in accesses:
            parts = access.split("__")
            attr = parts[0]
            if kind_hint == "write":
                # Only the load of a single-valued relation before the write
                # is an N+1 that select_related fixes; a write on a manager is
                # not served by any eager loading.
                write_kind = self._classify(model_root, attr, None)
                if len(parts) == 1 and write_kind in ("fk", "o2o", "reverse_o2o") and not (
                    "*" in select_set and self._bare_select_loads(model_root, attr, write_kind)
                    or attr in select_set
                    or attr in prefetch_set
                ):
                    uncovered_fk.append(attr)
                    confidence = "high"
                continue
            hops = self._relation_hops(model_root, parts)
            if kind_hint == "subquery":
                # The terminal manager builds SQL. Traversing to its receiver can still load a FK.
                terminal_kind = hops[-1][1] if len(hops) == len(parts) else None
                if len(parts) == 1:
                    terminal_kind = self._classify(model_root, attr, "m2m")
                if terminal_kind in (None, "m2m", "reverse"):
                    parts = parts[:-1]
                    if not parts:
                        continue
                    access = "__".join(parts)
                    hops = hops[:len(parts)]
                kind_hint = "chain" if len(parts) > 1 else None
                manager_ops = ()
            if hops and (
                len(hops) != len(parts) or hops[-1][1] not in ("m2m", "reverse")
            ):
                # Only operations on the terminal related manager can bypass its cache.
                manager_ops = ()
            bypass_ops = () if _manager_chain_uses_prefetch_cache(manager_ops) else manager_ops
            if hops and (len(hops) > 1 or inherited_paths):
                relation_parts = [name for name, _kind, _target in hops]
                path = "__".join(relation_parts)
                loaded = _loaded_prefix(relation_parts, eager_paths)
                # Wildcards retain their existing single-hop classification.
                first_kind = hops[0][1]
                if (
                    first_kind in ("fk", "o2o", "reverse_o2o")
                    and "*" in select_set
                    and self._bare_select_loads(model_root, relation_parts[0], first_kind)
                    or first_kind in ("m2m", "reverse") and "*" in prefetch_set
                ):
                    loaded = max(loaded, 1)
                if bypass_ops:
                    loaded = min(loaded, len(hops) - 1)
                if loaded == len(hops):
                    continue
                unloaded[path] = "__".join(relation_parts[loaded:])
                if any(kind in ("m2m", "reverse") for _name, kind, _target in hops):
                    uncovered_m2m.append((path, bypass_ops))
                else:
                    uncovered_fk.append(path)
                confidence = "high"
                continue
            kind = self._classify(model_root, attr, kind_hint)
            if kind == "scalar":
                continue
            if (
                kind_hint == "m2m"
                and model_root not in self.models_schema
                and self._scalar_on_every_model(attr)
            ):
                # ``row.payload.get(key, [])`` on a JSONField, not a manager.
                continue
            if kind in ("fk", "o2o", "reverse_o2o"):
                # A single-valued relation is loaded by either clause:
                # select_related joins it, prefetch_related batches it.
                if (
                    "*" in select_set and self._bare_select_loads(model_root, attr, kind)
                    or attr in select_set
                    or attr in prefetch_set
                ):
                    continue
                uncovered_fk.append(attr)
                if model_root is not None:
                    confidence = "high"
            elif kind in ("m2m", "reverse"):
                if not bypass_ops and ("*" in prefetch_set or attr in prefetch_set):
                    continue
                uncovered_m2m.append((attr, bypass_ops))
                if model_root is not None or kind_hint == "reverse":
                    confidence = "high"
            elif kind == "gfk":
                # select_related() cannot follow a GenericForeignKey; only
                # prefetch_related() loads it.
                if attr not in prefetch_set:
                    uncovered_m2m.append((attr, ()))
                    confidence = "high"
            else:
                # unknown — treat as medium-confidence FK guess when the
                # access was ``target.attr.something`` (chain of length>=2)
                # or the ``.all()`` reverse-manager idiom.
                if kind_hint == "reverse":
                    if "*" not in prefetch_set and attr not in prefetch_set:
                        uncovered_m2m.append((attr, ()))
                        confidence = "high"
                elif kind_hint == "chain" and self._kind_on_every_model(attr) == {"gfk"}:
                    if attr not in prefetch_set:
                        uncovered_m2m.append((attr, ()))
                elif (
                    kind_hint == "chain"
                    and "*" not in select_set
                    and attr not in select_set
                    and not (
                        model_root not in self.models_schema
                        and self._scalar_on_every_model(attr)
                    )
                ):
                    uncovered_fk.append(attr)

        # One attribute is either single-valued or a manager, never both. A
        # schema-less guess from a method call (``x.user.delete()``) must not
        # add manager advice for what an attribute access already proved is a FK.
        single_valued = set(uncovered_fk)
        uncovered_m2m = [(path, ops) for path, ops in uncovered_m2m if path not in single_valued]
        if not uncovered_fk and not uncovered_m2m:
            return

        fix_parts: list[str] = []
        if uncovered_fk:
            fix_parts.append(
                ".select_related("
                + ", ".join(f'"{a}"' for a in _dedup_preserve(uncovered_fk))
                + ")"
            )
        plain_prefetch = _dedup_preserve([path for path, ops in uncovered_m2m if not ops])
        if plain_prefetch:
            fix_parts.append(
                ".prefetch_related("
                + ", ".join(f'"{a}"' for a in plain_prefetch)
                + ")"
            )
        suggested_fix = "".join(fix_parts)
        manager_fixes = _dedup_preserve([
            _manager_bypass_fix(path, ops) for path, ops in uncovered_m2m if ops
        ])
        if manager_fixes:
            if suggested_fix:
                suggested_fix += ". "
            suggested_fix += " ".join(manager_fixes)

        self.findings.append(
            NPlusOneFinding(
                file=_rel_posix(self.project_root, self.file_path),
                line=loop.lineno,
                loop_var=loop_var,
                queryset_var=qs_var,
                accessed=_dedup_preserve([
                    unloaded.get(path, path) for path in uncovered_fk + [path for path, _ in uncovered_m2m]
                ]),
                suggested_fix=suggested_fix,
                confidence=confidence,
            )
        )

    def _kind_on_every_model(self, attr: str) -> set[str]:
        """Every kind the models that declare ``attr`` give it."""
        return {attrs[attr] for attrs in self.models_schema.values() if attr in attrs}

    def _scalar_on_every_model(self, attr: str) -> bool:
        """True when ``attr`` exists in the schema and every model that has it says scalar."""
        return self._kind_on_every_model(attr) == {"scalar"}

    def _relation_hops(
        self, model: str | None, parts: list[str],
    ) -> list[tuple[str, str, str | None]]:
        """Validate each hop on its source model; stop at scalars or unknowns."""
        hops: list[tuple[str, str, str | None]] = []
        for attr in parts:
            if model is None:
                break
            kind = self.models_schema.get(model, {}).get(attr)
            if kind not in ("fk", "o2o", "reverse_o2o", "m2m", "reverse"):
                break
            model = self._relation_targets.get((model, attr))
            hops.append((attr, kind, model))
        return hops

    def _inherited_paths(
        self, chain: list[tuple[str, ast.Call]],
        receiver_bindings: dict[str, str] | None = None,
    ) -> tuple[str | None, set[str]]:
        """Project an enclosing loop's eager paths onto a related queryset."""
        func = chain[0][1].func
        origin = _attr_chain(func.value) if isinstance(func, ast.Attribute) else None
        if not origin or len(origin) < 2:
            return None, set()
        receiver = origin[0] if receiver_bindings is None else receiver_bindings.get(origin[0])
        for loop, model, eager_paths in reversed(self._loops[:-1]):
            if not any(
                isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store) and name.id == receiver
                for name in ast.walk(loop.target)
            ):
                continue
            hops = self._relation_hops(model, origin[1:])
            if len(hops) != len(origin) - 1:
                return None, set()
            prefix = "__".join(origin[1:]) + "__"
            # Only cache-served manager chains retain prefetched descendants.
            inherited = {
                path[len(prefix):] for path in eager_paths if path.startswith(prefix)
            } if _manager_chain_uses_prefetch_cache(tuple(method for method, _call in chain)) else set()
            # Reverse-FK managers retain the parent even without a prefetch.
            parent_model = hops[-2][2] if len(hops) > 1 else model
            if parent_model is not None:
                inverse = self._inverse_fields.get((parent_model, origin[-1]))
                if inverse:
                    inherited.add(inverse)
            return hops[-1][2], inherited
        return None, set()

    def _classify(
        self,
        model_root: str | None,
        attr: str,
        kind_hint: str | None,
    ) -> str | None:
        """Return ``"fk" | "o2o" | "reverse_o2o" | "m2m" | "reverse" | "gfk" | "scalar" | None``.

        Uses the parsed schema when the source model is known; falls back
        to ``kind_hint`` (from the access pattern) otherwise.
        """
        if model_root and model_root in self.models_schema:
            attrs = self.models_schema[model_root]
            if attr in attrs:
                return attrs[attr]
            # Attribute isn't declared on the model. Might still be a
            # reverse manager (``comment_set``, or an explicit
            # ``related_name`` we should have populated already). Fall
            # back to hint.
            if _REVERSE_MANAGER_SUFFIX.search(attr):
                return "reverse"
            # Unknown attribute on a known model — likely scalar (or a
            # property). Bail to avoid false positives.
            return "scalar"
        # No schema — hint drives the classification.
        return kind_hint

    def _bare_select_loads(self, model_root: str | None, attr: str, kind: str | None) -> bool:
        """Does a no-argument ``select_related()`` load ``attr``?

        Django follows only the non-null ForeignKey and OneToOneField declared
        on the model. A nullable one and the reverse side of a one-to-one load
        with a query per row unless they are named. Without a schema for the
        model, the wildcard still counts for every relation.
        """
        if not model_root or model_root not in self.models_schema:
            return True
        return kind in ("fk", "o2o") and (model_root, attr) not in self._nullable


def _dedup_preserve(seq: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for s in seq:
        if s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def _collect_target_accesses(
    body: Sequence[ast.stmt],
    loop_var: str,
    subquery_wrappers: set[tuple[str, ...]] | None = None,
) -> list[tuple[str, str | None, tuple[str, ...]]]:
    """Walk ``body`` and find every attribute-chain access rooted at the
    loop target ``loop_var``. Returns ``(access_path, kind_hint, manager_operations)`` entries.

    * ``target.author.name`` -> ``("author__name", "chain", ())`` — chain of length >= 2
      strongly suggests FK traversal.
    * ``target.tags.all()`` -> ``("tags", "m2m", ("all",))`` — reverse-manager idiom.
    * ``target.comment_set`` -> ``("comment_set", "reverse", ())``.
    * ``target.author`` (single-attr access, no follow-up) -> ``("author", None, ())``.

    Nested for-loops are NOT descended into — a nested ``for tag in
    post.tags.all():`` is handled by a separate call from :meth:`visit_For`.
    """
    hits: list[tuple[str, str | None, tuple[str, ...]]] = []
    for stmt in body:
        _walk_for_accesses(stmt, loop_var, hits, subquery_wrappers)
    return hits


def _walk_for_accesses(
    node: ast.AST,
    loop_var: str,
    hits: list[tuple[str, str | None, tuple[str, ...]]],
    subquery_wrappers: set[tuple[str, ...]] | None,
    *,
    in_subquery: bool = False,
) -> None:
    # Don't recurse into nested for-loops — the outer walker handles them
    # as their own top-level loop. Nested functions and class defs are
    # also skipped to avoid crossing scopes.
    if isinstance(node, (ast.For, ast.AsyncFor, ast.FunctionDef,
                          ast.AsyncFunctionDef, ast.ClassDef)):
        # Still inspect the iter of a nested for — a nested
        # ``for tag in post.tags.all():`` counts as accessing ``tags``
        # on the outer loop_var.
        if isinstance(node, (ast.For, ast.AsyncFor)):
            _walk_for_accesses(node.iter, loop_var, hits, subquery_wrappers)
        return

    if in_subquery and isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice):
        _walk_for_accesses(
            node.value, loop_var, hits, subquery_wrappers, in_subquery=node.slice.step is None,
        )
        _walk_for_accesses(node.slice, loop_var, hits, subquery_wrappers)
        return

    if isinstance(node, ast.Call):
        if subquery_wrappers and tuple(_attr_chain(node.func) or ()) in subquery_wrappers:
            for index, arg in enumerate(node.args):
                _walk_for_accesses(arg, loop_var, hits, subquery_wrappers, in_subquery=index == 0)
            for keyword in node.keywords:
                _walk_for_accesses(
                    keyword.value, loop_var, hits, subquery_wrappers,
                    in_subquery=not node.args and keyword.arg == "queryset",
                )
            return
        # target.method(...): a call on the instance itself (save(),
        # snapshot(), check.matches_tag_set(tags)) never reads a relation.
        # Relation managers are always one attribute deeper, target.rel.op().
        if isinstance(node.func, ast.Attribute):
            own = _attr_chain(node.func)
            if own and own[0] == loop_var and len(own) == 2:
                for argument in (*node.args, *node.keywords):
                    _walk_for_accesses(argument, loop_var, hits, subquery_wrappers)
                return
        # Method call: check if it's target.<attr>.<method>(...)
        method_name = _call_method_name(node)
        if method_name in _RELATED_WRITE_METHODS and isinstance(node.func, ast.Attribute):
            calls = _collect_call_chain_methods(node)
            first_func = calls[0][1].func
            chain = _attr_chain(first_func.value) if isinstance(first_func, ast.Attribute) else None
            if chain and chain[0] == loop_var and len(chain) >= 2:
                # A write through the relation. Recorded as "write": the
                # scanner keeps it only when the relation is single-valued,
                # because ``profile.user.delete()`` still loads profile.user.
                # No manager operations recorded: these methods stay outside
                # the prefetch-cache gate, as _MANAGER_METHODS intends.
                hits.append(("__".join(chain[1:]), "write", ()))
                for _method, call in calls:
                    for argument in (*call.args, *call.keywords):
                        _walk_for_accesses(argument, loop_var, hits, subquery_wrappers)
                return
        if (
            method_name == "get"
            and isinstance(node.func, ast.Attribute)
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            # dict.get("key"): QuerySet.get() takes lookups as keywords or Q
            # objects, never a string positionally, so `task.task.get("func")`
            # reads a JSON or dict attribute, not a relation. What is read is
            # the receiver up to that attribute: nothing more for `task.task`,
            # the `product.category` relation for
            # `item.product.category.metadata.get(...)`. Walking the whole
            # receiver would record the dict attribute itself as an access.
            # The arguments can still read a relation.
            receiver = node.func.value
            if isinstance(receiver, ast.Attribute):
                _walk_for_accesses(receiver.value, loop_var, hits, subquery_wrappers)
            for argument in (*node.args, *node.keywords):
                _walk_for_accesses(argument, loop_var, hits, subquery_wrappers)
            return
        if method_name in _MANAGER_METHODS and isinstance(node.func, ast.Attribute):
            calls = _collect_call_chain_methods(node)
            first_func = calls[0][1].func
            assert isinstance(first_func, ast.Attribute)
            chain = _attr_chain(first_func.value)
            manager_ops = tuple(method for method, _call in calls)
            if chain and chain[0] == loop_var and len(chain) >= 2:
                first_attr = chain[1]
                if first_attr in _MODEL_INTERNALS or first_attr.startswith("__"):
                    for _method, call in calls:
                        for argument in (*call.args, *call.keywords):
                            _walk_for_accesses(argument, loop_var, hits, subquery_wrappers)
                    return
                access_path = "__".join(chain[1:])
                kind_hint = "reverse" if _REVERSE_MANAGER_SUFFIX.search(first_attr) else "m2m"
                if in_subquery and _LAZY_QS_METHODS.issuperset(manager_ops):
                    kind_hint = "subquery"
                hits.append((access_path, kind_hint, manager_ops))
                for _method, call in calls:
                    for argument in (*call.args, *call.keywords):
                        _walk_for_accesses(argument, loop_var, hits, subquery_wrappers)
                return
        for child in ast.iter_child_nodes(node):
            _walk_for_accesses(child, loop_var, hits, subquery_wrappers)
        return

    if isinstance(node, ast.Attribute):
        chain = _attr_chain(node)
        if chain and isinstance(node.ctx, (ast.Store, ast.Del)):
            # ``device.cluster = c`` writes the attribute and loads nothing.
            # ``device.cluster.name = x`` still loads ``device.cluster``, so
            # what remains is the chain without the stored name.
            chain = chain[:-1]
        if chain and chain[0] == loop_var and len(chain) >= 2:
            first_attr = chain[1]
            if first_attr in _MODEL_INTERNALS or first_attr.startswith("__"):
                return
            if _REVERSE_MANAGER_SUFFIX.search(first_attr):
                hits.append(("__".join(chain[1:]), "reverse", ()))
            elif len(chain) >= 3:
                # target.author.name — chain of length >=3 → FK traversal
                hits.append(("__".join(chain[1:]), "chain", ()))
            else:
                # target.author — single attr, no follow-up. Ambiguous.
                hits.append((first_attr, None, ()))
            # Don't descend further — we've captured the outermost chain.
            return

    for child in ast.iter_child_nodes(node):
        _walk_for_accesses(child, loop_var, hits, subquery_wrappers)


_FIELD_KINDS = {"ForeignKey": "fk", "OneToOneField": "o2o", "ManyToManyField": "m2m"}


def _add_inherited_fields(
    schema: _RelationSchema, index: WorkspaceIndex, user_model_name: str | None
) -> None:
    """Add fields from abstract bases and concrete parents to ``schema``.

    Runs after every declared field is in: the schema is keyed by class name,
    and an inherited field must not replace one that a class declares. Only
    the forward side is added, so no reverse accessor is guessed here.
    """
    for app in index.apps:
        for model in app.models:
            attrs = schema[model.name]
            from_abstract = getattr(model, "inherited_fields", ())
            from_parents = getattr(model, "parent_table_fields", ())
            inherited: list[tuple[Any, str | None]] = [(f, model.name) for f in from_abstract]
            # "self" on a concrete parent means that parent, not this model.
            inherited += [(f, None) for f in from_parents]
            for f, self_target in inherited:
                if f.name in attrs:
                    continue
                if f.type == "GenericForeignKey":
                    attrs[f.name] = "gfk"
                    continue
                if not f.is_relation:
                    attrs[f.name] = "scalar"
                    continue
                attrs[f.name] = _FIELD_KINDS.get(f.relation_kind or "", "fk")
                if attrs[f.name] in ("fk", "o2o") and _NULL_TRUE.search(f.args or ""):
                    schema.nullable.add((model.name, f.name))
                target = resolve_related_tail(f.related_model, user_model_name) if f.related_model else None
                if target == "self":
                    target = self_target
                if target is not None:
                    schema.targets[(model.name, f.name)] = target


def _build_schema_from_index(index: WorkspaceIndex) -> dict[str, dict[str, str]]:
    """Flatten a ``WorkspaceIndex`` into ``{ModelName: {attr: kind}}``.

    ``kind`` in ``{"fk", "o2o", "reverse_o2o", "m2m", "reverse", "gfk", "scalar"}``. Reverse
    relations (``<related_name>`` or default ``<model_lower>_set``) are
    computed by walking every FK/O2O/M2M in the workspace.
    """
    schema = _RelationSchema()
    for app in index.apps:
        for model in app.models:
            attrs = schema.setdefault(model.name, {})
            for f in model.fields:
                if getattr(f, "type", None) == "GenericForeignKey":
                    attrs[f.name] = "gfk"
                    continue
                if not f.is_relation:
                    attrs[f.name] = "scalar"
                    continue
                kind = f.relation_kind
                if kind == "ForeignKey":
                    attrs[f.name] = "fk"
                elif kind == "OneToOneField":
                    attrs[f.name] = "o2o"
                elif kind == "ManyToManyField":
                    attrs[f.name] = "m2m"
                else:  # pragma: no cover
                    attrs[f.name] = "fk"
                args = getattr(f, "args", "") or ""
                if kind in ("ForeignKey", "OneToOneField") and _NULL_TRUE.search(args):
                    schema.nullable.add((model.name, f.name))
    user_model = find_user_model(index)
    user_model_name = user_model.name if user_model else None
    _add_inherited_fields(schema, index, user_model_name)
    for app in index.apps:
        for model in app.models:
            for f in model.fields:
                if not f.is_relation or not f.related_model:
                    continue
                target = resolve_related_tail(f.related_model, user_model_name)
                if target == "self":
                    target = model.name
                if target is None:
                    continue
                schema.targets[(model.name, f.name)] = target
                if target not in schema:
                    continue
                rev_kind, default_name = _reverse_kind(f.relation_kind, model.name)
                schema[target].setdefault(f.related_name or default_name, rev_kind)
                schema.targets.setdefault((target, f.related_name or default_name), model.name)
                if f.relation_kind == "ForeignKey":
                    schema.inverse_fields.setdefault((target, f.related_name or default_name), f.name)
    return schema


def scan_for_nplusone(
    project_root: str,
    models_schema: Any | None = None,
    include_tests: bool = False,
    skip_sqlalchemy_files: bool = False,
) -> list[NPlusOneFinding]:
    """Public entry point — walks ``project_root`` and returns findings.

    ``models_schema`` accepts either the flat ``{ModelName: {attr: kind}}``
    dict this module uses internally, OR the ``WorkspaceIndex.to_dict()``
    shape emitted by :func:`orm_lens.parser.scan_workspace`, OR a
    :class:`~orm_lens.models.WorkspaceIndex` instance. When
    ``None``, the scanner runs in schema-less heuristic mode.

    ``skip_sqlalchemy_files`` leaves out files that are SQLAlchemy code
    without a Django import: their loops belong to the SQLAlchemy detector,
    and Django's ``select_related`` advice would be wrong there.
    """
    from .sqlalchemy_parser import is_sqlalchemy_only_source
    root = Path(project_root).resolve()
    if not root.is_dir():
        return []

    flat_schema: dict[str, dict[str, str]] | None = None
    if models_schema is not None:
        flat_schema = _normalise_schema(models_schema)

    findings: list[NPlusOneFinding] = []
    for py in _iter_py_files_broad(root):
        if not include_tests:
            try:
                rel = py.relative_to(root)
            except ValueError:
                rel = py
            if _is_test_file(rel):
                continue
        try:
            source = py.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Cheap textual pre-filter — skip files with no ``for`` keyword.
        if "for " not in source and "for\t" not in source:
            continue
        if skip_sqlalchemy_files and is_sqlalchemy_only_source(source):
            continue
        try:
            tree = ast.parse(source, filename=str(py))
        except SyntaxError:
            continue
        scanner = NPlusOneScanner(py, root, flat_schema)
        try:
            scanner.visit(tree)
        except (AttributeError, TypeError, ValueError, RecursionError):  # pragma: no cover
            # Narrow to error classes the visitor might realistically raise on
            # malformed but valid-parse ASTs. Anything else (KeyboardInterrupt,
            # MemoryError, SystemExit, or unexpected security-sensitive
            # exception classes) must propagate — silently swallowing all
            # Exception hides bugs and masks abuse patterns.
            continue
        findings.extend(scanner.findings)
    return findings


def _normalise_schema(schema: Any) -> dict[str, dict[str, str]]:
    """Accept multiple schema shapes and return the flat internal shape."""
    if isinstance(schema, _RelationSchema):
        return schema
    if isinstance(schema, WorkspaceIndex):
        return _build_schema_from_index(schema)
    if isinstance(schema, dict) and "apps" in schema and isinstance(schema["apps"], list):
        return _build_schema_from_index_dict(schema)
    if isinstance(schema, dict):
        out: dict[str, dict[str, str]] = {}
        for model, attrs in schema.items():
            if isinstance(model, str) and isinstance(attrs, dict):
                out[model] = {
                    k: v for k, v in attrs.items()
                    if isinstance(k, str) and isinstance(v, str)
                }
        return out
    return {}


def _build_schema_from_index_dict(payload: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Same as :func:`_build_schema_from_index` but for a raw dict payload
    (as emitted by ``WorkspaceIndex.to_dict()`` or ``scan --format json``).
    """
    schema = _RelationSchema()
    all_models: list[dict[str, Any]] = []
    for app in payload.get("apps", []):
        for model in app.get("models", []):
            all_models.append(model)
            attrs = schema.setdefault(model.get("name", ""), {})
            for f in model.get("fields", []):
                fname = f.get("name")
                if not fname:
                    continue
                if f.get("type") == "GenericForeignKey":
                    attrs[fname] = "gfk"
                    continue
                if not f.get("isRelation"):
                    attrs[fname] = "scalar"
                    continue
                kind = f.get("relationKind")
                if kind == "ForeignKey":
                    attrs[fname] = "fk"
                elif kind == "OneToOneField":
                    attrs[fname] = "o2o"
                elif kind == "ManyToManyField":
                    attrs[fname] = "m2m"
                else:
                    attrs[fname] = "fk"
                if kind in ("ForeignKey", "OneToOneField") and _NULL_TRUE.search(f.get("args") or ""):
                    schema.nullable.add((model.get("name", ""), fname))
    user_model_dict = find_user_model_from_dict(payload)
    user_model_name = user_model_dict.get("name") if user_model_dict else None
    for model in all_models:
        model_name = model.get("name", "")
        for f in model.get("fields", []):
            if not f.get("isRelation"):
                continue
            related = f.get("relatedModel")
            if not related:
                continue
            target = resolve_related_tail(related, user_model_name)
            if target == "self":
                target = model_name
            if target is None:
                continue
            fname = f.get("name")
            if fname:
                schema.targets[(model_name, fname)] = target
            if target not in schema:
                continue
            rev_kind, default_name = _reverse_kind(f.get("relationKind"), model_name)
            schema[target].setdefault(f.get("relatedName") or default_name, rev_kind)
            schema.targets.setdefault((target, f.get("relatedName") or default_name), model_name)
            if f.get("relationKind") == "ForeignKey" and fname:
                schema.inverse_fields.setdefault((target, f.get("relatedName") or default_name), fname)
    return schema


def _reverse_kind(relation_kind: str | None, model_name: str) -> tuple[str, str]:
    """Kind and default accessor name of the reverse side of a relation.

    The reverse of a OneToOneField is a single object (``user.profile``,
    default name ``<model_lower>``) that ``select_related`` can join — not a
    ``<model_lower>_set`` manager that only ``prefetch_related`` covers.
    """
    if relation_kind == "OneToOneField":
        return "reverse_o2o", model_name.lower()
    return "reverse", f"{model_name.lower()}_set"
