// BUG-FILES-PREVIEW-SHARE-BTN-1128 — jsdom proof (real-browser-equivalent DOM)
// that on the Files page the Share button is interactable as soon as the preview
// opens: the row-click handler unhides the preview panel SYNCHRONOUSLY (pre-fix
// openPreview() awaited the marking-banner capability check before unhiding
// #preview-active, so the panel — header, tabs and the Share button loadPreviewPermissions()
// fills — stayed display:none while it rendered; CPU4-RC5-FILE-ACL-UI-CHECK F-3),
// and after the Permissions tab is activated the shipped actions block puts a
// visible, click-bound #preview-share-btn in the actions div with NO await in
// between. The test extracts the SHIPPED blocks from js/files.js (the unhide
// block by its BUG marker, the actionsDiv block from loadPreviewPermissions,
// the tab-activation toggle line) and runs them against a jsdom document parsed
// from the shipped pages/files.html — red on the pre-fix source (marker missing
// -> locate assert fails; #preview-active keeps `hidden`), green after.
//   node --test CORE/Dashboard/tests/files-preview-share-btn-immediate.check.js
'use strict';
// Loader note (11-28): CORE/Dashboard/tests/package.json now declares
// { "type": "module" } (commit 3b36ca9e97, TTEST-DASH-FX162-IDLE-WARNING-1128), so a
// bare require() in this folder is a ReferenceError. This file therefore loads as
// ESM and re-creates require() with createRequire — behaviour-identical, and it
// keeps the existing assertions untouched.
import assert from 'node:assert';
import { test } from 'node:test';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const requireCjs = createRequire(__dirname + '/');

const filesSrc = fs.readFileSync(path.join(__dirname, '..', 'js', 'files.js'), 'utf8');
const previewSrc = fs.readFileSync(path.join(__dirname, '..', 'js', 'file-preview.js'), 'utf8');
const pageHtml = fs.readFileSync(path.join(__dirname, '..', 'pages', 'files.html'), 'utf8');

function loadJSDOM() {
    const candidates = [
        path.join(__dirname, '..', '..', 'WorkflowBuilder', 'node_modules', 'jsdom'),
        path.join(__dirname, '..', '..', '..', 'WorkflowBuilder', 'node_modules', 'jsdom'),
    ];
    let last;
    for (const p of candidates) { try { return requireCjs(p); } catch (e) { last = e; } }
    throw last;
}
const JSDOM = loadJSDOM().JSDOM;

// Brace-matched block whose '{' is at `open`.
function blockAt(src, open) {
    let depth = 0;
    for (let i = open; i < src.length; i++) {
        if (src[i] === '{') depth++;
        else if (src[i] === '}') { depth--; if (!depth) return src.slice(open, i + 1); }
    }
    throw new Error('unbalanced braces');
}

test('(a) files.js parses and carries the synchronous panel-unhide block', () => {
    const classic = filesSrc.replace(/^import[^\n]*$/gm, '').replace(/^export /gm, '');
    assert.doesNotThrow(() => new vm.Script(classic, { filename: 'files.js' }));
    assert.ok(filesSrc.includes('BUG-FILES-PREVIEW-SHARE-BTN-1128'),
        'the synchronous panel-unhide block (BUG marker) is missing from files.js');
});

