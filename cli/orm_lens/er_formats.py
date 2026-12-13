"""Alternative ER-diagram serializers — DBML, D2, PlantUML, Graphviz DOT.

``er --format mermaid`` stays the default (GitHub renders Mermaid inline in
READMEs, issues, and PRs). These four cover the interchange formats the
wider database-tooling community actually shares diagrams in:

* **DBML** — the dbdiagram.io / dbdocs.io language. Paste the output into
  https://dbdiagram.io/d and you get an interactive, drag-to-arrange,
  shareable diagram. ``on_delete`` policies map onto DBML ref settings.
* **D2** — Terrastruct's declarative diagram language with a first-class
  ``sql_table`` shape. Render locally: ``d2 schema.d2 schema.svg``.
  Apps become nested containers, so big schemas stay readable.
* **PlantUML** — the long-standing IDE/enterprise staple with crow's-foot
  notation via the ``entity`` syntax.
* **Graphviz DOT** — the established graph interchange language emitted by
  ``django-extensions graph_models``. Render locally with ``dot -Tsvg``.

All four emitters walk the same :class:`~orm_lens.models.WorkspaceIndex`
the Mermaid builder uses, resolve ``settings.AUTH_USER_MODEL`` identically,
and skip relations whose target model lives outside the workspace — every
format draws the same graph.

Primary keys: Django adds an implicit ``id`` when no field declares
``primary_key=True``. The emitters mirror that — an explicit PK field is
used when present, otherwise an ``id (AutoField)`` row is synthesized so
refs always point at a declared column.

Models of the other ORMs (SQLAlchemy, Prisma, Drizzle) are drawn with every
column of their table, including those from mixins and abstract bases: there
is no implicit primary key to fall back on, and a mixin's ``id`` is often
the only one. A SQLAlchemy model whose key could not be found still gets an
``id (Integer)`` row so its refs resolve. Prisma and Drizzle refs end at the
columns the schema names, so their models never get a made-up row.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from pathlib import Path

from .drizzle_parser import is_unique_column
from .models import (
    ORM_LABELS,
    ParsedField,
    ParsedModel,
    WorkspaceIndex,
    find_user_model,
    is_schema_model,
    related_model_app,
    resolve_related_tail,
    schema_model_names,
)


@dataclass
class _Edge:
    """One resolved relation between two in-workspace models."""

    src: str  # "app.Model"
    field: str
    kind: str  # ForeignKey | OneToOneField | ManyToManyField
    target: str  # "app.Model"
    target_pk: str  # column name refs point at (explicit PK or "id")
    on_delete: str | None
    through: str | None
    columns: tuple[str, ...] = ()  # the whole key, when the parser records it
    references: tuple[str, ...] = ()  # the columns it points at, same order
    # (app, model) of each end: either name may hold a dot (``laravel.io``,
    # Sequelize ``define('Audit.Log')``), so "app.Model" cannot be split back.
    src_parts: tuple[str, str] = ("", "")
    target_parts: tuple[str, str] = ("", "")


def _short_source(app_path: str, app_name: str, model: ParsedModel) -> str:
    """Workspace-relative source pointer for diagram notes.

    Absolute paths would leak the maintainer's machine layout into shared
    diagrams and make output non-reproducible across checkouts.
    """
    p = Path(model.file_path)
    try:
        return p.relative_to(Path(app_path).parent).as_posix()
    except ValueError:
        return f"{app_name}/{p.name}"


# ``f.args`` is raw source text, so tolerate any spacing around ``=``
# (black-formatted and hand-written styles alike).
_PK_RE = re.compile(r"\bprimary_key\s*=\s*True\b")


def _columns(model: ParsedModel) -> list[ParsedField]:
    """Fields drawn for ``model``: the whole table, including the columns
    and relations an abstract base contributes."""
    return model.all_fields()


def _implicit_pk_type(model: ParsedModel) -> str:
    return "AutoField" if model.orm == "django" else "Integer"


def _schema_label(index: WorkspaceIndex) -> str:
    orms = {m.orm for app in index.apps for m in app.models}
    return " + ".join(label for orm, label in ORM_LABELS.items() if orm in orms) or "Django"


def _is_primary_key(model: ParsedModel, f: ParsedField) -> bool:
    if is_schema_model(model):
        return f.primary_key
    return bool(_PK_RE.search(f.args or ""))


def _needs_implicit_pk(model: ParsedModel) -> bool:
    return not is_schema_model(model) and not _primary_key_columns(model)


def _pk_field(model: ParsedModel) -> ParsedField | None:
    """Field that refs to ``model`` point at, else ``None`` (implicit id)."""
    for f in _columns(model):
        if _is_primary_key(model, f):
            return f
    if is_schema_model(model):
        # Prisma and Drizzle add no ``id``. A table without a primary key has
        # a unique key instead, so refs point at that column and no row is
        # made up.
        columns = [f for f in _columns(model) if _is_column(model, f)]
        unique = (f for f in columns if _is_unique(model, f))
        return next(unique, columns[0] if columns else None)
    return None


def _is_unique(model: ParsedModel, f: ParsedField) -> bool:
    if model.orm in ("drizzle", "rails", "efcore", "typeorm", "sequelize", "gorm", "jpa", "eloquent"):
        return is_unique_column(f)
    return bool(re.search(r"(?<!@)@unique\b", f.args))


def _is_column(model: ParsedModel, f: ParsedField) -> bool:
    """True when ``f`` is drawn as a typed column of the table.

    A Django relation field is drawn in the relation rows instead. In the
    other ORMs a foreign key is an ordinary column with its own type; only a
    ``relationship`` row has no column.
    """
    if model.orm == "django":
        return not f.is_relation
    return f.type != "relationship"


def _primary_key_columns(model: ParsedModel) -> list[ParsedField]:
    """Columns drawn as the primary key: Django's one PK field, or every
    primary key column of another ORM's table (composite keys included)."""
    if model.orm != "django":
        return [f for f in _columns(model) if _is_column(model, f) and _is_primary_key(model, f)]
    pk = _pk_field(model)
    return [pk] if pk is not None else []


