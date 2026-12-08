// 12-03.APPS-ROUTES-B4-FORM-UI-114-1203 [V:1.1.4] — the Register app form's
// ADVANCED multi-service editor (the '+ Add another service' control, id
// app-route-add) on top of the 11-10 reworked one-service flow, and the
// routes payload the B3 API leg (ee6572f5cf) accepts.
//
// Static source checks over js/apps.js PLUS direct evaluation of the two pure
// helpers (_targetPayload, _resolveService). No browser. Same style as
// apps-auth-config-chip.check.js / apps-edge-caddy-block.check.js: failures are
// COLLECTED so the old-file proof run prints an exact F count; the final
// assert.ok is the rc gate.
//
//   node --test CORE/Dashboard/tests/apps-multi-route-form.check.js

'use strict';
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const os = require('os');
const { execFileSync } = require('node:child_process');

const ROOT = path.join(__dirname, '..');            // CORE/Dashboard
const js = fs.readFileSync(path.join(ROOT, 'js', 'apps.js'), 'utf8');

let N = 0;
const fails = [];
const soft = (name, cond) => { N += 1; if (!cond) fails.push(name); };

function extractFn(name) {
    const start = js.indexOf(`function ${name}(`);
    if (start < 0) return '';
    const end = js.indexOf('\n}\n', start);
    return js.slice(start, end + 3);
}

// --- C1) the control exists, is labelled, and starts collapsed -------------
soft('C1 id app-route-add', /id="app-route-add"/.test(js));
soft('C1 labelled advanced', /Add more services \(advanced\)/.test(js));
soft('C1 starts collapsed', /id="app-route-add"[^>]*aria-expanded="false"[^>]*aria-controls="app-route-rows"/.test(js));
soft('C1 rows panel hidden by default', /id="app-route-rows" class="mt-2 hidden"/.test(js));
soft('C1 rows list container', /id="app-route-row-list"/.test(js));
soft('C1 root route labelled', js.includes("ROOT route '/'"));
soft('C1 one-service default text kept',
    js.includes('An app opens ONE service. Pick it here; the rest of the stack stays private.'));
soft('C1 advanced block is inside the stack fields',
    js.indexOf('id="app-route-add"') < js.indexOf('id="app-target-url-fields"'));

// --- C2) _targetPayload: legacy payload byte-for-byte with NO rows ---------
const payloadSrc = extractFn('_targetPayload');
const resolveSrc = extractFn('_resolveService');
soft('C2 _targetPayload present', !!payloadSrc);
soft('C2 _resolveService present', !!resolveSrc);

const otherOptSrc = extractFn('_otherOptionHtml');
// A fake document: id -> a control whose .value is given.
const ctl = (v) => ({ value: v });
const docFor = (map) => ({ getElementById: (id) => map[id] || ctl('') });

// Calls the REAL _targetPayload from the source text against a stub document.
const withDoc = (map, kind, rows) => {
    const g = new Function(`const _OTHER_SERVICE = '__other__';\n${resolveSrc}\n${otherOptSrc}\n${payloadSrc}\nreturn _targetPayload;`)();
    global.document = map;
    try { return g(kind, rows); } finally { delete global.document; }
};
const legacy = withDoc(docFor({ 'app-target-stack': ctl('7'),
                                'app-target-service': ctl('web'),
                                'app-target-port': ctl('8000') }), 'stack-service', []);
soft('C2 legacy keys exact',
    JSON.stringify(Object.keys(legacy)) === '["target_kind","stack_id","stack_service","stack_port"]');
soft('C2 legacy values', legacy.stack_id === 7 && legacy.stack_service === 'web' && legacy.stack_port === 8000);
soft('C2 no routes key with no rows', !('routes' in legacy));
soft('C2 rows arg optional', !('routes' in withDoc(docFor({ 'app-target-service': ctl('web') }), 'stack-service', undefined)));

const rows = [{ path_prefix: '/api', service: 'api', port: 9000 }];
const withRows = withDoc(docFor({ 'app-target-stack': ctl('7'),
                                  'app-target-service': ctl('web'), 'app-target-port': ctl('8000') }),
    'stack-service', rows);
soft('C2 routes emitted with rows', Array.isArray(withRows.routes) && withRows.routes.length === 2);
soft('C2 root route first', withRows.routes[0].path_prefix === '/'
    && withRows.routes[0].service === 'web' && withRows.routes[0].port === 8000);
soft('C2 extra row second', withRows.routes[1].path_prefix === '/api'
    && withRows.routes[1].service === 'api' && withRows.routes[1].port === 9000);
