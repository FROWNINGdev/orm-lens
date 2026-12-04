"""Regression test for issue #399 — models in sub-packages below ``models/``.

Large apps split ``models/`` into sub-packages (``posthog/models/team/team.py``).
Before the fix, ``_iter_python_files`` only opened files directly inside a
``models/`` folder, missing any files one level deeper.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from orm_lens.parser import scan_workspace

BOOK = "from django.db import models\n\n\nclass Book(models.Model):\n    title = models.CharField(max_length=100)\n"

HOOK = "from django.db import models\n\n\nclass Hook(models.Model):\n    url = models.TextField()\n"

INIT_FILE = "from .book import Book\nfrom .integration import Hook\n"

INTEGRATION_INIT = "from .base import Hook\n"


class SubpackageModelsTest(unittest.TestCase):
    def test_models_in_subpackage_are_found(self) -> None:
        """Files inside ``models/integration/`` are scanned."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "shop"
            models_dir = app / "models"
            integration = models_dir / "integration"
            integration.mkdir(parents=True)

            (models_dir / "__init__.py").write_text(INIT_FILE, encoding="utf-8")
            (models_dir / "book.py").write_text(BOOK, encoding="utf-8")
            (integration / "__init__.py").write_text(INTEGRATION_INIT, encoding="utf-8")
            (integration / "base.py").write_text(HOOK, encoding="utf-8")

            models = {m.name: m for a in scan_workspace(str(root)).apps for m in a.models}
            self.assertEqual(sorted(models), ["Book", "Hook"])
            self.assertEqual(models["Book"].fields[0].name, "title")
            self.assertEqual(models["Hook"].fields[0].name, "url")

    def test_no_init_files_still_work(self) -> None:
        """The old ``models/`` behaviour is unchanged."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "shop"
            app.mkdir()
            (app / "models.py").write_text(BOOK, encoding="utf-8")

            models = {m.name: m for a in scan_workspace(str(root)).apps for m in a.models}
            self.assertEqual(list(models), ["Book"])


if __name__ == "__main__":
    unittest.main()