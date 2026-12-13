"""Laravel Eloquent schemas, rebuilt from the migrations that make them.

An Eloquent model declares no columns: its table is whatever the migrations
in ``database/migrations`` build. So the migrations are replayed, in the
order ``php artisan migrate`` runs them (by file name), as text, with no PHP,
no Composer and no database: ``Schema::create``, ``Schema::table``,
``drop``, ``rename`` and the ``Blueprint`` calls inside them (columns,
modifiers, ``->change()``, indexes, foreign keys, drops and renames), plus
the SQL of ``DB::statement``. A small interpreter follows what migrations
usually do around those calls: variables, string concatenation, loops over
literal arrays, the migration's own properties, constants and helper
methods, ``config()`` read from ``config/*.php``, and ``if`` on
``Schema::hasTable`` / ``hasColumn`` or on the database driver.

``php artisan schema:dump`` squashes old migrations into
``database/schema/<connection>-schema.sql``; ``migrate`` loads it into an
empty database and then runs only the migrations it doesn't list, and so
does this reader. The model classes (``app/Models``, or anywhere in the
project) name the tables and add their relations (``hasMany``,
``belongsTo``, ``belongsToMany`` with its pivot table, ``morph*``,
``has*Through``).
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import stat
from collections import Counter
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from .models import ParsedField, ParsedModel, ParsedRelationship
from .sql_migration_risk import _DEFAULT_SCHEMAS
from .sql_migration_risk import _split as _split_sql

_SKIP_DIRS = frozenset(
    {
        "vendor", "node_modules", "storage", "bootstrap", "public", "dist", "build",
        "coverage", "tmp", "log", "logs", "__pycache__",
        "test", "tests", "Tests", "spec", "__tests__",
    }
)
#: ``parser.DEFAULT_EXCLUDES`` entries that only exist for Django migrations.
_MIGRATION_EXCLUDES = frozenset({"**/migrations/**"})
_LARAVEL_PACKAGES = ("laravel/framework", "illuminate/database", "laravel/lumen-framework")
_MAX_FILE = 2 * 1024 * 1024
_MIGRATION_TABLE = "migrations"


# ---------------------------------------------------------------------------
# Laravel's names: Str::snake, Str::plural (doctrine/inflector), getTable()
# ---------------------------------------------------------------------------

# doctrine/inflector 2.x, Rules/English: Uninflected::getPlural() and getDefault().
_UNINFLECTED = (
    "people", "trivia", r"\w+ware$", "media",
    r"\w+media", "advice", "aircraft", "amoyese", "art", "audio", "baggage", "bison", "borghese",
    "bream", "breeches", "britches", "buffalo", "butter", "cantus", "carp", "cattle", "chassis",
    "clippers", "clothing", "coal", "cod", "coitus", "compensation", "congoese", "contretemps",
    "coreopsis", "corps", "cotton", "data", "debris", "deer", "diabetes", "djinn", "education",
    "eland", "elk", "emoji", "equipment", "evidence", "faroese", "feedback", "fish", "flounder",
    "flour", "foochowese", "food", "furniture", "gallows", "genevese", "genoese", "gilbertese",
    "gold", "headquarters", "herpes", "hijinks", "homework", "hottentotese", "impatience",
    "information", "innings", "jackanapes", "jeans", "jedi", "kin", "kiplingese", "knowledge",
    "kongoese", "leather", "love", "lucchese", "luggage", "mackerel", "Maltese", "management",
    "metadata", "mews", "money", "moose", "mumps", "music", "nankingese", "news", "nexus",
    "niasese", "nutrition", "offspring", "oil", "patience", "pekingese", "piedmontese", "pincers",
    "pistoiese", "plankton", "pliers", "pokemon", "police", "polish", "portuguese", "proceedings",
    "progress", "rabies", "rain", "research", "rhinoceros", "rice", "salmon", "sand", "sarawakese",
    "scissors", "sea[- ]bass", "series", "shavese", "shears", "sheep", "siemens", "silk", "sms",
    "soap", "social media", "spam", "species", "staff", "sugar", "swine", "talent", "toothpaste",
    "traffic", "travel", "trousers", "trout", "tuna", "us", "vermontese", "vinegar", "weather",
    "wenchowese", "wheat", "whiting", "wildebeest", "wood", "wool", "yengeese",
)
# doctrine compiles these without /u: \w and the case folding are ASCII.
_UNINFLECTED_RE = re.compile("^(?:" + "|".join(_UNINFLECTED) + ")$", re.I | re.A)
# Inflectible::getIrregular(): whole words, matched in lower case.
_IRREGULAR = dict(
    pair.split(":")
    for pair in [
        "abuse:abuses", "alga:algae", "atlas:atlases", "avalanche:avalanches", "axis:axes",
        "axe:axes", "beef:beefs", "blouse:blouses", "brother:brothers", "brownie:brownies",
        "cache:caches", "cafe:cafes", "canvas:canvases", "cave:caves", "chateau:chateaux",
        "child:children", "cookie:cookies", "corpus:corpuses", "cow:cows", "criterion:criteria",
        "curriculum:curricula", "curve:curves", "demo:demos", "die:dice", "domino:dominoes",
        "echo:echoes", "emphasis:emphases", "epoch:epochs", "foe:foes", "foot:feet", "fungus:fungi",
        "ganglion:ganglions", "gas:gases", "genie:genies", "genus:genera", "goose:geese",
        "graffito:graffiti", "grave:graves", "hippopotamus:hippopotami", "hoax:hoaxes",
        "hoof:hoofs", "human:humans", "iris:irises", "larva:larvae", "leaf:leaves", "lens:lenses",
        "loaf:loaves", "man:men", "medium:media", "memorandum:memoranda", "money:monies",
        "mongoose:mongooses", "motto:mottoes", "move:moves", "mythos:mythoi", "neurosis:neuroses",
        "niche:niches", "niveau:niveaux", "nucleus:nuclei", "numen:numina", "nursery:nurseries",
        "oasis:oases", "occiput:occiputs", "octopus:octopuses", "opus:opuses", "ox:oxen",
        "passerby:passersby", "penis:penises", "person:people", "plateau:plateaux",
        "runner-up:runners-up", "safe:safes", "save:saves", "sex:sexes", "sieve:sieves",
        "soliloquy:soliloquies", "son-in-law:sons-in-law", "stadium:stadiums", "syllabus:syllabi",
        "testis:testes", "thief:thieves", "tooth:teeth", "tornado:tornadoes", "trilby:trilbys",
        "turf:turfs", "valve:valves", "volcano:volcanoes", "wave:waves", "zombie:zombies",
    ]
)
# Inflectible::getPlural(): the first pattern that matches is applied.
_PLURAL_RULES = [
    (re.compile(p, re.I | re.A), r)
    for p, r in (
        (r"(s)tatus$", r"\1\2tatuses"), (r"(quiz)$", r"\1zes"), (r"^(ox)$", r"\1\2en"),
        (r"([m|l])ouse$", r"\1ice"), (r"(matr|vert|ind)(ix|ex)$", r"\1ices"),
        (r"(x|ch|ss|sh)$", r"\1es"), (r"([^aeiouy]|qu)y$", r"\1ies"), (r"(hive|gulf)$", r"\1s"),
        (r"(?:([^f])fe|([lr])f)$", r"\1\2ves"), (r"sis$", "ses"), (r"([ti])um$", r"\1a"),
        (r"(tax)on$", r"\1a"), (r"(c)riterion$", r"\1riteria"), (r"(p)erson$", r"\1eople"),
        (r"(m)an$", r"\1en"), (r"(c)hild$", r"\1hildren"), (r"(f)oot$", r"\1eet"),
        (r"(buffal|her|potat|tomat|volcan)o$", r"\1\2oes"),
        (r"(alumn|bacill|cact|foc|fung|nucle|radi|stimul|syllab|termin|vir)us$", r"\1i"),
        (r"us$", "uses"), (r"(alias)$", r"\1es"), (r"(analys|ax|cris|test|thes)is$", r"\1es"),
        (r"s$", "s"), (r"^$", ""), (r"$", "s"),
    )
]
# Illuminate\Support\Pluralizer::$uncountable.
_LARAVEL_UNCOUNTABLE = frozenset({"recommended", "related"})


def _php_replace(m: re.Match[str], template: str) -> str:
    """``preg_replace`` replacement: ``\\N`` of a group that didn't take part,
    or doesn't exist, is empty."""

    def group(g: re.Match[str]) -> str:
        n = int(g.group(1))
        return (m.group(n) or "") if n <= (m.re.groups or 0) else ""

    return re.sub(r"\\([0-9])", group, template)


def _inflect_plural(word: str) -> str:
    """doctrine/inflector's ``pluralize`` with the English rules."""
    if word == "" or _UNINFLECTED_RE.match(word):
        return word
    lower = word.translate(_ASCII_LOWER)  # strtolower
    if lower in _IRREGULAR:
        to = _IRREGULAR[lower]
        return to[0].translate(_ASCII_UPPER) + to[1:] if lower[0] != word[0] else to
    for rx, template in _PLURAL_RULES:
        if rx.search(word):
            return rx.sub(lambda m, t=template: _php_replace(m, t), word)  # type: ignore[misc]
    return word


def _ucfirst(s: str) -> str:
    """``Str::ucfirst`` (multibyte)."""
    return s[:1].upper() + s[1:]


_ASCII_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _php_ucfirst(s: str) -> str:
    """PHP's ``ucfirst``: only an ASCII letter changes."""
    return s[:1].translate(_ASCII_UPPER) + s[1:]


def _php_ucwords(s: str) -> str:
    """PHP's ``ucwords``, with its default delimiters."""
    return "".join(c.translate(_ASCII_UPPER) if i == 0 or s[i - 1] in " \t\r\n\f\v" else c
                   for i, c in enumerate(s))


def plural(value: str) -> str:
    """``Str::plural`` (``Pluralizer::plural`` with a count of 2)."""
    if value.translate(_ASCII_LOWER) in _LARAVEL_UNCOUNTABLE or not re.search(r"[A-Za-z0-9\u0080-\uffff]$", value):
        return value
    out = _inflect_plural(value)
    # Pluralizer::matchCase
    # mb_strtolower, mb_strtoupper, ucfirst, ucwords
    for fn in (str.lower, str.upper, _php_ucfirst, _php_ucwords):
        if fn(value) == value:
            return fn(out)
    return out


def plural_studly(value: str) -> str:
    """``Str::pluralStudly``: only the last word of ``UserProfile`` is made plural."""
    parts = re.split(r"(.)(?=[A-Z])", value)
    last = parts.pop()
    return "".join(parts) + plural(last)


def snake(value: str) -> str:
    """``Str::snake``."""
    if re.fullmatch("[a-z]+", value):  # ctype_lower
        return value
    # preg_replace('/\s+/u', '', ucwords($value)): Unicode spaces, as /u reads them.
    value = re.sub(r"\s+", "", _php_ucwords(value))
    return re.sub(r"(.)(?=[A-Z])", r"\1_", value).lower()


def class_basename(name: str) -> str:
    return name.rsplit("\\", 1)[-1]


def default_table(class_name: str) -> str:
    """``Model::getTable()`` without ``$table``: the class name in snake case,
    its last word plural (``UserProfile`` → ``user_profiles``)."""
    return snake(plural_studly(class_basename(class_name)))


# ---------------------------------------------------------------------------
# PHP: tokens
# ---------------------------------------------------------------------------


@dataclass
class _Tok:
    kind: str
    """``name``, ``var``, ``str``, ``istr`` (interpolated), ``num``, ``op`` or ``eof``."""
    value: Any
    line: int
    start: int
    end: int


_IDENT = r"[A-Za-z_\x80-\U0010ffff][0-9A-Za-z_\x80-\U0010ffff]*"
#: A character of a PHP name, and PHP's whitespace: the lexer's, not Unicode's.
_PHP_W = r"[0-9A-Za-z_\x80-\U0010ffff]"
_PHP_S = r"[ \t\n\r]"
_NAME_RE = re.compile(rf"\\?{_IDENT}(?:\\{_IDENT})*")
_VAR_RE = re.compile(rf"\${_IDENT}")
_NUM_RE = re.compile(
    r"0[xX][0-9a-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+|(?:[0-9][0-9_]*(?:\.[0-9][0-9_]*)?|\.[0-9][0-9_]*)(?:[eE][+-]?[0-9]+)?"
)
_OPS = (
    "===", "!==", "<=>", "**=", "...", "??=", "?->", "<<=", ">>=",
    "->", "=>", "::", "==", "!=", "<>", "<=", ">=", "&&", "||", "??", "++", "--",
    "+=", "-=", "*=", "/=", ".=", "%=", "|=", "&=", "^=", "<<", ">>", "**",
)
_HEREDOC_RE = re.compile(r"<<<[ \t]*([\"']?)(" + _IDENT + r")\1\r?\n")
_SIMPLE_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "v": "\v", "e": "\x1b", "f": "\f",
                   "\\": "\\", "$": "$", '"': '"'}


class _LexError(Exception):
    pass


# Matched at a position in the string, never on a copy of its tail.
_OCTAL_ESCAPE_RE = re.compile(r"[0-7]{1,3}")
_HEX_ESCAPE_RE = re.compile(r"x([0-9A-Fa-f]{1,2})")
_UNICODE_ESCAPE_RE = re.compile(r"u\{([0-9A-Fa-f]+)\}")
_BRACED_VAR_RE = re.compile(r"\$\{(" + _IDENT + r")\}")
_SIMPLE_VAR_RE = re.compile(r"\$" + _IDENT + r"(?:->" + _IDENT + r"|\[(?:-?[0-9]+|\$?" + _IDENT + r")\])?")


def _interpolated(body: str, quote: str) -> list[Any]:
    """Parts of a ``"..."`` string or heredoc: text, and the PHP source of
    each ``$var`` / ``{$expr}`` in it, as ``("expr", source)``."""
    parts: list[Any] = []
    buf: list[str] = []
    i, n = 0, len(body)
    while i < n:
        c = body[i]
        if c == "\\" and i + 1 < n:
            d = body[i + 1]
            if d in _SIMPLE_ESCAPES and (d != '"' or quote == '"'):
                buf.append(_SIMPLE_ESCAPES[d])
                i += 2
                continue
            m = _OCTAL_ESCAPE_RE.match(body, i + 1)
            if m:
                buf.append(chr(int(m.group(0), 8) & 0xFF))
                i += 1 + len(m.group(0))
                continue
            m = _HEX_ESCAPE_RE.match(body, i + 1)
            if m:
                buf.append(chr(int(m.group(1), 16)))
                i += 1 + len(m.group(0))
                continue
            m = _UNICODE_ESCAPE_RE.match(body, i + 1)
            if m:
                buf.append(chr(int(m.group(1), 16)))
                i += 1 + len(m.group(0))
                continue
            buf.append(c)
            i += 1
            continue
        if c == "{" and body.startswith("{$", i):
            depth, j = 0, i
            while j < n:
                if body[j] == "{":
                    depth += 1
                elif body[j] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if buf:
                parts.append("".join(buf))
                buf = []
            parts.append(("expr", body[i + 1:j]))
            i = j + 1
            continue
        if c == "$":
            m = _BRACED_VAR_RE.match(body, i)
            if m:
                if buf:
                    parts.append("".join(buf))
                    buf = []
                parts.append(("expr", "$" + m.group(1)))
                i += len(m.group(0))
                continue
            m = _SIMPLE_VAR_RE.match(body, i)
            if m:
                src = m.group(0)
                # "$row[key]" reads the key as a string.
                src = re.sub(r"\[(" + _IDENT + r")\]$", r"['\1']", src)
                if buf:
                    parts.append("".join(buf))
                    buf = []
                parts.append(("expr", src))
                i += len(m.group(0))
                continue
        buf.append(c)
        i += 1
    if buf:
        parts.append("".join(buf))
    return parts


_INT_MIN, _INT_MAX = -(2 ** 63), 2 ** 63 - 1


def _php_int(v: int) -> int | float:
    """An integer as PHP keeps it: past 64 bits it is a float, and past
    the float range INF."""
    if _INT_MIN <= v <= _INT_MAX:
        return v
    try:
        return float(v)
    except OverflowError:
        return math.inf if v > 0 else -math.inf


_NUMERIC_PREFIX = re.compile(r"[ \t\n\r\v\f]*([+-]?)(?:([0-9]+)(\.[0-9]*)?|(\.[0-9]+))([eE][+-]?[0-9]+)?")


def _wrap_int(v: float) -> int:
    """``(int)`` of a float, as PHP 8 on 64 bits: truncated, then taken
    modulo 2**64; not a number or infinite is 0."""
    if not math.isfinite(v):
        return 0
    n = int(v) % 2 ** 64
    return n - 2 ** 64 if n > _INT_MAX else n


def _php_float(v: float, export: bool) -> str:
    """A float as PHP writes it: ``var_export`` (the shortest form that
    reads back) when ``export``, else ``(string)`` (14 digits)."""
    if math.isnan(v):
        return "NAN"
    if math.isinf(v):
        return "INF" if v > 0 else "-INF"
    sign = "-" if math.copysign(1.0, v) < 0 else ""
    if v == 0:
        return sign + ("0.0" if export else "0")
    t = Decimal(repr(abs(v)) if export else format(abs(v), ".13e")).as_tuple()
    digits = "".join(map(str, t.digits))
    decpt = len(digits) + int(t.exponent)
    digits = digits.rstrip("0") or "0"
    ndigit = 17 if export else 14
    if decpt > ndigit or decpt < -3:
        e = decpt - 1
        out = f"{digits[0]}.{digits[1:] or '0'}E{'+' if e >= 0 else '-'}{abs(e)}"
    elif decpt <= 0:
        out = "0." + "0" * -decpt + digits
    elif len(digits) <= decpt:
        out = digits + "0" * (decpt - len(digits))
    else:
        out = digits[:decpt] + "." + digits[decpt:]
    if export and "." not in out:
        out += ".0"
    return sign + out


def _number(text: str) -> Any:
    raw = text.replace("_", "")
    try:
        if re.fullmatch(r"0[xX][0-9a-fA-F]+", raw):
            return _php_int(int(raw, 16))
        if re.fullmatch(r"0[bB][01]+", raw):
            return _php_int(int(raw, 2))
        if re.fullmatch(r"0[0-7]+", raw):
            return _php_int(int(raw, 8))
        if re.fullmatch(r"0[oO][0-7]+", raw):
            # PHP 8.1's explicit octal prefix.
            return _php_int(int(raw[2:], 8))
        if re.fullmatch(r"[0-9]+", raw):
            # Past int64 a decimal literal is a float; read as one, so
            # thousands of digits never reach int() (Python caps it).
            return _php_int(int(raw)) if len(raw.lstrip("0")) <= 19 else float(raw)
        return float(raw)
    except ValueError:
        return 0


def _lex(text: str) -> list[_Tok]:
    """The tokens of the PHP code in ``text`` (inside ``<?php ... ?>``)."""
    toks: list[_Tok] = []
    n = len(text)
    i = 0
    line = 0

    def add(kind: str, value: Any, start: int, end: int, at: int) -> None:
        toks.append(_Tok(kind, value, at, start, end))

    while i < n:
        open_at = text.find("<?php", i)
        if open_at < 0:
            break
        line += text.count("\n", i, open_at)
        i = open_at + 5
        while i < n:
            c = text[i]
            if c == "\n":
                line += 1
                i += 1
                continue
            if c in " \t\r\f\v":
                i += 1
                continue
            if c == "?" and text.startswith("?>", i):
                i += 2
                break
            if c == "#" and text.startswith("#[", i):
                depth, j = 0, i + 1
                while j < n:
                    if text[j] == "[":
                        depth += 1
                    elif text[j] == "]":
                        depth -= 1
                        if depth == 0:
                            break
                    j += 1
                line += text.count("\n", i, j)
                i = j + 1
                continue
            if c == "#" or (c == "/" and text.startswith("//", i)):
                j = text.find("\n", i)
                j = n if j < 0 else j
                close = text.find("?>", i, j)
                i = close if close >= 0 else j
                continue
            if c == "/" and text.startswith("/*", i):
                j = text.find("*/", i + 2)
                j = n if j < 0 else j + 2
                line += text.count("\n", i, j)
                i = j
                continue
            if c == "'":
                buf: list[str] = []
                j = i + 1
                while j < n and text[j] != "'":
                    if text[j] == "\\" and j + 1 < n and text[j + 1] in "\\'":
                        buf.append(text[j + 1])
                        j += 2
                        continue
                    buf.append(text[j])
                    j += 1
                add("str", "".join(buf), i, j + 1, line)
                line += text.count("\n", i, j)
                i = j + 1
                continue
            if c in "\"`":
                j = i + 1
                while j < n and text[j] != c:
                    j += 2 if text[j] == "\\" else 1
                parts = _interpolated(text[i + 1:j], c)
                if all(isinstance(p, str) for p in parts):
                    add("str", "".join(parts), i, j + 1, line)
                else:
                    add("istr", parts, i, j + 1, line)
                line += text.count("\n", i, j)
                i = j + 1
                continue
            if c == "<" and text.startswith("<<<", i):
                m = _HEREDOC_RE.match(text, i)
                if m:
                    label = m.group(2)
                    closing = re.compile(r"^([ \t]*)" + re.escape(label) + r"(?![0-9A-Za-z_\x80-\U0010ffff])",
                                         re.M).search(text, m.end())
                    end = closing.start() if closing else n
                    body = text[m.end():end]
                    if closing and closing.group(1):
                        indent = closing.group(1)
                        body = "\n".join(
                            ln[len(indent):] if ln.startswith(indent) else ln.lstrip(" \t")
                            for ln in body.split("\n")
                        )
                    body = body[:-1] if body.endswith("\n") else body
                    body = body[:-1] if body.endswith("\r") else body
                    after = closing.end() if closing else n
                    if m.group(1) == "'":
                        add("str", body, i, after, line)
                    else:
                        parts = _interpolated(body, "")
                        if all(isinstance(p, str) for p in parts):
                            add("str", "".join(parts), i, after, line)
                        else:
                            add("istr", parts, i, after, line)
                    line += text.count("\n", i, after)
                    i = after
                    continue
            if c == "$":
                m = _VAR_RE.match(text, i)
                if m:
                    add("var", m.group(0)[1:], i, m.end(), line)
                    i = m.end()
                    continue
            if "0" <= c <= "9" or (c == "." and i + 1 < n and "0" <= text[i + 1] <= "9"):
                m = _NUM_RE.match(text, i)
                if m:
                    add("num", _number(m.group(0)), i, m.end(), line)
                    i = m.end()
                    continue
            if c.isalpha() or c == "_" or c == "\\" or ord(c) >= 0x80:
                m = _NAME_RE.match(text, i)
                if m:
                    add("name", m.group(0), i, m.end(), line)
                    i = m.end()
                    continue
            for op in _OPS:
                if text.startswith(op, i):
                    add("op", op, i, i + len(op), line)
                    i += len(op)
                    break
            else:
                add("op", c, i, i + 1, line)
                i += 1
    toks.append(_Tok("eof", None, line, n, n))
    return toks


# ---------------------------------------------------------------------------
# PHP: syntax tree
# ---------------------------------------------------------------------------


class _N:
    """A node: ``k`` is the kind, ``a`` its parts, ``line`` its first line."""

    __slots__ = ("a", "end", "k", "line", "start")

    def __init__(self, k: str, line: int, *a: Any) -> None:
        self.k = k
        self.line = line
        self.a = a
        self.start = 0
        self.end = 0

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"_N({self.k}, {self.a!r})"


@dataclass
class _Param:
    name: str
    default: _N | None = None
    variadic: bool = False
    byref: bool = False


@dataclass
class _Method:
    name: str
    params: list[_Param]
    body: list[_N] | None
    line: int
    static: bool = False


@dataclass
class _Class:
    name: str
    fqn: str
    kind: str
    """``class``, ``trait``, ``interface`` or ``enum``."""
    extends: str | None
    line: int
    file: _PhpFile
    abstract: bool = False
    traits: list[str] = field(default_factory=list)
    consts: dict[str, _N] = field(default_factory=dict)
    props: dict[str, _N | None] = field(default_factory=dict)
    methods: dict[str, _Method] = field(default_factory=dict)


@dataclass
class _PhpFile:
    path: Path
    text: str
    namespace: str = ""
    uses: dict[str, str] = field(default_factory=dict)
    classes: list[_Class] = field(default_factory=list)
    stmts: list[_N] = field(default_factory=list)


class _ParseError(Exception):
    pass


_CASTS = frozenset({"int", "integer", "bool", "boolean", "float", "double", "real", "string",
                    "array", "object", "unset", "binary"})
_ASSIGN = frozenset({"=", "+=", "-=", "*=", "/=", ".=", "%=", "**=", "??=", "|=", "&=", "^=",
                     "<<=", ">>="})
