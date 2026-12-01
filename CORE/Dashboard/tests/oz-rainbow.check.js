// OZ-RAINBOW check (static, source-text asserts; no browser).
// Owner 11-30 "yes" to the codename pick: Topology is shown to operators as
// "Rainbow" (brief V112-H-TOPOLOGY-RAINBOW-1130, [V:1.1.2]).
// Display text changes only; every identifier stays (#main-tab-topology,
// #main-panel-topology, /v1/mesh_* routes, loadTopologyPanel, topology-canvas).
//
//   node CORE/Dashboard/tests/oz-rainbow.check.js
//
// Checks (Dashboard tree only):
//   1) js/product-names.js registers 'topology' as Rainbow / 'Rainbow - Topology'
//      with the agreed subtitle.
//   2) pages/analytics.html: the Topology tab label and the panel h2 read
//      'Rainbow - Topology'; the old bare 'Topology' label/h2 is gone.
//   3) Identifiers did not change: #main-tab-topology, #main-panel-topology,
//      #topology-canvas and loadTopologyPanel() are still present.
//   4) Topology stays hidden in CE: the tab still starts with the 'hidden'
//      class and js/analytics.js still lists 'topology' as admin-only.

const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert');

const dashRoot = path.resolve(__dirname, '..');
const readDash = (rel) => fs.readFileSync(path.join(dashRoot, rel), 'utf8');

// 1) registry entry
const names = readDash('js/product-names.js');
assert.ok(
  /'topology':\s*\{codename:\s*'Rainbow',\s*label:\s*'Rainbow - Topology',\s*subtitle:\s*'See how your machines connect'\}/.test(names),
  "product-names.js: 'topology' must be Rainbow / 'Rainbow - Topology' / 'See how your machines connect'"
);

// 2) visible tab label and h2
const html = readDash('pages/analytics.html');
const tabRe = /<button id="main-tab-topology"[\s\S]*?<\/button>/;
const tab = html.match(tabRe);
assert.ok(tab, 'analytics.html: #main-tab-topology button must exist');
assert.ok(
  /<\/svg>\s*Rainbow - Topology\s*<\/button>/.test(tab[0]),
  'analytics.html: Topology tab label must read Rainbow - Topology'
);
assert.ok(
  !/<\/svg>\s*Topology\s*<\/button>/.test(tab[0]),
  'analytics.html: the bare Topology tab label must be gone'
);
assert.ok(
  /<h2 class="text-xl font-semibold text-gray-800">Rainbow - Topology<\/h2>/.test(html),
  'analytics.html: topology panel h2 must read Rainbow - Topology'
);
assert.ok(
  !/<h2 class="text-xl font-semibold text-gray-800">Topology<\/h2>/.test(html),
  'analytics.html: the bare Topology h2 must be gone'
);

// 3) identifiers unchanged
assert.ok(html.includes('id="main-panel-topology"'), 'main-panel-topology id must stay');
assert.ok(html.includes('id="topology-canvas"'), 'topology-canvas id must stay');
const analyticsJs = readDash('js/analytics.js');
assert.ok(analyticsJs.includes('loadTopologyPanel'), 'loadTopologyPanel() must stay');

// 4) still hidden / admin-only in CE (no unhide)
assert.ok(
  /id="main-tab-topology"[^>]*class="[^"]*\bhidden\b/.test(html),
  'Topology tab must still start hidden (CE behaviour unchanged)'
);
assert.ok(
  /adminOnly\s*=\s*\[[^\]]*'topology'[^\]]*\]/.test(analyticsJs),
  "js/analytics.js: 'topology' must stay in the adminOnly list"
);

console.log('oz-rainbow.check.js: 4 checks passed');
