'use strict';

// Regression tests for #399: models in a package below models/ are scanned.
// scanWorkspace normally asks VS Code's file index; here findFiles returns
// nothing so the fallback directory walk is exercised against real files.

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
  RelativePattern: class {
    constructor(base, pattern) {
      this.base = base;
      this.pattern = pattern;
    }
  },
  Uri: { file: (p) => ({ fsPath: p }) },
};

const originalLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === 'vscode') return vscodeMock;
  return originalLoad.call(this, request, parent, isMain);
};

const { scanWorkspace } = require('../out/parser');

test.after(() => {
  Module._load = originalLoad;
});

function makeTree(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'orm-lens-nested-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const write = (rel, text = '') => {
    const full = path.join(root, rel);
    fs.mkdirSync(path.dirname(full), { recursive: true });
    fs.writeFileSync(full, text);
  };
  const model = (name, field) => `from django.db import models


class ${name}(models.Model):
    ${field}
`;
  write('shop/__init__.py');
  write('shop/apps.py');
  write('shop/models/__init__.py', 'from .book import Book\nfrom .integration import Hook\n');
  write('shop/models/book.py', model('Book', 'title = models.CharField(max_length=100)'));
  write('shop/models/integration/__init__.py', 'from .base import Hook\n');
  write('shop/models/integration/base.py', model('Hook', 'url = models.TextField()'));
  return { root, app: path.join(root, 'shop') };
}

async function scan(folder) {
  vscodeMock.workspace.workspaceFolders = [
    { uri: { scheme: 'file', fsPath: folder } },
  ];
  vscodeMock.workspace.findFiles = async () => [];
  return scanWorkspace([]);
}

test('finds a nested model and groups it under the owning Django app', async (t) => {
  const { app } = makeTree(t);
  const index = await scan(app);
  assert.equal(index.apps.length, 1, JSON.stringify(index.apps.map((a) => a.name)));
  assert.equal(index.apps[0].name, 'shop');
  const byName = new Map(index.apps[0].models.map((m) => [m.name, m]));
  assert.deepEqual([...byName.keys()].sort(), ['Book', 'Hook']);
  assert.deepEqual(byName.get('Book').fields.map((f) => f.name), ['title']);
  assert.deepEqual(byName.get('Hook').fields.map((f) => f.name), ['url']);
});

test('keeps direct files when the workspace root itself is models', async (t) => {
  const { app } = makeTree(t);
  const index = await scan(path.join(app, 'models'));
  const names = index.apps.flatMap((a) => a.models.map((m) => m.name));
  assert.ok(names.includes('Book'), `expected Book, got ${names.join(',')}`);
});

test('asks VS Code for nested model files on the warm path', async (t) => {
  const { app } = makeTree(t);
  const patterns = [];
  vscodeMock.workspace.workspaceFolders = [
    { uri: { scheme: 'file', fsPath: app } },
  ];
  vscodeMock.workspace.findFiles = async (pattern) => {
    patterns.push(pattern.pattern);
    return [];
  };
  await scanWorkspace([]);
  assert.ok(
    patterns.includes('**/models/**/*.py'),
    `missing nested glob in ${patterns.join(', ')}`
  );
});
