"""Relations a model inherits count in ``nplusone``.

GeoNode's ``Dataset(ResourceBase)`` gets ``owner`` from a concrete parent, so a
loop over ``Dataset.objects.all()`` that reads ``layer.owner.username`` was not
reported. Fields from abstract bases were missing from the schema too.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from orm_lens.parser import scan_workspace
from orm_lens.query_analyzer import (
    NPlusOneFinding,
    _build_schema_from_index,
    _RelationSchema,
    scan_for_nplusone,
)

MODELS = """from django.db import models


class Owner(models.Model):
    name = models.CharField(max_length=10)


class Owned(models.Model):
    owner = models.ForeignKey(Owner, on_delete=models.CASCADE)
    reviewer = models.ForeignKey(Owner, null=True, on_delete=models.SET_NULL, related_name="+")
    payload = models.JSONField(default=dict)

    class Meta:
        abstract = True


class FromAbstract(Owned):
    title = models.CharField(max_length=10)


class Base(models.Model):
    owner = models.ForeignKey(Owner, on_delete=models.CASCADE)
    created = models.DateTimeField()


class Child(Base):
    title = models.CharField(max_length=10)


class GrandChild(Child):
    extra = models.CharField(max_length=10)


class ChildProxy(Child):
    class Meta:
        proxy = True


class AbstractChild(Base):
    class Meta:
        abstract = True


class ThroughAbstract(AbstractChild):
    pass


class LinkedChild(Base):
    base = models.OneToOneField(Base, on_delete=models.CASCADE, parent_link=True)
"""


def _scan(root: Path, views: str) -> list[NPlusOneFinding]:
    app = root / "shop"
    app.mkdir()
    (app / "models.py").write_text(MODELS, encoding="utf-8")
    (app / "views.py").write_text(views, encoding="utf-8")
    return scan_for_nplusone(str(root), scan_workspace(str(root)))


@pytest.mark.parametrize(
    "model",
    ["FromAbstract", "Child", "GrandChild", "ChildProxy", "ThroughAbstract", "LinkedChild"],
)
def test_inherited_foreign_key_is_reported(tmp_path: Path, model: str) -> None:
    (finding,) = _scan(
        tmp_path,
        "def show():\n"
        f"    for row in {model}.objects.all():\n"
        "        print(row.owner.name)\n",
    )
    assert finding.accessed == ["owner"]
    assert finding.confidence == "high"
    assert finding.suggested_fix == '.select_related("owner")'


@pytest.mark.parametrize("model", ["FromAbstract", "Child", "ChildProxy"])
def test_preloaded_inherited_foreign_key_is_not_reported(tmp_path: Path, model: str) -> None:
    assert not _scan(
        tmp_path,
        "def show():\n"
        f'    for row in {model}.objects.select_related("owner"):\n'
        "        print(row.owner.name)\n",
    )


def test_inherited_plain_fields_are_not_relations(tmp_path: Path) -> None:
    assert not _scan(
        tmp_path,
        "def show(key):\n"
        "    for row in Child.objects.all():\n"
        "        print(row.created.isoformat())\n"
        "    for row in FromAbstract.objects.all():\n"
        "        print(row.payload.get(key, []))\n",
    )


def test_bare_select_related_skips_an_inherited_nullable_foreign_key(tmp_path: Path) -> None:
    (finding,) = _scan(
        tmp_path,
        "def show():\n"
        "    for row in FromAbstract.objects.select_related():\n"
        "        print(row.owner.name, row.reviewer.name)\n",
    )
    assert finding.accessed == ["reviewer"]


def test_json_field_on_a_model_variable_is_not_a_manager(tmp_path: Path) -> None:
    # Nautobot customfields.py: ``obj._custom_field_data.get(field.key, [])``
    # got prefetch_related("_custom_field_data") with high confidence.
    assert not _scan(
        tmp_path,
        "def show(model, key):\n"
        "    queryset = model.objects.filter(pk=1)\n"
        "    for row in queryset.iterator():\n"
        "        print(row.payload.get(key, []))\n",
    )


def test_manager_call_on_a_model_variable_is_still_reported(tmp_path: Path) -> None:
    (finding,) = _scan(
        tmp_path,
        "def show(model):\n"
        "    for row in model.objects.all():\n"
        "        print(row.tags.all())\n",
    )
    assert finding.accessed == ["tags"]
    assert finding.suggested_fix == '.prefetch_related("tags")'


def test_inherited_self_relation_targets_the_right_model(tmp_path: Path) -> None:
    # Django copies an abstract "self" onto the child, but a concrete parent
    # keeps its own, so the child must not be recorded as the target.
    (tmp_path / "models.py").write_text(
        "from django.db import models\n"
        "\n"
        "\n"
        "class Node(models.Model):\n"
        '    parent = models.ForeignKey("self", null=True, on_delete=models.CASCADE)\n'
        "\n"
        "    class Meta:\n"
        "        abstract = True\n"
        "\n"
        "\n"
        "class Page(Node):\n"
        "    pass\n"
        "\n"
        "\n"
        "class Article(Page):\n"
        "    pass\n",
        encoding="utf-8",
    )
    schema = _build_schema_from_index(scan_workspace(str(tmp_path)))
    assert isinstance(schema, _RelationSchema)
    assert schema["Page"]["parent"] == schema["Article"]["parent"] == "fk"
    assert schema.targets[("Page", "parent")] == "Page"
    assert ("Article", "parent") not in schema.targets


def test_own_field_wins_over_a_same_named_models_inherited_one(tmp_path: Path) -> None:
    # The schema is keyed by class name, so another app's ``Child`` shares the
    # entry. Its own ``owner`` must not be replaced by an inherited field.
    other = tmp_path / "blog"
    other.mkdir()
    (other / "models.py").write_text(
        "from django.db import models\n"
        "\n"
        "\n"
        "class Child(models.Model):\n"
        "    owner = models.CharField(max_length=10)\n",
        encoding="utf-8",
    )
    assert not _scan(
        tmp_path,
        "def show():\n"
        "    for row in Child.objects.all():\n"
        "        print(row.owner.strip())\n",
    )
