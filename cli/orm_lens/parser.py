"""Django models.py parser — Python port of the VS Code extension parser.

Static regex-based parser. Zero third-party deps. Produces a structurally
compatible schema with the TypeScript ``src/parser.ts`` (fields, relations,
Meta) — the cross-language golden fixture under ``test/`` pins the shared
shape. Note: indent detection on the Python side expands tabs to width 4
and clamps to 32 (ReDoS mitigation); the TypeScript side reports raw
character width. Both agree on the common 4-space case.

Key semantics preserved from the TS parser:
* multi-line ``class X(A, B):`` inheritance;
* non-model class filter (``ModelAdmin`` / ``ModelForm`` / ``Serializer`` etc.);
* per-class indent width detection (2/4/tab all work);
* both ``models.CharField(...)`` and bare ``CharField(...)`` imports;
* balanced-paren reader for multi-line field arg blocks;
* first-arg extraction for FK/O2O/M2M ``related_model``;
* ``class Meta:`` attribute capture.
"""

from __future__ import annotations

import ast
import functools
import os
import re
import sys
import time
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from fnmatch import fnmatch
from pathlib import Path

from ._paths import BROAD_SKIP_DIRS, _app_dir_for, _package_dir
from .drizzle_parser import scan_drizzle_models
from .efcore_snapshot_parser import scan_efcore_models
from .eloquent_parser import scan_eloquent_models
from .gorm_parser import scan_gorm_models
from .jpa_parser import scan_jpa_models
from .models import (
    ParsedApp,
    ParsedField,
    ParsedModel,
    WorkspaceIndex,
)
from .prisma_parser import scan_prisma_models
from .rails_schema_parser import scan_rails_models
from .sequelize_parser import scan_sequelize_models
from .sqlalchemy_parser import (
    declares_sqlalchemy,
    is_sqlalchemy_only_source,
    scan_sqlalchemy_models,
)
from .typeorm_parser import scan_typeorm_models

RELATION_TYPES: tuple[str, ...] = ("ForeignKey", "ManyToManyField", "OneToOneField")

# django-mptt's Tree* fields are thin subclasses of Django's own relation
# fields — same ``to``, same ``on_delete``, same ``related_name``. Mapping the
# name to its Django counterpart is therefore the whole fix: every extractor
# below keeps working unchanged, and a ``TreeForeignKey('self', ...)`` produces
# the same self-edge a plain ``ForeignKey('self', ...)`` does.
TREE_FIELD_ALIASES: dict[str, str] = {
    "TreeForeignKey": "ForeignKey",
    "TreeOneToOneField": "OneToOneField",
    "TreeManyToManyField": "ManyToManyField",
    # django-sortedm2m: a ManyToManyField with an ordered through table.
    "SortedManyToManyField": "ManyToManyField",
    # django-modelcluster (Wagtail): subclasses of ForeignKey / ManyToManyField.
    "ParentalKey": "ForeignKey",
    "ParentalManyToManyField": "ManyToManyField",
    # django-annoying: a OneToOneField that creates the related row on first
    # access. Baserow ships its own field of the same name.
    "AutoOneToOneField": "OneToOneField",
}

# ``(?:\s*\[[^\]]*\])?`` — optional PEP-695 generic type parameter list
# introduced in Python 3.12, e.g. ``class Container[T](models.Model):``.
# Only handles a single-line, non-nested bracket group — nested brackets in
# class-header generics are vanishingly rare and don't warrant a full
# bracket matcher.
CLASS_RE = re.compile(
    r"^class\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s*\[[^\]]*\])?\s*"
    r"(?:\(([^)]*)\))?\s*:"
)
CLASS_START_RE = re.compile(
    r"^class\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s*\[[^\]]*\])?\s*\("
)

# A call in a base list, e.g. ``ExportModelOperationsMixin("recipe")`` — its
# result can't be resolved statically, so ``_read_multiline_class`` drops the
# call and keeps the other bases (issue #335).
#
# The match starts at the beginning of the dotted word, not at whichever of
# its characters the scan happens to be on: unanchored, a long name was
# rescanned from each of its characters, so one substitution was quadratic in
# the length of the name. The group is what comes before the word's first
# ASCII letter (digits, dots); it is put back, as the unanchored pattern
# never removed it either.
_CALL_IN_BASES_RE = re.compile(r"(?<![\w.])((?:[^\WA-Za-z_]|\.)*)[A-Za-z_][\w.]*\s*\([^()]*\)")
# Each pass drops one level of nested calls and rescans the base list. Real
# base lists nest two or three deep; a header nested deeper than this is left
# alone instead of being rescanned once per level.
_MAX_CALL_NESTING = 64

NON_MODEL_TAIL = re.compile(
    r"^(ModelAdmin|ModelForm|ModelSerializer|ModelChoiceField|"
    r"ModelMultipleChoiceField|Serializer|Form|Admin|View|ViewSet|"
    r"Manager|QuerySet|Config|AppConfig|Response|Handler|Middleware|"
    r"Backend|Command|ContextMixin|TemplateResponseMixin|\w*TestCase)$"
)

# ``name = models.Manager()`` declares a manager and ``models.TextChoices(...)``
# declares a functional choices enum, not columns. FIELD_RE matches any
# ``models.<Name>(``, so these need an explicit skip in _collect_defs.
# TaggableManager is a real relation and must stay a field.
_NOT_A_FIELD = frozenset({"Manager", "QuerySet", "Choices", "TextChoices", "IntegerChoices"})

BARE_FIELD_TYPES = "|".join(
    [
        "CharField", "TextField", "SlugField", "EmailField", "URLField", "UUIDField",
        "IntegerField", "BigIntegerField", "SmallIntegerField",
        "PositiveIntegerField", "PositiveSmallIntegerField", "PositiveBigIntegerField",
        "FloatField", "DecimalField",
        "BooleanField", "NullBooleanField",
        "DateTimeField", "DateField", "TimeField", "DurationField",
        "JSONField", "BinaryField",
        "GeneratedField",
        "ArrayField", "HStoreField", "SearchVectorField",
        "IntegerRangeField", "BigIntegerRangeField", "DecimalRangeField",
        "DateRangeField", "DateTimeRangeField",
        "CICharField", "CIEmailField", "CITextField",
        "GeometryField", "PointField", "LineStringField", "PolygonField",
        "MultiPointField", "MultiLineStringField", "MultiPolygonField",
        "GeometryCollectionField", "RasterField",
        "FileField", "ImageField", "FilePathField",
        "GenericIPAddressField",
        "AutoField", "BigAutoField", "SmallAutoField",
        "ForeignKey", "OneToOneField", "ManyToManyField",
        "TaggableManager",
        "GenericForeignKey",
        "TreeForeignKey", "TreeOneToOneField", "TreeManyToManyField",
        # Field classes from common third-party packages (issue #377). They
        # live in site-packages, which the scanner never reads, so the name
        # has to be known here.
        "I18nCharField", "I18nTextField",  # django-i18nfield
        "SortedManyToManyField",  # django-sortedm2m
        "ParentalKey", "ParentalManyToManyField",  # django-modelcluster (Wagtail)
        "AutoOneToOneField",  # django-annoying
        "PhoneNumberField",  # django-phonenumber-field
        "CountryField",  # django-countries
        "VectorField", "HalfVectorField", "SparseVectorField",  # pgvector
        "ColorField",  # django-colorfield
        "MultiSelectField",  # django-multiselectfield
        "AutoSlugField",  # django-autoslug, django-extensions
    ]
)
_BARE_FIELD_NAMES = frozenset(BARE_FIELD_TYPES.split("|"))
#: A base from ``django.db.models`` is a column type under any of these names.
_DJANGO_FIELD_MODULE = re.compile(r"^django\.(?:db|contrib\.gis\.db)\.models(?:\.|$)")
_DJANGO_FIELD_TAIL = re.compile(r"(?:Field|ForeignKey)$")
#: A first argument that is a field constructor: ``models.CharField(``,
#: ``ArrayField(``, ``fields.EncryptedField(``.
_WRAPPED_ARG_RE = re.compile(r"(?:[A-Za-z_]\w*\.)*(?=[A-Z])\w*(?:Field|ForeignKey)\s*\(")
_LEADING_COMMENTS_RE = re.compile(r"^(?:\s*#[^\n]*\n)*\s*")
#: Form and serializer fields share their names with the model ones.
_NOT_MODEL_FIELD_MODULE = re.compile(
    r"(?:^|\.)(?:forms|serializers|rest_framework|django_filters|filters|wtforms|marshmallow"
    r"|graphene|import_export)(?:\.|$)"
)
_FIELD_IMPORT_RE = re.compile(
    r"^from\s+(?:django\.db\.models(?:\.[\w.]+)?|django\.contrib\.postgres\.(?:fields(?:\.[\w.]+)?|search))"
    r"\s+import\s+"
)
_IMPORT_ALIAS_RE = re.compile(r"([A-Za-z_]\w*)\s+as\s+([A-Za-z_]\w*)")
# The bare callee of a ``name = cast(...)`` assignment, read from the
# assignment RHS. A ``#`` inside a quoted annotation (e.g.
# ``Annotated[str, "# x"]``) is not treated as a comment, while a ``#``
# starting a real trailing comment still stops the scan — a ``cast(...)``
# inside a comment is never matched. Deliberately does not match
# ``typing.cast(...)`` — a qualified call cannot be a field alias — so a real
# removal (``username = cast(Any, None)``) stays a removal even when a field
# class happens to be imported as ``cast`` elsewhere in the file. A linear
# scan replaces a regex because overlapping string alternatives
# (``"""..."""`` vs. ``"..."``) allow catastrophic backtracking on adjacent
# quotes, stalling the scan; the scanner consumes each quoted string through
# its first unescaped closing delimiter, atomically.
_CAST_CALLEE_TAIL_RE = re.compile(r"\s*([A-Za-z_]\w*)\s*\([^()]*,\s*None\s*\)")


def _find_cast_callee(line: str) -> str | None:
    """Return the callee name of a ``cast(..., None)`` call on one line, or None."""
    i = 0
    n = len(line)
    while i < n:
        c = line[i]
        if c in "#\n":
            return None
        if c in "\"'":
            q = c
            triple = line.startswith(q * 3, i)
            j = i + (3 if triple else 1)
            while j < n:
                if line[j] == "\\":
                    j += 2
                    continue
                if triple:
                    if line.startswith(q * 3, j):
                        j += 3
                        break
                elif line[j] == q:
                    j += 1
                    break
                j += 1
            i = j
            continue
        if c == "=":
            m = _CAST_CALLEE_TAIL_RE.match(line, i + 1)
            if m:
                return m.group(1)
            i += 1
            continue
        i += 1
    return None


def _read_multiline_class(lines: Sequence[str], start: int):
    """Read a possibly-multi-line ``class Foo(Bar,\n    Baz):`` header.

    Returns ``(match, end_line_idx)`` on success, ``(None, end_line_idx)``
    when the parens closed but the joined buffer did not match a class
    signature, and ``(None, start)`` when the wrap never closes (truncated
    or malformed file). Always a tuple.

    Advance semantics for the caller:
    * closed-but-no-match: use ``end_line_idx`` to skip past the whole
      wrapped section without re-scanning each continuation line;
    * never-closes: advance one line past ``start`` so the outer loop
      keeps making progress on the rest of the file instead of jumping
      to EOF (which used to drop any valid models below the malformed
      header).
    """
    buffer = lines[start]
    depth = 0
    saw_open = False
    for i in range(start, len(lines)):
        src = lines[i] if i == start else lines[i].lstrip()
        for ch in src:
            if ch == "(":
                depth += 1
                saw_open = True
            elif ch == ")":
                depth -= 1
        if i > start:
            buffer += " " + src
        if saw_open and depth == 0:
            head, _paren, rest = buffer.partition("(")
            for _ in range(_MAX_CALL_NESTING):
                # ``Mixin("label")`` in a base list is a call whose result
                # can't be resolved statically; drop it, keep the other bases.
                # The loop strips nested calls from the inside out, so
                # ``Mixin(get_label("x"))`` is dropped in two passes.
                stripped = _CALL_IN_BASES_RE.sub(r"\1", rest)
                if stripped == rest:
                    break
                rest = stripped
            else:
                # Every pass still found a call. If one is left, the base
                # list is only half reduced, and CLASS_RE would take a ``):``
                # inside it for the end of the header and return the bases
                # cut off mid-call. Unread is the honest answer.
                if _CALL_IN_BASES_RE.search(rest):
                    return None, i
            m = CLASS_RE.match(head + "(" + rest)
            if m:
                return m, i
            return None, i
    return None, start


_COND_OPENER_RE = re.compile(r"^\s*(if|elif|else|try|except|finally)\b")
_METHOD_OR_CLASS_RE = re.compile(r"^\s*(?:(?:async\s+)?def|class)\s+")
_DEF_NAME_RE = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)")


def _line_indent_width(line: str) -> int:
    return len(line) - len(line.lstrip())


def _find_block_header_end(lines: Sequence[str], start: int) -> int | None:
    """Return the line index holding the terminating ``:`` of a compound header."""
    depth = 0
    quote: str | None = None
    i = start
    while i < len(lines):
        line = lines[i]
        idx = 0
        n = len(line)
        while idx < n:
            ch = line[idx]
            if quote is not None:
                if ch == "\\" and idx + 1 < n:
                    idx += 2
                    continue
                if len(quote) == 3:
                    if line[idx : idx + 3] == quote:
                        quote = None
                        idx += 3
                        continue
                elif ch == quote:
                    quote = None
                idx += 1
                continue
            if ch == "#":
                break
            if line[idx : idx + 3] in ("'''", '"""'):
                quote = line[idx : idx + 3]
                idx += 3
                continue
            if ch in ("'", '"'):
                quote = ch
            elif ch in "([{":
                depth += 1
            elif ch in ")]}" and depth > 0:
                depth -= 1
            elif ch == ":" and depth == 0:
                if idx + 1 < n and line[idx + 1] == "=":
                    idx += 2
                    continue
                rest = line[idx + 1 :].lstrip()
                if not rest or rest.startswith("#"):
                    return i
                return None
            idx += 1
        if depth == 0 and quote is None and not line.rstrip().endswith("\\"):
            return None
        i += 1
    return None


def _cond_block_header_end(lines: Sequence[str], start: int) -> tuple[str, int] | None:
    """If ``lines[start]`` opens a conditional/try clause header, return ``(keyword, end_line)``."""
    match = _COND_OPENER_RE.match(lines[start])
    if not match:
        return None
    end_line = _find_block_header_end(lines, start)
    if end_line is None:
        return None
    return match.group(1), end_line


@dataclass
class _FieldScope:
    items: list[ParsedField] = dataclass_field(default_factory=list)
    seen: set[str] = dataclass_field(default_factory=set)
    cond_names: set[str] = dataclass_field(default_factory=set)


