"""Tests for the migration risk analyzer (analyze_migration_risks).

Each test builds a synthetic ``<app>/migrations/`` layout inside ``tmp_path``
and asserts the emitted :class:`MigrationRisk` set. We cover one positive
and one negative case per rule plus edge cases: empty folder, malformed
file, multi-risk file, and confidence differentiation.
"""

from __future__ import annotations

import unittest
from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory

from orm_lens.migrations_parser import (
    MigrationRisk,
    MigrationRiskAnalyzer,
    analyze_migration_risks,
)

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _write(app_dir: Path, name: str, body: str) -> None:
    (app_dir / "migrations").mkdir(parents=True, exist_ok=True)
    (app_dir / "migrations" / f"{name}.py").write_text(body, encoding="utf-8")
    init = app_dir / "migrations" / "__init__.py"
    if not init.exists():
        init.write_text("", encoding="utf-8")


def _by_rule(findings: Iterable[MigrationRisk]) -> dict[str, list[MigrationRisk]]:
    out: dict[str, list[MigrationRisk]] = {}
    for f in findings:
        out.setdefault(f.rule, []).append(f)
    return out


def _empty_schema() -> dict[str, dict[str, set]]:
    """Explicitly opt out of cross-reference so tests don't accidentally pick
    up the analyzer's own package models. Callers that need cross-ref
    supply their own schema."""
    return {}


INIT_MIGRATION = (
    "from django.db import migrations, models\n\n"
    "class Migration(migrations.Migration):\n"
    "    dependencies = []\n"
    "    operations = [migrations.CreateModel(name='Order', fields=[])]\n"
)


def migration_text(field: str) -> str:
    """A second migration adding ``total`` with the given field constructor."""
    return (
        "from django.db import migrations, models\n\n"
        "class Migration(migrations.Migration):\n"
        "    dependencies = [('orders', '0001_initial')]\n"
        "    operations = [\n"
        "        migrations.AddField(model_name='order', name='total',\n"
        f"            field={field})\n"
        "    ]\n"
    )


# ---------------------------------------------------------------------------
# Rule 1: AddField NOT NULL without default
# ---------------------------------------------------------------------------


