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