@dataclass
class _CondChain:
    hdr_indent: int
    kind: str  # "if" or "try"
    body_indent: int | None = None
    branches: list[_FieldScope] = dataclass_field(default_factory=list)
    has_else: bool = False
    section: str = "branch"  # "branch", "try_else", "finally"
    try_else: _FieldScope = dataclass_field(default_factory=_FieldScope)
    finally_scope: _FieldScope = dataclass_field(default_factory=_FieldScope)

    def current_scope(self) -> _FieldScope:
        if self.section == "try_else":
            return self.try_else
        if self.section == "finally":
            return self.finally_scope
        return self.branches[-1]

    def can_continue(self, kw: str) -> bool:
        if self.kind == "if":
            return not self.has_else and kw in ("elif", "else")
        return kw in ("except", "else", "finally")

    def advance(self, kw: str) -> None:
        self.body_indent = None
        if self.kind == "if":
            if kw == "else":
                self.has_else = True
            self.branches.append(_FieldScope())
            return
        if kw == "except":
            self.section = "branch"
            self.branches.append(_FieldScope())
        elif kw == "else":
            self.section = "try_else"
        elif kw == "finally":
            self.section = "finally"


def _record_field(scope: _FieldScope, parsed_field: ParsedField, is_conditional: bool) -> None:
    if is_conditional and parsed_field.name in scope.seen:
        return
    replaced_conditional = (not is_conditional) and (parsed_field.name in scope.cond_names)
    scope.seen.add(parsed_field.name)
    if is_conditional:
        scope.cond_names.add(parsed_field.name)
    if replaced_conditional:
        scope.cond_names.discard(parsed_field.name)
        idx = next(k for k, existing in enumerate(scope.items) if existing.name == parsed_field.name)
        scope.items[idx] = parsed_field
    else:
        scope.items.append(parsed_field)


def _scope_first_by_name(scope: _FieldScope) -> dict[str, ParsedField]:
    by_name: dict[str, ParsedField] = {}
    for parsed_field in scope.items:
        by_name.setdefault(parsed_field.name, parsed_field)
    return by_name


def _intersect_branch_fields(scopes: Sequence[_FieldScope]) -> list[ParsedField]:
    if not scopes:
        return []
    first = _scope_first_by_name(scopes[0])
    common = set(first)
    for scope in scopes[1:]:
        common &= {parsed_field.name for parsed_field in scope.items}
    return [parsed_field for name, parsed_field in first.items() if name in common]


def _finalize_cond_chain(chain: _CondChain) -> list[ParsedField]:
    """Return fields guaranteed across every path of *chain*."""
    if chain.kind == "if":
        if not chain.has_else:
            return []
        return _intersect_branch_fields(chain.branches)

    guaranteed: list[ParsedField] = []
    seen: set[str] = set()
    success_scope = _FieldScope(items=[*chain.branches[0].items, *chain.try_else.items])
    if len(chain.branches) > 1:
        try_fields = _intersect_branch_fields([success_scope, *chain.branches[1:]])
    else:
        # With no `except`, an exception in the try body aborts the class body,
        # so every class that gets created ran the whole try body.
        try_fields = success_scope.items
    for parsed_field in try_fields:
        if parsed_field.name not in seen:
            seen.add(parsed_field.name)
            guaranteed.append(parsed_field)
    for parsed_field in chain.finally_scope.items:
        if parsed_field.name not in seen:
            seen.add(parsed_field.name)
            guaranteed.append(parsed_field)
    return guaranteed


def _detect_class_indent(lines: Sequence[str], class_line_idx: int) -> int:
    end = min(class_line_idx + 30, len(lines))
    for i in range(class_line_idx + 1, end):
        m = re.match(r"^([\t ]+)\S", lines[i])
        if m:
            raw = m.group(1)
            width = sum(4 if ch == "\t" else 1 for ch in raw)
            return min(width, 32)
    return 4


_BODY_REGEX_CACHE: dict = {}


def _build_body_regexes(indent: int):
    cached = _BODY_REGEX_CACHE.get(indent)
    if cached is not None:
        return cached
    w = r"\s{" + str(indent) + r"}"
    # ``(?:\s*:[^=]+)?`` — optional PEP-526 type annotation between the field
    # name and ``=``, e.g. ``jti: CharField[str] = models.CharField(...)``.
    # ``[^=]+`` is safe because ``=`` never appears inside a type expression
    # (subscripts, unions, dotted refs, and generics all use other punctuation).
    ann = r"(?:\s*:[^=]+)?"
    # ``(?:[A-Za-z_][A-Za-z0-9_]*\.)?`` — optional single-identifier prefix on
    # the RHS. Covers:
    #   * aliased models module — ``from django.db import models as m; x = m.CharField(...)``
    #   * third-party field packages — ``x = jsonfield.JSONField(default=dict)``
    #   * standard bare imports — ``from django.db.models import CharField; x = CharField(...)``
    # Safe against false positives because the type name is still restricted
    # to Django's known field whitelist (BARE_FIELD_TYPES).
    prefix_opt = r"(?:[A-Za-z_][A-Za-z0-9_]*\.)?"
    result = {
        "FIELD_RE": re.compile(
            rf"^{w}([a-zA-Z_][a-zA-Z0-9_]*){ann}\s*=\s*models\.([A-Za-z_][A-Za-z0-9_]*)\s*\("
        ),
        "BARE_FIELD_RE": re.compile(
            rf"^{w}([a-zA-Z_][a-zA-Z0-9_]*){ann}\s*=\s*{prefix_opt}({BARE_FIELD_TYPES})\s*\("
        ),
        "ALIASED_FIELD_RE": re.compile(
            rf"^{w}([a-zA-Z_][a-zA-Z0-9_]*){ann}\s*=\s*([A-Za-z_][A-Za-z0-9_]*)\s*\("
        ),
        # A call that may build a project's own field class. Only classes are
        # of interest, and managers are never columns.
        "CUSTOM_FIELD_RE": re.compile(
            rf"^{w}([a-zA-Z_][a-zA-Z0-9_]*){ann}\s*=\s*"
            r"((?:[A-Za-z_]\w*\.)*[A-Z]\w*)(?<!Manager)(?<!QuerySet)\s*\("
        ),
        # ``name = deprecate_field(models.CharField(...))``: a function that
        # takes the field and gives it back.
        "WRAPPED_FIELD_RE": re.compile(
            rf"^{w}([a-zA-Z_][a-zA-Z0-9_]*){ann}\s*=\s*(?:[A-Za-z_]\w*\.)*[a-z_]\w*\s*\("
        ),
        # ``a = None``, chained ``a = b = None`` or ``a = cast(Any, None)``;
        # group 1 holds the targets.
        "REMOVED_RE": re.compile(
            rf"^{w}([a-zA-Z_][a-zA-Z0-9_]*(?:\s*=\s*[a-zA-Z_][a-zA-Z0-9_]*)*){ann}"
            r"\s*=\s*(?:None|(?:typing\.)?cast\([^()]*,\s*None\))\s*(?:#.*)?$"
        ),
        "META_START_RE": re.compile(rf"^{w}class\s+Meta\s*(?:\([^)]*\))?\s*:"),
        # For the body of ``class Meta``, at its own indent.
        "META_ITEM_RE": re.compile(
            rf"^{w}([a-zA-Z_][a-zA-Z0-9_]*){ann}\s*=\s*(.+?)\s*(#.*)?$"
        ),
        "META_BODY_RE": re.compile(r"^\s{" + str(indent) + r",}"),
    }
    _BODY_REGEX_CACHE[indent] = result
    return result


def _dotted_name(node: ast.AST) -> str | None:
    """Best-effort textual dotted name of a Name/Attribute AST node.

    Returns e.g. ``"models.CASCADE"`` for ``ast.Attribute(value=Name("models"),
    attr="CASCADE")``. Returns ``None`` for anything else (Call, Constant,
    Subscript, ...).
    """
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted_name(node.value)
        if base is None:
            return None
        return f"{base}.{node.attr}"
    return None


def _parse_call_args(args_block: str) -> tuple[list[ast.expr] | None, dict[str, ast.expr] | None]:
    """Parse a Django field's raw arg text via ``ast.parse``.

    ``args_block`` may include the field call's closing ``)``, as returned by
    :func:`_read_balanced_args`, or have it removed by the caller. Wraps the
    arguments as ``_(<content>)`` and parses them as an expression.

    Returns ``(posargs, kwargs)`` on success or ``(None, None)`` on
    :class:`SyntaxError`, so callers can fall back to the legacy regex path.
    """
    s = args_block.strip()
    try:
        tree = ast.parse(f"_({s})", mode="eval")
    except SyntaxError:
        # A final parenthesis can belong to a nested argument such as _('Name').
        # Drop it only if the original argument list could not be parsed.
        if not s.endswith(")"):
            return None, None
        try:
            tree = ast.parse(f"_({s[:-1]})", mode="eval")
        except SyntaxError:
            return None, None
    call = tree.body
    if not isinstance(call, ast.Call):
        return None, None
    posargs = [a for a in call.args if not isinstance(a, ast.Starred)]
    kwargs = {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}
    return posargs, kwargs


