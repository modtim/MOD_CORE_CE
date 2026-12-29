'use strict';
// FIX-WORKER-MANIFEST-VERSION-CE-113-1203 [V:1.1.3]: the Workers page must
// never render an amber "-> ce" (or any non-version string) as the latest
// version; a real newer semver still renders.
//   node --test CORE/Dashboard/tests/worker-version-badge-non-semver.check.js
const assert = require('node:assert');
const test = require('node:test');
const fs = require('fs');
const path = require('path');

const src = fs.readFileSync(path.join(__dirname, '..', 'js', 'workers.js'), 'utf8');
const start = src.indexOf('function getVersionBadge(worker)');
assert.ok(start > 0, 'getVersionBadge not found');
const end = src.indexOf('\n}\n', start) + 2;
const fnSrc = src.slice(start, end);
const esc = (x) => String(x).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
// 1.1.5: getVersionBadge orders versions with _semverGreater (a worker AHEAD of the
// published release must not show an update arrow), so the sandbox needs it too.
const sgStart = src.indexOf('function _semverGreater(');
assert.ok(sgStart > 0, '_semverGreater not found');
const sgSrc = src.slice(sgStart, src.indexOf('\n}\n', sgStart) + 2);
const getVersionBadge = new Function('_latestRelease', 'escapeHtml',
    sgSrc + fnSrc + '\nreturn getVersionBadge;')({}, esc);

test('non-version latest renders plain version, no arrow', () => {
    for (const bad of ['ce', 'dev', 'docker', 'fivekproject-733-ge109fd2e', '<b>x</b>']) {
        const html = getVersionBadge({ agent_version: 'v1.1.3', latest_agent_version: bad });
        assert.ok(!html.includes('→'), `arrow rendered for ${bad}: ${html}`);
        assert.ok(!html.includes('amber'), `amber badge for ${bad}`);
        assert.ok(html.includes('v1.1.3'));
    }
});

test('real newer semver still shows the amber update arrow', () => {
    const html = getVersionBadge({ agent_version: 'v1.1.2', latest_agent_version: 'v1.1.3' });
    assert.ok(html.includes('→ v1.1.3') && html.includes('amber'));
});

test('same version is plain', () => {
    const html = getVersionBadge({ agent_version: 'v1.1.3', latest_agent_version: 'v1.1.3' });
    assert.ok(!html.includes('→'));
});
