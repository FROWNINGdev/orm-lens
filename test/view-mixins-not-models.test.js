const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const Module = require('node:module');
const test = require('node:test');

const originalLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === 'vscode') return {};
  return originalLoad.call(this, request, parent, isMain);
};

const { collectDefs, resolveAndFilter } = require('../out/parser');

test.after(() => {
  Module._load = originalLoad;
});

// Issue #430: `class BookPage(TemplateResponseMixin, ContextMixin)` is a Django
// view, but the `*Mixin` suffix guess listed it as a model. Same answers as
// cli/tests/test_view_mixins_not_models.py.
function modelNames(source) {
  const defs = collectDefs('shop/models.py', source);
  return resolveAndFilter(defs).map((m) => m.name);
}

const REPRO = `
from django.db import models
from django.views.generic.base import ContextMixin, TemplateResponseMixin


class Book(models.Model):
    title = models.CharField(max_length=50)


class BookPage(TemplateResponseMixin, ContextMixin):
    template_name = "book.html"
`;

test('view mixins are not listed as models', () => {
  assert.deepEqual(modelNames(REPRO), ['Book']);
});

test('a third-party AuditContextMixin still seeds a model', () => {
  const source = `
from django.db import models
from audit.mixins import AuditContextMixin


class Order(AuditContextMixin):
    total = models.IntegerField()
`;
  assert.deepEqual(modelNames(source), ['Order']);
});

test('a same-named test model does not replace a production model with an external abstract base', () => {
  const production = collectDefs('shop/models.py', `
from django.db import models

class AbstractConfig(ExternalAbstractBase):
    class Meta:
        abstract = True

class Config(AbstractConfig):
    name = models.CharField(max_length=100)
`);
  const fixture = collectDefs('shop/tests/test_config.py', `
from django.db import models

class Config(models.Model):
    test_only = models.BooleanField()
`);
  const models = resolveAndFilter([...production, ...fixture]);
  assert.deepEqual(models.map((m) => m.name), ['Config']);
  assert.deepEqual(models[0].fields.map((f) => f.name), ['name']);
});

test('real sample-app models inside a tests package are retained', () => {
  const production = collectDefs('shop/models.py', `
from django.db import models

class Config(models.Model):
    name = models.CharField(max_length=100)
`);
  const sample = collectDefs('tests/sample_shop/models.py', `
from django.db import models

class Config(models.Model):
    test_only = models.BooleanField()

class SampleOnly(models.Model):
    value = models.CharField(max_length=100)
`);
  const models = resolveAndFilter([...production, ...sample]);
  assert.deepEqual(
    models.map((m) => [m.appName, m.name, m.fields.map((f) => f.name)]),
    [
      ['shop', 'Config', ['name']],
      ['sample_shop', 'Config', ['test_only']],
      ['sample_shop', 'SampleOnly', ['value']]
    ]
  );
});

test('an unresolved non-model base is not promoted by abstract ancestry alone', () => {
  const defs = collectDefs('shop/models.py', `
class AbstractConfig(ExternalConfigurationMixin):
    class Meta:
        abstract = True

class Config(AbstractConfig):
    name = models.CharField(max_length=100)
`);
  assert.deepEqual(resolveAndFilter(defs).map((model) => model.name), []);
});


test('an unresolved Base-suffixed mixin is not treated as an external model root', () => {
  const defs = collectDefs('shop/models.py', `
class AbstractConfig(ExternalConfigurationBase):
    class Meta:
        abstract = True

class Config(AbstractConfig):
    name = models.CharField(max_length=100)
`);
  assert.deepEqual(resolveAndFilter(defs).map((model) => model.name), []);
});


test('wildcard imports resolve the final definition from the imported module', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'orm-lens-wildcard-'));
  try {
    const modelsPath = path.join(root, 'shop', 'models.py');
    const basesPath = path.join(root, 'shop', 'bases.py');
    fs.mkdirSync(path.dirname(modelsPath), { recursive: true });
    fs.writeFileSync(modelsPath, 'from .bases import *\\n\\nclass Child(Base):\\n    value = models.CharField(max_length=20)\\n');
    fs.writeFileSync(basesPath, 'class Base(object):\\n    pass\\n\\nclass Base(models.Model):\\n    title = models.CharField(max_length=20)\\n');
    const defs = [
      ...collectDefs(modelsPath, fs.readFileSync(modelsPath, 'utf-8')),
      ...collectDefs(basesPath, fs.readFileSync(basesPath, 'utf-8'))
    ];
    const models = resolveAndFilter(defs, [root]);
    assert.deepEqual(models.map((model) => model.name), ['Base', 'Child']);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('a local PermissionsMixin definition shadows the Django import', () => {
  const source = `
from django.contrib.auth.models import PermissionsMixin

class PermissionsMixin:
    pass

class Account(PermissionsMixin):
    email = models.EmailField()
`;
  assert.deepEqual(modelNames(source), []);
});