# Binding powers (left, right) of the binary operators, PHP 8 precedence.
_BINARY = {
    "or": (1, 2), "xor": (1, 2), "and": (1, 2),
    "??": (5, 5), "||": (6, 7), "&&": (8, 9), "|": (10, 11), "^": (12, 13), "&": (14, 15),
    "==": (16, 17), "!=": (16, 17), "===": (16, 17), "!==": (16, 17), "<>": (16, 17), "<=>": (16, 17),
    "<": (18, 19), "<=": (18, 19), ">": (18, 19), ">=": (18, 19),
    "<<": (20, 21), ">>": (20, 21), ".": (22, 23), "+": (24, 25), "-": (24, 25),
    "*": (26, 27), "/": (26, 27), "%": (26, 27), "instanceof": (28, 29), "**": (31, 30),
}
_UNARY_BP = 29
_MODIFIERS = frozenset({"public", "protected", "private", "static", "abstract", "final", "var",
                        "readonly"})
_MAGIC = frozenset({"__dir__", "__file__", "__class__", "__line__", "__namespace__",
                    "__function__", "__method__"})


class _Parser:
    def __init__(self, f: _PhpFile, toks: list[_Tok]) -> None:
        self.f = f
        self.t = toks
        self.i = 0

    # -- helpers -------------------------------------------------------------

    def peek(self, k: int = 0) -> _Tok:
        j = min(self.i + k, len(self.t) - 1)
        return self.t[j]

    def next(self) -> _Tok:
        tok = self.t[self.i]
        if tok.kind != "eof":
            self.i += 1
        return tok

    def at(self, value: str, k: int = 0) -> bool:
        tok = self.peek(k)
        if tok.kind == "op":
            return bool(tok.value == value)
        return tok.kind == "name" and str(tok.value).lower() == value

    def accept(self, value: str) -> bool:
        if self.at(value):
            self.i += 1
            return True
        return False

    def expect(self, value: str) -> _Tok:
        if not self.at(value):
            raise _ParseError(f"expected {value!r} at line {self.peek().line + 1}, got {self.peek().value!r}")
        return self.next()

    def node(self, k: str, tok: _Tok, *a: Any) -> _N:
        n = _N(k, tok.line, *a)
        n.start = tok.start
        n.end = self.t[self.i - 1].end if self.i > 0 else tok.end
        return n

    def resolve(self, name: str) -> str:
        """A class name as PHP resolves it in this file."""
        if name.startswith("\\"):
            return name[1:]
        lower = name.lower()
        if lower in ("self", "static", "parent"):
            return lower
        head, _, rest = name.partition("\\")
        if head.lower() in self.f.uses:
            full = self.f.uses[head.lower()]
            return f"{full}\\{rest}" if rest else full
        if lower.startswith("namespace\\"):
            name = name[10:]
        return f"{self.f.namespace}\\{name}" if self.f.namespace else name

    def skip_balanced(self) -> None:
        """Skip one ``(...)``, ``[...]`` or ``{...}`` group."""
        pairs = {"(": ")", "[": "]", "{": "}"}
        if self.peek().kind != "op" or self.peek().value not in pairs:
            raise _ParseError(f"expected a group at line {self.peek().line + 1}")
        stack = [pairs[self.next().value]]
        while stack:
            tok = self.next()
            if tok.kind == "eof":
                return
            if tok.kind == "op" and tok.value in pairs:
                stack.append(pairs[tok.value])
            elif tok.kind == "op" and tok.value == stack[-1]:
                stack.pop()

    def recover(self) -> None:
        """After a syntax this reader doesn't know: skip to the end of the
        statement, or to the ``}`` that closes the block (left for it)."""
        depth = 0
        while True:
            tok = self.peek()
            if tok.kind == "eof":
                return
            if tok.kind == "op":
                if tok.value in "([{" and len(tok.value) == 1:
                    depth += 1
                elif tok.value in ")]}" and len(tok.value) == 1:
                    if depth == 0:
                        if tok.value == "}":
                            return
                    else:
                        depth -= 1
                        if depth == 0 and tok.value == "}":
                            self.next()
                            if not self.at(";") and not self.at(")") and not self.at(","):
                                return
                            continue
                elif tok.value == ";" and depth == 0:
                    self.next()
                    return
            self.next()

    # -- file and statements --------------------------------------------------

    def file(self) -> None:
        while self.peek().kind != "eof":
            if self.at("}"):
                self.next()
                continue
            s = self.statement()
            if s is not None:
                self.f.stmts.append(s)

    def block(self) -> list[_N]:
        """A ``{ ... }`` block or a single statement."""
        if self.at("{"):
            self.next()
            out: list[_N] = []
            while not self.at("}") and self.peek().kind != "eof":
                s = self.statement()
                if s is not None:
                    out.append(s)
            self.accept("}")
            return out
        if self.at(":"):
            # The alternative syntax (``if (...): ... endif;``) is rare in
            # migrations; its body is skipped.
            raise _ParseError("alternative syntax")
        s = self.statement()
        return [s] if s is not None else []

    def statement(self) -> _N | None:
        start = self.i
        try:
            s = self._statement()
        except (_ParseError, RecursionError):
            if self.i == start:
                self.next()
            self.recover()
            return None
        if self.i == start:
            # Never stall the loop reading statements.
            self.next()
        return s

    def _statement(self) -> _N | None:
        tok = self.peek()
        if tok.kind == "op":
            if tok.value == "{":
                return _N("block", tok.line, self.block())
            if tok.value == ";":
                self.next()
                return None
        if tok.kind == "name":
            word = str(tok.value).lower()
            nxt = self.peek(1)
            keyword_call = nxt.kind == "op" and nxt.value in ("::", "->", "(")
            if word == "if":
                return self.if_stmt()
            if word == "foreach":
                self.next()
                self.expect("(")
                subject = self.expr()
                self.expect("as")
                first = self.expr()
                key = None
                value = first
                if self.accept("=>"):
                    key = first
                    value = self.expr()
                self.expect(")")
                body = self.block()
                return _N("foreach", tok.line, subject, key, value, body)
            if word in ("for", "while"):
                self.next()
                self.skip_balanced()
                if self.at(";"):
                    self.next()
                    return None
                self.block()
                return _N("loop", tok.line)
            if word == "do":
                self.next()
                self.block()
                self.expect("while")
                self.skip_balanced()
                self.accept(";")
                return _N("loop", tok.line)
            if word == "switch":
                return self.switch_stmt()
            if word == "try":
                self.next()
                body = self.block()
                catches = []
                final = None
                while self.at("catch"):
                    self.next()
                    self.skip_balanced()
                    catches.append(self.block())
                if self.accept("finally"):
                    final = self.block()
                return _N("try", tok.line, body, catches, final)
            if word == "return":
                self.next()
                returned = None if self.at(";") else self.expr()
                self.end_statement()
                return _N("return", tok.line, returned)
            if word in ("break", "continue"):
                self.next()
                if self.peek().kind == "num":
                    self.next()
                self.end_statement()
                return _N(word, tok.line)
            if word in ("echo", "print"):
                self.next()
                self.expr()
                while self.accept(","):
                    self.expr()
                self.end_statement()
                return None
            if word == "global":
                self.recover()
                return None
            if word == "static" and self.peek(1).kind == "var":
                self.next()
                out = []
                while True:
                    var = self.next()
                    value = self.expr() if self.accept("=") else _N("lit", var.line, None)
                    out.append((var.value, value))
                    if not self.accept(","):
                        break
                self.end_statement()
                return _N("staticvar", tok.line, out)
            if word == "function" and self.peek(1).kind == "name":
                self.next()
                name = self.next().value
                params = self.params()
                self.return_type()
                body = self.block()
                return _N("func", tok.line, name, params, body)
            if word == "namespace" and not keyword_call:
                self.next()
                name = ""
                if self.peek().kind == "name":
                    name = self.next().value
                self.f.namespace = name.lstrip("\\")
                if self.at("{"):
                    self.next()
                    return None
                self.end_statement()
                return None
            if word == "use" and not keyword_call:
                self.use_stmt()
                return None
            if word == "declare" and nxt.kind == "op" and nxt.value == "(":
                self.next()
                self.skip_balanced()
                self.accept(";")
                return None
            if word in ("abstract", "final", "readonly", "class", "interface", "trait", "enum") and not keyword_call:
                # ``enum`` and ``readonly`` are names elsewhere; a declaration
                # has a name after the keyword(s).
                j = 0
                abstract = False
                while self.peek(j).kind == "name" and str(self.peek(j).value).lower() in ("abstract", "final", "readonly"):
                    abstract = abstract or str(self.peek(j).value).lower() == "abstract"
                    j += 1
                kind_tok = self.peek(j)
                if kind_tok.kind == "name" and str(kind_tok.value).lower() in ("class", "interface", "trait", "enum") \
                        and self.peek(j + 1).kind == "name":
                    for _ in range(j):
                        self.next()
                    cls = self.class_decl(abstract)
                    self.f.classes.append(cls)
                    return _N("class", tok.line, cls)
            if word == "const" and not keyword_call:
                self.recover()
                return None
            if word == "throw":
                self.next()
                self.expr()
                self.end_statement()
                return None
        value = self.expr()
        self.end_statement()
        return _N("expr", tok.line, value)

    def end_statement(self) -> None:
        if not self.accept(";") and not self.at("}") and self.peek().kind != "eof":
            raise _ParseError(f"expected ';' at line {self.peek().line + 1}")

    def use_stmt(self) -> None:
        self.next()
        if self.peek().kind == "name" and str(self.peek().value).lower() in ("function", "const"):
            self.recover()
            return
        while True:
            name = str(self.next().value).lstrip("\\")
            if self.at("\\") and self.at("{", 1):
                self.next()
                self.next()
                while not self.at("}") and self.peek().kind != "eof":
                    if self.peek().kind == "name" and str(self.peek().value).lower() in ("function", "const"):
                        self.next()
                    inner = str(self.next().value)
                    alias = class_basename(inner)
                    if self.accept("as"):
                        alias = str(self.next().value)
                    self.f.uses[alias.lower()] = f"{name}\\{inner}"
                    if not self.accept(","):
                        break
                self.accept("}")
            else:
                alias = class_basename(name)
                if self.accept("as"):
                    alias = str(self.next().value)
                self.f.uses[alias.lower()] = name
            if not self.accept(","):
                break
        self.end_statement()

    def if_stmt(self) -> _N:
        tok = self.next()
        self.expect("(")
        cond = self.expr()
        self.expect(")")
        branches = [(cond, self.block())]
        other: list[_N] | None = None
        while True:
            if self.at("elseif"):
                self.next()
                self.expect("(")
                c = self.expr()
                self.expect(")")
                branches.append((c, self.block()))
            elif self.at("else") and self.at("if", 1):
                self.next()
                self.next()
                self.expect("(")
                c = self.expr()
                self.expect(")")
                branches.append((c, self.block()))
            elif self.at("else"):
                self.next()
                other = self.block()
                break
            else:
                break
        return _N("if", tok.line, branches, other)

    def switch_stmt(self) -> _N:
        tok = self.next()
        self.expect("(")
        subject = self.expr()
        self.expect(")")
        self.expect("{")
        cases: list[tuple[_N | None, list[_N]]] = []
        while not self.at("}") and self.peek().kind != "eof":
            if self.accept("case"):
                value: _N | None = self.expr()
            else:
                self.expect("default")
                value = None
            if not self.accept(":"):
                self.expect(";")
            body: list[_N] = []
            while not (self.at("case") or self.at("default") or self.at("}")) and self.peek().kind != "eof":
                s = self.statement()
                if s is not None:
                    body.append(s)
            cases.append((value, body))
        self.accept("}")
        return _N("switch", tok.line, subject, cases)

    # -- classes ---------------------------------------------------------------

    def class_decl(self, abstract: bool) -> _Class:
        kind_tok = self.next()
        name_tok = self.next()
        name = str(name_tok.value)
        cls = _Class(
            name=name,
            fqn=f"{self.f.namespace}\\{name}" if self.f.namespace else name,
            kind=str(kind_tok.value).lower(),
            extends=None,
            line=kind_tok.line,
            file=self.f,
            abstract=abstract or str(kind_tok.value).lower() != "class",
        )
        if cls.kind == "enum" and self.accept(":"):
            self.next()
        if self.accept("extends"):
            cls.extends = self.resolve(str(self.next().value))
            while self.accept(","):
                self.next()
        if self.accept("implements"):
            self.next()
            while self.accept(","):
                self.next()
        self.class_body(cls)
        return cls

    def class_body(self, cls: _Class) -> None:
        self.expect("{")
        while not self.at("}") and self.peek().kind != "eof":
            start = self.i
            try:
                self.member(cls)
            except (_ParseError, RecursionError):
                if self.i == start:
                    self.next()
                self.recover()
            if self.i == start:
                self.next()
        self.accept("}")

    def member(self, cls: _Class) -> None:
        if self.accept(";"):
            return
        if self.at("use"):
            self.next()
            while True:
                cls.traits.append(self.resolve(str(self.next().value)))
                if not self.accept(","):
                    break
            if self.at("{"):
                self.skip_balanced()
            else:
                self.end_statement()
            return
        if self.at("case"):
            self.recover()
            return
        static = False
        while self.peek().kind == "name" and str(self.peek().value).lower() in _MODIFIERS:
            if str(self.next().value).lower() == "static":
                static = True
        if self.accept("const"):
            # ``const string NAME = ...`` (PHP 8.3) has a type first.
            while True:
                if self.peek(1).kind == "name":
                    self.next()
                const = str(self.next().value)
                self.expect("=")
                cls.consts[const] = self.expr()
                if not self.accept(","):
                    break
            self.end_statement()
            return
        if self.accept("function"):
            self.accept("&")
            name = str(self.next().value)
            params = self.params()
            self.return_type()
            body: list[_N] | None = None
            if self.at("{"):
                body = self.block()
            else:
                self.end_statement()
            cls.methods[name.lower()] = _Method(name, params, body, self.peek().line, static)
            return
        # A property: an optional type, then ``$name [= value]`` (several with commas).
        while self.peek().kind != "var" and not self.at(";") and self.peek().kind != "eof":
            if self.at("{"):
                raise _ParseError("unexpected block")
            self.next()
        while self.peek().kind == "var":
            prop = str(self.next().value)
            cls.props[prop] = self.expr() if self.accept("=") else None
            if self.at("{"):
                # A property hook (PHP 8.4).
                self.skip_balanced()
                return
            if not self.accept(","):
                break
        self.end_statement()

    def params(self) -> list[_Param]:
        self.expect("(")
        out: list[_Param] = []
        while not self.at(")") and self.peek().kind != "eof":
            variadic = byref = False
            while self.peek().kind != "var" and not self.at(")") and self.peek().kind != "eof":
                if self.at("..."):
                    variadic = True
                if self.at("&") and (self.peek(1).kind == "var" or self.at("...", 1)):
                    byref = True
                self.next()
            if self.peek().kind != "var":
                break
            name = str(self.next().value)
            default = self.expr() if self.accept("=") else None
            out.append(_Param(name, default, variadic, byref))
            if not self.accept(","):
                break
        self.expect(")")
        return out

    def return_type(self) -> None:
        if self.accept(":"):
            while not self.at("{") and not self.at(";") and not self.at("=>") and self.peek().kind != "eof":
                if self.at("("):
                    self.skip_balanced()
                    continue
                self.next()

    # -- expressions -----------------------------------------------------------

    def expr(self, min_bp: int = 0) -> _N:
        left = self.prefix()
        while True:
            tok = self.peek()
            if tok.kind == "op":
                op = str(tok.value)
            elif tok.kind == "name" and str(tok.value).lower() in ("and", "or", "xor", "instanceof"):
                op = str(tok.value).lower()
            else:
                break
            if op in _ASSIGN:
                if min_bp > 3:
                    break
                self.next()
                byref = op == "=" and self.accept("&")
                value = self.expr(3)
                if byref and left.k == "var" and value.k == "var":
                    left = self.node("assignref", tok, left, value)
                else:
                    left = self.node("assign", tok, op, left, value)
                continue
            if op == "?":
                if min_bp > 4:
                    break
                self.next()
                if self.accept(":"):
                    other = self.expr(5)
                    left = self.node("tern", tok, left, None, other)
                    continue
                middle = self.expr(0)
                self.expect(":")
                other = self.expr(5)
                left = self.node("tern", tok, left, middle, other)
                continue
            if op not in _BINARY:
                break
            lbp, rbp = _BINARY[op]
            if lbp < min_bp:
                break
            self.next()
            right = self.prefix() if op == "instanceof" else self.expr(rbp)
            left = self.node("bin", tok, op, left, right)
        return left

    def args(self) -> list[tuple[str | None, _N, bool]]:
        self.expect("(")
        out: list[tuple[str | None, _N, bool]] = []
        while not self.at(")") and self.peek().kind != "eof":
            if self.at("...") and self.at(")", 1):
                # First-class callable syntax: ``strlen(...)``.
                self.next()
                out.append((None, _N("unknown", self.peek().line), False))
                break
            spread = self.accept("...")
            name = None
            if self.peek().kind == "name" and self.at(":", 1) and not self.at("::", 1):
                name = str(self.next().value)
                self.next()
            out.append((name, self.expr(), spread))
            if not self.accept(","):
                break
        self.expect(")")
        return out

    def array_items(self, close: str) -> list[tuple[_N | None, _N | None, bool]]:
        out: list[tuple[_N | None, _N | None, bool]] = []
        while not self.at(close) and self.peek().kind != "eof":
            if self.at(","):
                self.next()
                out.append((None, None, False))
                continue
            spread = self.accept("...")
            self.accept("&")
            value = self.expr()
            key = None
            if self.accept("=>"):
                self.accept("&")
                key, value = value, self.expr()
            out.append((key, value, spread))
            if not self.accept(","):
                break
        self.expect(close)
        return out

    def closure(self, tok: _Tok) -> _N:
        static = False
        if self.at("static"):
            self.next()
            static = True
        word = str(self.next().value).lower()
        self.accept("&")
        params = self.params()
        if word == "fn":
            self.return_type()
            self.expect("=>")
            body = self.expr(3)
            return self.node("arrow", tok, params, body)
        uses: list[str] = []
        if self.accept("use"):
            self.expect("(")
            while not self.at(")") and self.peek().kind != "eof":
                # A name captured by reference keeps its "&".
                byref = self.accept("&")
                uses.append(("&" if byref else "") + str(self.next().value))
                if not self.accept(","):
                    break
            self.expect(")")
        self.return_type()
        body_stmts = self.block()
        return self.node("closure", tok, params, uses, body_stmts, static)

    def prefix(self) -> _N:
        tok = self.peek()
        if tok.kind == "op":
            v = tok.value
            if v in ("!", "-", "+", "~", "@", "&"):
                self.next()
                operand = self.expr(_UNARY_BP)
                return self.node("un", tok, v, operand)
            if v in ("++", "--"):
                self.next()
                return self.node("un", tok, v, self.expr(_UNARY_BP))
            if v == "(":
                if self.peek(1).kind == "name" and str(self.peek(1).value).lower() in _CASTS and self.at(")", 2):
                    self.next()
                    cast = str(self.next().value).lower()
                    self.next()
                    return self.node("cast", tok, cast, self.expr(_UNARY_BP))
                self.next()
                inner = self.expr()
                self.expect(")")
                return self.postfix(inner)
            if v == "[":
                self.next()
                items = self.array_items("]")
                return self.postfix(self.node("arr", tok, items))
            raise _ParseError(f"unexpected {v!r} at line {tok.line + 1}")
        if tok.kind == "str":
            self.next()
            return self.postfix(self.node("lit", tok, tok.value))
        if tok.kind == "istr":
            self.next()
            parts: list[Any] = []
            for p in tok.value:
                if isinstance(p, str):
                    parts.append(p)
                else:
                    parts.append(_parse_expr_source(self.f, p[1], tok.line))
            return self.node("istr", tok, parts)
        if tok.kind == "num":
            self.next()
            return self.node("lit", tok, tok.value)
        if tok.kind == "var":
            self.next()
            return self.postfix(self.node("var", tok, tok.value))
        if tok.kind != "name":
            raise _ParseError(f"unexpected end at line {tok.line + 1}")
        word = str(tok.value)
        lower = word.lower()
        nxt = self.peek(1)
        if lower in ("true", "false", "null") and not (nxt.kind == "op" and nxt.value in ("(", "::")):
            self.next()
            return self.node("lit", tok, {"true": True, "false": False, "null": None}[lower])
        if lower in ("array", "list") and nxt.kind == "op" and nxt.value == "(":
            self.next()
            self.next()
            items = self.array_items(")")
            return self.postfix(self.node("arr", tok, items))
        if lower == "new":
            self.next()
            return self.postfix(self.new_expr(tok))
        if lower in ("function", "fn"):
            return self.postfix(self.closure(tok))
        if lower == "static" and self.peek(1).kind == "name" and str(self.peek(1).value).lower() in ("function", "fn"):
            return self.postfix(self.closure(tok))
        if lower in ("isset", "empty") and nxt.kind == "op" and nxt.value == "(":
            self.next()
            args = self.args()
            return self.node(lower, tok, [a[1] for a in args])
        if lower in ("clone", "print", "yield", "throw", "include", "include_once", "require", "require_once"):
            self.next()
            if lower == "yield" and (self.at(";") or self.at(")")):
                return self.node("unknown", tok)
            operand = self.expr(_UNARY_BP if lower == "clone" else 3)
            if lower in ("include", "include_once", "require", "require_once"):
                return self.node("include", tok, operand)
            return self.node("unknown", tok, operand)
        if lower in ("exit", "die"):
            self.next()
            if self.at("("):
                self.args()
            return self.node("unknown", tok)
        if lower == "match" and nxt.kind == "op" and nxt.value == "(":
            self.next()
            self.expect("(")
            subject = self.expr()
            self.expect(")")
            self.expect("{")
            arms: list[tuple[list[_N] | None, _N]] = []
            while not self.at("}") and self.peek().kind != "eof":
                conds: list[_N] | None
                if self.accept("default"):
                    conds = None
                else:
                    conds = [self.expr()]
                    while self.accept(","):
                        if self.at("=>"):
                            break
                        conds.append(self.expr())
                self.expect("=>")
                arms.append((conds, self.expr()))
                if not self.accept(","):
                    break
            self.expect("}")
            return self.postfix(self.node("match", tok, subject, arms))
        self.next()
        if lower in _MAGIC:
            return self.node("magic", tok, lower)
        if nxt.kind == "op" and nxt.value == "(":
            args = self.args()
            return self.postfix(self.node("call", tok, word, args))
        if nxt.kind == "op" and nxt.value == "::":
            return self.postfix(self.node("cls", tok, self.resolve(word)))
        return self.postfix(self.node("const", tok, word))

    def new_expr(self, tok: _Tok) -> _N:
        if self.at("class"):
            self.next()
            args = self.args() if self.at("(") else []
            cls = _Class(name="", fqn="", kind="class", extends=None, line=tok.line, file=self.f)
            if self.accept("extends"):
                cls.extends = self.resolve(str(self.next().value))
            if self.accept("implements"):
                self.next()
                while self.accept(","):
                    self.next()
            self.class_body(cls)
            self.f.classes.append(cls)
            return self.node("new", tok, cls, args)
        target: Any
        if self.peek().kind == "name":
            target = self.resolve(str(self.next().value))
        elif self.peek().kind == "var":
            v = self.next()
            target = self.node("var", v, v.value)
        elif self.at("("):
            self.next()
            target = self.expr()
            self.expect(")")
        else:
            raise _ParseError("new")
        args = self.args() if self.at("(") else []
        return self.node("new", tok, target, args)

    def member_name(self) -> Any:
        tok = self.peek()
        if tok.kind == "name":
            self.next()
            return str(tok.value)
        if tok.kind == "var":
            self.next()
            return self.node("var", tok, tok.value)
        if self.at("{"):
            self.next()
            e = self.expr()
            self.expect("}")
            return e
        raise _ParseError("member name")

    def postfix(self, e: _N) -> _N:
        while True:
            tok = self.peek()
            if tok.kind != "op":
                return e
            v = tok.value
            if v in ("->", "?->"):
                self.next()
                name = self.member_name()
                if self.at("("):
                    args = self.args()
                    e = self.node("mcall", tok, e, name, args)
                    e.line = tok.line
                else:
                    e = self.node("prop", tok, e, name)
            elif v == "::":
                self.next()
                if self.at("class"):
                    self.next()
                    e = self.node("cconst", tok, e, "class")
                elif self.peek().kind == "var":
                    var = self.next()
                    e = self.node("sprop", tok, e, var.value)
                else:
                    name = self.member_name()
                    if self.at("("):
                        args = self.args()
                        e = self.node("scall", tok, e, name, args)
                    else:
                        e = self.node("cconst", tok, e, name)
            elif v == "[":
                self.next()
                key = None if self.at("]") else self.expr()
                self.expect("]")
                e = self.node("idx", tok, e, key)
            elif v == "(":
                args = self.args()
                e = self.node("call", tok, e, args)
            elif v in ("++", "--"):
                self.next()
            else:
                return e


def _parse_expr_source(f: _PhpFile, source: str, line: int) -> _N:
    toks = _lex("<?php " + source)
    for t in toks:
        t.line = line
    p = _Parser(f, toks)
    try:
        return p.expr()
    except (_ParseError, RecursionError):
        return _N("unknown", line)


def parse_php(path: Path, text: str) -> _PhpFile:
    """Parse one PHP file; what it can't read is skipped, statement by statement."""
    f = _PhpFile(path=path, text=text)
    try:
        toks = _lex(text)
    except Exception:  # one unreadable file never stops the scan
        return f
    with contextlib.suppress(Exception):
        _Parser(f, toks).file()
    return f


