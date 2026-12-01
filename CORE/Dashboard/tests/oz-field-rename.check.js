// OZ-FIELD-RENAME check (static, source-text asserts; no browser).
// Owner 11-30 "with our theming": NOAH is shown to operators as "Field"
// (NAME-MAP row 'NOAH (rename) | Field | Capture what your devices see').
// Display text changes; every identifier stays.
//
//   node CORE/Dashboard/tests/oz-field-rename.check.js
//
// Checks (Dashboard tree only; the Go / Python / WorkflowBuilder pins live in
// CORE/API/tests/test_oz_field_rename.py because the nodetest sandbox mounts
// only CORE/Dashboard):
//   1) Sidebar label is 'Field - Capture' in js/product-names.js.
//   2) workers.js: no string literal shows 'NOAH' to the user. Comments are
//      ignored.
//   3) Visible copy reads Field: fleet card title + section heading.
//   4) Identifiers did not change: loadNoahFleet() and the element id
//      'noah-fleet-card' are still present.
//   5) The paid gate is still in workers.js (only text changed).

const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert');

const dashRoot = path.resolve(__dirname, '..');
const readDash = (rel) => fs.readFileSync(path.join(dashRoot, rel), 'utf8');

// 1) sidebar label
const dashNames = readDash('js/product-names.js');
assert.ok(
  /'capture-devices':\s*\{codename:\s*'Field',\s*label:\s*'Field - Capture'/.test(dashNames),
  "product-names.js: 'capture-devices' label must be 'Field - Capture'"
);

// 2) workers.js visible strings
const workers = readDash('js/workers.js');
const codeLines = workers
  .split('\n')
  .map((l) => l.replace(/\/\/.*$/, '')) // drop line comments (this file has no '//' inside literals that matter)
  .filter((l) => !/^\s*(\*|\/\*)/.test(l));
const literal = /(['"`])(?:(?!\1)[^\n])*\1/g;
const visibleNoah = [];
codeLines.forEach((line, i) => {
  let m;
  literal.lastIndex = 0;
  while ((m = literal.exec(line)) !== null) {
    if (/NOAH/.test(m[0])) visibleNoah.push(i + 1 + ': ' + m[0].slice(0, 80));
  }
});
assert.strictEqual(
  visibleNoah.length, 0,
  'workers.js still shows NOAH to users:\n' + visibleNoah.join('\n')
);

// 3) visible copy
assert.ok(workers.includes('Field idle-harvest fleet'), 'fleet card title must read "Field idle-harvest fleet"');
assert.ok(
  workers.includes('<h4 class="text-sm font-semibold">Field idle-harvest</h4>'),
  'section heading must read "Field idle-harvest"'
);

// 4) identifiers unchanged
assert.ok(/async function loadNoahFleet\(\)/.test(workers), 'loadNoahFleet() must keep its name');
assert.ok(workers.includes("'noah-fleet-card'"), "element id 'noah-fleet-card' must keep its name");

// 5) paid gate still present
assert.ok(workers.includes('isPaidEdition'), 'paid gate (isPaidEdition) must still be in workers.js');

console.log('oz-field-rename.check.js: 5 checks passed');
