"""Regression tests for issue #407: an AddField inside
SeparateDatabaseAndState(state_operations=[...]) must count as the field being
brought back, so a historical RemoveField is not reported as
``remove_field_still_referenced``. An AddField that only appears in
``database_operations`` must NOT silence that finding.
"""

from __future__ import annotations

import unittest
from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory

from orm_lens.migrations_parser import MigrationRisk, analyze_migration_risks


def _write(app_dir: Path, name: str, body: str) -> None:
    (app_dir / "migrations").mkdir(parents=True, exist_ok=True)
    (app_dir / "migrations" / f"{name}.py").write_text(body, encoding="utf-8")
    init = app_dir / "migrations" / "__init__.py"
    if not init.exists():
        init.write_text("", encoding="utf-8")


def _rules(findings: Iterable[MigrationRisk]) -> set[str]:
    return {f.rule for f in findings}


_INITIAL = (
    "from django.db import migrations\n"
    "class Migration(migrations.Migration):\n"
    "    dependencies = []\n    operations = []\n"
)
_REMOVE = (
    "from django.db import migrations\n"
    "class Migration(migrations.Migration):\n"
    "    dependencies = [('tasks', '0001_initial')]\n"
    "    operations = [migrations.RemoveField(model_name='task', name='status')]\n"
)
_ADD_FIELD = (
    "migrations.AddField(model_name='task', name='status',\n"
    "            field=models.CharField(max_length=16, null=True))"
)
_RUN_SQL = "migrations.RunSQL('ALTER TABLE tasks_task ADD COLUMN status varchar(16) NULL')"


def _separate(state_ops: str, database_ops: str) -> str:
    return (
        "from django.db import migrations, models\n"
        "class Migration(migrations.Migration):\n"
        "    dependencies = [('tasks', '0002_remove_status')]\n"
        "    operations = [migrations.SeparateDatabaseAndState(\n"
        f"        state_operations=[{state_ops}],\n"
        f"        database_operations=[{database_ops}],\n"
        "    )]\n"
    )


_SCHEMA = {"tasks": {"task": {"id", "title", "status"}}}


class SeparateDatabaseAndStateReintroductionTest(unittest.TestCase):
    def test_state_operations_add_field_silences_finding(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "tasks"
            _write(app, "0001_initial", _INITIAL)
            _write(app, "0002_remove_status", _REMOVE)
            _write(app, "0003_task_status", _separate(_ADD_FIELD, _RUN_SQL))
            rules = _rules(analyze_migration_risks(tmp, current_schema=_SCHEMA))
            self.assertNotIn("remove_field_still_referenced", rules)

    def test_database_operations_add_field_does_not_silence_finding(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "tasks"
            _write(app, "0001_initial", _INITIAL)
            _write(app, "0002_remove_status", _REMOVE)
            _write(app, "0003_task_status", _separate(_RUN_SQL, _ADD_FIELD))
            rules = _rules(analyze_migration_risks(tmp, current_schema=_SCHEMA))
            self.assertIn("remove_field_still_referenced", rules)
