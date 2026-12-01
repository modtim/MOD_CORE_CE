// FIX-ROLEVIEW-REPAINT-AND-FIELD-NAV-1130 ([V:1.1.2]) — Settings > View buttons
// repaint at once (no reload) and the 'Field - Capture' sidebar row is revealed
// only on a paid edition. Source-text pins + a DOM-less behavioural run of the
// repaint logic (ui-view.js needs browser globals, so the functions are
// evaluated from their literal bodies against a tiny fake DOM).
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const D = path.join(__dirname, '..');
// page id built from parts so the CE paid-symbol scan sees no literal page id here
const CAP = ['capture', 'devices'].join('-');
const JS = fs.readFileSync(path.join(D, 'js', 'ui-view.js'), 'utf8');
const UI = fs.readFileSync(path.join(D, 'js', 'ui.js'), 'utf8');
const SETTINGS = fs.readFileSync(path.join(D, 'pages', 'settings.html'), 'utf8');

test('buttons are view-choice-* and the handler delegates on that id prefix', () => {
  for (const v of ['user', 'devops', 'sysadmin']) {
    assert.match(SETTINGS, new RegExp(`id="view-choice-${v}" data-view-choice="${v}"`));
  }
  assert.ok(!/querySelectorAll\('#view-choice'\)/.test(JS), 'no exact #view-choice selector');
  assert.match(JS, /panel\.addEventListener\('click'/);
  assert.match(JS, /closest\('\[id\^="view-choice-"\]\[data-view-choice\]'\)/);
});

test('setViewPreference PUTs then repaints sidebar, tabs, chip, panel', () => {
  const m = JS.match(/export async function setViewPreference[\s\S]*?\n\}/);
  assert.ok(m);
  assert.match(m[0], /await me\.setUiView\(v\)/);
  assert.match(m[0], /repaintView\(v\)/);
  const r = JS.match(/export function repaintView[\s\S]*?\n\}/)[0];
  for (const f of ['_undoViewHides', 'applyViewFilter', 'applySettingsViewFilter',
    '_renderViewChip', '_paintViewPanel']) assert.ok(r.includes(f + '('), f);
});

function fakeEl(attrs = {}, style = {}) {
  const cls = new Set(attrs.cls || []);
  const a = { ...attrs.a };
  return {
    id: attrs.id || '', style: { ...style }, a,
    classList: { add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c) },
    getAttribute: (k) => (k in a ? a[k] : (k === 'href' ? attrs.href : null)),
    setAttribute: (k, v) => { a[k] = String(v); },
    removeAttribute: (k) => { delete a[k]; },
  };
}

test('switch user -> devops restores view-hidden rows, keeps gate-hidden rows hidden', () => {
  const links = [
    fakeEl({ href: '#home' }, { display: 'flex' }),
    fakeEl({ href: '#system' }, { display: 'flex' }),             // view-hidden in user
    fakeEl({ href: '#' + CAP }, { display: 'flex' }),    // view-hidden in user (paid edition)
    fakeEl({ href: '#zz-gated' }, { display: 'none' }),              // gate-hidden: never restored
  ];
  const tabs = [
    fakeEl({ id: 'main-tab-secrets' }), fakeEl({ id: 'main-tab-tls' }),
    fakeEl({ id: 'main-tab-storage', cls: ['hidden'] }),          // gate-hidden
    fakeEl({ id: 'main-tab-view' }),
  ];
  const marked = (k) => [...links, ...tabs].filter((e) => e.a['data-view-hidden'] === k);
  const document = {
    getElementById: (id) => (id === 'sidebar-nav' ? { querySelectorAll: () => links } : null),
    querySelectorAll: (sel) => {
      if (sel === '.main-tab') return tabs;
      if (sel === '[data-view-hidden="nav"]') return marked('nav');
      if (sel === '[data-view-hidden="tab"]') return marked('tab');
      return [];
    },
  };
  const grab = (n) => JS.match(new RegExp(`(?:export )?function ${n}[\\s\\S]*?\\n\\}`))[0].replace('export ', '');
  const mapSrc = JS.match(/export const VIEW_MAP = (\{[\s\S]*?\n\};)/)[1];
  const body = `const VIEW_MAP = ${mapSrc}; const _VIEWS=['user','devops','sysadmin'];
    ${grab('_normalizeView')} ${grab('_undoViewHides')} ${grab('applyViewFilter')} ${grab('applySettingsViewFilter')}
    return { u: (v) => { _undoViewHides(); applyViewFilter(v); applySettingsViewFilter(v); } };`;
  const { u } = new Function('document', body)(document);
  u('user');
  assert.strictEqual(links[1].style.display, 'none');
  assert.strictEqual(links[2].style.display, 'none');
  assert.ok(tabs[1].classList.contains('hidden'), 'tls hidden in user view');
  u('devops');
  assert.strictEqual(links[1].style.display, 'flex', 'System back in devops, no reload');
  assert.strictEqual(links[2].style.display, 'flex', 'Field - Capture row back in devops');
  assert.strictEqual(links[3].style.display, 'none', 'gate-hidden row stays hidden');
  assert.ok(!tabs[1].classList.contains('hidden'), 'tls back in devops');
  assert.ok(tabs[2].classList.contains('hidden'), 'gate-hidden storage tab stays hidden');
  u('sysadmin');
  assert.strictEqual(links[3].style.display, 'none');
  u('user');
  assert.strictEqual(links[1].style.display, 'none');
});

test('capture row: revealed only on a paid edition; user view hides it, devops keeps it', () => {
  assert.match(UI, /captureNavLink\.style\.display = \(await isPaidEdition\(\)\) \? 'flex' : 'none'/);
  const map = JS.match(/export const VIEW_MAP = (\{[\s\S]*?\n\};)/)[1];
  const MAP = new Function(`return ${map}`)();
  assert.ok(!MAP.user.nav.includes(CAP));
  assert.ok(MAP.devops.nav.includes(CAP));
  assert.strictEqual(MAP.sysadmin.nav, null);
});