# ---------------------------------------------------------------------------
# Schema state
# ---------------------------------------------------------------------------


@dataclass
class _Col:
    name: str
    attrs: dict[str, Any]
    """Blueprint attributes (``type``, ``length``, ``nullable``, ``default``,
    ``unsigned``, ``autoIncrement``, ...); a column read from SQL has
    ``type`` ``_sql`` and its SQL type in ``sql``."""
    line: int
    file: str


@dataclass
class _Index:
    name: str
    kind: str
    """``unique``, ``index``, ``fulltext``, ``spatialIndex`` or ``vectorIndex``."""
    columns: list[str]
    partial: bool = False


@dataclass
class _FK:
    name: str
    columns: list[str]
    table: str | None
    references: list[str]
    on_delete: str | None
    line: int


@dataclass
class _Tbl:
    name: str
    file: str
    line: int
    columns: dict[str, _Col] = field(default_factory=dict)
    primary: list[str] = field(default_factory=list)
    primary_name: str = ""
    indexes: dict[str, _Index] = field(default_factory=dict)
    fks: list[_FK] = field(default_factory=list)
    connection: str | None = None
    created: bool = True
    """False for a table only altered by the files read (made by a package's
    migrations, or by SQL this reader didn't see)."""
    replaced: str = ""
    """Set when this table took the place of one of the same name on
    another connection."""

    def add_column(self, col: _Col, after: Any = None, first: bool = False) -> None:
        old = self.columns.pop(col.name, None)
        if old is not None:
            col.line, col.file = (old.line, old.file) if col.line < 0 else (col.line, col.file)
        if first or (isinstance(after, str) and after in self.columns):
            items = list(self.columns.items())
            at = 0 if first else [k for k, _ in items].index(after) + 1
            items.insert(at, (col.name, col))
            self.columns = dict(items)
        else:
            self.columns[col.name] = col

    def drop_column(self, name: str) -> None:
        if self.columns.pop(name, None) is None:
            return
        if name in self.primary:
            self.primary = []
        self.indexes = {k: i for k, i in self.indexes.items() if name not in i.columns}
        self.fks = [fk for fk in self.fks if name not in fk.columns]

    def rename_column(self, old: str, new: str) -> None:
        if old not in self.columns:
            return
        self.columns = {(new if k == old else k): c for k, c in self.columns.items()}
        self.columns[new].name = new
        self.primary = [new if c == old else c for c in self.primary]
        for index in self.indexes.values():
            index.columns = [new if c == old else c for c in index.columns]
        for fk in self.fks:
            fk.columns = [new if c == old else c for c in fk.columns]

    def find_index(self, name: str) -> str | None:
        lower = name.lower()
        return lower if lower in self.indexes else None


class _Schema:
    def __init__(self) -> None:
        self.tables: dict[str, _Tbl] = {}

    def get(self, name: str) -> _Tbl | None:
        return self.tables.get(name)

    def rename(self, old: str, new: str) -> None:
        tbl = self.tables.pop(old, None)
        if tbl is None:
            return
        tbl.name = new
        self.tables[new] = tbl
        # The database moves the keys that point at the table with it.
        for other in self.tables.values():
            for fk in other.fks:
                if fk.table == old:
                    fk.table = new

    def drop(self, name: str) -> None:
        self.tables.pop(name, None)

    def rename_column(self, tbl: _Tbl, old: str, new: str) -> None:
        """Renames a column and moves the keys that point at it, as MySQL 8,
        PostgreSQL and SQLite all do."""
        if old not in tbl.columns:
            return
        tbl.rename_column(old, new)
        for other in self.tables.values():
            for fk in other.fks:
                if fk.table == tbl.name:
                    fk.references = [new if c == old else c for c in fk.references]

    def table_for_alter(self, name: str, file: str, line: int, connection: str | None) -> _Tbl:
        tbl = self.tables.get(name)
        if tbl is None:
            tbl = self.tables[name] = _Tbl(name=name, file=file, line=line, connection=connection, created=False)
        return tbl


# ---------------------------------------------------------------------------
# SQL: schema dumps and DB::statement
# ---------------------------------------------------------------------------

#: One part of an SQL name: quoted, or unquoted with any character from 0x80
#: up (MySQL and PostgreSQL take them).
_SQL_W = r"[0-9A-Za-z_$\x80-\U0010ffff]"
_SQL_PART = rf'(?:"(?:[^"]|"")+"|`[^`]+`|\[[^\]]+\]|[A-Za-z_\x80-\U0010ffff]{_SQL_W}*)'
_SQL_NAME = rf"{_SQL_PART}(?:\s*\.\s*{_SQL_PART})*"
#: Where an SQL keyword starts and ends: not next to a character that would
#: carry on a name (``checké`` is one name, not CHECK and a letter).
_KW_START = rf"(?<!{_SQL_W})"
_KW_END = rf"(?!{_SQL_W})"
#: SQL's whitespace: PostgreSQL's and MySQL's lexers take ASCII only, and
#: U+00A0 and the like are name characters.
_SQL_SPACE = " \t\n\r\f\v"


def _sql_ident(part: str) -> str:
    """One part of a name: quoted as written, else folded as PostgreSQL
    folds it (ASCII letters only)."""
    if part[0] in "\"`[":
        return part[1:-1].replace('""', '"')
    return part.translate(_ASCII_LOWER)


def _sql_unquote(name: str) -> str:
    """Last part of a qualified name; unquoted names fold to lower case."""
    parts = re.findall(_SQL_PART, name)
    return _sql_ident(parts[-1]) if parts else name


def _sql_table(name: str) -> str:
    """A table's name, with its schema unless that is the default one."""
    parts = [_sql_ident(part) for part in re.findall(_SQL_PART, name)]
    if not parts:
        return name
    if len(parts) >= 2 and parts[-2].lower() not in _DEFAULT_SCHEMAS:
        return f"{parts[-2]}.{parts[-1]}"
    return parts[-1]

_CREATE_TABLE_RE = re.compile(
    rf"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:GLOBAL|LOCAL)\s+)?(?:TEMPORARY\s+|TEMP\s+|UNLOGGED\s+)?TABLE\s+"
    rf"(IF\s+NOT\s+EXISTS\s+)?({_SQL_NAME})\s*\(",
    re.I | re.A,
)
_CREATE_INDEX_RE = re.compile(
    rf"^CREATE\s+(UNIQUE\s+)?(?:FULLTEXT\s+|SPATIAL\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(IF\s+NOT\s+EXISTS\s+)?"
    rf"({_SQL_NAME})?\s*ON\s+(?:ONLY\s+)?({_SQL_NAME})\s*(?:USING\s+\w+\s*)?\(",
    re.I | re.A,
)
_ALTER_TABLE_RE = re.compile(rf"^ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({_SQL_NAME})\s+(.+)$", re.I | re.S | re.A)
_DROP_TABLE_RE = re.compile(rf"^DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?({_SQL_NAME}(?:\s*,\s*{_SQL_NAME})*)", re.I | re.A)
_DROP_INDEX_RE = re.compile(rf"^DROP\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?({_SQL_NAME})(?:\s+ON\s+({_SQL_NAME}))?", re.I | re.A)
_RENAME_TABLE_RE = re.compile(r"^RENAME\s+TABLE\s+(.+)$", re.I | re.S | re.A)
_SQL_ON_DELETE_RE = re.compile(rf"{_KW_START}ON\s+DELETE\s+(CASCADE|SET\s+NULL|SET\s+DEFAULT|RESTRICT|NO\s+ACTION)", re.I | re.A)
_COLUMN_STOP_RE = re.compile(
    rf"{_KW_START}(?:(?:NOT\s+NULL|NULL|DEFAULT|PRIMARY\s+KEY|UNIQUE|REFERENCES|AUTO_INCREMENT|AUTOINCREMENT|"
    r"COLLATE|CHARACTER\s+SET|CHARSET|COMMENT|GENERATED|CHECK|CONSTRAINT|ON\s+UPDATE|"
    rf"IDENTITY|INVISIBLE|VISIBLE|STORED|VIRTUAL|SRID|FIRST|AFTER){_KW_END}|AS\s*\()",
    re.I | re.A,
)


def _sql_cols(text: str) -> list[str]:
    """Columns of ``(a, "b", `c`(10) DESC)``: names only."""
    out = []
    for part in _split_commas(text):
        m = re.match(rf"\s*({_SQL_NAME})", part, re.A)
        if m:
            out.append(_sql_unquote(m.group(1)))
    return out


def _split_commas(text: str) -> list[str]:
    parts, depth, start, quote = [], 0, 0, ""
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = ""
            continue
        if ch in "\"`'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return [p for p in parts if p.strip(_SQL_SPACE)]


