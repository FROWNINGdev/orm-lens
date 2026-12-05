"""Regression test for issue #401 — a plain ``class Book:`` must not become a model.

When a real model and a plain class share a name, the parser should keep only
the real model.  Before the fix, ``_resolve_and_filter`` matched by name alone,
so the baseless class was kept as a phantom second model.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from orm_lens.models import ParsedModel
from orm_lens.parser import scan_workspace

SHOP_BOOK = (
    "from django.db import models\n\n\n"
    "class Book(models.Model):\n"
    "    title = models.CharField(max_length=100)\n"
)

SHOP_PLAIN = "class Book:\n    def __init__(self, title):\n        self.title = title\n"

SHOP_PLAIN_OBJECT = "class Book(object):\n    def __init__(self, title):\n        self.title = title\n"


class PlainClassSameNameTest(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.app_dir = self.root / "shop"
        self.app_dir.mkdir()
        self.models_dir = self.app_dir / "models"
        self.models_dir.mkdir()

    def _scan(self) -> list[ParsedModel]:
        return [m for a in scan_workspace(str(self.root)).apps for m in a.models]

    def test_plain_class_is_not_a_model(self) -> None:
        """A ``class Book:`` next to a real ``class Book(models.Model):`` yields one model."""
        self.models_dir.joinpath("book.py").write_text(SHOP_BOOK, encoding="utf-8")
        self.models_dir.joinpath("plain.py").write_text(SHOP_PLAIN, encoding="utf-8")
        models = self._scan()
        self.assertEqual(len(models), 1)
        self.assertEqual(models[0].name, "Book")
        self.assertEqual(models[0].fields[0].name, "title")

    def test_object_base_is_not_a_model(self) -> None:
        """``class Book(object):`` is also filtered out."""
        self.models_dir.joinpath("book.py").write_text(SHOP_BOOK, encoding="utf-8")
        self.models_dir.joinpath("plain.py").write_text(SHOP_PLAIN_OBJECT, encoding="utf-8")
        models = self._scan()
        self.assertEqual(len(models), 1)
        self.assertEqual(models[0].name, "Book")
        self.assertEqual(models[0].fields[0].name, "title")


if __name__ == "__main__":
    unittest.main()