import * as vscode from 'vscode';
import * as path from 'path';
import * as fs from 'fs';
import {
  ParsedApp,
  ParsedField,
  ParsedModel,
  RelationKind,
  WorkspaceIndex,
} from './types';

const RELATION_TYPES: RelationKind[] = [
  'ForeignKey',
  'ManyToManyField',
  'OneToOneField',
];

// django-mptt's Tree* fields are thin subclasses of Django's own relation
// fields — same `to`, same `on_delete`, same `related_name`. Mapping the name
// to its Django counterpart is the whole fix: every extractor below keeps
// working unchanged. Mirrors TREE_FIELD_ALIASES in cli/orm_lens/parser.py;
// the two must stay in step or the sidebar and the CLI disagree about a schema.
const TREE_FIELD_ALIASES: Record<string, RelationKind> = {
  TreeForeignKey: 'ForeignKey',
  TreeOneToOneField: 'OneToOneField',
  TreeManyToManyField: 'ManyToManyField',
  // django-sortedm2m: a ManyToManyField with an ordered through table.
  SortedManyToManyField: 'ManyToManyField',
  // django-modelcluster (Wagtail): subclasses of ForeignKey / ManyToManyField.
  ParentalKey: 'ForeignKey',
  ParentalManyToManyField: 'ManyToManyField',
  // django-annoying: a OneToOneField that creates the related row on first
  // access. Baserow ships its own field of the same name.
  AutoOneToOneField: 'OneToOneField',
};

const USER_BASE_MARKERS = new Set(['AbstractUser', 'AbstractBaseUser']);

/**
 * Return the workspace's Django User model, or ``undefined``.
 *
 * Heuristic mirrors the Python CLI's ``models.find_user_model``:
 * (1) first model whose bases include ``AbstractUser`` / ``AbstractBaseUser``,
 * (2) fall back to any model named ``User``, (3) otherwise ``undefined``.
 * Used to resolve ``settings.AUTH_USER_MODEL`` references so hover, ER
 * diagram, and inbound-relation lookups all land on the same target.
 */
export function findUserModel(index: WorkspaceIndex): ParsedModel | undefined {
  for (const app of index.apps) {
    for (const m of app.models) {
      for (const b of m.baseClasses) {
        const tail = b.split('.').pop() ?? '';
        if (USER_BASE_MARKERS.has(tail)) return m;
      }
    }
  }
  for (const app of index.apps) {
    for (const m of app.models) {
      if (m.name === 'User') return m;
    }
  }
  return undefined;
}

/**
 * Substitute ``settings.AUTH_USER_MODEL`` / bare ``AUTH_USER_MODEL`` with
 * the workspace's actual User model name; otherwise return the last dotted
 * segment (``"orders.Order"`` → ``"Order"``). Passes through ``undefined``.
 */
export function resolveRelatedTail(
  related: string | undefined,
  userModelName: string | undefined
): string | undefined {
  if (!related) return related;
  const tail = related.split('.').pop() ?? '';
  if (tail === 'AUTH_USER_MODEL' && userModelName) return userModelName;
  return tail;
}

// `(?:\s*\[[^\]]*\])?` — optional PEP-695 generic type parameter list
// introduced in Python 3.12, e.g. `class Container[T](models.Model):`.
// Only handles a single-line, non-nested bracket group.
/**
 * Bases that mark a class as a Django model on their name alone.
 *
 * This is only the seed. `resolveAndFilter` grows the set transitively, so a
 * project-local base under any other name — `TimeStamped`, `BaseModel`,
 * `Auditable` — still makes its subclasses models once the base itself is
 * recognised. Mirrors `_looks_like_model` in cli/orm_lens/parser.py.
 */
const NON_MODEL_TAIL =
  /^(ModelAdmin|ModelForm|ModelSerializer|ModelChoiceField|ModelMultipleChoiceField|Serializer|Form|Admin|View|ViewSet|Manager|QuerySet|Config|AppConfig|Response|Handler|Middleware|Backend|Command|ContextMixin|TemplateResponseMixin|\w*TestCase)$/;

const MODEL_ROOT_TAIL =
  /^(Model|AbstractModel|AbstractBaseModel|TimeStampedModel|PolymorphicModel|MPTTModel)$/;

export function looksLikeModel(
  baseClasses: string[],
  isWorkspaceDefined: (base: string) => boolean = () => false,
  isModelRoot: (base: string) => boolean = () => false
): boolean {
  // An excluded name only beats the Mixin / Abstract* guesses; it must not
  // beat a real model base such as models.Model.
  const excluded = baseClasses.some((b) => NON_MODEL_TAIL.test(b.split('.').pop() ?? ''));
  for (const b of baseClasses) {
    const tail = b.split('.').pop() ?? '';
    if (NON_MODEL_TAIL.test(tail)) return false;
    if (
      /models\.Model$/.test(b) ||
      MODEL_ROOT_TAIL.test(tail) ||
      isModelRoot(b)
    ) {
      return true;
    }
    // The name is only a guess for a base the scan cannot read. One defined in
    // the workspace is judged by its own bases.
    const guess = /^Abstract[A-Z]/.test(tail) || tail.endsWith('Mixin');
    if (guess && !excluded && !isWorkspaceDefined(b)) return true;
  }
  return false;
}

const CLASS_RE =
  /^class\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s*\[[^\]]*\])?\s*(?:\(([^)]*)\))?\s*:/;
