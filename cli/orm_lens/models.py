"""Data classes for parsed models, whichever ORM declares them.

Mirrors the TypeScript ``types.ts`` shape so the CLI and the VS Code
extension emit the same camelCase JSON schema. Models of the other ORMs in
:data:`ORM_LABELS` reuse the same classes with their own ``orm``; the keys
only they carry are added to their JSON, so a Django model serializes
exactly as before.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any, Literal

RelationKind = Literal["ForeignKey", "ManyToManyField", "OneToOneField"]

#: Every supported ORM and the name shown for it, in display order.
ORM_LABELS = {
    "django": "Django",
    "sqlalchemy": "SQLAlchemy",
    "prisma": "Prisma",
    "drizzle": "Drizzle",
    "rails": "Rails",
    "efcore": "EF Core",
    "typeorm": "TypeORM",
    "sequelize": "Sequelize",
    "gorm": "GORM",
    "jpa": "JPA",
    "eloquent": "Eloquent",
}

#: ORMs whose models are read from a schema file, TypeScript, Go, Java or PHP rather
#: than from Python code. A Python relation never points at one of their models, every schema
#: is an app of its own, and a foreign key is a column with its own type.
SCHEMA_ORMS = frozenset({"prisma", "drizzle", "rails", "efcore", "typeorm", "sequelize", "gorm", "jpa", "eloquent"})


def schema_model_names(index: Any) -> dict[str, set[str]]:
    """Names of the schema-file models (Prisma, Drizzle, Rails, EF Core, TypeORM, Sequelize, GORM, JPA, Eloquent) of each app. A key
    in a schema file always points inside that same schema."""
    out: dict[str, set[str]] = {}
    for app in index.apps:
        names = {m.name for m in app.models if is_schema_model(m)}
        if names:
            out.setdefault(app.name, set()).update(names)
    return out


def is_schema_model(model: Any) -> bool:
    """True when ``model`` comes from a schema file (:data:`SCHEMA_ORMS`)."""
    return getattr(model, "orm", "django") in SCHEMA_ORMS


@dataclass
class ParsedField:
    name: str
    type: str
    args: str
    is_relation: bool
    line_number: int
    related_model: str | None = None
    relation_kind: RelationKind | None = None
    on_delete: str | None = None
    related_name: str | None = None
    through_model: str | None = None
    inherited_from: str | None = None
    """Abstract base this field was declared on, when it reached the model
    through inheritance rather than its own class body. ``None`` for a field
    the class declares itself."""
    declaration_file: str | None = field(default=None, repr=False, compare=False)
    """Source module for resolving class references in inherited fields."""
    nullable: bool | None = None
    """Whether the column is optional, for the parsers that record it
    (Prisma, Drizzle). ``None``, and left out of the JSON, for the others."""
    primary_key: bool = False
    """Part of the primary key, for the parsers that record it here (Prisma,
    Drizzle).
    Django and SQLAlchemy keep ``primary_key=True`` in :attr:`args`."""
    key_columns: tuple[str, ...] = ()
    """All columns of the foreign key, in order, for the parsers that record
    them (Prisma, Drizzle). Two keys on one column have a row each, so the row's name
    is not always one of them."""
    references: tuple[str, ...] = ()
    """Columns of the related model that :attr:`key_columns` point at."""

    def to_dict(self) -> dict:
        out = {
            "name": self.name,
            "type": self.type,
            "args": self.args,
            "isRelation": self.is_relation,
            "lineNumber": self.line_number,
        }
        if self.related_model is not None:
            out["relatedModel"] = self.related_model
        if self.relation_kind is not None:
            out["relationKind"] = self.relation_kind
        if self.on_delete is not None:
            out["onDelete"] = self.on_delete
        if self.related_name is not None:
            out["relatedName"] = self.related_name
        if self.through_model is not None:
            out["throughModel"] = self.through_model
        if self.nullable is not None:
            out["nullable"] = self.nullable
        if self.primary_key:
            out["primaryKey"] = True
        if self.key_columns:
            out["keyColumns"] = list(self.key_columns)
        if self.references:
            out["references"] = list(self.references)
        return out


@dataclass
class ParsedRelationship:
    """A SQLAlchemy ``relationship()`` attribute or a Prisma relation field.

    A navigation attribute, not a column: the foreign key lives on a
    :class:`ParsedField`. Kept apart from :attr:`ParsedModel.fields` so the
    ER emitters, which print every non-relation field as a column, never
    draw one for it.
    """

    name: str
    target: str | None
    """Class name of the related model, as written (``"Address"``)."""
    line_number: int
    lazy: str | None = "select"
    """SQLAlchemy loader strategy (``None`` for other ORMs): ``select`` (SQLAlchemy's default), ``selectin``,
    ``joined``, ``subquery``, ``immediate``, ``raise``, ``raise_on_sql``,
    ``noload``, ``dynamic`` or ``write_only``."""
    collection: bool | None = None
    """``True`` for a list/set of objects (one-to-many, many-to-many),
    ``False`` for a single object, ``None`` when the source does not say."""
    secondary: str | None = None
    """Association table of a many-to-many relationship."""
    back_populates: str | None = None
    backref: str | None = None
    via_backref: bool = False
    """``True`` when the attribute was created by a ``backref=`` on the
    other class rather than declared here."""
    inherited_from: str | None = None

    def to_dict(self) -> dict:
        out: dict[str, Any] = {
            "name": self.name,
            "target": self.target,
            "lineNumber": self.line_number,
        }
        if self.lazy is not None:
            out["lazy"] = self.lazy
        if self.collection is not None:
            out["collection"] = self.collection
        if self.secondary is not None:
            out["secondary"] = self.secondary
        if self.back_populates is not None:
            out["backPopulates"] = self.back_populates
        if self.backref is not None:
            out["backref"] = self.backref
        if self.via_backref:
            out["viaBackref"] = True
        if self.inherited_from is not None:
            out["inheritedFrom"] = self.inherited_from
        return out


@dataclass
class ParsedModel:
    name: str
    app_name: str
    file_path: str
    line_number: int
    base_classes: list[str]
    fields: list[ParsedField] = field(default_factory=list)
    meta: dict[str, str] = field(default_factory=dict)
    inherited_fields: list[ParsedField] = field(default_factory=list)
    """Fields this model gets from *abstract* bases, parent-first.

    Django copies an abstract base's fields onto every concrete descendant's
    own table, so schema-level consumers (drift, index suggestions) must count
    them as the model's own — see #58, where django-guardian's
    ``UserObjectPermission`` looked like it had dropped four migrated fields
    that its abstract base declares. Concrete (multi-table) inheritance is
    deliberately excluded: there the parent keeps its own table and the child
    only gains a ``parent_ptr``.

    Kept separate from :attr:`fields` (and, for Django, out of
    :meth:`to_dict`) so JSON consumers and the extension still see what each
    class literally declares. The CLI table, markdown and ER diagrams draw
    :meth:`all_fields`, because they describe the table.
    """
    orm: str = "django"
    """A key of :data:`ORM_LABELS`."""
    table_name: str | None = None
    """The mapped table; not set for Django. SQLAlchemy: ``__tablename__``,
    the naming rule of the declarative base, or the parent's table under
    single-table inheritance, and ``None`` when the source does not determine
    it. Prisma: ``@@map``, or the model name. Drizzle: the table's name, after
    its schema when that is not the default one. Rails: the table's name.
    EF Core: ``ToTable``, after its schema when it names one. TypeORM: the
    name ``@Entity`` gives, or the class name in snake_case, after its schema
    (``auth.users``) when it names one; a join table is in its own schema or
    its owner's, the same way. The schema is also ``meta["schema"]``.
    Sequelize: ``tableName``, or the model name in the plural. GORM: what
    ``TableName()`` returns, or the struct name in snake_case and plural,
    or singular with ``SingularTable: true``, after a ``TablePrefix``. JPA:
    ``@Table(name)``, or the entity name, as the naming strategy writes it
    (snake_case under Spring Boot), after its schema when it names one.
    Eloquent: the table the migrations build (``Schema::create``); the
    model mapped to it has ``$table``, or its class name in snake_case
    and plural (``Str::snake(Str::pluralStudly())``)."""
    relationships: list[ParsedRelationship] = field(default_factory=list)
    """Attributes that lead to other models without being columns:
    SQLAlchemy ``relationship()`` (own and inherited), Prisma relation fields."""
    removed_fields: list[str] = field(default_factory=list)
    """Names the class body sets to ``None``, which removes a field inherited
    from an abstract base (``username = None`` on an ``AbstractUser``)."""
    implicit_parent_links: set[str] = field(default_factory=set)
    """Auto-created Django parent-link columns that can suppress drift advisories."""
    implicit_parents: list[ParsedModel] = field(default_factory=list, repr=False, compare=False)
    """Concrete parents linked by those columns, used by ``cascade_preview``."""
    parent_table_fields: list[ParsedField] = field(default_factory=list, repr=False, compare=False)
    """Fields read from a concrete parent's table, nearest parent first.

    Set for multi-table children and proxies. The child's own table has no
    such columns, so :meth:`all_fields` leaves them out, but every instance
    still has the attributes."""
    custom_fields: list[ParsedField] = field(default_factory=list, repr=False, compare=False)
    """Internal: calls in the class body that may build a project's own field
    class. Empty once the scan has resolved them."""
    mptt_field_names: dict[str, str | None] = field(default_factory=dict, repr=False, compare=False)
    """Internal MPTTMeta names, with None for a dynamically set name."""
    meta_bases: list[str] | None = field(default=None, repr=False, compare=False)
    """Internal Meta declaration: None means absent, [] means a plain Meta.

    Explicit bases are source references, not imported or executed classes.
    """
    inherited_index_options: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    """Abstract Meta options used only for index coverage, never serialized."""

    def index_options(self) -> dict[str, str]:
        """Meta for index coverage, with own declarations taking precedence."""
        return {**self.inherited_index_options, **self.meta}

    def all_fields(self) -> list[ParsedField]:
        """Every field on this model's own table, parent-first.

        What Django would put in ``Model._meta.fields``: the abstract bases'
        fields, then the ones the class declares. Use this wherever the
        question is "what columns does this table have"; use :attr:`fields`
        where the question is "what does this class body say".
        """
        return [*self.inherited_fields, *self.fields]

    def to_dict(self) -> dict:
        out: dict[str, Any] = {
            "name": self.name,
            "appName": self.app_name,
            "filePath": self.file_path,
            "lineNumber": self.line_number,
            "baseClasses": list(self.base_classes),
            "fields": [f.to_dict() for f in self.fields],
            "meta": dict(self.meta),
        }
        if self.orm in SCHEMA_ORMS:
            # A column declared in another file than the model's (a later
            # migration, a mapped superclass, an embedded struct): its
            # lineNumber is in that file.
            for f, row in zip(self.fields, out["fields"]):
                if f.declaration_file and f.declaration_file != self.file_path:
                    row["declarationFile"] = f.declaration_file
        if self.orm != "django":
            out["orm"] = self.orm
            out["tableName"] = self.table_name
            out["inheritedFields"] = [f.to_dict() for f in self.inherited_fields]
            out["relationships"] = [r.to_dict() for r in self.relationships]
        return out


@dataclass
class ParsedApp:
    name: str
    path: str
    models: list[ParsedModel] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "path": self.path,
            "models": [m.to_dict() for m in self.models],
        }


@dataclass
class WorkspaceIndex:
    apps: list[ParsedApp] = field(default_factory=list)
    scanned_at: int = 0
    # Number of models.py-style files inspected in the scan that produced
    # this index — surfaced so ``--verbose`` can print a summary without a
    # second directory walk. Optional (default 0) for backward compat with
    # callers that build the index by hand in tests.
    scanned_files: int = 0

    def to_dict(self) -> dict:
        return {
            "apps": [a.to_dict() for a in self.apps],
            "scannedAt": self.scanned_at,
            "scannedFiles": self.scanned_files,
        }

    def total_models(self) -> int:
        return sum(len(a.models) for a in self.apps)

    def only(self, orm: str) -> WorkspaceIndex:
        """A copy holding just the models of one ORM (a key of
        :data:`ORM_LABELS`); apps left without models are dropped."""
        apps: list[ParsedApp] = []
        for app in self.apps:
            models = [m for m in app.models if m.orm == orm]
            if models:
                apps.append(ParsedApp(name=app.name, path=app.path, models=models))
        return WorkspaceIndex(
            apps=apps, scanned_at=self.scanned_at, scanned_files=self.scanned_files
        )

    def has_orm(self, orm: str) -> bool:
        return any(m.orm == orm for app in self.apps for m in app.models)


_USER_BASE_MARKERS = ("AbstractUser", "AbstractBaseUser")


def find_user_model(index: WorkspaceIndex) -> ParsedModel | None:
    """Return the workspace's Django User model, or ``None``.

    Heuristic: 1) first model whose bases include ``AbstractUser`` /
    ``AbstractBaseUser`` (dotted or bare); 2) fall back to any model named
    ``User``; 3) ``None`` if nothing matches. A Prisma or Drizzle model is
    never the Django user, even in a repository that has both. Used to resolve
    ``settings.AUTH_USER_MODEL`` references across parser/signals/query layers.
    """
    models = [m for app in index.apps for m in app.models if not is_schema_model(m)]
    for m in models:
        for b in m.base_classes:
            if b.split(".")[-1] in _USER_BASE_MARKERS:
                return m
    for m in models:
        if m.name == "User":
            return m
    return None


def find_user_model_from_dict(payload: dict) -> dict | None:
    """Same as :func:`find_user_model` but for a ``WorkspaceIndex.to_dict()``
    payload — returns the raw model dict, or ``None``."""
    apps = payload.get("apps") or []
    for app in apps:
        for m in app.get("models", []):
            for b in m.get("baseClasses", []) or []:
                if b.split(".")[-1] in _USER_BASE_MARKERS:
                    return m
    for app in apps:
        for m in app.get("models", []):
            if m.get("name") == "User":
                return m
    return None


def find_model(
    index: WorkspaceIndex, ref: str
) -> ParsedModel | None:
    """Look up a model in ``index`` by ``"app.Model"`` or bare ``"Model"``.

    Prefers a dotted match (unambiguous across apps); otherwise falls back
    to the first model with that class name. Returns ``None`` when nothing
    matches. Shared between the CLI and MCP server so lookup semantics stay
    consistent — a divergence used to silently return wrong results when the
    two lookup paths drifted.
    """
    # An app named after a directory may have dots (``api.v2``): try each
    # dot in turn, the first one first.
    start = ref.find(".")
    while start > 0:
        app_name, model_name = ref[:start], ref[start + 1:]
        for app in index.apps:
            if app.name == app_name:
                for m in app.models:
                    if m.name == model_name:
                        return m
        start = ref.find(".", start + 1)
    for app in index.apps:
        for m in app.models:
            if m.name == ref:
                return m
    return None


def resolve_related_tail(
    related_model: str | None, user_model_name: str | None
) -> str | None:
    """Turn ``related_model`` into the target model name used by schema lookups.

    Substitutes ``settings.AUTH_USER_MODEL`` / bare ``AUTH_USER_MODEL`` with
    the workspace's actual User model name. Otherwise returns the last
    dotted segment (``"orders.Order"`` → ``"Order"``).
    """
    if not related_model:
        return related_model
    tail = related_model.rsplit(".", 1)[-1]
    if tail == "AUTH_USER_MODEL" and user_model_name:
        return user_model_name
    return tail


def resolve_related_target(
    related_model: str | None, user_model_name: str | None = None
) -> tuple[str | None, str | None]:
    """Return ``(app_label, model_name)`` for a relation reference.

    ``app_label`` is ``None`` when the reference names no app: a bare
    ``Model``, ``self``, or ``settings.AUTH_USER_MODEL``. The last one is
    resolved to the workspace's user model, which can live in any app.
    """
    if not related_model:
        return None, None
    tail = related_model.rsplit(".", 1)[-1]
    if tail == "AUTH_USER_MODEL":
        return None, user_model_name
    if "." not in related_model:
        return None, tail
    return related_model.rsplit(".", 1)[0], tail


def related_model_app(
    related_model: str, tail: str, source_app: str, apps: list[str]
) -> str:
    """App of the model a relation points at, among ``apps``, the apps that
    define a model named ``tail``, in scan order.

    An app-qualified reference (``"order.Line"``) keeps its app. A bare name
    is the model in the field's own app when that app has one, as Django
    resolves it. Otherwise the first app wins.
    """
    if "." in related_model:
        label = related_model.rsplit(".", 1)[0]
        if label in apps:
            return label
    if source_app in apps:
        return source_app
    return apps[0]


def workspace_app_names(index: WorkspaceIndex) -> set[str]:
    """The app names the scan found, which is each app's directory name.

    A relation string carries Django's app *label*, and an ``AppConfig`` can
    set that label to something else (wagtail's ``images/`` app is labelled
    ``wagtailimages``). Comparing the label against these names says whether
    it names a workspace app at all, which is what
    :func:`relation_points_at` needs to decide whether the label can filter.

    Prisma and Drizzle schemas are left out: a Python relation never names
    one, so a
    schema in a directory called ``wagtailimages`` must not make that label
    look like an app of its own.
    """
    return {
        app.name
        for app in index.apps
        if not app.models or any(not is_schema_model(m) for m in app.models)
    }


def relation_points_at(
    related_model: str | None,
    model_name: str,
    app_name: str | None = None,
    user_model_name: str | None = None,
    known_apps: Collection[str] | None = None,
    source_app: str | None = None,
) -> bool:
    """True when ``related_model`` names ``app_name.model_name``.

    A bare ``Model`` resolves against ``source_app`` (the app declaring the
    relation) when given, matching Django's rule that an unqualified relation
    string refers to a model in the same app. When ``source_app`` is omitted,
    a bare name matches by model name alone.
    A qualified ``billing.Owner`` matches ``shop.Owner`` only when the app
    labels agree: Django resolves the string against the app registry, and
    two apps can define the same model name.

    The prefix is an app *label*, not necessarily a directory name. When
    ``known_apps`` (see :func:`workspace_app_names`) is given and the prefix
    names none of those apps, the label is an ``AppConfig`` alias for an app
    the scan knows under another name (``wagtailimages`` for ``images/``).
    Nothing then says which app it meant, so it falls back to the model name
    alone: a delete preview that hides a real row is the worse error.
    """
    target_app, target_name = resolve_related_target(related_model, user_model_name)
    if target_name != model_name:
        return False
    if (
        target_app is None
        and source_app is not None
        and related_model
        and related_model != "self"
        and related_model.rsplit(".", 1)[-1] != "AUTH_USER_MODEL"
    ):
        target_app = source_app
    if target_app is None or app_name is None or target_app == app_name:
        return True
    return known_apps is None or target_app not in known_apps


def cascade_preview(index: WorkspaceIndex, ref: str) -> dict[str, Any]:
    """Preview what ``<Model>.delete()`` does to the rest of the schema.

    Groups every inbound relation by its ``on_delete`` behaviour:
    ``cascade_kills`` (rows deleted with the target), ``set_null``
    (FK nulled/reset), ``protected`` (delete blocked by PROTECT/RESTRICT),
    ``unhandled`` (DO_NOTHING: Django leaves the rows, so the FK constraint
    fails the delete; ``"db_constraint": false`` when there is none and the
    rows are left pointing nowhere instead), and ``custom`` (custom callables
    whose behavior needs manual review).
    Django 6.1's ``DB_CASCADE`` / ``DB_SET_NULL`` / ``DB_SET_DEFAULT`` join
    the matching bucket with ``"db_level": true``. Static source analysis —
    ``count_hint`` stays ``"unknown"`` because we never touch a database.

    Shared by the CLI ``cascade`` command and the MCP ``cascade_preview``
    tool so both surfaces answer identically. Returns an ``"error"`` key
    (instead of raising) when ``ref`` doesn't resolve, matching the
    analyzer-module convention.
    """
    m = find_model(index, ref)
    if m is None:
        return {"target": ref, "error": "model not found in workspace"}
    target_app = None
    for app in index.apps:
        if m in app.models:
            target_app = app.name
            break
    out: dict[str, Any] = {
        "target": f"{target_app}.{m.name}" if target_app else m.name,
        "cascade_kills": [],
        "set_null": [],
        "protected": [],
        "unhandled": [],
        "custom": [],
    }
    user_model = find_user_model(index)
    user_name = user_model.name if user_model is not None else None
    known_apps = workspace_app_names(index)
    for app in index.apps:
        for other in app.models:
            is_self = other is m
            if any(parent is m for parent in other.implicit_parents):
                out["cascade_kills"].append({
                    "model": f"{app.name}.{other.name}",
                    "via_field": f"{m.name.lower()}_ptr",
                    "count_hint": "unknown",
                })
            # Abstract-base fields are copied onto every concrete child's
            # table, so they are inbound relations too. ``fields`` alone
            # misses them: an Owned mixin's FK looked isolated.
            for f in other.all_fields():
                if not f.is_relation or not f.related_model:
                    continue
                related_tail = resolve_related_tail(f.related_model, user_name)
                if related_tail == "self":
                    if not is_self:
                        continue
                elif not relation_points_at(
                    f.related_model,
                    m.name,
                    target_app,
                    user_name,
                    known_apps,
                    app.name,
                ):
                    continue
                on_delete = (f.on_delete or "").upper()
                entry: dict[str, Any] = {
                    "model": f"{app.name}.{other.name}",
                    "via_field": f.name,
                }
                if is_self:
                    entry["self"] = True
                if on_delete in _DB_LEVEL_ON_DELETE:
                    entry["db_level"] = True
                if on_delete in _CASCADE_ON_DELETE:
                    entry["count_hint"] = "unknown"
                    out["cascade_kills"].append(entry)
                elif on_delete in _SET_ON_DELETE:
                    out["set_null"].append(entry)
                elif on_delete in ("PROTECT", "RESTRICT"):
                    out["protected"].append(entry)
                elif on_delete == "DO_NOTHING":
                    if _NO_DB_CONSTRAINT.search(f.args or ""):
                        entry["db_constraint"] = False
                    out["unhandled"].append(entry)
                elif f.on_delete and f.relation_kind != "ManyToManyField":
                    entry["on_delete"] = f.on_delete
                    out["custom"].append(entry)
    return out


# DO_NOTHING with db_constraint=False: no constraint to trip, so the delete
# succeeds and the referencing rows keep an id that points nowhere.
_NO_DB_CONSTRAINT = re.compile(r"\bdb_constraint\s*=\s*False\b")


# Django 6.1 added database-level policies: the FK constraint carries
# ON DELETE and the database does the work, so Django's delete collector
# never sees those rows and sends no pre_delete/post_delete for them. The
# rows still go, or get nulled, so they land in the same buckets, marked
# ``db_level`` so a reader knows no signal handler will run.
_DB_LEVEL_ON_DELETE = frozenset({"DB_CASCADE", "DB_SET_NULL", "DB_SET_DEFAULT"})
_CASCADE_ON_DELETE = frozenset({"CASCADE", "DB_CASCADE"})
_SET_ON_DELETE = frozenset(
    {"SET_NULL", "SET_DEFAULT", "SET", "DB_SET_NULL", "DB_SET_DEFAULT"}
)
