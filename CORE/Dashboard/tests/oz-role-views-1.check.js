// OZ-ROLE-VIEWS-1 (V112-ROLE-VIEWS-1130, owner 11-30, [V:1.1.2]) — pins the
// ONE central VIEW_MAP in js/ui-view.js: the three views, each view's exact
// allowed sidebar nav ids and Settings tab ids, the USER default, and the
// AND-rule shape (the module only ever hides). Also cross-checks that every
// id the map names actually exists in dashboard-shell.html / settings.html, so
// the lead can adjust the table without the filter silently missing a row.
// Source-text checks (no browser import): ui-view.js imports api.js, which
// needs browser globals, so the map is evaluated from its literal here.
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const JS = fs.readFileSync(path.join(__dirname, '..', 'js', 'ui-view.js'), 'utf8');
const SHELL = fs.readFileSync(path.join(__dirname, '..', 'pages', 'dashboard-shell.html'), 'utf8');
const SETTINGS = fs.readFileSync(path.join(__dirname, '..', 'pages', 'settings.html'), 'utf8');

function evalMap(src, name) {
  const m = src.match(new RegExp(`export const ${name} = (\\{[\\s\\S]*?\\n\\};)`));
  assert.ok(m, `${name} literal present in ui-view.js`);
  return new Function(`return ${m[1]}`)();
}

let MAP;
test('ui-view.js exposes VIEW_MAP / VIEW_LABELS and only hides', () => {
  MAP = evalMap(JS, 'VIEW_MAP');
  const LABELS = evalMap(JS, 'VIEW_LABELS');
  assert.deepStrictEqual(Object.keys(MAP), ['user', 'devops', 'sysadmin']);
  assert.deepStrictEqual(Object.keys(LABELS), ['user', 'devops', 'sysadmin']);
  // sysadmin = everything (null), never an explicit list.
  assert.strictEqual(MAP.sysadmin.nav, null);
  assert.strictEqual(MAP.sysadmin.tabs, null);
  // HIDING ONLY: the filter never sets display:flex / removes 'hidden'.
  assert.match(JS, /link\.style\.display = 'none'/);
  assert.match(JS, /tab\.classList\.add\('hidden'\)/);
  assert.ok(!/link\.style\.display = 'flex'/.test(JS), 'ui-view.js must not reveal nav links');
  // FIX-ROLEVIEW-REPAINT (11-30): a view switch may restore ONLY what the view
  // pass itself hid (data-view-hidden marker); it never reveals a gate-hidden item.
  const undo = JS.slice(JS.indexOf('function _undoViewHides'), JS.indexOf('// ---- the hide filter'));
  assert.match(undo, /\[data-view-hidden="tab"\]/);
  assert.match(undo, /\[data-view-hidden="nav"\]/);
  const withoutUndo = JS.replace(undo, '');
  assert.ok(!/classList\.remove\('hidden'\)/.test(withoutUndo), 'ui-view.js must not reveal settings tabs outside the marked-undo');
});

test('USER view: exact nav ids', () => {
  assert.deepStrictEqual(MAP.user.nav, [
    'home', 'files', 'docker-registry', 'workflows', 'marketplace',
    'permissions', 'logs', 'help', 'settings',
  ]);
});

test('USER view: Settings list is exactly Secrets/API keys/AI configuration/Knowledge base/Permissions (+View)', () => {
  assert.deepStrictEqual([...MAP.user.tabs].sort(),
    ['ai', 'apikeys', 'knowledge', 'permissions', 'secrets', 'view']);
});

test('DEVOPS view: exact nav ids', () => {
  assert.deepStrictEqual(MAP.devops.nav, [
    'home', 'files', 'docker-registry', 'workflows', 'marketplace',
    'permissions', 'system', 'capture-devices', 'logs', 'drift-events',
    'help', 'settings',
  ]);
});

