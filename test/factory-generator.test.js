const assert = require('node:assert/strict');
const Module = require('node:module');
const test = require('node:test');

const originalLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === 'vscode') return {};
  return originalLoad.call(this, request, parent, isMain);
};

const { generateFactoryCode } = require('../out/factoryGenerator');

test.after(() => {
  Module._load = originalLoad;
});

/** Minimal WorkspaceIndex builder for tests. */
function indexOf(...models) {
  const byApp = new Map();
  for (const m of models) {
    if (!byApp.has(m.appName)) byApp.set(m.appName, { name: m.appName, path: '.', models: [] });
    byApp.get(m.appName).models.push(m);
  }
  return { apps: [...byApp.values()], scannedAt: 0 };
}

test('emits DjangoModelFactory class with Faker providers per field type', () => {
  const model = {
    name: 'Author',
    appName: 'blog',
    filePath: '/blog/models.py',
    lineNumber: 3,
    baseClasses: ['models.Model'],
    meta: {},
    fields: [
      { name: 'name', type: 'CharField', args: 'max_length=100', isRelation: false, lineNumber: 4 },
      { name: 'email', type: 'EmailField', args: '', isRelation: false, lineNumber: 5 },
      { name: 'bio', type: 'TextField', args: '', isRelation: false, lineNumber: 6 },
      { name: 'active', type: 'BooleanField', args: 'default=True', isRelation: false, lineNumber: 7 },
    ],
  };
  const code = generateFactoryCode(model, indexOf(model));
  assert.match(code, /class AuthorFactory\(factory\.django\.DjangoModelFactory\):/);
  assert.match(code, /model = Author/);
  assert.match(code, /name = factory\.Faker\('sentence', nb_words=10\)/);
  assert.match(code, /email = factory\.Faker\('email'\)/);
  assert.match(code, /bio = factory\.Faker\('paragraph'\)/);
  assert.match(code, /active = factory\.Faker\('pybool'\)/);
});

test('CharField provider scales with max_length', () => {
  const model = {
    name: 'Tag',
    appName: 'blog',
    filePath: '/blog/models.py',
    lineNumber: 1,
    baseClasses: ['models.Model'],
    meta: {},
    fields: [
      { name: 'slug', type: 'CharField', args: 'max_length=15', isRelation: false, lineNumber: 2 },
      { name: 'title', type: 'CharField', args: 'max_length=60', isRelation: false, lineNumber: 3 },
      { name: 'summary', type: 'CharField', args: 'max_length=500', isRelation: false, lineNumber: 4 },
    ],
  };
  const code = generateFactoryCode(model, indexOf(model));
  assert.match(code, /slug = factory\.Faker\('word'\)/);
  assert.match(code, /title = factory\.Faker\('sentence', nb_words=4\)/);
  assert.match(code, /summary = factory\.Faker\('sentence', nb_words=10\)/);
});

test('DecimalField uses max_digits / decimal_places', () => {
  const model = {
    name: 'Product',
    appName: 'shop',
    filePath: '/shop/models.py',
    lineNumber: 1,
    baseClasses: ['models.Model'],
    meta: {},
    fields: [
      { name: 'price', type: 'DecimalField', args: 'max_digits=8, decimal_places=2', isRelation: false, lineNumber: 2 },
    ],
  };
  const code = generateFactoryCode(model, indexOf(model));
  assert.match(code, /price = factory\.Faker\('pydecimal', left_digits=6, right_digits=2\)/);
});

test('emits SubFactory + pulls related model into output', () => {
  const author = {
    name: 'Author',
    appName: 'blog',
    filePath: '/blog/models.py',
    lineNumber: 1,
    baseClasses: ['models.Model'],
    meta: {},
    fields: [
      { name: 'name', type: 'CharField', args: 'max_length=100', isRelation: false, lineNumber: 2 },
    ],
  };
  const book = {
    name: 'Book',
    appName: 'blog',
    filePath: '/blog/models.py',
    lineNumber: 6,
    baseClasses: ['models.Model'],
    meta: {},
    fields: [
      { name: 'title', type: 'CharField', args: 'max_length=200', isRelation: false, lineNumber: 7 },
      {
        name: 'author',
        type: 'ForeignKey',
        args: 'Author, on_delete=models.CASCADE',
        isRelation: true,
        relatedModel: 'Author',
        relationKind: 'ForeignKey',
        onDelete: 'CASCADE',
        lineNumber: 8,
      },
    ],
  };
  const code = generateFactoryCode(book, indexOf(author, book));
  assert.match(code, /class BookFactory/);
  assert.match(code, /class AuthorFactory/);
  assert.match(code, /author = factory\.SubFactory\(AuthorFactory\)/);
});

