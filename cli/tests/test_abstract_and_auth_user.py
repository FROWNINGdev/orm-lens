"""Regression tests for v0.5.1 parser + MCP fixes.

Bugs closed here:
* #8  abstract=True filter — abstract mixins must NOT appear in results
* #9  transitive inheritance — subclasses of user-defined abstract mixins are models
* #10 settings.AUTH_USER_MODEL resolution in relation lookups (MCP layer)
"""

from __future__ import annotations

import unittest

from orm_lens.mcp_server import (
    _rel_matches_target,
    _workspace_user_model,
)
from orm_lens.parser import _collect_defs, parse_models_file

SAMPLE = '''
from django.db import models
from django.contrib.auth.models import AbstractUser


class TimeStamped(models.Model):
    """Abstract mixin — must NOT appear as a concrete model."""
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True


class Trackable(TimeStamped):
    """Second-level abstract — also must NOT appear."""
    tracked_by = models.CharField(max_length=100, blank=True)

    class Meta:
        abstract = True


class User(AbstractUser, TimeStamped):
    email = models.EmailField(unique=True)


class Profile(TimeStamped):
    """Concrete subclass of a user-defined abstract mixin."""
    user = models.OneToOneField(
        "accounts.User",
        on_delete=models.CASCADE,
    )
    bio = models.TextField(blank=True)


class Order(Trackable):
    """Concrete subclass through a two-level abstract chain."""
    total = models.DecimalField(max_digits=10, decimal_places=2)


class SomethingElseAdmin(admin.ModelAdmin):
    """Not a model at all — must NOT appear."""
    pass
'''


class AbstractAndInheritanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.models = parse_models_file("accounts/models.py", SAMPLE)
        self.names = [m.name for m in self.models]

    def test_abstract_mixin_dropped(self):
        self.assertNotIn("TimeStamped", self.names)
        self.assertNotIn("Trackable", self.names)

    def test_concrete_direct_model_included(self):
        self.assertIn("User", self.names)

    def test_concrete_via_abstract_mixin_included(self):
        # BUG #9 — Profile inherits from TimeStamped (which extends models.Model);
        # transitive resolution must still recognize Profile as a model.
        self.assertIn("Profile", self.names)

    def test_concrete_via_two_level_abstract_chain(self):
        # Trackable -> TimeStamped -> models.Model.
        self.assertIn("Order", self.names)

    def test_admin_not_included(self):
        self.assertNotIn("SomethingElseAdmin", self.names)

    def test_profile_field_shape_preserved(self):
        profile = next(m for m in self.models if m.name == "Profile")
        rel_fields = [f for f in profile.fields if f.is_relation]
        self.assertEqual(len(rel_fields), 1)
        self.assertEqual(rel_fields[0].name, "user")
        self.assertEqual(rel_fields[0].relation_kind, "OneToOneField")


class _StubModel:
    def __init__(self, name, base_classes):
        self.name = name
        self.base_classes = base_classes


class _StubApp:
    def __init__(self, name, models):
        self.name = name
        self.models = models


class _StubIndex:
    def __init__(self, apps):
        self.apps = apps


class AuthUserResolutionTest(unittest.TestCase):
    def test_finds_abstract_user_subclass(self):
        user = _StubModel("User", ["AbstractUser"])
        idx = _StubIndex([_StubApp("accounts", [user])])
        app, m = _workspace_user_model(idx)
        self.assertEqual(app, "accounts")
        self.assertIs(m, user)

    def test_falls_back_to_named_user(self):
        user = _StubModel("User", ["models.Model"])
        idx = _StubIndex([_StubApp("core", [user])])
        app, m = _workspace_user_model(idx)
        self.assertEqual(app, "core")
        self.assertIs(m, user)

    def test_no_user_returns_none(self):
        other = _StubModel("Post", ["models.Model"])
        idx = _StubIndex([_StubApp("blog", [other])])
        app, m = _workspace_user_model(idx)
        self.assertIsNone(app)
        self.assertIsNone(m)

    def test_rel_match_plain_reference(self):
        user = _StubModel("User", ["AbstractUser"])
        self.assertTrue(_rel_matches_target("accounts.User", "User", user))
        self.assertTrue(_rel_matches_target("User", "User", user))
        self.assertTrue(
            _rel_matches_target("accounts.User", "User", user, "accounts")
        )
        self.assertTrue(_rel_matches_target("User", "User", user, "accounts"))

    def test_rel_qualified_reference_requires_the_same_app(self):
        user = _StubModel("User", ["AbstractUser"])
        self.assertFalse(
            _rel_matches_target(
                "billing.User", "User", user, "accounts", {"accounts", "billing"}
            )
        )

    def test_rel_app_config_label_matches_when_no_app_has_it(self):
        """``wagtailimages`` is an ``AppConfig`` label for ``images/``, not a
        workspace app name. Filtering by that prefix dropped every row, so a
        label no app answers to matches on the model name alone."""
        self.assertTrue(
            _rel_matches_target(
                "wagtailimages.Image", "Image", None, "images", {"images"}
            )
        )
        self.assertTrue(
            _rel_matches_target(
                "billing.User", "User", None, "accounts", {"accounts"}
            )
        )

    def test_rel_match_settings_auth_user_model(self):
        user = _StubModel("User", ["AbstractUser"])
        self.assertTrue(
            _rel_matches_target("settings.AUTH_USER_MODEL", "User", user)
        )

    def test_rel_no_match_when_no_user_model(self):
        self.assertFalse(
            _rel_matches_target("settings.AUTH_USER_MODEL", "User", None)
        )

    def test_rel_no_match_wrong_target(self):
        user = _StubModel("User", ["AbstractUser"])
        self.assertFalse(_rel_matches_target("blog.Post", "User", user))
