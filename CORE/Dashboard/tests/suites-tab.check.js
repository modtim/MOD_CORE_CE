// Node-runnable check for the Suites TAB on the System page (The City - System)
// (12-17.APP-SUITES P3, owner Tim 12-18: a main tab immediately after Apps and
// before Settings — NOT a standalone page).
//
// Structure under test:
//   - js/suites.js        — the module; its PURE RENDERERS live in a marked,
//                           sliceable block (data in -> HTML string out), the
//                           DOM layer is thin. analytics.js fetches
//                           pages/suites.html verbatim into #main-panel-suites
//                           and calls initializeSuitesPage().
//   - pages/suites.html   — the fragment fetched into that panel.
//   - js/analytics.js     — tab wiring (import, load-once, switchToTab branch,
//                           reveal, deep-link gate).
//   - js/ui.js            — #suites bookmark dispatch.
//   - pages/analytics.html— the tab button + panel containers.
//
// The renderers are PURE, so this script SLICES the marked block out of
// js/suites.js and evaluates it in a vm (no browser, no DOM, no network).
// House pattern: tests/persistent-stacks-*.check.js.
//
//   node CORE/Dashboard/tests/suites-tab.check.js
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const DASH = path.join(__dirname, '..');
const JS = path.join(DASH, 'js', 'suites.js');
const FRAGMENT = path.join(DASH, 'pages', 'suites.html');
const ANALYTICS_HTML = path.join(DASH, 'pages', 'analytics.html');
const ANALYTICS_JS = path.join(DASH, 'js', 'analytics.js');
const UI_JS = path.join(DASH, 'js', 'ui.js');

const src = fs.readFileSync(JS, 'utf8');
const html = fs.readFileSync(FRAGMENT, 'utf8');
const analyticsHtml = fs.readFileSync(ANALYTICS_HTML, 'utf8');
const analyticsJs = fs.readFileSync(ANALYTICS_JS, 'utf8');
const uiJs = fs.readFileSync(UI_JS, 'utf8');

let failures = 0;
function check(name, cond) {
    if (cond) { console.log(`ok   ${name}`); }
    else { failures++; console.error(`FAIL ${name}`); }
}

// ---------------------------------------------------------------------------
// Slice the PURE RENDERERS block out of js/suites.js and evaluate it. The
// block is self-contained (no imports/exports/DOM), so a bare vm context runs
// it and each `function` declaration becomes a sandbox property.
// ---------------------------------------------------------------------------
const BEGIN = '// === PURE RENDERERS';
const END = '// === END PURE RENDERERS ===';
const b = src.indexOf(BEGIN);
const e = src.indexOf(END);
check('suites.js has a marked pure-renderer block', b !== -1 && e !== -1 && e > b);
const slice = src.slice(src.indexOf('\n', b) + 1, e);

const sandbox = { console };
vm.createContext(sandbox);
vm.runInContext(slice, sandbox, { filename: 'suites.js#pure-renderers' });

const XSS = '"><img src=x onerror=alert(1)>';
// The floor: no RAW tag survives (`<img`, `<script`, ...) — inert TEXT like
// `onerror=` inside escaped content is fine (that is what escaping means).
// Quote-escaping is asserted separately by the &quot; presence checks below.
const hasRawInjection = (out) =>
    out.includes('<img') || out.includes('<script')
    || out.includes('<svg') || out.includes('<iframe');

// ---------------------------------------------------------------------------
// 1. XSS floor — EVERY renderer escapes; none leaks a raw injection.
// ---------------------------------------------------------------------------
const evilSuite = { id: 1, name: XSS, slug: XSS, anchor_app_id: null };
check('renderSuiteRows escapes', !hasRawInjection(sandbox.renderSuiteRows([evilSuite])));
check('renderSuiteRows escapes anchor too',
    !hasRawInjection(sandbox.renderSuiteRows(
        [{ id: 2, name: 'ok', slug: 'ok', anchor_app_id: XSS }])));
check('renderIdentity escapes',
    !hasRawInjection(sandbox.renderIdentity(
        { anchor_app: { name: XSS, status: XSS, hostname: XSS,
                         routes: XSS, allowed_workflow_ids: [], allowed_folder_ids: [] } },
        { anchor_app: false })));
check('renderStackRows escapes',
    !hasRawInjection(sandbox.renderStackRows(
        [{ member_id: 1, name: XSS, status: XSS, desired_state: XSS,
           worker: XSS, health: { grade: XSS, reason: XSS } }])));
check('renderServiceRows escapes',
    !hasRawInjection(sandbox.renderServiceRows(
        [{ stack_member_id: 1, service: XSS, image: XSS,
           env_names: [XSS], ports: XSS }] )));
check('renderEnvUrlRows escapes',
    !hasRawInjection(sandbox.renderEnvUrlRows(
        [{ member_kind: XSS, member_id: 1, env: XSS, target: XSS,
           kind: XSS, points_at: XSS }])));
check('renderServedModels escapes',
    !hasRawInjection(sandbox.renderServedModels(
        [{ stack_member_id: 1, models: [XSS] }])));
