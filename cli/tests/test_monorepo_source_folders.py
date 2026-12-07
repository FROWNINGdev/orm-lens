"""Regression tests for issue #462: a base class in a neighbouring source folder.

In a monorepo with several source folders on the Python path, an absolute
import is only tried above the importing file. A model in ``premium/src``
extending one in ``backend/src`` was not found.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from orm_lens.parser import scan_workspace

CORE = """
from django.db import models


class Job(models.Model):
    state = models.TextField()
"""

EXTRA = """
from core.models import Job
from django.db import models


class ExportJob(Job):
    charset = models.TextField()
"""


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _names(files: dict[str, str]) -> set[str]:
    with tempfile.TemporaryDirectory() as tmp:
        _write(Path(tmp), files)
        index = scan_workspace(tmp)
    return {m.name for app in index.apps for m in app.models}


def _job(src: str, models_text: str = CORE) -> dict[str, str]:
    return {
        f"{src}/core/__init__.py": "",
        f"{src}/core/models.py": models_text,
    }


_EXTRA_FILES = {
    "premium/src/extra/__init__.py": "",
    "premium/src/extra/models.py": EXTRA,
}


def _export_job(files: dict[str, str], **kwargs):
    with tempfile.TemporaryDirectory() as tmp:
        _write(Path(tmp), files)
        index = scan_workspace(tmp, **kwargs)
    return next(m for app in index.apps for m in app.models if m.name == "ExportJob")


class SiblingSourceFolderTest(unittest.TestCase):
    def test_base_in_another_source_folder_is_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root,
                {
                    **_job("backend/src"),
                    "premium/src/extra/__init__.py": "",
                    "premium/src/extra/models.py": EXTRA,
                },
            )
            index = scan_workspace(tmp)
        export = next(
            m for app in index.apps for m in app.models if m.name == "ExportJob"
        )
        self.assertEqual(export.base_classes, ["Job"])
        self.assertEqual(export.implicit_parent_links, {"job_ptr"})

    def test_two_matching_source_folders_are_not_guessed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write(
                Path(tmp),
                {
                    **_job("backend/src"),
                    **_job("other/src"),
                    "premium/src/extra/__init__.py": "",
                    "premium/src/extra/models.py": EXTRA,
                },
            )
            index = scan_workspace(tmp)
        export = next(
            m for app in index.apps for m in app.models if m.name == "ExportJob"
        )
        self.assertEqual(export.implicit_parent_links, set())

    def test_source_folder_above_the_importer_still_wins(self) -> None:
        other = CORE.replace("state", "flavor")
        export = _export_job(
            {
                **_job("backend/src", other),
                **_job("premium/src"),
                **_EXTRA_FILES,
            }
        )
        self.assertEqual(export.implicit_parent_links, {"job_ptr"})
        self.assertEqual(
            Path(export.implicit_parents[0].file_path).parts[-4:],
            ("premium", "src", "core", "models.py"),
        )

    def test_base_in_a_namespace_package_is_found(self) -> None:
        export = _export_job(
            {
                "backend/src/core/models.py": CORE,
                **_EXTRA_FILES,
            }
        )
        self.assertEqual(export.implicit_parent_links, {"job_ptr"})
        self.assertEqual(
            Path(export.implicit_parents[0].file_path).parts[-4:],
            ("backend", "src", "core", "models.py"),
        )

    def test_two_namespace_packages_are_not_guessed(self) -> None:
        export = _export_job(
            {
                "backend/src/core/models.py": CORE,
                "other/src/core/models.py": CORE,
                **_EXTRA_FILES,
            }
        )
        self.assertEqual(export.implicit_parent_links, set())

    def test_qualified_module_is_tried_before_the_head_fallback(self) -> None:
        # ``from core import models`` -> ``models.Job``: ``core.models`` exists
        # in backend/src, so the premium ``core/__init__.py`` must not win.
        other = CORE.replace("state", "flavor")
        export = _export_job(
            {
                "backend/src/core/models.py": CORE,
                "premium/src/core/__init__.py": "import core.models as models\n",
                "premium/src/core/models.py": other,
                "backend/src/extra/models.py": (
                    "from core import models\n\n\n"
                    "class ExportJob(models.Job):\n    pass\n"
                ),
            }
        )
        self.assertEqual(export.implicit_parent_links, {"job_ptr"})
        self.assertEqual(
            Path(export.implicit_parents[0].file_path).parts[-4:],
            ("backend", "src", "core", "models.py"),
        )

    def test_excluded_match_does_not_block_the_fallback(self) -> None:
        export = _export_job(
            {
                "backend/src/probe/models.py": "X = 1\n",
                "backend/core/models.py": CORE,
                "other/src/core/models.py": CORE,
                **_EXTRA_FILES,
            },
            exclude_globs=["backend/core/*"],
        )
        self.assertEqual(export.implicit_parent_links, {"job_ptr"})
        self.assertEqual(
            Path(export.implicit_parents[0].file_path).parts[-4:],
            ("other", "src", "core", "models.py"),
        )


if __name__ == "__main__":
    unittest.main()