def _node_to_str(node: ast.AST) -> str | None:
    """String-constant or dotted-name value of ``node``, else ``None``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return _dotted_name(node)


def _extract_related(args_block: str) -> str | None:
    """Model reference from a FK/O2O/M2M field call.

    Recognises both positional (``ForeignKey('User', ...)``) and keyword
    (``ForeignKey(on_delete=..., to='User')``) forms — kwarg order does not
    matter. ``settings.AUTH_USER_MODEL``-style dotted refs are preserved
    as-is; downstream :func:`resolve_related_tail` normalises them.
    """
    posargs, kwargs = _parse_call_args(args_block)
    if posargs is None or kwargs is None:
        return _extract_related_regex(args_block)
    val = kwargs.get("to")
    if val is None and posargs:
        val = posargs[0]
    if val is None:
        return None
    raw = _node_to_str(val)
    if not raw:
        return None
    if raw == "self":
        return "self"
    return raw


def _extract_on_delete(args_block: str, positional: bool = True) -> str | None:
    """``on_delete`` policy tail (``CASCADE`` / ``SET_NULL`` / ...).

    Handles bare identifiers, ``models.`` prefixed forms, and the callable
    ``SET(default)`` form — all return the last dotted segment.

    With ``positional`` (ForeignKey, OneToOneField and their subclasses) the
    second positional argument counts as well: the signature is
    ``(to, on_delete, ...)``, and Django's own contrib apps write
    ``ForeignKey(ContentType, models.CASCADE)``. ManyToManyField has no
    ``on_delete``; its second positional is ``related_name``.
    """
    posargs, kwargs = _parse_call_args(args_block)
    if posargs is None or kwargs is None:
        return _extract_on_delete_regex(args_block, positional)
    od = kwargs.get("on_delete")
    if od is None and positional and len(posargs) >= 2:
        od = posargs[1]
    if od is None:
        return None
    if isinstance(od, ast.Call):
        callee = _dotted_name(od.func)
        if callee:
            return callee.rsplit(".", 1)[-1]
        return None
    name = _dotted_name(od)
    if name:
        return name.rsplit(".", 1)[-1]
    return None


def _has_on_delete_arg(args_block: str, positional: bool = True) -> bool:
    """True when the call passes ``on_delete``, by keyword or in slot 1.

    Presence is separate from readability: ``on_delete=policies["x"]`` is
    present even though :func:`_extract_on_delete` cannot name it.
    """
    posargs, kwargs = _parse_call_args(args_block)
    if posargs is None or kwargs is None:
        if re.search(r"\bon_delete\s*=", args_block):
            return True
        return positional and _count_positional_args(args_block) >= 2
    return "on_delete" in kwargs or (positional and len(posargs) >= 2)


def _count_positional_args(args_block: str) -> int:
    """Top-level positional arguments in raw call text (regex-path helper).

    Comments are dropped; quoted text is kept so its commas and ``#`` do not
    split or truncate an argument.
    """
    depth, quote = 0, ""
    parts: list[str] = [""]
    k = 0
    while k < len(args_block):
        ch = args_block[k]
        step = 1
        if quote:
            if ch == "\\":
                step = 2
            elif args_block.startswith(quote, k):
                step = len(quote)
                quote = ""
        elif ch in "'\"":
            quote = ch * 3 if args_block.startswith(ch * 3, k) else ch
            step = len(quote)
        elif ch == "#":
            eol = args_block.find("\n", k)
            k = len(args_block) if eol == -1 else eol
            continue
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append("")
            k += 1
            continue
        parts[-1] += args_block[k : k + step]
        k += step
    return sum(
        1
        for part in parts
        if part.strip() and not re.match(r"\s*(?:\*|\w+\s*=(?!=))", part)
    )


def _extract_related_name(args_block: str) -> str | None:
    posargs, kwargs = _parse_call_args(args_block)
    if posargs is None or kwargs is None:
        return _extract_related_name_regex(args_block)
    val = kwargs.get("related_name")
    if isinstance(val, ast.Constant) and isinstance(val.value, str):
        return val.value
    return None


def _extract_through_model(args_block: str) -> str | None:
    posargs, kwargs = _parse_call_args(args_block)
    if posargs is None or kwargs is None:
        return _extract_through_model_regex(args_block)
    val = kwargs.get("through")
    if val is None:
        return None
    return _node_to_str(val)


# ---------------------------------------------------------------------------
# Regex fallbacks — used when ast.parse rejects the args block (rare: comments
# mid-expression, unbalanced quotes in string literals, etc.). Kept behaviour-
# compatible with pre-AST versions.
# ---------------------------------------------------------------------------


def _extract_related_regex(args_block: str) -> str | None:
    stripped = args_block.strip()
    m = re.match(
        r"^(?:to\s*=\s*)?(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_.]*))",
        stripped,
    )
    if not m:
        return None
    raw = m.group(1) or m.group(2) or m.group(3)
    if not raw:
        return None
    if raw == "self":
        return "self"
    return raw.strip("'\"")


def _extract_on_delete_regex(args_block: str, positional: bool = True) -> str | None:
    m = re.search(r"on_delete\s*=\s*(?:models\.)?([A-Z][A-Z_]+)", args_block)
    if m:
        return m.group(1)
    if re.search(r"on_delete\s*=\s*(?:models\.)?SET\s*\(", args_block):
        return "SET"
    if not positional:
        return None
    # ForeignKey(to, on_delete, ...): same shape as the TS parser accepts.
    m = _POSITIONAL_ON_DELETE_RE.match(args_block)
    if m:
        return m.group(1)
    if _POSITIONAL_SET_RE.match(args_block):
        return "SET"
    return None


_POSITIONAL_ON_DELETE_RE = re.compile(
    r"\s*[^,=()\[\]]+,\s*(?:[\w.]+\.)?([A-Z][A-Z_]*)\s*(?:[,)]|$)"
)
_POSITIONAL_SET_RE = re.compile(r"\s*[^,=()\[\]]+,\s*(?:[\w.]+\.)?SET\s*\(")


def _extract_related_name_regex(args_block: str) -> str | None:
    m = re.search(r"related_name\s*=\s*(?:'([^']+)'|\"([^\"]+)\")", args_block)
    if not m:
        return None
    return m.group(1) or m.group(2)


def _extract_through_model_regex(args_block: str) -> str | None:
    m = re.search(
        r"\bthrough\s*=\s*(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_.]*))",
        args_block,
    )
    if not m:
        return None
    return m.group(1) or m.group(2) or m.group(3)


def _read_balanced_args(lines: Sequence[str], start: int):
    open_idx = lines[start].find("(")
    if open_idx == -1:
        return "", start

    depth = 1
    quote = ""
    parts: list[str] = []
    for i in range(start, len(lines)):
        src = lines[i][open_idx + 1 :] if i == start else lines[i]
        k = 0
        while k < len(src):
            ch = src[k]
            if quote:
                if ch == "\\":
                    k += 2
                    continue
                if src.startswith(quote, k):
                    k += len(quote)
                    quote = ""
                    continue
            elif ch == "#":
                break
            elif ch in "'\"":
                triple = ch * 3
                quote = triple if src.startswith(triple, k) else ch
                k += len(quote)
                continue
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    parts.append(src[: k + 1])
                    return "".join(parts), i
            k += 1
        # A single-quoted string can continue only via an escaped newline.
        if len(quote) == 1 and k <= len(src):
            quote = ""
        parts.extend((src, "\n"))
    return "".join(parts), len(lines) - 1


def _encloses_only_blocks(lines: Sequence[str], idx: int, indent: int) -> bool:
    """Is the indented statement at ``lines[idx]`` still at module level?

    Django's swappable-model convention wraps concrete models in a plain
    ``if``::

        if not is_model_registered("catalogue", "ProductClass"):

            class ProductClass(AbstractProductClass):
                pass

    That class is a module-level model in every sense that matters, but it is
    indented, and matching ``^class`` alone missed it — 21 of django-oscar's
    22 app ``models.py`` files parsed to nothing, losing catalogue, order,
    partner, payment, voucher and the rest of the framework.

    Walking outwards, every enclosing header must be a block statement
    (``if`` / ``try`` / ``with`` / ``for`` …). A ``def`` or ``class`` means
    the class is a local or a nested helper — ``class Meta`` is the common
    one — and must stay excluded.
    """
    want = indent
    for k in range(idx - 1, -1, -1):
        line = lines[k]
        # ``):`` closes a header that starts further up.
        if not line.strip() or line.lstrip()[0] in "#)]}":
            continue
        cur = len(line) - len(line.lstrip())
        if cur >= want:
            continue
        if line.lstrip().startswith(("def ", "async def ", "class ")):
            return False
        want = cur
        if want == 0:
            return True
    return True


def _looks_like_model(
    base_classes: list[str],
    is_workspace_defined: Callable[[str], bool] | None = None,
    is_model_root: Callable[[str], bool] | None = None,
) -> bool:
    """Does a base list identify a Django model from its names alone?

    A ``*Mixin`` suffix is a guess for third-party bases the scanner cannot
    see. When ``is_workspace_defined`` resolves the base to a class defined in
    the analysed workspace, that guess is skipped and the base's own chain
    decides. A plain ``class BaseURLMixin:`` helper must not turn its
    subclasses into models (issue #249), while a real
    ``class TimeStampMixin(models.Model)`` is still seeded through its
    ``models.Model`` base.
    """
    # An excluded name only beats the Mixin / Abstract* guesses; it must not
    # beat a real model base such as ``models.Model``.
    excluded = any(NON_MODEL_TAIL.match(b.split(".")[-1]) for b in base_classes)
    for b in base_classes:
        tail = b.split(".")[-1]
        if NON_MODEL_TAIL.match(tail):
            return False
        if re.search(r"models\.Model$", b):
            return True
        if re.match(
            r"^(Model|AbstractModel|AbstractBaseModel|TimeStampedModel"
            r"|PolymorphicModel|MPTTModel)$",
            tail,
        ):
            return True
        if is_model_root is not None and is_model_root(b):
            return True
        if re.match(r"^Abstract[A-Z]", tail):
            # The same rule as the ``Mixin`` branch below: a base defined in
            # the analysed workspace is resolved through its own chain, so a
            # plain ``class AbstractURLMixin:`` helper must not turn its
            # subclasses into models (#249 follow-up).
            if is_workspace_defined is not None and is_workspace_defined(b):
                continue
            if not excluded:
                return True
        if re.search(r"Mixin$", tail):
            if is_workspace_defined is not None and is_workspace_defined(b):
                continue
            if not excluded:
                return True
    return False


def parse_models_file(file_path: str, content: str) -> list[ParsedModel]:
    """Parse a single models.py-style file. Returns 0..N Django model classes.

    Two-pass: (1) collect every class def with base classes + Meta,
    (2) resolve transitive inheritance via fixed-point so ``Profile(TimeStamped)``
    where ``TimeStamped(models.Model)`` sits in the same file is correctly
    identified as a model. Classes with ``Meta.abstract = True`` are dropped.

    Resolution here is scoped to this single file's definitions. Use
    ``scan_workspace`` when bases may live in another parsed module (a
    shared abstract base imported from elsewhere in the project) — it
    collects definitions across every file first and resolves the union
    once, so a base defined outside this file is still found.
    """
    p = Path(file_path)
    keep: set[str] = set()
    while True:
        non_models: set[str] = set()
        dropped: dict[str, list[str]] = {}
        defs = _collect_defs(file_path, content, non_models, keep=keep, dropped=dropped)
        resolver = _WorkspaceResolver(p.parent, ())
        entry = _ModuleEntry(
            {d.name: d for d in defs},
            _parse_imports(_without_strings(content)),
            frozenset(non_models),
        )
        resolver.loaded[p] = entry
        resolver.loaded[resolver._resolved(p)] = entry
        children = _model_children(p, dropped, resolver)
        if not children:
            break
        keep |= children
    _resolve_custom_fields(defs, resolver)
    return _resolve_and_filter(
        defs, resolver=resolver, known_non_models={file_path: non_models}
    )


# Column-0 statements that can't be part of a column-0 class body: the block
# headers ``_encloses_only_blocks`` walks through, plus ``def``, ``async def``
# and decorators.
_COLUMN0_STATEMENT_RE = re.compile(
    r"^(?:(?:if|elif|while|for|try|with|async\s+(?:def|for|with)|def)\b"
    r"|(?:else|except|finally)\b|@)"
)


def _lines_inside_strings(lines: Sequence[str]) -> frozenset[int]:
    """Return the indexes of lines that start inside a multi-line string.

    A light scanner, not ``tokenize``: model files that don't fully parse
    still need a best-effort answer. It follows ``#`` comments, single and
    triple quotes and backslash escapes, so a column-0 line of docstring
    text such as ``if needed, ...`` isn't mistaken for a statement.
    """
    inside: set[int] = set()
    quote = ""  # the open string's delimiter: ', ", ''' or """
    for idx, line in enumerate(lines):
        if quote:
            inside.add(idx)
        k = 0
        n = len(line)
        while k < n:
            ch = line[k]
            if quote:
                if ch == "\\":
                    k += 2
                    continue
                if line.startswith(quote, k):
                    k += len(quote)
                    quote = ""
                    continue
                k += 1
                continue
            if ch == "#":
                break
            if ch in "'\"":
                triple = ch * 3
                quote = triple if line.startswith(triple, k) else ch
                k += len(quote)
                continue
            k += 1
        # A single-quoted string only continues past a trailing backslash.
        if len(quote) == 1 and not line.endswith("\\"):
            quote = ""
    return frozenset(inside)


def _field_import_aliases(
    lines: Sequence[str], in_string: frozenset[int]
) -> dict[str, tuple[str, int]]:
    """Map a field-class alias to its (imported type, import line index)."""
    aliases: dict[str, tuple[str, int]] = {}
    for i, line in enumerate(lines):
        match = _FIELD_IMPORT_RE.match(line)
        if not match or i in in_string:
            continue
        names = line[match.end():].partition("#")[0].strip()
        if names.startswith("("):
            j = i
            while ")" not in names and j + 1 < len(lines):
                j += 1
                names += " " + lines[j].partition("#")[0]
            names = names[1:].partition(")")[0]
        for name in names.split(","):
            alias = _IMPORT_ALIAS_RE.fullmatch(name.strip())
            if alias and alias[1] in _BARE_FIELD_NAMES:
                aliases[alias[2]] = (alias[1], i)
    return aliases


def _unwrap_field_call(
    lines: Sequence[str], idx: int, wrapper: re.Pattern[str], indent: int
) -> tuple[list[str], int] | None:
    """``name = func(models.CharField(...), ...)`` as ``name = models.CharField(...)``.

    Returns the rewritten lines and the index of the last source line. Only
    the first argument is read, and the caller still has to recognise it as a
    field: what ``func`` does with it is not known here.
    """
    match = wrapper.match(lines[idx])
    if match is None:
        return None
    block, end = _read_balanced_args(lines, idx)
    inner = _LEADING_COMMENTS_RE.sub("", block)
    if not _WRAPPED_ARG_RE.match(inner):
        return None
    return f"{' ' * indent}{match[1]} = {inner}".split("\n"), end


def _build_field(name: str, ftype: str, inner: str, line: int, file_path: str) -> ParsedField:
    """The field ``name = ftype(inner)`` declares, with its relation data."""
    relation_kind = (
        "ManyToManyField"
        if ftype == "TaggableManager"
        else TREE_FIELD_ALIASES.get(ftype)
        or (ftype if ftype in RELATION_TYPES else None)
    )
    parsed = ParsedField(
        name=name,
        type=ftype,
        args=inner.strip(),
        is_relation=relation_kind is not None,
        line_number=line,
        declaration_file=file_path,
    )
    if relation_kind is None:
        return parsed
    parsed.relation_kind = relation_kind  # type: ignore[assignment]
    parsed.related_model = (
        "taggit.Tag" if ftype == "TaggableManager" else _extract_related(inner)
    )
    positional_od = relation_kind != "ManyToManyField"
    parsed.on_delete = _extract_on_delete(inner, positional=positional_od) or (
        "CASCADE"
        if ftype == "ParentalKey" and not _has_on_delete_arg(inner, positional_od)
        else None
    )
    parsed.related_name = _extract_related_name(inner)
    if relation_kind == "ManyToManyField":
        explicit_through = _extract_through_model(inner)
        parsed.through_model = (
            explicit_through
            if explicit_through is not None
            else "taggit.TaggedItem"
            if ftype == "TaggableManager"
            else None
        )
    return parsed


def _pop_cond_chain(cond_stack: list[_CondChain], root_scope: _FieldScope) -> None:
    chain = cond_stack.pop()
    target_scope = cond_stack[-1].current_scope() if cond_stack else root_scope
    for pf in _finalize_cond_chain(chain):
        _record_field(target_scope, pf, is_conditional=True)


def _collect_defs(
    file_path: str,
    content: str,
    non_model_names: set[str] | None = None,
    field_aliases: dict[str, tuple[str, int]] | None = None,
    scope: str = "",
    keep: Collection[str] = (),
    dropped: dict[str, list[str]] | None = None,
) -> list[ParsedModel]:
    """Pass 1 only: collect every class def (name, bases, fields, Meta).

    *scope* (``"Outer."``) is the dotted path of the class body *content* was
    cut from, so the abstract models nested in its classes come back named,
    and their bases resolved, from the module down.

    No transitive resolution or abstract filtering — callers combine the
    result with definitions from other files before calling
    ``_resolve_and_filter``.

    Classes dropped because every base is a known non-model tail
    (``models.QuerySet``, ``models.Manager``, ...) are recorded in
    ``non_model_names`` when the caller passes a set. Their subclasses stay
    in the result, so the resolver needs those names to see that the chain
    ends in a non-model instead of falling back to the ``*Mixin`` guess
    (issue #249).

    The names alone can be wrong: ``Response`` may be a model of the
    workspace. ``dropped`` collects the bases of each dropped module-level
    class, for :func:`_model_children` to check. Parsing the file again with
    those names in ``keep`` leaves the classes in.
    """
    # Strip leading BOM (U+FEFF) — Windows editors (Notepad, VS Code with
    # certain settings) save UTF-8 files with a byte-order mark. Without this
    # the first line becomes "﻿class Foo..." and CLASS_RE fails to match.
    if content.startswith("﻿"):
        content = content[1:]
    # Expand tab characters to 4 spaces so the ``\s{indent}`` prefix used in
    # FIELD_RE / BARE_FIELD_RE / META_ITEM_RE matches tab-indented code too.
    # A single ``\t`` character otherwise contributes 1 to ``\s`` even though
    # it's visually 4 columns — tab-indented models used to have zero fields
    # detected. Line numbers are preserved (per-line expansion only).
    lines = [line.expandtabs(4) for line in content.splitlines()]
    all_defs: list[ParsedModel] = []
    in_string = _lines_inside_strings(lines)
    if field_aliases is None:
        field_aliases = _field_import_aliases(lines, in_string)
    app_name = _app_dir_for(file_path)[1] or "app"

    i = 0
    while i < len(lines):
        if i in in_string:
            i += 1
            continue
        line = lines[i]
        # A class indented inside a module-level ``if`` is still a model (see
        # _encloses_only_blocks). Match the dedented view so the ``^class``
        # anchor keeps meaning "start of the statement", not "column 0".
        class_indent = len(line) - len(line.lstrip())
        probe = line if class_indent == 0 else line.lstrip()
        class_match = CLASS_RE.match(probe)
        if class_match and class_indent and not _encloses_only_blocks(
            lines, i, class_indent
        ):
            i += 1
            continue
        class_header_end = i
        if not class_match and class_indent == 0 and CLASS_START_RE.match(line):
            joined_match, joined_end = _read_multiline_class(lines, i)
            if joined_match is not None:
                class_match = joined_match
                class_header_end = joined_end
            else:
                i = joined_end + 1
                continue
        if not class_match:
            i += 1
            continue

        model_name = class_match.group(1)
        base_classes = [
            s.strip()
            for s in (class_match.group(2) or "").split(",")
            if s.strip()
        ]
        # Drop classes whose ALL bases are known non-model tails
        # (ModelAdmin, Serializer, Manager, etc.) — they can't participate
        # in a model inheritance chain.
        if base_classes and all(
            NON_MODEL_TAIL.match(b.split(".")[-1]) for b in base_classes
        ) and (scope or model_name not in keep):
            if dropped is not None and not scope:
                dropped[model_name] = base_classes
            if non_model_names is not None:
                non_model_names.add(f"{scope}{model_name}")
            i += 1
            continue

        model = ParsedModel(
            name=model_name,
            app_name=app_name,
            file_path=file_path,
            line_number=i,
            base_classes=base_classes,
        )

        indent = _detect_class_indent(lines, class_header_end)
        rx = _build_body_regexes(indent)
        cond_stack: list[_CondChain] = []
        skip_indent: int | None = None
        root_scope = _FieldScope(items=model.fields)

        j = class_header_end + 1
        while j < len(lines):
            if j in in_string:
                j += 1
                continue
            inner = lines[j]
            # An indented class ends where the source dedents back out of it.
            # Column-0 classes keep the original terminator exactly, so files
            # without conditional models parse byte-for-byte as before.
            if (
                class_indent
                and inner.strip()
                # A comment or the end of a multi-line value is not a dedent.
                and inner.lstrip()[0] not in "#)]}"
                and len(inner) - len(inner.lstrip()) <= class_indent
            ):
                break
            if re.match(r"^class\s+", inner) and not re.match(r"^\s+class", inner):
                break
            # A column-0 block opener (the swappable-model ``if``), function
            # or decorator also ends a column-0 class. Without it the body of
            # a plain class (``class OutOfStock(Exception)``) ran over every
            # following ``if not is_model_registered(...)`` block and hid the
            # models inside them (#226). Column-0 comments and blank lines
            # still stay inside the body. Lines inside strings were skipped above.
            if not class_indent and _COLUMN0_STATEMENT_RE.match(inner):
                break
            stripped = inner.strip()
            if not stripped or stripped.startswith("#"):
                j += 1
                continue

            line_indent = _line_indent_width(inner)
            if (cond_stack or skip_indent is not None) and stripped[0] in (")", "]", "}"):
                j += 1
                continue

            if skip_indent is not None:
                if line_indent > skip_indent:
                    j += 1
                    continue
                skip_indent = None

            cond_header = _cond_block_header_end(lines, j)

            while cond_stack:
                top = cond_stack[-1]
                if top.body_indent is None:
                    if line_indent > top.hdr_indent:
                        top.body_indent = line_indent
                        break
                    if (
                        cond_header is not None
                        and line_indent == top.hdr_indent
                        and top.can_continue(cond_header[0])
                    ):
                        break
                    _pop_cond_chain(cond_stack, root_scope)
                elif line_indent < top.body_indent:
                    if (
                        cond_header is not None
                        and line_indent == top.hdr_indent
                        and top.can_continue(cond_header[0])
                    ):
                        break
                    _pop_cond_chain(cond_stack, root_scope)
                else:
                    break

            if cond_stack and cond_header is not None:
                top = cond_stack[-1]
                if line_indent == top.hdr_indent and top.can_continue(cond_header[0]):
                    top.advance(cond_header[0])
                    j = cond_header[1] + 1
                    continue

            active_indent = (
                cond_stack[-1].body_indent
                if cond_stack and cond_stack[-1].body_indent is not None
                else indent
            )
            active_rx = rx if active_indent == indent else _build_body_regexes(active_indent)

            is_mptt_meta = line_indent == indent and bool(re.match(r"class\s+MPTTMeta\b", stripped))
            if line_indent == active_indent and re.match(
                r"(?:class\s+Meta\b|Meta\s*(?::[^=]+)?=(?!=))", stripped
            ):
                # Headers and direct/annotated bindings supply Meta even when
                # their value cannot be resolved without executing source.
                model.meta_bases = ["<unresolved>"]
            if not cond_stack and (rx["META_START_RE"].match(inner) or is_mptt_meta):
                if not is_mptt_meta:
                    try:
                        header = ast.parse(stripped.split(":", 1)[0] + ": pass").body[0]
                        if isinstance(header, ast.ClassDef) and not header.keywords:
                            model.meta_bases = [ast.unparse(base) for base in header.bases]
                    except SyntaxError:
                        # The header runs onto the next line or does not parse:
                        # the bases stay unresolved, as set above.
                        pass
                meta_items = _inline_meta_items(stripped)
                # Deeper than ``class Meta``, even if the next line is not:
                # an inline or empty Meta has no body of its own.
                meta_rx = _build_body_regexes(max(_detect_class_indent(lines, j), indent + 1))
                k = j + 1
                while k < len(lines):
                    if k in in_string:
                        k += 1
                        continue
                    ml = lines[k]
                    if ml and not meta_rx["META_BODY_RE"].match(ml) and ml.strip():
                        break
                    m2 = meta_rx["META_ITEM_RE"].match(ml)
                    if m2:
                        value, k = _read_meta_value(lines, k, m2.group(2))
                        meta_items.append((m2.group(1), value))
                    k += 1
                for key, value in meta_items:
                    if not is_mptt_meta:
                        model.meta[key] = value
                    elif key in _MPTT_FIELD_DEFAULTS:
                        try:
                            field_name = ast.literal_eval(value)
                        except (ValueError, SyntaxError):
                            field_name = None
                        model.mptt_field_names[key] = (
                            field_name if isinstance(field_name, str) and field_name else None
                        )
                j = k
                continue

            if line_indent == active_indent:
                if cond_header is not None and cond_header[0] in ("if", "try"):
                    cond_stack.append(
                        _CondChain(
                            hdr_indent=line_indent,
                            kind=cond_header[0],
                            branches=[_FieldScope()],
                        )
                    )
                    j = cond_header[1] + 1
                    continue
                if _METHOD_OR_CLASS_RE.match(inner):
                    method = _DEF_NAME_RE.match(inner)
                    if method and not cond_stack:
                        # Django copies a field from an abstract parent only
                        # when the subclass doesn't define that name itself,
                        # so a method or property hides it like ``name = None``.
                        model.removed_fields.append(method[1])
                    skip_indent = line_indent
                    hdr_end = _find_block_header_end(lines, j)
                    j = hdr_end + 1 if hdr_end is not None else j + 1
                    continue

            if not cond_stack:
                removed = rx["REMOVED_RE"].match(inner)
                if removed:
                    # ``name = None`` drops a field inherited from an abstract
                    # base. But a ``cast(...)`` whose callee is a field class
                    # imported under that name (``from django.db.models import
                    # CharField as cast``) is an aliased field declaration, not
                    # a removal — let the alias branch parse it.
                    cast_callee = _find_cast_callee(inner)
                    # Only a field alias bound before this assignment can make
                    # the call a declaration; an import after the class is not
                    # in scope yet.
                    cast_alias = (
                        field_aliases.get(cast_callee) if cast_callee else None
                    )
                    if cast_alias is None or cast_alias[1] > j:
                        names = re.split(r"\s*=\s*", removed[1])
                        model.removed_fields.extend(names)
                        model.custom_fields = [
                            call for call in model.custom_fields if call.name not in names
                        ]
                        j += 1
                        continue
                    # ``cast`` is a field class imported as an alias and bound
                    # before this assignment, so the line declares a field,
                    # not a removal. The single-target alias branch below
                    # cannot parse a chained assignment
                    # (``a = b = cast(...)``), so record each chained target
                    # as a declared field of the aliased type.
                    chained_targets = re.split(r"\s*=\s*", removed[1])
                    if len(chained_targets) > 1:
                        args_block, end_idx = _read_balanced_args(lines, j)
                        args_inner = args_block.removesuffix(")")
                        ftype = cast_alias[0]
                        if ftype in _NOT_A_FIELD:
                            j = end_idx + 1
                            continue
                        base_field = _build_field(
                            chained_targets[0], ftype, args_inner, j, file_path
                        )
                        target_scope = (
                            cond_stack[-1].current_scope() if cond_stack else root_scope
                        )
                        _record_field(target_scope, base_field, is_conditional=False)
                        for target in chained_targets[1:]:
                            _record_field(
                                target_scope,
                                replace(base_field, name=target),
                                is_conditional=False,
                            )
                        j = end_idx + 1
                        continue

            alias_match = (
                active_rx["ALIASED_FIELD_RE"].match(inner) if field_aliases else None
            )
            alias_info = field_aliases.get(alias_match[2]) if alias_match else None
            aliased_type = alias_info[0] if alias_info else None
            source, at = lines, j
            unwrapped = (
                None
                if aliased_type
                else _unwrap_field_call(lines, j, active_rx["WRAPPED_FIELD_RE"], active_indent)
            )
            if unwrapped:
                source, at, inner = unwrapped[0], 0, unwrapped[0][0]
            fm = (
                alias_match
                if aliased_type
                else active_rx["FIELD_RE"].match(inner)
                or active_rx["BARE_FIELD_RE"].match(inner)
            )
            if fm:
                fname, ftype = fm[1], aliased_type or fm[2]
                args_block, end_idx = _read_balanced_args(source, at)
                if unwrapped:
                    end_idx = unwrapped[1]
                if ftype in _NOT_A_FIELD:
                    j = end_idx + 1
                    continue
                parsed_field = _build_field(
                    fname, ftype, args_block.removesuffix(")"), j, file_path
                )
                target_scope = (
                    cond_stack[-1].current_scope() if cond_stack else root_scope
                )
                _record_field(target_scope, parsed_field, is_conditional=False)
                j = end_idx + 1
                continue

            custom = None if cond_stack else rx["CUSTOM_FIELD_RE"].match(inner)
            if custom:
                args_block, _ = _read_balanced_args(source, at)
                model.custom_fields.append(
                    ParsedField(
                        name=custom[1],
                        type=custom[2],
                        args=args_block.removesuffix(")").strip(),
                        is_relation=False,
                        line_number=j,
                        declaration_file=file_path,
                    )
                )

            j += 1

        while cond_stack:
            _pop_cond_chain(cond_stack, root_scope)

        all_defs.append(model)
        all_defs.extend(
            _nested_abstract_defs(
                file_path,
                lines,
                in_string,
                field_aliases,
                class_header_end + 1,
                j,
                indent,
                f"{scope}{model_name}",
                non_model_names,
            )
        )
        i = j

    return all_defs


_NESTED_CLASS_RE = re.compile(r"^\s*class\s+(?!Meta\b)([A-Za-z_]\w*)")


def _nested_abstract_defs(
    file_path: str,
    lines: Sequence[str],
    in_string: frozenset[int],
    field_aliases: dict[str, tuple[str, int]],
    start: int,
    end: int,
    indent: int,
    outer: str,
    non_model_names: set[str] | None = None,
) -> list[ParsedModel]:
    """Abstract models declared in a class body, named ``Outer.Inner`` (#309).

    ``class NonUnique(models.Model)`` inside ``NamedMixin`` is a normal abstract
    model: Django copies its fields onto any class that names
    ``NamedMixin.NonUnique`` as a base. The body loop skips nested classes, so
    each one is parsed on its own, dedented, and kept only when abstract; a
    nested ``TextChoices`` or concrete class adds nothing, and its dotted name
    goes into *non_model_names* so a base naming it is not looked up by its
    last part.
    """
    out: list[ParsedModel] = []
    direct: list[ParsedModel] = []
    # Every nested class binds its name in the body, abstract model or not.
    bound: list[tuple[int, str]] = []
    k = start
    while k < end:
        header = None if k in in_string else _NESTED_CLASS_RE.match(lines[k])
        if not header or _line_indent_width(lines[k]) != indent:
            k += 1
            continue
        bound.append((k, header.group(1)))
        header_end = _find_block_header_end(lines, k)
        stop = (header_end if header_end is not None else k) + 1
        while stop < end and (
            stop in in_string
            or not lines[stop].strip()
            or lines[stop].lstrip().startswith("#")
            or _line_indent_width(lines[stop]) > indent
        ):
            stop += 1
        block = "\n".join(
            line[indent:] if not line[:indent].strip() else line.lstrip()
            for line in lines[k:stop]
        )
        # The block is parsed alone, so it gets the file's field-import aliases.
        # Rebasing the alias line indices to block coordinates keeps the guard's
        # "bound before the assignment" comparison in one coordinate system: an
        # import before the class is not mistaken for a later one.
        block_aliases = {
            alias: (typ, line - k) for alias, (typ, line) in field_aliases.items()
        }
        for nested in _collect_defs(
            file_path,
            block,
            non_model_names,
            field_aliases=block_aliases,
            scope=f"{outer}.",
        ):
            if not _is_abstract(nested):
                continue
            # A class nested deeper comes back named and resolved in its own body.
            if "." not in nested.name:
                nested.name = f"{outer}.{nested.name}"
                direct.append(nested)
            nested.line_number += k
            for f in (*nested.fields, *nested.custom_fields):
                f.line_number += k
            out.append(nested)
        k = stop
    # A base naming a sibling defined above it (``class NonUnique(Common)``) is
    # that sibling: the class body is the scope its bases are read in, and only
    # names bound before the class statement are in it. A class body never sees
    # the enclosing one, so this applies to the direct children only.
    for d in direct:
        above = {name for line, name in bound if line < d.line_number}
        d.base_classes = [
            f"{outer}.{b}" if b.split(".")[0] in above else b for b in d.base_classes
        ]
    if non_model_names is not None:
        kept = {d.name for d in out}
        non_model_names.update(
            f"{outer}.{name}" for _, name in bound if f"{outer}.{name}" not in kept
        )
    return out


# ``class Meta: abstract = True`` keeps its options on the header line.
_INLINE_CLASS_BODY_RE = re.compile(r"^class\s+\w+\s*(?:\([^)]*\))?\s*:(.*)$")


def _inline_meta_items(header: str) -> list[tuple[str, str]]:
    """Options written on the ``class Meta:`` line itself, as ``(name, source)``.

    ``class Meta: abstract = True`` is valid Python, but only the lines below
    the header were read, so such a base came out as a concrete model without
    its fields reaching the subclasses. The text after the colon is a simple
    statement list; text that does not parse on its own (a value continued on
    the next line) is left alone, as before.
    """
    match = _INLINE_CLASS_BODY_RE.match(header)
    body = match.group(1).strip() if match else ""
    if not body:
        return []
    try:
        tree = ast.parse(body)
    except SyntaxError:
        return []
    items: list[tuple[str, str]] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target, value = stmt.target, stmt.value
        else:
            continue
        source = ast.get_source_segment(body, value)
        if isinstance(target, ast.Name) and source is not None:
            items.append((target.id, source))
    return items


def _read_meta_value(
    lines: list[str], start: int, first_line: str
) -> tuple[str, int]:
    """Join a ``Meta`` entry that spans lines. Returns ``(value, last_index)``.

    ``Meta.indexes`` and ``Meta.constraints`` are almost always written one
    entry per line. The per-line regex captured only ``[`` for those, so every
    consumer saw an empty list and, in the case of ``suggest-index``, proposed
    indexes the model already had (#60). Continuation lines are pulled in
    until the brackets opened on the first line close again.

    A value that balances on its own first line is returned untouched, so
    every single-line ``Meta`` entry parses exactly as before.
    """
    def _depth(text: str) -> int:
        return (
            text.count("(") - text.count(")")
            + text.count("[") - text.count("]")
            + text.count("{") - text.count("}")
        )

    parts = [first_line.strip()]
    depth = _depth(parts[0])
    k = start
    # Bounded so an unclosed bracket cannot walk the rest of the file.
    while depth > 0 and k + 1 < len(lines) and k - start < 200:
        k += 1
        nxt = lines[k]
        if not nxt.strip():
            continue
        parts.append(nxt.strip())
        depth += _depth(nxt)
    return " ".join(parts).strip(), k


def _is_abstract(model: ParsedModel) -> bool:
    return model.meta.get("abstract", "").strip() in ("True", "1", "true")


def _configured_app_labels(models: Sequence[ParsedModel]) -> dict[Path, str | None]:
    """Read literal AppConfig labels once for the app directories in *models*."""
    from .migrations_parser import _configured_app_label

    labels: dict[Path, str | None] = {}
    for model in models:
        app_dir, _ = _app_dir_for(model.file_path)
        path = Path(app_dir).resolve()
        if path not in labels:
            labels[path] = _configured_app_label(path)
    return labels


def _effective_app_label(
    model: ParsedModel, configured_labels: dict[Path, str | None]
) -> str:
    raw = model.meta.get("app_label", "").strip()
    try:
        label = ast.literal_eval(raw)
    except (ValueError, SyntaxError):
        label = None
    if isinstance(label, str) and label:
        return label
    app_dir, _ = _app_dir_for(model.file_path)
    return configured_labels.get(Path(app_dir).resolve()) or model.app_name


def _pick_base(
    candidates: list[ParsedModel], model: ParsedModel
) -> ParsedModel | None:
    """Choose which same-named class ``model``'s base refers to.

    A base in the subclass's own directory wins (``order/models.py`` →
    ``order/abstract_models.py``). Failing that, a base in the same package
    (``order/models/line.py`` → ``order/abstract_models.py``), then one in the
    same app (``app/b/models.py`` → ``app/abstract_models.py`` when ``app`` is
    the enclosing app). Otherwise the first definition, as before.

    The package comes before the app: two sub-packages of one app
    (``app/a/``, ``app/b/``) can each define a ``Base``.
    """
    if not candidates:
        return None
    here = Path(model.file_path).parent
    for c in candidates:
        if Path(c.file_path).parent == here:
            return c
    package_dir = _package_dir(model.file_path)
    for c in candidates:
        if _package_dir(c.file_path) == package_dir:
            return c
    app_dir = _app_dir_for(model.file_path)[0]
    for c in candidates:
        if _app_dir_for(c.file_path)[0] == app_dir:
            return c
    return candidates[0]


def _resolved_base_name(
    model: ParsedModel,
    base: str,
    resolver: _WorkspaceResolver | None,
) -> str:
    """Class name that ``base`` refers to, following imports when possible.

    Falls back to the base's tail name for third-party bases and for the
    single-file ``parse_models_file`` path, where there is no import graph.
    """
    if resolver is not None:
        if resolver.is_model_root(Path(model.file_path), base):
            return "Model"
        found = resolver.resolve(Path(model.file_path), base)
        if found is not None:
            return found.name
    return base.split(".")[-1]


_MODEL_ROOT_TAIL = re.compile(
    r"^(Model|AbstractModel|AbstractBaseModel|TimeStampedModel"
    r"|PolymorphicModel|MPTTModel)$"
)
_DJANGO_MODEL_MODULE = re.compile(r"^django\.db\.models(\.base)?$")
_THIRD_PARTY_MODEL_ROOTS: dict[str, tuple[str, ...]] = {
    "solo.models": ("SingletonModel",),
    "taggit.models": ("TagBase", "ItemBase", "TaggedItemBase", "GenericTaggedItemBase"),
    "tree_queries.models": ("TreeNode",),
    "treebeard.mp_tree": ("MP_Node",),
    "treebeard.ns_tree": ("NS_Node",),
    "treebeard.al_tree": ("AL_Node",),
    "django_softdelete.models": ("SoftDeleteModel",),
    "rest_framework_api_key.models": ("AbstractAPIKey",),
}


def _has_model_ancestry(
    model: ParsedModel,
    by_name: dict[str, list[ParsedModel]],
    resolver: _WorkspaceResolver | None,
    seen: frozenset[tuple[str, str]] = frozenset(),
    known_non_models: dict[str, set[str]] | None = None,
) -> bool:
    """Whether ``model``'s base chain can reach a Django model root.

    ``Meta.abstract = True`` alone does not make a class an abstract *model*:
    Django copies fields only from bases that are models, so a class whose
    whole chain is workspace classes and known non-model tails
    (QuerySet/Manager and friends) must not contribute columns (#249
    follow-up).

    A base outside the workspace that the scanner cannot read is *unknown*,
    not proven non-model: it may itself be a Django model
    (``AbstractAudit(Group)``), and Django copies an abstract parent's local
    fields. Those stay inherited rather than being dropped on a name guess.
    """
    key = (
        str(resolver._resolved(Path(model.file_path)))
        if resolver is not None
        else model.file_path,
        model.name,
    )
    if key in seen:
        return False
    seen = seen | {key}
    non_models = (known_non_models or {}).get(model.file_path, ())
    for base in model.base_classes:
        tail = base.split(".")[-1]
        # ``object`` is never a model; without this it read as an unknown external base.
        if tail in non_models or base == "object":
            continue
        if re.search(r"models\.Model$", base) or _MODEL_ROOT_TAIL.match(tail):
            return True
        if resolver is not None and resolver.is_model_root(Path(model.file_path), base):
            return True
        known, parent = (
            resolver.lookup(Path(model.file_path), base)
            if resolver is not None
            else (False, None)
        )
        if parent is None and not known:
            parent = _pick_base(by_name.get(tail, []), model)
        if parent is not None:
            if parent is not model and _has_model_ancestry(
                parent, by_name, resolver, seen, known_non_models
            ):
                return True
            continue
        if known:
            # A workspace class the scanner dropped as a non-model
            # (a QuerySet/Manager mixin) cannot be an abstract model.
            continue
        # Unresolved external base: keep the inherited fields, as before.
        return True
    return False


def _django_field(name: str, type_: str, args: str, origin: str) -> ParsedField:
    return ParsedField(
        name=name, type=type_, args=args, is_relation=False, line_number=0,
        inherited_from=origin,
    )


_MPTT_FIELD_DEFAULTS = {
    "left_attr": "lft",
    "right_attr": "rght",
    "tree_id_attr": "tree_id",
    "level_attr": "level",
}


def _django_mptt_fields(field_names: dict[str, str | None]) -> list[ParsedField]:
    """Tree columns injected by django-mptt on models with its abstract base."""
    fields = []
    for option, default in _MPTT_FIELD_DEFAULTS.items():
        name = field_names.get(option, default)
        if name is None:
            continue
        args = "editable=False, db_index=True" if option == "tree_id_attr" else "editable=False"
        fields.append(_django_field(name, "PositiveIntegerField", args, "MPTTModel"))
    return fields


def _auth_m2m(name: str, target: str) -> ParsedField:
    return ParsedField(
        name=name,
        type="ManyToManyField",
        args=f'"{target}", blank=True, related_name="user_set", related_query_name="user"',
        is_relation=True,
        line_number=0,
        related_model=target,
        relation_kind="ManyToManyField",
        related_name="user_set",
        inherited_from="PermissionsMixin",
    )


_ABSTRACT_BASE_USER = (
    _django_field("password", "CharField", "max_length=128", "AbstractBaseUser"),
    _django_field("last_login", "DateTimeField", "blank=True, null=True", "AbstractBaseUser"),
)
_PERMISSIONS_MIXIN = (
    _django_field("is_superuser", "BooleanField", "default=False", "PermissionsMixin"),
    _auth_m2m("groups", "auth.Group"),
    _auth_m2m("user_permissions", "auth.Permission"),
)

_THIRD_PARTY_BASE_FIELDS: dict[tuple[str, str], tuple[ParsedField, ...]] = {
    ("django_softdelete.models", "SoftDeleteModel"): (
        _django_field("deleted_at", "DateTimeField", "blank=True, null=True", "SoftDeleteModel"),
        _django_field("restored_at", "DateTimeField", "blank=True, null=True", "SoftDeleteModel"),
        _django_field("transaction_id", "UUIDField", "blank=True, null=True", "SoftDeleteModel"),
    ),
    ("polymorphic.models", "PolymorphicModel"): (
        ParsedField(
            name="polymorphic_ctype",
            type="ForeignKey",
            args='"contenttypes.ContentType", null=True, editable=False, '
            'on_delete=models.CASCADE, related_name="polymorphic_%(app_label)s.%(class)s_set+"',
            is_relation=True,
            line_number=0,
            related_model="contenttypes.ContentType",
            relation_kind="ForeignKey",
            related_name="polymorphic_%(app_label)s.%(class)s_set+",
            on_delete="CASCADE",
            inherited_from="PolymorphicModel",
        ),
    ),
    ("rest_framework_api_key.models", "AbstractAPIKey"): (
        _django_field("id", "CharField", "max_length=150, unique=True, primary_key=True, editable=False", "AbstractAPIKey"),
        _django_field("prefix", "CharField", "max_length=8, unique=True, editable=False", "AbstractAPIKey"),
        _django_field("hashed_key", "CharField", "max_length=150, editable=False", "AbstractAPIKey"),
        _django_field("created", "DateTimeField", "auto_now_add=True, db_index=True", "AbstractAPIKey"),
        _django_field("name", "CharField", "max_length=50, blank=False, default=None", "AbstractAPIKey"),
        _django_field("revoked", "BooleanField", "blank=True, default=False", "AbstractAPIKey"),
        _django_field("expiry_date", "DateTimeField", "blank=True, null=True", "AbstractAPIKey"),
    ),
    ("taggit.models", "TagBase"): (
        _django_field("name", "CharField", "max_length=100, unique=True", "TagBase"),
        _django_field("slug", "SlugField", "max_length=100, unique=True, allow_unicode=True", "TagBase"),
    ),
    ("treebeard.mp_tree", "MP_Node"): (
        _django_field("path", "CharField", "max_length=255, unique=True", "MP_Node"),
        _django_field("depth", "PositiveIntegerField", "", "MP_Node"),
        _django_field("numchild", "PositiveIntegerField", "default=0", "MP_Node"),
    ),
    ("treebeard.ns_tree", "NS_Node"): (
        _django_field("lft", "PositiveIntegerField", "db_index=True", "NS_Node"),
        _django_field("rgt", "PositiveIntegerField", "db_index=True", "NS_Node"),
        _django_field("tree_id", "PositiveIntegerField", "db_index=True", "NS_Node"),
        _django_field("depth", "PositiveIntegerField", "db_index=True", "NS_Node"),
    ),
    ("tree_queries.models", "TreeNode"): (
        ParsedField(
            name="parent",
            type="ForeignKey",
            args='"self", blank=True, null=True, on_delete=models.CASCADE, related_name="children"',
            is_relation=True,
            line_number=0,
            related_model="self",
            relation_kind="ForeignKey",
            related_name="children",
            on_delete="CASCADE",
            inherited_from="TreeNode",
        ),
    ),
}

# Fields of Django's auth and session abstract bases, which live in site-packages
# where a workspace scan never looks. ``is_active`` on AbstractBaseUser is a
# plain class attribute, not a field. ``TimeStampedModel`` declares
# ``created`` and ``modified`` in both django-extensions and django-model-utils.
# A workspace class of the same name wins.
DJANGO_ABSTRACT_BASES: dict[str, tuple[ParsedField, ...]] = {
    "TimeStampedModel": (
        _django_field("created", "DateTimeField", "auto_now_add=True", "TimeStampedModel"),
        _django_field("modified", "DateTimeField", "auto_now=True", "TimeStampedModel"),
    ),
    "AbstractBaseUser": _ABSTRACT_BASE_USER,
    "AbstractBaseSession": (
        _django_field(
            "session_key", "CharField", "max_length=40, primary_key=True", "AbstractBaseSession"
        ),
        _django_field("session_data", "TextField", "", "AbstractBaseSession"),
        _django_field("expire_date", "DateTimeField", "db_index=True", "AbstractBaseSession"),
    ),
    "PermissionsMixin": _PERMISSIONS_MIXIN,
    "AbstractUser": (
        *_ABSTRACT_BASE_USER,
        *_PERMISSIONS_MIXIN,
        _django_field("username", "CharField", "max_length=150, unique=True", "AbstractUser"),
        _django_field("first_name", "CharField", "max_length=150, blank=True", "AbstractUser"),
        _django_field("last_name", "CharField", "max_length=150, blank=True", "AbstractUser"),
        _django_field("email", "EmailField", "blank=True", "AbstractUser"),
        _django_field("is_staff", "BooleanField", "default=False", "AbstractUser"),
        _django_field("is_active", "BooleanField", "default=True", "AbstractUser"),
        _django_field("date_joined", "DateTimeField", "default=timezone.now", "AbstractUser"),
    ),
}


def _abstract_bases_fields(
    model: ParsedModel,
    by_name: dict[str, list[ParsedModel]],
    stack: tuple[tuple[str, str], ...] = (),
    resolver: _WorkspaceResolver | None = None,
    known_non_models: dict[str, set[str]] | None = None,
    mptt_overrides: dict[str, str | None] | None = None,
) -> list[ParsedField]:
    """Fields ``model`` inherits from its abstract bases, parent-first.

    Only *abstract* bases contribute. A concrete base is multi-table
    inheritance, where the parent keeps its own table and the child gains a
    ``parent_ptr`` rather than copies of the columns — counting those as the
    child's own would invent columns that no migration will ever create.

    Bases are walked in declaration order and the first declaration of a name
    wins, which is the direction Python's MRO resolves for the single-
    inheritance chains this actually matters for. A parent's own field, or its
    ``name = None``, hides that name from the parent's ancestors. ``stack``
    breaks cycles in malformed source instead of recursing forever.
    """
    out: list[ParsedField] = []
    taken: set[str] = set()
    shadowed_by_mixins: set[str] = set()
    model_key = (
        str(resolver._resolved(Path(model.file_path)))
        if resolver is not None
        else model.file_path,
        model.name,
    )
    current_stack = stack if stack else (model_key,)
    # django-mptt fills in options from bases after reading the child options.
    mptt_names = model.mptt_field_names | (mptt_overrides or {})
    model_path = Path(model.file_path)
    for base in model.base_classes:
        is_mptt_base = False
        third_party: tuple[ParsedField, ...] | None = None
        known, parent = (
            resolver.lookup(model_path, base)
            if resolver is not None
            else (False, None)
        )
        target = parent.name if parent is not None else base.split(".")[-1]
        if parent is None:
            # A name the resolver says is a workspace class but not a model
            # (a dropped QuerySet/Manager base) cannot be an abstract model;
            # fall back to the name-only pick only for third-party bases.
            if known:
                continue
            root = resolver.model_root(model_path, base) if resolver is not None else None
            is_mptt_base = root == ("mptt.models", "MPTTModel")
            third_party = _THIRD_PARTY_BASE_FIELDS.get(root) if root else None
            if root is not None:
                # ``TimeStampedModel as Stamp``: the fields go by its real name.
                target = root[1]
            else:
                parent = _pick_base(by_name.get(target, []), model)
        elif parent is model or (
            parent.name == model.name and parent.file_path == model.file_path
        ):
            parent = _pick_base(by_name.get(target, []), model)
        if parent is None:
            if is_mptt_base:
                contributed = _django_mptt_fields(mptt_names)
            elif third_party is not None:
                contributed = [
                    replace(f)
                    for f in third_party
                    if f.inherited_from != "TagBase" or f.name not in shadowed_by_mixins
                ]
            else:
                contributed = [replace(f) for f in DJANGO_ABSTRACT_BASES.get(target, ())]
        elif parent is model or not _is_abstract(parent):
            if (
                parent is not model
                and parent.removed_fields
                and not _has_model_ancestry(
                    parent, by_name, resolver, frozenset({model_key}), known_non_models
                )
            ):
                # An earlier plain base can hide a TagBase field without contributing fields.
                shadowed_by_mixins.update(parent.removed_fields)
            continue
        else:
            parent_key = (
                str(resolver._resolved(Path(parent.file_path)))
                if resolver is not None
                else parent.file_path,
                parent.name,
            )
            if parent_key in current_stack:
                continue
            # ``Meta.abstract`` is not enough: Django copies fields only from an
            # abstract *model*, so a plain class marked abstract must not
            # contribute its attributes as columns (#249 follow-up).
            if not _has_model_ancestry(
                parent,
                by_name,
                resolver,
                frozenset({model_key}),
                known_non_models,
            ):
                continue
            hidden = {f.name for f in parent.fields} | set(parent.removed_fields)
            contributed = [
                *(
                    f
                    for f in _abstract_bases_fields(
                        parent,
                        by_name,
                        (*current_stack, parent_key),
                        resolver,
                        known_non_models,
                        mptt_names,
                    )
                    if f.name not in hidden
                ),
                *(
                    replace(f, inherited_from=f.inherited_from or parent.name)
                    for f in parent.fields
                ),
            ]
        for f in contributed:
            if f.name in taken:
                continue
            taken.add(f.name)
            out.append(f)
    return out


def _attach_inherited_fields(
    all_defs: list[ParsedModel],
    resolver: _WorkspaceResolver | None = None,
    known_non_models: dict[str, set[str]] | None = None,
) -> None:
    """Populate ``inherited_fields`` on every def, in place.

    Runs before the abstract classes are dropped — they are the only source
    of inherited fields, so the merge has to happen while they are still in
    the list. A field the class declares itself shadows the inherited one of
    the same name, exactly as an override does in Django.
    """
    by_name: dict[str, list[ParsedModel]] = {}
    for m in all_defs:
        # Keep every definition per name; ``_pick_base`` chooses one per
        # subclass. The resolver supplies the import graph for aliases.
        by_name.setdefault(m.name, []).append(m)
    for m in all_defs:
        own = {f.name for f in m.fields} | set(m.removed_fields)
        m.inherited_fields = [
            f
            for f in _abstract_bases_fields(
                m, by_name, resolver=resolver, known_non_models=known_non_models
            )
            if f.name not in own
        ]


def _attach_inherited_index_options(
    all_defs: list[ParsedModel],
    resolver: _WorkspaceResolver | None,
    known_non_models: dict[str, set[str]] | None,
) -> None:
    """Resolve only index-bearing abstract Meta options, without changing own Meta.

    Django exposes an abstract model's Meta for inheritance, resets abstract,
    and looks up an inherited Meta unless the child explicitly subclasses Meta:
    https://docs.djangoproject.com/en/5.2/topics/db/models/#meta-inheritance
    Explicit multiple Meta bases use C3 order, not a union of flattened options.
    Unresolved or inconsistent references contribute no inherited coverage.
    """
    by_name: dict[str, list[ParsedModel]] = {}
    for model in all_defs:
        by_name.setdefault(model.name, []).append(model)

    def key(model: ParsedModel) -> tuple[str, str, int]:
        return model.file_path, model.name, model.line_number

    canonical = {key(model): model for model in all_defs}

    def resolved_base(model: ParsedModel, reference: str) -> ParsedModel | None:
        if resolver is not None:
            parent = resolver.resolve(Path(model.file_path), reference)
        else:
            parent = _pick_base(by_name.get(reference, []), model)
        if parent is None:
            return None
        return canonical.setdefault(key(parent), parent)

    def abstract_base(model: ParsedModel, reference: str) -> ParsedModel | None:
        parent = resolved_base(model, reference)
        if parent is None:
            return None
        if not _is_abstract(parent) or not _has_model_ancestry(
            parent, by_name, resolver, known_non_models=known_non_models
        ):
            return None
        return parent

    def known_without_meta(
        model: ParsedModel, seen: frozenset[tuple[str, str, int]] = frozenset()
    ) -> bool:
        """Only skip a mixin when its entire known ancestry has no Meta."""
        if model.meta_bases is not None or key(model) in seen:
            return False
        for reference in model.base_classes:
            parent = resolved_base(model, reference)
            if parent is None:
                if reference == "object":
                    continue
                return False
            if not known_without_meta(parent, seen | {key(model)}):
                return False
        return True

    orders: dict[tuple[str, str, int], list[ParsedModel] | None] = {}

    def meta_order(model: ParsedModel) -> list[ParsedModel] | None:
        model_key = key(model)
        if model_key in orders:
            return orders[model_key]
        orders[model_key] = None  # Also breaks cycles in malformed source.
        parents: list[ParsedModel] = []
        sequences: list[list[ParsedModel]] = []
        for reference in model.meta_bases or []:
            if reference == "object":
                continue
            if not reference.endswith(".Meta"):
                return None
            parent = abstract_base(model, reference[:-5])
            if parent is None:
                return None
            order = meta_order(parent)
            if order is None:
                return None
            parents.append(parent)
            sequences.append(list(order))
        sequences.append(parents)
        result = [model]
        while any(sequences):
            candidate = next(
                (
                    sequence[0]
                    for sequence in sequences
                    if sequence and not any(
                        sequence[0] is tail
                        for other in sequences for tail in other[1:]
                    )
                ),
                None,
            )
            if candidate is None:
                return None
            result.append(candidate)
            for sequence in sequences:
                if sequence and sequence[0] is candidate:
                    sequence.pop(0)
        orders[model_key] = result
        return result

    for model in all_defs:
        model.inherited_index_options = {}
        owner = model
        if model.meta_bases is None:
            # Known plain mixins without Meta do not mask a later base's Meta.
            # Stop at a supplied/unknown Meta rather than unioning model bases.
            parent = None
            for reference in model.base_classes:
                resolved = resolved_base(model, reference)
                if resolved is not None and known_without_meta(resolved):
                    continue
                parent = abstract_base(model, reference)
                break
            if parent is None:
                continue
            owner = parent
        order = meta_order(owner)
        if order is None:
            continue
        for ancestor in order[1:] if owner is model else order:
            for option in ("indexes", "constraints", "unique_together"):
                if option not in model.meta and option in ancestor.meta:
                    model.inherited_index_options.setdefault(option, ancestor.meta[option])


def _extends_abstract_model(
    model: ParsedModel,
    by_name: dict[str, list[ParsedModel]],
    resolver: _WorkspaceResolver,
    known_non_models: dict[str, set[str]] | None = None,
    seen: frozenset[tuple[str, str]] = frozenset(),
) -> bool:
    """Whether a workspace parent is abstract and ends in a base we cannot read.

    openwisp's ``Config`` reaches ``TimeStampedEditableModel`` in
    site-packages through a chain of ``Meta.abstract`` classes, and nothing in
    their names says "model". ``abstract = True`` on a class whose bases may be
    models does. A chain that is known to the end is left to the other checks.
    """
    path = Path(model.file_path)
    key = (str(resolver._resolved(path)), model.name)
    if key in seen:
        return False
    for base in model.base_classes:
        parent = resolver.resolve(path, base)
        if parent is None:
            continue
        if _is_abstract(parent) and _has_model_ancestry(
            parent, by_name, resolver, known_non_models=known_non_models
        ):
            return True
        if _extends_abstract_model(parent, by_name, resolver, known_non_models, seen | {key}):
            return True
    return False


def _resolve_and_filter(
    all_defs: list[ParsedModel],
    resolver: _WorkspaceResolver | None = None,
    known_non_models: dict[str, set[str]] | None = None,
) -> list[ParsedModel]:
    """Pass 2: transitive model resolution + abstract drop over ``all_defs``.

    ``all_defs`` may come from a single file (``parse_models_file``) or the
    union of every file in a scan (``scan_workspace``) — resolution matches
    each base's tail name against whatever definitions are present, so a
    base class defined in another file is found when the union is passed.

    A ``*Mixin`` base only suppresses the suffix guess when it resolves to a
    workspace class *from the subclass's own module*: a class in the same
    file, or one reached through that file's imports (including aliases).
    A same-named class elsewhere in the workspace must not hide a third-party
    mixin the scanner cannot see (a false negative).

    ``known_non_models`` carries the names ``_collect_defs`` dropped per
    file, so the single-file path treats a QuerySet/Manager base as
    workspace-defined too.
    """
    _attach_inherited_fields(all_defs, resolver, known_non_models)
    _attach_inherited_index_options(all_defs, resolver, known_non_models)
    if resolver is None:
        names_by_file: dict[str, set[str]] = {}
        for m in all_defs:
            names_by_file.setdefault(m.file_path, set()).add(m.name)
        non_models_by_file = known_non_models or {}

        def is_workspace_defined(model: ParsedModel, base: str) -> bool:
            tail = base.split(".")[-1]
            return (
                tail in names_by_file.get(model.file_path, ())
                or tail in non_models_by_file.get(model.file_path, ())
            )
    else:
        known_def_names = {m.name for m in all_defs}

        def is_workspace_defined(model: ParsedModel, base: str) -> bool:
            found, target_def = resolver.lookup(Path(model.file_path), base)
            return bool(
                found
                and (target_def is None or target_def.name in known_def_names)
            )

    # A class is identified by its file and name, so ``class Book(TestCase)``
    # is not a model because some other file has a ``Book`` that is (#379).
    def identity(model: ParsedModel) -> tuple[Path | str, str]:
        if resolver is None:
            return model.file_path, model.name
        return resolver._resolved(Path(model.file_path)), model.name

    by_name: dict[str, list[ParsedModel]] = {}
    for m in all_defs:
        by_name.setdefault(m.name, []).append(m)

    is_model = {
        identity(m)
        for m in all_defs
        if _looks_like_model(
            m.base_classes,
            functools.partial(is_workspace_defined, m),
            is_model_root=functools.partial(resolver.is_model_root, Path(m.file_path))
            if resolver is not None
            else None,
        )
        or (
            resolver is not None
            and _extends_abstract_model(m, by_name, resolver, known_non_models)
        )
    }
    parents: dict[int, set[tuple[Path | str, str]]] = {}
    for m in all_defs:
        found = parents[id(m)] = set()
        for base in m.base_classes:
            known, parent = (
                resolver.lookup(Path(m.file_path), base) if resolver is not None else (False, None)
            )
            if parent is not None:
                found.add(identity(parent))
            elif not known:
                # The import leads nowhere the scanner can follow, or to more
                # than one place. A class of that name is the best guess left.
                found.update(
                    identity(d) for d in by_name.get(_resolved_base_name(m, base, resolver), ())
                )
    changed = True
    while changed:
        changed = False
        for m in all_defs:
            key = identity(m)
            if key not in is_model and not is_model.isdisjoint(parents[id(m)]):
                is_model.add(key)
                changed = True

    result: list[ParsedModel] = []
    for m in all_defs:
        # Bare classes can contain nested abstract models, so keep them
        # during collection but never emit them as Django models.
        if not m.base_classes or m.base_classes == ["object"]:
            continue
        if identity(m) not in is_model:
            continue
        abstract_val = m.meta.get("abstract", "").strip()
        if abstract_val in ("True", "1", "true"):
            continue
        result.append(m)
    return result


_FROM_IMPORT_RE = re.compile(
    r"^[ \t]*from[ \t]+(\.+[\w.]*|[\w.]+)[ \t]+import[ \t]+(?:\(([^)]*)\)|([^\n]*))",
    re.M,
)
_IMPORT_RE = re.compile(r"^[ \t]*import[ \t]+([^\n]+)", re.M)
_STAR_IMPORT_RE = re.compile(
    r"^[ \t]*from[ \t]+(\.+[\w.]*|[\w.]+)[ \t]+import[ \t]+\*", re.M
)
#: ``Benefit = get_model("offer", "Benefit")`` at module level, through
#: ``get_model`` or any ``<name>.get_model`` (``apps``, oscar's ``loading``).
#: Only string-constant arguments name a model the scan can find.
_GET_MODEL_RE = re.compile(
    r"^(\w+)[ \t]*=[ \t]*(?:[\w.]+\.)?get_model\(\s*"
    r"""(["'])(\w+)\2\s*,\s*(["'])(\w+)\4\s*,?\s*\)""",
    re.M,
)

#: How many re-exports a base may sit behind (``core/db/__init__.py`` doing
#: ``from .bases import SoftDeletable`` is one). Bounds a malformed import
#: cycle rather than any real project.
_MAX_IMPORT_HOPS = 5


def _parse_imports(content: str) -> dict[str, tuple[str, str | None]]:
    """Map each name a module binds by import to ``(module, imported_name)``.

    ``from core.base import MyModel as M`` gives ``M -> ("core.base", "MyModel")``;
    ``import core.base as cb`` gives ``cb -> ("core.base", None)``, and a bare
    ``import core.base`` binds its head, ``core -> ("core", None)``. Regex
    rather than ``ast`` so ``src/parser.ts`` can read imports the same way.
    """
    out: dict[str, tuple[str, str | None]] = {}
    for m in _FROM_IMPORT_RE.finditer(content):
        names = m.group(2) if m.group(2) is not None else m.group(3)
        for raw in names.split(","):
            item = raw.split("#")[0].strip().rstrip("\\").strip()
            parts = item.split()
            if not parts or parts[0] == "*":
                continue
            alias = parts[2] if len(parts) == 3 and parts[1] == "as" else parts[0]
            out.setdefault(alias, (m.group(1), parts[0]))
    for m in _IMPORT_RE.finditer(content):
        for raw in m.group(1).split("#")[0].split(","):
            parts = raw.strip().split()
            if not parts:
                continue
            if len(parts) == 3 and parts[1] == "as":
                out.setdefault(parts[2], (parts[0], None))
            else:
                head = parts[0].split(".")[0]
                out.setdefault(head, (head, None))
    return out


def _without_strings(content: str) -> str:
    """``content`` with the lines inside multi-line strings blanked.

    An import shown in a docstring binds nothing.
    """
    if '"""' not in content and "'''" not in content:
        return content
    lines = content.splitlines()
    inside = _lines_inside_strings(lines)
    return "\n".join("" if i in inside else line for i, line in enumerate(lines))


def _join_module(module: str, name: str) -> str:
    return module + name if module.endswith(".") else f"{module}.{name}"


def _module_files(module: str, from_file: str, root: Path) -> list[Path]:
    """Candidate files for ``module`` as imported from ``from_file``.

    A relative module resolves against the importing file. An absolute one is
    tried from every directory between the importing file and ``root``, since
    the scan root is not necessarily the import root (``src/`` layouts, a repo
    holding several projects). Files outside ``root`` are never returned.
    """
    dots = len(module) - len(module.lstrip("."))
    parts = [p for p in module[dots:].split(".") if p]
    # Callers pass an already-resolved file, so no second ``resolve()`` here.
    here = Path(from_file).parent
    # ``from .x`` is this package, each extra dot one directory up.
    lineage = [here, *here.parents]
    bases = lineage[dots - 1 : dots] if dots else lineage
    out: list[Path] = []
    for base in bases:
        if base != root and root not in base.parents:
            break
        target = base.joinpath(*parts)
        if parts:
            out.append(target.with_name(target.name + ".py"))
        out.append(target / "__init__.py")
    return out


def _candidate_files(base: Path, parts: list[str]) -> list[Path]:
    target = base.joinpath(*parts)
    return [target.with_name(target.name + ".py"), target / "__init__.py"]


def _source_root(path: Path, root: Path) -> Path | None:
    """First parent folder of ``path`` without an ``__init__.py``, below ``root``."""
    for parent in path.parents:
        if parent == root or root not in parent.parents:
            return None
        if not (parent / "__init__.py").is_file():
            return parent
    return None


@dataclass(frozen=True)
class _ModuleEntry:
    """Parsed module contents used to resolve base names."""

    defs: dict[str, ParsedModel]
    imports: dict[str, tuple[str, str | None]]
    non_models: frozenset[str]
    model_refs: dict[str, tuple[str, str]] = dataclass_field(default_factory=dict)
    """Names bound by ``get_model``, to ``(app_label, lowercased model name)``."""


class _WorkspaceResolver:
    """Per-file import bindings and class defs for resolving base names.

    Each module is cached as a :class:`_ModuleEntry`: its defs by name, the
    local binding map from :func:`_parse_imports`, and the class names
    ``_collect_defs`` dropped as known non-models. That map is what makes an
    aliased base resolve: ``from .mixins import StateQuerySetMixin as
    StateMixin`` binds ``StateMixin`` to the original name and module, so the
    definition is found instead of guessed at by suffix. Modules outside
    ``root`` or matching an exclude are never read.

    ``lookup`` results are cached on the instance, keyed by ``(path, base)``.
    A new resolver is created for every scan, so a later scan in the same
    process never sees stale results.
    """

    def __init__(self, root: Path, excludes: Sequence[str] = ()) -> None:
        self.root = root
        self.excludes = excludes
        self.loaded: dict[Path, _ModuleEntry | None] = {}
        self._resolved_paths: dict[Path, Path] = {}
        self._lookups: dict[
            tuple[Path, str], tuple[bool, ParsedModel | None]
        ] = {}
        self._model_roots: dict[tuple[Path, str], tuple[str, str] | None] = {}
        self._field_types: dict[tuple[Path, str], str | None] = {}
        self.models_by_label: dict[tuple[str, str], ParsedModel] = {}
        self._keep: dict[Path, set[str]] = {}
        self.source_roots: list[Path] = []
        self._module_files_cache: dict[tuple[str, Path], list[Path]] = {}

    def _excluded(self, path: Path) -> bool:
        try:
            rel = self._resolved(path).relative_to(self.root).as_posix()
        except ValueError:
            return False
        return any(fnmatch(rel, pat) for pat in self.excludes)

    def module_files(
        self, module: str, from_file: str, fallback: bool = True
    ) -> list[Path]:
        """:func:`_module_files`, plus a fallback for monorepo source folders.

        ``enterprise/backend/src`` importing ``core.models`` from
        ``backend/src`` finds nothing above the importing file. Only when no
        candidate exists are the other source folders tried, and only if
        exactly one of them has the module: two projects can both have a
        ``core.models``, and guessing between them would be wrong.
        """
        found = _module_files(module, from_file, self.root)
        if module.startswith(".") or not self.source_roots or not fallback:
            return found
        key = (module, Path(from_file).parent)
        if key not in self._module_files_cache:
            extra: list[Path] = []
            if not any(c.is_file() for c in found):
                parts = module.split(".")
                candidates = (_candidate_files(src, parts) for src in self.source_roots)
                matches = [
                    eligible
                    for c in candidates
                    if (
                        eligible := [
                            f for f in c if f.is_file() and not self._excluded(f)
                        ]
                    )
                ]
                if len(matches) == 1:
                    extra = matches[0]
            self._module_files_cache[key] = extra
        return [*found, *self._module_files_cache[key]]

    def keep_classes(self, path: Path, names: set[str]) -> None:
        """Read ``path`` again without dropping ``names`` (see ``_collect_defs``)."""
        resolved = self._resolved(path)
        self._keep.setdefault(resolved, set()).update(names)
        self.loaded.pop(path, None)
        self.loaded.pop(resolved, None)
        self._lookups.clear()
        self._model_roots.clear()

    def index_models(self, models: Sequence[ParsedModel]) -> None:
        """Index concrete classes by ``(app_label, lowercased name)``.

        This is what a ``get_model("offer", "Benefit")`` binding resolves
        against. Indexing more models drops the cached lookups, which may
        have resolved against the smaller index.
        """
        labels = _configured_app_labels(models)
        for model in models:
            if not _is_abstract(model):
                key = (_effective_app_label(model, labels), model.name.lower())
                self.models_by_label.setdefault(key, model)
        self._lookups.clear()
        self._model_roots.clear()

    def _resolved(self, path: Path) -> Path:
        """``path.resolve()`` once per path for the lifetime of the scan."""
        resolved = self._resolved_paths.get(path)
        if resolved is None:
            resolved = path.resolve()
            self._resolved_paths[path] = resolved
        return resolved

    def load(self, path: Path) -> _ModuleEntry | None:
        if path in self.loaded:
            return self.loaded[path]
        if not path.is_file():
            # Most candidates from _module_files do not exist. Resolving a
            # missing path still walks the filesystem on Windows, so cache the
            # miss before paying for it.
            self.loaded[path] = None
            return None
        path = self._resolved(path)
        if path in self.loaded:
            return self.loaded[path]
        self.loaded[path] = None
        try:
            rel = path.relative_to(self.root).as_posix()
        except ValueError:
            return None
        if any(fnmatch(rel, pat) for pat in self.excludes) or not path.is_file():
            return None
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
            defs: dict[str, ParsedModel] = {}
            non_models: set[str] = set()
            # A SQLAlchemy base (``class CoreModel(Model)`` on
            # Flask-AppBuilder) must not turn its importers into Django models.
            if not is_sqlalchemy_only_source(content):
                keep = self._keep.get(path, ())
                for d in _collect_defs(str(path), content, non_models, keep=keep):
                    defs.setdefault(d.name, d)
        except Exception:
            return None
        model_refs = {
            m.group(1): (m.group(3), m.group(5).lower())
            for m in _GET_MODEL_RE.finditer(content)
        }
        entry = _ModuleEntry(
            defs,
            _parse_imports(_without_strings(content)),
            frozenset(non_models),
            model_refs,
        )
        self.loaded[path] = entry
        return entry

    def _lookup(
        self, path: Path, base: str, hops: int = 0
    ) -> tuple[bool, ParsedModel | None]:
        """Resolve ``base`` from ``path`` to ``(workspace_defined, def)``.

        ``workspace_defined`` is true when the name resolves to *any* class in
        the workspace, including one ``_collect_defs`` dropped as a known
        non-model (a QuerySet/Manager mixin); ``def`` is then ``None``.
        """
        entry = self.load(path)
        if entry is None or hops > _MAX_IMPORT_HOPS:
            return False, None
        defs, imports, non_models = entry.defs, entry.imports, entry.non_models
        *qual, name = base.split(".")
        head_fallback: tuple[str, str] | None = None
        if not qual:
            if name in defs:
                return True, defs[name]
            if name in non_models:
                return True, None
            if name in entry.model_refs:
                model = self.models_by_label.get(entry.model_refs[name])
                return model is not None, model
            target = imports.get(name)
            if target is None or target[1] is None:
                return False, None
            module, name = target[0], target[1]
        else:
            # ``Outer.Inner``: a class nested in a class (#309), defined here or
            # in the module ``Outer`` is imported from.
            if base in defs:
                return True, defs[base]
            if base in non_models:
                return True, None
            head = imports.get(qual[0])
            if head is None:
                module = qual[0]
            elif head[1] is None:
                module = head[0]
            else:
                nested = ".".join((head[1], *qual[1:], name))
                for candidate in self.module_files(head[0], str(path), False):
                    found = self._lookup(candidate, nested, hops + 1)
                    if found[0]:
                        return found
                head_fallback = head[0], nested
                module = _join_module(head[0], head[1])
            for part in qual[1:]:
                module = _join_module(module, part)
        for candidate in self.module_files(module, str(path)):
            found = self._lookup(candidate, name, hops + 1)
            if found[0]:
                return found
        if head_fallback is not None:
            # The head's source-folder fallback counts only once the
            # qualified module itself has not been found.
            fallback_module, nested_name = head_fallback
            for candidate in self.module_files(fallback_module, str(path)):
                found = self._lookup(candidate, nested_name, hops + 1)
                if found[0]:
                    return found
        return False, None

    def lookup(
        self, path: Path, base: str
    ) -> tuple[bool, ParsedModel | None]:
        """Cached :meth:`_lookup` for the ``(path, base)`` pair."""
        path = self._resolved(path)
        key = (path, base)
        cached = self._lookups.get(key)
        if cached is not None:
            return cached
        result = self._lookup(path, base)
        self._lookups[key] = result
        return result

    def resolve(self, path: Path, base: str, hops: int = 0) -> ParsedModel | None:
        """Follow ``base`` from ``path`` through imports to a class def.

        ``base`` may be a bare name, an aliased import, or a dotted
        ``module.Name`` / ``pkg.module.Name`` reference. Re-exports are
        followed up to :data:`_MAX_IMPORT_HOPS`; anything that escapes the
        workspace resolves to ``None``. Known non-models resolve to ``None``
        here too; use :meth:`lookup` to tell them apart from third-party
        names.
        """
        if hops:
            return self._lookup(path, base, hops)[1]
        return self.lookup(path, base)[1]

    def _model_root(self, path: Path, base: str, hops: int = 0) -> tuple[str, str] | None:
        if hops > _MAX_IMPORT_HOPS:
            return None
        entry = self.load(path)
        if entry is None:
            return None
        defs, imports = entry.defs, entry.imports
        *qual, name = base.split(".")
        if not qual:
            if name in defs or name in entry.non_models:
                return None
            target = imports.get(name)
            if target is None:
                return None
            module, target_name = target[0], target[1]
            if target_name is None:
                return None
        else:
            head = imports.get(qual[0])
            if head is None:
                module = qual[0]
            elif head[1] is None:
                module = head[0]
            else:
                module = _join_module(head[0], head[1])
            for part in qual[1:]:
                module = _join_module(module, part)
            target_name = name

        if target_name == "Model" and _DJANGO_MODEL_MODULE.match(module):
            return module, target_name
        if _MODEL_ROOT_TAIL.match(target_name) and (
            _DJANGO_MODEL_MODULE.match(module)
            or module in ("model_utils.models", "polymorphic.models", "mptt.models")
        ):
            return module, target_name
        if target_name in _THIRD_PARTY_MODEL_ROOTS.get(module, ()):
            return module, target_name

        for candidate in self.module_files(module, str(path)):
            root = self._model_root(candidate, target_name, hops + 1)
            if root is not None:
                return root
        return None

    def model_root(self, path: Path, base: str) -> tuple[str, str] | None:
        """Resolve a Django model root to its import module and class name."""
        path = self._resolved(path)
        key = (path, base)
        if key not in self._model_roots:
            self._model_roots[key] = self._model_root(path, base)
        return self._model_roots[key]

    def is_model_root(self, path: Path, base: str) -> bool:
        """Does ``base`` from ``path`` resolve to a Django model root?"""
        return self.model_root(path, base) is not None


    def field_type(self, path: Path, callee: str) -> str | None:
        """Django field type behind ``callee``, a class called in ``path``.

        Walks the bases of the project's own class up to the first one that is
        a known field. ``None`` when the chain ends anywhere else.
        """
        path = self._resolved(path)
        key = (path, callee)
        if key not in self._field_types:
            # Set first, so a class that inherits from itself ends the walk.
            self._field_types[key] = None
            self._field_types[key] = self._field_type(path, callee)
        return self._field_types[key]

    def _field_type(self, path: Path, callee: str) -> str | None:
        known, cls = self.lookup(path, callee)
        if cls is not None:
            for base in cls.base_classes:
                found = self.field_type(Path(cls.file_path), base)
                if found is not None:
                    return found
        if known:
            return None
        *qual, name = callee.split(".")
        entry = self.load(path)
        target = entry.imports.get(qual[0] if qual else name) if entry else None
        module = ""
        if target is not None:
            module = target[0]
            if qual:
                for part in ([target[1]] if target[1] else []) + qual[1:]:
                    module = _join_module(module, part)
            elif target[1] is not None:
                name = target[1]
        if module:
            # A project module may only pass the name on: ``core/types.py``
            # with ``from django.forms import CharField``.
            for candidate in self.module_files(module, str(path)):
                passed_on = self.load(candidate)
                if passed_on is not None and name in passed_on.imports:
                    return self.field_type(candidate, name)
        if _NOT_MODEL_FIELD_MODULE.search(module):
            return None
        if name in _BARE_FIELD_NAMES or (
            _DJANGO_FIELD_MODULE.match(module) and _DJANGO_FIELD_TAIL.search(name)
        ):
            return name
        return None


def _resolve_custom_fields(
    all_defs: Sequence[ParsedModel], resolver: _WorkspaceResolver
) -> None:
    """Turn calls of the project's own field classes into fields (#254).

    ``tax = NormalizedDecimalField(...)`` is recorded as a ``DecimalField``
    when ``NormalizedDecimalField`` inherits from one. Names that lead nowhere
    are dropped.
    """
    # Inherited fields are read from the resolver's own copy of a base class.
    parents = (
        resolver.resolve(Path(m.file_path), base) for m in all_defs for base in m.base_classes
    )
    for model in [*all_defs, *(p for p in parents if p is not None)]:
        if not model.custom_fields:
            continue
        declared = {f.name for f in model.fields}
        path = Path(model.file_path)
        for call in model.custom_fields:
            ftype = None if call.name in declared else resolver.field_type(path, call.type)
            if ftype is not None:
                declared.add(call.name)
                model.fields.append(
                    _build_field(call.name, ftype, call.args, call.line_number, model.file_path)
                )
        model.custom_fields.clear()
        model.fields.sort(key=lambda f: f.line_number)


def _is_model_def(
    model: ParsedModel,
    resolver: _WorkspaceResolver,
    seen: frozenset[tuple[str, str]] = frozenset(),
) -> bool:
    """Does this class reach a model root through its own imports?

    Each base is followed to its definition, so a class that only shares its
    name with a model elsewhere in the workspace does not count.
    """
    path = Path(model.file_path)
    key = (str(resolver._resolved(path)), model.name)
    if key in seen:
        return False
    if _looks_like_model(
        model.base_classes,
        lambda base: resolver.lookup(path, base)[0],
        functools.partial(resolver.is_model_root, path),
    ):
        return True
    parents = (resolver.resolve(path, base) for base in model.base_classes)
    return any(p is not None and _is_model_def(p, resolver, seen | {key}) for p in parents)


def _model_children(
    path: Path, dropped: dict[str, list[str]], resolver: _WorkspaceResolver
) -> set[str]:
    """Classes dropped for their base names whose base is a workspace model."""
    children = set()
    for name, bases in dropped.items():
        parents = (resolver.resolve(path, base) for base in bases)
        if any(p is not None and _is_model_def(p, resolver) for p in parents):
            children.add(name)
    return children


def _restore_model_children(
    all_defs: list[ParsedModel],
    sources: dict[Path, tuple[str, dict[str, list[str]]]],
    resolver: _WorkspaceResolver,
) -> None:
    """Add the dropped classes that turn out to extend a workspace model.

    ``sources`` maps each scanned file with dropped classes to its content and
    their bases. A restored class can be the base of another dropped one, so
    this repeats until nothing changes.
    """
    keep: dict[Path, set[str]] = {}
    changed = True
    while changed:
        changed = False
        for path, (_content, dropped) in sources.items():
            children = _model_children(path, dropped, resolver)
            if not children:
                continue
            changed = True
            keep.setdefault(path, set()).update(children)
            for name in children:
                del dropped[name]
            resolver.keep_classes(path, children)
    for path, names in keep.items():
        # A restored class also brings the abstract models nested in its body.
        all_defs.extend(
            d
            for d in _collect_defs(str(path), sources[path][0], keep=names)
            if d.name.split(".")[0] in names
        )


def _pull_imported_bases(
    all_defs: list[ParsedModel],
    root: Path,
    excludes: Sequence[str],
    resolver: _WorkspaceResolver | None = None,
) -> list[ParsedModel]:
    """Definitions of base classes that live outside the scanned model files.

    The scan reads ``models.py``-style files only, so ``class Person(MyBase)``
    with ``MyBase`` in ``core/base.py`` had nothing to resolve against and
    ``Person`` vanished (issue #135). This follows the subclass's own imports
    to the file that defines each unknown base — through re-exports and
    relative imports — and returns those classes so ``_resolve_and_filter``
    sees the whole chain. Only classes something actually inherits from are
    pulled, so helpers sharing that file never show up as models.
    """
    if resolver is None:
        resolver = _WorkspaceResolver(root, excludes)

    # Identity is (file, class), not just the class name: the same name may be
    # defined in several apps, and an import decides which one a base means.
    def norm(path: str) -> str:
        return str(resolver._resolved(Path(path)))

    known_defs = {(norm(m.file_path), m.name) for m in all_defs}
    queue = [(norm(m.file_path), b) for m in all_defs for b in m.base_classes]
    asked: set[tuple[str, str]] = set()
    pulled: list[ParsedModel] = []
    while queue:
        file_path, base = queue.pop()
        if (file_path, base) in asked:
            continue
        asked.add((file_path, base))
        found = resolver.resolve(Path(file_path), base)
        if found is None:
            continue
        key = (norm(found.file_path), found.name)
        if key in known_defs:
            continue
        known_defs.add(key)
        pulled.append(found)
        queue.extend((norm(found.file_path), b) for b in found.base_classes)
    return pulled


def _star_imports(file_path: str, content: str) -> list[tuple[str, str]]:
    """``(file, module)`` for each ``from <module> import *`` outside a string."""
    in_string = _lines_inside_strings(content.splitlines())
    return [
        (file_path, m.group(1))
        for m in _STAR_IMPORT_RE.finditer(content)
        if content.count("\n", 0, m.start()) not in in_string
    ]


def _pull_star_imported_defs(
    star_imports: Iterable[tuple[str, str]],
    known: Iterable[ParsedModel],
    resolver: _WorkspaceResolver,
) -> list[ParsedModel]:
    """Classes of the modules a models file star-imports.

    Loading ``offer/models.py`` runs ``from offer.benefits import *``, so
    Django also registers every model ``benefits.py`` defines, whatever its
    ``__all__`` says; django-oscar keeps its benefit and condition proxies
    there (#341). ``star_imports`` holds ``(models file, module)`` pairs; the
    first workspace file the module resolves to is read, as in a lookup.
    """
    known_defs = {(resolver._resolved(Path(m.file_path)), m.name) for m in known}
    pulled: list[ParsedModel] = []
    for from_file, module in star_imports:
        for candidate in resolver.module_files(module, from_file):
            entry = resolver.load(candidate)
            if entry is None:
                continue
            for found in entry.defs.values():
                key = (resolver._resolved(Path(found.file_path)), found.name)
                if key not in known_defs:
                    known_defs.add(key)
                    pulled.append(found)
            break
    return pulled


#: Files that declare models but are not named ``models.py``. Pluggable
#: Django frameworks keep their abstract bases here and leave ``models.py``
#: holding only the concrete subclasses — django-oscar does this in all 14 of
#: its apps. Without reading these, oscar's models parse as 82 classes with
#: zero fields between them: found, but empty, which reads as a schema that
#: lost its columns.
MODEL_SOURCE_FILES = frozenset({"models.py", "abstract_models.py"})


def _iter_python_files(root: Path, excludes: Sequence[str]) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            # Big apps split models/ into sub-packages: PostHog keeps Team in
            # models/team/team.py, Plane in db/models/integration/. Any .py
            # below a models/ folder is a model source, not just its children.
            # Include the root's own name: a workspace opened at the models/
            # folder keeps its direct files as model sources.
            parts = (root.name,) + Path(dirpath).relative_to(root).parts
            under_models = "models" in parts
            if name in MODEL_SOURCE_FILES or (
                under_models and name.endswith(".py") and name != "__init__.py"
            ):
                full = Path(dirpath) / name
                rel_posix = full.relative_to(root).as_posix()
                if any(fnmatch(rel_posix, pat) for pat in excludes):
                    continue
                yield full


DEFAULT_EXCLUDES = (
    "**/migrations/**",
    "**/node_modules/**",
    "**/venv/**",
    "**/.venv/**",
    "**/env/**",
)


def iter_workspace_py_files(
    root: Path, extra_skip: frozenset = frozenset()
) -> Iterable[Path]:
    """Yield every ``.py`` file under ``root`` except vendored / VCS junk.

    Uses :data:`BROAD_SKIP_DIRS` plus ``extra_skip`` (e.g.
    ``{"site-packages", "dist"}`` for the n+1 scanner). Dot-prefixed
    directories are always skipped. Consolidates three earlier per-module
    copies of the same walk so a change to the skip list stays in one place.
    """
    skip = BROAD_SKIP_DIRS | extra_skip
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames if not d.startswith(".") and d not in skip
        ]
        for name in filenames:
            if name.endswith(".py"):
                yield Path(dirpath) / name