def relation_targets(index: WorkspaceIndex) -> dict[tuple[bool, str], list[str]]:
    """Map ``(from a schema file, model name)`` → the apps that define it,
    in scan order.

    A Python model never points at a Prisma or Drizzle one or the other way
    round: in a
    repository with a Django API and a Prisma front end, ``auth.User`` is not
    the front end's ``User``.
    """
    out: dict[tuple[bool, str], list[str]] = {}
    for app in index.apps:
        for m in app.models:
            out.setdefault((is_schema_model(m), m.name), []).append(app.name)
    return out


def _collect_edges(index: WorkspaceIndex) -> list[_Edge]:
    targets = relation_targets(index)
    # Refs must point at a column that actually exists on the target table —
    # the explicit PK when one is declared, Django's implicit "id" otherwise.
    pk_by_model: dict[tuple[str, str], str] = {}
    for app in index.apps:
        for m in app.models:
            pk = _pk_field(m)
            pk_by_model[(app.name, m.name)] = (
                pk.name if pk is not None else "id"
            )
    user_model = find_user_model(index)
    user_name = user_model.name if user_model is not None else None
    schema_names = schema_model_names(index)
    edges: list[_Edge] = []
    for app in index.apps:
        for model in app.models:
            for f in _columns(model):
                if not f.is_relation or not f.related_model:
                    continue
                if is_schema_model(model):
                    # A schema's keys name a model of the same schema, literally.
                    if f.related_model not in schema_names.get(app.name, ()):
                        continue
                    target_parts = (app.name, f.related_model)
                elif f.related_model == "self":
                    target_parts = (app.name, model.name)
                else:
                    tail = resolve_related_tail(f.related_model, user_name)
                    target_apps = targets.get((is_schema_model(model), tail or ""))
                    if tail is None or not target_apps:
                        continue
                    target_app = related_model_app(
                        f.related_model, tail, app.name, target_apps
                    )
                    target_parts = (target_app, tail)
                target = ".".join(target_parts)
                field, target_pk = f.name, pk_by_model.get(target_parts, "id")
                if f.key_columns and f.references:
                    # A row of its own is named after the relation, not a column.
                    at = f.key_columns.index(f.name) if f.name in f.key_columns else 0
                    field, target_pk = f.key_columns[at], f.references[at]
                edges.append(
                    _Edge(
                        src=f"{app.name}.{model.name}",
                        field=field,
                        kind=f.relation_kind or "ForeignKey",
                        target=target,
                        target_pk=target_pk,
                        on_delete=f.on_delete,
                        through=f.through_model,
                        columns=f.key_columns,
                        references=f.references,
                        src_parts=(app.name, model.name),
                        target_parts=target_parts,
                    )
                )
    return edges


# ---------------------------------------------------------------------------
# DBML
# ---------------------------------------------------------------------------

