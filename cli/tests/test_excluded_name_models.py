"""A model can share its name with a framework class.

A class whose bases are all names like ``Response``, ``View`` or ``Form`` is
dropped before its bases are resolved. When such a base is a model defined in
the workspace, the class is a multi-table child (or extends an abstract model)
and must stay.
"""

from __future__ import annotations

from pathlib import Path

from orm_lens.parser import parse_models_file, scan_workspace

RESPONSE = """from django.db import models


class Response(models.Model):
    text = models.TextField()
"""


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _names(root: Path, files: dict[str, str]) -> list[str]:
    _write(root, files)
    return sorted(m.name for app in scan_workspace(str(root)).apps for m in app.models)


CHAIN = RESPONSE + """

class LongResponse(Response):
    extra = models.TextField()


class LongerResponse(LongResponse):
    more = models.TextField()
"""


def test_child_of_a_model_with_an_excluded_name_is_kept(tmp_path: Path) -> None:
    assert _names(tmp_path, {"shop/models.py": CHAIN}) == [
        "LongResponse",
        "LongerResponse",
        "Response",
    ]


def test_single_file_parse_keeps_it_too() -> None:
    models = parse_models_file("shop/models.py", CHAIN)
    assert [m.name for m in models] == ["Response", "LongResponse", "LongerResponse"]
    assert [f.name for f in models[1].fields] == ["extra"]


def test_abstract_base_with_an_excluded_name_gives_its_fields(tmp_path: Path) -> None:
    _write(tmp_path, {
        "shop/models.py": "from django.db import models\n"
        "\n"
        "\n"
        "class ContextMixin(models.Model):\n"
        "    context = models.TextField()\n"
        "\n"
        "    class Meta:\n"
        "        abstract = True\n"
        "\n"
        "\n"
        "class Order(ContextMixin):\n"
        "    total = models.IntegerField()\n",
    })
    (order,) = [m for app in scan_workspace(str(tmp_path)).apps for m in app.models]
    assert order.name == "Order"
    assert [f.name for f in order.all_fields()] == ["context", "total"]


def test_imported_and_aliased_bases_are_followed(tmp_path: Path) -> None:
    assert _names(tmp_path, {
        "shop/__init__.py": "",
        "shop/models.py": RESPONSE,
        "blog/__init__.py": "",
        "blog/models.py": "from django.db import models\n"
        "from shop.models import Response\n"
        "\n"
        "\n"
        "class Reply(Response):\n"
        "    note = models.TextField()\n",
    }) == ["Reply", "Response"]


def test_chain_of_excluded_names_is_kept(tmp_path: Path) -> None:
    # ``Handler`` is only known to be a model once ``Response`` is, and it is
    # defined in a file that is read first.
    assert _names(tmp_path, {
        "a/__init__.py": "",
        "a/models.py": "from django.db import models\n"
        "from b.models import Handler\n"
        "\n"
        "\n"
        "class Last(Handler):\n"
        "    z = models.TextField()\n",
        "b/__init__.py": "",
        "b/models.py": RESPONSE + "\n\nclass Handler(Response):\n    y = models.TextField()\n",
    }) == ["Handler", "Last", "Response"]


def test_framework_class_stays_out_next_to_a_same_named_model(tmp_path: Path) -> None:
    assert _names(tmp_path, {
        "shop/models.py": RESPONSE,
        "api/models.py": "from django.db import models\n"
        "from rest_framework.response import Response\n"
        "\n"
        "\n"
        "class ApiResponse(Response):\n"
        "    pass\n"
        "\n"
        "\n"
        "class Log(models.Model):\n"
        "    text = models.TextField()\n",
    }) == ["Log", "Response"]


def test_plain_class_with_an_excluded_name_is_not_a_model(tmp_path: Path) -> None:
    names = _names(tmp_path, {
        "shop/models.py": "from django.db import models\n"
        "\n"
        "\n"
        "class Config:\n"
        "    pass\n"
        "\n"
        "\n"
        "class ShopConfig(Config):\n"
        "    pass\n"
        "\n"
        "\n"
        "class Manager(models.Manager):\n"
        "    pass\n"
        "\n"
        "\n"
        "class ShopManager(Manager):\n"
        "    pass\n"
        "\n"
        "\n"
        "class Shop(models.Model):\n"
        "    objects = ShopManager()\n",
        # A model called ``Config`` elsewhere must not change that.
        "core/models.py": "from django.db import models\n"
        "\n"
        "\n"
        "class Config(models.Model):\n"
        "    key = models.TextField()\n",
    })
    assert "Shop" in names
    assert not {"ShopConfig", "ShopManager"} & set(names)


def test_view_mixins_from_django_stay_out(tmp_path: Path) -> None:
    assert _names(tmp_path, {
        "shop/models.py": "from django.db import models\n"
        "from django.views.generic.base import ContextMixin, TemplateResponseMixin\n"
        "\n"
        "\n"
        "class Page(TemplateResponseMixin, ContextMixin):\n"
        "    pass\n"
        "\n"
        "\n"
        "class Shop(models.Model):\n"
        "    name = models.TextField()\n",
    }) == ["Shop"]


def test_import_cycle_ends(tmp_path: Path) -> None:
    assert _names(tmp_path, {
        "a/__init__.py": "",
        "a/models.py": "from b.models import View\n\n\nclass Form(View):\n    pass\n",
        "b/__init__.py": "",
        "b/models.py": "from a.models import Form\n\n\nclass View(Form):\n    pass\n",
    }) == []

def test_excluded_name_does_not_beat_real_model_base(tmp_path: Path) -> None:
    # ``Handler`` is an excluded name, but ``models.Model`` is a real model base.
    assert _names(tmp_path, {
        "shop/models.py": "from django.db import models\n"
        "\n"
        "\n"
        "class Handler:\n    pass\n"
        "\n"
        "\n"
        "class DirectJob(models.Model, Handler):\n    name = models.TextField()\n",
    }) == ["DirectJob"]


def test_model_with_plain_helper_base_is_kept(tmp_path: Path) -> None:
    # Real abstract model + plain helper; excluded name must not drop it.
    assert _names(tmp_path, {
        "shop/models.py": "from django.db import models\n"
        "\n"
        "\n"
        "class Handler:\n    pass\n"
        "\n"
        "\n"
        "class BaseModel(models.Model):\n    class Meta:\n        abstract = True\n"
        "\n"
        "\n"
        "class SharedJob(BaseModel, Handler):\n    name = models.TextField()\n",
    }) == ["SharedJob"]


def test_mixin_first_does_not_hide_real_model_base(tmp_path: Path) -> None:
    # An excluded helper after a Mixin guess must not hide models.Model.
    assert _names(tmp_path, {
        "shop/models.py": "from django.db import models\n"
        "\n"
        "\n"
        "class Handler:\n    pass\n"
        "\n"
        "\n"
        "class MixinFirst(ValidationMixin, models.Model, Handler):\n    name = models.TextField()\n",
    }) == ["MixinFirst"]
