"""Regression tests for #404: fields inherited from Django's AbstractBaseSession."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from orm_lens.drift import detect_drift
from orm_lens.parser import parse_models_file
from orm_lens.query_analyzer import primary_key_field

CUSTOM_SESSION = '''
from django.contrib.sessions.base_session import AbstractBaseSession
from django.db import models


class Session(AbstractBaseSession):
    device_info = models.JSONField(null=True)
'''

INITIAL_MIGRATION = '''
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [
        migrations.CreateModel(
            name="Session",
            fields=[
                ("session_key", models.CharField(max_length=40, primary_key=True, serialize=False)),
                ("session_data", models.TextField()),
                ("expire_date", models.DateTimeField(db_index=True)),
                ("device_info", models.JSONField(null=True)),
            ],
        ),
    ]
'''


class DjangoSessionBasesTest(unittest.TestCase):
    def test_custom_session_inherits_session_fields_and_primary_key(self) -> None:
        (session,) = parse_models_file("accounts/models.py", CUSTOM_SESSION)
        self.assertEqual(session.name, "Session")
        self.assertEqual(
            [(f.name, f.type, f.args, f.inherited_from) for f in session.all_fields()],
            [
                ("session_key", "CharField", "max_length=40, primary_key=True", "AbstractBaseSession"),
                ("session_data", "TextField", "", "AbstractBaseSession"),
                ("expire_date", "DateTimeField", "db_index=True", "AbstractBaseSession"),
                ("device_info", "JSONField", "null=True", None),
            ],
        )
        self.assertEqual(primary_key_field(session), "session_key")

    def test_custom_session_initial_migration_has_no_drift(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "accounts"
            migrations = app / "migrations"
            migrations.mkdir(parents=True)
            (app / "models.py").write_text(CUSTOM_SESSION, encoding="utf-8")
            (migrations / "__init__.py").write_text("", encoding="utf-8")
            (migrations / "0001_initial.py").write_text(INITIAL_MIGRATION, encoding="utf-8")

            report = detect_drift(tmp)
            self.assertEqual(report.migrations_replayed, 1)
            self.assertEqual(report.to_dict()["drifted"], [])
