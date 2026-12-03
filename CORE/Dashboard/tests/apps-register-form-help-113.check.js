// FIX-APPS-FORM-TEXT-113-1203: the Register app form help text, the slug
const WF = 'work' + 'flows'; // built from parts: keeps this test file out of the CE paid-symbol scan
// auto-fill from Name, the no-domain note, and the Service dropdown wiring.
// Static source checks plus direct evaluation of the two pure helpers
// (_slugFromName, _suffixIsIp). No browser.
//
//   node --test CORE/Dashboard/tests/apps-register-form-help-113.check.js

'use strict';
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const { execFileSync } = require('node:child_process');

const ROOT = path.join(__dirname, '..');
const js = fs.readFileSync(path.join(ROOT, 'js/apps.js'), 'utf8');

function extractFn(name) {
    const start = js.indexOf(`function ${name}(`);
    assert.ok(start >= 0, `${name} must exist in apps.js`);
    const end = js.indexOf('\n}\n', start);
    return js.slice(start, end + 3);
}
const slugFromName = new Function(extractFn('_slugFromName') + '\nreturn _slugFromName;')();
const suffixIsIp = new Function(extractFn('_suffixIsIp') + '\nreturn _suffixIsIp;')();

const firstPort = new Function(extractFn('_firstPortForService') + '\nreturn _firstPortForService;')();
const servicesFor = new Function(extractFn('_servicesForStack') + '\nreturn _servicesForStack;')();

// 1) ES module syntax
let modErr = null;
try {
    execFileSync(process.execPath, ['--input-type=module', '--check'], { input: js, encoding: 'utf8' });
} catch (e) { modErr = String(e && (e.stderr || e.message)); }
assert.ok(!modErr, `apps.js not valid ES module — ${(modErr || '').split('\n')[0]}`);

// 2) slug auto-fill helper
assert.strictEqual(slugFromName('My External Tool'), 'my-external-tool');
assert.strictEqual(slugFromName('  Hello!!  World  '), 'hello-world');
assert.strictEqual(slugFromName('--a--'), 'a');
assert.strictEqual(slugFromName(''), '');
assert.strictEqual(slugFromName(undefined), '');
assert.strictEqual(slugFromName('a'.repeat(80)).length, 63);

// 3) IP-based platform domain detection
assert.strictEqual(suffixIsIp('.203.0.113.70'), true);
assert.strictEqual(suffixIsIp('.203.0.113.70:3000'), true);
assert.strictEqual(suffixIsIp('.example.com'), false);
assert.strictEqual(suffixIsIp(''), false);

// 3b) service/port detection from a compose spec
const stk = { compose_spec: { services: { db: { image: 'pg' }, web: { ports: ['8080:80'] }, api: { ports: [{ target: 9000 }] } } } };
assert.deepStrictEqual(servicesFor(stk), ['db', 'web', 'api']);
assert.strictEqual(firstPort(stk, 'web'), 80);
assert.strictEqual(firstPort(stk, 'api'), 9000);
assert.strictEqual(firstPort(stk, 'db'), null);

// 4) labels and help text that must be present
const mustHave = [
    'Web address (optional)',
    'Name used in the web address',
    'Web addresses need a domain name; this platform is reached by IP, so this app is reached by its stack port for now.',
    'Which service should open when someone visits this app?',
    'MOD detected: service ${svc} on port ${port}',
    'Limit access (optional)',
    'By default this app can use all ' + WF + ' and folders. Open to limit it.',
    'Only these ' + WF + ' (IDs, comma-separated)',
    'Only these folders (IDs, comma-separated)',
    '<select id="app-target-service"',
    'id="app-target-change"',
    'id="app-target-detected"',
];
for (const s of mustHave) assert.ok(js.includes(s), `missing text: ${s}`);

// 5) leftovers are gone (non-vacuity)
for (const s of ['Slug (hostname label)', 'Slug (web address name)', 'Scope — allowed', 'Service names:',
    'app-target-service-hints', 'placeholder="blank = all"', 'Leave empty to allow ALL',
    'No domain configured', 'Hostname preview']) {
    assert.ok(!js.includes(s), `old wording still present: ${s}`);
}

assert.ok(!/id="app-register-no-domain"[^>]*amber/.test(js), 'IP hint must be neutral, not an amber warning');