test('DEVOPS view: everything in Settings + drift/help/logs, no platform-admin pages', () => {
  // 'coderepos' added by code-repos-management (owner Tim 12-20): the PAID
  // Code Repos tab is a DEVOPS-surface (the door API 403s everyone else; the
  // USER view never lists it). PAID-ONLY ELSE block in ui-view.js — CE strips
  // the entry back out (this check runs on the paid tree).
  assert.deepStrictEqual([...MAP.devops.tabs].sort(),
    ['ai', 'apikeys', 'byok', 'coderepos', 'integrations', 'knowledge', 'permissions',
     'secrets', 'storage', 'tls', 'view']);
  // DEVOPS is the LIMITED admin view: the sidebar rows it hides are exactly the
  // rows the shell offers beyond its own list (derived from dashboard-shell.html
  // so this file names no paid page id itself), and the complement is non-empty.
  const shellIds = [...SHELL.matchAll(/<a href="#([a-z-]+)"/g)].map(m => m[1]);
  const hidden = shellIds.filter(id => !MAP.devops.nav.includes(id));
  assert.ok(hidden.length >= 10, `DEVOPS hides ${hidden.length} shell rows`);
  // USER's list is a strict subset of DEVOPS's (DEVOPS = USER + more).
  for (const id of MAP.user.nav) {
    assert.ok(MAP.devops.nav.includes(id), `${id} in USER implies DEVOPS`);
  }
  // Two concrete rows that stay out of DEVOPS (never platform-admin surfaces).
  assert.ok(!MAP.devops.nav.includes('workers'), 'workers stays a System tab');
  assert.ok(!MAP.devops.nav.includes('webhooks'), 'webhooks stays out of DEVOPS');
});

test('every view keeps settings + help reachable; View tab always reachable', () => {
  for (const v of ['user', 'devops']) {
    assert.ok(MAP[v].nav.includes('settings'), `${v} can reach Settings`);
    assert.ok(MAP[v].nav.includes('help'), `${v} can reach Help`);
    assert.ok(MAP[v].tabs.includes('view'), `${v} can switch view`);
  }
  // 'view' is excluded from the hide loop as well, so it survives any map edit.
  assert.match(JS, /id !== 'view'/);
});

test('default view is USER for everybody (no saved preference)', () => {
  assert.match(JS, /_normalizeView\(raw\)[\s\S]*return _VIEWS\.includes\(v\) \? v : 'user'/);
  assert.match(JS, /const cached = _normalizeView\(localStorage\.getItem\(_VIEW_CACHE_KEY\)\);/);
  assert.match(JS, /return cached;/);
});

test('map ids exist in the real DOM: nav hrefs and settings tab ids', () => {
  const hrefs = new Set([...SHELL.matchAll(/<a href="#([a-z-]+)"/g)].map(m => m[1]));
  // docker-registry is a real route/page (pages/docker-registry.html) with no
  // sidebar anchor today; every other nav id must have an anchor.
  for (const v of ['user', 'devops']) {
    for (const id of MAP[v].nav) {
      if (id === 'docker-registry') {
        assert.ok(fs.existsSync(path.join(__dirname, '..', 'pages', 'docker-registry.html')));
        continue;
      }
      assert.ok(hrefs.has(id), `${v}: #${id} anchor exists in dashboard-shell.html`);
    }
  }
  const tabs = new Set([...SETTINGS.matchAll(/id="main-tab-([a-z-]+)"/g)].map(m => m[1]));
  for (const v of ['user', 'devops']) {
    for (const id of MAP[v].tabs) {
      assert.ok(tabs.has(id), `${v}: main-tab-${id} exists in settings.html`);
    }
  }
});

test('the View section exists in Settings and is wired to the API', () => {
  assert.match(SETTINGS, /id="main-tab-view"/);
  assert.match(SETTINGS, /id="main-panel-view"/);
  assert.match(SETTINGS, /data-view-choice="user"/);
  assert.match(SETTINGS, /data-view-choice="devops"/);
  assert.match(SETTINGS, /data-view-choice="sysadmin"/);
  assert.match(SHELL, /id="shell-view-chip"/);
  // Preference round-trips through the API (no localStorage-only truth).
  assert.match(JS, /me\.getUiView\(\)/);
  assert.match(JS, /me\.setUiView\(v\)/);
});
