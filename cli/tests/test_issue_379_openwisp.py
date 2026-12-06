"""Regression test for issue #379 — OpenWISP's Config model.

OpenWISP's concrete config.Config inherits through local abstract classes and
plain mixins before reaching openwisp_utils' external
TimeStampedEditableModel. It must be recognized without relying on the separate
Config in OpenWISP's tests sample app, which inherits from models.Model.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from orm_lens.parser import scan_workspace


def _write(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


class OpenWispConfigModelTest(unittest.TestCase):
    def test_config_models_with_same_name_keep_independent_model_identity(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            _write(root / "config" / "__init__.py", "")
            _write(
                root / "config" / "mixins.py",
                "class CacheInvalidationMixin:\n"
                "    pass\n\n"
                "class ChecksumCacheMixin:\n"
                "    pass\n",
            )
            _write(
                root / "config" / "base.py",
                "from openwisp_utils.models import TimeStampedEditableModel\n\n"
                "class BaseModel(TimeStampedEditableModel):\n"
                "    class Meta:\n"
                "        abstract = True\n\n"
                "class BaseConfig(BaseModel):\n"
                "    class Meta:\n"
                "        abstract = True\n",
            )
            _write(
                root / "config" / "abstract.py",
                "from .base import BaseConfig\n"
                "from .mixins import CacheInvalidationMixin, ChecksumCacheMixin\n\n"
                "class AbstractConfig(CacheInvalidationMixin, ChecksumCacheMixin, BaseConfig):\n"
                "    class Meta:\n"
                "        abstract = True\n",
            )
            production_models = root / "config" / "models.py"
            _write(
                production_models,
                "from django.db import models\n"
                "from .abstract import AbstractConfig\n\n"
                "class Config(AbstractConfig):\n"
                "    name = models.CharField(max_length=100)\n",
            )

            # The production model must be found on its own. If model identity
            # is still inferred from class names, this scan returns no Config.
            production_index = scan_workspace(str(root))
            production_configs = [
                model
                for app in production_index.apps
                for model in app.models
                if model.name == "Config"
            ]

            self.assertEqual(len(production_configs), 1)
            self.assertEqual(
                Path(production_configs[0].file_path),
                production_models,
            )
            self.assertEqual(
                [field.name for field in production_configs[0].fields],
                ["name"],
            )

            # Adding the real sample app must not be necessary for production
            # discovery, and must not cause the two Config definitions to be
            # conflated.
            sample_models = root / "tests" / "openwisp2" / "sample_config" / "models.py"
            _write(
                sample_models,
                "from django.db import models\n"
                "from config.abstract import AbstractConfig\n\n"
                "class DetailsModel(models.Model):\n"
                "    details = models.JSONField(default=dict)\n\n"
                "class Config(DetailsModel, AbstractConfig):\n"
                "    sample_only = models.BooleanField(default=False)\n",
            )

            index = scan_workspace(str(root))
            configs = [
                model
                for app in index.apps
                for model in app.models
                if model.name == "Config"
            ]

            self.assertEqual(len(configs), 2)
            by_path = {Path(model.file_path): model for model in configs}

            self.assertIn(production_models, by_path)
            self.assertIn(sample_models, by_path)
            self.assertEqual(
                [field.name for field in by_path[production_models].fields],
                ["name"],
            )
            self.assertEqual(
                [field.name for field in by_path[sample_models].fields],
                ["sample_only"],
            )


if __name__ == "__main__":
    unittest.main()
