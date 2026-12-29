"""Regression tests for issue #335 — a call in the base list drops the model.

``ExportModelOperationsMixin("recipe")`` is a call that returns a class, used
directly in the base list. The class-header regex only reads bases up to the
first ``)``, so the header never matched and the class was skipped without
any message. ``_read_multiline_class`` now strips calls from the base list
before matching, so the other bases still decide whether this is a model.
"""

from __future__ import annotations

import time
import unittest

from orm_lens.parser import parse_models_file

REPRO = """
from django.db import models
from django_prometheus.models import ExportModelOperationsMixin


class Comment(ExportModelOperationsMixin("comment"), models.Model):
    text = models.TextField()


class Plain(models.Model):
    text = models.TextField()
"""

MULTILINE = """
from django.db import models
from django_prometheus.models import ExportModelOperationsMixin


class Foo(
    ExportModelOperationsMixin("foo"),
    models.Model,
):
    text = models.TextField()
"""

NESTED_CALL = """
from django.db import models


class Bar(Mixin(get_label("x")), models.Model):
    text = models.TextField()
"""

NO_MODEL_BASE = """
from django.db import models


class Plain(SomeFactory("x")):
    text = models.TextField()
"""


class CallInBasesTest(unittest.TestCase):
    def test_call_in_base_list_keeps_the_model(self) -> None:
        models = parse_models_file("shop/models.py", REPRO)
        self.assertEqual([m.name for m in models], ["Comment", "Plain"])
        comment = models[0]
        self.assertEqual([f.name for f in comment.fields], ["text"])

    def test_multiline_header_with_a_call_in_the_bases(self) -> None:
        models = parse_models_file("shop/models.py", MULTILINE)
        self.assertEqual([m.name for m in models], ["Foo"])
        self.assertEqual([f.name for f in models[0].fields], ["text"])

    def test_nested_call_in_the_bases_is_stripped(self) -> None:
        models = parse_models_file("shop/models.py", NESTED_CALL)
        self.assertEqual([m.name for m in models], ["Bar"])

    def test_call_as_the_only_base_is_still_not_a_model(self) -> None:
        models = parse_models_file("shop/models.py", NO_MODEL_BASE)
        self.assertEqual(models, [])

    def test_calls_nested_ten_deep_are_stripped(self) -> None:
        models = parse_models_file("shop/models.py", _header("Ten", "A(" * 10 + '"x"' + ")" * 10))
        self.assertEqual([m.name for m in models], ["Ten"])

    def test_a_very_long_base_name_is_read_in_linear_time(self) -> None:
        # Unanchored, the call pattern rescanned the name from each of its
        # characters: 128 KB of it took over a minute. The bounds here are
        # loose on purpose, the scans take milliseconds.
        source = _header("Long", "a" * 128_000 + ', Mixin("x")')
        started = time.perf_counter()
        models = parse_models_file("shop/models.py", source)
        self.assertLess(time.perf_counter() - started, 5)
        self.assertEqual([m.name for m in models], ["Long"])

    def test_calls_nested_past_the_limit_do_not_stall_the_scan(self) -> None:
        # One rescan per level took 39 seconds at this depth. Nothing writes
        # a base list like this, so the header is left unread instead.
        depth = 8_000
        source = _header("Deep", "mix(" * depth + '"x"' + ")" * depth)
        started = time.perf_counter()
        models = parse_models_file("shop/models.py", source)
        self.assertLess(time.perf_counter() - started, 5)
        self.assertEqual(models, [])

    def test_calls_nested_to_the_limit_are_still_stripped(self) -> None:
        source = _header("Edge", "A(" * 64 + '"x"' + ")" * 64)
        self.assertEqual([m.name for m in parse_models_file("shop/models.py", source)], ["Edge"])

    def test_a_half_stripped_base_list_is_not_read_as_a_header(self) -> None:
        # One level past the limit leaves ``Mixin({f(): 1})`` behind, and the
        # ``):`` after the dictionary key looks like the end of a class
        # header. The bases came back as ``["models.Model", "Mixin({f("]``.
        inner = "f(" * 65 + '"x"' + ")" * 65
        source = (
            "from django.db import models\n\n\n"
            f"class Probe(models.Model, Mixin({{{inner}: 1}})):\n"
            "    text = models.TextField()\n"
        )
        self.assertEqual(parse_models_file("shop/models.py", source), [])


def _header(name: str, first_base: str) -> str:
    return (
        "from django.db import models\n\n\n"
        f"class {name}({first_base}, models.Model):\n"
        "    text = models.TextField()\n"
    )