def _paren_body(masked: str, open_at: int) -> int:
    """Index of the ``)`` that closes the ``(`` at ``open_at``. Quoted names
    are skipped (a doubled quote closes and reopens one, which nets out);
    string literals are already blanked in ``masked``."""
    depth, quote = 0, ""
    for i in range(open_at, len(masked)):
        if quote:
            if masked[i] == quote:
                quote = ""
        elif masked[i] in "\"`'":
            quote = masked[i]
        elif masked[i] == "(":
            depth += 1
        elif masked[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    return len(masked)


def _ref_columns(masked: str, at: int) -> tuple[list[str], int]:
    """The ``(columns)`` after ``REFERENCES table`` at ``at``, matched with
    quoted names skipped, and where they end; none when the list is left
    out (the referenced table's primary key is meant)."""
    start = len(masked) - len(masked[at:].lstrip(_SQL_SPACE))
    if not masked.startswith("(", start):
        return [], at
    close = _paren_body(masked, start)
    return _sql_cols(masked[start + 1:close]), close + 1


def _on_delete(text: str) -> str | None:
    m = _SQL_ON_DELETE_RE.search(text)
    return re.sub(r"\s+", " ", m.group(1), flags=re.A).lower() if m else None


class _SqlApplier:
    """Applies SQL DDL to the schema state: a ``schema:dump`` file, or the
    SQL of a ``DB::statement``."""

    def __init__(self, schema: _Schema, file: str, connection: str | None = None, driver: Any = None,
                 default: str | None = None) -> None:
        self.schema = schema
        self.file = file
        self.connection = connection
        self.default = default
        """The default connection: a table made without naming one is on it."""
        self.driver = driver
        """The connection's driver, when known: index names are per table
        only on MySQL and MariaDB."""

    def apply(self, text: str, base_line: int = 0) -> None:
        text = _blank_copy_data(text)
        newlines = [m.start() for m in re.finditer("\n", text)]

        def line_of(offset: int) -> int:
            lo, hi = 0, len(newlines)
            while lo < hi:
                mid = (lo + hi) // 2
                if newlines[mid] < offset:
                    lo = mid + 1
                else:
                    hi = mid
            return base_line + lo

        for stmt in _split_sql(text, backslash_escapes=True):
            # ``masked`` keeps the offsets of ``raw`` (strings and comments
            # are blanked, not removed); ``raw`` starts where the statement does.
            lead = len(stmt.masked) - len(stmt.masked.lstrip(_SQL_SPACE))
            masked, raw = _strip_pair(stmt.masked[lead:], stmt.raw)
            try:
                self.statement(masked, raw, line_of(stmt.offset))
            except Exception:  # a statement this can't read is skipped
                continue

    def statement(self, masked: str, raw: str, line: int) -> None:
        m = _CREATE_TABLE_RE.match(masked)
        if m:
            name = _sql_table(m.group(2))
            if name.startswith("sqlite_") or (m.group(1) and self.schema.get(name) is not None):
                return
            close = _paren_body(masked, m.end() - 1)
            tbl = _Tbl(name=name, file=self.file, line=line, connection=self.connection)
            self.schema.tables[name] = tbl
            for item_masked, item_raw in self.items(masked, raw, m.end(), close):
                self.table_item(tbl, item_masked, item_raw, line)
            return
        m = _CREATE_INDEX_RE.match(masked)
        if m:
            target = self.schema.get(_sql_table(m.group(4)))
            if target is None:
                return
            tbl = target
            close = _paren_body(masked, m.end() - 1)
            cols = _sql_cols(masked[m.end():close])
            name = _sql_unquote(m.group(3)) if m.group(3) else f"{tbl.name}_{'_'.join(cols)}_index"
            if m.group(2) and (name.lower() in tbl.indexes or (
                    self.driver not in ("mysql", "mariadb") and any(
                        name.lower() in t.indexes for t in self.schema.tables.values()
                        if (t.connection or self.default) == (tbl.connection or self.default)))):
                return
            word = masked[: m.end()].upper()
            kind = "unique" if m.group(1) else "fulltext" if "FULLTEXT" in word else "spatialIndex" if "SPATIAL" in word else "index"
            partial = bool(re.search(rf"{_KW_START}WHERE{_KW_END}", masked[close:], re.I | re.A)) or not cols
            tbl.indexes[name.lower()] = _Index(name, kind, cols, partial)
            return
        m = _ALTER_TABLE_RE.match(masked)
        if m:
            name = _sql_table(m.group(1))
            offset = m.start(2)
            for item_masked, item_raw in self.items(masked, raw, offset, len(masked)):
                altered = self.schema.get(name) or self.schema.table_for_alter(name, self.file, line, self.connection)
                new_name = self.alter_item(altered, *_strip_pair(item_masked, item_raw), line)
                if new_name:
                    self.schema.rename(name, new_name)
                    name = new_name
            return
        m = _DROP_TABLE_RE.match(masked)
        if m:
            for part in _split_commas(m.group(1)):
                self.schema.drop(_sql_table(part.strip(_SQL_SPACE)))
            return
        m = _DROP_INDEX_RE.match(masked)
        if m:
            index = _sql_unquote(m.group(1)).lower()
            tables = [self.schema.get(_sql_table(m.group(2)))] if m.group(2) else list(self.schema.tables.values())
            for each in tables:
                if each is not None:
                    each.indexes.pop(index, None)
            return
        m = _RENAME_TABLE_RE.match(masked)
        if m:
            for pair in _split_commas(m.group(1)):
                mm = re.match(rf"\s*({_SQL_NAME})\s+TO\s+({_SQL_NAME})", pair, re.I | re.A)
                if mm:
                    self.schema.rename(_sql_table(mm.group(1)), _sql_table(mm.group(2)))

    @staticmethod
    def items(masked: str, raw: str, start: int, end: int) -> Iterator[tuple[str, str]]:
        depth, quote, begin = 0, "", start
        for i in range(start, end):
            ch = masked[i]
            if quote:
                if ch == quote:
                    quote = ""
                continue
            if ch in "\"`":
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "," and depth == 0:
                if masked[begin:i].strip(_SQL_SPACE):
                    yield masked[begin:i], raw[begin:i]
                begin = i + 1
        if masked[begin:end].strip(_SQL_SPACE):
            yield masked[begin:end], raw[begin:end]

    def table_item(self, tbl: _Tbl, masked: str, raw: str, line: int) -> None:
        item, raw = _strip_pair(masked, raw)
        cm = re.match(rf"CONSTRAINT\s+({_SQL_NAME})\s+", item, re.I | re.A)
        constraint = _sql_unquote(cm.group(1)) if cm else None
        body = item[cm.end():] if cm else item
        raw_body = raw[cm.end():] if cm else raw
        if self.constraint(tbl, body, constraint, line):
            return
        if re.match(rf"(?:CHECK|EXCLUDE){_KW_END}", body, re.I | re.A):
            return
        self.column(tbl, body, raw_body, line, replace_at=None)

    def constraint(self, tbl: _Tbl, body: str, name: str | None, line: int) -> bool:
        m = re.match(r"PRIMARY\s+KEY\s*(?:\w+\s*)?\(", body, re.I | re.A)
        if m:
            close = _paren_body(body, m.end() - 1)
            tbl.primary = _sql_cols(body[m.end():close])
            tbl.primary_name = name or "primary"
            return True
        m = re.match(rf"(UNIQUE|FULLTEXT|SPATIAL)?\s*(?:KEY|INDEX)?\s*({_SQL_NAME})?\s*(?:USING\s+\w+\s*)?\(", body, re.I | re.A)
        if m and (m.group(1) or re.match(rf"(?:KEY|INDEX){_KW_END}", body, re.I | re.A)):
            word = (m.group(1) or "").upper()
            close = _paren_body(body, m.end() - 1)
            cols = _sql_cols(body[m.end():close])
            iname = name or (_sql_unquote(m.group(2)) if m.group(2) else f"{tbl.name}_{'_'.join(cols)}_{'unique' if word == 'UNIQUE' else 'index'}")
            kind = {"UNIQUE": "unique", "FULLTEXT": "fulltext", "SPATIAL": "spatialIndex"}.get(word, "index")
            tbl.indexes[iname.lower()] = _Index(iname, kind, cols)
            return True
        m = re.match(rf"FOREIGN\s+KEY\s*(?:({_SQL_NAME})\s*)?\(", body, re.I | re.A)
        if m:
            close = _paren_body(body, m.end() - 1)
            cols = _sql_cols(body[m.end():close])
            ref = re.compile(rf"\s*REFERENCES\s+({_SQL_NAME})", re.I | re.A).match(body, close + 1)
            if ref:
                fk_name = name or (_sql_unquote(m.group(1)) if m.group(1) else f"{tbl.name}_{'_'.join(cols)}_foreign")
                tbl.fks = [fk for fk in tbl.fks if fk.name.lower() != fk_name.lower()]
                tbl.fks.append(_FK(
                    name=fk_name, columns=cols, table=_sql_table(ref.group(1)),
                    references=_ref_columns(body, ref.end())[0], on_delete=_on_delete(body[close:]), line=line,
                ))
            return True
        return False

    def column(self, tbl: _Tbl, body: str, raw: str, line: int, replace_at: str | None,
               keep: _Col | None = None) -> None:
        m = re.match(rf"({_SQL_NAME})\s+", body, re.A)
        if not m:
            return
        name = _sql_unquote(m.group(1))
        rest_masked = body[m.end():]
        rest_raw = raw[m.end():] if len(raw) >= len(body) else rest_masked
        stop = _COLUMN_STOP_RE.search(rest_masked)
        type_text = re.sub(r"\s+", " ", rest_raw[: stop.start() if stop else len(rest_raw)],
                           flags=re.A).strip(_SQL_SPACE).translate(_ASCII_LOWER)
        upper = rest_masked.translate(_ASCII_UPPER)
        not_null = bool(re.search(rf"{_KW_START}(?:NOT\s+NULL|PRIMARY\s+KEY){_KW_END}", upper, re.A))
        auto = bool(re.search(rf"{_KW_START}(?:AUTO_?INCREMENT|IDENTITY|SERIAL){_KW_END}", upper, re.A)) or bool(
            re.match(rf"(?:small|big)?serial{_KW_END}", type_text, re.A))
        default: Any = None
        has_default = False
        dm = re.search(rf"{_KW_START}DEFAULT\s+", rest_masked, re.I | re.A)
        if dm:
            has_default = True
            after = rest_masked[dm.end():]
            # The value's first token is always part of it (``DEFAULT NULL``).
            first = re.match(r"\([^)]*\)|\S+", after, re.A)
            end = _COLUMN_STOP_RE.search(after, first.end() if first else 0)
            default_text = rest_raw[dm.end(): dm.end() + (end.start() if end else len(after))].strip(_SQL_SPACE)
            # pg_dump casts it: DEFAULT NULL::character varying.
            is_null = re.fullmatch(rf"\(?NULL\)?(?:::(?:{_SQL_W}|[\s\".])+(?:\[\])?)?", default_text, re.I | re.A)
            default = None if is_null else _Raw(default_text)
        attrs: dict[str, Any] = {"type": "_sql", "sql": type_text, "nullable": not not_null}
        if auto:
            attrs["autoIncrement"] = True
        if has_default:
            attrs["default"] = default
        col = _Col(name=name, attrs=attrs, line=line, file=self.file)
        if replace_at is not None and replace_at in tbl.columns:
            if replace_at != name:
                self.schema.rename_column(tbl, replace_at, name)
            tbl.columns[name] = col
        else:
            tbl.add_column(col)
        if re.search(rf"{_KW_START}PRIMARY\s+KEY{_KW_END}", upper, re.A):
            tbl.primary = [name]
            tbl.primary_name = "primary"
        if re.search(rf"{_KW_START}UNIQUE{_KW_END}", upper, re.A):
            iname = f"{tbl.name}_{name}_unique"
            tbl.indexes[iname.lower()] = _Index(iname, "unique", [name])
        ref = re.search(rf"{_KW_START}REFERENCES\s+({_SQL_NAME})", rest_masked, re.I | re.A)
        if ref:
            references, ref_end = _ref_columns(rest_masked, ref.end())
            tbl.fks.append(_FK(
                name=f"{tbl.name}_{name}_foreign", columns=[name], table=_sql_table(ref.group(1)),
                references=references, on_delete=_on_delete(rest_masked[ref_end:]), line=line,
            ))

    def alter_item(self, tbl: _Tbl, masked: str, raw: str, line: int) -> str | None:
        cm = re.match(rf"ADD\s+CONSTRAINT\s+({_SQL_NAME})\s+", masked, re.I | re.A)
        if cm:
            self.constraint(tbl, masked[cm.end():], _sql_unquote(cm.group(1)), line)
            return None
        m = re.match(r"ADD\s+", masked, re.I | re.A)
        if m:
            body, raw_body = masked[m.end():], raw[m.end():]
            if self.constraint(tbl, body, None, line):
                return None
            cm2 = re.match(r"COLUMN\s+(IF\s+NOT\s+EXISTS\s+)?", body, re.I | re.A)
            if cm2:
                body, raw_body = body[cm2.end():], raw_body[cm2.end():]
            if body.startswith("("):
                return None
            if cm2 and cm2.group(1):
                nm = re.match(_SQL_NAME, body, re.A)
                if nm and _sql_unquote(nm.group(0)) in tbl.columns:
                    return None
            self.column(tbl, body, raw_body, line, replace_at=None)
            return None
        m = re.match(rf"DROP\s+(?:PRIMARY\s+KEY|CONSTRAINT|FOREIGN\s+KEY|INDEX|KEY){_KW_END}\s*(?:IF\s+EXISTS\s+)?",
                     masked, re.I | re.A)
        if m:
            if re.match(r"DROP\s+PRIMARY", masked, re.I | re.A):
                tbl.primary = []
                return None
            nm = re.match(rf"({_SQL_NAME})", masked[m.end():], re.A)
            if nm:
                key = _sql_unquote(nm.group(1)).lower()
                tbl.indexes.pop(key, None)
                tbl.fks = [fk for fk in tbl.fks if fk.name.lower() != key]
                if tbl.primary_name.lower() == key:
                    tbl.primary = []
            return None
        m = re.match(rf"DROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?({_SQL_NAME})", masked, re.I | re.A)
        if m:
            tbl.drop_column(_sql_unquote(m.group(1)))
            return None
        m = re.match(rf"RENAME\s+(?:COLUMN\s+)?({_SQL_NAME})\s+TO\s+({_SQL_NAME})", masked, re.I | re.A)
        if m and m.group(1).translate(_ASCII_UPPER) not in ("TO", "INDEX", "KEY", "CONSTRAINT"):
            self.schema.rename_column(tbl, _sql_unquote(m.group(1)), _sql_unquote(m.group(2)))
            return None
        m = re.match(rf"RENAME\s+(?:TO|AS)\s+({_SQL_NAME})", masked, re.I | re.A)
        if m:
            return _sql_table(m.group(1))
        m = re.match(rf"RENAME\s+(?:INDEX|KEY)\s+({_SQL_NAME})\s+TO\s+({_SQL_NAME})", masked, re.I | re.A)
        if m:
            index = tbl.indexes.pop(_sql_unquote(m.group(1)).lower(), None)
            if index is not None:
                index.name = _sql_unquote(m.group(2))
                tbl.indexes[index.name.lower()] = index
            return None
        m = re.match(rf"MODIFY\s+(?:COLUMN\s+)?({_SQL_NAME})", masked, re.I | re.A)
        if m:
            off = re.match(r"MODIFY\s+(?:COLUMN\s+)?", masked, re.I | re.A)
            assert off is not None
            name = _sql_unquote(m.group(1))
            self.column(tbl, masked[off.end():], raw[off.end():], line, replace_at=name)
            return None
        m = re.match(rf"CHANGE\s+(?:COLUMN\s+)?({_SQL_NAME})\s+", masked, re.I | re.A)
        if m:
            self.column(tbl, masked[m.end():], raw[m.end():], line, replace_at=_sql_unquote(m.group(1)))
            return None
        m = re.match(rf"ALTER\s+(?:COLUMN\s+)?({_SQL_NAME})\s+(.*)$", masked, re.I | re.S | re.A)
        if m:
            col = tbl.columns.get(_sql_unquote(m.group(1)))
            action = m.group(2)
            if col is None:
                return None
            if re.match(r"SET\s+NOT\s+NULL", action, re.I | re.A):
                col.attrs["nullable"] = False
            elif re.match(r"DROP\s+NOT\s+NULL", action, re.I | re.A):
                col.attrs["nullable"] = True
            elif re.match(r"SET\s+DEFAULT\s+", action, re.I | re.A):
                text = raw[m.start(2):].strip(_SQL_SPACE)
                text = re.sub(r"^SET\s+DEFAULT\s+", "", text, flags=re.I | re.A)
                if text.lower().startswith("nextval("):
                    col.attrs["autoIncrement"] = True
                else:
                    col.attrs["default"] = _Raw(text)
            elif re.match(r"DROP\s+DEFAULT", action, re.I | re.A):
                col.attrs.pop("default", None)
            elif re.match(rf"ADD\s+GENERATED{_KW_END}", action, re.I | re.A):
                col.attrs["autoIncrement"] = True
            else:
                tm = re.match(rf"(?:SET\s+DATA\s+)?TYPE\s+(.+?)(?:\s+USING{_KW_END}.*)?$", action, re.I | re.S | re.A)
                if tm:
                    col.attrs = {**col.attrs, "type": "_sql", "sql": re.sub(r"\s+", " ", raw[m.start(2) + tm.start(1): m.start(2) + tm.end(1)], flags=re.A).strip(_SQL_SPACE).translate(_ASCII_LOWER)}
            return None
        return None


def _strip_pair(masked: str, raw: str) -> tuple[str, str]:
    """Strip the SQL whitespace around ``masked`` and cut ``raw`` the same
    way (U+00A0 is a name character, not whitespace)."""
    lead = len(masked) - len(masked.lstrip(_SQL_SPACE))
    end = len(masked.rstrip(_SQL_SPACE))
    return masked[lead:end], raw[lead:end]


_MIGRATIONS_TABLE = rf"""(?:{_SQL_PART}\s*\.\s*)?[`"]?migrations[`"]?"""
_MIGRATION_ROWS_RE = re.compile(
    rf"^INSERT\s+INTO\s+{_MIGRATIONS_TABLE}(?=[\s(])[^;]*"
    rf"|^COPY\s+{_MIGRATIONS_TABLE}\s*(?:\([^)]*\))?\s+FROM\s+stdin;\n.*?^\\\.",
    re.I | re.M | re.S | re.A,
)


def _dump_migrations(text: str) -> set[str]:
    """The names in the ``migrations`` rows of a schema dump: ``INSERT``
    (mysqldump, SQLite) or ``COPY ... FROM stdin`` (pg_dump)."""
    out: set[str] = set()
    for m in _MIGRATION_ROWS_RE.finditer(text):
        rows = m.group(0)
        if rows[:4].upper() == "COPY":
            for line in rows.splitlines()[1:]:
                out.update(line.split("\t"))
        else:
            out.update(v.replace("''", "'") for v in re.findall(r"'((?:[^'\\]|\\.|'')*)'", rows))
    return out


def _blank_copy_data(text: str) -> str:
    """Blank the data of ``COPY ... FROM stdin;`` blocks (pg_dump) and the
    bodies between ``DELIMITER`` lines (mysqldump routines), keeping lines."""

    def blank(m: re.Match[str]) -> str:
        return m.group(1) + re.sub(r"[^\n]", " ", m.group(2))

    text = re.sub(r"(COPY\s[^;]*?FROM\s+stdin;\n)(.*?\n\\\.)", blank, text, flags=re.I | re.S | re.A)
    text = re.sub(r"(^DELIMITER\s+;;\s*$)(.*?^DELIMITER\s+;\s*$)", blank, text, flags=re.M | re.S | re.I | re.A)
    return text


# ---------------------------------------------------------------------------
# PHP values
# ---------------------------------------------------------------------------


class _Unknown:
    _inst: _Unknown | None = None

    def __new__(cls) -> _Unknown:
        if cls._inst is None:
            cls._inst = super().__new__(cls)
        return cls._inst

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "UNKNOWN"


UNKNOWN = _Unknown()


@dataclass
class _Raw:
    """``DB::raw('...')`` / ``new Expression('...')``: SQL, not a value."""

    sql: str


class _Ref:
    """A PHP reference: the one value several names are bound to
    (``use (&$x)``, ``$b = &$a``, a ``&$param``)."""

    __slots__ = ("value",)

    def __init__(self, value: Any) -> None:
        self.value = value


def _get(env: dict[str, Any], name: str) -> Any:
    value = env.get(name)
    return value.value if isinstance(value, _Ref) else value


def _set(env: dict[str, Any], name: str, value: Any) -> None:
    cur = env.get(name)
    if isinstance(cur, _Ref):
        cur.value = value
    else:
        env[name] = value


def _ref_of(env: dict[str, Any], name: str) -> _Ref:
    cur = env.get(name)
    if isinstance(cur, _Ref):
        return cur
    ref = env[name] = _Ref(cur)
    return ref


@dataclass
class _ClosureVal:
    params: list[_Param]
    body: Any
    """Statements, or the expression of an arrow function."""
    arrow: bool
    env: dict[str, Any]
    frame: _Frame


class _Opaque:
    """A value whose methods return more of the same: query builders,
    collections of rows, objects of classes that aren't read."""


OPAQUE = _Opaque()


@dataclass
class _Fluent:
    attrs: dict[str, Any]
    line: int


@dataclass
class _ColumnDef(_Fluent):
    blueprint: _Blueprint = field(default=None, repr=False)  # type: ignore[assignment]
    foreign_id: bool = False


@dataclass
class _ForeignDef(_Fluent):
    pass


@dataclass
class _Blueprint:
    table: str
    creating: bool
    line: int
    file: str
    connection: str | None
    columns: list[_ColumnDef] = field(default_factory=list)
    commands: list[Any] = field(default_factory=list)
    """``_ColumnDef`` (when altering), ``_ForeignDef`` and ``_Fluent`` commands
    with a ``name``, in the order they were written."""
    after: str | None = None


@dataclass
class _SchemaBuilder:
    connection: str | None


@dataclass
class _Connection:
    name: str | None


@dataclass
class _ThisObj:
    cls: _Class
    props: dict[str, Any]


@dataclass
class _ModelObj:
    model: _ModelClass


class _App:
    pass


@dataclass
class _Frame:
    file: _PhpFile
    cls: _Class | None
    this: Any


class _Return(Exception):
    def __init__(self, value: Any) -> None:
        self.value = value


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


class _Budget(Exception):
    pass


def _truth(v: Any) -> bool | None:
    """PHP truthiness, or ``None`` when not known."""
    if v is UNKNOWN or isinstance(v, (_Opaque, _Raw)):
        return None
    if isinstance(v, str):
        return v not in ("", "0")
    if isinstance(v, dict):
        return bool(v)
    if v is None:
        return False
    if isinstance(v, (bool, int, float)):
        return bool(v)
    return True


def _to_str(v: Any) -> Any:
    if isinstance(v, str):
        return v
    if v is True:
        return "1"
    if v is False or v is None:
        return ""
    if isinstance(v, float):
        return _php_float(v, export=False)
    if isinstance(v, int):
        return str(v)
    return UNKNOWN


def _values(v: Any) -> list[Any] | None:
    """The values of a PHP array (a dict), or of a list built here."""
    if isinstance(v, dict):
        return list(v.values())
    if isinstance(v, list):
        return list(v)
    return None


def _php_array(items: Sequence[Any]) -> dict[Any, Any]:
    return dict(enumerate(items))


class _IllegalOffset(Exception):
    """An array or an object used as an array key: PHP throws a TypeError
    ("Cannot access offset of type array"), which ends the migration."""


def _norm_key(k: Any) -> int | str | _Unknown:
    """A value as PHP casts it to an array key: an int or a string, or
    ``UNKNOWN`` when the value isn't known."""
    if isinstance(k, bool):
        return int(k)
    if isinstance(k, int):
        return k
    if isinstance(k, str):
        if re.fullmatch(r"-?[1-9][0-9]{0,18}|0", k) and _INT_MIN <= int(k) <= _INT_MAX:
            # A decimal integer string in the int64 range is an integer key.
            return int(k)
        return k
    if isinstance(k, float):
        return _wrap_int(k)
    if k is None:
        return ""
    if k is UNKNOWN or isinstance(k, _Opaque):
        return UNKNOWN
    raise _IllegalOffset(type(k).__name__)


def _is_key(k: Any) -> bool:
    """A key ``_norm_key`` gives: the only values a PHP array is indexed by
    here (an array, a dict, never is)."""
    return isinstance(k, (int, str, _Unknown))


def _columns_arg(v: Any) -> list[str] | None:
    """A column list argument: a string or an array of strings."""
    if isinstance(v, str):
        return [v]
    vals = _values(v)
    if vals is not None and all(isinstance(x, str) for x in vals):
        return [str(x) for x in vals]
    return None


def _index_name(table: str, kind: str, columns: list[str]) -> str:
    """``Blueprint::createIndexName``: ``{table}_{columns}_{type}``, lower case,
    ``-`` and ``.`` made ``_``."""
    return f"{table}_{'_'.join(columns)}_{kind}".lower().replace("-", "_").replace(".", "_")


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

_MODEL_BASES = {
    "illuminate\\database\\eloquent\\model": None,
    "illuminate\\foundation\\auth\\user": None,
    "illuminate\\database\\eloquent\\relations\\pivot": None,
    "illuminate\\database\\eloquent\\relations\\morphpivot": None,
    "illuminate\\notifications\\databasenotification": "notifications",
    "eloquent": None,
    "model": None,
    "authenticatable": None,
    "laravel\\sanctum\\personalaccesstoken": "personal_access_tokens",
    "laravel\\passport\\client": "oauth_clients",
    "laravel\\passport\\token": "oauth_access_tokens",
    "laravel\\passport\\authcode": "oauth_auth_codes",
    "laravel\\passport\\refreshtoken": "oauth_refresh_tokens",
    "spatie\\permission\\models\\role": "@permission.table_names.roles:roles",
    "spatie\\permission\\models\\permission": "@permission.table_names.permissions:permissions",
    "spatie\\medialibrary\\mediacollections\\models\\media": "media",
    "spatie\\activitylog\\models\\activity": "@activitylog.table_name:activity_log",
}
_RELATIONS = {
    "hasone": False, "belongsto": False, "morphto": False, "morphone": False, "hasonethrough": False,
    "hasmany": True, "belongstomany": True, "morphmany": True, "morphtomany": True,
    "morphedbymany": True, "hasmanythrough": True,
}


@dataclass
class _ModelClass:
    cls: _Class
    chain: list[_Class]
    """The class and its parents in the project, nearest first."""
    vendor_table: str | None
    project: _Project = field(repr=False)
    _table: Any = None

    @property
    def fqn(self) -> str:
        return self.cls.fqn

    @property
    def basename(self) -> str:
        return self.cls.name

    def prop(self, name: str) -> Any:
        for c in self.chain:
            node = c.props.get(name)
            if node is not None:
                return self.project.runner.eval_static(node, c)
        return None

    def traits(self) -> set[str]:
        out: set[str] = set()
        for c in self.chain:
            out.update(class_basename(t).lower() for t in c.traits)
        return out

    def table(self) -> str:
        if self._table is None:
            value = self.prop("table")
            if not isinstance(value, str):
                method = next((c.methods["gettable"] for c in self.chain if "gettable" in c.methods), None)
                if method is not None and method.body:
                    value = self.project.runner.call_static_method(method, self)
            if not isinstance(value, str) and self.vendor_table:
                value = self.project.vendor_table(self.vendor_table)
            self._table = value if isinstance(value, str) and value else default_table(self.cls.name)
        return str(self._table)

    def key_name(self) -> str:
        value = self.prop("primaryKey")
        return value if isinstance(value, str) else "id"

    def unique_id_kind(self) -> str | None:
        """``uuid`` or ``ulid`` when the model uses Laravel's HasUuids,
        HasVersion7Uuids or HasUlids, directly or through its own traits."""
        seen: set[str] = set()

        def walk(traits: list[str]) -> str | None:
            for t in traits:
                lower = t.lower()
                if lower in seen:
                    continue
                seen.add(lower)
                trait = self.project.get_class(t)
                if trait is not None:
                    found = walk(trait.traits)
                    if found:
                        return found
                    continue
                # Not in the project: Laravel's own trait (or an unknown one).
                base = class_basename(lower)
                if base in ("hasuuids", "hasversion7uuids"):
                    return "uuid"
                if base == "hasulids":
                    return "ulid"
            return None

        for c in self.chain:
            found = walk(c.traits)
            if found:
                return found
        return None

    def key_is_unique_id(self) -> bool:
        """HasUniqueStringIds::getKeyType: the key is a string when it is
        among ``uniqueIds()``, which is ``[$this->getKeyName()]`` unless the
        model or one of its traits says otherwise."""
        if self.unique_id_kind() is None:
            return False
        for _owner, method in self.methods():
            if method.name.lower() == "uniqueids" and method.body:
                value = self.project.runner.call_static_method(method, self)
                columns = _columns_arg(value)
                return self.key_name() in columns if columns is not None else True
        return True

    def key_type(self) -> str:
        if self.key_is_unique_id():
            return "string"
        value = self.prop("keyType")
        return value if isinstance(value, str) else "int"

    def incrementing(self) -> bool:
        if self.key_is_unique_id():
            return False
        value = self.prop("incrementing")
        return value if isinstance(value, bool) else True

    def foreign_key(self) -> str:
        """``Model::getForeignKey()``."""
        return f"{snake(self.cls.name)}_{self.key_name()}"

    def methods(self) -> Iterator[tuple[_Class, _Method]]:
        seen: set[str] = set()
        classes: list[_Class] = []
        for c in self.chain:
            classes.append(c)
            for t in c.traits:
                trait = self.project.get_class(t)
                if trait is not None:
                    classes.append(trait)
        for c in classes:
            for name, m in c.methods.items():
                if name not in seen:
                    seen.add(name)
                    yield c, m


# ---------------------------------------------------------------------------
# The interpreter
# ---------------------------------------------------------------------------

_STEP_LIMIT = 400_000
# The largest array and string a value may grow to; a bigger result is
# UNKNOWN. Copying is charged to the step budget: an element per step, 64
# characters per step.
_MAX_ITEMS = 100_000
_MAX_TEXT = 4 * _MAX_FILE
_TEXT_PER_STEP = 64


def _size(value: Any) -> tuple[int, int]:
    """``(elements, characters)`` a value holds at its top level."""
    if isinstance(value, str):
        return 0, len(value)
    if isinstance(value, (dict, list, tuple)):
        return len(value), 0
    if isinstance(value, _Collection):
        return len(value.items), 0
    return 0, 0


class _Runner:
    def __init__(self, project: _Project) -> None:
        self.p = project
        self.steps = 0
        self.depth = 0
        self.owned: dict[int, tuple[dict[Any, Any], list[int]]] = {}
        """Arrays only one variable holds, by id: changed in place. With
        each, the next index ``$a[]`` gives (PHP's nNextFreeElement)."""

    # -- entry points --------------------------------------------------------

    def run_migration(self, f: _PhpFile) -> None:
        # A new budget, depth and set of owned arrays for every migration,
        # whatever happened to the one before; its constructor included.
        self.steps, self.depth, self.owned = 0, 0, {}
        cls = self.migration_class(f)
        if cls is None:
            # An old-style file with statements at the top level.
            frame = _Frame(f, None, None)
            with contextlib.suppress(_Return, _Break, _Continue, _Budget, RecursionError):
                self.run(f.stmts, {}, frame)
            return
        this = self.instantiate(cls)
        up = self.find_method(cls, "up")
        if up is None or up.body is None:
            return
        self.steps = 0  # up() has a budget of its own, as before
        with contextlib.suppress(_Budget, RecursionError):
            self.invoke(up, [], this, cls)

    def migration_class(self, f: _PhpFile) -> _Class | None:
        for s in f.stmts:
            if s.k == "return" and s.a[0] is not None and s.a[0].k == "new" and isinstance(s.a[0].a[0], _Class):
                return s.a[0].a[0]
        candidates = [c for c in f.classes if c.kind == "class" and self.find_method(c, "up") is not None]
        return candidates[-1] if candidates else None

    def instantiate(self, cls: _Class) -> _ThisObj:
        this = _ThisObj(cls, {})
        for c in self.class_chain(cls)[::-1]:
            for name, value in c.props.items():
                this.props[name] = self.eval_static(value, c) if value is not None else None
        ctor = self.find_method(cls, "__construct")
        if ctor is not None and ctor.body:
            with contextlib.suppress(_Budget, RecursionError):
                self.invoke(ctor, [], this, cls)
        return this

    def class_chain(self, cls: _Class) -> list[_Class]:
        chain = [cls]
        seen = {id(cls)}
        while chain[-1].extends:
            nxt = self.p.get_class(chain[-1].extends)
            if nxt is None:
                nxt = next((c for c in chain[-1].file.classes if c.fqn.lower() == chain[-1].extends.lower()), None)
            if nxt is None or id(nxt) in seen:
                break
            seen.add(id(nxt))
            chain.append(nxt)
        return chain

    def find_method(self, cls: _Class, name: str) -> _Method | None:
        for c in self.class_chain(cls):
            m = c.methods.get(name.lower())
            if m is not None:
                return m
            for t in c.traits:
                trait = self.p.get_class(t)
                if trait is not None and name.lower() in trait.methods:
                    return trait.methods[name.lower()]
        return None

    def fits(self, items: int = 0, chars: int = 0) -> bool:
        """Whether a value of this size may be made; if so, its copying is
        charged to the budget. Checked before the value is built."""
        if items > _MAX_ITEMS or chars > _MAX_TEXT:
            return False
        self.steps += items + chars // _TEXT_PER_STEP
        if self.steps > _STEP_LIMIT:
            raise _Budget()
        return True

    def sized(self, value: Any) -> Any:
        """``value``, or UNKNOWN when it is over the caps (it was made by
        code that can't check first)."""
        return value if self.fits(*_size(value)) else UNKNOWN

    def release(self, value: Any) -> Any:
        """``value`` read from a variable: the array may now be held
        elsewhere too, so it is no longer changed in place."""
        if type(value) is dict:
            self.owned.pop(id(value), None)
        return value

    def writable(self, env: dict[str, Any], name: str) -> dict[Any, Any] | None:
        """The array in ``$name``, ready to change in place: PHP arrays are
        values, so one that may be held elsewhere (read from the variable,
        captured, passed, appended) is copied first, against the budget.
        ``None`` when it would pass the size cap."""
        arr = _get(env, name)
        if not isinstance(arr, dict):
            arr = {}
        else:
            entry = self.owned.get(id(arr))
            if entry is not None and entry[0] is arr:
                return arr
            if not self.fits(items=len(arr)):
                return None
            arr = dict(arr)
        _set(env, name, arr)
        self.owned[id(arr)] = (arr, [max((k for k in arr if isinstance(k, int)), default=-1) + 1])
        return arr

    def write_index(self, env: dict[str, Any], name: str, key: Any, value: Any, append: bool) -> None:
        """``$name[key] = value``, or ``$name[] = value``, with the key and
        the value already evaluated: PHP evaluates the key, then the value,
        then fetches the array to write. Only a new key counts against the
        size cap."""
        if not append and not _is_key(key):
            raise _IllegalOffset(type(key).__name__)
        cur = _get(env, name)
        if isinstance(cur, dict) and (append or key not in cur) and len(cur) >= _MAX_ITEMS:
            arr = None
        else:
            arr = self.writable(env, name)
        if arr is None:
            _set(env, name, UNKNOWN)
            return
        following = self.owned[id(arr)][1]
        if append:
            key = following[0]
        arr[key] = value
        if isinstance(key, int) and key >= following[0]:
            following[0] = key + 1

    def pass_refs(self, params: list[_Param], raw: list[tuple[str | None, _N, bool]], pos: list[Any],
                  named: dict[str, Any], env: dict[str, Any]) -> None:
        """Binds a ``&$param`` to the caller's variable given for it, by
        position or by name."""
        by_name = {p.name: p for p in params}
        i = 0
        for name, node, spread in raw:
            if spread:
                break
            if name is None:
                p, slot = (params[i] if i < len(params) else None), i
                i += 1
            else:
                p, slot = by_name.get(name), -1
            if p is None or not p.byref or p.variadic or node.k != "var" or not isinstance(node.a[0], str) \
                    or node.a[0] == "this":
                continue
            if name is None and slot < len(pos):
                pos[slot] = _ref_of(env, node.a[0])
            elif name is not None and name in named:
                named[name] = _ref_of(env, node.a[0])

    def same(self, a: Any, b: Any) -> bool:
        """``a == b`` with nested arrays compared element by element, each
        a step: arrays that share their elements can't make it unbounded."""
        containers = (dict, list, tuple, _Collection)
        stack = [(a, b)]
        while stack:
            x, y = stack.pop()
            self.steps += 1
            if self.steps > _STEP_LIMIT:
                raise _Budget()
            if x is y:
                continue
            if isinstance(x, _Collection) and isinstance(y, _Collection):
                x, y = x.items, y.items
            if isinstance(x, dict) and isinstance(y, dict):
                if len(x) != len(y):
                    return False
                # Every pair stacked is paid for first, so the stack never
                # holds more than the budget allows.
                self.steps += len(x)
                if self.steps > _STEP_LIMIT:
                    raise _Budget()
                if x.keys() != y.keys():
                    return False
                stack.extend((x[k], y[k]) for k in x)
            elif isinstance(x, (list, tuple)) and isinstance(y, (list, tuple)):
                if len(x) != len(y):
                    return False
                self.steps += len(x)
                if self.steps > _STEP_LIMIT:
                    raise _Budget()
                stack.extend(zip(x, y))
            elif isinstance(x, containers) or isinstance(y, containers) or x != y:
                # An array is never equal to anything but an array.
                return False
        return True

    def fresh(self) -> None:
        """A new budget, unless this runs inside a migration that has one."""
        if self.depth == 0:
            self.steps = 0
            self.owned = {}

    def eval_static(self, node: _N, cls: _Class) -> Any:
        """A property default or constant, in the context of ``cls``."""
        try:
            self.fresh()
            return self.ev(node, {}, _Frame(cls.file, cls, None))
        except Exception:  # the budget, stray control flow, or a value this can't compute
            return UNKNOWN

    def call_static_method(self, method: _Method, model: _ModelClass) -> Any:
        try:
            self.fresh()
            return self.invoke(method, [], _ModelObj(model), model.cls)
        except Exception:  # the budget, stray control flow, or a value this can't compute
            return UNKNOWN

    def invoke(self, method: _Method, args: list[Any], this: Any, cls: _Class,
               named: dict[str, Any] | None = None) -> Any:
        if method.body is None:
            return UNKNOWN
        frame = _Frame(cls.file, cls, this)
        env = self.bind(method.params, args, named or {}, frame)
        self.depth += 1
        try:
            if self.depth > 40:
                return UNKNOWN
            self.run(method.body, env, frame)
        except _Return as r:
            return r.value
        finally:
            self.depth -= 1
        return None

    def bind(self, params: list[_Param], args: list[Any], named: dict[str, Any], frame: _Frame) -> dict[str, Any]:
        env: dict[str, Any] = {}
        for i, p in enumerate(params):
            if p.variadic:
                env[p.name] = _php_array(args[i:])
            elif i < len(args):
                env[p.name] = args[i]
            elif p.name in named:
                env[p.name] = named[p.name]
            elif p.default is not None:
                env[p.name] = self.ev(p.default, env, frame)
            else:
                env[p.name] = None
        return env

    def call_closure(self, c: Any, args: list[Any]) -> Any:
        if not isinstance(c, _ClosureVal):
            return UNKNOWN
        env = dict(c.env)
        env.update(self.bind(c.params, args, {}, c.frame))
        if c.arrow:
            return self.ev(c.body, env, c.frame)
        self.depth += 1
        try:
            if self.depth > 40:
                return UNKNOWN
            self.run(c.body, env, c.frame)
        except _Return as r:
            return r.value
        finally:
            self.depth -= 1
        return None

    # -- statements ----------------------------------------------------------

    def run(self, stmts: list[_N], env: dict[str, Any], frame: _Frame) -> None:
        for s in stmts:
            self.stmt(s, env, frame)

    def stmt(self, s: _N, env: dict[str, Any], frame: _Frame) -> None:
        k = s.k
        if k == "expr":
            self.ev(s.a[0], env, frame)
        elif k == "if":
            branches, other = s.a
            for cond, body in branches:
                t = _truth(self.ev(cond, env, frame))
                if t is None:
                    # Not known here: the first branch is taken, as the one
                    # the migration is written for.
                    self.run(body, env, frame)
                    return
                if t:
                    self.run(body, env, frame)
                    return
            if other is not None:
                self.run(other, env, frame)
        elif k == "foreach":
            subject, key, value, body = s.a
            items = self.ev(subject, env, frame)
            if isinstance(items, _Collection):
                items = items.items
            if not isinstance(items, dict):
                return
            byref = value.k == "un" and value.a[0] == "&" and value.a[1].k == "var"
            target = value.a[1] if byref else value
            source = subject.a[0] if byref and subject.k == "var" and isinstance(subject.a[0], str) else None
            for item_key, item in list(items.items()):
                if key is not None:
                    self.assign(key, item_key, env, frame)
                if byref:
                    env[target.a[0]] = item  # bound anew, as a reference is
                else:
                    self.assign(target, item, env, frame)
                stop = False
                try:
                    self.run(body, env, frame)
                except _Break:
                    stop = True
                except _Continue:
                    # ``continue`` ends this pass of the body; the loop goes
                    # on, after the write-back below.
                    pass
                if source is not None:
                    self.write_index(env, source, item_key, self.release(_get(env, target.a[0])), False)
                if stop:
                    break
        elif k == "block":
            self.run(s.a[0], env, frame)
        elif k == "try":
            body, _catches, final = s.a
            try:
                self.run(body, env, frame)
            finally:
                if final is not None:
                    self.run(final, env, frame)
        elif k == "return":
            raise _Return(self.ev(s.a[0], env, frame) if s.a[0] is not None else None)
        elif k == "break":
            raise _Break()
        elif k == "continue":
            raise _Continue()
        elif k == "switch":
            subject = self.ev(s.a[0], env, frame)
            if subject is UNKNOWN:
                return
            matched = False
            try:
                for value, body in s.a[1]:
                    if not matched:
                        matched = value is None or self.same(self.ev(value, env, frame), subject)
                    if matched:
                        self.run(body, env, frame)
            except _Break:
                # ``break`` leaves the ``switch``, and nothing more is done.
                pass
        elif k == "staticvar":
            for name, value in s.a[0]:
                _set(env, name, self.ev(value, env, frame))

    def assign(self, target: _N, value: Any, env: dict[str, Any], frame: _Frame) -> None:
        if target.k == "var":
            _set(env, target.a[0], value)
        elif target.k == "arr":
            values = value if isinstance(value, dict) else {}
            index = 0
            for key, item, _spread in target.a[0]:
                if item is None:
                    index += 1
                    continue
                k = _norm_key(self.ev(key, env, frame)) if key is not None else index
                index += 1
                self.assign(item, values.get(k, UNKNOWN) if values else UNKNOWN, env, frame)
        elif target.k == "prop" and target.a[0].k == "var" and target.a[0].a[0] == "this":
            this = frame.this
            name = target.a[1]
            if isinstance(this, _ThisObj) and isinstance(name, str):
                this.props[name] = value
        elif target.k == "idx":
            base = target.a[0]
            if base.k == "var":
                key = None if target.a[1] is None else _norm_key(self.ev(target.a[1], env, frame))
                self.write_index(env, base.a[0], key, value, target.a[1] is None)

    # -- expressions -----------------------------------------------------------

    def ev(self, n: _N, env: dict[str, Any], frame: _Frame) -> Any:
        self.steps += 1
        if self.steps > _STEP_LIMIT:
            raise _Budget()
        k = n.k
        if k == "lit":
            return n.a[0]
        if k == "var":
            name = n.a[0]
            if name == "this":
                return frame.this
            return self.release(_get(env, name))
        if k == "istr":
            out = []
            for p in n.a[0]:
                v = p if isinstance(p, str) else _to_str(self.ev(p, env, frame))
                if v is UNKNOWN:
                    return UNKNOWN
                out.append(v)
            return "".join(out) if self.fits(chars=sum(len(v) for v in out)) else UNKNOWN
        if k == "arr":
            arr: dict[Any, Any] = {}
            nxt = 0
            for key, value, spread in n.a[0]:
                if value is None:
                    continue
                v = self.ev(value, env, frame)
                if spread:
                    items = _values(v) or []
                    if not self.fits(items=len(arr) + len(items)):
                        return UNKNOWN
                    for item in items:
                        arr[nxt] = item
                        nxt += 1
                    continue
                if key is None:
                    if len(arr) >= _MAX_ITEMS:
                        return UNKNOWN
                    arr[nxt] = v
                    nxt += 1
                else:
                    kk = _norm_key(self.ev(key, env, frame))
                    if kk is UNKNOWN:
                        continue
                    if kk not in arr and len(arr) >= _MAX_ITEMS:
                        return UNKNOWN
                    arr[kk] = v
                    if isinstance(kk, int) and kk >= nxt:
                        nxt = kk + 1
            return arr
        if k == "assignref":
            ref = _ref_of(env, n.a[1].a[0])
            env[n.a[0].a[0]] = ref
            return self.release(ref.value)
        if k == "assign":
            op, target, value = n.a
            if op == "=" and target.k == "idx" and target.a[0].k == "var" and target.a[0].a[0] != "this":
                key = None if target.a[1] is None else _norm_key(self.ev(target.a[1], env, frame))
                v = self.ev(value, env, frame)
                self.write_index(env, target.a[0].a[0], key, v, target.a[1] is None)
                return v
            v = self.ev(value, env, frame)
            if op == ".=":
                cur, add = _to_str(self.ev(target, env, frame)), _to_str(v)
                v = cur + add if isinstance(cur, str) and isinstance(add, str) and self.fits(
                    chars=len(cur) + len(add)) else UNKNOWN
            elif op == "??=":
                cur = self.ev(target, env, frame)
                if cur is not None:
                    return cur
            elif op != "=":
                v = UNKNOWN
            self.assign(target, v, env, frame)
            return v
        if k == "bin":
            return self.binary(n, env, frame)
        if k == "un":
            op, operand = n.a
            v = self.ev(operand, env, frame)
            if op == "!":
                t = _truth(v)
                return UNKNOWN if t is None else not t
            if op == "-" and isinstance(v, (int, float)) and not isinstance(v, bool):
                return _php_int(-v) if isinstance(v, int) else -v
            if op in ("@", "&", "+"):
                return v
            return UNKNOWN
        if k == "tern":
            cond, a, b = n.a
            c = self.ev(cond, env, frame)
            t = _truth(c)
            if t is None:
                return UNKNOWN
            if t:
                return c if a is None else self.ev(a, env, frame)
            return self.ev(b, env, frame)
        if k == "cast":
            kind, operand = n.a
            v = self.ev(operand, env, frame)
            if kind == "string":
                return _to_str(v)
            if kind in ("int", "integer") and isinstance(v, (str, int, float, bool)):
                if isinstance(v, (bool, int)):
                    return int(v)
                if isinstance(v, float):
                    return _wrap_int(v)
                # The numeric prefix (``'12 months'`` is 12); past 64 bits
                # it saturates, and INF is 0.
                m = _NUMERIC_PREFIX.match(v)
                if m is None:
                    return 0
                sign, digits, fraction, dotted, exponent = m.groups()
                if digits is not None and fraction is None and exponent is None:
                    digits = digits.lstrip("0") or "0"
                    if len(digits) > 19:
                        # Past int64 PHP reads it as a float: capped, or 0 past the float range.
                        if not math.isfinite(float(digits)):
                            return 0
                        return _INT_MIN if sign == "-" else _INT_MAX
                    parsed = int(sign + digits)
                else:
                    number = float(m.group(0))
                    if not math.isfinite(number):
                        return 0
                    parsed = int(number)
                return min(max(parsed, _INT_MIN), _INT_MAX)
            if kind in ("bool", "boolean"):
                t = _truth(v)
                return UNKNOWN if t is None else t
            if kind == "array":
                return v if isinstance(v, dict) else ({} if v is None else _php_array([v]))
            return v
        if k == "isset":
            for e in n.a[0]:
                v = self.ev(e, env, frame)
                if v is UNKNOWN:
                    return UNKNOWN
                if v is None:
                    return False
            return True
        if k == "empty":
            vals = [self.ev(e, env, frame) for e in n.a[0]]
            t = _truth(vals[0]) if vals else False
            return UNKNOWN if t is None else not t
        if k == "closure":
            params, uses, body, _static = n.a
            captured = {u.lstrip("&"): _ref_of(env, u[1:]) if u.startswith("&") else self.release(_get(env, u))
                        for u in uses}
            return _ClosureVal(params, body, False, captured, frame)
        if k == "arrow":
            params, body = n.a
            # An arrow function captures by value.
            return _ClosureVal(params, body, True, {k: self.release(_get(env, k)) for k in env}, frame)
        if k == "magic":
            if n.a[0] == "__dir__":
                return str(frame.file.path.parent)
            if n.a[0] == "__file__":
                return str(frame.file.path)
            if n.a[0] == "__class__":
                return frame.cls.fqn if frame.cls else ""
            return UNKNOWN
        if k == "const":
            return self.constant(n.a[0])
        if k == "cconst":
            return self.class_const(n.a[0], n.a[1], env, frame)
        if k == "prop":
            obj = self.ev(n.a[0], env, frame)
            name = n.a[1] if isinstance(n.a[1], str) else self.ev(n.a[1], env, frame)
            if isinstance(obj, _ThisObj) and isinstance(name, str):
                return obj.props.get(name, UNKNOWN)
            if isinstance(obj, _Fluent) and isinstance(name, str):
                return obj.attrs.get(name)
            return UNKNOWN
        if k == "sprop":
            # self::$x / static::$x / Other::$x: the property's default, or
            # the value the running migration holds.
            name = n.a[1]
            cls_name = self.class_name(n.a[0], env, frame)
            if not isinstance(name, str) or not isinstance(cls_name, str):
                return UNKNOWN
            if cls_name in ("self", "static") and isinstance(frame.this, _ThisObj) and name in frame.this.props:
                return frame.this.props[name]
            owner = self.lookup_class(cls_name, frame)
            for c in self.class_chain(owner) if owner is not None else []:
                if name in c.props:
                    node = c.props[name]
                    return self.eval_static(node, c) if node is not None else None
            return UNKNOWN
        if k == "idx":
            obj = self.ev(n.a[0], env, frame)
            if n.a[1] is None:
                return UNKNOWN
            key = _norm_key(self.ev(n.a[1], env, frame))
            if isinstance(obj, dict):
                return obj.get(key, UNKNOWN if key is UNKNOWN else None)
            if isinstance(obj, str) and isinstance(key, int) and 0 <= key < len(obj):
                return obj[key]
            return UNKNOWN
        if k == "call":
            return self.sized(self.call(n, env, frame))
        if k == "mcall":
            obj = self.ev(n.a[0], env, frame)
            name = n.a[1] if isinstance(n.a[1], str) else self.ev(n.a[1], env, frame)
            if not isinstance(name, str):
                return UNKNOWN
            return self.sized(self.method(obj, name, n.a[2], env, frame, n.line))
        if k == "scall":
            return self.sized(self.static_call(n, env, frame))
        if k == "new":
            return self.new(n, env, frame)
        if k == "match":
            subject = self.ev(n.a[0], env, frame)
            for conds, value in n.a[1]:
                if conds is None:
                    return self.ev(value, env, frame)
                for c in conds:
                    cv = self.ev(c, env, frame)
                    if cv is UNKNOWN or subject is UNKNOWN:
                        return UNKNOWN
                    if self.same(cv, subject):
                        return self.ev(value, env, frame)
            return UNKNOWN
        if k == "include":
            return UNKNOWN
        return UNKNOWN

    def binary(self, n: _N, env: dict[str, Any], frame: _Frame) -> Any:
        op, left, right = n.a
        if op in ("&&", "and"):
            a = _truth(self.ev(left, env, frame))
            if a is False:
                return False
            b = _truth(self.ev(right, env, frame))
            if b is False:
                return False
            return True if a and b else UNKNOWN
        if op in ("||", "or"):
            a = _truth(self.ev(left, env, frame))
            if a is True:
                return True
            b = _truth(self.ev(right, env, frame))
            if b is True:
                return True
            return False if a is False and b is False else UNKNOWN
        if op == "??":
            a = self.ev(left, env, frame)
            if a is UNKNOWN:
                return UNKNOWN
            return a if a is not None else self.ev(right, env, frame)
        a = self.ev(left, env, frame)
        if op == "instanceof":
            return UNKNOWN
        b = self.ev(right, env, frame)
        if op == ".":
            sa, sb = _to_str(a), _to_str(b)
            if isinstance(sa, str) and isinstance(sb, str) and self.fits(chars=len(sa) + len(sb)):
                return sa + sb
            return UNKNOWN
        if a is UNKNOWN or b is UNKNOWN or isinstance(a, (_Opaque, _Raw)) or isinstance(b, (_Opaque, _Raw)):
            return UNKNOWN
        if op in ("===", "=="):
            return self.same(a, b)
        if op in ("!==", "!=", "<>"):
            return not self.same(a, b)
        if all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (a, b)):
            if op in ("+", "-", "*"):
                # int64, as PHP: a result past it is a float (finite, or INF).
                r = a + b if op == "+" else a - b if op == "-" else a * b
                return _php_int(r) if isinstance(r, int) else r
            # An int and a float are compared as two floats, as in PHP.
            fa, fb = (float(a), float(b)) if isinstance(a, float) or isinstance(b, float) else (a, b)
            if op == "<":
                return fa < fb
            if op == ">":
                return fa > fb
            if op == "<=":
                return fa <= fb
            if op == ">=":
                return fa >= fb
        if op == "+" and isinstance(a, dict) and isinstance(b, dict):
            return {**b, **a}
        return UNKNOWN

    def args(self, raw: list[tuple[str | None, _N, bool]], env: dict[str, Any], frame: _Frame
             ) -> tuple[list[Any], dict[str, Any]]:
        pos: list[Any] = []
        named: dict[str, Any] = {}
        for name, node, spread in raw:
            v = self.ev(node, env, frame)
            if spread:
                pos.extend(_values(v) or [])
            elif name is not None:
                named[name] = v
            else:
                pos.append(v)
        pos = [v if self.fits(*_size(v)) else UNKNOWN for v in pos]
        named = {k: v if self.fits(*_size(v)) else UNKNOWN for k, v in named.items()}
        return pos, named

    def constant(self, name: str) -> Any:
        lower = name.lower().lstrip("\\")
        if lower == "php_eol":
            return "\n"
        if lower in ("php_int_max", "php_int_min", "php_int_size"):
            return {"php_int_max": _INT_MAX, "php_int_min": _INT_MIN, "php_int_size": 8}[lower]
        return UNKNOWN

    def class_const(self, cls_node: _N, name: Any, env: dict[str, Any], frame: _Frame) -> Any:
        cls_name = self.class_name(cls_node, env, frame)
        if name == "class":
            if cls_name in ("self", "static"):
                return frame.cls.fqn if frame.cls else UNKNOWN
            return cls_name if isinstance(cls_name, str) else UNKNOWN
        if not isinstance(name, str) or not isinstance(cls_name, str):
            return UNKNOWN
        cls = self.lookup_class(cls_name, frame)
        if cls is None:
            return UNKNOWN
        for c in self.class_chain(cls):
            if name in c.consts:
                return self.ev(c.consts[name], {}, _Frame(c.file, c, None))
        return UNKNOWN

    def class_name(self, node: _N, env: dict[str, Any], frame: _Frame) -> Any:
        if node.k == "cls":
            return node.a[0]
        v = self.ev(node, env, frame)
        if isinstance(v, _ThisObj):
            return v.cls.fqn
        return v

    def lookup_class(self, name: str, frame: _Frame) -> _Class | None:
        if name in ("self", "static"):
            return frame.cls
        if name == "parent":
            if frame.cls is None or not frame.cls.extends:
                return None
            name = frame.cls.extends
        found = self.p.get_class(name)
        if found is None:
            found = next((c for c in frame.file.classes if c.fqn.lower() == name.lower()), None)
        return found

    # -- calls ---------------------------------------------------------------

    def call(self, n: _N, env: dict[str, Any], frame: _Frame) -> Any:
        target = n.a[0]
        pos, named = self.args(n.a[1], env, frame)
        if not isinstance(target, str):
            closure = self.ev(target, env, frame)
            if isinstance(closure, _ClosureVal):
                self.pass_refs(closure.params, n.a[1], pos, {}, env)
            return self.call_closure(closure, pos)
        name = target.lstrip("\\").lower()
        if name == "config":
            key = pos[0] if pos else named.get("key")
            default = pos[1] if len(pos) > 1 else None
            if isinstance(key, str):
                value = self.p.config(key)
                return default if value is None else value
            return UNKNOWN
        if name == "env":
            if pos and isinstance(pos[0], str):
                value = self.p.env(pos[0])
                if value is not None:
                    # Illuminate\Support\Env::get
                    special = {"true": True, "(true)": True, "false": False, "(false)": False,
                               "empty": "", "(empty)": ""}
                    return special.get(value.lower(), value)
            return pos[1] if len(pos) > 1 else None
        if name in ("database_path", "base_path", "app_path", "config_path", "storage_path", "resource_path"):
            base = {"database_path": "database", "base_path": "", "app_path": "app", "config_path": "config",
                    "storage_path": "storage", "resource_path": "resources"}[name]
            sub = pos[0] if pos and isinstance(pos[0], str) else ""
            path = self.p.root / base if base else self.p.root
            return str(path / sub) if sub else str(path)
        if name == "file_get_contents":
            if pos and isinstance(pos[0], str):
                text = self.p.read_sql(pos[0])
                return text if text is not None else UNKNOWN
            return UNKNOWN
        if name in ("collect", "collection"):
            return _Collection(pos[0] if pos and isinstance(pos[0], dict) else {})
        if name == "app" or name == "resolve":
            if not pos:
                return _App()
            if isinstance(pos[0], str):
                model = self.p.model(pos[0])
                if model is not None:
                    return _ModelObj(model)
            return OPAQUE
        if name == "array_merge":
            if not all(isinstance(a, dict) for a in pos) or not self.fits(items=sum(len(a) for a in pos)):
                return UNKNOWN
            out: dict[Any, Any] = {}
            nxt = 0
            for a in pos:
                for kk, v in a.items():
                    if isinstance(kk, int):
                        out[nxt] = v
                        nxt += 1
                    else:
                        out[kk] = v
            return out
        if name == "array_keys" and pos and isinstance(pos[0], dict):
            return _php_array(list(pos[0].keys()))
        if name == "array_values" and pos and isinstance(pos[0], dict):
            return _php_array(list(pos[0].values()))
        if name == "array_map" and len(pos) == 2 and isinstance(pos[1], dict):
            return {kk: self.call_closure(pos[0], [v]) for kk, v in pos[1].items()}
        if name == "array_filter" and pos and isinstance(pos[0], dict):
            if len(pos) == 1:
                return {kk: v for kk, v in pos[0].items() if _truth(v)}
            return {kk: v for kk, v in pos[0].items() if _truth(self.call_closure(pos[1], [v]))}
        if name == "in_array" and len(pos) >= 2 and isinstance(pos[1], dict):
            if pos[0] is UNKNOWN:
                return UNKNOWN
            return any(self.same(pos[0], v) for v in pos[1].values())
        if name == "count" and pos and isinstance(pos[0], dict):
            return len(pos[0])
        if name in ("implode", "join") and len(pos) == 2:
            glue, items = (pos[0], pos[1]) if isinstance(pos[1], dict) else (pos[1], pos[0])
            vals = _values(items)
            if isinstance(glue, str) and vals is not None:
                strs = [_to_str(v) for v in vals]
                if all(isinstance(s, str) for s in strs) and self.fits(
                        chars=sum(len(s) for s in strs) + len(glue) * len(strs)):
                    return glue.join(strs)
            return UNKNOWN
        if name == "explode" and len(pos) >= 2 and isinstance(pos[0], str) and isinstance(pos[1], str) and pos[0]:
            return _php_array(pos[1].split(pos[0]))
        if name == "sprintf" and pos and isinstance(pos[0], str):
            fmt_args = [_to_str(v) for v in pos[1:]]
            if any(not isinstance(v, str) for v in fmt_args):
                return UNKNOWN
            if not self.fits(chars=len(pos[0]) + sum(len(v) for v in fmt_args)):
                return UNKNOWN
            it = iter(fmt_args)
            try:
                return re.sub(r"%(?:[0-9]+\$)?[-+ 0]*[0-9]*(?:\.[0-9]+)?([sdu%])",
                              lambda m: "%" if m.group(1) == "%" else next(it), pos[0])
            except StopIteration:
                return UNKNOWN
        if name in ("str_replace",) and len(pos) == 3 and all(isinstance(v, str) for v in pos):
            if not pos[0]:
                return pos[2]
            grown = pos[2].count(pos[0]) * max(0, len(pos[1]) - len(pos[0]))
            return pos[2].replace(pos[0], pos[1]) if self.fits(chars=len(pos[2]) + grown) else UNKNOWN
        # strtolower, strtoupper and ucfirst change ASCII letters only; the mb_
        # functions all of them.
        if name in ("strtolower", "mb_strtolower") and pos and isinstance(pos[0], str):
            return pos[0].translate(_ASCII_LOWER) if name == "strtolower" else pos[0].lower()
        if name in ("strtoupper", "mb_strtoupper") and pos and isinstance(pos[0], str):
            return pos[0].translate(_ASCII_UPPER) if name == "strtoupper" else pos[0].upper()
        if name == "ucfirst" and pos and isinstance(pos[0], str):
            return _php_ucfirst(pos[0])
        if name == "trim" and pos and isinstance(pos[0], str):
            chars = pos[1] if len(pos) > 1 else " \t\n\r\0\x0b"
            # A character list with a range (a..z) isn't read.
            return pos[0].strip(chars) if isinstance(chars, str) and ".." not in chars else UNKNOWN
        if name in ("is_null",) and pos:
            return UNKNOWN if pos[0] is UNKNOWN else pos[0] is None
        if name in ("is_array",) and pos:
            return UNKNOWN if pos[0] is UNKNOWN else isinstance(pos[0], dict)
        if name in ("is_string",) and pos:
            return UNKNOWN if pos[0] is UNKNOWN else isinstance(pos[0], str)
        if name in ("str_contains", "str_starts_with", "str_ends_with") and len(pos) == 2 \
                and all(isinstance(v, str) for v in pos):
            return {"str_contains": pos[1] in pos[0], "str_starts_with": pos[0].startswith(pos[1]),
                    "str_ends_with": pos[0].endswith(pos[1])}[name]
        if name == "class_basename" and pos and isinstance(pos[0], str):
            return class_basename(pos[0])
        if name in ("str_plural",) and pos and isinstance(pos[0], str):
            return plural(pos[0])
        if name in ("str_snake", "snake_case") and pos and isinstance(pos[0], str):
            return snake(pos[0])
        if name in ("class_exists", "function_exists", "method_exists", "defined"):
            return UNKNOWN
        if name == "value" and pos:
            # Illuminate\Support\helpers value(): a closure is called.
            return self.call_closure(pos[0], pos[1:]) if isinstance(pos[0], _ClosureVal) else pos[0]
        if name == "rescue" and pos:
            # rescue(): the callback runs; a failure would only be reported.
            return self.call_closure(pos[0], [])
        if name == "tap" and len(pos) > 1:
            self.call_closure(pos[1], [pos[0]])
            return pos[0]
        if name in ("now", "today", "info", "logger", "dump", "dd", "event", "dispatch", "cache",
                    "session", "request", "auth", "trans", "__", "report", "tap", "optional"):
            return OPAQUE
        func = self.p.function(name)
        if func is not None:
            method = _Method(name, func.a[1], func.a[2], func.line)
            self.pass_refs(method.params, n.a[1], pos, named, env)
            return self.invoke(method, pos, None, frame.cls or _Class("", "", "class", None, 0, frame.file), named)
        return UNKNOWN

    def static_call(self, n: _N, env: dict[str, Any], frame: _Frame) -> Any:
        cls_node, name, raw_args = n.a
        cls_name = self.class_name(cls_node, env, frame)
        if not isinstance(name, str):
            return UNKNOWN
        pos, named = self.args(raw_args, env, frame)
        if not isinstance(cls_name, str):
            return UNKNOWN
        base = class_basename(cls_name).lower()
        lname = name.lower()
        if base == "schema" and (cls_name.lower() in ("schema", "illuminate\\support\\facades\\schema")
                                 or cls_name.lower().endswith("\\schema")):
            conn = self.this_connection(frame)
            return self.schema_method(_SchemaBuilder(conn), lname, pos, named, frame, n.line)
        if base == "db" and (cls_name.lower() in ("db", "illuminate\\support\\facades\\db")
                             or cls_name.lower().endswith("\\db")):
            return self.db_method(_Connection(self.this_connection(frame)), lname, pos, named, frame, n.line)
        if base == "arr" and cls_name.lower() in ("arr", "illuminate\\support\\arr") and pos:
            values = _values(pos[0])
            if values is not None and lname in ("first", "last") and len(pos) == 1:
                if not values:
                    return None
                return values[0] if lname == "first" else values[-1]
            if isinstance(pos[0], dict) and lname == "get" and len(pos) > 1 and isinstance(pos[1], (str, int)):
                current: Any = pos[0]
                for part in str(pos[1]).split("."):
                    if not isinstance(current, dict):
                        return pos[2] if len(pos) > 2 else None
                    current = current.get(_norm_key(part), None)
                return current if current is not None else (pos[2] if len(pos) > 2 else None)
            if lname == "wrap" and pos[0] is not UNKNOWN:
                if isinstance(pos[0], dict):
                    return pos[0]
                return {} if pos[0] is None else _php_array([pos[0]])
            return UNKNOWN
        if base in ("str", "stringable") and cls_name.lower().startswith(("illuminate\\support", "str")):
            arg = pos[0] if pos else None
            if isinstance(arg, str):
                if lname == "plural":
                    return plural(arg)
                if lname == "snake":
                    return snake(arg)
                if lname == "pluralstudly":
                    return plural_studly(arg)
                if lname == "lower":
                    return arg.lower()
                if lname == "studly":
                    # explode(' ', str_replace(['-', '_'], ' ', $value)), each Str::ucfirst
                    return "".join(_ucfirst(w) for w in re.split(r"[ _-]", arg))
            return UNKNOWN
        if base == "app" and lname == "environment":
            return False if pos else "production"
        if base == "app" and lname in ("runningunittests", "runninginconsole"):
            return False
        if base == "config" and lname == "get" and pos and isinstance(pos[0], str):
            value = self.p.config(pos[0])
            return (pos[1] if len(pos) > 1 else None) if value is None else value
        if cls_name in ("self", "static", "parent") or self.lookup_class(cls_name, frame) is frame.cls:
            target = self.lookup_class(cls_name, frame)
            if target is not None:
                method = self.find_method(target, name)
                if method is not None:
                    self.pass_refs(method.params, raw_args, pos, named, env)
                    return self.invoke(method, pos, frame.this, target, named)
            return UNKNOWN
        model = self.p.model(cls_name)
        if model is not None:
            return OPAQUE
        return UNKNOWN

    def this_connection(self, frame: _Frame) -> str | None:
        this = frame.this
        if isinstance(this, _ThisObj):
            conn = this.props.get("connection")
            if isinstance(conn, str):
                return conn
        return None

    def new(self, n: _N, env: dict[str, Any], frame: _Frame) -> Any:
        target, raw_args = n.a
        pos, _named = self.args(raw_args, env, frame)
        if isinstance(target, _Class):
            return _ThisObj(target, {})
        name = target if isinstance(target, str) else self.ev(target, env, frame)
        if not isinstance(name, str):
            return OPAQUE
        if class_basename(name).lower() == "expression" and pos:
            return _Raw(str(pos[0])) if isinstance(pos[0], (str, int, float)) else UNKNOWN
        model = self.p.model(name)
        if model is not None:
            return _ModelObj(model)
        cls = self.lookup_class(name, frame)
        if cls is not None:
            return self.instantiate(cls)
        return OPAQUE

    def method(self, obj: Any, name: str, raw_args: list[tuple[str | None, _N, bool]],
               env: dict[str, Any], frame: _Frame, line: int) -> Any:
        lname = name.lower()
        if isinstance(obj, _Blueprint):
            # Closures given to Blueprint::after run with the blueprint.
            pos, named = self.args(raw_args, env, frame)
            return self.blueprint_method(obj, lname, pos, named, line)
        pos, named = self.args(raw_args, env, frame)
        if isinstance(obj, _ColumnDef):
            return self.column_method(obj, lname, pos, named, line)
        if isinstance(obj, _ForeignDef):
            return self.foreign_method(obj, lname, pos)
        if isinstance(obj, _Fluent):
            obj.attrs[name] = pos[0] if pos else True
            return obj
        if isinstance(obj, _SchemaBuilder):
            return self.schema_method(obj, lname, pos, named, frame, line)
        if isinstance(obj, _Connection):
            return self.db_method(obj, lname, pos, named, frame, line)
        if isinstance(obj, _ThisObj):
            method = self.find_method(obj.cls, name)
            if method is not None:
                self.pass_refs(method.params, raw_args, pos, named, env)
                return self.invoke(method, pos, obj, obj.cls, named)
            if lname == "getconnection":
                conn = obj.props.get("connection")
                return conn if isinstance(conn, str) else None
            return UNKNOWN
        if isinstance(obj, _ModelObj):
            m = obj.model
            if lname == "gettable":
                return m.table()
            if lname == "getkeyname":
                return m.key_name()
            if lname == "getforeignkey":
                return m.foreign_key()
            if lname == "getkeytype":
                return m.key_type()
            if lname == "getincrementing":
                return m.incrementing()
            if lname == "getqualifiedkeyname":
                return f"{m.table()}.{m.key_name()}"
            if lname == "getconnectionname":
                return None
            return OPAQUE
        if isinstance(obj, _App):
            if lname == "environment":
                return False if pos else "production"
            if lname in ("runningunittests", "runninginconsole", "islocal", "isproduction"):
                return lname == "isproduction"
            if lname == "make" and pos and isinstance(pos[0], str):
                model = self.p.model(pos[0])
                return _ModelObj(model) if model is not None else OPAQUE
            return OPAQUE
        if isinstance(obj, _Collection):
            return obj.call(self, lname, pos)
        if isinstance(obj, _ClosureVal) and lname in ("call", "__invoke"):
            return self.call_closure(obj, pos[1:] if lname == "call" else pos)
        if isinstance(obj, _Opaque):
            return OPAQUE
        return UNKNOWN

    # -- Schema and DB ---------------------------------------------------------

    @staticmethod
    def introspect(tbl: _Tbl, name: str, driver: Any) -> Any:
        """``Schema::getIndexes()`` / ``getIndexListing()`` / ``getForeignKeys()``
        / ``getColumns()`` answered from the schema built so far, in the
        shape the grammars return."""
        if name == "getforeignkeys":
            return _php_array([
                {"name": fk.name, "columns": _php_array(fk.columns), "foreign_schema": None,
                 "foreign_table": fk.table, "foreign_columns": _php_array(fk.references),
                 "on_update": "no action", "on_delete": (fk.on_delete or "no action").lower()}
                for fk in tbl.fks])
        if name == "getcolumns":
            return _php_array([
                {"name": c.name, "type_name": _render_type(c.attrs), "type": _render_type(c.attrs),
                 "nullable": _nullable(c.attrs), "default": c.attrs.get("default"),
                 "auto_increment": c.attrs.get("autoIncrement") is True, "comment": c.attrs.get("comment"),
                 "generation": None}
                for c in tbl.columns.values()])
        rows: list[dict[str, Any]] = []
        if tbl.primary:
            rows.append({"name": f"{tbl.name}_pkey" if driver == "pgsql" else "primary",
                         "columns": list(tbl.primary), "unique": True, "primary": True, "type": "btree"})
        for index in tbl.indexes.values():
            rows.append({"name": index.name, "columns": list(index.columns),
                         "unique": index.kind in ("unique", "primary"), "primary": False,
                         "type": {"fulltext": "fulltext", "spatialIndex": "spatial"}.get(index.kind, "btree")})
        if driver in ("mysql", "mariadb"):
            # InnoDB adds an index, named after the constraint, for a foreign
            # key whose columns no index starts with.
            for fk in tbl.fks:
                if fk.name and not any(r["columns"][:len(fk.columns)] == list(fk.columns) for r in rows):
                    rows.append({"name": fk.name, "columns": list(fk.columns), "unique": False, "primary": False,
                                 "type": "btree"})
        if name == "getindexlisting":
            return _php_array([r["name"] for r in rows])
        return _php_array([
            {"name": r["name"], "columns": _php_array(r["columns"]), "type": r["type"],
             "unique": r["unique"], "primary": r["primary"]} for r in rows])

    def schema_method(self, b: _SchemaBuilder, name: str, pos: list[Any], named: dict[str, Any],
                      frame: _Frame, line: int) -> Any:
        state = self.p.schema
        file = str(frame.file.path)
        table = pos[0] if pos else named.get("table")
        if name in ("create", "table"):
            callback = pos[1] if len(pos) > 1 else named.get("callback")
            if not isinstance(table, str):
                return None
            bp = _Blueprint(table=table, creating=name == "create", line=line, file=file, connection=b.connection)
            self.call_closure(callback, [bp])
            self.p.build(bp)
            return None
        if name in ("drop", "dropifexists"):
            if isinstance(table, str):
                state.drop(table)
            return None
        if name == "dropcolumns" and isinstance(table, str):
            cols = _columns_arg(pos[1] if len(pos) > 1 else None)
            tbl = state.get(table)
            if tbl is not None and cols:
                for c in cols:
                    tbl.drop_column(c)
            return None
        if name == "rename" and len(pos) == 2 and all(isinstance(v, str) for v in pos):
            state.rename(pos[0], pos[1])
            return None
        if name == "hastable":
            return table in state.tables if isinstance(table, str) else UNKNOWN
        if name == "hascolumn":
            tbl = state.get(table) if isinstance(table, str) else None
            column = pos[1] if len(pos) > 1 else None
            if not isinstance(column, str) or not isinstance(table, str):
                return UNKNOWN
            if tbl is None:
                return False
            return column.lower() in {c.lower() for c in tbl.columns}
        if name == "hascolumns":
            tbl = state.get(table) if isinstance(table, str) else None
            cols = _columns_arg(pos[1] if len(pos) > 1 else None)
            if cols is None or not isinstance(table, str):
                return UNKNOWN
            have = {c.lower() for c in tbl.columns} if tbl else set()
            return all(c.lower() in have for c in cols)
        if name == "hasindex":
            tbl = state.get(table) if isinstance(table, str) else None
            index = pos[1] if len(pos) > 1 else None
            if tbl is None:
                return False if isinstance(table, str) else UNKNOWN
            # Builder::hasIndex: by name or by the exact column list, and of
            # the type asked for (primary, unique, or the index's own type).
            kind = pos[2] if len(pos) > 2 else named.get("type")
            if kind is not None and not isinstance(kind, str):
                return UNKNOWN
            cols = None if isinstance(index, str) else _columns_arg(index)
            if not isinstance(index, str) and cols is None:
                return UNKNOWN
            wanted = kind.lower() if kind else None
            for row in self.introspect(tbl, "getindexes", self.p.driver(b.connection)).values():
                if isinstance(index, str):
                    hit = row["name"].lower() == index.lower() or (
                        row["primary"] and bool(tbl.primary_name) and index.lower() == tbl.primary_name.lower())
                else:
                    hit = list(row["columns"].values()) == cols
                if hit and (wanted is None or (wanted == "primary" and row["primary"])
                            or (wanted == "unique" and row["unique"]) or wanted == row["type"]):
                    return True
            return False
        if name in ("getcolumnlisting",):
            tbl = state.get(table) if isinstance(table, str) else None
            return _php_array(list(tbl.columns)) if tbl else {}
        if name in ("getindexes", "getindexlisting", "getforeignkeys", "getcolumns"):
            tbl = state.get(table) if isinstance(table, str) else None
            if tbl is None:
                return {}
            return self.introspect(tbl, name, self.p.driver(b.connection))
        if name in ("whentablehascolumn", "whentabledoesnthavecolumn"):
            column = pos[1] if len(pos) > 1 else None
            callback = pos[2] if len(pos) > 2 else None
            tbl = state.get(table) if isinstance(table, str) else None
            if not isinstance(table, str) or not isinstance(column, str):
                return None
            has = tbl is not None and column.lower() in {c.lower() for c in tbl.columns}
            if has == (name == "whentablehascolumn"):
                bp = _Blueprint(table=table, creating=False, line=line, file=file, connection=b.connection)
                self.call_closure(callback, [bp])
                self.p.build(bp)
            return None
        if name == "connection":
            conn = pos[0] if pos else None
            return _SchemaBuilder(conn if isinstance(conn, str) else b.connection)
        if name in ("withoutforeignkeyconstraints",):
            self.call_closure(pos[0] if pos else None, [])
            return None
        if name == "defaultstringlength" and pos and isinstance(pos[0], int):
            self.p.string_length = pos[0]
            return None
        if name in ("morphusinguuids", "morphusingulids"):
            self.p.morph_key = "uuid" if name == "morphusinguuids" else "ulid"
            return None
        if name == "defaultmorphkeytype" and pos and isinstance(pos[0], str):
            self.p.morph_key = pos[0]
            return None
        if name == "getconnection":
            return _Connection(b.connection)
        if name == "dropalltables":
            state.tables.clear()
            return None
        return None

    def db_method(self, c: _Connection, name: str, pos: list[Any], named: dict[str, Any],
                  frame: _Frame, line: int) -> Any:
        if name in ("statement", "unprepared"):
            sql = pos[0] if pos else named.get("query")
            if isinstance(sql, _Raw):
                sql = sql.sql
            if isinstance(sql, str):
                _SqlApplier(self.p.schema, str(frame.file.path), c.name, self.p.driver(c.name),
                            self.p.default_connection()).apply(sql, line)
            return True
        if name == "raw":
            return _Raw(str(pos[0])) if pos and isinstance(pos[0], (str, int, float)) else UNKNOWN
        if name == "getdrivername":
            return self.p.driver(c.name)
        if name == "connection":
            conn = pos[0] if pos else None
            return _Connection(conn if isinstance(conn, str) else c.name)
        if name == "getschemabuilder":
            return _SchemaBuilder(c.name)
        if name in ("transaction",):
            self.call_closure(pos[0] if pos else None, [c])
            return None
        if name == "gettableprefix":
            return ""
        if name == "getname":
            return c.name or self.p.default_connection()
        if name == "getconfig" and pos and isinstance(pos[0], str):
            if pos[0] == "driver":
                return self.p.driver(c.name)
            return UNKNOWN
        if name == "getpdo":
            return OPAQUE
        return OPAQUE

    # -- Blueprint -------------------------------------------------------------

    def add_column(self, bp: _Blueprint, attrs: dict[str, Any], line: int, foreign_id: bool = False) -> _ColumnDef:
        col = _ColumnDef(attrs=attrs, line=line, blueprint=bp, foreign_id=foreign_id)
        bp.columns.append(col)
        if not bp.creating:
            bp.commands.append(col)
        if bp.after:
            col.attrs["after"] = bp.after
            bp.after = attrs.get("name")
        return col

    def command(self, bp: _Blueprint, name: str, line: int, **params: Any) -> _Fluent:
        cmd = _Fluent({"name": name, **params}, line)
        bp.commands.append(cmd)
        return cmd

    def index_command(self, bp: _Blueprint, kind: str, columns: Any, index: Any, line: int) -> _Fluent:
        cols = _columns_arg(columns) or []
        name = index if isinstance(index, str) and index else _index_name(bp.table, kind, cols)
        return self.command(bp, kind, line, index=name, columns=cols)

    def drop_index_command(self, bp: _Blueprint, command: str, kind: str, index: Any, line: int) -> _Fluent:
        cols = _columns_arg(index) if isinstance(index, dict) else None
        if cols is not None:
            return self.command(bp, command, line, index=_index_name(bp.table, kind, cols), columns=cols)
        return self.command(bp, command, line, index=index if isinstance(index, str) else None, columns=[])

    def blueprint_method(self, bp: _Blueprint, name: str, pos: list[Any], named: dict[str, Any], line: int) -> Any:
        sig = _BLUEPRINT_SIGNATURES.get(name)
        a: dict[str, Any] = {}
        if sig is not None:
            for i, pname in enumerate(sig):
                if i < len(pos):
                    a[pname] = pos[i]
                elif pname in named:
                    a[pname] = named[pname]
            if name in ("dropcolumn", "dropcolumns"):
                a["columns"] = pos[0] if len(pos) == 1 else _php_array(pos)
        col = a.get("column")
        p = self.p

        def column(kind: str, column_name: Any = col, **params: Any) -> Any:
            if not isinstance(column_name, str):
                return _ColumnDef(attrs={"type": kind}, line=line, blueprint=bp)
            return self.add_column(bp, {"type": kind, "name": column_name, **params}, line)

        if name in _INT_TYPES:
            return column(_INT_TYPES[name], autoIncrement=a.get("autoIncrement") is True,
                          unsigned=a.get("unsigned") is True)
        if name in _UNSIGNED_INT_TYPES:
            return column(_UNSIGNED_INT_TYPES[name], autoIncrement=a.get("autoIncrement") is True, unsigned=True)
        if name in _INCREMENTS:
            if name == "id" and "column" not in a:
                col = "id"
            return column(_INCREMENTS[name], col, autoIncrement=True, unsigned=True)
        if name == "string":
            length = a.get("length") or p.string_length
            return column("string", length=length)
        if name == "char":
            length = a.get("length")
            return column("char", length=p.string_length if length is None else length)
        if name in ("tinytext", "text", "mediumtext", "longtext", "boolean", "json", "jsonb", "date", "year",
                    "tsvector", "double", "unsignedfloat", "unsigneddouble"):
            kind = {"tinytext": "tinyText", "mediumtext": "mediumText", "longtext": "longText",
                    "unsignedfloat": "float", "unsigneddouble": "double"}.get(name, name)
            params: dict[str, Any] = {}
            if name.startswith("unsigned"):
                params["unsigned"] = True
            return column(kind, **params)
        if name == "float":
            # float($column, $precision = 53) since Laravel 11; before it,
            # float($column, $total = 8, $places = 2).
            if p.version >= 11:
                return column("float", precision=a.get("precision", 53))
            return column("float", total=pos[1] if len(pos) > 1 else named.get("total", 8),
                          places=pos[2] if len(pos) > 2 else named.get("places", 2))
        if name in ("decimal", "unsigneddecimal"):
            return column("decimal", total=a.get("total", 8), places=a.get("places", 2),
                          unsigned=name == "unsigneddecimal" or a.get("unsigned") is True)
        if name in ("enum", "set"):
            return column(name, allowed=a.get("allowed"))
        if name in ("datetime", "datetimetz", "time", "timetz", "timestamp", "timestamptz"):
            kind = {"datetime": "dateTime", "datetimetz": "dateTimeTz", "timetz": "timeTz",
                    "timestamptz": "timestampTz"}.get(name, name)
            return column(kind, precision=a.get("precision"))
        if name in ("timestamps", "nullabletimestamps", "timestampstz", "nullabletimestampstz", "datetimes"):
            kind = "timestampTz" if "tz" in name else "dateTime" if name == "datetimes" else "timestamp"
            for c in ("created_at", "updated_at"):
                column(kind, c, precision=a.get("precision"), nullable=True)
            return OPAQUE
        if name in ("softdeletes", "softdeletestz", "softdeletesdatetime"):
            kind = {"softdeletes": "timestamp", "softdeletestz": "timestampTz", "softdeletesdatetime": "dateTime"}[name]
            return column(kind, a.get("column", "deleted_at"), precision=a.get("precision"), nullable=True)
        if name == "binary":
            return column("binary", length=a.get("length"), fixed=a.get("fixed") is True)
        if name in ("uuid", "ipaddress", "macaddress"):
            kind = {"uuid": "uuid", "ipaddress": "ipAddress", "macaddress": "macAddress"}[name]
            default_name = {"uuid": "uuid", "ipaddress": "ip_address", "macaddress": "mac_address"}[name]
            return column(kind, a.get("column", default_name))
        if name == "ulid":
            return column("char", a.get("column", "ulid"), length=a.get("length", 26))
        if name in ("foreignid", "foreignuuid", "foreignulid"):
            if not isinstance(col, str):
                return _ColumnDef(attrs={}, line=line, blueprint=bp, foreign_id=True)
            attrs: dict[str, Any] = {"type": "bigInteger", "name": col, "autoIncrement": False, "unsigned": True}
            if name == "foreignuuid":
                attrs = {"type": "uuid", "name": col}
            elif name == "foreignulid":
                attrs = {"type": "char", "name": col, "length": a.get("length", 26)}
            return self.add_column(bp, attrs, line, foreign_id=True)
        if name in ("foreignidfor", "foreignuuidfor", "foreignulidfor"):
            model = p.model(a.get("model")) if isinstance(a.get("model"), str) else None
            model_obj = a.get("model")
            if isinstance(model_obj, _ModelObj):
                model = model_obj.model
            given = a.get("column")
            if model is None:
                if not isinstance(given, str):
                    if isinstance(a.get("model"), str):
                        given = f"{snake(class_basename(a['model']))}_id"
                    else:
                        return _ColumnDef(attrs={}, line=line, blueprint=bp, foreign_id=True)
                # A package model (Passport, Sanctum, ...): its table is known.
                model_name = a.get("model")
                fqn = model_name.lstrip("\\").lower() if isinstance(model_name, str) else ""
                spec = _MODEL_BASES.get(fqn)
                uuid_key = fqn == "laravel\\passport\\client" and (p.package_major("laravel/passport") or 0) >= 13
                kind = "foreignuuid" if uuid_key and name == "foreignidfor" else (
                    "foreignid" if name == "foreignidfor" else name[:-3])
                colref = self.blueprint_method(bp, kind, [given], {}, line)
                if spec and isinstance(colref, _ColumnDef) and p.version >= 11:
                    colref.attrs["table"] = p.vendor_table(spec)
                    colref.attrs["referencesModelColumn"] = "id"
                return colref
            column_name = given if isinstance(given, str) else model.foreign_key()
            if name == "foreignidfor":
                if model.key_type() in ("int", "integer") and (p.version >= 11 or model.incrementing()):
                    kind = "foreignid"
                elif model.unique_id_kind() == "ulid":
                    kind = "foreignulid"
                else:
                    kind = "foreignuuid"
            else:
                kind = name[:-3]
            colref = self.blueprint_method(bp, kind, [column_name], {}, line)
            if isinstance(colref, _ColumnDef) and p.version >= 11:
                colref.attrs["table"] = model.table()
                colref.attrs["referencesModelColumn"] = model.key_name()
            return colref
        if name in ("geometry", "geography", "point", "linestring", "polygon", "geometrycollection",
                    "multipoint", "multilinestring", "multipolygon", "multipolygonz", "pointz"):
            return column(name if name in ("geometry", "geography") else "geometry",
                          subtype=a.get("subtype") if name in ("geometry", "geography") else name)
        if name == "computed":
            return column("computed", expression=a.get("expression"))
        if name == "vector":
            return column("vector", dimensions=a.get("dimensions"))
        if name in _MORPHS:
            morph_name = a.get("name")
            if not isinstance(morph_name, str):
                return None
            kind, nullable = _MORPHS[name]
            if kind == "":
                kind = {"uuid": "uuid", "ulid": "ulid"}.get(p.morph_key, "numeric")
            extra = {"nullable": True} if nullable else {}
            self.add_column(bp, {"type": "string", "name": f"{morph_name}_type", "length": p.string_length, **extra}, line)
            if kind == "uuid":
                self.add_column(bp, {"type": "uuid", "name": f"{morph_name}_id", **extra}, line)
            elif kind == "ulid":
                self.add_column(bp, {"type": "char", "name": f"{morph_name}_id", "length": 26, **extra}, line)
            else:
                self.add_column(bp, {"type": "bigInteger", "name": f"{morph_name}_id", "autoIncrement": False,
                                     "unsigned": True, **extra}, line)
            self.index_command(bp, "index", [f"{morph_name}_type", f"{morph_name}_id"], a.get("indexName"), line)
            return None
        if name == "remembertoken":
            return self.add_column(bp, {"type": "string", "name": "remember_token", "length": 100, "nullable": True}, line)
        if name == "rawcolumn":
            return column("raw", definition=a.get("definition"))
        if name in ("primary", "unique", "index", "fulltext", "spatialindex", "vectorindex"):
            kind = {"fulltext": "fulltext", "spatialindex": "spatialIndex", "vectorindex": "vectorIndex"}.get(name, name)
            return self.index_command(bp, kind, a.get("columns"), a.get("name"), line)
        if name == "rawindex":
            # Blueprint::rawIndex: index([new Expression($expression)], $name).
            # Plain columns (with ASC / DESC) are listed as columns, anything
            # else as the expression itself.
            expression = a.get("expression")
            expression = expression.sql if isinstance(expression, _Raw) else expression
            if not isinstance(expression, str):
                return None
            parts = [p.strip(_SQL_SPACE) for p in expression.split(",")]
            plain = [re.fullmatch(rf"[`\"]?({_SQL_W}+)[`\"]?(?:\s+(?:asc|desc))?", p, re.I | re.A) for p in parts]
            columns = [m.group(1) for m in plain if m] if all(plain) else [expression.strip(_SQL_SPACE)]
            return self.command(bp, "index", line, index=a.get("name"), columns=columns, raw=True)
        if name == "foreign":
            cols = _columns_arg(a.get("columns")) or []
            index = a.get("name")
            fk = _ForeignDef({"name": "foreign", "index": index if isinstance(index, str) and index
                              else _index_name(bp.table, "foreign", cols), "columns": cols}, line)
            bp.commands.append(fk)
            return fk
        if name in ("dropcolumn", "dropcolumns"):
            dropped = _columns_arg(a.get("columns"))
            if dropped:
                self.command(bp, "dropColumn", line, columns=dropped)
            return None
        if name == "renamecolumn":
            self.command(bp, "renameColumn", line, **{"from": a.get("from"), "to": a.get("to")})
            return None
        if name in ("dropprimary", "dropunique", "dropindex", "dropfulltext", "dropspatialindex", "dropforeign",
                    "dropvectorindex"):
            kind = {"dropprimary": "primary", "dropunique": "unique", "dropindex": "index", "dropfulltext": "fulltext",
                    "dropspatialindex": "spatialIndex", "dropforeign": "foreign", "dropvectorindex": "vectorIndex"}[name]
            command = {"dropprimary": "dropPrimary", "dropunique": "dropUnique", "dropindex": "dropIndex",
                       "dropfulltext": "dropFullText", "dropspatialindex": "dropSpatialIndex",
                       "dropforeign": "dropForeign", "dropvectorindex": "dropVectorIndex"}[name]
            return self.drop_index_command(bp, command, kind, a.get("index"), line)
        if name == "dropconstrainedforeignid":
            if isinstance(col, str):
                self.drop_index_command(bp, "dropForeign", "foreign", _php_array([col]), line)
                self.command(bp, "dropColumn", line, columns=[col])
            return None
        if name in ("dropforeignidfor", "dropconstrainedforeignidfor"):
            model = p.model(a.get("model")) if isinstance(a.get("model"), str) else None
            given = a.get("column")
            dropped_name = given if isinstance(given, str) else (model.foreign_key() if model else None)
            if isinstance(dropped_name, str):
                if name == "dropconstrainedforeignidfor":
                    self.drop_index_command(bp, "dropForeign", "foreign", _php_array([dropped_name]), line)
                self.command(bp, "dropColumn", line, columns=[dropped_name])
            return None
        if name == "renameindex":
            self.command(bp, "renameIndex", line, **{"from": a.get("from"), "to": a.get("to")})
            return None
        if name in ("droptimestamps", "droptimestampstz"):
            self.command(bp, "dropColumn", line, columns=["created_at", "updated_at"])
            return None
        if name in ("dropsoftdeletes", "dropsoftdeletestz"):
            self.command(bp, "dropColumn", line, columns=[a.get("column", "deleted_at")])
            return None
        if name == "dropremembertoken":
            self.command(bp, "dropColumn", line, columns=["remember_token"])
            return None
        if name == "dropmorphs":
            morph_name = a.get("name")
            if isinstance(morph_name, str):
                cols = [f"{morph_name}_type", f"{morph_name}_id"]
                self.drop_index_command(bp, "dropIndex", "index",
                                        a.get("indexName") if isinstance(a.get("indexName"), str) else _php_array(cols),
                                        line)
                self.command(bp, "dropColumn", line, columns=cols)
            return None
        if name == "rename":
            self.command(bp, "rename", line, to=a.get("to"))
            return None
        if name in ("drop", "dropifexists"):
            self.command(bp, "drop", line)
            return None
        if name == "create":
            bp.creating = True
            bp.commands = [c for c in bp.commands if not isinstance(c, _ColumnDef)]
            return None
        if name == "after":
            closure = pos[1] if len(pos) > 1 else None
            bp.after = pos[0] if pos and isinstance(pos[0], str) else None
            self.call_closure(closure, [bp])
            bp.after = None
            return None
        if name == "removecolumn":
            target = pos[0] if pos else None
            bp.columns = [c for c in bp.columns if c.attrs.get("name") != target]
            bp.commands = [c for c in bp.commands if not (isinstance(c, _ColumnDef) and c.attrs.get("name") == target)]
            return bp
        if name in ("gettable",):
            return bp.table
        if name in ("engine", "charset", "collation", "temporary", "comment", "innodb"):
            return None
        if name in ("addcolumn",):
            raw_kind = pos[0] if pos else None
            cname = pos[1] if len(pos) > 1 else None
            extra = pos[2] if len(pos) > 2 and isinstance(pos[2], dict) else {}
            if isinstance(raw_kind, str) and isinstance(cname, str):
                return self.add_column(bp, {"type": raw_kind, "name": cname, **{str(kk): v for kk, v in extra.items()}}, line)
            return None
        return UNKNOWN

    def column_method(self, col: _ColumnDef, name: str, pos: list[Any], named: dict[str, Any], line: int) -> Any:
        if col.foreign_id and name in ("constrained", "references"):
            bp = col.blueprint
            cname = col.attrs.get("name")
            if not isinstance(cname, str):
                return _ForeignDef({}, line)
            if name == "constrained":
                table = pos[0] if pos else named.get("table")
                column = pos[1] if len(pos) > 1 else named.get("column")
                index = pos[2] if len(pos) > 2 else named.get("indexName")
                if table is None:
                    table = col.attrs.get("table")
                if column is None:
                    column = col.attrs.get("referencesModelColumn") or "id"
                if table is None and isinstance(column, str):
                    stem = cname[: cname.rfind("_" + column)] if ("_" + column) in cname else cname
                    table = plural(stem)
                fk = self.blueprint_method(bp, "foreign", [cname, index], {}, line)
                fk.attrs["references"] = column
                fk.attrs["on"] = table
                return fk
            column = pos[0] if pos else named.get("column")
            index = pos[1] if len(pos) > 1 else named.get("indexName")
            fk = self.blueprint_method(bp, "foreign", [cname, index], {}, line)
            fk.attrs["references"] = column
            return fk
        if name == "nullable":
            value = pos[0] if pos else named.get("value", True)
            col.attrs["nullable"] = True if value is UNKNOWN else _truth(value) is not False
            return col
        if name == "after":
            col.attrs["after"] = pos[0] if pos else None
            return col
        col.attrs[_FLUENT_CASE.get(name, name)] = pos[0] if pos else (
            next(iter(named.values())) if named else True)
        return col

    def foreign_method(self, fk: _ForeignDef, name: str, pos: list[Any]) -> Any:
        actions = {"cascadeondelete": "cascade", "restrictondelete": "restrict", "nullondelete": "set null",
                   "noactionondelete": "no action"}
        if name in actions:
            fk.attrs["onDelete"] = actions[name]
        elif name == "ondelete":
            fk.attrs["onDelete"] = pos[0] if pos else None
        elif name in ("references", "on"):
            fk.attrs[name] = pos[0] if pos else None
        else:
            fk.attrs[name] = pos[0] if pos else True
        return fk