check('renderMeshNames escapes',
    !hasRawInjection(sandbox.renderMeshNames(
        [{ stack_member_id: 1, endpoints: { [XSS]: XSS } }])));
check('renderEgress escapes',
    !hasRawInjection(sandbox.renderEgress(
        [{ stack_member_id: 1, policy: { [XSS]: XSS } }])));
check('renderAppMemberRows escapes',
    !hasRawInjection(sandbox.renderAppMemberRows(
        [{ member_id: 1, name: XSS, status: XSS, hostname: XSS }])));
check('renderSecretRows escapes',
    !hasRawInjection(sandbox.renderSecretRows(
        [{ stack_member_id: 1, service: XSS, env: XSS, ref: XSS }])));
check('renderReqRows escapes',
    !hasRawInjection(sandbox.renderReqRows(
        [{ stack_member_id: 1, target_worker: XSS, accelerators: XSS }])));
check('renderEndpoints escapes',
    !hasRawInjection(sandbox.renderEndpoints(
        [{ stack_member_id: 1, mesh: { [XSS]: XSS }, fqdn: { [XSS]: XSS } }])));
check('renderMemberRows escapes',
    !hasRawInjection(sandbox.renderMemberRows(
        [{ id: 1, member_kind: XSS, member_id: 1, role: XSS,
           confirmed_at: XSS, notes: XSS }])));
check('renderProposals escapes',
    !hasRawInjection(sandbox.renderProposals(
        [{ kind: XSS, confidence: XSS, target: XSS,
           evidence: [XSS], target_stack_id: 1 }])));

// ---------------------------------------------------------------------------
// 1b. Quote-escaping — attribute breakout (`">`) is blocked: user quotes
//     come back as &quot; so they can never close an attribute.
// ---------------------------------------------------------------------------
check('quotes are escaped (no attribute breakout)',
    sandbox.renderSuiteRows([evilSuite]).includes('&quot;&gt;&lt;img'));

// ---------------------------------------------------------------------------
// 2. Redaction rendering — count note only; NEVER reconstructs omitted
//    members (no existence oracle), and the empty case renders nothing.
// ---------------------------------------------------------------------------
check('renderRedaction empty -> ""', sandbox.renderRedaction(null) === '');
check('renderRedaction zero counts -> ""',
    sandbox.renderRedaction({ stack_members: 0, app_members: 0, anchor_app: false }) === '');
const red = sandbox.renderRedaction({ stack_members: 2, app_members: 1, anchor_app: true });
check('renderRedaction counts stacks+apps+anchor',
    red.includes('2 stack member(s)') && red.includes('1 app member(s)')
    && red.includes('the anchor app'));
check('renderRedaction names NOTHING about omitted members',
    !/stack \d+/.test(red) && !red.includes('member_id'));

// ---------------------------------------------------------------------------
// 3. Secrets discipline — the renderer shows ref only; a stray `value`
//    property on the payload is NEVER echoed (design §3: names+refs only).
// ---------------------------------------------------------------------------
const secretOut = sandbox.renderSecretRows(
    [{ stack_member_id: 1, service: 'app', env: 'API_KEY',
       ref: 'vault:kv/mod/api_key', value: 'SUPER-SECRET-VALUE' }]);
check('renderSecretRows shows the ref', secretOut.includes('vault:kv/mod/api_key'));
check('renderSecretRows never echoes a value field',
    !secretOut.includes('SUPER-SECRET-VALUE'));

// ---------------------------------------------------------------------------
// 4. Golden paths — structure of the main renderers.
// ---------------------------------------------------------------------------
check('renderSuiteRows empty state',
    sandbox.renderSuiteRows([]).includes('No suites yet'));
const rowOut = sandbox.renderSuiteRows(
    [{ id: 7, name: 'Dorothy', slug: 'dorothy', anchor_app_id: 4 }]);
check('renderSuiteRows open+delete buttons carry ids + aria-labels',
    rowOut.includes('data-suites-act="open" data-id="7"')
    && rowOut.includes('data-suites-act="delete" data-id="7"')
    && rowOut.includes('aria-label="Open suite Dorothy"')
    && rowOut.includes('aria-label="Delete suite Dorothy"'));
check('renderSuiteRows null anchor renders dash',
    sandbox.renderSuiteRows([{ id: 1, name: 'x', slug: 'x', anchor_app_id: null }])
        .includes('—'));
check('renderIdentity no-anchor case',
    sandbox.renderIdentity({}, { anchor_app: false }).includes('No anchor app'));
check('renderRedacted anchor notice',
    sandbox.renderIdentity(null, { anchor_app: true })
        .includes('omitted — you lack app read access'));
const propOut = sandbox.renderProposals(
    [{ kind: 'served_model', confidence: 'high', target: 'stack:34 (models)',
       evidence: ['stack 48 env EMBED_MODEL names model \'qwen\''],
       target_stack_id: 34 }]);