def _attach_implicit_parent_links(
    models: list[ParsedModel], resolver: _WorkspaceResolver
) -> None:
    """Record what each model gets from its resolved concrete parents.

    That is the parent-link columns Django adds and the fields that stay on
    the parents' tables.
    """
    configured_labels = _configured_app_labels(models)

    def model_key(model: ParsedModel) -> tuple[Path, str]:
        return resolver._resolved(Path(model.file_path)), model.name

    concrete: dict[tuple[Path, str], ParsedModel] = {}
    proxies: dict[tuple[Path, str], ParsedModel] = {}
    for model in models:
        if model.meta.get("proxy", "").strip() in ("True", "1", "true"):
            proxies[model_key(model)] = model
        else:
            concrete[model_key(model)] = model

    def concrete_key(parent: ParsedModel) -> tuple[Path, str] | None:
        pending = [parent]
        visited: set[tuple[Path, str]] = set()
        resolved: set[tuple[Path, str]] = set()
        while pending:
            node = pending.pop()
            key = model_key(node)
            if key in visited:
                continue
            visited.add(key)
            if key in concrete:
                resolved.add(key)
            elif key in proxies or _is_abstract(node):
                # Neither has a table of its own, so the parent is further up.
                for base in node.base_classes:
                    ancestor = resolver.resolve(Path(node.file_path), base)
                    if ancestor is not None:
                        pending.append(ancestor)
        return next(iter(resolved)) if len(resolved) == 1 else None

    def concrete_parents(model: ParsedModel) -> dict[tuple[Path, str], ParsedModel]:
        path = Path(model.file_path)
        parents = {}
        for base in model.base_classes:
            parent = resolver.resolve(path, base)
            if parent is None:
                continue
            key = concrete_key(parent)
            if key is not None and concrete[key] is not model:
                parents[key] = concrete[key]
        return parents

    direct_parents = {key: concrete_parents(model) for key, model in concrete.items()}
    for key, model in (*concrete.items(), *proxies.items()):
        pending = list((direct_parents[key] if key in concrete else concrete_parents(model)).items())
        visited = {key}
        while pending:
            parent_key, parent = pending.pop(0)
            if parent_key in visited:
                continue
            visited.add(parent_key)
            model.parent_table_fields.extend(parent.all_fields())
            pending.extend(direct_parents[parent_key].items())

    for child_key, model in concrete.items():
        parents = dict(direct_parents[child_key])
        if not parents:
            continue

        for model_field in model.all_fields():
            if model_field.relation_kind != "OneToOneField":
                continue
            try:
                call = ast.parse(f"_({model_field.args})", mode="eval").body
            except SyntaxError:
                continue
            if not isinstance(call, ast.Call):
                continue
            kwargs = {kw.arg: kw.value for kw in call.keywords}
            flag = kwargs.get("parent_link")
            if not isinstance(flag, ast.Constant) or flag.value is not True:
                continue
            target = kwargs.get("to", call.args[0] if call.args else None)
            if isinstance(target, ast.Constant) and isinstance(target.value, str):
                app, _, name = target.value.rpartition(".")
                parents = {
                    key: parent
                    for key, parent in parents.items()
                    if (
                        _effective_app_label(parent, configured_labels).lower(),
                        parent.name.lower(),
                    ) != (
                        (app or _effective_app_label(model, configured_labels)).lower(),
                        name.lower(),
                    )
                }
            elif target is not None:
                target_name = _dotted_name(target)
                declaration_path = Path(model_field.declaration_file or model.file_path)
                related = resolver.resolve(declaration_path, target_name) if target_name else None
                if related is not None:
                    parents.pop(model_key(related), None)

        model.implicit_parents = list(parents.values())
        model.implicit_parent_links = {f"{parent.name.lower()}_ptr" for parent in model.implicit_parents}


