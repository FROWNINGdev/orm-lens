"""Index coverage follows abstract Meta inheritance without changing model JSON."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from orm_lens.parser import parse_models_file, scan_workspace
from orm_lens.query_analyzer import suggest_indexes

FIELDS = "    left = models.IntegerField()\n    right = models.IntegerField()\n"
OPTIONS = {
    "indexes": "[models.Index(fields=['left', 'right'])]",
    "constraints": "[models.UniqueConstraint(fields=['left', 'right'], name='%(class)s_unique')]",
    "unique_together": "[('left', 'right')]",
}


def _write(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def _project(root: Path, bases: str, child: str, *, split: bool = False) -> None:
    prefix = "from django.db import models\n"
    if split:
        _write(root / "shared" / "models.py", prefix + bases)
        prefix += "from shared.models import Pair as Base\n"
    else:
        prefix += bases
        child = child.replace("Base", "Pair")
    _write(root / "shop" / "models.py", prefix + child)
    _write(
        root / "shop" / "views.py",
        "from shop.models import Follow\n"
        "def a(x, y): return Follow.objects.filter(left=x, right=y)\n"
        "def b(x, y): return Follow.objects.get(left=x, right=y)\n",
    )


@pytest.mark.parametrize("option", OPTIONS)
@pytest.mark.parametrize("mode", ["absent", "plain", "extends", "empty"])
@pytest.mark.parametrize("split", [False, True])
def test_index_option_inheritance(tmp_path: Path, option: str, mode: str, split: bool) -> None:
    bases = (
        "class Pair(models.Model):\n"
        + FIELDS
        + "    class Meta:\n        abstract = True\n        app_label = 'base_app'\n"
        + f"        {option} = {OPTIONS[option]}\n"
    )
    child = "class Follow(Base):\n    note = models.CharField(max_length=20)\n"
    if mode == "plain":
        child += "    class Meta:\n        pass\n"
    elif mode in {"extends", "empty"}:
        child += "    class Meta(Base.Meta):\n"
        child += f"        {option} = []\n" if mode == "empty" else "        pass\n"
    _project(tmp_path, bases, child, split=split)
    result = suggest_indexes("shop", "Follow", str(tmp_path))
    proposed = [row["fields"] for row in result["proposed_indexes"]]
    assert (["left", "right"] not in proposed) == (mode in {"absent", "extends"})
    assert ["right"] in proposed
    assert result["existing_meta_indexes"] == (
        [["left", "right"]] if option == "indexes" and mode in {"absent", "extends"} else []
    )
    follow = next(
        m for app in scan_workspace(str(tmp_path)).apps for m in app.models if m.name == "Follow"
    )
    assert follow.meta == ({option: "[]"} if mode == "empty" else {})
    assert follow.to_dict()["meta"] == follow.meta
    assert "inheritedIndexOptions" not in follow.to_dict()
    assert set(follow.inherited_index_options) <= set(OPTIONS)
    original_shape = replace(follow, meta_bases=None, inherited_index_options={})
    assert follow == original_shape
    assert repr(follow) == repr(original_shape)
    assert follow.to_dict() == original_shape.to_dict()


@pytest.mark.parametrize(
    "meta,covered,right_index",
    [
        ("", True, False),
        ("    class Meta(Pair.Meta, Other.Meta):\n        pass\n", True, True),
        ("    class Meta(Other.Meta, Pair.Meta):\n        pass\n", True, True),
        ("    class Meta:\n        proxy = False\n", False, False),
    ],
)
def test_multiple_abstract_bases_are_not_unioned_by_default(
    tmp_path: Path, meta: str, covered: bool, right_index: bool
) -> None:
    source = (
        "from django.db import models\nclass Pair(models.Model):\n"
        + FIELDS
        + "    class Meta:\n        abstract = True\n"
        + f"        constraints = {OPTIONS['constraints']}\n"
        + "class Other(models.Model):\n    class Meta:\n        abstract = True\n"
        + "        indexes = [models.Index(fields=['right'])]\n"
        + "class Follow(Pair, Other):\n    pass\n"
        + meta
    )
    _write(tmp_path / "shop" / "models.py", source)
    _write(
        tmp_path / "shop" / "views.py",
        "def a(x,y): return Follow.objects.filter(left=x,right=y)\ndef b(x,y): return Follow.objects.get(left=x,right=y)\n",
    )
    result = suggest_indexes("shop", "Follow", str(tmp_path))
    proposed = [row["fields"] for row in result["proposed_indexes"]]
    assert (["left", "right"] not in proposed) == covered
    assert (["right"] not in proposed) == right_index


def test_explicit_meta_diamond_uses_declarations_in_mro_order(tmp_path: Path) -> None:
    source = (
        "from django.db import models\nclass Root(models.Model):\n"
        + FIELDS
        + "    class Meta:\n        abstract = True\n"
        + f"        constraints = {OPTIONS['constraints']}\n"
        + "class Pair(Root):\n    class Meta(Root.Meta):\n        abstract = True\n"
        + "class Other(Root):\n    class Meta(Root.Meta):\n        abstract = True\n        constraints = []\n"
        + "class Follow(Pair, Other):\n    class Meta(Pair.Meta, Other.Meta):\n        pass\n"
    )
    _write(tmp_path / "shop" / "models.py", source)
    _write(
        tmp_path / "shop" / "views.py",
        "def a(x,y): return Follow.objects.filter(left=x,right=y)\ndef b(x,y): return Follow.objects.get(left=x,right=y)\n",
    )
    assert ["left", "right"] in [
        p["fields"] for p in suggest_indexes("shop", "Follow", str(tmp_path))["proposed_indexes"]
    ]


@pytest.mark.parametrize(
    "header",
    ["class Follow(Pair):", "class Follow(Pair):\n    class Meta(Pair.Meta):\n        pass"],
)
def test_transitive_meta_and_single_file_parser(header: str) -> None:
    source = (
        "from django.db import models\nclass Root(models.Model):\n"
        + FIELDS
        + "    class Meta:\n        abstract = True\n"
        + f"        constraints = {OPTIONS['constraints']}\n"
        + "class Pair(Root):\n    class Meta(Root.Meta):\n        abstract = True\n"
        + header
        + "\n    note = models.TextField()\n"
    )
    follow = next(m for m in parse_models_file("shop/models.py", source) if m.name == "Follow")
    assert follow.meta == {}
    assert follow.inherited_index_options == {"constraints": OPTIONS["constraints"]}


def test_concrete_parent_does_not_donate_own_meta() -> None:
    source = (
        "from django.db import models\nclass Pair(models.Model):\n"
        + FIELDS
        + "    class Meta:\n        indexes = [models.Index(fields=['left', 'right'])]\n"
        + "class Follow(Pair):\n    pass\n"
    )
    follow = next(m for m in parse_models_file("shop/models.py", source) if m.name == "Follow")
    assert follow.meta == {}
    assert follow.inherited_index_options == {}


@pytest.mark.parametrize(
    "meta",
    [
        "    class Meta(Unknown.Meta):\n        pass\n",
        "    class Meta(Pair.Meta, Pair.Meta):\n        pass\n",
        "    class Meta(factory()):\n        pass\n",
        "    class Meta(\n        Unknown.Meta\n    ):\n        pass\n",
    ],
)
def test_unknown_or_inconsistent_meta_does_not_invent_coverage(tmp_path: Path, meta: str) -> None:
    _project(
        tmp_path,
        "class Pair(models.Model):\n"
        + FIELDS
        + "    class Meta:\n        abstract = True\n"
        + f"        constraints = {OPTIONS['constraints']}\n",
        "class Follow(Base):\n    pass\n" + meta,
    )
    assert ["left", "right"] in [
        p["fields"] for p in suggest_indexes("shop", "Follow", str(tmp_path))["proposed_indexes"]
    ]


def test_default_meta_does_not_fall_through_to_second_base(tmp_path: Path) -> None:
    _project(
        tmp_path,
        "class Empty(models.Model):\n    class Meta:\n        abstract = True\n"
        + "class Pair(models.Model):\n"
        + FIELDS
        + "    class Meta:\n        abstract = True\n"
        + f"        constraints = {OPTIONS['constraints']}\n",
        "class Follow(Empty, Base):\n    pass\n",
    )
    assert ["left", "right"] in [
        p["fields"] for p in suggest_indexes("shop", "Follow", str(tmp_path))["proposed_indexes"]
    ]


@pytest.mark.parametrize("split", [False, True])
def test_known_plain_mixin_does_not_hide_abstract_meta(tmp_path: Path, split: bool) -> None:
    marker = "class RootMarker:\n    pass\nclass Marker(RootMarker):\n    pass\n"
    bases = (
        "class Pair(models.Model):\n"
        + FIELDS
        + "    class Meta:\n        abstract = True\n"
        + f"        constraints = {OPTIONS['constraints']}\n"
    )
    if split:
        _write(tmp_path / "helpers.py", marker)
        _write(tmp_path / "shared" / "models.py", "from django.db import models\n" + bases)
        prefix = "from helpers import Marker as MarkerAlias\nfrom shared.models import Pair\n"
    else:
        prefix = "from django.db import models\n" + marker + bases
        prefix += "class MarkerAlias(Marker):\n    pass\n"
    _write(tmp_path / "shop" / "models.py", prefix + "class Follow(MarkerAlias, Pair):\n    pass\n")
    _write(
        tmp_path / "shop" / "views.py",
        "def a(x,y): return Follow.objects.filter(left=x,right=y)\ndef b(x,y): return Follow.objects.get(left=x,right=y)\n",
    )
    assert ["left", "right"] not in [
        p["fields"] for p in suggest_indexes("shop", "Follow", str(tmp_path))["proposed_indexes"]
    ]


@pytest.mark.parametrize("mixin", [False, True])
@pytest.mark.parametrize("binding", ["Meta = factory()", "Meta: type = UnknownMeta"])
def test_explicit_meta_binding_is_unknown_not_absent(
    tmp_path: Path, mixin: bool, binding: str
) -> None:
    bases = (
        "class Pair(models.Model):\n"
        + FIELDS
        + "    class Meta:\n        abstract = True\n"
        + f"        constraints = {OPTIONS['constraints']}\n"
    )
    if mixin:
        bases += f"class Marker:\n    {binding}\n"
        child = "class Follow(Marker, Base):\n    pass\n"
    else:
        child = f"class Follow(Base):\n    {binding}\n"
    _project(tmp_path, bases, child)
    assert ["left", "right"] in [
        p["fields"] for p in suggest_indexes("shop", "Follow", str(tmp_path))["proposed_indexes"]
    ]


def test_actual_cli_does_not_repeat_abstract_constraint(tmp_path: Path) -> None:
    _project(
        tmp_path,
        "class Pair(models.Model):\n"
        + FIELDS
        + "    class Meta:\n        abstract = True\n"
        + f"        constraints = {OPTIONS['constraints']}\n",
        "class Follow(Base):\n    pass\n",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "orm_lens",
            "suggest-indexes",
            "Follow",
            "--path",
            str(tmp_path),
            "--format",
            "json",
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert ["left", "right"] not in [
        p["fields"] for p in json.loads(result.stdout)["proposed_indexes"]
    ]