_FLUENT_CASE = {"autoincrement": "autoIncrement", "usecurrent": "useCurrent", "usecurrentonupdate": "useCurrentOnUpdate",
                "storedas": "storedAs", "virtualas": "virtualAs", "fulltext": "fulltext", "spatialindex": "spatialIndex",
                "generatedas": "generatedAs"}
_INT_TYPES = {"integer": "integer", "tinyinteger": "tinyInteger", "smallinteger": "smallInteger",
              "mediuminteger": "mediumInteger", "biginteger": "bigInteger"}
_UNSIGNED_INT_TYPES = {"unsignedinteger": "integer", "unsignedtinyinteger": "tinyInteger",
                       "unsignedsmallinteger": "smallInteger", "unsignedmediuminteger": "mediumInteger",
                       "unsignedbiginteger": "bigInteger"}
_INCREMENTS = {"id": "bigInteger", "increments": "integer", "integerincrements": "integer",
               "tinyincrements": "tinyInteger", "smallincrements": "smallInteger",
               "mediumincrements": "mediumInteger", "bigincrements": "bigInteger"}
_SERIALS = frozenset({"bigInteger", "integer", "mediumInteger", "smallInteger", "tinyInteger"})
_MORPHS = {"morphs": ("", False), "nullablemorphs": ("", True), "numericmorphs": ("numeric", False),
           "nullablenumericmorphs": ("numeric", True), "uuidmorphs": ("uuid", False),
           "nullableuuidmorphs": ("uuid", True), "ulidmorphs": ("ulid", False), "nullableulidmorphs": ("ulid", True)}
