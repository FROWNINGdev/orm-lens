const assert = require('node:assert/strict');
const Module = require('node:module');
const test = require('node:test');

const originalLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === 'vscode') return {};
  return originalLoad.call(this, request, parent, isMain);
};

const { parseModelsFile } = require('../out/parser');

test.after(() => {
  Module._load = originalLoad;
});

// #267: AbstractBaseUser, PermissionsMixin and AbstractUser live in Django
// itself, so a workspace scan never reads them. Mirrors
// cli/tests/test_django_auth_bases.py.
const user = (src) => parseModelsFile('accounts/models.py', src).find((m) => m.name === 'User');

const CUSTOM_USER = `from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin
from django.db import models


class User(AbstractBaseUser, PermissionsMixin):
    email = models.EmailField(unique=True)
    USERNAME_FIELD = "email"
`;

test('a custom user inherits the auth columns from Django', () => {
  const u = user(CUSTOM_USER);
  assert.deepEqual(
    u.inheritedFields.map((f) => [f.name, f.inheritedFrom]),
    [
      ['password', 'AbstractBaseUser'],
      ['last_login', 'AbstractBaseUser'],
      ['is_superuser', 'PermissionsMixin'],
      ['groups', 'PermissionsMixin'],
      ['user_permissions', 'PermissionsMixin'],
    ],
    'is_active on AbstractBaseUser is a class attribute, not a field'
  );
  assert.deepEqual(
    u.inheritedFields.filter((f) => f.isRelation).map((f) => [f.name, f.relationKind, f.relatedModel]),
    [
      ['groups', 'ManyToManyField', 'auth.Group'],
      ['user_permissions', 'ManyToManyField', 'auth.Permission'],
    ]
  );
});

test('a custom session inherits the session fields and primary key from Django', () => {
  const [session] = parseModelsFile('accounts/models.py', `
from django.contrib.sessions.base_session import AbstractBaseSession
from django.db import models


class Session(AbstractBaseSession):
    device_info = models.JSONField(null=True)
`);
  assert.equal(session.name, 'Session');
  assert.deepEqual(
    session.inheritedFields.map((f) => [f.name, f.type, f.args, f.inheritedFrom]),
    [
      ['session_key', 'CharField', 'max_length=40, primary_key=True', 'AbstractBaseSession'],
      ['session_data', 'TextField', '', 'AbstractBaseSession'],
      ['expire_date', 'DateTimeField', 'db_index=True', 'AbstractBaseSession'],
    ]
  );
  assert.deepEqual(session.fields.map((f) => f.name), ['device_info']);
});

test('AbstractUser adds its own fields and an own email shadows the inherited one', () => {
  const u = user(`from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    email = models.EmailField(unique=True)
`);
  assert.deepEqual(
    u.inheritedFields.map((f) => f.name),
    [
      'password', 'last_login', 'is_superuser', 'groups', 'user_permissions',
      'username', 'first_name', 'last_name', 'is_staff', 'is_active', 'date_joined',
    ]
  );
  assert.deepEqual(u.fields.map((f) => f.name), ['email']);
});

test('a workspace class of the same name wins over the Django table', () => {
  const u = user(`from django.contrib.auth.base_user import AbstractBaseUser
from django.db import models


class PermissionsMixin(models.Model):
    role = models.CharField(max_length=20)

    class Meta:
        abstract = True


class User(AbstractBaseUser, PermissionsMixin):
    email = models.EmailField(unique=True)
`);
  assert.deepEqual(u.inheritedFields.map((f) => f.name), ['password', 'last_login', 'role']);
});

test('a field set to None is not inherited', () => {
  const u = user(`from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    username = None
    first_name = None  # cookiecutter-django drops these two
    last_name = None
    email = models.EmailField(unique=True)
`);
  const names = u.inheritedFields.map((f) => f.name);
  assert.ok(!names.includes('username'));
  assert.ok(!names.includes('first_name'));
  assert.ok(names.includes('is_staff'));
});

test("an abstract parent's override beats the Django field", () => {
  const u = user(`from django.contrib.auth.models import AbstractUser
from django.db import models


class BaseUser(AbstractUser):
    email = models.EmailField(unique=True)

    class Meta:
        abstract = True


class User(BaseUser):
    pass
`);
  assert.deepEqual(
    u.inheritedFields.filter((f) => f.name === 'email').map((f) => [f.args, f.inheritedFrom]),
    [['unique=True', 'BaseUser']]
  );
});

test('a chained None removes every target', () => {
  const u = user(`from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    first_name = last_name = None
`);
  const names = u.inheritedFields.map((f) => f.name);
  assert.ok(!names.includes('first_name'));
  assert.ok(!names.includes('last_name'));
});

test('cast(..., None) removes the field like a plain None', () => {
  const u = user(`from typing import Any, cast
import typing
from django.contrib.auth.models import AbstractUser



class User(AbstractUser):
    username = cast(Any, None)
    first_name = typing.cast("Any", None)
    last_name = cast(dict[str, Any], None)
`);
  const names = u.inheritedFields.map((f) => f.name);
  assert.ok(!names.includes('username'));
  assert.ok(!names.includes('first_name'));
  assert.ok(!names.includes('last_name'));
  assert.ok(names.includes('is_staff'));
});