# Django on_delete → DBML ref setting (https://dbml.dbdiagram.io/docs/#ref)
_DBML_ON_DELETE = {
    "CASCADE": "cascade",
    "SET_NULL": "set null",
    "SET_DEFAULT": "set default",
    "PROTECT": "restrict",
    "RESTRICT": "restrict",
    "DO_NOTHING": "no action",
    # Django 6.1: the same policies enforced by the database itself.
    "DB_CASCADE": "cascade",
    "DB_SET_NULL": "set null",
    "DB_SET_DEFAULT": "set default",
    # SQLAlchemy ``ForeignKey(ondelete=...)`` spells the SQL keywords.
    "NO_ACTION": "no action",
}


def _dbml_type(column_type: str) -> str:
    """A column type as DBML reads it: in double quotes when it has a space
    outside brackets (``double precision``); ``varchar(255)`` stays as is."""
    if re.search(r"\s", re.sub(r"\([^()]*\)", "", column_type)):
        return '"' + column_type.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return column_type


def _dbml_name(name: str) -> str:
    """A column name as DBML reads it: in double quotes unless it is a plain
    identifier (``gorm:"column:user name"`` keeps its space)."""
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        return name
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _dbml_table(app: str, model: str) -> str:
    """A model as a DBML schema-qualified table name. An app named after its
    directory may hold a dot or a dash (``laravel.io``), and a Sequelize model
    defined as ``define('Audit.Log', ...)`` a dot: DBML reads either only in
    double quotes, so each part is quoted on its own."""
    return f"{_dbml_name(app)}.{_dbml_name(model)}"


def build_dbml(index: WorkspaceIndex) -> str:
    """DBML document — paste into https://dbdiagram.io/d."""
    lines: list[str] = [
        f"// {_schema_label(index)} schema exported by orm-lens",
        "// Paste into https://dbdiagram.io/d — apps map to DBML schemas.",
        "",
    ]
    for app in index.apps:
        for model in app.models:
            pk = _pk_field(model)
            lines.append(f"Table {_dbml_table(app.name, model.name)} {{")
            if pk is None:
                lines.append(f"  id {_implicit_pk_type(model)} [pk]")
            pk_columns = _primary_key_columns(model)
            # A composite key is one index (https://dbml.dbdiagram.io/docs/#index-definition),
            # not a [pk] on each column, which reads as several keys.
            composite = len(pk_columns) > 1
            for f in _columns(model):
                if not _is_column(model, f):
                    continue
                marker = " [pk]" if f in pk_columns and not composite else ""
                lines.append(f"  {_dbml_name(f.name)} {_dbml_type(f.type)}{marker}")
            for f in _columns(model):
                if not _is_column(model, f):
                    lines.append(f"  {_dbml_name(f.name)} {f.relation_kind or 'ForeignKey'}")
            if composite:
                lines.append("  indexes {")
                lines.append(f"    ({', '.join(_dbml_name(f.name) for f in pk_columns)}) [pk]")
                lines.append("  }")
            src = _short_source(app.path, app.name, model).replace("'", "\\'")
            # ParsedModel.line_number is zero-based; DBML notes are shown to
            # users, so keep them consistent with the other human-facing
            # formatters and report the conventional one-based line number.
            lines.append(f"  Note: 'line {model.line_number + 1} of {src}'")
            lines.append("}")
            lines.append("")

    for e in _collect_edges(index):
        if e.kind == "ManyToManyField":
            arrow = "<>"
        elif e.kind == "OneToOneField":
            arrow = "-"
        else:
            arrow = ">"
        settings = []
        if e.on_delete and e.on_delete.upper() in _DBML_ON_DELETE:
            settings.append(f"delete: {_DBML_ON_DELETE[e.on_delete.upper()]}")
        suffix = f" [{', '.join(settings)}]" if settings else ""
        source, target = _dbml_name(e.field), _dbml_name(e.target_pk)
        if len(e.columns) > 1:
            source = f"({', '.join(map(_dbml_name, e.columns))})"
            target = f"({', '.join(map(_dbml_name, e.references))})"
        lines.append(
            f"Ref: {_dbml_table(*e.src_parts)}.{source} {arrow} {_dbml_table(*e.target_parts)}.{target}{suffix}"
        )
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# D2
# ---------------------------------------------------------------------------


