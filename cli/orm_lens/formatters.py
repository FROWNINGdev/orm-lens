"""Output formatters for the CLI and MCP server.

Renders a :class:`WorkspaceIndex` (or a single :class:`ParsedModel`) as JSON,
GitHub-flavoured Markdown, or a plain ASCII table. Zero third-party deps.
"""

from __future__ import annotations

import json
import os

from .drizzle_parser import TABLE_FUNCTIONS
from .models import ORM_LABELS, ParsedField, ParsedModel, WorkspaceIndex, is_schema_model


def format_index(index: WorkspaceIndex, fmt: str = "json") -> str:
    fmt = fmt.lower()
    if fmt == "json":
        return json.dumps(index.to_dict(), indent=2, ensure_ascii=False)
    if fmt == "markdown":
        return _index_markdown(index)
    if fmt == "table":
        return _index_table(index)
    raise ValueError(f"Unknown format: {fmt!r}. Use json | markdown | table.")


def format_model(model: ParsedModel, fmt: str = "markdown") -> str:
    fmt = fmt.lower()
    if fmt == "json":
        return json.dumps(model.to_dict(), indent=2, ensure_ascii=False)
    if fmt == "markdown":
        return _model_markdown(model)
    if fmt == "table":
        return _model_table(model)
    raise ValueError(f"Unknown format: {fmt!r}. Use json | markdown | table.")


def _shown_fields(model: ParsedModel) -> list:
    """Every column of the model's table, abstract bases' fields first.

    An oscar ``UserAddress(AbstractUserAddress)`` declares nothing itself, so
    showing only the class body printed 0 fields for it."""
    return model.all_fields()


def _relationship_line(r) -> str:
    shape = "many" if r.collection else "one" if r.collection is False else "?"
    extra = f", through {r.secondary}" if r.secondary else ""
    loader = f", lazy={r.lazy}" if r.lazy else ""
    return f"`{r.name}` → **{r.target or '?'}** _({shape}{loader}{extra})_"


def _is_listed_field(model: ParsedModel, f: ParsedField) -> bool:
    """Non-relations, and the key columns of a schema ORM: those are
    relations too, but the relation lines do not show their type."""
    return not f.is_relation or (is_schema_model(model) and f.type != "relationship")


def _declaration(model: ParsedModel) -> str:
    if model.orm == "prisma":
        return f"model {model.name}"
    if model.orm == "drizzle":
        table = model.table_name or model.name
        function = TABLE_FUNCTIONS.get(model.meta.get("dialect", ""), "table")
        schema = model.meta.get("schema")
        # Only the schema in front is dropped: pgTable("auth.users") keeps its dot.
        if schema and table.startswith(f"{schema}."):
            table = table[len(schema) + 1:]
        if schema and function == "pgTable":
            return f'pgSchema("{schema}").table("{table}")'
        return f'{function}("{table}")'
    if model.orm == "efcore":
        return f"modelBuilder.Entity<{model.name}>()"
    if model.orm == "typeorm":
        if "joinTable" in model.meta:
            return f"@JoinTable() {model.meta['joinTable']}"
        decorator = "@ViewEntity" if model.meta.get("view") else "@Entity"
        table = model.table_name or model.name
        schema = model.meta.get("schema")
        # Only the schema in front is dropped: a table name may have a dot.
        # Names are written as string literals, quotes and backslashes escaped.
        if schema and table.startswith(f"{schema}."):
            bare = table[len(schema) + 1:]
            return (
                f"{decorator}({{ schema: {json.dumps(schema, ensure_ascii=False)}, "
                f"name: {json.dumps(bare, ensure_ascii=False)} }}) class {model.name}"
            )
        return f"{decorator}({json.dumps(table, ensure_ascii=False)}) class {model.name}"
    if model.orm == "sequelize":
        through = model.meta.get("through")
        table = json.dumps(model.table_name or model.name, ensure_ascii=False)
        if through:
            return f"belongsToMany through {table} ({through})"
        return f"{model.name} (table {table})"
    if model.orm == "gorm":
        table = json.dumps(model.table_name or model.name, ensure_ascii=False)
        if "joinTable" in model.meta:
            return f"many2many {table} ({model.meta['joinTable']})"
        return f"type {model.name} struct (table {table})"
    if model.orm == "jpa":
        table = json.dumps(model.table_name or model.name, ensure_ascii=False)
        if "joinTable" in model.meta:
            return f"@JoinTable {table} ({model.meta['joinTable']})"
        if "collectionTable" in model.meta:
            return f"@CollectionTable {table} ({model.meta['collectionTable']})"
        return f"@Entity class {model.name} (table {table})"
    if model.orm == "eloquent":
        table = json.dumps(model.table_name or model.name, ensure_ascii=False)
        # A table the migrations only alter (by Schema::table or SQL) was
        # created elsewhere: no Schema::create to point at.
        label = f"table {table}" if "createdOutside" in model.meta else f"Schema::create({table})"
        model_class = model.meta.get("eloquentModel")
        if model_class:
            return f"{label} (model {model_class.split(' ')[0]})"
        return label
    if model.orm == "rails":
        return f'create_table "{model.table_name or model.name}"'
    return f"class {model.name}({', '.join(model.base_classes) or 'models.Model'})"


