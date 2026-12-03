// WARM-DAEMON-DASHBOARD-SWITCH [V:1.1.3] check: the keep-warm daemon switch.
// Same technique as keep-warm-ui.check.js (functions extracted verbatim from
// settings.js, run against a stub DOM).  node CORE/Dashboard/tests/keep-warm-daemon-ui.check.js
'use strict';
const fs = require('fs');
const path = require('path');
const src = fs.readFileSync(path.join(__dirname, '..', 'js', 'settings.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '..', 'pages', 'settings.html'), 'utf8');

function blockAt(s, open) {
    let depth = 0;
    for (let i = open; i < s.length; i++) {
        if (s[i] === '{') depth++;
        else if (s[i] === '}') { depth--; if (!depth) return s.slice(open, i + 1); }
    }
    throw new Error('unbalanced braces');
}
function fnSrc(hdr) {
    const at = src.indexOf(hdr);
    if (at < 0) throw new Error(`${hdr} not found in settings.js (old-file state)`);
    return `${hdr} ${blockAt(src, src.indexOf('{', at + hdr.length))}`;
}
const fns = ['function _kwTenantParam()', 'function _kwHasTenant()', 'function _kwSetError(msg)',
    'function _kwSetStatus(msg)', 'async function _kwLoadRows()', 'function _kwSyncDaemonEnabled()',
    'async function _kwOnDaemonChange(checked)'].map(fnSrc).join('\n');

let failures = 0;
function check(name, cond, extra) {
    if (cond) console.log(`ok   ${name}`);
    else { failures++; console.error(`FAIL ${name}`, extra !== undefined ? extra : ''); }
}

function makeEnv(tenantId, warm, putFails) {
    const els = {}, fetched = [];
    const el = (id) => (els[id] = els[id] || {
        hidden: true, checked: false, disabled: false, innerHTML: '',
        classList: { add: (c) => { if (c === 'hidden') els[id].hidden = true; }, remove: (c) => { if (c === 'hidden') els[id].hidden = false; } },
    });
    const env = {
        document: { getElementById: (id) => el(id) },
        currentUser: { is_platform_admin: true, tenant_id: tenantId },
        _wkpEscapeHtml: (s) => String(s),
        setTimeout: () => 0,
        apiCall: async (p, opts) => {
            fetched.push({ p, opts });
            if (p === '/tenant/warm-pool') {
                if (opts && opts.method === 'PUT') { if (putFails) throw new Error('boom'); return {}; }
                return warm;
            }
            return { value: p.includes('warm_pool_enabled') ? !!warm.enabled : true };
        },
    };
    return { env, fetched, el };
}
function run(env, tail) {
    const names = Object.keys(env);
    const body = names.map((n) => `var ${n} = __env[${JSON.stringify(n)}];`).join(' ') + `\n${fns}\n${tail}`;
    return new Function('__env', body)(env);
}

(async () => {
    check('html: help text exact', html.includes("Off by default. Only nodes that declare mode: daemon and stateless are affected; each tenant's containers are never shared."));
    check('html: label exact', html.includes('Keep-warm daemon containers (nodes that declare themselves stateless)'));
    check('html: checkbox starts disabled', /id="keep-warm-daemon-enabled"[^>]*disabled/.test(html));

    let t = makeEnv(7, { enabled: false, daemon_enabled: true }, false);
    await run(t.env, 'return _kwLoadRows();');
    check('pool off: daemon row shown', t.el('keep-warm-daemon-row').hidden === false);
    check('pool off: daemon checkbox disabled', t.el('keep-warm-daemon-enabled').disabled === true);
    check('pool off: daemon checkbox reflects server value', t.el('keep-warm-daemon-enabled').checked === true);

    t = makeEnv(7, { enabled: true, daemon_enabled: false }, false);
    await run(t.env, 'return _kwLoadRows();');
    check('pool on: daemon checkbox enabled', t.el('keep-warm-daemon-enabled').disabled === false);
    check('pool on: daemon unchecked', t.el('keep-warm-daemon-enabled').checked === false);

    t = makeEnv(7, { enabled: true, daemon_enabled: false }, false);
    await run(t.env, 'return _kwLoadRows();');
    t.el('keep-warm-tenant-enabled').checked = false;
    run(t.env, '_kwSyncDaemonEnabled();');
    check('turning pool off disables daemon switch', t.el('keep-warm-daemon-enabled').disabled === true);

    t = makeEnv(null, { enabled: true, daemon_enabled: true }, false);
    await run(t.env, 'return _kwLoadRows();');
    check('no tenant: daemon row hidden', t.el('keep-warm-daemon-row').hidden === true);
    await run(t.env, 'return _kwOnDaemonChange(true);');
    check('no tenant: no PUT fires', !t.fetched.some((f) => f.opts && f.opts.method === 'PUT'));

    t = makeEnv(7, { enabled: true, daemon_enabled: false }, false);
    await run(t.env, 'return _kwOnDaemonChange(true);');
    const put = t.fetched.find((f) => f.opts && f.opts.method === 'PUT');
    check('PUT /tenant/warm-pool {daemon_enabled:true}', put && put.p === '/tenant/warm-pool' && put.opts.body === JSON.stringify({ daemon_enabled: true }), put);

    t = makeEnv(7, { enabled: true }, true);
    let threw = false;
    try { await run(t.env, 'return _kwOnDaemonChange(true);'); } catch (e) { threw = true; }
    check('PUT failure rethrows (caller reverts) and shows error', threw && t.el('keep-warm-error').hidden === false);

    t = makeEnv(7, { enabled: true }, false);
    t.env.apiCall = async (p) => { if (p === '/tenant/warm-pool') throw new Error('404'); return { value: true }; };
    await run(t.env, 'return _kwLoadRows();');
    check('GET failure hides daemon row only', t.el('keep-warm-daemon-row').hidden === true && t.el('keep-warm-tenant-row').hidden === false);

    if (failures) { console.error(`${failures} FAILED`); process.exit(1); }
    console.log('keep-warm-daemon-ui: all checks passed');
})().catch((e) => { console.error('FAIL', e); process.exit(1); });
