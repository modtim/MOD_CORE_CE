'use strict';
// FIX-WF-RUN-LOGS-DETAILS-113-1203 [V:1.1.3] (Tim hand-test 12-03, cpu4 cand 1):
// Logs -> Records -> Workflow Runs showed the Outcome column but no Details
// button. Cause: since BUG.B27b the table has 9 columns; the Actions column
// (the only place the Details button lives) is the LAST one, inside an
// overflow-x-auto wrapper, so on a normal-width window it is scrolled off the
// right edge until something (view/layout change) reflows the page.
// Fix: the Actions/Logs cell is sticky to the right edge in BOTH log tables,
// so Details is always on screen, and a Workflow Runs row click opens Details.
//
//   node CORE/Dashboard/tests/fix-wf-run-logs-details-113.check.js
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(ROOT, 'pages', 'logs.html'), 'utf8');
const js = fs.readFileSync(path.join(ROOT, 'js', 'logs.js'), 'utf8');

const stickyRight = (cls) => /\bsticky\b/.test(cls) && /\bright-0\b/.test(cls);

// 1) last <th> of each table (Actions / Logs) is sticky-right with a solid bg.
{
    const start = html.indexOf('<!-- Workflow Runs Table -->');
    const thead = html.slice(start, html.indexOf('</thead>', start));
    const ths = [...thead.matchAll(/<th class="([^"]*)">([^<]*)<\/th>/g)];
    const last = ths[ths.length - 1];
    assert.strictEqual(last[2].trim(), 'Actions');
    assert.ok(stickyRight(last[1]) && /\bbg-gray-50\b/.test(last[1]),
        'Workflow runs: Actions <th> must be sticky right-0 with bg-gray-50');
}
{
    const m = /<th class="([^"]*)">Logs<\/th>/.exec(html);
    assert.ok(m, 'System tasks Logs <th> missing');
    assert.ok(stickyRight(m[1]) && /\bbg-gray-50\b/.test(m[1]),
        'System tasks: Logs <th> must be sticky right-0 with bg-gray-50');
}

// 2) the Details <td> in the workflow-run row is sticky right with a solid bg.
{
    const i = js.indexOf('window.logsPage.viewWorkflowRunDetails(${run.id})');
    assert.ok(i > 0, 'workflow run Details button missing');
    const tdOpen = js.lastIndexOf('<td', i);
    const tag = js.slice(tdOpen, js.indexOf('>', tdOpen));
    assert.ok(stickyRight(tag) && /\bbg-white\b/.test(tag),
        `workflow run Details <td> must be sticky right-0 bg-white, got: ${tag}`);
}
// 3) same for the system-task Details <td>.
{
    const i = js.indexOf('onclick="viewSystemTaskLogs(');
    const tdOpen = js.lastIndexOf('<td', i);
    const tag = js.slice(tdOpen, js.indexOf('>', tdOpen));
    assert.ok(stickyRight(tag) && /\bbg-white\b/.test(tag),
        `system task Details <td> must be sticky right-0 bg-white, got: ${tag}`);
}
// 4) a click on the run row (outside buttons/links) opens Details.
assert.ok(/row\.addEventListener\('click'[\s\S]{0,300}viewWorkflowRunDetails\(run\.id\)/.test(js),
    'workflow run rows must open Details on click');
assert.ok(/closest\('button, a/.test(js),
    'row click must ignore clicks that land on a button/link');
console.log('PASS fix-wf-run-logs-details-113');