def scan_workspace(
    root: str,
    exclude_globs: Sequence[str] = DEFAULT_EXCLUDES,
    include_sqlalchemy: bool = False,
    include_other_orms: bool = False,
) -> WorkspaceIndex:
    """Walk ``root``, parse every ``models.py`` (or ``models/*.py``), return an index.

    Collects class definitions from every file first, then resolves
    transitive model inheritance once over that union — so a model whose
    base class is defined in a *different* scanned file (e.g. a shared
    abstract base in ``common/models.py``) is still recognized, instead of
    only bases found within the same file (see issue #20).

    ``include_sqlalchemy`` adds the workspace's SQLAlchemy mapped classes
    (``orm = "sqlalchemy"``), found anywhere in the tree by
    :mod:`.sqlalchemy_parser`. Off by default: the Django-only analyses
    (drift, blast radius, cascade, signals, ...) must never see them. A
    ``models.py`` that is SQLAlchemy code without a Django import is never
    read as Django models, whichever way the flag is set.

    ``include_other_orms`` adds the models of every other supported ORM:
    SQLAlchemy as above, Prisma schemas (``orm = "prisma"``), the tables of
    drizzle-kit snapshots (``orm = "drizzle"``) and of Rails ``db/schema.rb``
    files (``orm = "rails"``), of EF Core model snapshots (``orm = "efcore"``),
    TypeORM entities (``orm = "typeorm"``), Sequelize models
    (``orm = "sequelize"``), GORM models (``orm = "gorm"``), JPA entities
    (``orm = "jpa"``) and Laravel schemas rebuilt from their migrations
    (``orm = "eloquent"``).
    """
    root_path = Path(root).resolve()
    all_defs: list[ParsedModel] = []
    star_imports: list[tuple[str, str]] = []
    with_dropped: dict[Path, tuple[str, dict[str, list[str]]]] = {}
    scanned_files = 0
    source_roots: set[Path] = set()
    for py in _iter_python_files(root_path, exclude_globs):
        scanned_files += 1
        src = _source_root(py, root_path)
        if src is not None:
            source_roots.add(src)
        try:
            content = py.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if is_sqlalchemy_only_source(content):
            continue
        dropped: dict[str, list[str]] = {}
        try:
            all_defs.extend(_collect_defs(str(py), content, dropped=dropped))
        except Exception as exc:
            print(
                f"warning: skipping {py}: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            continue
        if dropped:
            with_dropped[py] = (content, dropped)
        star_imports.extend(_star_imports(str(py), content))
    resolver = _WorkspaceResolver(root_path, exclude_globs)
    # A folder without ``__init__.py`` may be a namespace package inside the
    # real import root, so every folder above it is a candidate too.
    resolver.source_roots = sorted(
        {
            p
            for src in source_roots
            for p in (src, *src.parents)
            if p == root_path or root_path in p.parents
        }
    )
    _restore_model_children(all_defs, with_dropped, resolver)
    all_defs.extend(_pull_star_imported_defs(star_imports, all_defs, resolver))
    resolver.index_models(all_defs)
    all_defs.extend(
        _pull_imported_bases(all_defs, root_path, exclude_globs, resolver)
    )
    # A base found through an ordinary import can be a get_model target.
    resolver.index_models(all_defs)

    _resolve_custom_fields(all_defs, resolver)
    found = _resolve_and_filter(all_defs, resolver)
    _attach_implicit_parent_links(found, resolver)
    # Finding SQLAlchemy models means reading every file, which a big Django
    # project should not pay for: look only when there are no Django models
    # or the project declares SQLAlchemy.
    include_sqlalchemy = include_sqlalchemy or include_other_orms
    if include_sqlalchemy and (not found or declares_sqlalchemy(root_path)):
        sa_models, sa_files = scan_sqlalchemy_models(root_path, exclude_globs)
        found = [*found, *sa_models]
        scanned_files += sa_files

    apps: dict = {}
    for model in found:
        app_dir, app_name = _app_dir_for(model.file_path)
        app = apps.get(app_dir)
        if app is None:
            app = ParsedApp(name=app_name, path=app_dir)
            apps[app_dir] = app
        app.models.append(model)

    if include_other_orms:
        # ``app.Model`` has to name one model, so a schema never shares its
        # app name with another schema or with a Python app.
        for scan in (
            scan_prisma_models, scan_drizzle_models, scan_rails_models, scan_efcore_models,
            scan_typeorm_models, scan_sequelize_models, scan_gorm_models, scan_jpa_models,
            scan_eloquent_models,
        ):
            schema_models, schema_files = scan(
                root_path, exclude_globs, {a.name for a in apps.values()}
            )
            scanned_files += schema_files
            for schema_dir, model in schema_models:
                key = (schema_dir, model.app_name)
                app = apps.get(key)
                if app is None:
                    app = apps[key] = ParsedApp(name=model.app_name, path=schema_dir)
                app.models.append(model)

    sorted_apps = sorted(apps.values(), key=lambda a: a.name)
    return WorkspaceIndex(
        apps=sorted_apps,
        scanned_at=int(time.time() * 1000),
        scanned_files=scanned_files,
    )
