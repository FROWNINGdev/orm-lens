'use strict';

// Fields built from the project's own field classes (#254).
// Mirrors cli/tests/test_custom_field_classes.py.

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const Module = require('node:module');
const test = require('node:test');

const vscodeMock = {
  workspace: {
    workspaceFolders: [],
    findFiles: async () => [],
    fs: { readFile: async (uri) => fs.readFileSync(uri.fsPath) },
  },
  RelativePattern: class {},
  Uri: { file: (p) => ({ fsPath: p }) },
};
const originalLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === 'vscode') return vscodeMock;
  return originalLoad.call(this, request, parent, isMain);
};
const { parseModelsFile, scanWorkspace } = require('../out/parser');
test.after(() => {
  Module._load = originalLoad;
});

// One source for both suites, so the two parsers are asked the same question.
const python = fs.readFileSync(
  path.join(__dirname, '../cli/tests/test_custom_field_classes.py'),
  'utf8'
);
const block = (name) => python.match(new RegExp(`^${name} = '''\\r?\\n([\\s\\S]*?)'''`, 'm'))[1];

test('fields of project field classes are resolved through imports', async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'orm-lens-fields-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  for (const [rel, name] of [['core/types.py', 'TYPES'], ['core/fields.py', 'FIELDS'], ['shop/models.py', 'MODELS']]) {
    fs.mkdirSync(path.dirname(path.join(root, rel)), { recursive: true });
    fs.writeFileSync(path.join(root, rel), block(name));
  }
  vscodeMock.workspace.workspaceFolders = [{ uri: { fsPath: root, scheme: 'file' } }];
  const { apps } = await scanWorkspace([]);
  const product = apps.flatMap((a) => a.models).find((m) => m.name === 'Product');
  assert.deepEqual(product.fields.map((f) => [f.name, f.type]), [
    ['tax', 'DecimalField'],
    ['name', 'CharField'],
    ['price', 'DecimalField'],
    ['pattern', 'TextField'],
    ['raw', 'Field'],
    ['groups', 'ManyToManyField'],
    ['owner', 'ForeignKey'],
    ['long', 'CharField'],
    ['notes', 'TextField'],
  ]);
  assert.deepEqual(product.inheritedFields.map((f) => [f.name, f.type]), [['slug', 'TextField']]);
  const by = Object.fromEntries(product.fields.map((f) => [f.name, f]));
  assert.deepEqual([by.groups.relatedModel, by.groups.relatedName], ['auth.Group', 'products']);
  assert.deepEqual([by.owner.relatedModel, by.owner.onDelete], ['auth.User', 'CASCADE']);
});

test('a field class defined in the same file is enough', () => {
  const [tag] = parseModelsFile(
    'shop/models.py',
    `from django.db import models

class UpperField(models.CharField):
    pass

class Tag(models.Model):
    code = UpperField(max_length=3)
`
  );
  assert.deepEqual(tag.fields.map((f) => [f.name, f.type]), [['code', 'CharField']]);
});