class AddFieldNotNullTest(unittest.TestCase):
    def test_positive_add_notnull_no_default_on_populated_table(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app,
                "0001_initial",
                (
                    "from django.db import migrations, models\n\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = []\n"
                    "    operations = [migrations.CreateModel(name='Order', fields=[])]\n"
                ),
            )
            _write(
                app,
                "0002_add_status",
                (
                    "from django.db import migrations, models\n\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = [('orders', '0001_initial')]\n"
                    "    operations = [\n"
                    "        migrations.AddField(model_name='order', name='status',\n"
                    "            field=models.CharField(max_length=20))\n"
                    "    ]\n"
                ),
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            rules = _by_rule(findings)
            self.assertIn("add_field_not_null_no_default", rules)
            f = rules["add_field_not_null_no_default"][0]
            self.assertEqual(f.severity, "critical")
            self.assertEqual(f.confidence, "high")
            self.assertEqual(f.model, "order")
            self.assertEqual(f.field, "status")
            self.assertEqual(f.migration, "0002_add_status")

    def test_default_none_is_flagged(self) -> None:
        """``default=None`` fills nothing: the ADD COLUMN still fails on a
        populated table, exactly like no default at all."""
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app,
                "0001_initial",
                (
                    "from django.db import migrations, models\n\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = []\n"
                    "    operations = [migrations.CreateModel(name='Order', fields=[])]\n"
                ),
            )
            _write(
                app,
                "0002_add_total",
                (
                    "from django.db import migrations, models\n\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = [('orders', '0001_initial')]\n"
                    "    operations = [\n"
                    "        migrations.AddField(model_name='order', name='total',\n"
                    "            field=models.IntegerField(default=None))\n"
                    "    ]\n"
                ),
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            rules = _by_rule(findings)
            self.assertIn("add_field_not_null_no_default", rules)
            f = rules["add_field_not_null_no_default"][0]
            self.assertEqual(f.severity, "critical")
            self.assertEqual(f.confidence, "high")
            self.assertEqual(f.field, "total")
            self.assertIn("default=None", f.description)

    def test_db_default_none_is_flagged(self) -> None:
        """``db_default=None`` writes a NULL default, so existing rows fail."""
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app,
                "0001_initial",
                (
                    "from django.db import migrations, models\n\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = []\n"
                    "    operations = [migrations.CreateModel(name='Order', fields=[])]\n"
                ),
            )
            _write(
                app,
                "0002_add_total",
                (
                    "from django.db import migrations, models\n\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = [('orders', '0001_initial')]\n"
                    "    operations = [\n"
                    "        migrations.AddField(model_name='order', name='total',\n"
                    "            field=models.IntegerField(db_default=None))\n"
                    "    ]\n"
                ),
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            rules = _by_rule(findings)
            self.assertIn("add_field_not_null_no_default", rules)
            self.assertIn("db_default=None", rules["add_field_not_null_no_default"][0].description)

    def test_none_default_beats_an_implicit_fill(self) -> None:
        """Django reads ``default`` first and ``db_default`` replaces it, so a
        literal None in either is what the column gets: the blank-string and
        auto_now fills never run, and the migration fails on existing rows."""
        for field in (
            "models.CharField(max_length=20, blank=True, default=None)",
            "models.CharField(max_length=20, blank=True, db_default=None)",
            "models.DateTimeField(auto_now_add=True, default=None)",
            "models.IntegerField(default=5, db_default=None)",
        ):
            with self.subTest(field=field), TemporaryDirectory() as tmp:
                app = Path(tmp) / "orders"
                _write(app, "0001_initial", INIT_MIGRATION)
                _write(app, "0002_add_total", migration_text(field))
                findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
                rules = _by_rule(findings)
                self.assertIn("add_field_not_null_no_default", rules)
                self.assertEqual(
                    rules["add_field_not_null_no_default"][0].severity, "critical"
                )

    def test_negative_usable_default_or_implicit_fill_stays_safe(self) -> None:
        for field in (
            "models.IntegerField(default=5)",
            "models.CharField(max_length=20, blank=True)",
            "models.IntegerField(default=None, db_default=5)",
            # JSON null is a value: Django writes DEFAULT 'null' and the rows fill.
            "models.JSONField(db_default=None)",
        ):
            with self.subTest(field=field), TemporaryDirectory() as tmp:
                app = Path(tmp) / "orders"
                _write(app, "0001_initial", INIT_MIGRATION)
                _write(app, "0002_add_total", migration_text(field))
                findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
                self.assertNotIn("add_field_not_null_no_default", _by_rule(findings))

    def test_negative_default_none_with_null_true_is_safe(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app,
                "0001_initial",
                (
                    "from django.db import migrations, models\n\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = []\n"
                    "    operations = [migrations.CreateModel(name='Order', fields=[])]\n"
                ),
            )
            _write(
                app,
                "0002_add_total",
                (
                    "from django.db import migrations, models\n\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = [('orders', '0001_initial')]\n"
                    "    operations = [\n"
                    "        migrations.AddField(model_name='order', name='total',\n"
                    "            field=models.IntegerField(default=None, null=True))\n"
                    "    ]\n"
                ),
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertNotIn("add_field_not_null_no_default", _by_rule(findings))

    def test_negative_with_default_is_safe(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app,
                "0001_initial",
                (
                    "from django.db import migrations, models\n\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = []\n"
                    "    operations = [migrations.CreateModel(name='Order', fields=[])]\n"
                ),
            )
            _write(
                app,
                "0002_add_status",
                (
                    "from django.db import migrations, models\n\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = [('orders', '0001_initial')]\n"
                    "    operations = [\n"
                    "        migrations.AddField(model_name='order', name='status',\n"
                    "            field=models.CharField(max_length=20, default='new'))\n"
                    "    ]\n"
                ),
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertNotIn(
                "add_field_not_null_no_default", _by_rule(findings)
            )

    def test_negative_null_true_is_safe(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n"
                "    operations = []\n",
            )
            _write(
                app, "0002_add_note",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.AddField(model_name='order',\n"
                "        name='note', field=models.TextField(null=True))]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertNotIn(
                "add_field_not_null_no_default", _by_rule(findings)
            )

    def _add_field_findings(self, field_src: str) -> dict[str, list[MigrationRisk]]:
        """Run the analyzer on 0001 (create Build) + 0002 (AddField ``field_src``)."""
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "builds"
            _write(
                app, "0001_initial",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n"
                "    operations = [migrations.CreateModel(name='Build', fields=[])]\n",
            )
            _write(
                app, "0002_build_cold_storage",
                "import django.db.models\n"
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('builds', '0001_initial')]\n"
                "    operations = [migrations.AddField(model_name='build',\n"
                f"        name='cold_storage', field={field_src})]\n",
            )
            return _by_rule(analyze_migration_risks(tmp, current_schema=_empty_schema()))

    def test_negative_null_boolean_field_is_nullable_by_definition(self) -> None:
        """#338: NullBooleanField sets null=True itself; migrations never write it."""
        rules = self._add_field_findings(
            "models.NullBooleanField(help_text='Build steps stored outside the database.')"
        )
        self.assertNotIn("add_field_not_null_no_default", rules)

    def test_negative_null_boolean_field_dotted_path(self) -> None:
        rules = self._add_field_findings("django.db.models.NullBooleanField()")
        self.assertNotIn("add_field_not_null_no_default", rules)

    def test_positive_boolean_field_without_default_still_flagged(self) -> None:
        rules = self._add_field_findings("models.BooleanField()")
        self.assertIn("add_field_not_null_no_default", rules)

    def test_negative_project_null_field_is_nullable_by_definition(self) -> None:
        """django-oscar's NullCharField forces null=True in its own __init__."""
        rules = self._add_field_findings(
            "oscar.models.fields.NullCharField(max_length=255, unique=True)"
        )
        self.assertNotIn("add_field_not_null_no_default", rules)
        self.assertNotIn("add_field_unique_no_row_default", rules)

    def test_positive_null_prefixed_field_without_keyword_still_flagged(self) -> None:
        """A Null prefix alone does not promise NULL, so the finding stays."""
        rules = self._add_field_findings("utilities.fields.NullSlugField(max_length=50)")
        self.assertIn("add_field_not_null_no_default", rules)

    def test_positive_non_null_project_field_still_flagged(self) -> None:
        """A project field class that does not promise NULL keeps the finding."""
        rules = self._add_field_findings("utilities.fields.ColorField(max_length=7)")
        self.assertIn("add_field_not_null_no_default", rules)

    def test_negative_unique_null_boolean_field_fills_rows_with_null(self) -> None:
        """NULLs never collide in a unique constraint, same as unique=True, null=True."""
        rules = self._add_field_findings("models.NullBooleanField(unique=True)")
        self.assertNotIn("add_field_unique_no_row_default", rules)
        self.assertNotIn("add_field_not_null_no_default", rules)

    def test_positive_unique_nullable_with_db_default_still_flagged(self) -> None:
        """db_default fills existing rows with one value, not NULL, so they collide."""
        for field_src in (
            "models.NullBooleanField(unique=True, db_default=True)",
            "models.BooleanField(null=True, unique=True, db_default=True)",
        ):
            with self.subTest(field_src=field_src):
                rules = self._add_field_findings(field_src)
                self.assertIn("add_field_unique_no_row_default", rules)

    def test_unique_nullable_with_db_default_expression_is_uncertain(self) -> None:
        """A database expression may be evaluated per row (e.g. RandomUUID()),
        so it is a medium warning, not a certain critical collision."""
        rules = self._add_field_findings(
            "models.UUIDField(null=True, unique=True, db_default=RandomUUID())"
        )
        unique = rules.get("add_field_unique_no_row_default", [])
        self.assertEqual(len(unique), 1)
        self.assertEqual(unique[0].confidence, "medium")
        self.assertEqual(unique[0].severity, "warning")

    def test_db_default_expression_wins_over_python_default(self) -> None:
        """ADD COLUMN uses db_default and ignores the Python default, so a
        literal default= must not turn RandomUUID() into a critical finding."""
        rules = self._add_field_findings(
            "models.UUIDField(null=True, unique=True, "
            "default='00000000-0000-0000-0000-000000000001', "
            "db_default=RandomUUID())"
        )
        unique = rules.get("add_field_unique_no_row_default", [])
        self.assertEqual(len(unique), 1)
        self.assertEqual(unique[0].confidence, "medium")
        self.assertEqual(unique[0].severity, "warning")

    def test_negative_unique_nullable_with_db_default_none(self) -> None:
        """db_default=None still fills existing rows with NULL."""
        rules = self._add_field_findings(
            "models.BooleanField(null=True, unique=True, db_default=None)"
        )
        self.assertNotIn("add_field_unique_no_row_default", rules)

    def test_literal_db_default_stays_critical_with_callable_default(self) -> None:
        """ADD COLUMN ignores the Python callable when db_default is set, so a
        literal db_default=True still copies one value to every row."""
        rules = self._add_field_findings(
            "models.BooleanField(null=True, unique=True, default=bool, db_default=True)"
        )
        unique = rules.get("add_field_unique_no_row_default", [])
        self.assertEqual(len(unique), 1)
        self.assertEqual(unique[0].severity, "critical")

    def test_negative_db_default_none_overrides_python_default(self) -> None:
        """db_default=None wins over default=True: existing rows get NULL."""
        rules = self._add_field_findings(
            "models.BooleanField(null=True, unique=True, default=True, db_default=None)"
        )
        self.assertNotIn("add_field_unique_no_row_default", rules)

    def test_negative_non_literal_null_is_not_called_not_null(self) -> None:
        """null=ALLOW_NULL cannot be resolved statically, so no NOT NULL claim."""
        rules = self._add_field_findings("models.BooleanField(null=ALLOW_NULL)")
        self.assertNotIn("add_field_not_null_no_default", rules)

    def test_negative_initial_migration_is_safe(self) -> None:
        """Rule 1 only fires when the table is already populated
        (heuristic: not the first migration in its app)."""
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n"
                "    operations = [\n"
                "        migrations.CreateModel(name='Order', fields=[]),\n"
                "        migrations.AddField(model_name='order', name='status',\n"
                "            field=models.CharField(max_length=20)),\n"
                "    ]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertNotIn(
                "add_field_not_null_no_default", _by_rule(findings)
            )


# ---------------------------------------------------------------------------
# Rule 2a/2b: RemoveField / DeleteModel cross-reference
# ---------------------------------------------------------------------------


class RemoveFieldAndDeleteModelTest(unittest.TestCase):
    def test_positive_remove_field_still_referenced(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_drop_status",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.RemoveField(model_name='order',\n"
                "        name='status')]\n",
            )
            schema = {"orders": {"order": {"status", "id"}}}
            findings = analyze_migration_risks(tmp, current_schema=schema)
            rules = _by_rule(findings)
            self.assertIn("remove_field_still_referenced", rules)
            f = rules["remove_field_still_referenced"][0]
            self.assertEqual(f.severity, "critical")
            self.assertEqual(f.confidence, "high")
            self.assertEqual(f.field, "status")

    def test_negative_remove_field_gone_from_current_schema(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_drop_status",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.RemoveField(model_name='order',\n"
                "        name='status')]\n",
            )
            # `status` NOT in schema → no critical, but still an info flag
            # so reviewers (and blast_radius) see the dropped column (#140).
            schema = {"orders": {"order": {"id"}}}
            findings = analyze_migration_risks(tmp, current_schema=schema)
            rules = _by_rule(findings)
            self.assertNotIn("remove_field_still_referenced", rules)
            self.assertNotIn("remove_field_unverified", rules)
            self.assertIn("remove_field", rules)
            f = rules["remove_field"][0]
            self.assertEqual(f.severity, "info")
            self.assertEqual(f.field, "status")
            self.assertEqual(f.model, "order")

    def test_positive_delete_model_still_referenced(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_drop_order",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.DeleteModel(name='Order')]\n",
            )
            schema = {"orders": {"order": {"id"}}}
            findings = analyze_migration_risks(tmp, current_schema=schema)
            rules = _by_rule(findings)
            self.assertIn("delete_model_still_referenced", rules)
            self.assertEqual(rules["delete_model_still_referenced"][0].model, "Order")

    def test_negative_delete_model_removed_from_schema(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_drop_order",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.DeleteModel(name='Order')]\n",
            )
            schema = {"orders": {}}  # Order no longer defined
            findings = analyze_migration_risks(tmp, current_schema=schema)
            self.assertNotIn(
                "delete_model_still_referenced", _by_rule(findings)
            )

    def test_unverified_when_schema_unavailable(self) -> None:
        """If we pass ``None`` for schema AND the workspace has no models.py,
        removed field/model gets a low-confidence info flag."""
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_drop_status",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.RemoveField(model_name='order',\n"
                "        name='status')]\n",
            )
            findings = analyze_migration_risks(tmp)  # schema=None → auto-scan
            rules = _by_rule(findings)
            self.assertIn("remove_field_unverified", rules)
            self.assertEqual(rules["remove_field_unverified"][0].confidence, "low")
            self.assertEqual(rules["remove_field_unverified"][0].severity, "info")


# ---------------------------------------------------------------------------
# Rule 3: RenameField / RenameModel
# ---------------------------------------------------------------------------


class RenameOperationsTest(unittest.TestCase):
    def test_rename_field_flagged(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_rename",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.RenameField(model_name='order',\n"
                "        old_name='status', new_name='state')]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            rules = _by_rule(findings)
            self.assertIn("rename_field_rolling_deploy", rules)
            f = rules["rename_field_rolling_deploy"][0]
            self.assertEqual(f.severity, "warning")
            self.assertEqual(f.confidence, "medium")

    def test_rename_model_flagged(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_rename",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.RenameModel(old_name='Order',\n"
                "        new_name='Purchase')]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertIn("rename_model_rolling_deploy", _by_rule(findings))

    def test_negative_no_renames_no_flag(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n"
                "    operations = [migrations.CreateModel(name='Order', fields=[])]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertEqual(findings, [])


# ---------------------------------------------------------------------------
# Rule 4: AddIndex without CONCURRENTLY
# ---------------------------------------------------------------------------


class AddIndexTest(unittest.TestCase):
    def test_add_index_flagged_on_populated_table(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_index",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.AddIndex(model_name='order',\n"
                "        index=models.Index(fields=['status'], name='order_status_idx'))]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            risk = _by_rule(findings)["add_index_locks_table"][0]
            self.assertIn("SHARE lock", risk.description)
            self.assertIn("blocking writes", risk.description)
            self.assertIn("reads continue", risk.description)
            self.assertIn("transaction commits", risk.description)

    def test_add_index_concurrently_is_safe(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_index",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    atomic = False\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.AddIndexConcurrently(model_name='order',\n"
                "        index=models.Index(fields=['status']))]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertNotIn("add_index_locks_table", _by_rule(findings))


# ---------------------------------------------------------------------------
# Rule 5: AlterField type change
# ---------------------------------------------------------------------------


class AlterFieldTest(unittest.TestCase):
    def _length_history(self, operations: list[list[str]]) -> list[MigrationRisk]:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            for index, ops in enumerate(operations):
                name = f"{index + 1:04d}_step"
                dependencies = [] if index == 0 else [("orders", f"{index:04d}_step")]
                _write(
                    app, name,
                    "from django.db import migrations, models\n"
                    "class Migration(migrations.Migration):\n"
                    f"    dependencies = {dependencies!r}\n"
                    f"    operations = [{', '.join(ops)}]\n",
                )
            return _by_rule(
                analyze_migration_risks(tmp, current_schema=_empty_schema())
            ).get("alter_field_char_length", [])

    def test_replayed_char_lengths_only_warn_on_shrink(self) -> None:
        findings = self._length_history([
            ["migrations.CreateModel(name='Order', fields=[('code', models.CharField(max_length=255))])"],
            ["migrations.AlterField('order', 'code', models.CharField(max_length=255, unique=True))"],
            ["migrations.AlterField('order', 'code', models.CharField(max_length=300))"],
            ["migrations.AlterField('order', 'code', models.CharField(max_length=100))"],
        ])
        self.assertEqual([f.migration for f in findings], ["0004_step"])
        self.assertIn("300 → 100", findings[0].description)

    def test_effective_operations_binding_drives_length_history(self) -> None:
        cases = [
            (
                "operations = [migrations.AlterField('order', 'code', models.CharField(max_length=50))]"
                "\n    operations = []",
                75, "100 → 75",
            ),
            (
                "operations: list = [migrations.AlterField('order', 'code', models.CharField(max_length=300))]",
                200, "300 → 200",
            ),
            (
                "operations = [migrations.AlterField('order', 'code', models.CharField(max_length=300))]"
                "\n    operations: list",
                200, "300 → 200",
            ),
        ]
        for middle, target, change in cases:
            with self.subTest(binding=middle), TemporaryDirectory() as tmp:
                app = Path(tmp) / "orders"
                bindings = [
                    "operations = [migrations.CreateModel(name='Order', "
                    "fields=[('code', models.CharField(max_length=100))])]",
                    middle,
                    "operations = [migrations.AlterField('order', 'code', "
                    f"models.CharField(max_length={target}))]",
                ]
                for index, binding in enumerate(bindings):
                    dependencies = [] if index == 0 else [("orders", f"{index:04d}_step")]
                    _write(
                        app, f"{index + 1:04d}_step",
                        "from django.db import migrations, models\n"
                        "class Migration(migrations.Migration):\n"
                        f"    dependencies = {dependencies!r}\n    {binding}\n",
                    )
                findings = _by_rule(
                    analyze_migration_risks(tmp, current_schema=_empty_schema())
                ).get("alter_field_char_length", [])
                self.assertEqual([f.migration for f in findings], ["0003_step"])
                self.assertIn(change, findings[0].description)

    def test_operations_concatenation_preserves_prior_narrowing(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n"
                "    operations = [migrations.CreateModel(name='Order', fields=["
                "('code', models.CharField(max_length=100)), ('old', models.TextField())])]\n",
            )
            _write(
                app, "0002_extend",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.AlterField('order', 'code', models.CharField(max_length=50))]\n"
                "    operations = operations + [migrations.RemoveField('order', 'old')]\n",
            )
            findings = _by_rule(
                analyze_migration_risks(tmp, current_schema=_empty_schema())
            ).get("alter_field_char_length", [])
            self.assertEqual([f.migration for f in findings], ["0002_extend"])
            self.assertIn("100 → 50", findings[0].description)

    def test_lengths_follow_field_and_model_lifecycle(self) -> None:
        findings = self._length_history([
            ["migrations.CreateModel(name='Order', fields=[])"],
            [
                "migrations.AddField('order', 'code', models.SlugField(max_length=255))",
                "migrations.RenameField('order', 'code', 'slug')",
                "migrations.RenameModel('Order', 'Purchase')",
                "migrations.AlterField('purchase', 'slug', models.SlugField(max_length=255))",
                "migrations.RemoveField('purchase', 'slug')",
                "migrations.AddField('purchase', 'slug', models.SlugField(max_length=20))",
                "migrations.AlterField('purchase', 'slug', models.SlugField(max_length=30))",
                "migrations.AlterField('purchase', 'slug', models.SlugField(max_length=10))",
                "migrations.DeleteModel('Purchase')",
                "migrations.CreateModel(name='Purchase', fields=[('slug', models.SlugField(max_length=5))])",
                "migrations.AlterField('purchase', 'slug', models.SlugField(max_length=10))",
            ],
        ])
        self.assertEqual(len(findings), 1)
        self.assertIn("30 → 10", findings[0].description)

    def test_unreadable_length_discards_previous_length(self) -> None:
        findings = self._length_history([
            ["migrations.CreateModel(name='Order', fields=[('code', models.CharField(max_length=255))])"],
            ["migrations.AlterField('order', 'code', models.CharField(max_length=UNKNOWN))"],
            ["migrations.AlterField('order', 'code', models.CharField(max_length=255))"],
        ])
        self.assertEqual([f.migration for f in findings], ["0003_step"])
        self.assertIn("if this narrows", findings[0].description)

    def test_missing_migration_keeps_previous_length_unknown(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n"
                "    operations = [migrations.CreateModel(name='Order', "
                "fields=[('code', models.CharField(max_length=255))])]\n",
            )
            _write(
                app, "0003_alter",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0002_unavailable')]\n"
                "    operations = [migrations.AlterField('order', 'code', "
                "models.CharField(max_length=300))]\n",
            )
            findings = _by_rule(analyze_migration_risks(tmp, current_schema={}))
            self.assertIn("alter_field_char_length", findings)

    def test_squash_does_not_hide_original_narrowing(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            for name, length, dependencies, replaces in [
                ("0001_initial", 255, [], []),
                ("0002_shrink", 200, [("orders", "0001_initial")], []),
                ("0003_shrink", 100, [("orders", "0002_shrink")], []),
                ("0001_squashed_0003", 100, [], [
                    ("orders", "0001_initial"), ("orders", "0002_shrink"),
                    ("orders", "0003_shrink"),
                ]),
            ]:
                field = f"models.CharField(max_length={length})"
                op = (
                    f"migrations.CreateModel(name='Order', fields=[('code', {field})])"
                    if name.startswith("0001")
                    else f"migrations.AlterField('order', 'code', {field})"
                )
                _write(
                    app, name,
                    "from django.db import migrations, models\n"
                    "class Migration(migrations.Migration):\n"
                    f"    dependencies = {dependencies!r}\n"
                    f"    replaces = {replaces!r}\n"
                    f"    operations = [{op}]\n",
                )
            findings = _by_rule(analyze_migration_risks(tmp, current_schema={}))
            self.assertEqual(
                [f.migration for f in findings["alter_field_char_length"]],
                ["0002_shrink", "0003_shrink"],
            )

    def test_opaque_operations_invalidate_lengths_until_reestablished(self) -> None:
        for operations in (
            "[WIDEN]",
            "make_operations()",
            "[CustomAlterField('order', 'code', models.CharField(max_length=300))]",
            "[migrations.RunSQL('ALTER TABLE orders_order ALTER COLUMN code TYPE varchar(300)', state_operations=[WIDEN])]",
            "[migrations.AlterField(model_name=MODEL_NAME, name=FIELD_NAME, field=models.CharField(max_length=300))]",
        ):
            with self.subTest(operations=operations), TemporaryDirectory() as tmp:
                app = Path(tmp) / "orders"
                _write(
                    app, "0001_initial",
                    "from django.db import migrations, models\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = []\n"
                    "    operations = [migrations.CreateModel(name='Order', "
                    "fields=[('code', models.CharField(max_length=100))])]\n",
                )
                _write(
                    app, "0002_opaque",
                    "from django.db import migrations, models\n"
                    "WIDEN = migrations.AlterField('order', 'code', models.CharField(max_length=300))\n"
                    "MODEL_NAME = 'order'\nFIELD_NAME = 'code'\n"
                    "def make_operations(): return [WIDEN]\n"
                    "class CustomAlterField(migrations.AlterField): pass\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = [('orders', '0001_initial')]\n"
                    f"    operations = {operations}\n",
                )
                for name, dependency, length in [
                    ("0003_narrow", "0002_opaque", 200),
                    ("0004_widen", "0003_narrow", 250),
                ]:
                    _write(
                        app, name,
                        "from django.db import migrations, models\n"
                        "class Migration(migrations.Migration):\n"
                        f"    dependencies = [('orders', '{dependency}')]\n"
                        "    operations = [migrations.AlterField('order', 'code', "
                        f"models.CharField(max_length={length}))]\n",
                    )
                findings = _by_rule(analyze_migration_risks(tmp, current_schema={}))
                self.assertEqual(
                    [
                        f.migration for f in findings.get("alter_field_char_length", [])
                        if f.model == "order"
                    ],
                    ["0003_narrow"],
                )

    def test_char_field_length_change_flagged(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_shrink",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.AlterField(model_name='order',\n"
                "        name='code', field=models.CharField(max_length=8))]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertIn("alter_field_char_length", _by_rule(findings))

    def test_char_field_subclass_length_change_flagged(self) -> None:
        """SlugField, EmailField and URLField are varchar columns too, and a
        project's own CharField subclass keeps the name."""
        for field in (
            "models.SlugField(max_length=8)",
            "models.EmailField(max_length=100)",
            "models.URLField(max_length=120)",
            "myapp.fields.LowercaseCharField(max_length=8)",
        ):
            with self.subTest(field=field), TemporaryDirectory() as tmp:
                app = Path(tmp) / "orders"
                _write(
                    app, "0001_initial",
                    "from django.db import migrations\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = []\n    operations = []\n",
                )
                _write(
                    app, "0002_shrink",
                    "from django.db import migrations, models\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = [('orders', '0001_initial')]\n"
                    "    operations = [migrations.AlterField(model_name='order',\n"
                    f"        name='code', field={field})]\n",
                )
                findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
                self.assertEqual(
                    [f.rule for f in findings], ["alter_field_char_length"]
                )
                type_name = field.split("(")[0].rsplit(".", 1)[-1]
                self.assertIn(f"to {type_name}(max_length=", findings[0].description)

    def test_text_field_max_length_is_not_flagged(self) -> None:
        """TextField's max_length only limits the form widget, not the column."""
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_text",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.AlterField(model_name='order',\n"
                "        name='notes', field=models.TextField(max_length=500))]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertNotIn("alter_field_char_length", _by_rule(findings))

    def test_int_widening_flagged(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_bigint",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.AlterField(model_name='order',\n"
                "        name='qty', field=models.BigIntegerField())]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertIn("alter_field_int_type", _by_rule(findings))

    def test_alter_field_bool_default_is_not_flagged(self) -> None:
        """Changing only the default on a Boolean/other field is not a type
        change we flag under rule 5."""
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_default",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [migrations.AlterField(model_name='order',\n"
                "        name='active', field=models.BooleanField(default=True))]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            rules = _by_rule(findings)
            self.assertNotIn("alter_field_char_length", rules)
            self.assertNotIn("alter_field_int_type", rules)


# ---------------------------------------------------------------------------
# Rule 6: RunSQL without reverse_sql
# ---------------------------------------------------------------------------


class RunSQLTest(unittest.TestCase):
    def test_positive_no_reverse_flagged(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n"
                "    operations = [migrations.RunSQL(sql='UPDATE orders SET x=1')]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertIn("runsql_no_reverse", _by_rule(findings))

    def test_negative_with_reverse_sql_kwarg(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n"
                "    operations = [migrations.RunSQL(\n"
                "        sql='UPDATE orders SET x=1',\n"
                "        reverse_sql='UPDATE orders SET x=0')]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertNotIn("runsql_no_reverse", _by_rule(findings))

    def test_negative_with_reverse_positional(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n"
                "    operations = [migrations.RunSQL('UP', 'DOWN')]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertNotIn("runsql_no_reverse", _by_rule(findings))

    def test_positive_explicit_none_reverse(self) -> None:
        # Django's RunSQL.reversible is ``reverse_sql is not None``.
        for call in (
            "migrations.RunSQL('UPDATE orders SET x=1', None)",
            "migrations.RunSQL('UPDATE orders SET x=1', reverse_sql=None)",
        ):
            with self.subTest(call=call), TemporaryDirectory() as tmp:
                app = Path(tmp) / "orders"
                _write(
                    app, "0001_initial",
                    "from django.db import migrations\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = []\n"
                    f"    operations = [{call}]\n",
                )
                findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
                self.assertIn("runsql_no_reverse", _by_rule(findings))


# ---------------------------------------------------------------------------
# Rule 7: AddField unique=True
# ---------------------------------------------------------------------------


class AddFieldUniqueTest(unittest.TestCase):
    def test_positive_unique_no_default_high_confidence(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "users"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_unique_email",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('users', '0001_initial')]\n"
                "    operations = [migrations.AddField(model_name='user',\n"
                "        name='email',\n"
                "        field=models.EmailField(unique=True, default=''))]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            rules = _by_rule(findings)
            self.assertIn("add_field_unique_no_row_default", rules)
            f = rules["add_field_unique_no_row_default"][0]
            self.assertEqual(f.confidence, "high")
            self.assertEqual(f.severity, "critical")

    def test_confidence_medium_with_callable_default(self) -> None:
        """A callable default (uuid.uuid4) produces unique values per row →
        confidence medium (still flag as reviewer should verify)."""
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "users"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_unique_token",
                "from django.db import migrations, models\n"
                "import uuid\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('users', '0001_initial')]\n"
                "    operations = [migrations.AddField(model_name='user',\n"
                "        name='token',\n"
                "        field=models.UUIDField(unique=True, default=uuid.uuid4))]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            rules = _by_rule(findings)
            self.assertIn("add_field_unique_no_row_default", rules)
            f = rules["add_field_unique_no_row_default"][0]
            self.assertEqual(f.confidence, "medium")
            self.assertEqual(f.severity, "warning")

    def test_negative_non_unique_no_flag(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "users"
            _write(
                app, "0001_initial",
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = []\n    operations = []\n",
            )
            _write(
                app, "0002_add_name",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('users', '0001_initial')]\n"
                "    operations = [migrations.AddField(model_name='user',\n"
                "        name='name', field=models.CharField(max_length=50,\n"
                "        default=''))]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertNotIn(
                "add_field_unique_no_row_default", _by_rule(findings)
            )


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class EdgeCaseTest(unittest.TestCase):
    def test_empty_migrations_folder(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            (app / "migrations").mkdir(parents=True)
            (app / "migrations" / "__init__.py").write_text("", encoding="utf-8")
            self.assertEqual(
                analyze_migration_risks(tmp, current_schema=_empty_schema()),
                [],
            )

    def test_no_migrations_folder_at_all(self) -> None:
        with TemporaryDirectory() as tmp:
            self.assertEqual(
                analyze_migration_risks(tmp, current_schema=_empty_schema()),
                [],
            )

    def test_malformed_migration_file_is_skipped(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(app, "0001_initial",
                   "from django.db import migrations\n"
                   "class Migration(migrations.Migration):\n"
                   "    dependencies = []\n    operations = []\n")
            # Malformed follow-up: unbalanced parens, syntax error.
            _write(app, "0002_broken",
                   "from django.db import migrations, models\n\n"
                   "class Migration(migrations.Migration:\n"
                   "    operations = [ [ [ [ \n")
            # Should not crash; good migration below the broken one still parses.
            _write(app, "0003_add",
                   "from django.db import migrations, models\n"
                   "class Migration(migrations.Migration):\n"
                   "    dependencies = [('orders', '0001_initial')]\n"
                   "    operations = [migrations.AddField(model_name='order',\n"
                   "        name='status', field=models.CharField(max_length=20))]\n")
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            self.assertIn(
                "add_field_not_null_no_default", _by_rule(findings)
            )

    def test_multiple_risks_in_one_migration(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(app, "0001_initial",
                   "from django.db import migrations\n"
                   "class Migration(migrations.Migration):\n"
                   "    dependencies = []\n    operations = []\n")
            _write(
                app, "0002_multi",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [\n"
                "        migrations.AddField(model_name='order', name='code',\n"
                "            field=models.CharField(max_length=20)),\n"
                "        migrations.RenameField(model_name='order',\n"
                "            old_name='ts', new_name='created_at'),\n"
                "        migrations.RunSQL(sql='UPDATE orders SET x=1'),\n"
                "        migrations.AddIndex(model_name='order',\n"
                "            index=models.Index(fields=['code'])),\n"
                "    ]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            rules = _by_rule(findings)
            self.assertIn("add_field_not_null_no_default", rules)
            self.assertIn("rename_field_rolling_deploy", rules)
            self.assertIn("runsql_no_reverse", rules)
            self.assertIn("add_index_locks_table", rules)

    def test_confidence_differentiation_high_vs_medium(self) -> None:
        """One migration file, two AddField ops — one hits rule 1 (high),
        the other hits rule 7 with a callable default (medium)."""
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "users"
            _write(app, "0001_initial",
                   "from django.db import migrations\n"
                   "class Migration(migrations.Migration):\n"
                   "    dependencies = []\n    operations = []\n")
            _write(
                app, "0002_two_flavors",
                "from django.db import migrations, models\n"
                "import uuid\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('users', '0001_initial')]\n"
                "    operations = [\n"
                "        migrations.AddField(model_name='user', name='role',\n"
                "            field=models.CharField(max_length=20)),\n"
                "        migrations.AddField(model_name='user', name='token',\n"
                "            field=models.UUIDField(unique=True,\n"
                "                default=uuid.uuid4)),\n"
                "    ]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            confidences = {(f.rule, f.confidence) for f in findings}
            self.assertIn(("add_field_not_null_no_default", "high"), confidences)
            self.assertIn(
                ("add_field_unique_no_row_default", "medium"), confidences
            )

    def test_sort_order_critical_before_warning_before_info(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(app, "0001_initial",
                   "from django.db import migrations\n"
                   "class Migration(migrations.Migration):\n"
                   "    dependencies = []\n    operations = []\n")
            _write(
                app, "0002_mixed",
                "from django.db import migrations, models\n"
                "class Migration(migrations.Migration):\n"
                "    dependencies = [('orders', '0001_initial')]\n"
                "    operations = [\n"
                "        migrations.RunSQL(sql='SELECT 1'),\n"  # warning
                "        migrations.AddField(model_name='order', name='code',\n"
                "            field=models.CharField(max_length=20)),\n"  # critical
                "    ]\n",
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            severities = [f.severity for f in findings]
            # No 'info' present here — just verify critical precedes warning.
            self.assertEqual(severities[0], "critical")
            self.assertIn("warning", severities)
            self.assertLess(
                severities.index("critical"),
                severities.index("warning"),
            )

    def test_skips_venv_and_node_modules(self) -> None:
        with TemporaryDirectory() as tmp:
            # A "real" app + a poisoned copy inside .venv → poisoned must be
            # ignored so we don't flag risks from vendored third-party
            # migrations the user doesn't own.
            for prefix in ("", ".venv/site-packages/"):
                app = Path(tmp) / prefix / "otherapp"
                _write(
                    app, "0001_initial",
                    "from django.db import migrations\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = []\n    operations = []\n",
                )
                _write(
                    app, "0002_add",
                    "from django.db import migrations, models\n"
                    "class Migration(migrations.Migration):\n"
                    "    dependencies = [('otherapp', '0001_initial')]\n"
                    "    operations = [migrations.AddField(model_name='thing',\n"
                    "        name='x', field=models.IntegerField())]\n",
                )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
            # Exactly one hit — the one under the top-level app, not the
            # vendored duplicate under .venv/.
            hits = [
                f for f in findings
                if f.rule == "add_field_not_null_no_default"
            ]
            self.assertEqual(len(hits), 1)
            self.assertNotIn(".venv", hits[0].file_path.replace("\\", "/"))

    def test_direct_analyzer_instance_returns_empty_on_syntax_error(self) -> None:
        """Direct API: MigrationRiskAnalyzer should swallow SyntaxError."""
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "broken.py"
            path.write_text("class Migration( : ohno\n", encoding="utf-8")
            analyzer = MigrationRiskAnalyzer(
                file_path=path,
                app="broken",
                migration_name="broken",
                migration_index=1,
            )
            self.assertEqual(analyzer.analyze(), [])


# ---------------------------------------------------------------------------
# Real-world precision: each case below was a false "critical" on NetBox,
# PostHog, authentik, Plane, paperless-ngx or Healthchecks (407 findings
# before, 2 real ones after).
# ---------------------------------------------------------------------------

_INITIAL = (
    "from django.db import migrations, models\n"
    "class Migration(migrations.Migration):\n"
    "    dependencies = []\n"
    "    operations = [migrations.CreateModel(name='Order', fields=[])]\n"
)


def _second(ops: str, extra: str = "", header: str = "") -> str:
    return (
        "import django.db.models.deletion\n"
        "from django.db import migrations, models\n"
        f"{header}"
        "class Migration(migrations.Migration):\n"
        "    dependencies = [('orders', '0001_initial')]\n"
        f"{extra}"
        f"    operations = [\n{ops}    ]\n"
    )


class RealWorldPrecisionTest(unittest.TestCase):
    def _rules(self, ops: str, extra: str = "", header: str = "", schema=None):
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(app, "0001_initial", _INITIAL)
            _write(app, "0002_change", _second(ops, extra, header))
            findings = analyze_migration_risks(
                tmp, current_schema=schema if schema is not None else _empty_schema()
            )
        return _by_rule(findings)

    def _add(self, field: str) -> str:
        return f"        migrations.AddField(model_name='order', name='x', field={field}),\n"

    def test_fields_without_a_column_are_not_not_null_risks(self) -> None:
        for field in (
            "models.ManyToManyField(to='orders.Order')",
            "taggit.managers.TaggableManager(through='extras.TaggedItem', to='extras.Tag')",
        ):
            self.assertNotIn("add_field_not_null_no_default", self._rules(self._add(field)), field)

    def test_django_fills_blank_strings_auto_now_and_db_default(self) -> None:
        for field in (
            "models.CharField(blank=True, max_length=50)",
            "models.TextField(blank=True)",
            "utilities.fields.ColorField(blank=True, max_length=6)",
            "LowercaseSlugField(blank=True)",
            "models.DateTimeField(auto_now_add=True)",
            "models.DateField(auto_now=True)",
            "django_extensions.db.fields.ModificationDateTimeField(auto_now=True, verbose_name='modified')",
            "django_extensions.db.fields.CreationDateTimeField(auto_now_add=True)",
            "models.IntegerField(db_default=0)",
        ):
            self.assertNotIn("add_field_not_null_no_default", self._rules(self._add(field)), field)

    def test_real_not_null_risks_still_fire(self) -> None:
        for field in (
            "models.CharField(max_length=50)",
            "models.IntegerField(blank=True)",  # no empty string for integers
            "django_extensions.db.fields.ModificationDateTimeField()",  # no auto_now
            "models.IntegerField(auto_now=True)",  # auto_now only fills date fields
            "models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='orders.order')",
        ):
            rules = self._rules(self._add(field))
            self.assertIn("add_field_not_null_no_default", rules, field)
            self.assertEqual(rules["add_field_not_null_no_default"][0].severity, "critical")

    def test_table_created_in_the_same_migration_is_empty(self) -> None:
        ops = (
            "        migrations.CreateModel(name='Line', fields=[]),\n"
            "        migrations.AddField(model_name='line', name='order', field=models.ForeignKey("
            "on_delete=django.db.models.deletion.CASCADE, to='orders.order')),\n"
            "        migrations.AddIndex(model_name='line', index=models.Index(fields=['order'], name='i')),\n"
        )
        rules = self._rules(ops)
        self.assertNotIn("add_field_not_null_no_default", rules)
        self.assertNotIn("add_index_locks_table", rules)
        # The same AddIndex on an existing table still flags.
        existing = self._rules(
            "        migrations.AddIndex(model_name='order', index=models.Index(fields=['id'], name='i')),\n"
        )
        self.assertIn("add_index_locks_table", existing)

    def test_squashed_migration_only_runs_on_a_fresh_database(self) -> None:
        rules = self._rules(
            self._add("models.CharField(max_length=50)"),
            extra="    replaces = [('orders', '0002_a'), ('orders', '0003_b')]\n",
        )
        self.assertNotIn("add_field_not_null_no_default", rules)

    def test_second_initial_migration_only_runs_on_a_fresh_database(self) -> None:
        # makemigrations splits cross-app FKs into a second migration that is
        # also marked initial = True. Like a squashed migration it only ever
        # runs on a fresh database (or is faked with --fake-initial), so a NOT
        # NULL FK there must not be flagged as hitting populated rows.
        rules = self._rules(
            self._add("models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='orders.order')"),
            extra="    initial = True\n",
        )
        self.assertNotIn("add_field_not_null_no_default", rules)
        # Without the flag the same field on a later migration still flags.
        self.assertIn(
            "add_field_not_null_no_default",
            self._rules(self._add("models.CharField(max_length=50)")),
        )

    def test_initial_migration_with_data_op_is_not_exempt(self) -> None:
        # A second initial = True migration that runs a data operation first
        # can populate the table before a NOT NULL column arrives. The fresh-
        # database exemption must not hide that real IntegrityError risk.
        add = self._add("models.CharField(max_length=50)")
        flagged = self._rules(
            "        migrations.RunPython(seed, migrations.RunPython.noop),\n" + add,
            extra="    initial = True\n",
        )
        self.assertIn("add_field_not_null_no_default", flagged)
        self.assertEqual(flagged["add_field_not_null_no_default"][0].severity, "warning")
        # With no preceding data operation the initial migration stays exempt.
        self.assertNotIn(
            "add_field_not_null_no_default",
            self._rules(add, extra="    initial = True\n"),
        )

    def test_created_model_not_exempt_after_data_op(self) -> None:
        # makemigrations can create a model and split its NOT NULL field into
        # an AddField in the same migration; a just-created model is still
        # empty. Once a data operation inserts rows, that creation-based
        # exemption must no longer hide a later NOT NULL AddField.
        create = "        migrations.CreateModel(name='Line', fields=[]),\n"
        run = "        migrations.RunPython(seed, migrations.RunPython.noop),\n"
        line_add = (
            "        migrations.AddField(model_name='line', name='x', "
            "field=models.CharField(max_length=50)),\n"
        )
        self.assertIn("add_field_not_null_no_default", self._rules(create + run + line_add))
        # With no intervening data operation a just-created model stays exempt.
        self.assertNotIn(
            "add_field_not_null_no_default",
            self._rules(create + line_add),
        )

    def test_select_for_update_is_not_a_row_change(self) -> None:
        # A locking SELECT mentions UPDATE but changes no rows; matching the
        # keyword anywhere in the SQL would wrongly soften a critical NOT NULL
        # finding. Classify each statement by its leading verb instead.
        add = self._add("models.CharField(max_length=50)")
        lock = self._rules(
            "        migrations.RunSQL(\n"
            "            [('SELECT id FROM orders_order FOR UPDATE', None)],\n"
            "            migrations.RunSQL.noop),\n" + add,
        )
        self.assertEqual(lock["add_field_not_null_no_default"][0].severity, "critical")
        # A CTE-led statement that ends in a row change is still detected.
        cte = self._rules(
            "        migrations.RunSQL(\n"
            "            [('WITH t AS (SELECT id FROM orders_order) "
            "UPDATE orders_order SET x = 1', [None])],\n"
            "            migrations.RunSQL.noop),\n" + add,
        )
        self.assertEqual(cte["add_field_not_null_no_default"][0].severity, "warning")

    def test_comment_marker_inside_literal_is_not_a_comment(self) -> None:
        # PostgreSQL allows any character inside a string literal, so '--'
        # there is data, not a comment. Stripping comments quote-unaware
        # eats the rest of the line and hides a real INSERT that follows,
        # wrongly keeping the critical severity for the NOT NULL AddField.
        add = self._add("models.CharField(max_length=50)")
        trap = self._rules(
            "        migrations.RunSQL(\n"
            "            [(\"SELECT '--'; INSERT INTO orders_order (id) VALUES (1)\", [None])],\n"
            "            migrations.RunSQL.noop),\n" + add,
        )
        self.assertEqual(trap["add_field_not_null_no_default"][0].severity, "warning")
        # The same literal without a row change stays a plain SELECT: the
        # quote-aware pass must not turn the marker into a false positive.
        plain = self._rules(
            "        migrations.RunSQL(\n"
            "            [(\"SELECT '--' FROM orders_order\", None)],\n"
            "            migrations.RunSQL.noop),\n" + add,
        )
        self.assertEqual(plain["add_field_not_null_no_default"][0].severity, "critical")

    def test_modifying_cte_body_counts_as_data_op(self) -> None:
        # PostgreSQL runs a data-modifying CTE even when the trailing
        # statement is a plain SELECT, so the INSERT inside the CTE body
        # must be classified, not just the tail after the closing paren.
        add = self._add("models.CharField(max_length=50)")
        seeded = self._rules(
            "        migrations.RunSQL(\n"
            "            [('WITH seeded AS (INSERT INTO orders_order (id) VALUES (1) "
            "RETURNING id) SELECT id FROM seeded', [None])],\n"
            "            migrations.RunSQL.noop),\n" + add,
        )
        self.assertEqual(seeded["add_field_not_null_no_default"][0].severity, "warning")
        # A SELECT-only CTE is still a non-modifying statement.
        reads = self._rules(
            "        migrations.RunSQL(\n"
            "            [('WITH totals AS (SELECT count(*) FROM orders_order) "
            "SELECT count(*) FROM totals', None)],\n"
            "            migrations.RunSQL.noop),\n" + add,
        )
        self.assertEqual(reads["add_field_not_null_no_default"][0].severity, "critical")

    def test_data_op_before_creation_keeps_model_exempt(self) -> None:
        # A data operation that runs before the model is created cannot have
        # populated its table, so it must not reject the creation-based
        # exemption; only one that runs after CreateModel can.
        run = (
            "        migrations.RunSQL(\n"
            "            [('UPDATE orders_order SET x = 1', [None])],\n"
            "            migrations.RunSQL.noop),\n"
        )
        create = "        migrations.CreateModel(name='Line', fields=[]),\n"
        line_add = (
            "        migrations.AddField(model_name='line', name='x', "
            "field=models.CharField(max_length=50)),\n"
        )
        self.assertNotIn(
            "add_field_not_null_no_default",
            self._rules(run + create + line_add),
        )
        # An operation after creation still rejects the exemption.
        self.assertIn(
            "add_field_not_null_no_default",
            self._rules(create + run + line_add),
        )

    def test_run_sql_insert_counts_as_data_op_in_initial_migration(self) -> None:
        # An INSERT in an initial migration populates the table just as a
        # RunPython does, so a later NOT NULL field without a default is a real
        # risk and must not be suppressed by the fresh-database exemption.
        add = self._add("models.CharField(max_length=50)")
        insert = (
            "        migrations.RunSQL("
            "'INSERT INTO orders_order (id) VALUES (1)', "
            "migrations.RunSQL.noop),\n"
        )
        self.assertIn("add_field_not_null_no_default", self._rules(insert + add, extra="    initial = True\n"))
        # With no preceding data operation the initial migration stays exempt.
        self.assertNotIn(
            "add_field_not_null_no_default",
            self._rules(add, extra="    initial = True\n"),
        )

    def test_initial_migration_after_seeded_first_is_not_exempt(self) -> None:
        # 0001 seeds rows with a data operation; 0002 is marked initial = True.
        # Django still executes the second migration against the seeded table
        # (initial only matters to --fake-initial), so the fresh-database
        # exemption must not hide a NOT NULL AddField there. The finding is
        # softened, not dropped: the earlier operation may also have emptied
        # the table.
        seeded = (
            "from django.db import migrations\n"
            "def seed(apps, schema_editor):\n"
            "    pass\n"
            "class Migration(migrations.Migration):\n"
            "    dependencies = []\n"
            "    operations = [\n"
            "        migrations.RunPython(seed, migrations.RunPython.noop),\n"
            "    ]\n"
        )
        add = self._add("models.CharField(max_length=50)")
        for first, expected in ((seeded, True), (_INITIAL, False)):
            with TemporaryDirectory() as tmp:
                app = Path(tmp) / "orders"
                _write(app, "0001_initial", first)
                _write(app, "0002_change", _second(add, extra="    initial = True\n"))
                findings = analyze_migration_risks(
                    tmp, current_schema=_empty_schema()
                )
            rules = _by_rule(findings)
            if expected:
                self.assertIn("add_field_not_null_no_default", rules)
                self.assertEqual(
                    rules["add_field_not_null_no_default"][0].severity, "warning"
                )
            else:
                self.assertNotIn("add_field_not_null_no_default", rules)

    def test_ordinary_migration_after_seeded_first_keeps_critical(self) -> None:
        # A data operation in 0001 does not make the table empty when a later
        # ordinary (non-initial) migration runs: seeded rows persist until
        # something deletes them, so the NOT NULL finding keeps critical
        # severity there. Only a second ``initial = True`` migration — the
        # fresh-database context — earns the historical soften.
        seeded = (
            "from django.db import migrations\n"
            "def seed(apps, schema_editor):\n"
            "    pass\n"
            "class Migration(migrations.Migration):\n"
            "    dependencies = []\n"
            "    operations = [\n"
            "        migrations.RunPython(seed, migrations.RunPython.noop),\n"
            "    ]\n"
        )
        add = self._add("models.CharField(max_length=50)")
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(app, "0001_initial", seeded)
            _write(app, "0002_change", _second(add))
            findings = analyze_migration_risks(
                tmp, current_schema=_empty_schema()
            )
        rules = _by_rule(findings)
        self.assertIn("add_field_not_null_no_default", rules)
        self.assertEqual(rules["add_field_not_null_no_default"][0].severity, "critical")

    def test_run_sql_query_param_pair_counts_as_data_op(self) -> None:
        # Django's RunSQL also accepts query/parameter pairs, e.g.
        # [("UPDATE ...", [None])]. The pair must be unwrapped before the
        # row-changing check, both within a file and across the app replay —
        # otherwise an INSERT/UPDATE expressed as a pair silently keeps the
        # fresh-database exemption alive.
        add = self._add("models.CharField(max_length=50)")
        pair = (
            "        migrations.RunSQL(\n"
            "            [('UPDATE orders_order SET x = 1', [None])],\n"
            "            migrations.RunSQL.noop),\n"
        )
        softened = self._rules(pair + add, extra="    initial = True\n")
        self.assertIn("add_field_not_null_no_default", softened)
        self.assertEqual(
            softened["add_field_not_null_no_default"][0].severity, "warning"
        )
        # A read-only pair is not a data operation: the exemption holds.
        read_only = self._rules(
            "        migrations.RunSQL(\n"
            "            [('SELECT COUNT(*) FROM orders_order', [None])],\n"
            "            migrations.RunSQL.noop),\n" + add,
            extra="    initial = True\n",
        )
        self.assertNotIn("add_field_not_null_no_default", read_only)
        # Cross-file: 0001 seeds via a pair-form INSERT, so a second
        # initial = True migration is not exempt (replay-loop detection).
        seeded_pair = (
            "from django.db import migrations\n"
            "class Migration(migrations.Migration):\n"
            "    dependencies = []\n"
            "    operations = [\n"
            "        migrations.RunSQL(\n"
            "            [('INSERT INTO orders_order (id) VALUES (1)', [1])],\n"
            "            migrations.RunSQL.noop),\n"
            "    ]\n"
        )
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(app, "0001_initial", seeded_pair)
            _write(app, "0002_change", _second(add, extra="    initial = True\n"))
            findings = analyze_migration_risks(
                tmp, current_schema=_empty_schema()
            )
        replayed = _by_rule(findings)
        self.assertIn("add_field_not_null_no_default", replayed)
        self.assertEqual(
            replayed["add_field_not_null_no_default"][0].severity, "warning"
        )

    def test_nullable_unique_column_fills_rows_with_null(self) -> None:
        for field in (
            "models.CharField(blank=True, max_length=12, null=True, unique=True)",
            "models.UUIDField(null=True, unique=True)",
            "models.TextField(default=None, null=True, unique=True)",
        ):
            self.assertNotIn("add_field_unique_no_row_default", self._rules(self._add(field)), field)
        rules = self._rules(self._add("models.CharField(max_length=5, default='x', unique=True)"))
        self.assertIn("add_field_unique_no_row_default", rules)

    def test_data_operation_first_downgrades_not_null(self) -> None:
        add = self._add("models.CharField(max_length=50)")
        python_first = self._rules("        migrations.RunPython(wipe, migrations.RunPython.noop),\n" + add)
        f = python_first["add_field_not_null_no_default"][0]
        self.assertEqual((f.severity, f.confidence), ("warning", "medium"))
        delete_first = self._rules(
            "        migrations.RunSQL(WIPE, migrations.RunSQL.noop),\n" + add,
            header="WIPE = 'DELETE FROM orders_order'\n",
        )
        self.assertEqual(delete_first["add_field_not_null_no_default"][0].severity, "warning")
        # DDL that leaves the rows alone does not soften anything.
        ddl_first = self._rules(
            "        migrations.RunSQL(DROP, migrations.RunSQL.noop),\n" + add,
            header="DROP = 'DROP FUNCTION f'\n",
        )
        self.assertEqual(ddl_first["add_field_not_null_no_default"][0].severity, "critical")

    def test_unpacked_field_options_are_warning_low(self) -> None:
        rules = self._rules(
            self._add("models.CharField(**app_settings.HARDWARE_ID_OPTIONS)")
        )
        hits = rules["add_field_not_null_no_default"]
        self.assertEqual(len(hits), 1)
        finding = hits[0]
        self.assertEqual((finding.severity, finding.confidence), ("warning", "low"))
        self.assertIn("**", finding.description)
        self.assertIn("null=True", finding.description)
        self.assertIn("default", finding.description)
        self.assertNotIn("IntegrityError", finding.description)

    def test_unpacked_explicit_null_false_may_supply_a_default(self) -> None:
        rules = self._rules(self._add("models.CharField(null=False, **extra)"))
        hits = rules["add_field_not_null_no_default"]
        self.assertEqual(len(hits), 1)
        finding = hits[0]
        self.assertEqual((finding.severity, finding.confidence), ("warning", "low"))
        self.assertIn("**", finding.description)
        self.assertIn("default", finding.description)
        # null=False is on the call, so the note must name the default only.
        self.assertNotIn("null=True", finding.description)
        self.assertNotIn("could not be read", finding.description)
        self.assertNotIn("IntegrityError", finding.description)

    def test_unpacked_literal_charfield_stays_critical(self) -> None:
        rules = self._rules(self._add("models.CharField(max_length=32)"))
        hits = rules["add_field_not_null_no_default"]
        self.assertEqual(len(hits), 1)
        finding = hits[0]
        self.assertEqual((finding.severity, finding.confidence), ("critical", "high"))

    def test_unpacked_null_true_is_not_reported(self) -> None:
        rules = self._rules(self._add("models.CharField(null=True, **extra)"))
        self.assertNotIn("add_field_not_null_no_default", rules)

    def test_unpacked_explicit_default_is_not_reported(self) -> None:
        rules = self._rules(self._add('models.CharField(default="ready", **extra)'))
        self.assertNotIn("add_field_not_null_no_default", rules)

    def test_unpacked_options_outrank_an_earlier_runpython(self) -> None:
        add = self._add("models.CharField(**app_settings.HARDWARE_ID_OPTIONS)")
        rules = self._rules(
            "        migrations.RunPython(wipe, migrations.RunPython.noop),\n" + add
        )
        hits = rules["add_field_not_null_no_default"]
        self.assertEqual(len(hits), 1)
        finding = hits[0]
        self.assertEqual((finding.severity, finding.confidence), ("warning", "low"))
        self.assertIn("**", finding.description)
        self.assertIn("null=True", finding.description)
        self.assertNotIn("IntegrityError", finding.description)

    def test_name_brought_back_later_is_not_still_referenced(self) -> None:
        schema = {"orders": {"order": {"id", "groups", "status"}}}
        readd = (
            "        migrations.RemoveField(model_name='order', name='groups'),\n"
            "        migrations.AddField(model_name='order', name='groups', field=models.ManyToManyField(to='auth.group')),\n"
        )
        self.assertNotIn("remove_field_still_referenced", self._rules(readd, schema=schema))
        rename = (
            "        migrations.RemoveField(model_name='order', name='status'),\n"
            "        migrations.RenameField(model_name='order', old_name='status_v2', new_name='status'),\n"
        )
        self.assertNotIn("remove_field_still_referenced", self._rules(rename, schema=schema))
        recreate = (
            "        migrations.DeleteModel(name='Order'),\n"
            "        migrations.CreateModel(name='Order', fields=[]),\n"
        )
        self.assertNotIn("delete_model_still_referenced", self._rules(recreate, schema=schema))
        gone = "        migrations.RemoveField(model_name='order', name='status'),\n"
        self.assertIn("remove_field_still_referenced", self._rules(gone, schema=schema))

    def test_squash_replacing_migrations_is_not_a_second_leaf(self) -> None:
        def mig(deps: str, extra: str = "") -> str:
            return (
                "from django.db import migrations\n"
                "class Migration(migrations.Migration):\n"
                f"    dependencies = [{deps}]\n{extra}"
                "    operations = []\n"
            )

        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "orders"
            _write(app, "0001_initial", mig(""))
            _write(app, "0002_b", mig("('orders', '0001_initial')"))
            _write(
                app,
                "0001_squashed_0002_b",
                mig("", "    replaces = [('orders', '0001_initial'), ('orders', '0002_b')]\n"),
            )
            _write(app, "0003_c", mig("('orders', '0002_b')"))
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())
        self.assertNotIn("conflicting_migration_leaves", _by_rule(findings))


class DependencyOrderedIndexTest(unittest.TestCase):
    """The migration index follows Django's order, not the filename order.

    Index 0 is the one migration the analyzer assumes runs against an empty
    database. A file that sorts first by name but depends on later ones must
    not take that slot, or every finding behind it is swallowed.
    """

    def _migration(self, deps: str, operations: str) -> str:
        return (
            "from django.db import migrations, models\n\n"
            "class Migration(migrations.Migration):\n"
            f"    dependencies = {deps}\n"
            "    operations = [\n"
            f"{operations}"
            "    ]\n"
        )

    def test_dependency_only_name_is_not_treated_as_the_first_migration(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "shop"
            _write(
                app,
                "0001_initial",
                self._migration(
                    "[]",
                    "        migrations.CreateModel(name='Customer', fields=[]),\n",
                ),
            )
            _write(
                app,
                "0002_customer_code",
                self._migration(
                    "[('shop', '0001_initial')]",
                    "        migrations.AddField(model_name='customer', name='code',\n"
                    "            field=models.CharField(max_length=10, null=True)),\n",
                ),
            )
            _write(
                app,
                "add_rank",
                self._migration(
                    "[('shop', '0002_customer_code')]",
                    "        migrations.AddField(model_name='customer', name='rank',\n"
                    "            field=models.IntegerField()),\n",
                ),
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())

        rules = _by_rule(findings)
        self.assertIn("add_field_not_null_no_default", rules)
        self.assertEqual(
            [f.migration for f in rules["add_field_not_null_no_default"]], ["add_rank"]
        )

    def test_helper_module_does_not_take_a_migration_index(self) -> None:
        # A constants module matches the filename filter and sorts before
        # `0001_initial` (it has no numeric prefix), but it is not a migration:
        # it must not push the app's first migration to index 1, where the
        # table is assumed to hold rows.
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "shop"
            _write(app, "branding", "ACCENT = 'blue'\n")
            _write(
                app,
                "0001_initial",
                self._migration(
                    "[]",
                    "        migrations.AddField(model_name='customer', name='rank',\n"
                    "            field=models.IntegerField()),\n",
                ),
            )
            findings = analyze_migration_risks(tmp, current_schema=_empty_schema())

        self.assertNotIn("add_field_not_null_no_default", _by_rule(findings))


if __name__ == "__main__":
    unittest.main()
