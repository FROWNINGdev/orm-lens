"""Regression test for issue #408 — ``cast(Any, None)`` removes a field.

Typed Django projects (PostHog) write ``username = cast(Any, None)`` to tell
mypy to accept the removal of an inherited ``AbstractUser.username``.  The
plain ``= None`` form was already handled; the ``cast`` variant was not.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from orm_lens.parser import scan_workspace

USER_MODEL = """\
from typing import Any, cast
from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    username = cast(Any, None)
    email = models.EmailField(unique=True)
    USERNAME_FIELD = "email"
"""

USER_MODEL_STRING_CAST = """\
from django.contrib.auth.models import AbstractUser
from typing import Any


class User(AbstractUser):
    username = cast("Any", None)
    email = models.EmailField(unique=True)
"""

USER_MODEL_TYPING_CAST = """\
from typing import Any
from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    username = typing.cast(Any, None)  # noqa
    email = models.EmailField(unique=True)
"""

USER_MODEL_CAST_NOT_NONE = """\
from typing import Any, cast
from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    username = cast(Any, something)
    email = models.EmailField(unique=True)
"""

USER_MODEL_CAST_NONE_SPACE = """\
from typing import Any, cast
from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    username = cast(Any, None )
    email = models.EmailField(unique=True)
"""

USER_MODEL_CAST_NONE_TRAILING_COMMA = """\
from typing import Any, cast
from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    username = cast(Any, None,)
    email = models.EmailField(unique=True)
"""


def _scan_model(source: str) -> set[str]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        app_dir = root / "accounts"
        app_dir.mkdir()
        (app_dir / "models.py").write_text(source, encoding="utf-8")
        models = {m.name: m for a in scan_workspace(str(root)).apps for m in a.models}
        return {f.name for f in models["User"].all_fields()}


class CastNoneRemovalTest(unittest.TestCase):
    def test_cast_any_none_removes_field(self) -> None:
        fields = _scan_model(USER_MODEL)
        self.assertNotIn("username", fields)

    def test_string_type_arg_in_cast(self) -> None:
        fields = _scan_model(USER_MODEL_STRING_CAST)
        self.assertNotIn("username", fields)

    def test_typing_dot_cast_with_noqa_comment(self) -> None:
        fields = _scan_model(USER_MODEL_TYPING_CAST)
        self.assertNotIn("username", fields)

    def test_cast_not_none_keeps_field(self) -> None:
        """``cast(Any, something)`` is not a removal."""
        fields = _scan_model(USER_MODEL_CAST_NOT_NONE)
        self.assertIn("username", fields)

    def test_cast_any_none_with_space_before_paren(self) -> None:
        """``cast(Any, None )`` (space before `)`) is still a removal."""
        fields = _scan_model(USER_MODEL_CAST_NONE_SPACE)
        self.assertNotIn("username", fields)

    def test_cast_any_none_with_trailing_comma(self) -> None:
        """``cast(Any, None,)`` (trailing comma) is still a removal."""
        fields = _scan_model(USER_MODEL_CAST_NONE_TRAILING_COMMA)
        self.assertNotIn("username", fields)


if __name__ == "__main__":
    unittest.main()