test('AutoField / BigAutoField are skipped', () => {
  const model = {
    name: 'Thing',
    appName: 'app',
    filePath: '/app/models.py',
    lineNumber: 1,
    baseClasses: ['models.Model'],
    meta: {},
    fields: [
      { name: 'id', type: 'BigAutoField', args: 'primary_key=True', isRelation: false, lineNumber: 2 },
      { name: 'name', type: 'CharField', args: 'max_length=10', isRelation: false, lineNumber: 3 },
    ],
  };
  const code = generateFactoryCode(model, indexOf(model));
  assert.doesNotMatch(code, /\bid = /);
  assert.match(code, /name = factory\.Faker/);
});

test('ManyToMany emits post_generation hook', () => {
  const tag = {
    name: 'Tag',
    appName: 'blog',
    filePath: '/blog/models.py',
    lineNumber: 1,
    baseClasses: ['models.Model'],
    meta: {},
    fields: [{ name: 'name', type: 'CharField', args: 'max_length=30', isRelation: false, lineNumber: 2 }],
  };
  const post = {
    name: 'Post',
    appName: 'blog',
    filePath: '/blog/models.py',
    lineNumber: 5,
    baseClasses: ['models.Model'],
    meta: {},
    fields: [
      {
        name: 'tags',
        type: 'ManyToManyField',
        args: 'Tag',
        isRelation: true,
        relatedModel: 'Tag',
        relationKind: 'ManyToManyField',
        lineNumber: 6,
      },
    ],
  };
  const code = generateFactoryCode(post, indexOf(tag, post));
  assert.match(code, /@factory\.post_generation/);
  assert.match(code, /self\.tags\.add\(item\)/);
});

test('choices= named constant uses Iterator over values with an import TODO', () => {
  const model = {
    name: 'Order',
    appName: 'shop',
    filePath: '/shop/models.py',
    lineNumber: 1,
    baseClasses: ['models.Model'],
    meta: {},
    fields: [
      { name: 'status', type: 'CharField', args: "max_length=20, choices=STATUS_CHOICES", isRelation: false, lineNumber: 2 },
    ],
  };
  const code = generateFactoryCode(model, indexOf(model));
  assert.match(code, /status = factory\.Iterator\(\[value for value, _label in STATUS_CHOICES\]\)/);
  assert.match(code, /TODO: import STATUS_CHOICES/);
});

test('choices= Kind.choices uses Kind.values', () => {
  const model = {
    name: 'Order',
    appName: 'shop',
    filePath: '/shop/models.py',
    lineNumber: 1,
    baseClasses: ['models.Model'],
    meta: {},
    fields: [
      { name: 'kind', type: 'CharField', args: "max_length=1, choices=Kind.choices, default=Kind.PHYSICAL", isRelation: false, lineNumber: 3 },
    ],
  };
  const code = generateFactoryCode(model, indexOf(model));
  assert.match(code, /kind = factory\.Iterator\(Kind\.values\)/);
  assert.doesNotMatch(code, /TODO: fill from Kind\.choices/);
  assert.match(code, /TODO: import Kind \(or <Model>\.Kind if it is nested\)/);
});

test('choices= inline pairs use the first element of each pair', () => {
  const model = {
    name: 'Order',
    appName: 'shop',
    filePath: '/shop/models.py',
    lineNumber: 1,
    baseClasses: ['models.Model'],
    meta: {},
    fields: [
      { name: 'size', type: 'CharField', args: 'max_length=1, choices=[("s", "Small"), ("l", "Large")]', isRelation: false, lineNumber: 4 },
    ],
  };
  const code = generateFactoryCode(model, indexOf(model));
  assert.match(code, /size = factory\.Iterator\(\["s", "l"\]\)/);
});

test('choices= call or grouped list keeps the Iterator TODO placeholder', () => {
  const model = {
    name: 'Order',
    appName: 'shop',
    filePath: '/shop/models.py',
    lineNumber: 1,
    baseClasses: ['models.Model'],
    meta: {},
    fields: [
      { name: 'status', type: 'CharField', args: "choices=get_status_choices()", isRelation: false, lineNumber: 2 },
      { name: 'media', type: 'CharField', args: 'choices=[("Audio", [("vinyl", "Vinyl"), ("cd", "CD")])]', isRelation: false, lineNumber: 3 },
    ],
  };
  const code = generateFactoryCode(model, indexOf(model));
  assert.match(code, /status = factory\.Iterator\(\[\.\.\.\]\)/);
  assert.match(code, /TODO: fill from get_status_choices/);
  assert.match(code, /media = factory\.Iterator\(\[\.\.\.\]\)/);
});

