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

test('ColorField, MultiSelectField and AutoSlugField are fields (#459)', () => {
  const [category] = parseModelsFile('/project/shop/models.py', `
from autoslug import AutoSlugField
from colorfield.fields import ColorField
from django.db import models
from multiselectfield import MultiSelectField

class Category(models.Model):
    name = models.TextField()
    slug = AutoSlugField(populate_from='name')
    color = ColorField(default='#ffffff')
    days = MultiSelectField(choices=[('mon', 'Mon'), ('tue', 'Tue')], max_length=20)
`);

  assert.deepEqual(
    category.fields.map((f) => [f.name, f.type, f.isRelation]),
    [
      ['name', 'TextField', false],
      ['slug', 'AutoSlugField', false],
      ['color', 'ColorField', false],
      ['days', 'MultiSelectField', false],
    ],
  );
});

test('directly imported GeoDjango fields are detected', () => {
  const fieldTypes = [
    'GeometryField', 'PointField', 'LineStringField', 'PolygonField',
    'MultiPointField', 'MultiLineStringField', 'MultiPolygonField',
    'GeometryCollectionField', 'RasterField',
  ];
  const assignments = fieldTypes.map((type, i) => `    spatial_${i} = ${type}(null=True)`);
  const [place] = parseModelsFile('/project/shop/models.py', `
from django.db import models
from django.contrib.gis.db.models import ${fieldTypes.join(', ')}

class Place(models.Model):
    name = models.TextField()
${assignments.join('\n')}
`);

  assert.deepEqual(
    place.fields.map(({ name, type }) => [name, type]),
    [['name', 'TextField'], ...fieldTypes.map((type, i) => [`spatial_${i}`, type])],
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

test('AutoOneToOneField is a one-to-one relation', () => {
  const models = parseModelsFile('/project/shop/models.py', `
from annoying.fields import AutoOneToOneField
from django.db import models

class Customer(models.Model):
    name = models.TextField()

class Settings(models.Model):
    customer = AutoOneToOneField(
        Customer, on_delete=models.CASCADE, primary_key=True, related_name='settings'
    )
`);
  const settings = models.find((m) => m.name === 'Settings');

  assert.deepEqual(settings.fields.map((f) => f.name), ['customer']);
  const [customer] = settings.fields;
  assert.equal(customer.isRelation, true);
  assert.equal(customer.relationKind, 'OneToOneField');
  assert.equal(customer.relatedModel, 'Customer');
  assert.equal(customer.relatedName, 'settings');
  assert.equal(customer.onDelete, 'CASCADE');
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
