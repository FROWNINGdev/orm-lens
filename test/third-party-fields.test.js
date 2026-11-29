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

// Mirrors ThirdPartyFieldClassesTest in
// cli/tests/test_aliased_module_and_third_party_fields.py (issue #377).

test('field classes from third-party packages are fields', () => {
  const [event] = parseModelsFile('/project/events/models.py', `
from django.db import models
from i18nfield.fields import I18nCharField, I18nTextField
from phonenumber_field.modelfields import PhoneNumberField
from django_countries.fields import CountryField
from pgvector.django import HalfVectorField, SparseVectorField, VectorField

class Event(models.Model):
    name = I18nCharField(max_length=200)
    about = I18nTextField(blank=True)
    phone = PhoneNumberField(blank=True)
    country = CountryField()
    embedding = VectorField(dimensions=3)
    half = HalfVectorField(dimensions=3)
    sparse = SparseVectorField(dimensions=3)
`);

  assert.deepEqual(
    event.fields.map((f) => [f.name, f.type, f.isRelation]),
    [
      ['name', 'I18nCharField', false],
      ['about', 'I18nTextField', false],
      ['phone', 'PhoneNumberField', false],
      ['country', 'CountryField', false],
      ['embedding', 'VectorField', false],
      ['half', 'HalfVectorField', false],
      ['sparse', 'SparseVectorField', false],
    ],
  );
});

test('SortedManyToManyField is a many-to-many relation', () => {
  const models = parseModelsFile('/project/shop/models.py', `
from django.db import models
from sortedm2m.fields import SortedManyToManyField

class Template(models.Model):
    name = models.CharField(max_length=200)

class Config(models.Model):
    templates = SortedManyToManyField(Template, blank=True, related_name='configs')
`);
  const config = models.find((m) => m.name === 'Config');

  assert.deepEqual(config.fields.map((f) => f.name), ['templates']);
  const [templates] = config.fields;
  assert.equal(templates.isRelation, true);
  assert.equal(templates.relationKind, 'ManyToManyField');
  assert.equal(templates.relatedModel, 'Template');
  assert.equal(templates.relatedName, 'configs');
  assert.ok(!templates.onDelete);
});

test('django-polymorphic contributes one content type relation at the concrete base', () => {
  const models = parseModelsFile('/project/assets/models.py', `
from django.db import models
from polymorphic.models import PolymorphicModel as PolymorphicBase

class Asset(PolymorphicBase):
    title = models.CharField(max_length=255)

class Image(Asset):
    caption = models.CharField(max_length=255)
`);
  const asset = models.find((m) => m.name === 'Asset');
  const image = models.find((m) => m.name === 'Image');
  assert.ok(asset && image);
  assert.deepEqual(asset.inheritedFields.map((f) => [
    f.name, f.relatedModel, f.relationKind, f.onDelete
  ]), [['polymorphic_ctype', 'contenttypes.ContentType', 'ForeignKey', 'CASCADE']]);
  assert.deepEqual(image.inheritedFields, []);
});

test('an unrelated base called PolymorphicModel gains no content type field', () => {
  const [asset] = parseModelsFile('/project/assets/models.py', `
from myapp.bases import PolymorphicModel

class Asset(PolymorphicModel):
    pass
`);
  assert.deepEqual(asset.inheritedFields, []);
});