const CLASS_START_RE =
  /^class\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s*\[[^\]]*\])?\s*\(/;

// A call in a base list, e.g. `ExportModelOperationsMixin("recipe")` — its
// result can't be resolved statically, so `readMultilineClass` drops the
// call and keeps the other bases (issue #335).
//
// The match starts at the beginning of the dotted word, not at whichever of
// its characters the scan happens to be on: unanchored, a long name was
// rescanned from each of its characters, so one replacement was quadratic in
// the length of the name. The group is what comes before the word's first
// letter (digits, dots); it is put back, as the unanchored pattern never
// removed it either.
const CALL_IN_BASES_RE = /(?<![\w.])((?:[^\WA-Za-z_]|\.)*)[A-Za-z_][\w.]*\s*\([^()]*\)/g;
// Each pass drops one level of nested calls and rescans the base list. Real
// base lists nest two or three deep; a header nested deeper than this is left
// alone instead of being rescanned once per level.
const MAX_CALL_NESTING = 64;

function readMultilineClass(
  lines: string[],
  startIdx: number
): { match: RegExpMatchArray; endIdx: number } | null {
  let buffer = lines[startIdx];
  let depth = 0;
  let sawOpen = false;
  for (let i = startIdx; i < lines.length; i++) {
    const src = i === startIdx ? lines[i] : lines[i].trimStart();
    for (const ch of src) {
      if (ch === '(') {
        depth++;
        sawOpen = true;
      } else if (ch === ')') depth--;
    }
    if (i > startIdx) buffer += ' ' + src;
    if (sawOpen && depth === 0) {
      const [head, ...restParts] = buffer.split('(');
      let rest = restParts.join('(');
      let pass = 0;
      for (; pass < MAX_CALL_NESTING; pass++) {
        // `Mixin("label")` in a base list is a call whose result can't be
        // resolved statically; drop it, keep the other bases. The loop
        // strips nested calls from the inside out, so
        // `Mixin(get_label("x"))` is dropped in two passes.
        const stripped = rest.replace(CALL_IN_BASES_RE, '$1');
        if (stripped === rest) break;
        rest = stripped;
      }
      // Every pass still found a call. If one is left, the base list is only
      // half reduced, and CLASS_RE would take a `):` inside it for the end of
      // the header and return the bases cut off mid-call. Unread is the
      // honest answer. `search` ignores the pattern's `g` flag and lastIndex.
      if (pass === MAX_CALL_NESTING && rest.search(CALL_IN_BASES_RE) !== -1) break;
      const m = (head + '(' + rest).match(CLASS_RE);
      if (m) return { match: m, endIdx: i };
      break;
    }
  }
  return null;
}

function detectClassIndent(lines: string[], classLineIdx: number): number {
  for (let i = classLineIdx + 1; i < Math.min(classLineIdx + 30, lines.length); i++) {
    const m = lines[i].match(/^([\t ]+)\S/);
    if (m) return m[1].length;
  }
  return 4;
}

// `models.Manager()`, `models.QuerySet()`, and functional `models.*Choices()`
// declare managers or choices enums, not columns. FIELD_RE matches any
// `models.<Name>(`, so skip these in the model body.
const NOT_A_FIELD_TYPES = new Set(['Manager', 'QuerySet', 'Choices', 'TextChoices', 'IntegerChoices']);

const BARE_FIELD_TYPES = [
  'CharField', 'TextField', 'SlugField', 'EmailField', 'URLField', 'UUIDField',
  'IntegerField', 'BigIntegerField', 'SmallIntegerField',
  'PositiveIntegerField', 'PositiveSmallIntegerField', 'PositiveBigIntegerField',
  'FloatField', 'DecimalField',
  'BooleanField', 'NullBooleanField',
  'DateTimeField', 'DateField', 'TimeField', 'DurationField',
  'JSONField', 'BinaryField',
  'GeneratedField',
  'ArrayField', 'HStoreField', 'SearchVectorField',
  'IntegerRangeField', 'BigIntegerRangeField', 'DecimalRangeField',
  'DateRangeField', 'DateTimeRangeField',
  'CICharField', 'CIEmailField', 'CITextField',
  'GeometryField', 'PointField', 'LineStringField', 'PolygonField',
  'MultiPointField', 'MultiLineStringField', 'MultiPolygonField',
  'GeometryCollectionField', 'RasterField',
  'FileField', 'ImageField', 'FilePathField',
  'GenericIPAddressField',
  'AutoField', 'BigAutoField', 'SmallAutoField',
  'ForeignKey', 'OneToOneField', 'ManyToManyField',
  'TaggableManager',
  'GenericForeignKey',
  'TreeForeignKey', 'TreeOneToOneField', 'TreeManyToManyField',
  // Field classes from common third-party packages (issue #377). They live
  // in site-packages, which the scanner never reads, so the name has to be
  // known here. Mirrors BARE_FIELD_TYPES in cli/orm_lens/parser.py.
  'I18nCharField', 'I18nTextField', // django-i18nfield
  'SortedManyToManyField', // django-sortedm2m
  'ParentalKey', 'ParentalManyToManyField', // django-modelcluster (Wagtail)
  'AutoOneToOneField', // django-annoying
  'PhoneNumberField', // django-phonenumber-field
  'CountryField', // django-countries
  'VectorField', 'HalfVectorField', 'SparseVectorField', // pgvector
  'ColorField', // django-colorfield
  'MultiSelectField', // django-multiselectfield
  'AutoSlugField', // django-autoslug, django-extensions
].join('|');

const BARE_FIELD_NAMES = new Set(BARE_FIELD_TYPES.split('|'));
// A base from `django.db.models` is a column type under any of these names.
const DJANGO_FIELD_MODULE = /^django\.(?:db|contrib\.gis\.db)\.models(?:\.|$)/;
const DJANGO_FIELD_TAIL = /(?:Field|ForeignKey)$/;
// Form and serializer fields share their names with the model ones.
const NOT_MODEL_FIELD_MODULE =
  /(?:^|\.)(?:forms|serializers|rest_framework|django_filters|filters|wtforms|marshmallow|graphene|import_export)(?:\.|$)/;
const FIELD_IMPORT_RE =
  /^from\s+(?:django\.db\.models(?:\.[\w.]+)?|django\.contrib\.postgres\.(?:fields(?:\.[\w.]+)?|search))\s+import\s+/;
const IMPORT_ALIAS_RE = /^([A-Za-z_]\w*)\s+as\s+([A-Za-z_]\w*)$/;
// The bare callee of a `name = cast(...)` assignment, read from the assignment
// RHS. A `#` inside a quoted annotation (e.g. `Annotated[str, "# x"]`) is not
// treated as a comment, while a `#` starting a real trailing comment still
// stops the scan — a `cast(...)` inside a comment is never matched.
// Deliberately does not match `typing.cast(...)` — a qualified call cannot be
// a field alias — so a real removal (`username = cast(Any, None)`) stays a
// removal even when a field class happens to be imported as `cast` elsewhere
// in the file. A linear scan replaces a regex because overlapping string
// alternatives (`"""..."""` vs. `"..."`) allow catastrophic backtracking on
// adjacent quotes, stalling the scan; the scanner consumes each quoted string
// through its first unescaped closing delimiter, atomically.
function findCastCallee(line: string): string | null {
  let i = 0;
  while (i < line.length) {
    const c = line[i];
    if (c === '#' || c === '\n') return null; // comment / end of line
    if (c === '"' || c === "'") {
      const q = c;
      const triple = line.startsWith(q + q + q, i);
      let j = i + (triple ? 3 : 1);
      while (j < line.length) {
        if (line[j] === '\\') {
          j += 2;
          continue;
        }
        if (triple ? line.startsWith(q + q + q, j) : line[j] === q) {
          j += triple ? 3 : 1;
          break;
        }
        j++;
      }
      i = j;
      continue;
    }
    if (c === '=') {
      const m = line
        .slice(i + 1)
        .match(/^\s*([A-Za-z_]\w*)\s*\([^()]*,\s*None\s*\)/);
      if (m) return m[1];
      i++;
      continue;
    }
    i++;
  }
  return null;
}

function linesInsideStrings(lines: string[]): Set<number> {
  const inside = new Set<number>();
  let quote = '';
  const quoteOrComment = /\\.|'''|"""|['"#]/g;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (quote) inside.add(i);
    for (const token of line.matchAll(quoteOrComment)) {
      const value = token[0];
      if (quote) {
        if (value === quote || (quote.length === 1 && value.startsWith(quote))) quote = '';
      } else if (value === '#') {
        break;
      } else if (!value.startsWith('\\')) {
        quote = value;
      }
    }
    if (quote.length === 1 && !line.endsWith('\\')) quote = '';
  }
  return inside;
}

function fieldImportAliases(lines: string[], insideStrings: Set<number>): Map<string, { type: string; line: number }> {
  const aliases = new Map<string, { type: string; line: number }>();
  for (let i = 0; i < lines.length; i++) {
    if (insideStrings.has(i)) continue;
    const line = lines[i];
    const match = line.match(FIELD_IMPORT_RE);
    if (!match) continue;
    let names = line.slice(match[0].length).split('#')[0].trim();
    if (names.startsWith('(')) {
      let j = i;
      while (!names.includes(')') && j + 1 < lines.length) {
        names += ' ' + lines[++j].split('#')[0];
      }
      names = names.slice(1).split(')')[0];
    }
    for (const name of names.split(',')) {
      const alias = name.trim().match(IMPORT_ALIAS_RE);
      if (alias && BARE_FIELD_NAMES.has(alias[1])) aliases.set(alias[2], { type: alias[1], line: i });
    }
  }
  return aliases;
}

function buildBodyRegexes(indent: number) {
  const w = `\\s{${indent}}`;
  // `(?:\\s*:[^=]+)?` — optional PEP-526 type annotation between the field
  // name and `=`, e.g. `jti: CharField[str] = models.CharField(...)`.
  // `[^=]+` is safe because `=` never appears inside a type expression
  // (subscripts, unions, dotted refs, and generics all use other punctuation).
  const ann = `(?:\\s*:[^=]+)?`;
  // `(?:[A-Za-z_][A-Za-z0-9_]*\\.)?` — optional single-identifier prefix on
  // the RHS. Covers aliased models module (`m.CharField`) and third-party
  // field packages (`jsonfield.JSONField`). Safe against false positives
  // because the type name is still restricted to the BARE_FIELD_TYPES
  // whitelist.
  const prefixOpt = `(?:[A-Za-z_][A-Za-z0-9_]*\\.)?`;
  return {
    FIELD_RE: new RegExp(
      `^${w}([a-zA-Z_][a-zA-Z0-9_]*)${ann}\\s*=\\s*models\\.([A-Za-z_][A-Za-z0-9_]*)\\s*\\(`
    ),
    BARE_FIELD_RE: new RegExp(
      `^${w}([a-zA-Z_][a-zA-Z0-9_]*)${ann}\\s*=\\s*${prefixOpt}(${BARE_FIELD_TYPES})\\s*\\(`
    ),
    ALIASED_FIELD_RE: new RegExp(
      `^${w}([a-zA-Z_][a-zA-Z0-9_]*)${ann}\\s*=\\s*([A-Za-z_][A-Za-z0-9_]*)\\s*\\(`
    ),
    // A call that may build a project's own field class. Only classes are of
    // interest, and managers are never columns.
    CUSTOM_FIELD_RE: new RegExp(
      `^${w}([a-zA-Z_][a-zA-Z0-9_]*)${ann}\\s*=\\s*((?:[A-Za-z_]\\w*\\.)*[A-Z]\\w*)(?<!Manager)(?<!QuerySet)\\s*\\(`
    ),
    // `name = deprecate_field(models.CharField(...))`: a function that takes
    // the field and gives it back.
    WRAPPED_FIELD_RE: new RegExp(
      `^${w}([a-zA-Z_][a-zA-Z0-9_]*)${ann}\\s*=\\s*(?:[A-Za-z_]\\w*\\.)*[a-z_]\\w*\\s*\\(`
    ),
    // `a = None`, chained `a = b = None` or `a = cast(Any, None)`;
    // group 1 holds the targets.
    REMOVED_RE: new RegExp(
      `^${w}([a-zA-Z_][a-zA-Z0-9_]*(?:\\s*=\\s*[a-zA-Z_][a-zA-Z0-9_]*)*)${ann}\\s*=\\s*(?:None|(?:typing\\.)?cast\\([^()]*,\\s*None\\))\\s*(?:#.*)?$`
    ),
    META_START_RE: new RegExp(`^${w}class\\s+(MPTT)?Meta\\s*(?:\\([^)]*\\))?\\s*:`),
    METHOD_RE: new RegExp(`^${w}(?:async\\s+)?def\\s+(\\w+)`),
    // For the body of `class Meta`, at its own indent.
    META_ITEM_RE: new RegExp(
      `^${w}([a-zA-Z_][a-zA-Z0-9_]*)${ann}\\s*=\\s*(.+?)\\s*(#.*)?$`
    ),
    META_BODY_RE: new RegExp(`^\\s{${indent},}`),
  };
}

function extractRelated(argsBlock: string): string | undefined {
  const stripped = argsBlock.trim();
  // (1) Look for an explicit `to=<value>` anywhere in the arg list so that
  // reordered kwargs like `ForeignKey(on_delete=CASCADE, to='User')` still
  // resolve. The legacy positional-first regex read `on_delete` as the target.
  const toKwarg = stripped.match(
    /\bto\s*=\s*(?:'([^']+)'|"([^"]+)"|([A-Za-z_][A-Za-z0-9_.]*))/
  );
  if (toKwarg) {
    const raw = toKwarg[1] || toKwarg[2] || toKwarg[3];
    if (raw) {
      if (raw === 'self') return 'self';
      return raw.replace(/^['"]|['"]$/g, '');
    }
  }
  // (2) Fallback: first positional arg. Negative lookahead `(?!\s*=)` on the
  // bare-name branch rejects kwargs — otherwise `on_delete=CASCADE, 'User'`
  // would return "on_delete".
  const firstArgMatch = stripped.match(
    /^(?:'([^']+)'|"([^"]+)"|([A-Za-z_][A-Za-z0-9_.]*)(?!\s*=))/
  );
  if (!firstArgMatch) return undefined;
  const raw = firstArgMatch[1] || firstArgMatch[2] || firstArgMatch[3];
  if (!raw) return undefined;
  if (raw === 'self') return 'self';
  return raw.replace(/^['"]|['"]$/g, '');
}

function extractOnDelete(
  argsBlock: string,
  positional = true
): string | undefined {
  const m = argsBlock.match(
    /on_delete\s*=\s*(?:models\.)?([A-Z][A-Z_]+)/
  );
  if (m) return m[1];
  if (argsBlock.match(/on_delete\s*=\s*(?:models\.)?SET\s*\(/)) return 'SET';
  if (!positional) return undefined;
  // ForeignKey(to, on_delete, ...): the second positional argument is
  // on_delete, and Django's own contrib apps pass it that way. Not for
  // ManyToManyField, whose second positional is related_name.
  const p = argsBlock.match(
    /^\s*[^,=()[\]]+,\s*(?:[\w.]+\.)?([A-Z][A-Z_]*)\s*(?:[,)]|$)/
  );
  if (p) return p[1];
  if (/^\s*[^,=()[\]]+,\s*(?:[\w.]+\.)?SET\s*\(/.test(argsBlock)) return 'SET';
  return undefined;
}

/** True when the call passes `on_delete`, by keyword or in positional slot 1.
 * Presence is separate from readability: `on_delete=policies["x"]` is present
 * even though `extractOnDelete` cannot name it. */
function hasOnDeleteArg(argsBlock: string, positional = true): boolean {
  if (/\bon_delete\s*=/.test(argsBlock)) return true;
  if (!positional) return false;
  // Split on top-level commas, dropping comments but keeping quoted text.
  const parts = [''];
  let depth = 0;
  let quote = '';
  for (let k = 0; k < argsBlock.length; ) {
    const ch = argsBlock[k];
    let step = 1;
    if (quote) {
      if (ch === '\\') step = 2;
      else if (argsBlock.startsWith(quote, k)) {
        step = quote.length;
        quote = '';
      }
    } else if (ch === "'" || ch === '"') {
      quote = argsBlock.startsWith(ch.repeat(3), k) ? ch.repeat(3) : ch;
      step = quote.length;
    } else if (ch === '#') {
      const eol = argsBlock.indexOf('\n', k);
      k = eol === -1 ? argsBlock.length : eol;
      continue;
    } else if ('([{'.includes(ch)) {
      depth++;
    } else if (')]}'.includes(ch)) {
      depth--;
    } else if (ch === ',' && depth === 0) {
      parts.push('');
      k++;
      continue;
    }
    parts[parts.length - 1] += argsBlock.slice(k, k + step);
    k += step;
  }
  const positionalArgs = parts.filter(
    (part) => part.trim() && !/^\s*(?:\*|\w+\s*=(?!=))/.test(part)
  );
  return positionalArgs.length >= 2;
}

function extractRelatedName(argsBlock: string): string | undefined {
  const m = argsBlock.match(
    /related_name\s*=\s*(?:'([^']+)'|"([^"]+)")/
  );
  return m ? m[1] || m[2] : undefined;
}

function extractThroughModel(argsBlock: string): string | undefined {
  const m = argsBlock.match(
    /\bthrough\s*=\s*(?:'([^']+)'|"([^"]+)"|([A-Za-z_][A-Za-z0-9_.]*))/
  );
  return m ? m[1] || m[2] || m[3] : undefined;
}

function readBalancedArgs(lines: string[], startIdx: number): {
  argsBlock: string;
  endIdx: number;
} {
  const openIdx = lines[startIdx].indexOf('(');
  if (openIdx === -1) return { argsBlock: '', endIdx: startIdx };

  let depth = 1;
  let quote = '';
  const parts: string[] = [];
  for (let i = startIdx; i < lines.length; i++) {
    const src = i === startIdx ? lines[i].slice(openIdx + 1) : lines[i];
    let k = 0;
    while (k < src.length) {
      const ch = src[k];
      if (quote) {
        if (ch === '\\') {
          k += 2;
          continue;
        }
        if (src.startsWith(quote, k)) {
          k += quote.length;
          quote = '';
          continue;
        }
      } else if (ch === '#') {
        break;
      } else if (ch === "'" || ch === '"') {
        const triple = ch.repeat(3);
        quote = src.startsWith(triple, k) ? triple : ch;
        k += quote.length;
        continue;
      } else if (ch === '(') {
        depth++;
      } else if (ch === ')') {
        depth--;
        if (depth === 0) {
          parts.push(src.slice(0, k + 1));
          return { argsBlock: parts.join(''), endIdx: i };
        }
      }
      k++;
    }
    // A single-quoted string can continue only via an escaped newline.
    if (quote.length === 1 && k <= src.length) quote = '';
    parts.push(src, '\n');
  }
  return { argsBlock: parts.join(''), endIdx: lines.length - 1 };
}

/** A first argument that is a field constructor: `models.CharField(`, `ArrayField(`. */
const WRAPPED_ARG_RE = /^(?:[A-Za-z_]\w*\.)*(?=[A-Z])\w*(?:Field|ForeignKey)\s*\(/;

/**
 * `name = func(models.CharField(...), ...)` as `name = models.CharField(...)`,
 * with the index of the last source line. Only the first argument is read, and
 * the caller still has to recognise it as a field.
 * Mirrors `_unwrap_field_call` in cli/orm_lens/parser.py.
 */
function unwrapFieldCall(
  lines: string[],
  idx: number,
  wrapper: RegExp,
  indent: number
): { source: string[]; endIdx: number } | undefined {
  const match = lines[idx].match(wrapper);
  if (!match) return undefined;
  const { argsBlock, endIdx } = readBalancedArgs(lines, idx);
  const inner = argsBlock.replace(/^(?:\s*#[^\n]*\n)*\s*/, '');
  if (!WRAPPED_ARG_RE.test(inner)) return undefined;
  return { source: `${' '.repeat(indent)}${match[1]} = ${inner}`.split('\n'), endIdx };
}

/**
 * Is the indented statement at `lines[idx]` still at module level? Every
 * enclosing header must be a block (`if`, `try`, `with`), as in django-oscar's
 * `if not is_model_registered(...):`. Inside a `def` or `class` it is a local.
 * Mirrors `_encloses_only_blocks` in cli/orm_lens/parser.py.
 */
function enclosesOnlyBlocks(lines: string[], idx: number, indent: number): boolean {
  let want = indent;
  for (let k = idx - 1; k >= 0 && want > 0; k--) {
    const text = lines[k].trimStart();
    const cur = lines[k].length - text.length;
    // `):` closes a header that starts further up.
    if (!text || '#)]}'.includes(text[0]) || cur >= want) continue;
    if (/^(?:def|async def|class) /.test(text)) return false;
    want = cur;
  }
  return true;
}

/** The field `name = type(inner)` declares, with its relation data. */
function buildField(name: string, type: string, inner: string, lineNumber: number): ParsedField {
  const relationKind =
    type === 'TaggableManager'
      ? 'ManyToManyField'
      : TREE_FIELD_ALIASES[type] ??
        (RELATION_TYPES.includes(type as RelationKind) ? (type as RelationKind) : undefined);
  const field: ParsedField = {
    name,
    type,
    args: inner.trim(),
    isRelation: relationKind !== undefined,
    lineNumber,
  };
  if (relationKind === undefined) return field;
  field.relationKind = relationKind;
  field.relatedModel = type === 'TaggableManager' ? 'taggit.Tag' : extractRelated(inner);
  const positionalOnDelete = relationKind !== 'ManyToManyField';
  const onDelete =
    extractOnDelete(inner, positionalOnDelete) ||
    (type === 'ParentalKey' && !hasOnDeleteArg(inner, positionalOnDelete) ? 'CASCADE' : undefined);
  if (onDelete) field.onDelete = onDelete;
  const relatedName = extractRelatedName(inner);
  if (relatedName) field.relatedName = relatedName;
  if (relationKind === 'ManyToManyField') {
    const throughModel = extractThroughModel(inner);
    if (throughModel) field.throughModel = throughModel;
    else if (type === 'TaggableManager') field.throughModel = 'taggit.TaggedItem';
  }
  return field;
}

/** Calls in a class body that may build a project's own field class. */
const customFields = new WeakMap<ParsedModel, ParsedField[]>();

const polymorphicBases = new WeakMap<ParsedModel, ReadonlySet<string>>();

/** Column names set in `class MPTTMeta`; null when the value is not a name. */
const mpttNames = new WeakMap<ParsedModel, ReadonlyMap<string, string | null>>();

const MPTT_FIELD_DEFAULTS = new Map([
  ['left_attr', 'lft'],
  ['right_attr', 'rght'],
  ['tree_id_attr', 'tree_id'],
  ['level_attr', 'level'],
]);

/** Tree columns django-mptt adds. Mirrors `_django_mptt_fields` in the CLI. */
function mpttFields(names: ReadonlyMap<string, string | null>): ParsedField[] {
  const out: ParsedField[] = [];
  for (const [option, fallback] of MPTT_FIELD_DEFAULTS) {
    const name = names.has(option) ? names.get(option) : fallback;
    if (!name) continue;
    const args = option === 'tree_id_attr' ? 'editable=False, db_index=True' : 'editable=False';
    out.push(djangoField(name, 'PositiveIntegerField', args, 'MPTTModel'));
  }
  return out;
}

function isPolymorphicImport(base: string, imports: Map<string, ImportTarget>): boolean {
  const [head, ...tail] = base.split('.');
  const target = imports.get(head);
  if (!target) return false;
  const qualified = [target.module, target.name, ...tail].filter(Boolean).join('.');
  return qualified === 'polymorphic.models.PolymorphicModel';
}

/**
 * Pass 1 only: collect every class definition (name, bases, fields, Meta).
 *
 * No model recognition, no abstract filtering, no inheritance. Callers combine
 * the result with definitions from other files before calling
 * `resolveAndFilter`, so a base declared in another module is still found.
 * Mirrors `_collect_defs` in cli/orm_lens/parser.py.
 */
export function collectDefs(filePath: string, content: string): ParsedModel[] {
  // Strip leading BOM (U+FEFF) — Windows editors (Notepad, VS Code with
  // certain settings) save UTF-8 files with a byte-order mark. Without this
  // the first line becomes "﻿class Foo..." and CLASS_RE fails to match.
  if (content.charCodeAt(0) === 0xfeff) {
    content = content.slice(1);
  }
  // Expand tab characters to 4 spaces so the `\s{indent}` prefix in
  // FIELD_RE / BARE_FIELD_RE / META_ITEM_RE matches tab-indented code too.
  // A single `\t` is 1 char but visually 4 columns — without expansion,
  // tab-indented models used to have zero fields detected.
  const lines = content
    .split(/\r?\n/)
    .map((l) => l.replace(/\t/g, '    '));
  const insideStrings = linesInsideStrings(lines);
  const fieldAliases = fieldImportAliases(lines, insideStrings);
  const imports = content.includes('polymorphic')
    ? parseImports(lines.map((line, i) => insideStrings.has(i) ? '' : line).join('\n'))
    : undefined;
  const models: ParsedModel[] = [];
  const parent = path.basename(path.dirname(filePath));
  const appName =
    parent === 'models' ? path.basename(path.dirname(path.dirname(filePath))) : parent || 'app';

  let i = 0;
  while (i < lines.length) {
    if (insideStrings.has(i)) {
      i++;
      continue;
    }
    const line = lines[i];
    const classIndent = line.length - line.trimStart().length;
    let classMatch = line.trimStart().match(CLASS_RE);
    if (classMatch && classIndent && !enclosesOnlyBlocks(lines, i, classIndent)) {
      i++;
      continue;
    }
    let classHeaderEnd = i;
    if (!classMatch && CLASS_START_RE.test(line)) {
      const joined = readMultilineClass(lines, i);
      if (joined) {
        classMatch = joined.match;
        classHeaderEnd = joined.endIdx;
      }
    }
    if (!classMatch) {
      i++;
      continue;
    }
    const modelName = classMatch[1];
    // A class without bases is never a model, but it is the project's own:
    // subclasses of `class UrlMixin:` must not be taken for models.
    const baseClasses = (classMatch[2] ?? '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);

    const model: ParsedModel = {
      name: modelName,
      appName,
      filePath,
      lineNumber: i,
      fields: [],
      inheritedFields: [],
      meta: {},
      baseClasses,
    };

    if (imports) {
      const bases = baseClasses.filter((base) => isPolymorphicImport(base, imports));
      if (bases.length) polymorphicBases.set(model, new Set(bases));
    }

    const indent = detectClassIndent(lines, classHeaderEnd);
    const {
      FIELD_RE,
      BARE_FIELD_RE,
      ALIASED_FIELD_RE,
      REMOVED_RE,
      CUSTOM_FIELD_RE,
      WRAPPED_FIELD_RE,
      META_START_RE,
      METHOD_RE,
    } = buildBodyRegexes(indent);

    let j = classHeaderEnd + 1;
    while (j < lines.length) {
      if (insideStrings.has(j)) {
        j++;
        continue;
      }
      let innerLine = lines[j];
      // An indented class ends where the source dedents back out of it.
      // A comment or the end of a multi-line value is not a dedent.
      const text = innerLine.trimStart();
      if (classIndent && text && !'#)]}'.includes(text[0]) && innerLine.length - text.length <= classIndent) {
        break;
      }
      if (/^class\s+/.test(innerLine) && !/^\s+class/.test(innerLine)) {
        break;
      }
      // A column-0 function, block or decorator ends the class too, as in the
      // Python parser (#226), so its body is not read as class attributes.
      if (COLUMN0_STATEMENT_RE.test(innerLine)) {
        break;
      }
      if (innerLine.trim().length === 0) {
        j++;
        continue;
      }

      const metaStart = innerLine.match(META_START_RE);
      if (metaStart) {
        // Deeper than `class Meta`, even if the next line is not: an inline or
        // empty Meta has no body of its own.
        const { META_ITEM_RE, META_BODY_RE } = buildBodyRegexes(
          Math.max(detectClassIndent(lines, j), indent + 1)
        );
        let k = j + 1;
        while (k < lines.length) {
          if (insideStrings.has(k)) {
            k++;
            continue;
          }
          const metaLine = lines[k];
          if (metaLine.length && !META_BODY_RE.test(metaLine) && metaLine.trim().length > 0) break;
          const m = metaLine.match(META_ITEM_RE);
          if (m && !metaStart[1]) {
            model.meta[m[1]] = m[2].trim();
          } else if (m && MPTT_FIELD_DEFAULTS.has(m[1])) {
            const name = m[2].trim().match(/^(["'])(\w+)\1$/)?.[2] ?? null;
            mpttNames.set(model, new Map([...(mpttNames.get(model) ?? []), [m[1], name]]));
          }
          k++;
        }
        j = k;
        continue;
      }

      // A method or property of that name hides an inherited field too.
      const method = innerLine.match(METHOD_RE);
      if (method) (model.removedFields ??= []).push(method[1]);

      const removed = innerLine.match(REMOVED_RE);
      if (removed) {
        // `name = None` drops a field inherited from an abstract base. But a
        // `cast(...)` whose callee is a field class imported under that name
        // (`from django.db.models import CharField as cast`) is an aliased
        // field declaration, not a removal — let the alias branch parse it.
        const castCallee = findCastCallee(innerLine);
        // Only a field alias bound before this assignment can make the call a
        // declaration; an import after the class is not in scope yet (#497).
        const castAlias = castCallee ? fieldAliases.get(castCallee) : undefined;
        if (!castCallee || !castAlias || castAlias.line > j) {
          const names = removed[1].split(/\s*=\s*/);
          (model.removedFields ??= []).push(...names);
          const calls = customFields.get(model);
          if (calls) customFields.set(model, calls.filter((c) => !names.includes(c.name)));
          j++;
          continue;
        }
        // `cast` is a field class imported as an alias and bound before this
        // assignment, so the line declares a field, not a removal. The
        // single-target alias branch below cannot parse a chained assignment
        // (`a = b = cast(...)`), so record each chained target as a declared
        // field of the aliased type.
        const chainedTargets = removed[1].split(/\s*=\s*/);
        if (chainedTargets.length > 1) {
          const { argsBlock, endIdx } = readBalancedArgs(lines, j);
          const argsInner = argsBlock.slice(0, -1);
          const fieldType = castAlias.type;
          if (NOT_A_FIELD_TYPES.has(fieldType)) {
            j = endIdx + 1;
            continue;
          }
          const baseField = buildField(chainedTargets[0], fieldType, argsInner, j);
          model.fields.push(baseField);
          for (let t = 1; t < chainedTargets.length; t++) {
            model.fields.push({ ...baseField, name: chainedTargets[t] });
          }
          j = endIdx + 1;
          continue;
        }
      }

      const aliasMatch = fieldAliases.size ? innerLine.match(ALIASED_FIELD_RE) : null;
      const aliasedType = aliasMatch && fieldAliases.get(aliasMatch[2])?.type;
      const unwrapped = aliasedType ? undefined : unwrapFieldCall(lines, j, WRAPPED_FIELD_RE, indent);
      const [source, at] = unwrapped ? [unwrapped.source, 0] : [lines, j];
      if (unwrapped) innerLine = source[0];
      const fieldMatch = aliasedType
        ? aliasMatch
        : innerLine.match(FIELD_RE) ?? innerLine.match(BARE_FIELD_RE);
      if (fieldMatch) {
        const fieldName = fieldMatch[1];
        const fieldType = aliasedType || fieldMatch[2];
        const args = readBalancedArgs(source, at);
        const argsBlock = args.argsBlock;
        const endIdx = unwrapped?.endIdx ?? args.endIdx;
        if (NOT_A_FIELD_TYPES.has(fieldType)) {
          j = endIdx + 1;
          continue;
        }
        model.fields.push(buildField(fieldName, fieldType, argsBlock.slice(0, -1), j));
        j = endIdx + 1;
        continue;
      }

      const custom = innerLine.match(CUSTOM_FIELD_RE);
      if (custom) {
        const call: ParsedField = {
          name: custom[1],
          type: custom[2],
          args: readBalancedArgs(source, at).argsBlock.slice(0, -1).trim(),
          isRelation: false,
          lineNumber: j,
        };
        customFields.set(model, [...(customFields.get(model) ?? []), call]);
      }

      j++;
    }

    models.push(model);
    i = j;
  }

  return models;
}

/** Django drops a model with `Meta.abstract = True` — it has no table. */
function isAbstract(model: ParsedModel): boolean {
  return ['True', '1', 'true'].includes((model.meta.abstract ?? '').trim());
}

/** Mirrors `_COLUMN0_STATEMENT_RE` in cli/orm_lens/parser.py. */
const COLUMN0_STATEMENT_RE =
  /^(?:(?:if|elif|while|for|try|with|async\s+(?:def|for|with)|def)\b|(?:else|except|finally)\b|@)/;

const djangoField = (name: string, type: string, args: string, inheritedFrom: string): ParsedField => ({
  name,
  type,
  args,
  isRelation: false,
  lineNumber: 0,
  inheritedFrom,
});

const authM2m = (name: string, target: string): ParsedField => ({
  name,
  type: 'ManyToManyField',
  args: `"${target}", blank=True, related_name="user_set", related_query_name="user"`,
  isRelation: true,
  relatedModel: target,
  relationKind: 'ManyToManyField',
  relatedName: 'user_set',
  lineNumber: 0,
  inheritedFrom: 'PermissionsMixin',
});

const POLYMORPHIC_CTYPE: ParsedField = {
  name: 'polymorphic_ctype',
  type: 'ForeignKey',
  args: '"contenttypes.ContentType", null=True, editable=False, ' +
    'on_delete=models.CASCADE, related_name="polymorphic_%(app_label)s.%(class)s_set+"',
  isRelation: true,
  lineNumber: 0,
  relatedModel: 'contenttypes.ContentType',
  relationKind: 'ForeignKey',
  relatedName: 'polymorphic_%(app_label)s.%(class)s_set+',
  onDelete: 'CASCADE',
  inheritedFrom: 'PolymorphicModel',
};

const ABSTRACT_BASE_USER = [
  djangoField('password', 'CharField', 'max_length=128', 'AbstractBaseUser'),
  djangoField('last_login', 'DateTimeField', 'blank=True, null=True', 'AbstractBaseUser'),
];
const PERMISSIONS_MIXIN = [
  djangoField('is_superuser', 'BooleanField', 'default=False', 'PermissionsMixin'),
  authM2m('groups', 'auth.Group'),
  authM2m('user_permissions', 'auth.Permission'),
];

/**
 * Fields of Django's auth and session abstract bases, which live in
 * site-packages where a workspace scan never looks. `is_active` on
 * `AbstractBaseUser` is a plain class attribute, not a field.
 * `TimeStampedModel` declares `created` and `modified` in both
 * django-extensions and django-model-utils. A workspace class of the same name
 * wins. Mirrors
 * `DJANGO_ABSTRACT_BASES` in cli/orm_lens/parser.py.
 */
const DJANGO_ABSTRACT_BASES = new Map<string, readonly ParsedField[]>([
  [
    'TimeStampedModel',
    [
      djangoField('created', 'DateTimeField', 'auto_now_add=True', 'TimeStampedModel'),
      djangoField('modified', 'DateTimeField', 'auto_now=True', 'TimeStampedModel'),
    ],
  ],
  ['AbstractBaseUser', ABSTRACT_BASE_USER],
  [
    'AbstractBaseSession',
    [
      djangoField('session_key', 'CharField', 'max_length=40, primary_key=True', 'AbstractBaseSession'),
      djangoField('session_data', 'TextField', '', 'AbstractBaseSession'),
      djangoField('expire_date', 'DateTimeField', 'db_index=True', 'AbstractBaseSession'),
    ],
  ],
  ['PermissionsMixin', PERMISSIONS_MIXIN],
  [
    'AbstractUser',
    [
      ...ABSTRACT_BASE_USER,
      ...PERMISSIONS_MIXIN,
      djangoField('username', 'CharField', 'max_length=150, unique=True', 'AbstractUser'),
      djangoField('first_name', 'CharField', 'max_length=150, blank=True', 'AbstractUser'),
      djangoField('last_name', 'CharField', 'max_length=150, blank=True', 'AbstractUser'),
      djangoField('email', 'EmailField', 'blank=True', 'AbstractUser'),
      djangoField('is_staff', 'BooleanField', 'default=False', 'AbstractUser'),
      djangoField('is_active', 'BooleanField', 'default=True', 'AbstractUser'),
      djangoField('date_joined', 'DateTimeField', 'default=timezone.now', 'AbstractUser'),
    ],
  ],
]);

const TREE_NODE_PARENT: ParsedField = {
  name: 'parent',
  type: 'ForeignKey',
  args: '"self", blank=True, null=True, on_delete=models.CASCADE, related_name="children"',
  isRelation: true,
  lineNumber: 0,
  relatedModel: 'self',
  relationKind: 'ForeignKey',
  relatedName: 'children',
  onDelete: 'CASCADE',
  inheritedFrom: 'TreeNode',
};

/**
 * Model bases from packages the scan never reads, with the columns they add.
 * Mirrors `_THIRD_PARTY_MODEL_ROOTS` and `_THIRD_PARTY_BASE_FIELDS` in
 * cli/orm_lens/parser.py.
 */
const THIRD_PARTY_BASES = new Map<string, readonly ParsedField[]>([
  ['solo.models.SingletonModel', []],
  ['taggit.models.ItemBase', []],
  ['taggit.models.TaggedItemBase', []],
  ['taggit.models.GenericTaggedItemBase', []],
  [
    'taggit.models.TagBase',
    [
      djangoField('name', 'CharField', 'max_length=100, unique=True', 'TagBase'),
      djangoField('slug', 'SlugField', 'max_length=100, unique=True, allow_unicode=True', 'TagBase'),
    ],
  ],
  ['tree_queries.models.TreeNode', [TREE_NODE_PARENT]],
  ['treebeard.al_tree.AL_Node', []],
  [
    'treebeard.mp_tree.MP_Node',
    [
      djangoField('path', 'CharField', 'max_length=255, unique=True', 'MP_Node'),
      djangoField('depth', 'PositiveIntegerField', '', 'MP_Node'),
      djangoField('numchild', 'PositiveIntegerField', 'default=0', 'MP_Node'),
    ],
  ],
  [
    'treebeard.ns_tree.NS_Node',
    ['lft', 'rgt', 'tree_id', 'depth'].map((name) =>
      djangoField(name, 'PositiveIntegerField', 'db_index=True', 'NS_Node')
    ),
  ],
  [
    'django_softdelete.models.SoftDeleteModel',
    [
      djangoField('deleted_at', 'DateTimeField', 'blank=True, null=True', 'SoftDeleteModel'),
      djangoField('restored_at', 'DateTimeField', 'blank=True, null=True', 'SoftDeleteModel'),
      djangoField('transaction_id', 'UUIDField', 'blank=True, null=True', 'SoftDeleteModel'),
    ],
  ],
  [
    'rest_framework_api_key.models.AbstractAPIKey',
    [
      djangoField('id', 'CharField', 'max_length=150, unique=True, primary_key=True, editable=False', 'AbstractAPIKey'),
      djangoField('prefix', 'CharField', 'max_length=8, unique=True, editable=False', 'AbstractAPIKey'),
      djangoField('hashed_key', 'CharField', 'max_length=150, editable=False', 'AbstractAPIKey'),
      djangoField('created', 'DateTimeField', 'auto_now_add=True, db_index=True', 'AbstractAPIKey'),
      djangoField('name', 'CharField', 'max_length=50, blank=False, default=None', 'AbstractAPIKey'),
      djangoField('revoked', 'BooleanField', 'blank=True, default=False', 'AbstractAPIKey'),
      djangoField('expiry_date', 'DateTimeField', 'blank=True, null=True', 'AbstractAPIKey'),
    ],
  ],
]);

const identity = (m: ParsedModel) => `${m.filePath}\0${m.name}`;

/**
 * Which of several same-named classes a base means: the one in the model's own
 * directory, then in its package, then in its app, then the first. Mirrors
 * `_pick_base` in cli/orm_lens/parser.py.
 */
function pickBase(candidates: ParsedModel[], model: ParsedModel): ParsedModel | undefined {
  if (candidates.length < 2) return candidates[0];
  const packageDir = (file: string) => {
    const dir = path.dirname(file);
    return path.basename(dir) === 'models' ? path.dirname(dir) : dir;
  };
  for (const dirOf of [path.dirname, packageDir, (file: string) => appDirFor(file).dir]) {
    const here = dirOf(model.filePath);
    const near = candidates.find((c) => dirOf(c.filePath) === here);
    if (near) return near;
  }
  return candidates[0];
}

/** A class whose whole base chain is the project's own and reaches no model. */
function isPlainClass(
  model: ParsedModel,
  finder: ModuleFinder | undefined,
  seen: ReadonlySet<ParsedModel> = new Set()
): boolean {
  if (seen.has(model)) return true;
  return model.baseClasses.every((base) => {
    if (base === 'object') return true;
    const parent = finder?.resolve(model.filePath, base);
    return Boolean(parent && isPlainClass(parent, finder, new Set([...seen, model])));
  });
}

/**
 * Fields `model` inherits from its **abstract** bases, parent-first.
 *
 * Only abstract bases contribute. A concrete base is multi-table inheritance,
 * where the parent keeps its own table and the child gains a `parent_ptr`
 * rather than copies of the columns — counting those as the child's own would
 * invent columns no migration will ever create.
 *
 * Bases are walked in declaration order and the first declaration of a name
 * wins, which is the direction Python's MRO resolves for the single-
 * inheritance chains this actually matters for. A parent's own field, or its
 * `name = None`, hides that name from the parent's ancestors. `stack` breaks
 * cycles in malformed source instead of recursing forever.
 *
 * Mirrors `_abstract_bases_fields` in cli/orm_lens/parser.py.
 */
function abstractBasesFields(
  model: ParsedModel,
  byName: Map<string, ParsedModel[]>,
  finder?: ModuleFinder,
  stack: readonly string[] = [],
  treeNames: ReadonlyMap<string, string | null> = new Map()
): ParsedField[] {
  const out: ParsedField[] = [];
  // django-mptt fills in options from bases after reading the child's own.
  const names = new Map([...(mpttNames.get(model) ?? []), ...treeNames]);
  const taken = new Set<string>();
  const hiddenByMixins = new Set<string>();
  for (const base of model.baseClasses) {
    const tail = base.split('.').pop() ?? '';
    // Follow the import first: two apps can each have an abstract `Base`.
    const found = finder?.resolve(model.filePath, base);
    const modelRoot = found ? null : finder?.modelRoot(model.filePath, base);
    const external =
      modelRoot === 'mptt.models.MPTTModel' ? mpttFields(names) : THIRD_PARTY_BASES.get(modelRoot ?? '');
    const parent = found ?? (modelRoot ? undefined : pickBase(byName.get(tail) ?? [], model));
    if (parent && stack.includes(identity(parent))) continue;
    let contributed: ParsedField[];
    if (
      modelRoot === 'polymorphic.models.PolymorphicModel' ||
      (polymorphicBases.get(model)?.has(base) && parent?.filePath !== model.filePath)
    ) {
      contributed = [{ ...POLYMORPHIC_CTYPE }];
    } else if (external) {
      contributed = external
        .filter((f) => f.inheritedFrom !== 'TagBase' || !hiddenByMixins.has(f.name))
        .map((f) => ({ ...f }));
    } else if (!parent) {
      // `TimeStampedModel as Stamp`: the fields go by its real name.
      const name = modelRoot?.split('.').pop() ?? tail;
      contributed = (DJANGO_ABSTRACT_BASES.get(name) ?? []).map((f) => ({ ...f }));
    } else if (parent === model || !isAbstract(parent)) {
      // A plain base listed first can hide a TagBase field (`slug = None`).
      if (parent !== model && parent.removedFields && isPlainClass(parent, finder)) {
        for (const name of parent.removedFields) hiddenByMixins.add(name);
      }
      continue;
    } else {
      const hidden = new Set([...parent.fields.map((f) => f.name), ...(parent.removedFields ?? [])]);
      contributed = [
        ...abstractBasesFields(parent, byName, finder, [...stack, identity(model)], names).filter(
          (f) => !hidden.has(f.name)
        ),
        ...parent.fields.map((f) => ({
          ...f,
          inheritedFrom: f.inheritedFrom ?? parent.name,
        })),
      ];
    }
    for (const f of contributed) {
      if (taken.has(f.name)) continue;
      taken.add(f.name);
      out.push(f);
    }
  }
  return out;
}

/**
 * Populate `inheritedFields` on every def, in place.
 *
 * Runs before the abstract classes are dropped — they are the only source of
 * inherited fields, so the merge has to happen while they are still present. A
 * field the class declares itself shadows the inherited one of the same name,
 * exactly as an override does in Django.
 */
function attachInheritedFields(allDefs: ParsedModel[], finder?: ModuleFinder): void {
  // Only for bases whose import leads nowhere.
  const byName = new Map<string, ParsedModel[]>();
  for (const m of allDefs) {
    const named = byName.get(m.name);
    if (named) named.push(m);
    else byName.set(m.name, [m]);
  }
  for (const m of allDefs) {
    const own = new Set([...m.fields.map((f) => f.name), ...(m.removedFields ?? [])]);
    m.inheritedFields = abstractBasesFields(m, byName, finder).filter((f) => !own.has(f.name));
  }
}

/**
 * Whether the base chain of an abstract class reaches a model root or a base
 * outside the workspace. openwisp's `Config` gets to `TimeStampedEditableModel`
 * in site-packages through `Meta.abstract` classes whose names say nothing;
 * `abstract = True` does. Mirrors `_has_model_ancestry` in the CLI.
 */
function mayBeModel(
  model: ParsedModel,
  parentsOf: (m: ParsedModel, base: string) => ParsedModel[],
  seen: ReadonlySet<ParsedModel> = new Set()
): boolean {
  if (seen.has(model)) return false;
  const next = new Set(seen).add(model);
  return model.baseClasses.some((base) => {
    if (base === 'object') return false;
    const tail = base.split('.').pop() ?? '';
    if (/models\.Model$/.test(base) || MODEL_ROOT_TAIL.test(tail)) return true;
    const parents = parentsOf(model, base);
    if (parents.length) return parents.some((p) => mayBeModel(p, parentsOf, next));
    return !NON_MODEL_TAIL.test(tail);
  });
}

/**
 * Pass 2: transitive model recognition, then the abstract drop.
 *
 * `allDefs` may be one file's definitions (`parseModelsFile`) or the union of
 * every file in a scan (`scanWorkspace`). Recognition matches each base's tail
 * name against whatever definitions are present, so a base class defined in
 * another file is found when the union is passed.
 *
 * The loop runs to a **fixed point** rather than in source order. Order-
 * dependent recognition misses `class Post(TimeStamped)` written above its
 * base, which is ordinary once the base is imported rather than declared
 * locally. Mirrors `_resolve_and_filter` in cli/orm_lens/parser.py; the
 * two must stay in step or the sidebar and the CLI disagree about a schema.
 */
export function resolveAndFilter(allDefs: ParsedModel[], finder?: ModuleFinder): ParsedModel[] {
  attachInheritedFields(allDefs, finder);
  // Classes are told apart by file and name, so `class Book(TestCase)` is not a
  // model because some other file has a `Book` that is (#379).
  const byName = new Map<string, ParsedModel[]>();
  for (const m of allDefs) byName.set(m.name, [...(byName.get(m.name) ?? []), m]);
  // The import decides which class a base is. When it leads nowhere, a class
  // in the same file wins, then every class of that name counts.
  const parentsOf = (m: ParsedModel, base: string): ParsedModel[] => {
    const found = finder?.resolve(m.filePath, base);
    if (found) return [found];
    const named = (byName.get(base.split('.').pop() ?? '') ?? []).filter((d) => d !== m);
    const local = base.includes('.') ? [] : named.filter((d) => d.filePath === m.filePath);
    return local.length ? local : named;
  };
  const isModel = new Set(
    allDefs
      .filter(
        (m) =>
          looksLikeModel(
            m.baseClasses,
            (b) =>
              finder
                ? finder.resolve(m.filePath, b) !== null
                : parentsOf(m, b).some((p) => p.filePath === m.filePath),
            (b) => Boolean(finder?.modelRoot(m.filePath, b))
          ) ||
          polymorphicBases.has(m) ||
          m.baseClasses.some((b) =>
            parentsOf(m, b).some((p) => isAbstract(p) && mayBeModel(p, parentsOf))
          )
      )
      .map(identity)
  );
  let changed = true;
  while (changed) {
    changed = false;
    for (const m of allDefs) {
      if (isModel.has(identity(m))) continue;
      if (m.baseClasses.some((b) => parentsOf(m, b).some((p) => isModel.has(identity(p))))) {
        isModel.add(identity(m));
        changed = true;
      }
    }
  }
  return allDefs.filter(
    (m) =>
      m.baseClasses.length > 0 &&
      !(m.baseClasses.length === 1 && m.baseClasses[0] === 'object') &&
      isModel.has(identity(m)) &&
      !isAbstract(m)
  );
}

/**
 * Parse a single models.py-style file. Returns 0..N Django model classes.
 *
 * Resolution here is scoped to this one file's definitions. Use
 * `scanWorkspace` when bases may live in another parsed module (a shared
 * abstract base imported from elsewhere in the project) — it collects
 * definitions across every file first and resolves the union once.
 */
export function parseModelsFile(filePath: string, content: string): ParsedModel[] {
  const defs = collectDefs(filePath, content);
  const only = path.resolve(filePath);
  const finder = moduleFinder([path.dirname(only)], (_, file) => file !== only);
  finder.add(only, defs, content);
  resolveCustomFields(defs, finder);
  return resolveAndFilter(defs, finder);
}

function isAppDir(dir: string): boolean {
  try {
    if (fs.statSync(path.join(dir, 'migrations')).isDirectory()) return true;
  } catch {
    // No migrations directory; apps.py is the other Django app marker.
  }
  return fs.existsSync(path.join(dir, 'apps.py'));
}

function modelsParent(fsPath: string): string | null {
  let current = path.dirname(fsPath);
  for (;;) {
    if (path.basename(current) === 'models') return path.dirname(current);
    const up = path.dirname(current);
    // Stop at the first directory that is not a package. Another folder named
    // models/ higher in the tree must not merge unrelated apps.
    if (up === current || !fs.existsSync(path.join(current, '__init__.py'))) return null;
    current = up;
  }
}

function appDirFor(fsPath: string): { dir: string; name: string } {
  const parent = path.dirname(fsPath);
  const start = path.basename(parent) === 'models' ? path.dirname(parent) : parent;
  // Match the CLI's _app_dir_for: prefer an app marker found walking up, but
  // fall back to the directory above the enclosing models/ package so nested
  // modules stay with their siblings even without apps.py or migrations/.
  const fallback = modelsParent(fsPath) ?? start;
  let current = start;
  while (!isAppDir(current)) {
    const up = path.dirname(current);
    if (up === current || !fs.existsSync(path.join(up, '__init__.py'))) {
      return { dir: fallback, name: path.basename(fallback) };
    }
    current = up;
  }
  return { dir: current, name: path.basename(current) };
}

// Convert a "**/name/**" style glob prefix/segment into a simple test.
// We only need enough coverage for the default exclude patterns
// (**/migrations/**, **/venv/**, **/node_modules/**, etc.) — anything more
// exotic falls back to matching the raw pattern as a substring.
export function excludeMatcher(patterns: string[]): (relPosix: string) => boolean {
  const segments = patterns
    .map((p) => {
      const m = p.match(/^\*\*\/([^/*]+)\/\*\*$/);
      return m ? m[1] : null;
    })
    .filter((s): s is string => !!s);
  const raw = patterns.filter((p) => !/^\*\*\/([^/*]+)\/\*\*$/.test(p));
  // Wildcard patterns match like Python's fnmatch, which the CLI applies to
  // the same setting, so `**/*_test.py` excludes the same files on both sides.
  const globs = raw.filter((p) => /[*?[]/.test(p)).map(fnmatchRegex);
  const plain = raw.filter((p) => !/[*?[]/.test(p));
  return (rel: string) => {
    const parts = rel.split('/');
    for (const seg of segments) if (parts.includes(seg)) return true;
    for (const g of globs) if (g.test(rel)) return true;
    for (const r of plain) if (rel.includes(r)) return true;
    return false;
  };
}

/** Python `fnmatch.translate`: `*` spans `/`, `[!x]` negates a class. */
function fnmatchRegex(pattern: string): RegExp {
  let out = '';
  for (let i = 0; i < pattern.length; i++) {
    const c = pattern[i];
    if (c === '*') out += '.*';
    else if (c === '?') out += '.';
    else if (c === '[') {
      const end = pattern.indexOf(']', i + 2);
      if (end === -1) {
        out += '\\[';
        continue;
      }
      let body = pattern.slice(i + 1, end).replace(/\\/g, '\\\\');
      if (body.startsWith('!')) body = '^' + body.slice(1);
      else if (body.startsWith('^')) body = '\\' + body;
      out += `[${body}]`;
      i = end;
    } else out += c.replace(/[.+^${}()|\\\]]/g, '\\$&');
  }
  return new RegExp(`^${out}$`, 's');
}

/**
 * Files that declare models but are not named `models.py`.
 *
 * Pluggable Django frameworks keep their abstract bases in
 * `abstract_models.py` and leave `models.py` holding only the concrete
 * subclasses — django-oscar does this in all 14 of its apps. Without reading
 * these, oscar's models parse as classes with no fields between them: found,
 * but empty, which reads as a schema that lost its columns. Mirrors
 * MODEL_SOURCE_FILES in cli/orm_lens/parser.py.
 */
const MODEL_SOURCE_FILES = new Set(['models.py', 'abstract_models.py']);

// Walk a directory synchronously collecting every models.py and models/*.py.
// Used as a fallback when vscode.workspace.findFiles returns no results
// (workspace file index cold, or platform-specific glob quirks that
// silently drop root-level models.py — the recurring "opened the Django
// app folder as the workspace root, extension shows empty" report).
function walkForModels(root: string, isExcluded: (rel: string) => boolean): string[] {
  const results: string[] = [];
  const stack: string[] = [root];
  while (stack.length) {
    const dir = stack.pop()!;
    let entries: fs.Dirent[];
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      continue;
    }
    for (const entry of entries) {
      const full = path.join(dir, entry.name);
      const rel = path.relative(root, full).split(path.sep).join('/');
      if (isExcluded(rel)) continue;
      if (entry.isDirectory()) {
        if (entry.name.startsWith('.')) continue;
        stack.push(full);
        continue;
      }
      if (!entry.isFile()) continue;
      if (entry.name === '__init__.py') continue;
      if (MODEL_SOURCE_FILES.has(entry.name)) {
        results.push(full);
        continue;
      }
      // Any module below a models/ folder is a model source, not just its
      // direct children: PostHog keeps models in models/team/team.py. Include
      // the root's own name so a workspace opened at models/ keeps its files.
      const relParts = rel.split('/').filter(Boolean);
      const dirParts = [path.basename(root), ...relParts.slice(0, -1)];
      if (dirParts.includes('models') && entry.name.endsWith('.py')) {
        results.push(full);
      }
    }
  }
  return results;
}

const FROM_IMPORT_RE =
  /^[ \t]*from[ \t]+(\.+[\w.]*|[\w.]+)[ \t]+import[ \t]+(?:\(([^)]*)\)|([^\n]*))/gm;
const IMPORT_RE = /^[ \t]*import[ \t]+([^\n]+)/gm;

// How many re-exports a base may sit behind (`core/db/__init__.py` doing
// `from .bases import SoftDeletable` is one). Bounds a malformed import cycle
// rather than any real project.
const MAX_IMPORT_HOPS = 5;

type ImportTarget = { module: string; name: string | null };

/**
 * Map each name a module binds by import to the module (and name) it came
 * from. Mirrors `_parse_imports` in cli/orm_lens/parser.py.
 */
export function parseImports(content: string): Map<string, ImportTarget> {
  const out = new Map<string, ImportTarget>();
  const put = (alias: string, t: ImportTarget) => {
    if (!out.has(alias)) out.set(alias, t);
  };
  for (const m of content.matchAll(FROM_IMPORT_RE)) {
    const names = m[2] ?? m[3] ?? '';
    for (const raw of names.split(',')) {
      const item = raw.split('#')[0].trim().replace(/\\$/, '').trim();
      const parts = item.split(/\s+/).filter(Boolean);
      if (!parts.length || parts[0] === '*') continue;
      const alias = parts.length === 3 && parts[1] === 'as' ? parts[2] : parts[0];
      put(alias, { module: m[1], name: parts[0] });
    }
  }
  for (const m of content.matchAll(IMPORT_RE)) {
    for (const raw of m[1].split('#')[0].split(',')) {
      const parts = raw.trim().split(/\s+/).filter(Boolean);
      if (!parts.length) continue;
      if (parts.length === 3 && parts[1] === 'as') {
        put(parts[2], { module: parts[0], name: null });
      } else {
        const head = parts[0].split('.')[0];
        put(head, { module: head, name: null });
      }
    }
  }
  return out;
}

function joinModule(module: string, name: string): string {
  return module.endsWith('.') ? module + name : `${module}.${name}`;
}

function isInside(dir: string, root: string): boolean {
  const rel = path.relative(root, dir);
  return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel));
}

/** Candidate files for `module` imported from `fromFile`. Mirrors `_module_files`. */
function moduleFiles(module: string, fromFile: string, root: string): string[] {
  const dots = module.length - module.replace(/^\.+/, '').length;
  const parts = module.slice(dots).split('.').filter(Boolean);
  const here = path.dirname(path.resolve(fromFile));
  const bases: string[] = [];
  if (dots) {
    let b = here;
    for (let k = 1; k < dots; k++) b = path.dirname(b);
    bases.push(b);
  } else {
    for (let b = here; ; b = path.dirname(b)) {
      bases.push(b);
      if (path.dirname(b) === b) break;
    }
  }
  const out: string[] = [];
  for (const b of bases) {
    if (!isInside(b, root)) break;
    const target = path.join(b, ...parts);
    if (parts.length) out.push(target + '.py');
    out.push(path.join(target, '__init__.py'));
  }
  return out;
}

/** `content` with the lines inside strings blanked: an import shown in a docstring binds nothing. */
function withoutStrings(content: string): string {
  if (!content.includes('"""') && !content.includes("'''")) return content;
  const lines = content.split(/\r?\n/);
  const inside = linesInsideStrings(lines);
  return lines.map((line, i) => (inside.has(i) ? '' : line)).join('\n');
}

/** `Benefit = get_model("offer", "Benefit")` at module level. Mirrors `_GET_MODEL_RE`. */
const GET_MODEL_RE =
  /^(\w+)[ \t]*=[ \t]*(?:[\w.]+\.)?get_model\(\s*(["'])(\w+)\2\s*,\s*(["'])(\w+)\4\s*,?\s*\)/gm;
const APP_LABEL_RE = /^[ \t]+label[ \t]*(?::[^=\n]+)?=[ \t]*(["'])(\w+)\1/gm;
const STAR_IMPORT_RE = /^[ \t]*from[ \t]+(\.+[\w.]*|[\w.]+)[ \t]+import[ \t]+\*/gm;
const MODEL_ROOT =
  /^(?:django\.db\.models(?:\.base)?|(?:model_utils|polymorphic|mptt)\.models)\.(?:Model|AbstractModel|AbstractBaseModel|TimeStampedModel|PolymorphicModel|MPTTModel)$/;

type ModuleFinder = ReturnType<typeof moduleFinder>;

/** Finds class definitions by following a file's imports. Each module is read once. */
function moduleFinder(
  roots: string[],
  isExcluded: (relPosix: string, file: string) => boolean = () => false
) {
  const resolvedRoots = roots.map((r) => path.resolve(r));
  const rootOf = (file: string) =>
    resolvedRoots
      .filter((r) => isInside(path.dirname(file), r))
      .sort((a, b) => b.length - a.length)[0];
  type Entry = {
    defs: Map<string, ParsedModel>;
    imports: Map<string, ImportTarget>;
    modelRefs: Map<string, string>;
  };
  const loaded = new Map<string, Entry | null>();
  const byLabel = new Map<string, ParsedModel>();
  const appLabels = new Map<string, string>();

  /** The app's label: the one `apps.py` sets, or the directory name. */
  const appLabel = (file: string): string => {
    const { dir, name } = appDirFor(file);
    let label = appLabels.get(dir);
    if (label === undefined) {
      let config = '';
      try {
        config = fs.readFileSync(path.join(dir, 'apps.py'), 'utf-8');
      } catch {
        // No apps.py.
      }
      // With two different labels it is not clear which config is in use.
      const set = new Set(Array.from(config.matchAll(APP_LABEL_RE), (m) => m[2]));
      label = set.size === 1 ? [...set][0] : name;
      appLabels.set(dir, label);
    }
    return label;
  };

  const add = (file: string, found: ParsedModel[], content: string): Entry => {
    const defs = new Map<string, ParsedModel>();
    for (const d of found) if (!defs.has(d.name)) defs.set(d.name, d);
    const modelRefs = new Map<string, string>();
    for (const m of content.matchAll(GET_MODEL_RE)) modelRefs.set(m[1], `${m[3]}.${m[5].toLowerCase()}`);
    const entry = { defs, imports: parseImports(withoutStrings(content)), modelRefs };
    loaded.set(file, entry);
    return entry;
  };

  const load = (file: string, root: string): Entry | null => {
    if (loaded.has(file)) return loaded.get(file)!;
    loaded.set(file, null);
    const rel = path.relative(root, file).split(path.sep).join('/');
    if (rel.startsWith('..') || isExcluded(rel, file)) return null;
    let content: string;
    try {
      // A directory or a missing file throws here (EISDIR / ENOENT).
      content = fs.readFileSync(file, 'utf-8');
    } catch {
      return null;
    }
    try {
      return add(file, collectDefs(file, content), content);
    } catch {
      return null;
    }
  };

  /** The module and name `base` is imported from, or null for a local name. */
  const imported = (entry: Entry, base: string): { module: string; name: string } | null => {
    const qual = base.split('.');
    const name = qual.pop()!;
    const head = entry.imports.get(qual[0] ?? name);
    if (!qual.length) return head?.name ? { module: head.module, name: head.name } : null;
    let module = qual[0];
    if (head) module = head.name === null ? head.module : joinModule(head.module, head.name);
    for (const part of qual.slice(1)) module = joinModule(module, part);
    return { module, name };
  };

  const find = (file: string, base: string, root: string, hops: number): ParsedModel | null => {
    const entry = load(file, root);
    if (!entry || hops > MAX_IMPORT_HOPS) return null;
    const own = entry.defs.get(base);
    if (own) return own;
    const ref = entry.modelRefs.get(base);
    if (ref) return byLabel.get(ref) ?? null;
    const target = imported(entry, base);
    if (!target) return null;
    for (const candidate of moduleFiles(target.module, file, root)) {
      const found = find(candidate, target.name, root, hops + 1);
      if (found) return found;
    }
    return null;
  };

  const rootName = (file: string, base: string, root: string, hops: number): string | null => {
    const entry = load(file, root);
    if (!entry || hops > MAX_IMPORT_HOPS || entry.defs.has(base)) return null;
    const target = imported(entry, base);
    if (!target) return null;
    const qualified = `${target.module}.${target.name}`;
    if (THIRD_PARTY_BASES.has(qualified) || MODEL_ROOT.test(qualified)) return qualified;
    for (const candidate of moduleFiles(target.module, file, root)) {
      const found = rootName(candidate, target.name, root, hops + 1);
      if (found) return found;
    }
    return null;
  };

  // Every base is asked about several times during one scan.
  const cached = <T>(search: (file: string, base: string, root: string, hops: number) => T | null) => {
    const answers = new Map<string, T | null>();
    const ask = (filePath: string, base: string): T | null => {
      const file = path.resolve(filePath);
      const key = `${file}\0${base}`;
      let answer = answers.get(key);
      if (answer === undefined) {
        const root = rootOf(file);
        answer = root ? search(file, base, root, 0) : null;
        answers.set(key, answer);
      }
      return answer;
    };
    return { ask, clear: () => answers.clear() };
  };
  const classes = cached(find);

  /** Lets `Benefit = get_model("offer", "Benefit")` resolve to one of `models`. */
  const indexModels = (models: ParsedModel[]): void => {
    for (const m of models) {
      if (isAbstract(m)) continue;
      const own = m.meta.app_label?.match(/^(["'])(\w+)\1$/)?.[2];
      const label = `${own ?? appLabel(m.filePath)}.${m.name.toLowerCase()}`;
      if (!byLabel.has(label)) byLabel.set(label, m);
    }
    classes.clear();
  };

  return {
    rootOf,
    add,
    load,
    find,
    indexModels,
    /** The workspace class `base` means in `filePath`. */
    resolve: classes.ask,
    /** `module.Name` of the Django or third-party model `base` means. */
    modelRoot: cached(rootName).ask,
  };
}

/**
 * Turn calls of the project's own field classes into fields: `tax =
 * NormalizedDecimalField(...)` is a `DecimalField` when that class inherits
 * from one. Names that lead nowhere are dropped. Mirrors
 * `_resolve_custom_fields` in cli/orm_lens/parser.py.
 */
function resolveCustomFields(allDefs: ParsedModel[], finder: ModuleFinder): void {
  const types = new Map<string, string | undefined>();
  const fieldType = (file: string, callee: string, root: string): string | undefined => {
    const key = `${file}\0${callee}`;
    if (types.has(key)) return types.get(key);
    // Set first, so a class that inherits from itself ends the walk.
    types.set(key, undefined);
    const type = resolveType(file, callee, root);
    types.set(key, type);
    return type;
  };
  const resolveType = (file: string, callee: string, root: string): string | undefined => {
    const cls = finder.find(file, callee, root, 0);
    if (cls) {
      for (const base of cls.baseClasses) {
        const type = fieldType(path.resolve(cls.filePath), base, root);
        if (type) return type;
      }
      return undefined;
    }
    const qual = callee.split('.');
    let name = qual.pop()!;
    const target = finder.load(file, root)?.imports.get(qual[0] ?? name);
    let module = target?.module ?? '';
    if (target && qual.length) {
      for (const part of [...(target.name ? [target.name] : []), ...qual.slice(1)]) {
        module = joinModule(module, part);
      }
    } else if (target?.name) {
      name = target.name;
    }
    if (module) {
      // A project module may only pass the name on: `core/types.py` with
      // `from django.forms import CharField`.
      for (const candidate of moduleFiles(module, file, root)) {
        if (finder.load(candidate, root)?.imports.has(name)) return fieldType(candidate, name, root);
      }
    }
    if (NOT_MODEL_FIELD_MODULE.test(module)) return undefined;
    const known =
      BARE_FIELD_NAMES.has(name) ||
      (DJANGO_FIELD_MODULE.test(module) && DJANGO_FIELD_TAIL.test(name));
    return known ? name : undefined;
  };
  for (const model of allDefs) {
    const calls = customFields.get(model);
    if (!calls) continue;
    customFields.delete(model);
    const file = path.resolve(model.filePath);
    const root = finder.rootOf(file);
    if (!root) continue;
    const declared = new Set(model.fields.map((f) => f.name));
    for (const call of calls) {
      const type = declared.has(call.name) ? undefined : fieldType(file, call.type, root);
      if (!type) continue;
      declared.add(call.name);
      model.fields.push(buildField(call.name, type, call.args, call.lineNumber));
    }
    model.fields.sort((x, y) => x.lineNumber - y.lineNumber);
  }
}

/**
 * Definitions of base classes that live outside the scanned model files.
 *
 * The scan reads `models.py`-style files only, so `class Person(MyBase)` with
 * `MyBase` in `core/base.py` had nothing to resolve against and `Person`
 * vanished (issue #135). This follows the subclass's own imports to the file
 * defining each unknown base — through re-exports and relative imports — and
 * returns those classes so `resolveAndFilter` sees the whole chain. Only
 * classes something inherits from are pulled. Mirrors `_pull_imported_bases`
 * in cli/orm_lens/parser.py.
 */
export function pullImportedBases(
  allDefs: ParsedModel[],
  roots: string[],
  isExcluded: (relPosix: string) => boolean = () => false,
  finder = moduleFinder(roots, isExcluded)
): ParsedModel[] {
  // The same class name can live in several apps, so a class is known by its
  // file too.
  const known = new Set(allDefs.map((m) => `${path.resolve(m.filePath)}\0${m.name}`));
  const queue = [...allDefs];
  const pulled: ParsedModel[] = [];
  while (queue.length) {
    const model = queue.pop()!;
    for (const base of model.baseClasses) {
      const found = finder.resolve(model.filePath, base);
      if (!found || known.has(identity(found))) continue;
      known.add(identity(found));
      pulled.push(found);
      queue.push(found);
    }
  }
  return pulled;
}

/**
 * Classes of the modules a models file star-imports. `offer/models.py` runs
 * `from .benefits import *`, so Django registers the models `benefits.py`
 * defines too. Mirrors `_pull_star_imported_defs` in cli/orm_lens/parser.py.
 */
function pullStarImports(
  sources: ReadonlyMap<string, string>,
  allDefs: ParsedModel[],
  finder: ModuleFinder
): ParsedModel[] {
  const known = new Set(allDefs.map((m) => `${path.resolve(m.filePath)}\0${m.name}`));
  const pulled: ParsedModel[] = [];
  for (const [filePath, content] of sources) {
    const file = path.resolve(filePath);
    const root = finder.rootOf(file);
    if (!root) continue;
    for (const star of withoutStrings(content).matchAll(STAR_IMPORT_RE)) {
      for (const candidate of moduleFiles(star[1], file, root)) {
        const entry = finder.load(candidate, root);
        if (!entry) continue;
        for (const found of entry.defs.values()) {
          if (known.has(identity(found))) continue;
          known.add(identity(found));
          pulled.push(found);
        }
        break;
      }
    }
  }
  return pulled;
}

export async function scanWorkspace(
  excludeGlobs: string[]
): Promise<WorkspaceIndex> {
  const excludePattern = `{${excludeGlobs.join(',')}}`;
  const folders = vscode.workspace.workspaceFolders ?? [];

  // Primary path: ask VS Code's file index. Fast when it's warm, honours
  // user files.exclude, works for multi-root workspaces.
  const results = await Promise.all(
    folders.flatMap((folder) => {
      const patterns = [
        '**/{models,abstract_models}.py',
        '{models,abstract_models}.py',
        '**/models/*.py',
        '**/models/**/*.py',
      ];
      // RelativePattern matches below its base. A workspace opened at the
      // models/ folder has no "models" segment under it, so nested modules
      // also need a plain recursive query.
      if (path.basename(folder.uri.fsPath) === 'models') {
        patterns.push('**/*.py');
      }
      return patterns.map((pattern) =>
        vscode.workspace.findFiles(
          new vscode.RelativePattern(folder, pattern),
          excludePattern
        )
      );
    })
  );
  const seen = new Set<string>();
  const uris: vscode.Uri[] = [];
  for (const batch of results) {
    for (const u of batch) {
      if (u.fsPath.endsWith('__init__.py')) continue;
      if (seen.has(u.fsPath)) continue;
      seen.add(u.fsPath);
      uris.push(u);
    }
  }

  // Fallback: walk each workspace folder directly. Triggered when the file
  // index is empty (cold start via `onStartupFinished`, or the `**/models.py`
  // glob silently missed root-level files on this platform). We only pay the
  // cost when the primary path found nothing, so this is a no-op in the
  // common warm-cache case.
  if (uris.length === 0 && folders.length > 0) {
    const isExcluded = excludeMatcher(excludeGlobs);
    for (const folder of folders) {
      if (folder.uri.scheme !== 'file') continue;
      const found = walkForModels(folder.uri.fsPath, isExcluded);
      for (const p of found) {
        if (seen.has(p)) continue;
        seen.add(p);
        uris.push(vscode.Uri.file(p));
      }
    }
  }
  const appMap = new Map<string, ParsedApp>();

  // Two passes over the workspace, not one per file. Resolving each file in
  // isolation cannot see a base declared in another module, so a project with
  // its abstract bases in `core/models.py` — the usual place to put them —
  // lost every model that inherits from one. Collect every definition first,
  // resolve the union once, then group what survives by app.
  const roots = folders.filter((f) => f.uri.scheme === 'file').map((f) => f.uri.fsPath);
  const isExcluded = excludeMatcher(excludeGlobs);
  const finder = moduleFinder(roots, isExcluded);
  const sources = new Map<string, string>();
  const allDefs: ParsedModel[] = [];
  for (const uri of uris) {
    let content: string;
    try {
      const bytes = await vscode.workspace.fs.readFile(uri);
      content = Buffer.from(bytes).toString('utf-8');
    } catch (err) {
      continue;
    }
    try {
      const defs = collectDefs(uri.fsPath, content);
      allDefs.push(...defs);
      finder.add(path.resolve(uri.fsPath), defs, content);
      sources.set(uri.fsPath, content);
    } catch (err) {
      console.error(`orm-lens: parser error in ${uri.fsPath}`, err);
    }
  }
  allDefs.push(...pullStarImports(sources, allDefs, finder));
  finder.indexModels(allDefs);
  allDefs.push(...pullImportedBases(allDefs, roots, isExcluded, finder));
  // A base found through an ordinary import can be a `get_model` target.
  finder.indexModels(allDefs);
  resolveCustomFields(allDefs, finder);

  for (const model of resolveAndFilter(allDefs, finder)) {
    const { dir: appDir, name: appName } = appDirFor(model.filePath);
    let app = appMap.get(appDir);
    if (!app) {
      app = { name: appName, path: appDir, models: [] };
      appMap.set(appDir, app);
    }
    app.models.push(model);
  }

  const apps = Array.from(appMap.values()).sort((a, b) =>
    a.name.localeCompare(b.name)
  );
  return { apps, scannedAt: Date.now() };
}
