"""Fields built from the project's own field classes (#254)."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from orm_lens.models import ParsedModel
from orm_lens.parser import parse_models_file, scan_workspace

FIELDS = '''
from django import forms
from django.db import models
from django.db.models import DecimalField as Decimal
from core.types import CharField, TextBase


class NormalizedDecimalField(Decimal):
    pass


class PriceField(NormalizedDecimalField):
    pass


class RegexField(models.TextField):
    pass


class RawField(models.Field):
    pass


class GroupsField(models.ManyToManyField):
    pass


class OwnerField(models.ForeignKey):
    pass


class ColourField(forms.CharField):
    pass


class PassedOnFormField(CharField):
    pass


class PassedOnField(TextBase):
    pass


class Loop(Loop):
    pass


class Helper(dict):
    pass
'''

TYPES = '''
from django.db.models import TextField as TextBase
from django.forms import CharField
'''

MODELS = '''
"""Example::

    from core.fields import RegexField as Shown
"""
from django.db import models
from core import fields
from core.fields import GroupsField, NormalizedDecimalField, OwnerField, PriceField
from core.fields import ColourField, Helper, Loop, RegexField as Rx
from elsewhere import UnknownField


class Base(models.Model):
    slug = Rx(max_length=50)

    class Meta:
        abstract = True


class Product(Base):
    tax = NormalizedDecimalField(
        max_digits=7,
        decimal_places=4,
    )
    name = models.CharField(max_length=10)
    price = PriceField(max_digits=7, decimal_places=2)
    pattern: str = fields.RegexField(blank=True)
    raw = fields.RawField()
    groups = GroupsField("auth.Group", related_name="products")
    owner = OwnerField("auth.User", on_delete=models.CASCADE)
    long = models.fields.CharField(max_length=5)
    unknown = UnknownField()
    colour = ColourField()
    loop = Loop()
    helper = Helper(a=1)
    shown = Shown()
    made = make_thing("x")
    items = Helper.Manager()
    widget = fields.PassedOnFormField()
    notes = fields.PassedOnField()
    gone = fields.RegexField()
    gone = None
'''

FILES = {"core/types.py": TYPES, "core/fields.py": FIELDS, "shop/models.py": MODELS}


def _scan(files: dict[str, str]) -> dict[str, ParsedModel]:
    with TemporaryDirectory() as tmp:
        for rel, text in files.items():
            path = Path(tmp) / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        index = scan_workspace(tmp)
    return {m.name: m for app in index.apps for m in app.models}


class CustomFieldClassTest(unittest.TestCase):
    def test_fields_are_resolved_through_imports(self) -> None:
        product = _scan(FILES)["Product"]
        self.assertEqual(
            [(f.name, f.type) for f in product.fields],
            [
                ("tax", "DecimalField"),
                ("name", "CharField"),
                ("price", "DecimalField"),
                ("pattern", "TextField"),
                ("raw", "Field"),
                ("groups", "ManyToManyField"),
                ("owner", "ForeignKey"),
                ("long", "CharField"),
                ("notes", "TextField"),
            ],
        )
        self.assertEqual([(f.name, f.type) for f in product.inherited_fields], [("slug", "TextField")])
        self.assertIn("decimal_places=4", product.fields[0].args)

    def test_relation_subclasses_keep_their_relation(self) -> None:
        product = _scan(FILES)["Product"]
        groups, owner = (next(f for f in product.fields if f.name == n) for n in ("groups", "owner"))
        self.assertEqual((groups.related_model, groups.related_name), ("auth.Group", "products"))
        self.assertEqual((owner.related_model, owner.on_delete), ("auth.User", "CASCADE"))

    def test_class_defined_in_the_same_file(self) -> None:
        source = (
            "from django.db import models\n\n"
            "class UpperField(models.CharField):\n    pass\n\n"
            "class Tag(models.Model):\n    code = UpperField(max_length=3)\n"
        )
        for model in (parse_models_file("shop/models.py", source)[0], _scan({"shop/models.py": source})["Tag"]):
            self.assertEqual([(f.name, f.type) for f in model.fields], [("code", "CharField")])


if __name__ == "__main__":
    unittest.main()
