// UI-APPS-EDGE-403-1128 — Apps page: no 403 console line for tenant admins
// reading apps.edge_plain_http.
//
// The platform setting apps.edge_plain_http is PLATFORM-only: a tenant (non-
// platform) admin used to fetch it on every page load and get a 403 plus a red
// console line (CPU4-RC2-UI-PRECHECK-BUILD F-5, repeated by RC4 F-4). The fix
// keeps the https default for everyone but only FETCHES the setting for
// platform admins, so no request and no console noise for tenant admins.
//
// Like the other Dashboard checks we cannot spawn a browser here, so we assert
// on the source text of js/apps.js for every in-browser behaviour.
//
//   node CORE/Dashboard/tests/apps-edge-setting-admin-only.check.js

'use strict';
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const { execFileSync } = require('node:child_process');

const ROOT = path.join(__dirname, '..');

function read(rel) {
    return fs.readFileSync(path.join(ROOT, rel), 'utf8');
}

const appsSrc = read('js/apps.js');

// ==========================================================================
// 1) js/apps.js parses as a valid ES module
// ==========================================================================

let modErr = null;
try {
    execFileSync(process.execPath,
        ['--input-type=module', '--check'],
        { input: appsSrc, encoding: 'utf8' });
} catch (e) {
    modErr = String(e && (e.stderr || e.message));
}
assert.ok(!modErr,
    `apps.js is not valid ES module — ${(modErr || '').split('\n')[0] || 'unknown'}`);

// ==========================================================================
// 2) The guard exists and decides 'platform admin' from the cached /me profile
// ==========================================================================

assert.ok(/import \{[^}]*\bme\b[^}]*\} from '\.\/api\.js';/.test(appsSrc),
    "apps.js must import { me } from './api.js' (the coalesced /me cache)");

assert.ok(/async function _isPlatformAdmin\(\)/.test(appsSrc),
    'apps.js must define the async guard _isPlatformAdmin()');

assert.ok(/const user = await me\.get\(\);/.test(appsSrc),
    '_isPlatformAdmin must read the cached profile via me.get()');

assert.ok(/user\.is_platform_admin === true/.test(appsSrc),
    '_isPlatformAdmin must test is_platform_admin === true (strict, like mobile-signing.js)');

// A failed /me read must resolve false (fail closed -> https default), never
// throw into loadApps (which would red-console the whole page).
assert.ok(/async function _isPlatformAdmin\(\)[\s\S]*?catch \{\s*return false;/.test(appsSrc),
    '_isPlatformAdmin must catch() and return false on any /me failure');

// ==========================================================================
// 3) The setting is fetched ONLY inside the platform-admin guard
// ==========================================================================

const FETCH = "apiCall('/platform/settings/apps.edge_plain_http')";
const fetchCount = appsSrc.split(FETCH).length - 1;
assert.ok(fetchCount === 1,
    `apps.js must fetch the edge setting exactly once (found ${fetchCount})`);

assert.ok(appsSrc.includes('if (await _isPlatformAdmin()) {'),
    'loadApps must gate the fetch with if (await _isPlatformAdmin()) {');

// The single fetch must sit between the guard and its closing block: the
// guard line appears before the fetch, and no '}' closes the block in
// between (the fetch is one statement inside the try, deeper indented).
const guardIdx = appsSrc.indexOf('if (await _isPlatformAdmin()) {');
const fetchIdx = appsSrc.indexOf(FETCH);
assert.ok(guardIdx !== -1 && fetchIdx > guardIdx,
    'the edge-setting fetch must come after the platform-admin guard');
const between = appsSrc.slice(guardIdx, fetchIdx);
assert.ok(!/^\s*\}/m.test(between),
    'the edge-setting fetch must be inside the guard block (no closing brace between)');

// The fetch line itself must be indented deeper than the guard line (it lives
// inside the block), guarding against a same-level re-add.
const guardLineIndent = appsSrc.slice(0, guardIdx).match(/[ \t]*$/)[0].length;
const fetchLineStart = appsSrc.lastIndexOf('\n', fetchIdx) + 1;
const fetchIndent = appsSrc.slice(fetchLineStart, fetchIdx).match(/^[ \t]*/)[0].length;
assert.ok(fetchIndent > guardLineIndent,
    'the edge-setting fetch must be indented inside the guard block');

// ==========================================================================
// 4) Everyone else keeps the https default with NO request
// ==========================================================================

// The default is reset unconditionally before the guard runs, so a stale
// true can never leak into a later page load for a non-platform user.
const loadAppsIdx = appsSrc.indexOf('async function loadApps()');
assert.ok(loadAppsIdx !== -1 && loadAppsIdx < guardIdx,
    'loadApps must exist before the guard call');
const preGuard = appsSrc.slice(loadAppsIdx, guardIdx);
assert.ok(/_edgePlainHttp = false;/.test(preGuard),
    'loadApps must reset _edgePlainHttp = false before consulting the guard');

// No other Dashboard js module fetches the platform-only setting.
const jsDir = path.join(ROOT, 'js');
for (const f of fs.readdirSync(jsDir)) {
    if (!f.endsWith('.js') || f === 'apps.js') continue;
    const src = fs.readFileSync(path.join(jsDir, f), 'utf8');
    assert.ok(!src.includes(FETCH),
        `only apps.js may fetch the platform-only edge setting (found in ${f})`);
}

// ==========================================================================
// 5) What a platform admin sees is unchanged: the same endpoint, the same
//    truth test, and the two _edgePlainHttp render branches still exist.
// ==========================================================================

assert.ok(/_edgePlainHttp = !!r && r\.value === true;/.test(appsSrc),
    'the platform-admin read keeps the !!r && r.value === true test');
const branchCount = appsSrc.split('if (_edgePlainHttp)').length - 1;
assert.ok(branchCount === 2,
    `both _edgePlainHttp render branches must remain (found ${branchCount})`);

console.log('apps-edge-setting-admin-only.check.js: all assertions passed');
