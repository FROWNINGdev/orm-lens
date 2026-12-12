"""Migration drift and inherited relations for django-polymorphic (#403)."""

from pathlib import Path

from orm_lens.drift import detect_drift
from orm_lens.parser import scan_workspace
from tests.test_tree_base_columns import _migration, _write_files


def test_polymorphic_field_belongs_to_first_concrete_model(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "assets/models.py": (
            "from django.db import models\n"
            "from polymorphic.models import PolymorphicModel as PolymorphicBase\n\n"
            "class Asset(PolymorphicBase):\n"
            "    title = models.CharField(max_length=255)\n\n"
            "class Image(Asset):\n"
            "    caption = models.CharField(max_length=255)\n"
        ),
        "assets/migrations/0001_initial.py": _migration(
            '        migrations.CreateModel(name="Asset", fields=[\n'
            '            ("id", models.AutoField(primary_key=True)),\n'
            '            ("title", models.CharField(max_length=255)),\n'
            '            ("polymorphic_ctype", models.ForeignKey(null=True, to="contenttypes.contenttype")),\n'
            "        ]),\n"
            '        migrations.CreateModel(name="Image", fields=[\n'
            '            ("asset_ptr", models.OneToOneField(primary_key=True, parent_link=True, to="assets.asset")),\n'
            '            ("caption", models.CharField(max_length=255)),\n'
            '        ], bases=("assets.asset",)),\n'
        ),
    })
    models = {m.name: m for app in scan_workspace(str(tmp_path)).apps for m in app.models}
    inherited = [f for f in models["Asset"].inherited_fields if f.name == "polymorphic_ctype"]
    assert len(inherited) == 1
    assert inherited[0].related_model == "contenttypes.ContentType"
    assert inherited[0].relation_kind == "ForeignKey"
    assert inherited[0].on_delete == "CASCADE"
    assert "polymorphic_ctype" not in {f.name for f in models["Image"].all_fields()}
    assert detect_drift(tmp_path).drifted == []