# Parameter names of the Blueprint methods, for positional and named arguments.
_BLUEPRINT_SIGNATURES: dict[str, tuple[str, ...]] = {
    **{k: ("column", "autoIncrement", "unsigned") for k in _INT_TYPES},
    **{k: ("column", "autoIncrement") for k in _UNSIGNED_INT_TYPES},
    **{k: ("column",) for k in _INCREMENTS},
    "string": ("column", "length"), "char": ("column", "length"),
    **{k: ("column",) for k in ("tinytext", "text", "mediumtext", "longtext", "boolean", "json", "jsonb",
                                 "date", "year", "tsvector", "double", "unsignedfloat", "unsigneddouble",
                                 "uuid", "ipaddress", "macaddress", "foreignid", "foreignuuid",
                                 "remembertoken", "dropconstrainedforeignid")},
    "float": ("column", "precision"),
    "decimal": ("column", "total", "places", "unsigned"), "unsigneddecimal": ("column", "total", "places"),
    "enum": ("column", "allowed"), "set": ("column", "allowed"),
    **{k: ("column", "precision") for k in ("datetime", "datetimetz", "time", "timetz", "timestamp", "timestamptz")},
    **{k: ("precision",) for k in ("timestamps", "nullabletimestamps", "timestampstz", "nullabletimestampstz",
                                    "datetimes")},
    **{k: ("column", "precision") for k in ("softdeletes", "softdeletestz", "softdeletesdatetime")},
    "binary": ("column", "length", "fixed"), "ulid": ("column", "length"), "foreignulid": ("column", "length"),
    **{k: ("model", "column") for k in ("foreignidfor", "foreignuuidfor", "foreignulidfor", "dropforeignidfor",
                                         "dropconstrainedforeignidfor")},
    **{k: ("column", "subtype", "srid") for k in ("geometry", "geography")},
    **{k: ("column", "srid") for k in ("point", "linestring", "polygon", "geometrycollection", "multipoint",
                                        "multilinestring", "multipolygon", "multipolygonz", "pointz")},
    "computed": ("column", "expression"), "vector": ("column", "dimensions"),
    **{k: ("name", "indexName", "after") for k in _MORPHS},
    "rawcolumn": ("column", "definition"),
    **{k: ("columns", "name", "algorithm") for k in ("primary", "unique", "index", "fulltext", "spatialindex")},
    "vectorindex": ("columns", "name"), "rawindex": ("expression", "name"),
    "foreign": ("columns", "name"), "dropcolumn": ("columns",), "dropcolumns": ("columns",),
    "renamecolumn": ("from", "to"), "renameindex": ("from", "to"),
    **{k: ("index",) for k in ("dropprimary", "dropunique", "dropindex", "dropfulltext", "dropspatialindex",
                                "dropforeign", "dropvectorindex")},
    "dropsoftdeletes": ("column",), "dropsoftdeletestz": ("column",), "dropmorphs": ("name", "indexName"),
    "rename": ("to",),
}


