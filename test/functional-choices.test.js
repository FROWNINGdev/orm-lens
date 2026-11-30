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

test('functional models.Choices / TextChoices / IntegerChoices are not parsed as fields', () => {
  const [dataFile] = parseModelsFile(
    '/project/files/models.py',
    [
      'from django.db import models',
      '',
      'class DataFile(models.Model):',
      '    source_choices = models.TextChoices("source", "FILE PASTE URL")',
      '    priority_choices = models.IntegerChoices("priority", "LOW HIGH")',
      '    raw_choices = models.Choices("A", "B")',
      '    source = models.CharField(max_length=128, choices=source_choices.choices)',
      '    priority = models.IntegerField(choices=priority_choices.choices)',
      '',
    ].join('\n'),
  );

  assert.ok(dataFile);
  assert.deepEqual(
    dataFile.fields.map((f) => f.name),
    ['source', 'priority'],
  );
});