check('renderProposals pill + evidence + accept button',
    propOut.includes('>served_model<') && propOut.includes('>high<')
    && propOut.includes('<li>stack 48 env EMBED_MODEL')
    && propOut.includes('data-suites-act="accept" data-stack-id="34"'));
check('renderProposals empty state',
    sandbox.renderProposals([]).includes('No proposals'));
check('renderMemberRows confirmed_at formatted',
    sandbox.renderMemberRows(
        [{ id: 3, member_kind: 'stack', member_id: 48, role: 'core',
           confirmed_at: '2026-12-17T22:10:00+00:00', notes: null }])
        .includes('2026-12-17 22:10:00'));
check('renderEndpoints mesh + fqdn', (() => {
    const out = sandbox.renderEndpoints(
        [{ stack_member_id: 48, mesh: { app: 't2-48-app' },
           fqdn: { app: 'app.example.com' } }]);
    return out.includes('app → t2-48-app') && out.includes('app → app.example.com');
})());

// ---------------------------------------------------------------------------
// 5. Fragment wiring — every id the module reads via _el()/getElementById()
//    exists in the fragment OR the System page (main-panel-suites lives in
//    analytics.html), and the a11y floors hold (inputs labelled, buttons
//    non-empty — mirrors a11y-static.test.js).
// ---------------------------------------------------------------------------
const jsIds = [...new Set(
    [...src.matchAll(/(?:_el|getElementById)\(\s*['"]([^'"]+)['"]\s*\)/g)]
        .map(m => m[1]))];
check('module references some ids', jsIds.length > 5);
const missingIds = jsIds.filter(id =>
    !html.includes(`id="${id}"`) && !analyticsHtml.includes(`id="${id}"`));
check('every JS-referenced id exists in fragment or System page',
    missingIds.length === 0 || console.error('  missing: ' + missingIds.join(', ')));

// a11y: every <input>/<select> in the fragment has a matching for= label
const formIds = [...html.matchAll(/<(?:input|select)\b[^>]*\bid="([^"]+)"/g)]
    .map(m => m[1]);
const unlabeled = formIds.filter(id => !html.includes(`for="${id}"`));
check('all form controls labelled',
    unlabeled.length === 0 || console.error('  unlabeled: ' + unlabeled.join(', ')));

// a11y: no positive tabindex; every button has text or aria-label
check('no positive tabindex', !/tabindex="[1-9]/.test(html));
const btns = [...html.matchAll(/<button\b[^>]*>([\s\S]*?)<\/button>/g)];
const emptyBtns = btns.filter(m =>
    !m[1].replace(/<[^>]*>/g, '').trim() &&
    !m[0].includes('aria-label'));
check('all buttons have text or aria-label', emptyBtns.length === 0);

// ---------------------------------------------------------------------------
// 6. Tab integration — the System page actually mounts this tab: analytics.js
//    imports the module + fetches the fragment, analytics.html carries the
//    button + panel (button AFTER Apps, BEFORE Settings), ui.js dispatches
//    the #suites bookmark, and there is NO edition gate (suites ship to CE).
// ---------------------------------------------------------------------------
check('analytics.js imports initializeSuitesPage',
    /import\s*\{\s*initializeSuitesPage\s*\}\s*from\s*'\.\/suites\.js'/.test(analyticsJs));
check('analytics.js fetches pages/suites.html into the panel',
    analyticsJs.includes("fetch('/pages/suites.html')")
    && analyticsJs.includes('initializeSuitesPage()'));
check('analytics.html has the Suites tab button',
    analyticsHtml.includes('id="main-tab-suites"'));
check('analytics.html has the Suites panel',
    analyticsHtml.includes('id="main-panel-suites"'));
// order: the Suites button sits between the Apps and Settings buttons
const appsBtnAt = analyticsHtml.indexOf('id="main-tab-apps"');
const suitesBtnAt = analyticsHtml.indexOf('id="main-tab-suites"');
const settingsBtnAt = analyticsHtml.indexOf('id="main-tab-settings"');
check('Suites tab is after Apps and before Settings',
    appsBtnAt !== -1 && suitesBtnAt !== -1 && settingsBtnAt !== -1
    && appsBtnAt < suitesBtnAt && suitesBtnAt < settingsBtnAt);
check('ui.js maps #suites to the analytics page + dispatches it',
    uiJs.includes("'suites': 'analytics'")
    && /targetPageId === 'suites'/.test(uiJs)
    && uiJs.includes("initializeAnalyticsPage('suites')"));
check('Suites tab reveal has NO edition gate (CE + paid alike)', (() => {
    // The reveal block for main-tab-suites must not be wrapped in a
    // !_ceEditionAn / isPaidEdition condition (suites are not paid-only).
    const i = analyticsJs.indexOf("getElementById('main-tab-suites')");
    if (i === -1) return false;
    const window = analyticsJs.slice(Math.max(0, i - 200), i + 80);
    return !window.includes('_ceEditionAn') && !window.includes('isPaidEdition');
})());

console.log(failures === 0 ? '\nALL CHECKS PASSED' : `\n${failures} CHECK(S) FAILED`);
process.exit(failures === 0 ? 0 : 1);