@dataclass
class _Collection:
    items: dict[Any, Any]

    def call(self, runner: _Runner, name: str, pos: list[Any]) -> Any:
        if name in ("each",):
            for kk, v in list(self.items.items()):
                if runner.call_closure(pos[0] if pos else None, [v, kk]) is False:
                    break
            return self
        if name == "map":
            return _Collection({kk: runner.call_closure(pos[0] if pos else None, [v, kk]) for kk, v in self.items.items()})
        if name in ("all", "toarray"):
            return dict(self.items)
        if name == "keys":
            return _Collection(_php_array(list(self.items)))
        if name == "values":
            return _Collection(_php_array(list(self.items.values())))
        if name == "filter":
            if not pos:
                return _Collection({kk: v for kk, v in self.items.items() if _truth(v)})
            return _Collection({kk: v for kk, v in self.items.items() if _truth(runner.call_closure(pos[0], [v, kk]))})
        if name == "contains" and pos:
            if isinstance(pos[0], _ClosureVal):
                answers = [_truth(runner.call_closure(pos[0], [v, kk])) for kk, v in self.items.items()]
                if any(answers):
                    return True
                return UNKNOWN if None in answers else False
            return any(runner.same(pos[0], v) for v in self.items.values())
        if name == "pluck" and pos and isinstance(pos[0], str):
            return _Collection(_php_array([v.get(pos[0]) if isinstance(v, dict) else UNKNOWN
                                           for v in self.items.values()]))
        if name == "count":
            return len(self.items)
        if name in ("isempty", "isnotempty"):
            return (len(self.items) == 0) == (name == "isempty")
        if name == "first" and not pos:
            return next(iter(self.items.values()), None)
        return OPAQUE


# ---------------------------------------------------------------------------
# A Laravel project
# ---------------------------------------------------------------------------

_PHP_NAME = r"(?:[0-9A-Za-z_\x80-\U0010ffff]|\\)+"
_NAMESPACE_RE = re.compile(rf"^{_PHP_S}*namespace{_PHP_S}+({_PHP_NAME}){_PHP_S}*[;{{]", re.M)
_USE_RE = re.compile(rf"^{_PHP_S}*use{_PHP_S}+\\?({_PHP_NAME})(?:{_PHP_S}+as{_PHP_S}+({_PHP_W}+))?{_PHP_S}*;", re.M)
#: A function declared outside a class (methods have a visibility before
#: ``function``); helpers files wrap them in ``if (! function_exists())``.
_FUNCTION_DECL_RE = re.compile(rf"^[ \t]*function{_PHP_S}+&?{_PHP_S}*({_PHP_W}+){_PHP_S}*\(", re.M)
_GROUP_USE_RE = re.compile(rf"^{_PHP_S}*use{_PHP_S}+\\?({_PHP_NAME})\\\{{([^}}]*)\}}{_PHP_S}*;", re.M)
_CLASS_DECL_RE = re.compile(
    rf"^[ \t]*((?:(?:abstract|final|readonly){_PHP_S}+)*)(class|trait){_PHP_S}+({_PHP_W}+)"
    rf"(?:{_PHP_S}+extends{_PHP_S}+(\\?{_PHP_NAME}))?", re.M
)


def _top_functions(stmts: list[_N]) -> Iterator[_N]:
    """Functions declared outside classes, also inside ``if`` blocks."""
    for s in stmts:
        if not isinstance(s, _N):
            continue
        if s.k == "func":
            yield s
        elif s.k == "if":
            for _cond, body in s.a[0]:
                yield from _top_functions(body)
            if s.a[1]:
                yield from _top_functions(s.a[1])


@dataclass
class _Declared:
    path: Path
    kind: str
    abstract: bool
    extends: str | None
    """The parent class, resolved and in lower case."""


def _resolve_name(name: str, namespace: str, uses: dict[str, str]) -> str:
    if name.startswith("\\"):
        return name[1:]
    head, _, rest = name.partition("\\")
    if head.lower() in uses:
        full = uses[head.lower()]
        return f"{full}\\{rest}" if rest else full
    return f"{namespace}\\{name}" if namespace else name


class _Project:
    def __init__(self, root: Path, workspace: Path) -> None:
        self.root = root
        self.workspace = workspace
        self.schema = _Schema()
        self.index: dict[str, _Declared] = {}
        self.function_files: dict[str, Path] = {}
        self.parsed: set[Path] = set()
        self.classes: dict[str, _Class] = {}
        self.functions: dict[str, _N] = {}
        self.models: dict[str, _ModelClass] = {}
        self.models_by_base: dict[str, list[_ModelClass]] = {}
        self.version = 13
        self._lock: str | None = None
        self._require: dict[str, Any] = {}
        self.string_length = 255
        self.morph_key = "int"
        self._config: dict[str, Any] = {}
        self._env: dict[str, str] | None = None
        self.runner = _Runner(self)
        self.files_read = 0

    # -- files ---------------------------------------------------------------

    def read(self, path: Path) -> str | None:
        try:
            real = path.resolve()
            real.relative_to(self.workspace)
            if not real.is_file() or real.stat().st_size > _MAX_FILE:
                return None
            text = real.read_text(encoding="utf-8-sig", errors="replace")
        except (OSError, RuntimeError, ValueError):
            return None
        self.files_read += 1
        return text

    def read_sql(self, raw: str) -> str | None:
        """A file a migration reads (``file_get_contents``): only a ``.sql``
        file inside the workspace, the name asked for and the file a link
        leads to alike, never an ``.env`` file. That is what a migration
        reads to build a schema (``DB::unprepared``); keys, ``.env`` files,
        configs and manifests could reach the output through a column's
        default."""
        path = Path(raw)
        if not path.is_absolute():
            path = self.root / path
        try:
            names = (path.name, path.resolve().name)
        except (OSError, RuntimeError, ValueError):
            return None
        if any(not n.lower().endswith(".sql") or n.lower().startswith(".env") for n in names):
            return None
        return self.read(path)

    # -- settings --------------------------------------------------------------

    def env(self, key: str) -> str | None:
        """Values from ``.env.example`` (never ``.env``): the settings the
        project documents, standing in for the ones it runs with."""
        if self._env is None:
            self._env = {}
            text = self.read(self.root / ".env.example")
            for line in (text or "").splitlines():
                m = re.match(r"\s*(?:export\s+)?([A-Za-z_]\w*)\s*=\s*(.*)$", line, re.A)
                if m:
                    value = m.group(2).strip()
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                        value = value[1:-1]
                    else:
                        value = re.sub(r"\s+#.*$", "", value, flags=re.A)
                    self._env[m.group(1)] = value
        value = self._env.get(key)
        if value is None:
            return None
        lowered = value.lower()
        if lowered in ("null", "(null)", ""):
            return None
        return value

    def config(self, key: str) -> Any:
        """``config('file.key')``, read from ``config/<file>.php``."""
        head, _, rest = key.partition(".")
        if head not in self._config:
            self._config[head] = UNKNOWN
            if re.fullmatch(r"[\w-]+", head):
                text = self.read(self.root / "config" / f"{head}.php")
                if text is not None:
                    f = parse_php(self.root / "config" / f"{head}.php", text)
                    frame = _Frame(f, None, None)
                    self.runner.fresh()
                    try:
                        self.runner.run(f.stmts, {}, frame)
                    except _Return as r:
                        self._config[head] = r.value
                    except Exception:  # an unreadable config is unknown
                        pass
        value = self._config[head]
        for part in rest.split(".") if rest else []:
            if not isinstance(value, dict):
                return UNKNOWN if value is UNKNOWN else None
            value = value.get(_norm_key(part))
        return value

    def default_connection(self) -> str | None:
        value = self.config("database.default")
        return value if isinstance(value, str) else None

    def connection_name(self, connection: Any) -> str | None:
        """The connection a schema call uses: its own, else the default."""
        return connection if isinstance(connection, str) and connection else self.default_connection()

    def driver(self, connection: str | None) -> Any:
        name = connection or self.default_connection()
        if not isinstance(name, str):
            return UNKNOWN
        value = self.config(f"database.connections.{name}.driver")
        return value if isinstance(value, str) else UNKNOWN

    def vendor_table(self, spec: str) -> str:
        if spec.startswith("@"):
            key, _, fallback = spec[1:].partition(":")
            value = self.config(key)
            return value if isinstance(value, str) else fallback
        return spec

    # -- classes -------------------------------------------------------------

    def add_file(self, f: _PhpFile) -> None:
        for c in f.classes:
            if c.fqn:
                self.classes.setdefault(c.fqn.lower(), c)
        for s in _top_functions(f.stmts):
            self.functions.setdefault(str(s.a[0]).lower(), s)

    def index_file(self, path: Path, text: str) -> None:
        """Note the classes and traits a file declares, without parsing it."""
        ns_match = _NAMESPACE_RE.search(text)
        namespace = ns_match.group(1) if ns_match else ""
        uses = {}
        for m in _USE_RE.finditer(text):
            uses[(m.group(2) or class_basename(m.group(1))).lower()] = m.group(1).lstrip("\\")
        for m in _GROUP_USE_RE.finditer(text):
            for part in m.group(2).split(","):
                pm = re.match(rf"{_PHP_S}*({_PHP_NAME})(?:{_PHP_S}+as{_PHP_S}+({_PHP_W}+))?{_PHP_S}*$", part)
                if pm:
                    uses[(pm.group(2) or class_basename(pm.group(1))).lower()] = f"{m.group(1)}\\{pm.group(1)}"
        for m in _FUNCTION_DECL_RE.finditer(text):
            self.function_files.setdefault(m.group(1).lower(), path)
        for m in _CLASS_DECL_RE.finditer(text):
            modifiers, kind, name, extends = m.group(1) or "", m.group(2), m.group(3), m.group(4)
            fqn = f"{namespace}\\{name}" if namespace else name
            parent = _resolve_name(extends, namespace, uses) if extends else None
            self.index.setdefault(fqn.lower(), _Declared(path, kind, "abstract" in modifiers,
                                                         parent.lower() if parent else None))

    def function(self, name: str) -> _N | None:
        """A function the project declares, parsed when first called."""
        key = name.lstrip("\\").lower()
        found = self.functions.get(key)
        if found is None and key in self.function_files:
            path = self.function_files[key]
            if path not in self.parsed:
                self.parsed.add(path)
                text = self.read(path)
                if text is not None:
                    self.add_file(parse_php(path, text))
            found = self.functions.get(key)
        return found

    def get_class(self, fqn: str) -> _Class | None:
        key = fqn.lstrip("\\").lower()
        found = self.classes.get(key)
        if found is None and key in self.index:
            path = self.index[key].path
            if path not in self.parsed:
                self.parsed.add(path)
                text = self.read(path)
                if text is not None:
                    self.add_file(parse_php(path, text))
            found = self.classes.get(key)
        return found

    def model(self, name: Any) -> _ModelClass | None:
        if not isinstance(name, str):
            return None
        found = self.models.get(name.lstrip("\\").lower())
        if found is not None:
            return found
        same = self.models_by_base.get(class_basename(name).lower(), [])
        return same[0] if len(same) == 1 else None

    def find_models(self) -> None:
        """The concrete classes that extend an Eloquent model, directly or
        through classes of the project; only those files are parsed."""

        def base_of(key: str, seen: set[str]) -> tuple[bool, str | None, list[str]]:
            entry = self.index.get(key)
            if entry is None or not entry.extends:
                return False, None, [key]
            ext = entry.extends
            if ext in _MODEL_BASES or class_basename(ext) in ("model", "authenticatable") and ext.startswith("illuminate"):
                return True, _MODEL_BASES.get(ext), [key]
            if ext in seen:
                return False, None, [key]
            seen.add(ext)
            ok, vendor, chain = base_of(ext, seen)
            return ok, vendor, [key, *chain]

        for key, entry in list(self.index.items()):
            if entry.kind != "class" or entry.abstract:
                continue
            ok, vendor, chain_keys = base_of(key, {key})
            if not ok:
                continue
            chain = [c for c in (self.get_class(k) for k in chain_keys) if c is not None]
            if not chain or chain[0].fqn.lower() != key:
                continue
            m = _ModelClass(cls=chain[0], chain=chain, vendor_table=vendor, project=self)
            self.models[key] = m
            self.models_by_base.setdefault(chain[0].name.lower(), []).append(m)

    # -- building ------------------------------------------------------------

    def build(self, bp: _Blueprint) -> None:
        """``Blueprint::build``: the commands in the order Laravel runs them."""
        fluent: list[_Fluent] = []
        for col in bp.columns:
            for index in ("primary", "unique", "index", "fulltext", "spatialIndex"):
                value = col.attrs.pop(index, None)
                cname = col.attrs.get("name")
                if value is None or not isinstance(cname, str):
                    continue
                kind = index
                if value is True or value is UNKNOWN:
                    fluent.append(_Fluent({"name": kind, "index": _index_name(bp.table, kind, [cname]),
                                           "columns": [cname]}, col.line))
                elif value is False:
                    if col.attrs.get("change"):
                        drop = {"primary": "dropPrimary", "unique": "dropUnique", "index": "dropIndex",
                                "fulltext": "dropFullText", "spatialIndex": "dropSpatialIndex"}[kind]
                        fluent.append(_Fluent({"name": drop, "index": _index_name(bp.table, kind, [cname]),
                                               "columns": [cname]}, col.line))
                elif isinstance(value, str):
                    fluent.append(_Fluent({"name": kind, "index": value, "columns": [cname]}, col.line))
                break
        state = self.schema
        if bp.creating:
            sequence: list[Any] = [*bp.commands, *fluent]
        else:
            commands = list(bp.commands)
            if self.version < 11:
                # Before Laravel 11 the added and changed columns went first.
                changed = [c for c in commands if isinstance(c, _ColumnDef) and c.attrs.get("change")]
                added = [c for c in commands if isinstance(c, _ColumnDef) and not c.attrs.get("change")]
                others = [c for c in commands if not isinstance(c, _ColumnDef)]
                commands = [*changed, *added, *others]
            sequence = [*commands, *fluent]
        # MySqlGrammar::modifyIncrement: an auto-increment column is the
        # primary key, unless the blueprint names one.
        has_primary = any(type(c) is _Fluent and c.attrs.get("name") == "primary" for c in sequence)
        if bp.creating:
            tbl = _Tbl(name=bp.table, file=bp.file, line=bp.line, connection=bp.connection)
            previous = state.get(bp.table)
            if previous is not None and previous.created:
                # One table per name is kept, whatever the connection: say
                # so rather than drop the other one without a word.
                before, now = self.connection_name(previous.connection), self.connection_name(bp.connection)
                if before and now and before != now:
                    where = Path(previous.file)
                    with contextlib.suppress(ValueError):
                        where = where.relative_to(self.workspace)
                    tbl.replaced = (f"a table {bp.table} on connection {before} ({where.as_posix()}:{previous.line + 1})"
                                    " is not shown: tables of one name on two connections are not kept apart")
            state.tables[bp.table] = tbl
            for col in bp.columns:
                self.add(tbl, col, has_primary)
        elif state.get(bp.table) is None:
            state.table_for_alter(bp.table, bp.file, bp.line, bp.connection)
        for cmd in sequence:
            cur = state.get(bp.table)
            if cur is None:
                return
            if isinstance(cmd, _ColumnDef):
                if cmd.attrs.get("change"):
                    self.change(cur, cmd)
                else:
                    self.add(cur, cmd, has_primary)
            elif isinstance(cmd, _ForeignDef):
                # SQLiteGrammar::compileForeign writes nothing: before Laravel
                # 11 a key is only made with the table, after it also when
                # the table is altered (rebuilt).
                if bp.creating or self.version >= 11 or self.driver(bp.connection) != "sqlite":
                    self.foreign(cur, cmd)
            else:
                renamed = self.command(cur, cmd)
                if renamed is not None:
                    state.rename(bp.table, renamed)
                    bp.table = renamed

    def add(self, tbl: _Tbl, col: _ColumnDef, has_primary: bool) -> None:
        name = col.attrs.get("name")
        if not isinstance(name, str):
            return
        attrs = {k: v for k, v in col.attrs.items() if k not in ("name", "after", "first", "change")}
        tbl.add_column(_Col(name=name, attrs=attrs, line=col.line, file=col.blueprint.file if col.blueprint else tbl.file),
                       after=col.attrs.get("after"), first=bool(col.attrs.get("first")))
        if attrs.get("autoIncrement") is True and attrs.get("type") in _SERIALS and not has_primary:
            tbl.primary = [name]
            tbl.primary_name = "primary"

    def change(self, tbl: _Tbl, col: _ColumnDef) -> None:
        name = col.attrs.get("name")
        if not isinstance(name, str) or name not in tbl.columns:
            return
        old = tbl.columns[name]
        new = {k: v for k, v in col.attrs.items() if k not in ("name", "after", "first", "change")}
        if self.version < 11:
            # doctrine/dbal: what the definition doesn't set is kept.
            attrs = {**old.attrs, **new}
            if old.attrs.get("type") == "_sql" and new.get("type") != "_sql":
                attrs.pop("sql", None)
        else:
            # Laravel 11: the column is redefined; what isn't repeated is dropped.
            attrs = new
        old.attrs = attrs
        old.line = col.line
        old.file = col.blueprint.file if col.blueprint else old.file

    def foreign(self, tbl: _Tbl, fk: _ForeignDef) -> None:
        a = fk.attrs
        cols = a.get("columns") or []
        table = a.get("on")
        refs = _columns_arg(a.get("references")) or []
        on_delete = a.get("onDelete")
        tbl.fks = [f for f in tbl.fks if f.name.lower() != str(a.get("index")).lower()]
        tbl.fks.append(_FK(
            name=str(a.get("index")), columns=list(cols), table=table if isinstance(table, str) else None,
            references=refs, on_delete=on_delete.lower() if isinstance(on_delete, str) else None, line=fk.line,
        ))

    def command(self, tbl: _Tbl, cmd: _Fluent) -> str | None:
        a = cmd.attrs
        name = a.get("name")
        cols = a.get("columns") or []
        index = a.get("index")
        if name == "primary":
            tbl.primary = list(cols)
            tbl.primary_name = str(index or "primary")
        elif name in ("unique", "index", "fulltext", "spatialIndex", "vectorIndex"):
            if isinstance(index, str):
                tbl.indexes[index.lower()] = _Index(index, name, list(cols), partial=bool(a.get("raw")))
        elif name == "dropPrimary":
            tbl.primary = []
        elif name in ("dropUnique", "dropIndex", "dropFullText", "dropSpatialIndex", "dropVectorIndex"):
            key = tbl.find_index(index) if isinstance(index, str) else None
            if key is None and cols:
                key = next((k for k, i in tbl.indexes.items() if i.columns == cols), None)
            if key is not None:
                tbl.indexes.pop(key)
        elif name == "dropForeign":
            before = len(tbl.fks)
            if isinstance(index, str):
                tbl.fks = [f for f in tbl.fks if f.name.lower() != index.lower()]
            if len(tbl.fks) == before and cols:
                tbl.fks = [f for f in tbl.fks if f.columns != cols]
        elif name == "dropColumn":
            for c in cols:
                if isinstance(c, str):
                    tbl.drop_column(c)
        elif name == "renameColumn":
            if isinstance(a.get("from"), str) and isinstance(a.get("to"), str):
                self.schema.rename_column(tbl, a["from"], a["to"])
        elif name == "renameIndex":
            src, dst = a.get("from"), a.get("to")
            if isinstance(src, str) and isinstance(dst, str):
                found = tbl.indexes.pop(src.lower(), None)
                if found is not None:
                    found.name = dst
                    tbl.indexes[dst.lower()] = found
        elif name == "rename":
            to = a.get("to")
            return to if isinstance(to, str) else None
        elif name == "drop":
            self.schema.drop(tbl.name)
        return None

    # -- configuration found in the code --------------------------------------

    def package_major(self, package: str) -> int | None:
        """The major version of a Composer package: the one composer.lock
        installs, else the first number of the composer.json constraint."""
        if self._lock is None:
            self._lock = self.read(self.root / "composer.lock") or ""
            composer = self.read(self.root / "composer.json")
            try:
                data = json.loads(composer) if composer else {}
            except ValueError:
                data = {}
            require = data.get("require", {}) if isinstance(data, dict) else {}
            self._require = require if isinstance(require, dict) else {}
        m = re.search(r'"name":\s*"' + re.escape(package) + r'",\s*"version":\s*"v?([0-9]{1,9})', self._lock, re.A)
        if m:
            return int(m.group(1))
        constraint = self._require.get(package)
        if isinstance(constraint, str):
            m = re.search(r"([0-9]{1,9})", constraint)
            if m:
                return int(m.group(1))
        return None

    def read_settings(self) -> None:
        """Laravel version and the global Schema settings of the providers."""
        version = None
        for package in ("laravel/framework", "illuminate/database", "laravel/lumen-framework"):
            version = self.package_major(package)
            if version is not None:
                if package == "laravel/lumen-framework":
                    version = max(version, 5)
                break
        if version is not None and version >= 4:
            self.version = version
        for provider in sorted((self.root / "app" / "Providers").glob("*.php")) if (self.root / "app" / "Providers").is_dir() else []:
            text = self.read(provider)
            if not text:
                continue
            m = re.search(r"(?:Schema|Builder)::defaultStringLength\(\s*([0-9]{1,9})\s*\)", text, re.A)
            if m:
                self.string_length = int(m.group(1))
            if re.search(r"(?:Schema|Builder)::morphUsingUuids\(", text):
                self.morph_key = "uuid"
            elif re.search(r"(?:Schema|Builder)::morphUsingUlids\(", text):
                self.morph_key = "ulid"
            m = re.search(r"(?:Schema|Builder)::defaultMorphKeyType\(\s*['\"](\w+)['\"]", text, re.A)
            if m:
                self.morph_key = m.group(1)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_ON_DELETE = {"cascade": "CASCADE", "set null": "SET_NULL", "restrict": "RESTRICT", "no action": "NO_ACTION",
              "set default": "SET_DEFAULT"}