def format_hover(model: ParsedModel) -> str:
    """Compact hover-card markdown — identical spirit to the VS Code hover."""
    lines: list[str] = []
    bases = ", ".join(model.base_classes) or (
        ORM_LABELS[model.orm] if is_schema_model(model) else "models.Model"
    )
    lines.append(f"**{model.app_name}.{model.name}**")
    lines.append(f"_{bases}_")
    if model.orm != "django" and model.table_name:
        lines.append(f"table `{model.table_name}`")
    fields = _shown_fields(model)
    scalars = [f for f in fields if _is_listed_field(model, f)]
    relations = [f for f in fields if f.is_relation]
    if scalars:
        lines.append("")
        lines.append("**Fields**")
        for f in scalars[:12]:
            lines.append(f"- `{f.name}` — {f.type}")
        if len(scalars) > 12:
            lines.append(f"- _…and {len(scalars) - 12} more_")
    if relations:
        lines.append("")
        lines.append("**Relations**")
        for f in relations:
            lines.append(
                f"- `{f.name}` → **{f.related_model or '?'}** _({f.relation_kind})_"
            )
    if model.relationships:
        lines.append("")
        lines.append("**Relationships**")
        for r in model.relationships:
            lines.append(f"- {_relationship_line(r)}")
    return "\n".join(lines)


def _index_markdown(index: WorkspaceIndex) -> str:
    if not index.apps:
        return "_No models found._"
    only_django = not any(index.has_orm(orm) for orm in ORM_LABELS if orm != "django")
    title = "Django models" if only_django else "Models"
    out: list[str] = [f"# {title}\n"]
    for app in index.apps:
        out.append(
            f"## {app.name} ({len(app.models)} model{'s' if len(app.models) != 1 else ''})"
        )
        for m in app.models:
            out.append(_model_markdown(m))
            out.append("")
    return "\n".join(out).rstrip() + "\n"


def _model_markdown(model: ParsedModel) -> str:
    rows = [
        f"### `{model.app_name}.{model.name}`",
        f"_{_declaration(model)}_",
        f"`{model.file_path}:{model.line_number + 1}`",
    ]
    if model.orm != "django":
        rows.append(f"{ORM_LABELS[model.orm]}, table `{model.table_name or '?'}`")
    fields = _shown_fields(model)
    scalars = [f for f in fields if _is_listed_field(model, f)]
    relations = [f for f in fields if f.is_relation]
    if scalars:
        rows.append("\n**Fields**\n")
        rows.append("| Field | Type | Args |")
        rows.append("| --- | --- | --- |")
        for f in scalars:
            args = _truncate(f.args, 60).replace("|", r"\|")
            rows.append(f"| `{f.name}` | {f.type} | `{args}` |")
    if relations:
        rows.append("\n**Relations**\n")
        rows.append("| Field | Kind | Target |")
        rows.append("| --- | --- | --- |")
        for f in relations:
            rows.append(
                f"| `{f.name}` | {f.relation_kind} | **{f.related_model or '?'}** |"
            )
    if model.relationships:
        rows.append("\n**Relationships**\n")
        rows.append("| Name | Target | Shape | Loader |")
        rows.append("| --- | --- | --- | --- |")
        for r in model.relationships:
            shape = "many" if r.collection else "one" if r.collection is False else "?"
            rows.append(f"| `{r.name}` | **{r.target or '?'}** | {shape} | {r.lazy or '-'} |")
    if model.meta:
        rows.append("\n**Meta**\n")
        for k, v in model.meta.items():
            rows.append(f"- `{k}` = {_truncate(v, 80)}")
    return "\n".join(rows)


def _index_table(index: WorkspaceIndex) -> str:
    header = ("App", "Model", "Fields", "Rels", "File")
    rows: list[tuple] = []
    for app in index.apps:
        for m in app.models:
            fields = _shown_fields(m)
            scalars = sum(1 for f in fields if not f.is_relation)
            rels = sum(1 for f in fields if f.is_relation)
            rows.append(
                (
                    app.name,
                    m.name,
                    str(scalars),
                    str(rels),
                    f"{_short_path(m.file_path)}:{m.line_number + 1}",
                )
            )
    return _render_table(header, rows)


def _short_path(path: str) -> str:
    """``path`` relative to the working directory when it lies under it.

    The scan stores absolute paths, which made every table row as wide as
    the temp or home directory the project sits in."""
    try:
        rel = os.path.relpath(path)
    except ValueError:  # another drive on Windows
        return path
    return path if rel.startswith("..") else rel


def _model_table(model: ParsedModel) -> str:
    header = ("Field", "Type", "Rel", "Target")
    rows: list[tuple] = []
    for f in _shown_fields(model):
        rows.append(
            (
                f.name,
                f.type,
                "yes" if f.is_relation else "",
                f.related_model or "",
            )
        )
    top = f"{model.app_name}.{model.name}  ({model.file_path}:{model.line_number + 1})\n"
    return top + _render_table(header, rows)


def _render_table(header: tuple, rows: list[tuple]) -> str:
    # Pad short rows with "" so callers that build partial tuples don't
    # trigger IndexError inside the width-computation genexpr.
    ncols = len(header)
    padded_rows = [tuple(r) + ("",) * max(0, ncols - len(r)) for r in rows]
    all_rows = [header] + padded_rows
    widths = [max(len(str(r[i])) for r in all_rows) for i in range(ncols)]
    sep = "  "

    def fmt(r):
        return sep.join(str(v).ljust(widths[i]) for i, v in enumerate(r[:ncols]))

    lines = [fmt(header), sep.join("-" * w for w in widths)]
    for r in padded_rows:
        lines.append(fmt(r))
    return "\n".join(lines)


def _truncate(s: str, n: int) -> str:
    s = s.replace("\n", " ").strip()
    return s if len(s) <= n else s[: n - 1] + "…"