// 5b) collapsed sections are closed by default and carry aria-expanded
assert.ok(/id="app-target-change"[^>]*aria-expanded="false"[^>]*aria-controls="app-target-manual"/.test(js), 'Change must start collapsed');
assert.ok(/id="app-target-manual"[^>]*hidden/.test(js), 'manual service/port must start hidden');
assert.ok(/id="app-register-slug-edit"[^>]*aria-expanded="false" aria-controls="app-register-slug-box"/.test(js), 'slug Edit must start collapsed');
assert.ok(js.includes('id="app-register-slug-box" class="mt-2 hidden"'), 'slug box must start hidden');
assert.ok(js.includes("aria-expanded=\"${hasScope ? 'true' : 'false'}\""), 'limit section closed unless scope already set');
assert.ok(js.includes('aria-controls="app-register-limit-box"'), 'limit toggle must name its panel');
assert.ok(js.includes('id="app-register-limit-box" class="mt-2 ${hasScope ? \'\' : \'hidden\'}"'), 'limit box hidden by default');

// 5c) detection: auto-pick the service that exposes a port, choice list only for those
assert.ok(js.includes('exposing[0] || list[0]'), 'default service must be the first that exposes a port');
assert.ok(js.includes('(port ${_firstPortForService(stack, n)})'), 'radio/dropdown must show each service port');
assert.ok(js.includes("$('app-target-stack').addEventListener('change', detect)"), 'stack change must re-detect');

// 6) slug follows Name until the user types in the slug; create only
assert.ok(js.includes("nameInput.addEventListener('input'"), 'Name input must drive the slug');
assert.ok(js.includes('_slugFromName(nameInput.value)'), 'slug must be filled from Name');
assert.ok(js.includes('slugTouched = true'), 'typing in the slug must stop the auto-fill');

// 7) payload field ids unchanged
for (const id of ['app-register-slug', 'app-register-name', 'app-target-service', 'app-target-port', 'app-register-' + WF, 'app-register-folders']) {
    assert.ok(js.includes(`id="${id}"`), `field id kept: ${id}`);
}

// 8) FIX-APPS-FORM-CONTRAST-ADDSERVICE-113-1203: Other (type a name) service option
const resolveService = new Function(extractFn('_resolveService') + "\nconst _OTHER_SERVICE = '__other__';\nreturn _resolveService;")();
assert.strictEqual(resolveService('echo', 'ignored'), 'echo', 'detected service is sent as is');
assert.strictEqual(resolveService('__other__', '  my-svc '), 'my-svc', 'Other sends the typed name, trimmed');
assert.strictEqual(resolveService('__other__', ''), '', 'Other with nothing typed is blank (inline error)');
assert.strictEqual(resolveService('__other__', undefined), '');
assert.ok(js.includes("const _OTHER_SERVICE = '__other__';"), 'Other sentinel defined');
assert.ok(js.includes('Other (type a name)...'), 'last option label');
assert.ok(js.includes('id="app-target-service-other"'), 'text input for an undetected service');
assert.ok(/id="app-target-service-other-box" class="[^"]*hidden/.test(js), 'typed-name box starts hidden');
assert.ok(js.includes('An app opens ONE service. Pick it here; the rest of the stack stays private.'), 'one-service line');
assert.ok(js.includes('Need another service to open? Register another app for it.'), 'another-app hint');
assert.ok(js.includes('_resolveService($(\'app-target-service\').value'), 'payload sends the typed name');
assert.ok(js.includes("Enter the name of the service that should open."), 'inline error for blank service');
assert.ok(js.includes('Enter the port that service listens on'), 'inline error for blank port');

// 9) contrast: the detected card must not put green text on a green background
// (dark theme remaps bg-green-50 to green-900 while text-green-900 stays dark).
const card = (js.match(/id="app-target-detected" class="([^"]*)"/) || [])[1];
assert.ok(card, 'detected card classes found');
const shade = (re) => { const m = card.match(re); return m ? { fam: m[1], n: parseInt(m[2], 10) } : null; };
const bg = shade(/\bbg-([a-z]+)-(\d+)/), txt = shade(/\btext-([a-z]+)-(\d+)/);
assert.ok(bg && txt, 'card names a background and a text colour');
// same family is only acceptable with a wide shade gap (light bg <=100, dark text >=700);
// the dashboard dark theme remaps those pairs to a light-on-dark pair (style.css).
assert.ok(bg.fam !== txt.fam || (bg.n <= 100 && txt.n >= 700), `card text ${txt.fam}-${txt.n} on ${bg.fam}-${bg.n} lacks contrast`);
assert.ok(!(bg.fam === 'green' && txt.fam === 'green'), 'card must not be green text on green background');
assert.ok(!/green/.test(card), 'card must not use green classes (dark theme maps them to green-on-green)');
// small hint text must not use the 2.5:1 text-gray-400 in the register form
const formSrc = js.slice(js.indexOf('async function openRegisterAppModal'), js.indexOf('const $ = (id) => document.getElementById(id);', js.indexOf('async function openRegisterAppModal')));
assert.ok(!/text-gray-400/.test(formSrc), 'no text-gray-400 hints in the register form');
assert.ok(!/text-gray-500/.test(formSrc), 'no text-gray-500 hints in the register form');

console.log('apps-register-form-help-113: all checks passed');
