// FIX-REMOVE-WORKERS-SIDEBAR-ROW-1201 (owner Tim 12-01): there is NO standalone Workers
// sidebar row. Workers lives only as the 'Workers' tab inside the System page.
// (Supersedes the 11-30 reveal check; file name kept so the history stays in one place.)
// No browser: reads ui.js, ui-view.js, the shell and analytics.html as text.
// Run: r9700-run.sh nodetest Dashboard tests/workers-nav-reveal.check.js

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const DASH = path.resolve(__dirname, '..');
const rd = (...p) => fs.readFileSync(path.join(DASH, ...p), 'utf8');
const UI = rd('js', 'ui.js');
const VIEW = rd('js', 'ui-view.js');
const SHELL = rd('pages', 'dashboard-shell.html');
const ANALYTICS_HTML = rd('pages', 'analytics.html');
const ANALYTICS_JS = rd('js', 'analytics.js');

test('the shell has no workers-nav-link element and no #workers sidebar anchor', () => {
  assert.ok(!/id="workers-nav-link"/.test(SHELL), 'workers-nav-link must not exist');
  assert.ok(!/<a[^>]*href="#workers"/.test(SHELL), 'no sidebar anchor to #workers');
});

test('ui.js never references the removed row', () => {
  assert.ok(!UI.includes('workers-nav-link'));
  assert.ok(!UI.includes('workersNavLink'));
});

test('no view map lists a workers sidebar row (user, devops; sysadmin = every shell row)', () => {
  const usr = VIEW.match(/user: \{\s*nav: \[([\s\S]*?)\]/)[1];
  const dev = VIEW.match(/devops: \{[\s\S]*?nav: \[([\s\S]*?)\]/)[1];
  assert.ok(!/'workers'/.test(usr));
  assert.ok(!/'workers'/.test(dev));
  assert.match(VIEW, /sysadmin: \{ nav: null, tabs: null \}/);
  // sysadmin shows every row that EXISTS; with no row in the shell nothing can show.
  assert.ok(!VIEW.includes('workers-nav-link'));
});

test('the System page still has its Workers tab, panel and admin-only gate', () => {
  assert.match(ANALYTICS_HTML, /id="main-tab-workers"/);
  assert.match(ANALYTICS_HTML, /id="main-panel-workers"/);
  assert.match(ANALYTICS_JS, /const adminOnly = \['workers', 'topology'\]/);
});

test('#workers still deep-links into System > Workers', () => {
  const i = UI.indexOf("targetPageId === 'workers'");
  assert.ok(i > 0);
  assert.match(UI.slice(i, i + 400), /tab=workers/);
});