test('a field whose class is imported as cast is a declaration, not a removal', () => {
  const u = user(`from django.db.models import CharField as cast
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username = cast("Display name", None)
`);
  // The aliased `cast` is a CharField constructor, so `username` is a declared
  // field on the model, not a `name = cast(..., None)` removal.
  assert.ok(u.fields.some((f) => f.name === 'username'), 'aliased cast(...) declares the field');
  assert.ok(!(u.removedFields ?? []).includes('username'), 'aliased cast(...) is not a removal');
  assert.ok(u.inheritedFields.some((f) => f.name === 'is_staff'), 'other inherited fields survive');
});

test('a trailing comment mentioning cast does not stop a None removal', () => {
  const u = user(`from django.db.models import CharField as cast
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username = None  # was: username = cast(Any, None)
`);
  // The `cast` in the comment is not a call, so `username = None` is still a
  // removal even though a field class is imported as `cast`.
  assert.ok((u.removedFields ?? []).includes('username'), 'comment cast is not a field alias');
  assert.ok(!u.inheritedFields.some((f) => f.name === 'username'), 'username is removed');
});

test('a field alias imported after the class is not bound at the assignment', () => {
  const u = user(`from typing import Any, cast
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username = cast(Any, None)

from django.db.models import CharField as cast
`);
  // At the assignment `cast` is typing.cast, so `username = cast(Any, None)`
  // is a removal; the later `CharField as cast` import is not yet in scope.
  assert.ok((u.removedFields ?? []).includes('username'), 'late cast import does not declare the field');
  assert.ok(!u.fields.some((f) => f.name === 'username'), 'username is not declared');
});

test('a quoted # in a field annotation does not hide the callee', () => {
  const u = user(`from django.db.models import CharField as cast
from typing import Annotated
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username: Annotated[str, "# username"] = cast("Display name", None)
`);
  // The `#` inside the annotation string is not a comment, so `cast` is still
  // the aliased CharField callee and `username` is a declared field.
  assert.ok(u.fields.some((f) => f.name === 'username'), 'quoted # does not hide the callee');
  assert.ok(!(u.removedFields ?? []).includes('username'), 'quoted # is not a removal');
});

test('a function after the model is not read as its body', () => {
  const u = user(`from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    pass

def helper():
    groups = None
`);
  assert.ok(u.inheritedFields.some((f) => f.name === 'groups'));
});

test('a triple-quoted annotation string with an embedded quote is still a declared field', () => {
  const u = user(`from django.db.models import CharField as cast
from typing import Annotated
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username: Annotated[str, """a " b"""] = cast("Display name", None)
`);
  assert.ok(u.fields.some((f) => f.name === 'username'));
  assert.ok(!(u.removedFields ?? []).includes('username'));
});

test('a single-quoted triple annotation string is still a declared field', () => {
  const u = user(`from django.db.models import CharField as cast
from typing import Annotated
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username: Annotated[str, '''a ' b'''] = cast("Display name", None)
`);
  assert.ok(u.fields.some((f) => f.name === 'username'));
  assert.ok(!(u.removedFields ?? []).includes('username'));
});

test('a triple-quoted annotation string containing a hash is still a declared field', () => {
  const u = user(`from django.db.models import CharField as cast
from typing import Annotated
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username: Annotated[str, """a # b"""] = cast("Display name", None)
`);
  assert.ok(u.fields.some((f) => f.name === 'username'));
  assert.ok(!(u.removedFields ?? []).includes('username'));
});

test('a comment cast after a triple-quoted annotation is not read as the RHS', () => {
  // The triple-quoted string must close at its own delimiter; the `cast`
  // inside the trailing comment is not the assignment RHS, so `username`
  // stays a removal (its RHS is a plain `None`).
  const u = user(`from django.db.models import CharField as cast
from typing import Annotated
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username: Annotated[str, \"\"\"note\"\"\"] = None  # \"\"\" = cast(Any, None)
`);
  assert.ok((u.removedFields ?? []).includes('username'));
  assert.ok(!u.fields.some((f) => f.name === 'username'));
});

test('adjacent triple-quoted strings do not stall the scan', () => {
  // Overlapping string alternatives used to allow catastrophic backtracking
  // on adjacent quotes; the scanner must stay linear and still read the real
  // RHS (`= None`) as a removal.
  const quotes = '"'.repeat(96); // 32 adjacent `"""` runs
  const u = user(`from django.db.models import CharField as cast
from typing import Annotated
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username: Annotated[str, ${quotes}] = None
`);
  assert.ok((u.removedFields ?? []).includes('username'));
  assert.ok(!u.fields.some((f) => f.name === 'username'));
});

test('a chained aliased cast declares every target', () => {
  // `cast` is a field class imported as an alias, so a chained assignment
  // declares each target as that type; no target may be dropped.
  const u = user(`from django.db.models import CharField as cast
from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    username = first_name = cast("Display name", None)
`);
  assert.ok(u.fields.some((f) => f.name === 'username'));
  assert.ok(u.fields.some((f) => f.name === 'first_name'));
  assert.ok(u.fields.every((f) => f.type === 'CharField'));
  assert.ok(!(u.removedFields ?? []).includes('username'));
  assert.ok(!(u.removedFields ?? []).includes('first_name'));
});
