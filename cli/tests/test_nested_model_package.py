"""Models in a package below ``models/`` are scanned (#399).

Big Django projects split ``models/`` into sub-packages. PostHog keeps
``Team`` in ``posthog/models/team/team.py`` and Plane keeps seven models in
``db/models/integration/``. The old walker only opened files directly inside
a folder named ``models``, so those models were invisible and ``drift``
reported their tables as stale.
"""

from __future__ import annotations

import textwrap
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from orm_lens.parser import _iter_python_files, scan_workspace


def _write(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")


MODELS_INIT = """
from .book import Book
from .integration import Hook
"""

BOOK = """
from django.db import models


class Book(models.Model):
    title = models.CharField(max_length=100)
"""

INTEGRATION_INIT = """
from .base import Hook
"""

HOOK = """
from django.db import models


class Hook(models.Model):
    url = models.TextField()
"""


class NestedModelPackageTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        app = self.root / "shop"
        _write(app / "__init__.py")
        # Django labels a model by its app; apps.py marks shop as the app so
        # models in models/integration/ keep the shop label.
        _write(app / "apps.py")
        _write(app / "models" / "__init__.py", MODELS_INIT)
        _write(app / "models" / "book.py", BOOK)
        _write(app / "models" / "integration" / "__init__.py", INTEGRATION_INIT)
        _write(app / "models" / "integration" / "base.py", HOOK)

    def test_walker_yields_the_nested_source_file(self) -> None:
        found = {p.relative_to(self.root).as_posix() for p in _iter_python_files(self.root, ())}
        self.assertIn("shop/models/book.py", found)
        self.assertIn("shop/models/integration/base.py", found)

    def test_scan_finds_both_models_with_their_fields(self) -> None:
        index = scan_workspace(str(self.root))
        self.assertEqual(len(index.apps), 1)
        by_name = {m.name: m for m in index.apps[0].models}
        self.assertEqual(set(by_name), {"Book", "Hook"})
        self.assertEqual([f.name for f in by_name["Book"].fields], ["title"])
        self.assertEqual([f.name for f in by_name["Hook"].fields], ["url"])

    def test_workspace_root_named_models_keeps_its_direct_file(self) -> None:
        # Opening the models/ folder itself used to include book.py; the
        # widened check must not drop it just because the root has no parent
        # segment called "models" below it.
        root = self.root / "shop" / "models"
        found = {p.name for p in _iter_python_files(root, ())}
        self.assertIn("book.py", found)

    def test_nested_model_keeps_app_label_without_markers(self) -> None:
        # Django can use a plain AppConfig without apps.py or migrations/.
        # Book resolves to shop; the nested Hook must not fall back to
        # "integration" just because the app has no marker directory.
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        app = root / "shop"
        _write(app / "__init__.py")
        _write(app / "models" / "__init__.py", MODELS_INIT)
        _write(app / "models" / "book.py", BOOK)
        _write(app / "models" / "integration" / "__init__.py", INTEGRATION_INIT)
        _write(app / "models" / "integration" / "base.py", HOOK)
        index = scan_workspace(str(root))
        self.assertEqual(len(index.apps), 1)
        self.assertEqual(index.apps[0].name, "shop")
        self.assertEqual({m.name for m in index.apps[0].models}, {"Book", "Hook"})

    def test_serializer_helper_with_mixin_first_is_not_a_model(self) -> None:
        _write(
            self.root / "shop" / "models" / "integration" / "serializers.py",
            """from rest_framework import serializers
from rest_framework.mixins import ValidationMixin


class HookSerializer(ValidationMixin, serializers.ModelSerializer):
    pass
""",
        )
        index = scan_workspace(str(self.root))
        names = {m.name for app in index.apps for m in app.models}
        self.assertEqual(names, {"Book", "Hook"})

    def test_serializer_with_model_mixin_is_not_propagated(self) -> None:
        # ValidationMixin is a real model, so propagation could add the
        # serializer back even though its excluded base rejects it.
        _write(
            self.root / "shop" / "models" / "integration" / "helpers.py",
            """from django.db import models
from rest_framework import serializers


class ValidationMixin(models.Model):
    pass


class HookSerializer(ValidationMixin, serializers.ModelSerializer):
    pass
""",
        )
        index = scan_workspace(str(self.root))
        names = {m.name for app in index.apps for m in app.models}
        self.assertEqual(names, {"Book", "Hook", "ValidationMixin"})

    def test_outer_models_folder_does_not_merge_apps(self) -> None:
        # A project under work/models/ must not have both apps labelled "work"
        # just because an ancestor is named models and has no app markers.
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        proj = root / "work" / "models" / "proj"
        _write(proj / "shop" / "__init__.py")
        _write(
            proj / "shop" / "models.py",
            """from django.db import models


class Book(models.Model):
    title = models.TextField()
""",
        )
        _write(proj / "blog" / "__init__.py")
        _write(
            proj / "blog" / "models.py",
            """from django.db import models


class Post(models.Model):
    title = models.TextField()
""",
        )
        index = scan_workspace(str(root))
        apps = {app.name: {m.name for m in app.models} for app in index.apps}
        self.assertEqual(apps, {"blog": {"Post"}, "shop": {"Book"}})


if __name__ == "__main__":
    unittest.main()