soft('C2 legacy columns still sent', withRows.stack_service === 'web' && withRows.stack_port === 8000);
soft('C2 external-url payload unchanged',
    JSON.stringify(Object.keys(withDoc(docFor({ 'app-target-url': ctl('https://x.example') }),
        'external-url', rows))) === '["target_kind","external_url"]');

// --- C3) client-side checks before submit ---------------------------------
soft('C3 prefix must start with /', /must start with '\/'/.test(js));
soft('C3 no spaces rule', /must not contain spaces/.test(js));
soft('C3 duplicate prefix rule', /is used twice/.test(js));
soft('C3 port range rule', /Enter the port for '[^']*' \(1 to 65535\)\./.test(js));
soft('C3 root always counted as seen', /const seen = \['\/'\]/.test(js));
soft('C3 row check runs before submit', /const rowBad = routeRowProblems\(\);/.test(js));
soft('C3 server stays authority', /bad_routes/.test(js));
soft('C3 rows sent through payload', /\.\.\._targetPayload\(kind, routeRowsPayload\(\)\)/.test(js));

// --- C4) no innerHTML of a user-derived route value -----------------------
const _advStart = js.indexOf('const routeRowsBox');
const _advEnd = js.indexOf('// The summary card always mirrors', _advStart);
const advRegion = _advStart >= 0 && _advEnd > _advStart ? js.slice(_advStart, _advEnd) : '';
soft('C4 advanced region found', advRegion.length > 500);
soft('C4 no innerHTML of a value', !/innerHTML\s*=\s*[^`]*\$\{[^}]*(prefixInput|portInput|otherInput|prefill|\.value)/.test(advRegion));
soft('C4 prefix uses value/textContent', /prefixInput\.value = prefill\.path_prefix/.test(advRegion));
soft('C4 labels via textContent', /l\.textContent = text;/.test(advRegion));
soft('C4 remove button textContent', /removeBtn\.textContent = 'Remove this service'/.test(advRegion));
soft('C4 options escaped', /<option value="\$\{escapeHtml\(nm\)\}">/.test(advRegion));

// --- C5) rows reuse the root control's service list + Other option --------
soft('C5 same service list', /_servicesForStack\(stack\)/.test(advRegion));
soft('C5 same Other option', /_otherOptionHtml\(\)/.test(advRegion));
soft('C5 Other option defined once', /function _otherOptionHtml\(\)/.test(js));
soft('C5 row service select', /svcSel\.setAttribute\('class', inCls\)/.test(advRegion));
soft('C5 remove button exists', /removeBtn/.test(advRegion));
soft('C5 prefill on edit for >1 routes', /app\.routes\.length > 1/.test(advRegion));
soft('C5 root route never a removable row', /r\.path_prefix !== '\/'/.test(advRegion));

// --- C6) contrast: neutral classes only, no green, no 400/500 gray --------
const rowCard = (advRegion.match(/rowEl\.setAttribute\('class', '([^']*)'\)/) || [])[1] || '';
soft('C6 row card neutral', /bg-gray-50/.test(rowCard) && /text-gray-800|border-gray-300/.test(rowCard));
soft('C6 no green classes in advanced region', !/green/.test(advRegion));
soft('C6 no green in the new markup', !/green/.test(js.slice(js.indexOf('id="app-route-add"'), js.indexOf('id="app-target-url-fields"'))));
soft('C6 no text-gray-400/500 in new markup',
    !/text-gray-400|text-gray-500/.test(js.slice(js.indexOf('id="app-route-add"'), js.indexOf('id="app-target-url-fields"'))));
soft('C6 row labels gray-700', /labelCls = 'block text-sm font-medium text-gray-700'/.test(advRegion));
soft('C6 rows fit narrow modal (3 cols)', /grid grid-cols-3 gap-2/.test(advRegion));

// --- C7) still valid ES module -------------------------------------------
const tmp = path.join(os.tmpdir(), `b4-apps-syntax-${process.pid}.mjs`);
fs.writeFileSync(tmp, js);
let jsErr = null;
try {
    execFileSync(process.execPath, ['--check', tmp], { stdio: ['pipe', 'pipe', 'pipe'] });
} catch (e) {
    jsErr = String(e && (e.stderr || e.message));
} finally {
    fs.unlinkSync(tmp);
}
soft('C7 syntax', !jsErr);

if (fails.length) {
    console.log(`FAILED (${fails.length}): ${fails.join(', ')}`);
    if (jsErr) console.log(`syntax: ${(jsErr || '').split('\n')[0] || 'unknown'}`);
}
assert.ok(fails.length === 0,
    `apps-multi-route-form.check.js: ${fails.length} failed — ${fails.join('; ') || 'none'}`);
console.log(`apps-multi-route-form.check.js: ${N - fails.length}/${N} assertions — All assertions passed`);
