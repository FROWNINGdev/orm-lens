import tempfile
from pathlib import Path

from orm_lens.drift import detect_drift
from orm_lens.parser import parse_models_file


def test_functional_choices_are_not_parsed_as_fields() -> None:
    source = """
from django.db import models


class DataFile(models.Model):
    source_choices = models.TextChoices("source", "FILE PASTE URL")
    priority_choices = models.IntegerChoices("priority", "LOW HIGH")
    raw_choices = models.Choices("A", "B")
    source = models.CharField(max_length=128, choices=source_choices.choices)
    priority = models.IntegerField(choices=priority_choices.choices)
"""
    parsed = parse_models_file(Path("/project/files/models.py"), source)
    assert len(parsed) == 1
    field_names = [f.name for f in parsed[0].fields]
    assert field_names == ["source", "priority"]


def test_functional_choices_do_not_trigger_drift() -> None:
    models_src = """
from django.db import models


class DataFile(models.Model):
    created_from_choices = models.TextChoices("created_from", "FILE PASTE URL")
    created_from = models.CharField(max_length=128, choices=created_from_choices.choices)
"""
    mig_src = """
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    operations = [
        migrations.CreateModel(
            name="DataFile",
            fields=[
                ("id", models.BigAutoField(primary_key=True)),
                ("created_from", models.CharField(max_length=128)),
            ],
        ),
    ]
"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        app = root / "files"
        (app / "migrations").mkdir(parents=True)
        (app / "models.py").write_text(models_src, encoding="utf-8")
        (app / "migrations" / "0001_initial.py").write_text(mig_src, encoding="utf-8")

        report = detect_drift(root)
        assert report.blocking_count == 0
        assert report.drifted == []
