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

// Mirrors cli/tests/test_modelcluster_fields.py (issue #458).

test('ParentalKey and ParentalManyToManyField are relations', () => {
  const models = parseModelsFile('/project/shop/models.py', `
from django.db import models
from modelcluster.fields import ParentalKey, ParentalManyToManyField


class Tag(models.Model):
    name = models.TextField()


class Page(models.Model):
    title = models.TextField()
    tags = ParentalManyToManyField(Tag, blank=True)


class RelatedLink(models.Model):
    page = ParentalKey(Page, on_delete=models.CASCADE, related_name='links')


class Note(models.Model):
    page = ParentalKey(Page, related_name='notes')
`);
  const byName = Object.fromEntries(models.map((m) => [m.name, m]));

  const tags = byName.Page.fields.find((f) => f.name === 'tags');
  assert.equal(tags.type, 'ParentalManyToManyField');
  assert.equal(tags.isRelation, true);
  assert.equal(tags.relationKind, 'ManyToManyField');
  assert.equal(tags.relatedModel, 'Tag');

  const page = byName.RelatedLink.fields.find((f) => f.name === 'page');
  assert.equal(page.type, 'ParentalKey');
  assert.equal(page.isRelation, true);
  assert.equal(page.relationKind, 'ForeignKey');
  assert.equal(page.relatedModel, 'Page');
  assert.equal(page.onDelete, 'CASCADE');
  assert.equal(page.relatedName, 'links');

  const note = byName.Note.fields.find((f) => f.name === 'page');
  assert.equal(note.type, 'ParentalKey');
  assert.equal(note.onDelete, 'CASCADE');
});

test('an explicit but unreadable on_delete is not defaulted to CASCADE', () => {
  const models = parseModelsFile('/project/shop/models.py', `
from django.db import models
from django.db import models as m
from modelcluster.fields import ParentalKey


class Page(models.Model):
    title = models.TextField()


class Subscripted(models.Model):
    page = ParentalKey(Page, on_delete=policies['protect'])


class Conditional(models.Model):
    page = ParentalKey(
        Page,
        on_delete=models.PROTECT if KEEP_CHILDREN else models.CASCADE,
    )


class Aliased(models.Model):
    page = ParentalKey(Page, on_delete=m.PROTECT)


class PositionalUnreadable(models.Model):
    page = ParentalKey(Page, policies['protect'])


class PositionalProtect(models.Model):
    page = ParentalKey(Page, models.PROTECT)


class KeywordTarget(models.Model):
    page = ParentalKey(to=Page, related_name='kw')


class Commented(models.Model):
    page = ParentalKey(
        Page,  # parent
        related_name='notes',
    )
`);
  const onDelete = Object.fromEntries(
    models.map((m) => [m.name, m.fields.find((f) => f.name === 'page')?.onDelete])
  );

  assert.equal(onDelete.Subscripted, undefined);
  assert.notEqual(onDelete.Conditional, 'CASCADE');
  assert.notEqual(onDelete.Aliased, 'CASCADE');
  assert.equal(onDelete.PositionalUnreadable, undefined);
  assert.equal(onDelete.PositionalProtect, 'PROTECT');
  assert.equal(onDelete.KeywordTarget, 'CASCADE');
  assert.equal(onDelete.Commented, 'CASCADE');
});
