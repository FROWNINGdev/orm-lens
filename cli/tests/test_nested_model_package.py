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


if __name__ == "__main__":
    unittest.main()
