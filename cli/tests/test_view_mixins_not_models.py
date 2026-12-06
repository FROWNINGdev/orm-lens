"""Regression test for issue #430 — Django view mixins are not models.

``TemplateResponseMixin`` and ``ContextMixin`` end in ``Mixin``, so the
``*Mixin`` suffix guess used to seed a view class as a model. They must be
treated as non-model bases, while a project's own ``AuditContextMixin`` keeps
the guess.
"""

from __future__ import annotations

import unittest

from orm_lens.parser import parse_models_file

SOURCE = '''
from django.db import models
from django.views.generic.base import ContextMixin, TemplateResponseMixin


class Book(models.Model):
    title = models.CharField(max_length=50)


class BookPage(TemplateResponseMixin, ContextMixin):
    template_name = "book.html"
'''


THIRD_PARTY_SOURCE = '''
from django.db import models
from audit.mixins import AuditContextMixin


class Order(AuditContextMixin):
    total = models.IntegerField()
'''


class ViewMixinsNotModelsTest(unittest.TestCase):
    def test_view_mixins_are_not_listed_as_models(self) -> None:
        names = [m.name for m in parse_models_file("shop/models.py", SOURCE)]
        self.assertEqual(names, ["Book"])

    def test_third_party_context_mixin_still_seeds_a_model(self) -> None:
        names = [m.name for m in parse_models_file("shop/models.py", THIRD_PARTY_SOURCE)]
        self.assertEqual(names, ["Order"])


if __name__ == "__main__":
    unittest.main()