# Keys D2 reads as an attribute of the shape instead of a child: a column
# named ``width`` would set the table's width, ``label`` its title. D2 says to
# quote a reserved keyword to use it as a name
# (https://d2lang.com/tour/sql-tables), and it matches them in any case.
_D2_RESERVED = frozenset(
    {
        # attributes
        "label", "desc", "shape", "icon", "constraint", "tooltip", "link",
        "near", "width", "height", "direction", "top", "left", "grid-rows",
        "grid-columns", "grid-gap", "vertical-gap", "horizontal-gap",
        "class", "classes", "vars", "style", "source-arrowhead",
        "target-arrowhead",
        # style keywords, only valid under ``style``
        "opacity", "stroke", "fill", "fill-pattern", "stroke-width",
        "stroke-dash", "border-radius", "font", "font-size", "font-color",
        "bold", "italic", "underline", "text-transform", "shadow", "multiple",
        "double-border", "3d", "animated", "filled",
        # boards
        "layers", "scenarios", "steps",
    }
)


def _d2_key(name: str) -> str:
    """``name`` as a D2 key, quoted when D2 would read it as a keyword."""
    return f'"{name}"' if name.lower() in _D2_RESERVED else name


def _d2_path(*parts: str) -> str:
    """Dotted D2 key (``app.Model.field``) with each part made safe."""
    return ".".join(_d2_key(p) for p in parts)


def build_d2(index: WorkspaceIndex) -> str:
    """D2 document with ``sql_table`` shapes — render via ``d2 in.d2 out.svg``.

    Dotted keys nest models inside their app container automatically, which
    keeps multi-app schemas legible without manual layout.
    """
    lines: list[str] = [
        f"# {_schema_label(index)} schema exported by orm-lens",
        "# Render: d2 schema.d2 schema.svg   (https://d2lang.com)",
        "",
        "direction: right",
        "",
    ]
    for app in index.apps:
        for model in app.models:
            pk = _pk_field(model)
            lines.append(f"{_d2_path(app.name, model.name)}: {{")
            lines.append("  shape: sql_table")
            if pk is None:
                lines.append(
                    f"  id: {_implicit_pk_type(model)} {{constraint: primary_key}}"
                )
            pk_columns = _primary_key_columns(model)
            for f in _columns(model):
                if not _is_column(model, f):
                    continue
                constraints = []
                if f in pk_columns:
                    constraints.append("primary_key")
                if f.is_relation:
                    constraints.append("foreign_key")
                if len(constraints) > 1:
                    constraint = f" {{constraint: [{'; '.join(constraints)}]}}"
                elif constraints:
                    constraint = f" {{constraint: {constraints[0]}}}"
                else:
                    constraint = ""
                lines.append(f"  {_d2_key(f.name)}: {f.type}{constraint}")
            for f in _columns(model):
                if not _is_column(model, f):
                    lines.append(
                        f"  {_d2_key(f.name)}: {f.relation_kind or 'ForeignKey'} "
                        "{constraint: foreign_key}"
                    )
            lines.append("}")
            lines.append("")

    for e in _collect_edges(index):
        label_parts = [e.kind]
        if e.on_delete:
            label_parts.append(e.on_delete)
        if e.through:
            label_parts.append(f"through {e.through}")
        label = " · ".join(label_parts)
        src = _d2_path(*e.src.split("."), e.field)
        target = _d2_path(*e.target.split("."), e.target_pk)
        lines.append(f'{src} -> {target}: "{label}"')
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# PlantUML
# ---------------------------------------------------------------------------


def _puml_alias(qualified: str) -> str:
    return qualified.replace(".", "_")


def build_plantuml(index: WorkspaceIndex) -> str:
    """PlantUML entity diagram with crow's-foot cardinality."""
    lines: list[str] = [
        "@startuml",
        f"' {_schema_label(index)} schema exported by orm-lens",
        "hide circle",
        "skinparam linetype ortho",
        "skinparam roundCorner 8",
        "skinparam shadowing false",
        "",
    ]
    for app in index.apps:
        for model in app.models:
            qualified = f"{app.name}.{model.name}"
            pk_columns = _primary_key_columns(model)
            lines.append(f'entity "{qualified}" as {_puml_alias(qualified)} {{')
            if _needs_implicit_pk(model):
                lines.append(f"  * id : {_implicit_pk_type(model)}")
            for pk in pk_columns:
                fk = " <<FK>>" if pk.is_relation and _is_column(model, pk) else ""
                lines.append(f"  * {pk.name} : {pk.type}{fk}")
            lines.append("  --")
            for f in _columns(model):
                if not _is_column(model, f) or f in pk_columns:
                    continue
                fk = " <<FK>>" if f.is_relation else ""
                lines.append(f"  {f.name} : {f.type}{fk}")
            for f in _columns(model):
                if not _is_column(model, f):
                    lines.append(f"  {f.name} : {f.relation_kind or 'ForeignKey'}")
            lines.append("}")
            lines.append("")

    for e in _collect_edges(index):
        if e.kind == "ManyToManyField":
            arrow = "}o--o{"
        elif e.kind == "OneToOneField":
            arrow = "||--||"
        else:
            arrow = "}o--||"
        label_parts = [e.field]
        if e.on_delete:
            label_parts.append(e.on_delete)
        if e.through:
            label_parts.append(f"through {e.through}")
        lines.append(
            f"{_puml_alias(e.src)} {arrow} {_puml_alias(e.target)} : "
            f"{' / '.join(label_parts)}"
        )
    lines.append("")
    lines.append("@enduml")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Graphviz DOT
