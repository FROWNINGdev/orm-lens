const assert = require('node:assert/strict');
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

const namesByFile = (files) =>
  resolveAndFilter(Object.entries(files).flatMap(([file, source]) => collectDefs(file, source))).map(
    (m) => `${m.filePath} ${m.name}`
  );

test('a class is not a model because another file has a model of that name', () => {
  assert.deepEqual(
    namesByFile({
      'shop/models.py': 'class Book(models.Model):\n    title = models.TextField()\n',
      'shop/tests/models/test_book.py': 'class Book(TestCase):\n    pass\n',
      'shop/models/kinds.py': 'class Book(TextChoices):\n    A = "a"\n',
      'tests/sample/models.py': 'class Book(models.Model):\n    extra = models.TextField()\n',
    }),
    ['shop/models.py Book', 'tests/sample/models.py Book']
  );
});

test('a base of the same name in another file is followed', () => {
  assert.deepEqual(
    namesByFile({
      'core/models.py': 'class Page(models.Model):\n    title = models.TextField()\n',
      'blog/models.py': 'class Page(core_models.Page):\n    pass\n',
    }),
    ['core/models.py Page', 'blog/models.py Page']
  );
});

test('an abstract class with a base outside the workspace is a model', () => {
  const chain = (base, meta) => `class BaseConfig(${base}):
${meta}

class Config(BaseConfig):
    name = models.CharField(max_length=100)
`;
  const abstract = '    class Meta:\n        abstract = True';
  assert.deepEqual(modelNames(chain('TimeStampedEditableModel', abstract)), ['Config']);
  assert.deepEqual(modelNames(chain('ConfigurationBase', '    pass')), []);
  assert.deepEqual(modelNames(`class Plain(object):\n    pass\n\n${chain('Plain', abstract)}`), []);
});
