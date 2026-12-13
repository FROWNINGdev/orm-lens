'use strict';

// Which classes are models, and what they inherit, across files.
// The project and the answer come from cli/tests/test_model_recognition.py.

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const Module = require('node:module');
const test = require('node:test');

let files = [];
const vscodeMock = {
  workspace: {
    workspaceFolders: [],
    findFiles: async () => files.map((fsPath) => ({ fsPath, toString: () => fsPath })),
    fs: { readFile: async (uri) => fs.readFileSync(uri.fsPath) },
  },
  RelativePattern: class {},
  Uri: { file: (p) => ({ fsPath: p, toString: () => p }) },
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

const python = fs
  .readFileSync(path.join(__dirname, '../cli/tests/test_model_recognition.py'), 'utf8')
  .replace(/\r\n/g, '\n');
const block = (name) => python.match(new RegExp(`^${name} = '''\\n([\\s\\S]*?)'''`, 'm'))[1];

test('models and inherited fields match the CLI', async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'orm-lens-models-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const parts = block('PROJECT').split(/^# file: (\S+)\n/m).slice(1);
  for (let i = 0; i < parts.length; i += 2) {
    const file = path.join(root, parts[i]);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, parts[i + 1]);
    if (path.basename(file) === 'models.py') files.push(file);
  }
  vscodeMock.workspace.workspaceFolders = [{ uri: { fsPath: root, scheme: 'file' } }];
  const { apps } = await scanWorkspace([]);
  const found = Object.fromEntries(
    apps
      .flatMap((a) => a.models)
      .map((m) => [
        `${path.relative(root, m.filePath).replace(/\\/g, '/')} ${m.name}`,
        m.inheritedFields.map((f) => f.name),
      ])
  );
  assert.deepEqual(found, JSON.parse(block('EXPECTED')));
});
