"""Which classes are models, and what they inherit, across files.

``test/model-recognition.test.js`` reads ``PROJECT`` and ``EXPECTED`` from this
file, so the CLI and the extension must give the same answer.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from orm_lens.parser import scan_workspace

PROJECT = '''
# file: core/mixins.py
class UrlMixin:
    pass


class AbstractHelper(UrlMixin):
    pass

# file: core/views.py
from core.mixins import UrlMixin


class ReportView(UrlMixin):
    pass

# file: core/nodes.py
from mptt.models import MPTTModel


class Tree(MPTTModel):
    class Meta:
        abstract = True

    class MPTTMeta:
        level_attr = "depth"

# file: api/mixins.py
from rest_framework import serializers


class OwnerMixin(serializers.Serializer):
    pass

# file: api/models.py
from api.mixins import OwnerMixin


class PlainSerializer(OwnerMixin):
    pass

# file: users/models.py
from django.contrib.auth.models import PermissionsMixin
from django.db import models


class OwnerMixin(models.Model):
    owner = models.CharField(max_length=10)

    class Meta:
        abstract = True


class User(PermissionsMixin):
    @property
    def is_superuser(self):
        return False

# file: blog/abstract_models.py
from django.db import models


class AbstractLine(models.Model):
    blog_text = models.TextField()

    class Meta:
        abstract = True

# file: shop/abstract_models.py
from django.db import models


class AbstractLine(models.Model):
    price = models.IntegerField()

    class Meta:
        abstract = True

# file: shop/proxies.py
from django.apps import apps

Line = apps.get_model("shop", "Line")


class CheapLine(Line):
    class Meta:
        proxy = True

# file: shop/models.py
from core.mixins import AbstractHelper, UrlMixin
from core.nodes import Tree
from django_softdelete.models import SoftDeleteModel
from shop.abstract_models import *
from shop.proxies import *
from somewhere.installed import AuditMixin
from taggit.models import TaggedItemBase
from treebeard.mp_tree import MP_Node


class Line(AbstractLine):
    pass


class Helper(UrlMixin):
    pass


class OtherHelper(AbstractHelper):
    pass


class Audited(AuditMixin):
    pass


class Trash(SoftDeleteModel):
    pass


class Tagged(TaggedItemBase):
    pass


class Page(MP_Node):
    pass


class Category(Tree):
    pass
'''

EXPECTED = '''
{
  "users/models.py User": ["groups", "user_permissions"],
  "shop/proxies.py CheapLine": [],
  "shop/models.py Line": ["price"],
  "shop/models.py Audited": [],
  "shop/models.py Trash": ["deleted_at", "restored_at", "transaction_id"],
  "shop/models.py Tagged": [],
  "shop/models.py Page": ["path", "depth", "numchild"],
  "shop/models.py Category": ["lft", "rght", "tree_id", "depth"]
}
'''


def test_models_and_inherited_fields(tmp_path: Path) -> None:
    parts = re.split(r"^# file: (\S+)\n", PROJECT, flags=re.M)[1:]
    for i in range(0, len(parts), 2):
        path = tmp_path / parts[i]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(parts[i + 1], encoding="utf-8")
    found = {
        f"{Path(m.file_path).relative_to(tmp_path.resolve()).as_posix()} {m.name}": [
            f.name for f in m.inherited_fields
        ]
        for app in scan_workspace(str(tmp_path)).apps
        for m in app.models
    }
    assert found == json.loads(EXPECTED)
