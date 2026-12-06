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

const { scanWorkspace, looksLikeModel } = require('../out/parser');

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
  return { root, app: path.join(root, 'shop'), write };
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

test('keeps a nested model with its app when there are no app markers', async (t) => {
  const { app } = makeTree(t);
  fs.rmSync(path.join(app, 'apps.py'));
  const index = await scan(app);
  assert.equal(index.apps.length, 1, JSON.stringify(index.apps.map((a) => a.name)));
  assert.equal(index.apps[0].name, 'shop');
  assert.deepEqual(index.apps[0].models.map((m) => m.name).sort(), ['Book', 'Hook']);
});

test('a Mixin before an excluded base is still not a model', async (t) => {
  const { app, write } = makeTree(t);
  write('shop/models/integration/serializers.py', `from rest_framework import serializers
from rest_framework.mixins import ValidationMixin

class HookSerializer(ValidationMixin, serializers.ModelSerializer):
    pass
`);
  const index = await scan(app);
  const names = index.apps.flatMap((a) => a.models.map((m) => m.name));
  assert.deepEqual(names.sort(), ['Book', 'Hook']);
});

test('warm path finds nested files when the root itself is models', async (t) => {
  const { app, write } = makeTree(t);
  write('shop/models/models.py', `from django.db import models

class RootModel(models.Model):
    flag = models.BooleanField()
`);
  const folder = path.join(app, 'models');
  const seen = [];
  vscodeMock.workspace.workspaceFolders = [
    { uri: { scheme: 'file', fsPath: folder } },
  ];
  vscodeMock.workspace.findFiles = async (pattern) => {
    seen.push(pattern.pattern);
    if (pattern.pattern === '{models,abstract_models}.py') {
      return [{ fsPath: path.join(folder, 'models.py') }];
    }
    if (pattern.pattern === '**/*.py') {
      return [
        { fsPath: path.join(folder, 'book.py') },
        { fsPath: path.join(folder, 'integration', 'base.py') },
      ];
    }
    return [];
  };
  const index = await scanWorkspace([]);
  assert.ok(seen.includes('**/*.py'), `missing recursive query in ${seen.join(', ')}`);
  const names = index.apps.flatMap((a) => a.models.map((m) => m.name));
  assert.deepEqual(names.sort(), ['Book', 'Hook', 'RootModel']);
});

test('TestCase exclusion matches the Python parser', () => {
  assert.equal(looksLikeModel(['ValidationMixin', 'TestCase']), false);
  assert.equal(looksLikeModel(['ValidationMixin', 'models.Model']), true);
});

test('an outer models folder does not merge unrelated apps', async (t) => {
  const { root, write } = makeTree(t);
  const proj = 'work/models/proj';
  const model = (name) => `from django.db import models

class ${name}(models.Model):
    title = models.TextField()
`;
  write(`${proj}/shop/__init__.py`);
  write(`${proj}/shop/models.py`, model('Book'));
  write(`${proj}/blog/__init__.py`);
  write(`${proj}/blog/models.py`, model('Post'));
  const index = await scan(path.join(root, proj));
  const apps = Object.fromEntries(index.apps.map((a) => [a.name, a.models.map((m) => m.name)]));
  assert.deepEqual(Object.keys(apps).sort(), ['blog', 'shop']);
  assert.deepEqual(apps.shop, ['Book']);
  assert.deepEqual(apps.blog, ['Post']);
});

test('DirectJob: excluded name does not beat a real model base', async (t) => {
  const { app, write } = makeTree(t);
  write('shop/models/direct.py', `from django.db import models

class Handler:
    pass

class DirectJob(models.Model, Handler):
    name = models.TextField()
`);
  const index = await scan(app);
  const names = index.apps.flatMap((a) => a.models.map((m) => m.name));
  assert.ok(names.includes('DirectJob'));
});

test('SharedJob: model with a plain helper base is kept', async (t) => {
  const { app, write } = makeTree(t);
  write('shop/models/shared.py', `from django.db import models

class Handler:
    pass

class BaseModel(models.Model):
    class Meta:
        abstract = True

class SharedJob(BaseModel, Handler):
    name = models.TextField()
`);
  const index = await scan(app);
  const names = index.apps.flatMap((a) => a.models.map((m) => m.name));
  assert.ok(names.includes('SharedJob'));
});

test('MixinFirst: excluded helper after mixin guess does not hide model base', async (t) => {
  const { app, write } = makeTree(t);
  write('shop/models/mixin_first.py', `from django.db import models

class Handler:
    pass

class MixinFirst(ValidationMixin, models.Model, Handler):
    name = models.TextField()
`);
  const index = await scan(app);
  const names = index.apps.flatMap((a) => a.models.map((m) => m.name));
  assert.ok(names.includes('MixinFirst'));
});
