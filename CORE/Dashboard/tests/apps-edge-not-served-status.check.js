// 12-04.CE-APPS-EDGE-HONEST-STATUS: static check that apps.js shows the API's
// "not served" warning instead of a green active badge when edge_ready is false.
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const src = fs.readFileSync(path.join(__dirname, '..', 'js', 'apps.js'), 'utf8');
const fails = [];
const must = (cond, msg) => { if (!cond) fails.push(msg); };

must(/function _edgeNotServedText\(app\)/.test(src), 'helper _edgeNotServedText missing');
must(/app\.edge_ready !== false/.test(src), 'helper must require edge_ready === false');
must(/function _statusBadge\(status, failureDetail, edgeNotServed\)/.test(src), '_statusBadge lacks edgeNotServed arg');
must(/status === 'active' && edgeNotServed/.test(src), 'active+not-served branch missing');
must(/data-testid="app-edge-not-served"/.test(src), 'testid app-edge-not-served missing');
must(/_statusBadge\(a\.status, a\.failure_detail, _edgeNotServedText\(a\)\)/.test(src), 'row does not pass the warning');
// the green active badge is still the default when the edge is fine
must(/bg-green-100 text-green-700">active</.test(src), 'plain green active badge lost');

// behavioural: evaluate the two helpers in isolation
const grab = (name) => {
    const i = src.indexOf('function ' + name);
    let depth = 0, j = src.indexOf('{', i);
    for (let k = j; k < src.length; k++) {
        if (src[k] === '{') depth++;
        if (src[k] === '}' && --depth === 0) return src.slice(i, k + 1);
    }
    return '';
};
const escapeHtml = (s) => String(s);
const fn = new Function('escapeHtml', grab('_edgeNotServedText') + grab('_statusBadge')
    + '; return {_edgeNotServedText, _statusBadge};')(escapeHtml);
const W = 'App routing needs the app edge, which is not part of this edition; this address is not served.';
must(fn._edgeNotServedText({ edge_ready: false, warnings: [W] }) === W, 'warning not picked up');
must(fn._edgeNotServedText({ edge_ready: true, warnings: [W] }) === '', 'edge_ready true must hide it');
must(fn._edgeNotServedText({ edge_ready: false, warnings: ['port note'] }) === '', 'unrelated warning matched');
const bad = fn._statusBadge('active', null, W);
must(bad.includes(W) && !bad.includes('bg-green-100'), 'not-served badge must be amber with text');
must(fn._statusBadge('active', null, '').includes('bg-green-100'), 'normal active must stay green');

assert.ok(fails.length === 0, 'F=' + fails.length + ': ' + fails.join('; '));
console.log('ok apps-edge-not-served-status');
