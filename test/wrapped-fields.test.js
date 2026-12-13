'use strict';

// Fields passed through a function, and models declared inside `if`.
// Mirrors cli/tests/test_wrapped_fields.py.

const assert = require('node:assert/strict');
const fs = require('node:fs');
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
const { parseModelsFile } = require('../out/parser');
test.after(() => {
  Module._load = originalLoad;
});

// One source for both suites, so the two parsers are asked the same question.
const python = fs.readFileSync(path.join(__dirname, '../cli/tests/test_wrapped_fields.py'), 'utf8');
const source = python.match(/^SOURCE = '''\r?\n([\s\S]*?)'''/m)[1];

test('models inside `if` and wrapped fields match the CLI', () => {
  const [order, invoice, ...rest] = parseModelsFile('shop/models.py', source);
  assert.deepEqual(rest, []);
  assert.equal(order.name, 'Order');
  assert.deepEqual(order.meta, { ordering: '["number"]' });
  assert.deepEqual(order.fields.map((f) => f.name), ['number', 'total', 'paid']);
  assert.deepEqual(order.inheritedFields.map((f) => f.name), ['created']);
  assert.equal(invoice.name, 'Invoice');
  assert.deepEqual(
    invoice.fields.map((f) => [f.name, f.type, f.relatedModel]),
    [
      ['memo', 'CharField', undefined],
      ['note', 'CharField', undefined],
      ['order', 'ForeignKey', 'Order'],
      ['tags', 'ArrayField', undefined],
      ['last', 'TextField', undefined],
    ]
  );
});
