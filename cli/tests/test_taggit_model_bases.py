"""Regression tests for custom django-taggit tag and through models."""

from pathlib import Path

import pytest

from orm_lens.drift import detect_drift
from orm_lens.parser import parse_models_file

MODELS = '''
from django.db import models
from taggit.models import ItemBase, TagBase as BaseTag


class Keyword(BaseTag):
    about = models.TextField(blank=True)


class TaggedResource(ItemBase):
    content_object = models.ForeignKey("Resource", on_delete=models.CASCADE)
    tag = models.ForeignKey("Keyword", related_name="items", on_delete=models.CASCADE)


class Resource(models.Model):
    title = models.CharField(max_length=255)
'''

INITIAL_MIGRATION = '''
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [
        migrations.CreateModel(name="Keyword", fields=[
            ("id", models.BigAutoField(primary_key=True)),
            ("name", models.CharField(max_length=100, unique=True)),
            ("slug", models.SlugField(max_length=100, unique=True, allow_unicode=True)),
            ("about", models.TextField(blank=True)),
        ]),
        migrations.CreateModel(name="Resource", fields=[
            ("id", models.BigAutoField(primary_key=True)),
            ("title", models.CharField(max_length=255)),
        ]),
        migrations.CreateModel(name="TaggedResource", fields=[
            ("id", models.BigAutoField(primary_key=True)),
            ("content_object", models.ForeignKey(on_delete=models.CASCADE, to="base.resource")),
            ("tag", models.ForeignKey(on_delete=models.CASCADE, related_name="items", to="base.keyword")),
        ]),
    ]
'''

SHADOWED_MODELS = '''
from django.db import models
from taggit.models import TagBase as BaseTag


class WithoutSlug:
    slug = None


class Captioned(models.Model):
    caption = models.CharField(max_length=40)

    class Meta:
        abstract = True


class Keyword(WithoutSlug, BaseTag, Captioned):
    pass


class ReverseKeyword(BaseTag, WithoutSlug, Captioned):
    pass
'''

SHADOWED_MIGRATION = '''
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [
        migrations.CreateModel(name="Keyword", fields=[
            ("id", models.BigAutoField(primary_key=True)),
            ("name", models.CharField(max_length=100, unique=True)),
            ("caption", models.CharField(max_length=40)),
        ]),
        migrations.CreateModel(name="ReverseKeyword", fields=[
            ("id", models.BigAutoField(primary_key=True)),
            ("name", models.CharField(max_length=100, unique=True)),
            ("slug", models.SlugField(max_length=100, unique=True, allow_unicode=True)),
            ("caption", models.CharField(max_length=40)),
        ]),
    ]
'''


def test_custom_taggit_models_include_tagbase_fields() -> None:
    models = {m.name: m for m in parse_models_file("base/models.py", MODELS)}

    assert set(models) == {"Keyword", "TaggedResource", "Resource"}
    keyword = models["Keyword"]
    assert [f.name for f in keyword.all_fields()] == ["name", "slug", "about"]
    assert [(f.type, f.args, f.inherited_from) for f in keyword.inherited_fields] == [
        ("CharField", "max_length=100, unique=True", "TagBase"),
        ("SlugField", "max_length=100, unique=True, allow_unicode=True", "TagBase"),
    ]


@pytest.mark.parametrize(
    ("source", "migration"),
    [(MODELS, INITIAL_MIGRATION), (SHADOWED_MODELS, SHADOWED_MIGRATION)],
    ids=["tag-and-through", "shadowed-slug"],
)
def test_taggit_models_match_initial_migration(
    tmp_path: Path, source: str, migration: str
) -> None:
    app = tmp_path / "base"
    migrations = app / "migrations"
    migrations.mkdir(parents=True)
    (app / "models.py").write_text(source, encoding="utf-8")
    (migrations / "0001_initial.py").write_text(migration, encoding="utf-8")

    assert detect_drift(tmp_path).drifted == []


@pytest.mark.parametrize("base", ["TaggedItemBase", "GenericTaggedItemBase"])
def test_taggit_through_model_bases_are_recognised(base: str) -> None:
    src = f"from taggit.models import {base}\n\nclass Through({base}):\n    pass\n"

    assert [m.name for m in parse_models_file("base/models.py", src)] == ["Through"]


def test_unrelated_tagbase_does_not_create_a_model() -> None:
    src = "from helpers import TagBase\n\nclass Helper(TagBase):\n    pass\n"

    assert parse_models_file("base/models.py", src) == []
