// FIX-VIEW-REACHABLE-FOR-ALL-USERS-1130 ([V:1.1.2]) — the header/sidebar chip
// 'View: <name>' is a wired control for EVERY signed-in user and opens
// Settings > View, while the Settings sidebar row stays hidden for
// non-super-admins (no widening of Settings access).
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const D = path.join(__dirname, '..');
const JS = fs.readFileSync(path.join(D, 'js', 'ui-view.js'), 'utf8');
const UI = fs.readFileSync(path.join(D, 'js', 'ui.js'), 'utf8');
const SHELL = fs.readFileSync(path.join(D, 'pages', 'dashboard-shell.html'), 'utf8');

test('non-super-admin still has NO Settings sidebar row (gate unchanged)', () => {
  // the row ships hidden and ui.js only reveals it for the super admin
  assert.match(SHELL, /id="settings-nav-link"[^>]*style="display:none"/);
  assert.match(UI, /const isSuperAdmin = user\.parent_user_id === null;/);
  const m = UI.match(/const settingsNavLink = document\.getElementById\('settings-nav-link'\);[\s\S]*?\n        \}\n/);
  assert.ok(m, 'settings-nav-link block present');
  assert.match(m[0], /if \(isSuperAdmin\) \{\s*settingsNavLink\.style\.display = 'flex';\s*\} else \{\s*settingsNavLink\.style\.display = 'none';/);
});

test('chip markup is a keyboard-reachable button in the shell for everyone', () => {
  const m = SHELL.match(/<p id="shell-view-chip"[^>]*>/);
  assert.ok(m);
  assert.match(m[0], /role="button"/);
  assert.match(m[0], /tabindex="0"/);
  // the chip is outside the gated nav rows (no display:none on it)
  assert.ok(!/display:\s*none/.test(m[0]));
});

function fakeEl() {
  const a = {}; const cls = new Set(); const ev = {};
  return {
    a, cls, ev, textContent: '',
    setAttribute: (k, v) => { a[k] = String(v); },
    classList: { add: (...c) => c.forEach((x) => cls.add(x)), contains: (c) => cls.has(c) },
    addEventListener: (t, f) => { (ev[t] = ev[t] || []).push(f); },
  };
}

// evaluate the chip functions from their literal bodies against a fake window
function build(hash, hasTab) {
  const labels = 'const VIEW_LABELS={user:"User",devops:"DevOps",sysadmin:"SysAdmin"};' +
    'const _normalizeView=(v)=>(["user","devops","sysadmin"].includes(v)?v:"user");';
  const grab = (re) => JS.match(re)[0].replace(/^export /, '');
  const src = labels + grab(/export function _renderViewChip[\s\S]*?\n\}\n/) +
    grab(/export function openViewSettings[\s\S]*?\n\}\n/) +
    grab(/function _wireViewChip[\s\S]*?\n\}\n/) +
    'return {_renderViewChip, openViewSettings};';
  const chip = fakeEl(); const tab = fakeEl(); let clicked = 0; tab.click = () => { clicked++; };
  const calls = []; const events = [];
  const win = {
    location: { hash, pathname: '/' },
    history: { replaceState: (...x) => calls.push(x) },
    dispatchEvent: (e) => events.push(e.type),
  };
  const doc = { getElementById: (id) => (id === 'shell-view-chip' ? chip : (id === 'main-tab-view' && hasTab ? tab : null)) };
  const api = new Function('document', 'window', 'Event', src)(doc, win, class { constructor(t) { this.type = t; } });
  return { api, chip, calls, events, get clicked() { return clicked; } };
}

test('chip is painted, wired once, and opens Settings > View from another page', () => {
  const t = build('#home', false);
  t.api._renderViewChip('devops'); t.api._renderViewChip('user');
  assert.strictEqual(t.chip.textContent, 'View: User');
  assert.strictEqual(t.chip.a.role, 'button');
  assert.strictEqual(t.chip.ev.click.length, 1, 'wired exactly once');
  t.chip.ev.click[0]();
  assert.deepStrictEqual(t.calls[0].slice(2), ['/?tab=view#settings']);
  assert.deepStrictEqual(t.events, ['popstate']);
});

test('already on #settings: the chip clicks the View tab directly', () => {
  const t = build('#settings', true);
  t.api._renderViewChip('user');
  t.chip.ev.click[0]();
  assert.strictEqual(t.clicked, 1);
  assert.strictEqual(t.calls.length, 0);
});