# A literal is rendered up to this many characters and this nesting; past
# that it is ``?``. Arrays may share their elements (``$a = [$a, $a]``), so
# their rendered size can be far beyond what building them cost.
_LITERAL_LIMIT = 256 * 1024
_LITERAL_DEPTH = 64


class _TooBig(Exception):
    pass


def _php_literal(v: Any) -> str:
    """``v`` as PHP source; ``?`` for a value this can't show or one too big."""
    out: list[str] = []
    left = [_LITERAL_LIMIT]

    def put(text: str) -> None:
        left[0] -= len(text)
        if left[0] < 0:
            raise _TooBig()
        out.append(text)

    def walk(value: Any, depth: int) -> None:
        if not isinstance(value, dict):
            put(_php_scalar(value))
            return
        if depth >= _LITERAL_DEPTH:
            raise _TooBig()
        put("[")
        for i, item in enumerate(value.values()):
            if i:
                put(", ")
            walk(item, depth + 1)
        put("]")

    try:
        walk(v, 0)
    except _TooBig:
        return "?"
    return "".join(out)


def _php_scalar(v: Any) -> str:
    if isinstance(v, _Raw):
        return v.sql
    if v is True:
        return "true"
    if v is False:
        return "false"
    if v is None:
        return "NULL"
    if isinstance(v, str):
        return "'" + v.replace("\\", "\\\\").replace("'", "\\'") + "'"
    if isinstance(v, float):
        return _php_float(v, export=True)
    if isinstance(v, int):
        # var_export's form: -9223372036854775808 would read as a float.
        return "-9223372036854775807-1" if v == _INT_MIN else str(v)
    return "?"


def _render_type(attrs: dict[str, Any]) -> str:
    kind = attrs.get("type")
    if kind == "_sql":
        return str(attrs.get("sql") or "unknown")
    if not isinstance(kind, str):
        return "unknown"
    out = kind
    if kind in _SERIALS and attrs.get("unsigned") is True:
        out = "unsigned" + kind[0].upper() + kind[1:]
    if kind in ("string", "char") and attrs.get("length") is not None:
        out = f"{kind}({_php_literal(attrs['length'])})"
    elif kind == "decimal":
        out = f"decimal({_php_literal(attrs.get('total', 8))}, {_php_literal(attrs.get('places', 2))})"
        if attrs.get("unsigned") is True:
            out = "unsigned " + out
    elif kind == "float":
        if attrs.get("precision") is not None:
            out = f"float({_php_literal(attrs['precision'])})"
        elif attrs.get("total") is not None:
            out = f"float({_php_literal(attrs['total'])}, {_php_literal(attrs.get('places', 2))})"
    elif kind in ("enum", "set"):
        allowed = _values(attrs.get("allowed"))
        if allowed is not None:
            # One budget for the whole list: ``[...]`` without its brackets.
            listed = _php_literal(_php_array(allowed))
            out = f"{kind}({listed[1:-1] if listed != '?' else '?'})"
        else:
            out = kind
    elif kind == "binary" and attrs.get("length") is not None:
        out = f"binary({_php_literal(attrs['length'])})"
    elif kind in ("dateTime", "dateTimeTz", "time", "timeTz", "timestamp", "timestampTz") and \
            isinstance(attrs.get("precision"), int):
        out = f"{kind}({attrs['precision']})"
    elif kind == "geometry" and isinstance(attrs.get("subtype"), str):
        out = f"geometry({attrs['subtype']})"
    elif kind == "vector" and attrs.get("dimensions") is not None:
        out = f"vector({_php_literal(attrs['dimensions'])})"
    elif kind == "raw" and isinstance(attrs.get("definition"), str):
        out = attrs["definition"]
    return out


def _render_args(col: _Col, unique: bool) -> str:
    a = col.attrs
    parts = []
    if not _nullable(a):
        parts.append("NOT NULL")
    if unique:
        parts.append("UNIQUE")
    if a.get("autoIncrement") is True:
        parts.append("AUTO_INCREMENT")
    generated = a.get("storedAs") or a.get("virtualAs")
    if generated:
        expression = generated.sql if isinstance(generated, _Raw) else generated
        parts.append(f"AS ({expression if isinstance(expression, str) else '?'})")
    # Last, so a default's text is never read as one of the words above.
    if a.get("useCurrent"):
        parts.append("DEFAULT CURRENT_TIMESTAMP")
    elif a.get("default") is not None:
        parts.append(f"DEFAULT {_php_literal(a['default'])}")
    return " ".join(parts)


def _nullable(attrs: dict[str, Any]) -> bool:
    return attrs.get("nullable") is True


def _model_names(tables: list[_Tbl], classes: dict[str, list[_ModelClass]]) -> dict[str, str]:
    """Model name of each table: the class that maps it, else the table's
    name (``audit.events`` becomes ``audit_events``)."""
    taken: set[str] = set()
    out: dict[str, str] = {}
    for t in tables:
        for m in classes.get(t.name, []):
            if m.basename not in taken:
                out[t.name] = m.basename
                taken.add(m.basename)
                break
    plain = {t.name for t in tables if t.name not in out and re.fullmatch(r"\w+", t.name) and t.name not in taken}
    taken |= plain
    for t in tables:
        if t.name in out:
            continue
        if t.name in plain:
            out[t.name] = t.name
            continue
        base = name = re.sub(r"\W+", "_", t.name).strip("_") or "table"
        number = 2
        while name in taken:
            name = f"{base}_{number}"
            number += 1
        taken.add(name)
        out[t.name] = name
    return out


def _relationships(model: _ModelClass, project: _Project, names: dict[str, str]) -> list[ParsedRelationship]:
    out: list[ParsedRelationship] = []
    for cls, method in model.methods():
        if not method.body or method.static:
            continue
        rel = _relation_call(method.body)
        if rel is None:
            continue
        kind, args, line = rel
        # PHP binds the positional arguments first, then the named ones.
        values = [_static_value(a, cls) for n, a, _ in args if not n]
        named = {n: _static_value(a, cls) for n, a, _ in args if n}
        related = values[0] if values else named.get("related")
        target: str | None = None
        if kind != "morphto":
            target = _target_name(related, project, names)
        secondary: str | None = None
        if kind == "belongstomany":
            table = values[1] if len(values) > 1 else named.get("table")
            if isinstance(table, str):
                pivot = project.model(table) if "\\" in table else None
                secondary = pivot.table() if pivot is not None else table
            elif isinstance(related, str):
                other = project.model(related)
                segments = sorted([snake(other.basename if other else class_basename(related)), snake(model.basename)])
                secondary = "_".join(segments).lower()
        elif kind in ("morphtomany", "morphedbymany"):
            table = values[2] if len(values) > 2 else named.get("table")
            morph = values[1] if len(values) > 1 else named.get("name")
            if isinstance(table, str):
                secondary = table
            elif isinstance(morph, str):
                words = re.split(r"(_)", morph)
                last = words.pop()
                secondary = "".join(words) + plural(last)
        elif kind in ("hasmanythrough", "hasonethrough"):
            through = values[1] if len(values) > 1 else named.get("through")
            through_model = project.model(through) if isinstance(through, str) else None
            secondary = through_model.table() if through_model is not None else (
                default_table(through) if isinstance(through, str) else None)
        out.append(ParsedRelationship(
            name=method.name, target=target, line_number=line, lazy=None,
            collection=_RELATIONS[kind], secondary=secondary,
        ))
    return out


def _relation_call(body: list[_N]) -> tuple[str, list[Any], int] | None:
    """The ``$this->hasMany(...)`` a method returns, through any calls chained on it."""
    for s in body:
        if s.k != "return" or s.a[0] is None:
            continue
        e = s.a[0]
        while e is not None and e.k == "mcall":
            obj, name, args = e.a
            if isinstance(name, str) and obj.k == "var" and obj.a[0] == "this" and name.lower() in _RELATIONS:
                return name.lower(), args, e.line
            e = obj
        return None
    return None


def _static_value(node: _N, cls: _Class) -> Any:
    if node.k == "lit":
        return node.a[0]
    if node.k == "cconst" and node.a[1] == "class":
        target = node.a[0]
        if target.k == "cls":
            name = target.a[0]
            if name in ("self", "static"):
                return cls.fqn
            return name
    if node.k == "cconst" and isinstance(node.a[1], str) and node.a[0].k == "cls":
        name = node.a[0].a[0]
        if name in ("self", "static") and node.a[1] in cls.consts:
            return _static_value(cls.consts[node.a[1]], cls)
    return None


def _target_name(related: Any, project: _Project, names: dict[str, str]) -> str | None:
    if not isinstance(related, str):
        return None
    model = project.model(related)
    if model is not None:
        return names.get(model.table(), model.basename)
    return class_basename(related)


def _apply_keys(model: ParsedModel, tbl: _Tbl, names: dict[str, str], tables: dict[str, _Tbl]) -> None:
    """Each foreign key on one of its columns, as the Rails reader does: the
    column the fewest keys use, shortest keys first, and a row of its own when
    every column is taken."""
    columns = {f.name: f for f in model.fields}
    keys = [fk for fk in tbl.fks if fk.table in tables and fk.columns and all(c in columns for c in fk.columns)]
    uses = Counter(c for fk in keys for c in fk.columns)
    unique = [frozenset(i.columns) for i in tbl.indexes.values() if i.kind == "unique" and not i.partial]
    unique.append(frozenset(tbl.primary))
    for fk in sorted(keys, key=lambda k: len(k.columns)):
        free = [c for c in fk.columns if not columns[c].is_relation]
        if free:
            target = columns[min(free, key=lambda c: uses[c])]
            target.is_relation = True
        else:
            target = ParsedField(name=fk.name, type="relationship", args="", is_relation=True, line_number=fk.line)
            model.fields.append(target)
        assert fk.table is not None
        target.related_model = names[fk.table]
        one_to_one = any(key and key <= frozenset(fk.columns) for key in unique)
        target.relation_kind = "OneToOneField" if one_to_one else "ForeignKey"
        target.on_delete = _ON_DELETE.get(fk.on_delete or "", "NO_ACTION")
        target.key_columns = tuple(fk.columns)
        refs = fk.references or tables[fk.table].primary
        if len(refs) == len(fk.columns):
            target.references = tuple(refs)


def build_models(project: _Project, app_name: str) -> list[ParsedModel]:
    tables = [t for t in project.schema.tables.values()
              if t.name != _MIGRATION_TABLE and not t.name.startswith("sqlite_")]
    by_table: dict[str, list[_ModelClass]] = {}
    for m in sorted(project.models.values(), key=lambda m: m.fqn):
        by_table.setdefault(m.table(), []).append(m)
    for ms in by_table.values():
        # The class whose own name gives the table comes first.
        ms.sort(key=lambda m: (default_table(m.basename) != m.table(), m.fqn))
    names = _model_names(tables, by_table)
    table_map = {t.name: t for t in tables}
    out: list[ParsedModel] = []
    for tbl in tables:
        unique_single = {i.columns[0] for i in tbl.indexes.values()
                         if i.kind == "unique" and len(i.columns) == 1 and not i.partial}
        meta: dict[str, str] = {}
        if len(tbl.primary) > 1:
            meta["primaryKey"] = ", ".join(tbl.primary)
        classes = by_table.get(tbl.name, [])
        if classes:
            meta["eloquentModel"] = ", ".join(
                f"{m.fqn} ({m.cls.file.path.relative_to(project.workspace).as_posix()})"
                if _inside(m.cls.file.path, project.workspace) else m.fqn for m in classes)
        indexes = [i for i in tbl.indexes.values()
                   if not (i.kind == "unique" and len(i.columns) == 1 and not i.partial)]
        if indexes:
            meta["indexes"] = "; ".join(
                f"{i.name} ({', '.join(i.columns)})" + ("" if i.kind == "index" else f" {i.kind.upper()}")
                for i in indexes)
        if tbl.connection:
            meta["connection"] = tbl.connection
        if not tbl.created:
            meta["createdOutside"] = "only altered by the migrations read"
        if tbl.replaced:
            meta["replacedTable"] = tbl.replaced
        model = ParsedModel(
            name=names[tbl.name],
            app_name=app_name,
            file_path=tbl.file,
            line_number=tbl.line,
            base_classes=[],
            meta=meta,
            orm="eloquent",
            table_name=tbl.name,
        )
        for col in tbl.columns.values():
            model.fields.append(ParsedField(
                name=col.name,
                type=_render_type(col.attrs),
                args=_render_args(col, col.name in unique_single and tbl.primary != [col.name]),
                is_relation=False,
                line_number=col.line,
                nullable=_nullable(col.attrs),
                primary_key=col.name in tbl.primary,
            ))
            if col.file != tbl.file:
                model.fields[-1].declaration_file = col.file
        _apply_keys(model, tbl, names, table_map)
        # Every class on the table brings its relationships; one that another
        # class already gave (an inherited method, say) is listed once.
        seen: set[tuple[Any, ...]] = set()
        for m in classes:
            for rel in _relationships(m, project, names):
                key = (rel.name, rel.target, rel.collection, rel.secondary)
                if key not in seen:
                    seen.add(key)
                    model.relationships.append(rel)
        out.append(model)
    return out


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root)
        return True
    except (OSError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Workspace
# ---------------------------------------------------------------------------


def _is_laravel(directory: Path, root: Path) -> bool:
    database = directory / "database"
    if not (database / "migrations").is_dir() and not (
            (database / "schema").is_dir() and any((database / "schema").glob("*-schema.sql"))):
        return False
    if (directory / "artisan").is_file():
        return True
    # Only a regular file of a sane size inside the workspace, links followed.
    composer = directory / "composer.json"
    try:
        real = composer.resolve()
        real.relative_to(root)
        st = real.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_FILE:
            return False
        text = real.read_text(encoding="utf-8-sig", errors="replace")
    except (OSError, RuntimeError, ValueError):
        return False
    return any(f'"{p}"' in text for p in _LARAVEL_PACKAGES)


def laravel_projects(root: Path, exclude_globs: Sequence[str] = (), max_depth: int | None = None) -> list[Path]:
    """Every Laravel project under ``root`` (resolved): a directory with
    ``database/migrations`` and an ``artisan`` script or a ``composer.json``
    that requires Laravel or ``illuminate/database``."""
    out: list[Path] = []
    for dirpath, dirnames, _filenames in os.walk(root):
        here = Path(dirpath)
        depth = len(here.relative_to(root).parts)
        if max_depth is not None and depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in _SKIP_DIRS
                             and d not in ("database", "resources", "lang", "config", "routes"))
        rel = here.relative_to(root).as_posix()
        if rel != "." and any(fnmatch(rel + "/", g) or fnmatch(rel, g) for g in exclude_globs):
            dirnames[:] = []
            continue
        try:
            here.resolve().relative_to(root)
        except (OSError, ValueError):
            dirnames[:] = []
            continue
        if _is_laravel(here, root):
            out.append(here)
    return out


def _migration_files(project: Path, root: Path, exclude_globs: Sequence[str]) -> list[Path]:
    """``Migrator::getMigrationFiles``: ``*_*.php`` in ``database/migrations``
    (not its subdirectories), sorted by name."""
    directory = project / "database" / "migrations"
    files = []
    for path in directory.glob("*_*.php"):
        rel = path.relative_to(root).as_posix()
        if any(fnmatch(rel, g) for g in exclude_globs):
            continue
        files.append(path)
    return sorted(files, key=lambda p: p.stem)


def _schema_dump(p: _Project) -> Path | None:
    directory = p.root / "database" / "schema"
    if not directory.is_dir():
        return None
    dumps = sorted(directory.glob("*-schema.sql"))
    if not dumps:
        return None
    default = p.default_connection()
    if default:
        mine = directory / f"{default}-schema.sql"
        if mine in dumps:
            return mine
    return dumps[0]


def _model_sources(project: Path, root: Path, exclude_globs: Sequence[str]) -> Iterator[Path]:
    skip = _SKIP_DIRS | {"database", "resources", "lang", "config", "routes", "migrations"}
    for dirpath, dirnames, filenames in os.walk(project):
        here = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in skip
                             and not (here / d / "artisan").is_file())
        for name in sorted(filenames):
            if not name.endswith(".php"):
                continue
            path = here / name
            rel = path.relative_to(root).as_posix()
            if exclude_globs and any(fnmatch(rel, g) for g in exclude_globs):
                continue
            yield path


_CLASS_HINT = re.compile(rf"(?<!{_PHP_W})(?:class|trait){_PHP_S}+{_PHP_W}|^[ \t]*function{_PHP_S}", re.M)


def _load_project(directory: Path, root: Path, exclude_globs: Sequence[str]) -> _Project:
    p = _Project(directory, root)
    p.read_settings()
    for path in _model_sources(directory, root, exclude_globs):
        try:
            if path.stat().st_size > _MAX_FILE:
                continue
        except OSError:
            continue
        text = p.read(path)
        if text and _CLASS_HINT.search(text):
            p.index_file(path, text)
    p.find_models()
    dump = _schema_dump(p)
    ran: set[str] = set()
    migrations = _migration_files(directory, root, exclude_globs)
    if dump is not None:
        text = p.read(dump)
        if text:
            # ``<connection>-schema.sql``
            connection = dump.name[: -len("-schema.sql")]
            default = p.default_connection()
            # The default connection's tables keep no label, as in migrations;
            # so do a dump's when the default isn't known (it is most likely its).
            _SqlApplier(p.schema, str(dump), None if default in (None, connection) else connection,
                        driver=p.driver(connection), default=default).apply(text)
            ran = _dump_migrations(text) & {m.stem for m in migrations}
    for path in migrations:
        if path.stem in ran:
            continue
        text = p.read(path)
        if text is None:
            continue
        # An error the reader didn't expect skips the rest of that migration
        # only, as a parse error does.
        with contextlib.suppress(Exception):
            p.runner.run_migration(parse_php(path, text))
    return p


def _app_for(directory: Path, root: Path) -> str:
    return "eloquent" if directory == root else directory.name


def scan_eloquent_models(
    root: Path | str,
    exclude_globs: Sequence[str] = (),
    taken_names: Collection[str] = (),
) -> tuple[list[tuple[str, ParsedModel]], int]:
    """Return ``([(app_directory, model), ...], file_count)`` for ``root``.

    Every Laravel project gets an app of its own, named after its directory
    (``eloquent`` at the root), different from ``taken_names``."""
    root_path = Path(root).resolve()
    excludes = [g for g in exclude_globs if g not in _MIGRATION_EXCLUDES]
    projects = laravel_projects(root_path, excludes)
    out: list[tuple[str, ParsedModel]] = []
    read = 0
    apps = [(d, _app_for(d, root_path)) for d in projects]
    counts = Counter(name for _, name in apps)
    reserved = {*taken_names, *counts}
    for directory, name in apps:
        if counts[name] > 1 or name in taken_names:
            rel = directory.relative_to(root_path).as_posix()
            base = name = re.sub(r"\W+", "_", rel).strip("_") or "eloquent"
            number = 2
            while name in reserved:
                name = f"{base}_{number}"
                number += 1
            reserved.add(name)
        project = _load_project(directory, root_path, excludes)
        read += project.files_read
        out.extend((str(directory), m) for m in build_models(project, name))
    return out, read


def has_eloquent_project(root: Path | str, max_depth: int = 4) -> bool:
    """True when a Laravel project with migrations is at most ``max_depth``
    directories below ``root``."""
    return bool(laravel_projects(Path(root).resolve(), max_depth=max_depth))

