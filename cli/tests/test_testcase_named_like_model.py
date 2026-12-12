"""Regression test for issue #371 — a TestCase named like a model.

BookWyrm names its test classes after the models they test. The parser used
to keep every class whose *name* matched a model name, so a class named Book
inheriting from TestCase became a second, empty Book model. Test-case bases
are now in NON_MODEL_TAIL and such classes are dropped.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from orm_lens.parser import scan_workspace


def _write(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


class TestCaseNamedLikeModelTest(unittest.TestCase):
    def test_testcase_named_like_model_is_not_a_model(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "shop" / "__init__.py", "")
            _write(
                root / "shop" / "models.py",
                "from django.db import models\n\n\n"
                "class Book(models.Model):\n"
                "    title = models.CharField(max_length=100)\n",
            )
            _write(root / "shop" / "tests" / "models" / "__init__.py", "")
            _write(
                root / "shop" / "tests" / "models" / "test_book.py",
                "from django.test import TestCase\n\n\n"
                "class Book(TestCase):\n"
                "    def test_title(self):\n"
                "        pass\n",
            )

            index = scan_workspace(str(root))
            books = [m for app in index.apps for m in app.models if m.name == "Book"]

            self.assertEqual(len(books), 1)
            self.assertEqual([f.name for f in books[0].fields], ["title"])


    def test_proxy_model_keeps_identity_when_resolver_reloads_its_parent(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "shop" / "__init__.py", "")
            _write(
                root / "shop" / "models.py",
                "from django.db import models\n\n"
                "class Page(models.Model):\n"
                "    title = models.CharField(max_length=100)\n\n"
                "class PageType(Page):\n"
                "    class Meta:\n"
                "        proxy = True\n",
            )

            index = scan_workspace(str(root))
            names = [
                model.name
                for app in index.apps
                for model in app.models
            ]

            self.assertEqual(names, ["Page", "PageType"])

    def test_same_named_models_are_recognised_independently(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "config" / "__init__.py", "")
            _write(
                root / "config" / "abstract.py",
                "class ConfigMixin:\n"
                "    pass\n\n"
                "class AbstractConfig(ConfigMixin, ExternalAbstractBase):\n"
                "    class Meta:\n"
                "        abstract = True\n",
            )
            _write(
                root / "config" / "models.py",
                "from django.db import models\n"
                "from .abstract import AbstractConfig\n\n"
                "class Config(AbstractConfig):\n"
                "    name = models.CharField(max_length=100)\n",
            )
            _write(root / "config" / "tests" / "__init__.py", "")
            _write(
                root / "config" / "tests" / "models" / "test_config.py",
                "from django.db import models\n\n"
                "class Config(models.Model):\n"
                "    test_only = models.BooleanField()\n",
            )

            index = scan_workspace(str(root))
            configs = [m for app in index.apps for m in app.models if m.name == "Config"]

            # Both are models, each for its own reason and with its own fields.
            self.assertEqual(
                {Path(m.file_path).name: [f.name for f in m.fields] for m in configs},
                {"models.py": ["name"], "test_config.py": ["test_only"]},
            )

    def test_sample_app_models_under_tests_are_not_production_models(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "shop" / "models.py",
                "from django.db import models\n\n"
                "class Config(models.Model):\n"
                "    name = models.CharField(max_length=100)\n",
            )
            _write(
                root / "tests" / "sample_shop" / "models.py",
                "from django.db import models\n\n"
                "class Config(models.Model):\n"
                "    test_only = models.BooleanField()\n\n"
                "class SampleOnly(models.Model):\n"
                "    value = models.CharField(max_length=100)\n",
            )

            index = scan_workspace(str(root))
            models_by_app = {
                app.name: {model.name: model for model in app.models}
                for app in index.apps
            }

            self.assertEqual(set(models_by_app["shop"]), {"Config"})
            self.assertEqual(set(models_by_app["sample_shop"]), {"Config", "SampleOnly"})
            self.assertEqual(
                [field.name for field in models_by_app["shop"]["Config"].fields],
                ["name"],
            )
            self.assertEqual(
                [field.name for field in models_by_app["sample_shop"]["Config"].fields],
                ["test_only"],
            )


    def test_testimonial_model_in_sample_app_is_not_filtered_by_name(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "tests" / "sample_reviews" / "models.py",
                "from django.db import models\n\n"
                "class Testimonial(models.Model):\n"
                "    body = models.TextField()\n",
            )
            index = scan_workspace(str(root))
            names = [model.name for app in index.apps for model in app.models]
            self.assertEqual(names, ["Testimonial"])

    def test_same_file_redefinition_uses_binding_visible_at_child(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "shop" / "models.py",
                "from django.db import models\n\n"
                "class Base(object):\n"
                "    pass\n\n"
                "class Base(models.Model):\n"
                "    title = models.CharField(max_length=100)\n\n"
                "class Child(Base):\n"
                "    sku = models.CharField(max_length=20)\n",
            )
            index = scan_workspace(str(root))
            models = {
                model.name: model
                for app in index.apps
                for model in app.models
            }
            self.assertEqual(set(models), {"Base", "Child"})
            # A concrete Django parent uses multi-table inheritance; its fields
            # are not copied into the child's inherited_fields.
            self.assertEqual(models["Child"].inherited_fields, [])

    def test_permissions_mixin_descendants_are_models(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "accounts" / "models.py",
                "from django.contrib.auth.models import PermissionsMixin\n"
                "from django.db import models\n\n"
                "class AbstractAccount(PermissionsMixin):\n"
                "    class Meta:\n"
                "        abstract = True\n\n"
                "class Account(AbstractAccount):\n"
                "    email = models.EmailField()\n",
            )
            index = scan_workspace(str(root))
            names = [model.name for app in index.apps for model in app.models]
            self.assertEqual(names, ["Account"])

    def test_api_testcase_named_like_model_is_not_a_model(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "shop" / "__init__.py", "")
            _write(
                root / "shop" / "models.py",
                "from django.db import models\n\n\n"
                "class Book(models.Model):\n"
                "    title = models.CharField(max_length=100)\n",
            )
            _write(root / "shop" / "tests" / "models" / "__init__.py", "")
            _write(
                root / "shop" / "tests" / "models" / "test_book.py",
                "from rest_framework.test import APITestCase\n\n\n"
                "class Book(APITestCase):\n"
                "    def test_title(self):\n"
                "        pass\n",
            )

            index = scan_workspace(str(root))
            books = [m for app in index.apps for m in app.models if m.name == "Book"]

            self.assertEqual(len(books), 1)
            self.assertEqual([f.name for f in books[0].fields], ["title"])


class AbstractChainTest(unittest.TestCase):
    def _names(self, source: str) -> list[str]:
        with TemporaryDirectory() as tmp:
            _write(Path(tmp) / "shop" / "models.py", source)
            index = scan_workspace(tmp)
        return [m.name for app in index.apps for m in app.models]

    def test_abstract_class_with_an_unreadable_base_is_a_model(self) -> None:
        # ``Meta.abstract`` is Django's, so the external base is taken for a model.
        self.assertEqual(
            self._names(
                "from lib.models import ConfigurationBase\n\n"
                "class BaseConfig(ConfigurationBase):\n"
                "    class Meta:\n"
                "        abstract = True\n\n"
                "class Config(BaseConfig):\n"
                "    pass\n"
            ),
            ["Config"],
        )

    def test_unreadable_base_without_an_abstract_class_is_not_enough(self) -> None:
        self.assertEqual(
            self._names(
                "from lib.config import ConfigurationBase\n\n"
                "class BaseConfig(ConfigurationBase):\n"
                "    pass\n\n"
                "class Config(BaseConfig):\n"
                "    pass\n"
            ),
            [],
        )

    def test_abstract_chain_known_to_the_end_is_not_a_model(self) -> None:
        self.assertEqual(
            self._names(
                "class Plain(object):\n"
                "    pass\n\n"
                "class BaseConfig(Plain):\n"
                "    class Meta:\n"
                "        abstract = True\n\n"
                "class Config(BaseConfig):\n"
                "    pass\n"
            ),
            [],
        )


if __name__ == "__main__":
    unittest.main()