class RemovedFieldCastNoneTest(unittest.TestCase):
    def test_cast_any_none_removes_inherited_field(self):
        src = """
from typing import Any, cast
from django.contrib.auth.models import AbstractUser
from django.db import models

class User(AbstractUser):
    username = cast(Any, None)
    email = models.EmailField(unique=True)
    USERNAME_FIELD = "email"
"""
        models = parse_models_file("accounts/models.py", src)
        user = next(m for m in models if m.name == "User")
        field_names = [f.name for f in user.fields]
        self.assertNotIn("username", field_names)
        self.assertIn("email", field_names)

    def test_string_type_and_typing_prefix_cast_none(self):
        src = """
import typing
from django.contrib.auth.models import AbstractUser
from django.db import models

class User(AbstractUser):
    username = typing.cast(typing.Any, None)
    first_name = typing.cast("Any", None)
    last_name = typing.cast(dict[str, typing.Any], None)
    email = models.EmailField(unique=True)
"""
        models = parse_models_file("accounts/models.py", src)
        user = next(m for m in models if m.name == "User")
        field_names = [f.name for f in user.fields]
        self.assertNotIn("username", field_names)
        self.assertNotIn("first_name", field_names)
        self.assertNotIn("last_name", field_names)
        self.assertIn("email", field_names)

    def test_aliased_cast_declares_a_field_not_a_removal(self):
        # A field class imported as ``cast`` (e.g. ``CharField as cast``) makes
        # ``name = cast(...)`` an aliased field declaration, not a removal, so
        # the alias branch must win over the ``cast(..., None)`` removal check.
        src = """
from django.db.models import CharField as cast
from django.contrib.auth.models import AbstractUser

class User(AbstractUser):
    username = cast("Display name", None)
    email = models.EmailField(unique=True)
"""
        models = parse_models_file("accounts/models.py", src)
        user = next(m for m in models if m.name == "User")
        field_names = [f.name for f in user.fields]
        self.assertIn("username", field_names)
        self.assertNotIn("username", user.removed_fields)
        self.assertIn("email", field_names)

    def test_a_trailing_comment_mentioning_cast_is_not_a_field_alias(self):
        # The ``cast`` inside the comment is not a call, so ``username = None``
        # must still remove the inherited field even with ``CharField as cast``
        # imported. The callee guard must not read the comment.
        src = """
from django.db.models import CharField as cast
from django.contrib.auth.models import AbstractUser

class User(AbstractUser):
    username = None  # was: username = cast(Any, None)
"""
        models = parse_models_file("accounts/models.py", src)
        user = next(m for m in models if m.name == "User")
        self.assertIn("username", user.removed_fields)
        self.assertNotIn("username", [f.name for f in user.fields])

    def test_a_field_alias_imported_after_the_class_is_not_bound(self):
        # At the assignment ``cast`` is typing.cast, so ``username =
        # cast(Any, None)`` is a removal; the later ``CharField as cast`` import
        # is not in scope yet and must not declare the field.
        src = """
from typing import Any, cast
from django.contrib.auth.models import AbstractUser

class User(AbstractUser):
    username = cast(Any, None)

from django.db.models import CharField as cast
"""
        models = parse_models_file("accounts/models.py", src)
        user = next(m for m in models if m.name == "User")
        self.assertIn("username", user.removed_fields)
        self.assertNotIn("username", [f.name for f in user.fields])

    def test_a_quoted_hash_in_an_annotation_does_not_hide_the_callee(self):
        # The ``#`` inside the annotation string is not a comment, so ``cast``
        # is still the aliased CharField callee and ``username`` is declared.
        src = """
from django.db.models import CharField as cast
from typing import Annotated
from django.contrib.auth.models import AbstractUser

class User(AbstractUser):
    username: Annotated[str, "# username"] = cast("Display name", None)
"""
        models = parse_models_file("accounts/models.py", src)
        user = next(m for m in models if m.name == "User")
        self.assertIn("username", [f.name for f in user.fields])
        self.assertNotIn("username", user.removed_fields)

    def test_nested_abstract_alias_uses_file_coordinates(self):
        # `CharField as cast` is imported before the class (file line 2), but
        # inside the dedented nested block the assignment is at block index 1.
        # The alias position must be rebased to block coordinates, so the
        # import still precedes the assignment and `username` is declared.
        src = """

from django.db.models import CharField as cast
from django.contrib.auth.models import AbstractUser

class Outer(AbstractUser):
    class Meta:
        abstract = True

    class Inner(AbstractUser):
        username = cast("Display name", None)

        class Meta:
            abstract = True
"""
        defs = {d.name: d for d in _collect_defs("accounts/models.py", src)}
        inner = defs["Outer.Inner"]
        self.assertIn("username", [f.name for f in inner.fields])
        self.assertNotIn("username", inner.removed_fields)

    def test_a_triple_quoted_annotation_with_embedded_quote_is_declared(self):
        # `CharField as cast` imported before the class; a triple-quoted
        # annotation containing an embedded `"` must not confuse the callee
        # regex into treating `username` as removed.
        src = """
from django.db.models import CharField as cast
from typing import Annotated
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username: Annotated[str, \"\"\"a " b\"\"\"] = cast("Display name", None)
"""
        u = parse_models_file("accounts/models.py", src)
        self.assertIn("username", [f.name for f in u[0].fields])
        self.assertNotIn("username", u[0].removed_fields)

    def test_a_single_quoted_triple_annotation_is_declared(self):
        src = """
from django.db.models import CharField as cast
from typing import Annotated
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username: Annotated[str, '''a ' b'''] = cast("Display name", None)
"""
        u = parse_models_file("accounts/models.py", src)
        self.assertIn("username", [f.name for f in u[0].fields])
        self.assertNotIn("username", u[0].removed_fields)

    def test_a_triple_quoted_annotation_with_a_hash_is_declared(self):
        # A `#` inside a triple-quoted annotation string must not be read as a
        # comment, so the callee is still found and `username` is declared.
        src = """
from django.db.models import CharField as cast
from typing import Annotated
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username: Annotated[str, \"\"\"a # b\"\"\"] = cast("Display name", None)
"""
        u = parse_models_file("accounts/models.py", src)
        self.assertIn("username", [f.name for f in u[0].fields])
        self.assertNotIn("username", u[0].removed_fields)

    def test_a_comment_cast_after_a_triple_quoted_annotation_is_not_the_rhs(self):
        # The triple-quoted string must close at its own delimiter; the
        # ``cast`` inside the trailing comment is not the assignment RHS, so
        # ``username`` stays a removal (its RHS is a plain ``None``).
        src = """
from django.db.models import CharField as cast
from typing import Annotated
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username: Annotated[str, \"\"\"note\"\"\"] = None  # \"\"\" = cast(Any, None)
"""
        u = parse_models_file("accounts/models.py", src)
        self.assertIn("username", u[0].removed_fields)
        self.assertNotIn("username", [f.name for f in u[0].fields])

    def test_adjacent_triple_quoted_strings_do_not_stall_the_scan(self):
        # Overlapping string alternatives used to allow catastrophic
        # backtracking on adjacent quotes; the scanner must stay linear and
        # still read the real RHS (``= None``) as a removal.
        src = (
            "\nfrom django.db.models import CharField as cast\n"
            "from typing import Annotated\n"
            "from django.contrib.auth.models import AbstractUser\n"
            "\n\n"
            "class User(AbstractUser):\n"
            "    username: Annotated[str, "
            + '"' * 96
            + "] = None\n"
        )
        u = parse_models_file("accounts/models.py", src)
        self.assertIn("username", u[0].removed_fields)
        self.assertNotIn("username", [f.name for f in u[0].fields])

    def test_a_chained_aliased_cast_declares_every_target(self):
        # ``cast`` is a field class imported as an alias, so a chained
        # assignment declares each target as that type; no target may be
        # dropped.
        src = """
from django.db.models import CharField as cast
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username = first_name = cast("Display name", None)
"""
        u = parse_models_file("accounts/models.py", src)
        names = [f.name for f in u[0].fields]
        self.assertIn("username", names)
        self.assertIn("first_name", names)
        self.assertTrue(all(f.type == "CharField" for f in u[0].fields))
        self.assertNotIn("username", u[0].removed_fields)
        self.assertNotIn("first_name", u[0].removed_fields)


if __name__ == "__main__":
    unittest.main()
