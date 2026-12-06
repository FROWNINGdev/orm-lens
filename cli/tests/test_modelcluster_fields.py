"""Regression tests for issue #458 — django-modelcluster's ``ParentalKey`` and
``ParentalManyToManyField`` (used throughout Wagtail) were skipped.

Both are thin subclasses of Django's ``ForeignKey`` and ``ManyToManyField``,
so they are reported as the Django field they subclass, like the django-mptt
Tree* fields. Mirrored by test/modelcluster-fields.test.js.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from orm_lens.models import cascade_preview
from orm_lens.parser import (
    DEFAULT_EXCLUDES,
    _has_on_delete_arg,
    parse_models_file,
    scan_workspace,
)

SOURCE = (
    "from django.db import models\n"
    "from modelcluster.fields import ParentalKey, ParentalManyToManyField\n\n\n"
    "class Tag(models.Model):\n"
    "    name = models.TextField()\n\n\n"
    "class Page(models.Model):\n"
    "    title = models.TextField()\n"
    "    tags = ParentalManyToManyField(Tag, blank=True)\n\n\n"
    "class RelatedLink(models.Model):\n"
    "    page = ParentalKey(Page, on_delete=models.CASCADE, related_name='links')\n\n\n"
    "class Note(models.Model):\n"
    "    page = ParentalKey(Page, related_name='notes')\n"
)

UNREADABLE_POLICY_SOURCE = (
    "from django.db import models\n"
    "from django.db import models as m\n"
    "from modelcluster.fields import ParentalKey\n\n\n"
    "class Page(models.Model):\n"
    "    title = models.TextField()\n\n\n"
    "class Subscripted(models.Model):\n"
    "    page = ParentalKey(Page, on_delete=policies['protect'])\n\n\n"
    "class Conditional(models.Model):\n"
    "    page = ParentalKey(\n"
    "        Page,\n"
    "        on_delete=models.PROTECT if KEEP_CHILDREN else models.CASCADE,\n"
    "    )\n\n\n"
    "class Aliased(models.Model):\n"
    "    page = ParentalKey(Page, on_delete=m.PROTECT)\n\n\n"
    "class PositionalUnreadable(models.Model):\n"
    "    page = ParentalKey(Page, policies['protect'])\n\n\n"
    "class PositionalProtect(models.Model):\n"
    "    page = ParentalKey(Page, models.PROTECT)\n\n\n"
    "class KeywordTarget(models.Model):\n"
    "    page = ParentalKey(to=Page, related_name='kw')\n\n\n"
    "class Commented(models.Model):\n"
    "    page = ParentalKey(\n"
    "        Page,  # parent\n"
    "        related_name='notes',\n"
    "    )\n"
)


class ParentalFieldTest(unittest.TestCase):
    def test_parental_fields_are_relations(self) -> None:
        models_ = {m.name: m for m in parse_models_file("shop/models.py", SOURCE)}

        tags = models_["Page"].fields[1]
        self.assertEqual(tags.name, "tags")
        self.assertEqual(tags.type, "ParentalManyToManyField")
        self.assertTrue(tags.is_relation)
        self.assertEqual(tags.relation_kind, "ManyToManyField")
        self.assertEqual(tags.related_model, "Tag")

        page = models_["RelatedLink"].fields[0]
        self.assertEqual(page.name, "page")
        self.assertEqual(page.type, "ParentalKey")
        self.assertTrue(page.is_relation)
        self.assertEqual(page.relation_kind, "ForeignKey")
        self.assertEqual(page.related_model, "Page")
        self.assertEqual(page.on_delete, "CASCADE")
        self.assertEqual(page.related_name, "links")

        note = models_["Note"].fields[0]
        self.assertEqual(note.type, "ParentalKey")
        self.assertEqual(note.on_delete, "CASCADE")

    def test_cascade_lists_parental_key_children(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shop = Path(tmp) / "shop"
            shop.mkdir()
            (shop / "models.py").write_text(SOURCE, encoding="utf-8")
            out = cascade_preview(scan_workspace(tmp, DEFAULT_EXCLUDES), "shop.Page")
        self.assertEqual(
            [e["model"] for e in out["cascade_kills"]],
            ["shop.RelatedLink", "shop.Note"],
        )

    def test_unreadable_on_delete_is_not_defaulted_to_cascade(self) -> None:
        defs = {
            m.name: m.fields[0]
            for m in parse_models_file("shop/models.py", UNREADABLE_POLICY_SOURCE)
        }
        self.assertIsNone(defs["Subscripted"].on_delete)
        self.assertIsNone(defs["Conditional"].on_delete)
        self.assertEqual(defs["Aliased"].on_delete, "PROTECT")
        self.assertIsNone(defs["PositionalUnreadable"].on_delete)
        self.assertEqual(defs["PositionalProtect"].on_delete, "PROTECT")
        self.assertEqual(defs["KeywordTarget"].on_delete, "CASCADE")
        self.assertEqual(defs["Commented"].on_delete, "CASCADE")

    def test_comment_is_not_a_positional_argument_in_regex_fallback(self) -> None:
        unparsable = "Page,  # parent\n    related_name='notes', x="
        self.assertFalse(_has_on_delete_arg(unparsable))
        self.assertTrue(_has_on_delete_arg("Page,  # parent\n    models.PROTECT, x="))

    def test_cascade_skips_explicit_but_unreadable_policies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shop = Path(tmp) / "shop"
            shop.mkdir()
            (shop / "models.py").write_text(UNREADABLE_POLICY_SOURCE, encoding="utf-8")
            out = cascade_preview(scan_workspace(tmp, DEFAULT_EXCLUDES), "shop.Page")
        self.assertEqual([e["model"] for e in out["cascade_kills"]], ["shop.KeywordTarget", "shop.Commented"])
        self.assertEqual(
            sorted(e["model"] for e in out["protected"]),
            ["shop.Aliased", "shop.PositionalProtect"],
        )


if __name__ == "__main__":
    unittest.main()