# ---------------------------------------------------------------------------


def _dot_quote(value: str) -> str:
    """Return a quoted DOT string with JSON-compatible escaping."""
    return json.dumps(value, ensure_ascii=False)


def _dot_table(model: ParsedModel) -> str:
    """Graphviz HTML label for one model and its fields."""
    pk_columns = _primary_key_columns(model)
    rows = [
        '<TABLE BORDER="1" CELLBORDER="0" CELLSPACING="0" CELLPADDING="4">',
        (
            '<TR><TD COLSPAN="2" BGCOLOR="#e8eef7">'
            f"<B>{html.escape(model.name)}</B></TD></TR>"
        ),
    ]
    if _needs_implicit_pk(model):
        rows.append(
            f"<TR><TD ALIGN=\"LEFT\"><B>id</B></TD><TD>{_implicit_pk_type(model)} · PK</TD></TR>"
        )
    for field in _columns(model):
        if not _is_column(model, field):
            continue
        name = html.escape(field.name)
        field_type = html.escape(field.type)
        if field in pk_columns:
            name = f"<B>{name}</B>"
            field_type += " · PK"
        if field.is_relation:
            field_type += " · FK"
        rows.append(
            f'<TR><TD ALIGN="LEFT">{name}</TD><TD>{field_type}</TD></TR>'
        )
    for field in _columns(model):
        if _is_column(model, field):
            continue
        rows.append(
            '<TR><TD ALIGN="LEFT">'
            f"{html.escape(field.name)}</TD><TD>"
            f"{html.escape(field.relation_kind or 'ForeignKey')} · FK</TD></TR>"
        )
    rows.append("</TABLE>")
    return "<" + "".join(rows) + ">"


def build_dot(index: WorkspaceIndex) -> str:
    """Graphviz DOT diagram with app clusters and crow's-foot-style edges."""
    lines: list[str] = [
        "digraph orm_lens {",
        '  graph [rankdir="LR", compound="true", fontname="Helvetica"];',
        '  node [shape="plain", fontname="Helvetica"];',
        '  edge [fontname="Helvetica", fontsize="10"];',
        "",
    ]
    for app in index.apps:
        lines.append(f"  subgraph {_dot_quote(f'cluster_{app.name}')} {{")
        lines.append(f"    label={_dot_quote(app.name)};")
        lines.append('    color="#b8c2cc";')
        lines.append('    style="rounded";')
        for model in app.models:
            qualified = f"{app.name}.{model.name}"
            lines.append(
                f"    {_dot_quote(qualified)} [label={_dot_table(model)}];"
            )
        lines.append("  }")
        lines.append("")

    for edge in _collect_edges(index):
        if edge.kind == "ManyToManyField":
            arrowtail, arrowhead = "crow", "crow"
        elif edge.kind == "OneToOneField":
            arrowtail, arrowhead = "tee", "tee"
        else:
            arrowtail, arrowhead = "crow", "tee"
        label_parts = [f"{edge.field} → {edge.target_pk}", edge.kind]
        if edge.on_delete:
            label_parts.append(edge.on_delete)
        if edge.through:
            label_parts.append(f"through {edge.through}")
        lines.append(
            f"  {_dot_quote(edge.src)} -> {_dot_quote(edge.target)} "
            f"[label={_dot_quote(' / '.join(label_parts))}, dir=\"both\", "
            f"arrowtail={_dot_quote(arrowtail)}, "
            f"arrowhead={_dot_quote(arrowhead)}];"
        )

    lines.append("}")
    return "\n".join(lines) + "\n"


# Registry used by the CLI and the MCP server — mermaid is handled by the
# original builder in cli.py and stays the default.
ER_BUILDERS = {
    "dbml": build_dbml,
    "d2": build_d2,
    "plantuml": build_plantuml,
    "dot": build_dot,
}
