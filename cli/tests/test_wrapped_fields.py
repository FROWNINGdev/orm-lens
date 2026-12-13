"""Fields passed through a function, and ``Meta`` of a class inside ``if``.

``test/wrapped-fields.test.js`` reads ``SOURCE`` from this file and expects the
same result from the extension's parser.
"""

from __future__ import annotations

import unittest

from orm_lens.parser import parse_models_file

SOURCE = '''
from django.db import models

if not is_model_registered("shop", "Order"):

    class Base(models.Model):
        created = models.DateTimeField()

        class Meta:
            abstract = True

    class Order(Base):
        number = models.CharField(max_length=3)
# a comment at column 0 does not end the class
        total = models.IntegerField()

        states = (
    )
        paid = models.BooleanField()

        class Meta:
                ordering = ["number"]

        def lines(self):
            class Local(models.Model):
                hidden = models.CharField(max_length=1)

    __all__.append("Order")


def build():
    class Hidden(models.Model):
        a = models.TextField()


def build_with(
    config,
):
    # not a module-level class
    class AlsoHidden(models.Model):
        a = models.TextField()


class Invoice(models.Model):
    memo = deprecate_field(  # kept for old rows
        models.CharField(max_length=3)
    )
    note = deprecate_field(models.CharField(max_length=3))
    order = rbac.field_access_control(
        models.ForeignKey(
            "Order",
            on_delete=models.CASCADE,
        ),
        "project",
    )
    tags = hidden(ArrayField(models.TextField()))
    limit = compute(models.Q(a=1))
    label = describe("x", models.TextField())
    objects = build_manager(models.Manager())
    last = models.TextField()
'''


class WrappedFieldsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.models = {m.name: m for m in parse_models_file("shop/models.py", SOURCE)}

    def test_only_module_level_models_are_listed(self) -> None:
        self.assertEqual(list(self.models), ["Order", "Invoice"])

    def test_class_inside_if_keeps_its_meta(self) -> None:
        order = self.models["Order"]
        self.assertEqual(order.meta, {"ordering": '["number"]'})
        self.assertEqual([f.name for f in order.fields], ["number", "total", "paid"])

    def test_field_in_the_first_argument_is_read(self) -> None:
        fields = [(f.name, f.type, f.related_model) for f in self.models["Invoice"].fields]
        self.assertEqual(
            fields,
            [
                ("memo", "CharField", None),
                ("note", "CharField", None),
                ("order", "ForeignKey", "Order"),
                ("tags", "ArrayField", None),
                ("last", "TextField", None),
            ],
        )


if __name__ == "__main__":
    unittest.main()