test('(b) row click -> panel visible, button exists, tab activation -> visible click-bound Share', async () => {
    // 1. Shipped unhide block from the row-click handler (synchronous, before openPreview()).
    const unhideStart = filesSrc.indexOf("const previewPlaceholder = document.getElementById('preview-placeholder');");
    const unhideEndMark = "if (previewActive) previewActive.classList.remove('hidden');";
    const unhideEnd = filesSrc.indexOf(unhideEndMark);
    assert.ok(unhideStart >= 0 && unhideEnd > unhideStart, 'unhide block not found in files.js');
    const unhideBlock = filesSrc.slice(unhideStart, unhideEnd + unhideEndMark.length);

    // 2. Shipped actions-div block from loadPreviewPermissions (button fill +
    //    click bind; runs BEFORE that fn's first await -> synchronous).
    const fnAt = filesSrc.indexOf('async function loadPreviewPermissions(cogId) {');
    assert.ok(fnAt >= 0, 'loadPreviewPermissions not found');
    const ifAt = filesSrc.indexOf('if (actionsDiv) {', fnAt);
    assert.ok(ifAt >= 0, 'actionsDiv block not found');
    const actionsBlock = blockAt(filesSrc, filesSrc.indexOf('{', ifAt));

    // 3. Shipped tab-activation toggle line (Permissions tab click handler).
    const toggleMark = "document.getElementById('permissions-tab-content').classList.toggle('hidden', target !== 'permissions');";
    const toggleAt = filesSrc.indexOf(toggleMark);
    assert.ok(toggleAt >= 0, 'permissions-tab toggle line not found');
    const toggleLine = filesSrc.slice(toggleAt, toggleAt + toggleMark.length);

    // 4. Real jsdom document from the shipped page markup: #preview-active and
    //    #permissions-tab-content start with the `hidden` class (display:none).
    const dom = new JSDOM(pageHtml);
    const document = dom.window.document;
    assert.ok(document.getElementById('preview-active').classList.contains('hidden'),
        'fixture: #preview-active must start hidden in the shipped markup');

    // Capture addEventListener handlers (jsdom never dispatches click events):
    // patch the element prototypes (div AND button: jsdom gives each tag its own
    // class prototype) so the shipped ?.addEventListener calls record their
    // handlers on the element they attach to.
    const listenerFn = function (type, fn) {
        if (!this.__mcwListeners) this.__mcwListeners = [];
        this.__mcwListeners.push({ type, fn });
    };
    for (const tag of ['div', 'button', 'h4', 'p', 'h3']) {
        const proto = Object.getPrototypeOf(document.querySelector(tag));
        proto.addEventListener = listenerFn;
    }

    let shareOpened = null, bulkCalled = false;
    const sandbox = {
        document,
        actionsDiv: document.getElementById('preview-perm-actions'),
        selectedCogIds: new Set([42]),           // single selection -> single-file share
        _previewCogId: 42, _previewCogName: 'clip.mp4', _previewOwnerId: 'u1', _currentUserId: 'u1',
        openShareModal: (id, name, opts) => { shareOpened = { id, name }; },
        handleBulkShare: () => { bulkCalled = true; },
        loadPreviewPermissions: () => {},
        openPreview: () => {},
        console: { debug: () => {}, log: () => {} },
    };

    // --- the row click: unhide synchronously, then openPreview + loadPreviewPermissions
    vm.runInNewContext(unhideBlock, sandbox, { filename: 'files-row-click.js' });
    // panel visible the moment the row click lands (pre-fix: still hidden here)
    assert.ok(!document.getElementById('preview-active').classList.contains('hidden'),
        '#preview-active still hidden after the row-click unhide block');
    vm.runInNewContext(actionsBlock, sandbox, { filename: 'files-actions.js' });

    // (b1) the button exists right after the row click handler ran
    const btn = document.querySelector('#preview-share-btn');
    assert.ok(btn, 'no #preview-share-btn after the row click handler ran');
    // (b2) its click listener is bound and opens the share flow
    const click = (btn.__mcwListeners || []).find((l) => l.type === 'click');
    assert.ok(click, 'no click listener bound on #preview-share-btn');
    click.fn();
    assert.ok(shareOpened && shareOpened.id === 42, 'click did not open the share flow');
    assert.ok(!bulkCalled, 'single selection must not take the bulk-share path');

    // --- the user activates the Permissions tab (shipped toggle line)
    vm.runInNewContext(`{ const target = 'permissions'; ${toggleLine} }`, sandbox, { filename: 'files-tab.js' });
    // (b3) not display:none: no `hidden` class on the button or any ancestor
    for (let el = btn; el && el !== document.documentElement; el = el.parentElement) {
        assert.ok(!el.classList.contains('hidden'),
            `ancestor ${el.id || el.tagName} still carries the hidden class (display:none)`);
    }
});

// ---------------------------------------------------------------------------
// BUG-FILE-PREVIEW-UNHIDE-BEFORE-AWAIT-1128 — the hazard itself, in file-preview.js.
// openPreview() is async and its FIRST await was `_canClearMarking()` (which awaits
// meApi.get() on /me, file-preview.js:319) inside the loadAssetMarkingBanner(...)
// call, so populateDetailsTab(), the #preview-active unhide, the filename set and
// the loading state all waited on that fetch. The (b) case above only proves the
// Files row-click workaround; these two cases prove openPreview() itself paints
// synchronously for ANY caller.
// ---------------------------------------------------------------------------

const OPEN_SIG = 'export async function openPreview(item)';
const CLOSE_MARK = 'export function closePreview';
const UNHIDE_MARK = "if (active) active.classList.remove('hidden');";
const BANNER_MARK = 'loadAssetMarkingBanner(item.id, () => currentPreviewCogId === item.id,';

