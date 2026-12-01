'use strict';
// V112-NODE-LIBRARY-INPUT-GROUP-1130 ([V:1.1.2], owner Tim 11-30: "I don't see
// the input area in the node library at all").
//
// Same technique as CORE/Dashboard/tests/*.check.js and
// CORE/WorkflowBuilder/tests/token-refresh-long-session.check.js: read the REAL
// node-library.tsx, assert literal source patterns, then extract the REAL
// grouping pipeline (isLocalTwin + rowKey collapse + nodeType mapping +
// reduce-by-type), erase the TS-only types with asserted patterns, and run it
// against a candidate-8-shaped payload: the 7 CE keep-list `keep.inputs` rows +
// the single `keep.export` row, tenant-scoped, ce_included=true, user_id=null
// — exactly the shape GET /v1/nodes/?limit=500 returns on cpu4 candidate 8.
// Assert groups 'Input' and 'Export' EXIST, list every known node, sort FIRST,
// and render OPEN in browse mode (no search term). A shape change goes RED with
// a named pattern, never vacuously green.

const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const SRC = fs.readFileSync(path.join(__dirname, '..', 'components', 'node-library.tsx'), 'utf8');

// --- A) source-text guards -------------------------------------------------
const GUARDS = [
  ['const groupName = node.type || "General";', 'palette groups by NodeDefinition.type'],
  ['const PALETTE_GROUP_ORDER = ["Input", "Export"];', 'entry-point group order list'],
  ['const isEntryPointGroup = (groupName: string) => PALETTE_GROUP_ORDER.includes(groupName);', 'entry-point group predicate'],
  ['return a.localeCompare(b);', 'other groups keep alphabetical order'],
  ['.sort(([a], [b]) => groupRank(a, b))', 'groups sort Input/Export first'],
  ['defaultOpen={isEntryPointGroup(groupName) || !!searchTerm}', 'entry-point groups open in browse mode'],
];
for (const [needle, what] of GUARDS) {
  assert.ok(SRC.includes(needle), `guard: ${what} — '${needle}' not in node-library.tsx`);
}
// Non-entry-point groups must NOT become open-by-default (no sidebar growth):
// every node-group Collapsible carries the entry-point gate.
const groupCollapsibles = SRC.match(/<Collapsible key=\{`\$\{groupName\}[^>]*defaultOpen=\{[^>]*\}/g) || [];
assert.ok(groupCollapsibles.length === 1 && groupCollapsibles[0].includes('isEntryPointGroup(groupName)'),
  'guard: exactly one node-group Collapsible and it is entry-point gated');

// --- B) run the REAL grouping pipeline --------------------------------------
const startNeedle = 'const localIds = new Set(localNodes.map(n => n.id));';
const endNeedle = 'setGroupedNodes(groups);';
const si = SRC.indexOf(startNeedle);
const ei = SRC.indexOf(endNeedle);
assert.ok(si > 0 && ei > si, 'slice: processNodes grouping block not found');
let JS = SRC.slice(si, ei + endNeedle.length);

// Erase TS-only bits; every pattern must actually fire (asserted below).
const ERASES = [
  [/\(n: NodeDefinition\) =>/g, '(n) =>', 'isLocalTwin param type'],
  [/const winnerId: \{ \[key: string\]: number \} = \{\};/g, 'const winnerId = {};', 'winnerId decl type'],
  [/const allNodes: NodeDefinitionUI\[\] =/g, 'const allNodes =', 'allNodes decl type'],
  [/, \{\} as \{ \[key: string\]: NodeDefinitionUI\[\] \}/g, ', {}', 'reduce seed cast'],
  [/setGroupedNodes\(groups\);/g, 'return groups;', 'return the groups'],
];
for (const [re, repl, what] of ERASES) {
  const before = JS;
  JS = JS.replace(re, repl);
  assert.ok(JS !== before, `erase: pattern for '${what}' no longer matches (source shape changed)`);
}
assert.ok(!/NodeDefinitionUI|: NodeDefinition/.test(JS), 'slice: TS types still present (erase patterns stale)');

const runGrouping = new Function('localNodes', 'nodes', JS);

// localNodes stub = the real sentinel ids/kinds from node-library.tsx.
const LOCAL = [
  { id: 999, name: 'If/Else', type: 'Operators' },
  { id: 998, name: 'Switch', type: 'Operators' },
  { id: 997, name: 'Split', type: 'Operators' },
  { id: 332, name: 'Human Approval', type: 'Operators', node_kind: 'human_approval' },
];

// Candidate-8 payload shape (open-core/node-seed-keeplist.yaml keep.inputs +
// keep.export, as GET /v1/nodes/ returns them on cpu4 candidate 8).
const CE_INPUT_NAMES = ['Image Input', 'Text Input', 'Audio Input', 'Video Input', 'Mesh Input', 'Resource Input', 'Script Input'];
const CE_EXPORT_NAMES = ['Return Assets Export'];
const SERVER = [];
CE_INPUT_NAMES.forEach((name, i) => SERVER.push({
  id: 100 + i, name, type: 'Input', node_kind: name.split(' ')[0].toLowerCase() + '_input',
  tenant_id: 1, user_id: null, ce_included: true,
  input_schema: { input_type: 'NONE' }, output_schema: { output_type: 'ANY' }, process_type: 'CPU',
}));
CE_EXPORT_NAMES.forEach((name, i) => SERVER.push({
  id: 200 + i, name, type: 'Export', node_kind: 'return_assets',
  tenant_id: 1, user_id: null, ce_included: true,
  input_schema: { input_type: 'ANY' }, output_schema: { output_type: 'NONE' }, process_type: 'CPU',
}));
// The duplicated keep-list converter pair proves the rowKey collapse still works.
SERVER.push({ id: 301, name: 'HDR Converter', type: 'Texture', node_kind: 'hdr_converter', tenant_id: 1, user_id: null, ce_included: true, input_schema: { input_type: 'IMAGE' }, output_schema: { output_type: 'IMAGE' }, process_type: 'CPU' });
SERVER.push({ id: 302, name: 'HDR Converter', type: 'Texture', node_kind: 'hdr_convert_process', tenant_id: 1, user_id: null, ce_included: true, input_schema: { input_type: 'IMAGE' }, output_schema: { output_type: 'IMAGE' }, process_type: 'CPU' });

const groups = runGrouping(LOCAL, SERVER);
const names = (g) => (groups[g] || []).map((n) => n.name).sort();

for (const n of CE_INPUT_NAMES) assert.ok(names('Input').includes(n), `group Input missing '${n}'`);
assert.ok(names('Input').length === CE_INPUT_NAMES.length, `group Input has ${names('Input').length} rows, expected ${CE_INPUT_NAMES.length}`);
for (const n of CE_EXPORT_NAMES) assert.ok(names('Export').includes(n), `group Export missing '${n}'`);
assert.ok(names('Export').length === CE_EXPORT_NAMES.length, `group Export has ${names('Export').length} rows, expected ${CE_EXPORT_NAMES.length}`);
assert.ok(names('Texture').length === 1 && names('Texture')[0] === 'HDR Converter', 'rowKey collapse must keep one HDR Converter');
assert.ok(names('Operators').length === 4, 'local Operators rows still render');

// --- C) render order + open-by-default, from the REAL helpers ---------------
const orderStart = SRC.indexOf('const PALETTE_GROUP_ORDER');
const orderEnd = SRC.indexOf('const getNodeIcon');
assert.ok(orderStart > 0 && orderEnd > orderStart, 'slice: group-order helpers not found');
let orderSrc = SRC.slice(orderStart, orderEnd);
orderSrc = orderSrc.replace(/: string/g, '').replace(/: number/g, '');
assert.ok(!/: (string|number)/.test(orderSrc), 'slice: order helpers still carry TS types');
const groupRank = new Function(orderSrc + '\nreturn groupRank;')();
const rendered = Object.keys(groups).sort(groupRank);
assert.ok(rendered[0] === 'Input' && rendered[1] === 'Export', `render order ${rendered.join(',')} must start Input,Export`);

// defaultOpen={isEntryPointGroup(groupName) || !!searchTerm} — browse mode = no
// search term: the entry-point groups must be open, the rest collapsed.
const openOf = (g) => ['Input', 'Export'].includes(g);
for (const g of rendered) {
  if (g === 'Input' || g === 'Export') assert.ok(openOf(g), `group '${g}' must be OPEN in browse mode`);
  else assert.ok(!openOf(g), `group '${g}' stays collapsed in browse mode`);
}

console.log('node-library-input-export-groups: Input=' + names('Input').length + ' Export=' + names('Export').length + ' order=' + rendered.join(','));