test('choices= expression that continues after the name or list keeps the placeholder', () => {
  const model = {
    name: 'Order',
    appName: 'shop',
    filePath: '/shop/models.py',
    lineNumber: 1,
    baseClasses: ['models.Model'],
    meta: {},
    fields: [
      { name: 'status', type: 'CharField', args: 'max_length=20, choices=STATUS_CHOICES + EXTRA_CHOICES', isRelation: false, lineNumber: 2 },
      { name: 'size', type: 'CharField', args: 'choices=[("s", "Small")] + OTHER, max_length=1', isRelation: false, lineNumber: 3 },
      { name: 'stage', type: 'CharField', args: 'choices=STAGE_CHOICES[:2]', isRelation: false, lineNumber: 4 },
      { name: 'kind', type: 'CharField', args: 'choices=Kind.choices , max_length=1', isRelation: false, lineNumber: 5 },
    ],
  };
  const code = generateFactoryCode(model, indexOf(model));
  assert.match(code, /status = factory\.Iterator\(\[\.\.\.\]\)/);
  assert.match(code, /size = factory\.Iterator\(\[\.\.\.\]\)/);
  assert.match(code, /stage = factory\.Iterator\(\[\.\.\.\]\)/);
  assert.doesNotMatch(code, /in STATUS_CHOICES\]/);
  assert.doesNotMatch(code, /in STAGE_CHOICES\]/);
  assert.doesNotMatch(code, /Iterator\(\["s"\]\)/);
  assert.match(code, /kind = factory\.Iterator\(Kind\.values\)/);
});

/** Shorthand for models that only need names and relations. */
function modelWith(name, ...relations) {
  return {
    name,
    appName: 'shop',
    filePath: '/shop/models.py',
    lineNumber: 1,
    baseClasses: ['models.Model'],
    meta: {},
    fields: relations.map(([field, relatedModel, args = 'on_delete=models.CASCADE']) => ({
      name: field,
      type: 'ForeignKey',
      args,
      isRelation: true,
      relatedModel,
      relationKind: 'ForeignKey',
      lineNumber: 2,
    })),
  };
}

const NULLABLE = 'null=True, on_delete=models.SET_NULL';

test('a related factory is defined before the factory that uses it', () => {
  const author = modelWith('Author');
  const book = modelWith('Book', ['author', 'Author']);
  const review = modelWith('Review', ['book', 'Book'], ['editor', 'Author']);
  const code = generateFactoryCode(review, indexOf(author, book, review));
  assert.deepEqual(
    [...code.matchAll(/^class (\w+)Factory/gm)].map((m) => m[1]),
    ['Author', 'Book', 'Review'],
  );
  assert.match(code, /book = factory\.SubFactory\(BookFactory\)/);
  assert.match(code, /editor = factory\.SubFactory\(AuthorFactory\)/);
});

test('a ForeignKey to self or to an unknown model is left as None', () => {
  const category = modelWith('Category', ['parent', 'self', NULLABLE]);
  const post = modelWith('Post', ['owner', 'settings.AUTH_USER_MODEL']);
  const index = indexOf(category, post);
  assert.match(generateFactoryCode(category, index), /parent = None {2}# TODO: .*Category/);
  assert.match(
    generateFactoryCode(post, index),
    /owner = None {2}# TODO: .*settings\.AUTH_USER_MODEL/,
  );
});

test('a loop between models is cut at the nullable ForeignKey', () => {
  const team = modelWith('Team', ['captain', 'Player', NULLABLE]);
  const player = modelWith('Player', ['team', 'Team']);
  const index = indexOf(team, player);
  assert.match(generateFactoryCode(team, index), /captain = None {2}# TODO/);
  const code = generateFactoryCode(player, index);
  assert.ok(code.indexOf('class TeamFactory') < code.indexOf('class PlayerFactory'));
  assert.match(code, /captain = None {2}# TODO/);
  assert.match(code, /team = factory\.SubFactory\(TeamFactory\)/);
});

test('a loop of required ForeignKeys never names a factory defined later', () => {
  const a = modelWith('Alpha', ['beta', 'Beta']);
  const b = modelWith('Beta', ['alpha', 'Alpha']);
  const code = generateFactoryCode(a, indexOf(a, b));
  assert.ok(code.indexOf('class BetaFactory') < code.indexOf('class AlphaFactory'));
  assert.match(code, /alpha = None {2}# TODO/);
  assert.match(code, /beta = factory\.SubFactory\(BetaFactory\)/);
});

test('a loop does not cut a second ForeignKey to a factory that is already written', () => {
  const a = modelWith('Alpha', ['beta', 'Beta'], ['other', 'Beta']);
  const b = modelWith('Beta', ['alpha', 'Alpha']);
  const code = generateFactoryCode(a, indexOf(a, b));
  assert.match(code, /beta = factory\.SubFactory\(BetaFactory\)/);
  assert.match(code, /other = factory\.SubFactory\(BetaFactory\)/);
});