// The shipped openPreview() source, sliced between its signature and the next
// top-level export (closePreview) — no brace matching needed, so template
// literals inside the body cannot throw the slice off.
function shippedOpenPreview() {
    const at = previewSrc.indexOf(OPEN_SIG);
    assert.notEqual(at, -1, 'openPreview signature must exist in file-preview.js');
    const end = previewSrc.indexOf(CLOSE_MARK, at);
    assert.notEqual(end, -1, 'closePreview must follow openPreview');
    return previewSrc.slice(at, end);
}

test('(c) openPreview source order: every paint step precedes the marking await', () => {
    const body = shippedOpenPreview();
    assert.ok(body.includes('BUG-FILE-PREVIEW-UNHIDE-BEFORE-AWAIT-1128'),
        'the reorder marker is missing from openPreview()');
    const unhideAt = body.indexOf(UNHIDE_MARK);
    const bannerAt = body.indexOf(BANNER_MARK);
    assert.ok(unhideAt >= 0, 'the #preview-active unhide block is not in openPreview()');
    assert.ok(bannerAt >= 0, 'the guarded banner call is not in openPreview()');
    // the await lives inside the banner call, so anything that must paint
    // synchronously has to sit BEFORE it.
    assert.ok(unhideAt < bannerAt, 'the panel unhide must precede the marking-capability await');
    for (const m of ['populateDetailsTab();',
                     "filenameEl.textContent = item.name || 'Preview';",
                     'cleanupRenderer();']) {
        const at = body.indexOf(m);
        assert.ok(at >= 0, `${m} missing from openPreview()`);
        assert.ok(at < bannerAt, `${m} must run before the await`);
    }
    // unchanged by the fix: the re-open guard and the banner's current-cog guard
    assert.ok(body.includes('if (currentPreviewCogId === item.id) return;'), 're-open guard changed');
    assert.ok(body.includes('() => currentPreviewCogId === item.id'), 'banner current-cog guard changed');
});

test('(d) /me never resolves: panel already visible when openPreview() returns', () => {
    const dom = new JSDOM(pageHtml);
    const document = dom.window.document;
    assert.ok(document.getElementById('preview-active').classList.contains('hidden'),
        'fixture: #preview-active must start hidden in the shipped markup');
    assert.ok(!document.getElementById('preview-placeholder').classList.contains('hidden'),
        'fixture: #preview-placeholder must start visible in the shipped markup');

    // The shipped capability predicate, with meApi.get() stubbed as a promise
    // that NEVER resolves — the exact hazard condition (slow /me).
    const capAt = previewSrc.indexOf('async function _canClearMarking()');
    assert.notEqual(capAt, -1, '_canClearMarking must exist');
    const capFn = previewSrc.slice(capAt, previewSrc.indexOf('\n}', capAt) + 2);
    assert.ok(capFn.includes('await meApi.get()'), 'shipped _canClearMarking must await meApi.get()');

    let bannerCalled = false;
    const sandbox = {
        document,
        currentPreviewCogId: null,
        _currentItem: null,
        _currentUserCanClearMarking: null,
        meApi: { get: () => new Promise(() => {}) },   // never resolves
        _resetMediaInfo: () => {},
        populateDetailsTab: () => {},
        cleanupRenderer: () => {},
        loadAssetMarkingBanner: () => { bannerCalled = true; },
        console: { debug: () => {}, log: () => {} },
    };
    // Shipped predicate + shipped openPreview(), then CALL it WITHOUT awaiting:
    // everything after the await is unreachable while /me is parked.
    const script = `${capFn}\n${shippedOpenPreview().replace('export async function', 'async function')}\nopenPreview({ id: 42, name: 'clip.mp4', cog_type: 'file' });`;
    vm.runInNewContext(script, sandbox, { filename: 'file-preview-openPreview.js' });

    // (d1) the active panel is ALREADY visible, the placeholder ALREADY hidden
    assert.ok(!document.getElementById('preview-active').classList.contains('hidden'),
        '#preview-active still hidden right after openPreview() was called (await came first)');
    assert.ok(document.getElementById('preview-placeholder').classList.contains('hidden'),
        '#preview-placeholder not hidden right after openPreview() was called');
    // (d2) header + loading state painted synchronously
    assert.strictEqual(document.getElementById('preview-filename').textContent, 'clip.mp4',
        'filename must be set before the await');
    assert.ok(document.getElementById('preview-content').innerHTML.includes('animate-spin'),
        'the loading state must be painted before the await');
    // (d3) the banner still waits on the capability verdict (and keeps its guard)
    assert.ok(!bannerCalled, 'loadAssetMarkingBanner must not run before the capability await');
});
