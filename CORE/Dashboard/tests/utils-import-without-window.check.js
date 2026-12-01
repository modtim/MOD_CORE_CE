// FIX-DASH-UTILS-WINDOW-GUARD-1128 — js/utils.js must import OUTSIDE a browser.
// FIX-DASHBOARD-SHARED-COPY-HELPER (fa82e042f0) added the bare top-level write
// `window.modCopyText = modCopyText;` (utils.js:166), so any node ESM check that
// STATICALLY imports a module chain reaching utils.js died with
// `ReferenceError: window is not defined` before its stub globals ran
// (TTEST-DASH-KEEPRUN-IDLE-GROUP-1128 F-1; idleDeadlineSlidesWithActivity.check.js
// had to fall back to a dynamic import).
//
//   node CORE/Dashboard/tests/utils-import-without-window.check.js
//   (harness: r9700-run.sh nodetest Dashboard tests/utils-import-without-window.check.js)
//
// The STATIC import below is evaluated BEFORE any statement in this file runs,
// and plain node has no `window` global — so the import itself is the proof.
// Then a stub globalThis.window = {} is installed and the module is re-imported
// with a cache-busting query (?w=1) to prove the guarded write still publishes
// the helper to window in a browser-like context.

import * as utils from '../js/utils.js';

let failures = 0;
function check(name, cond) {
    if (cond) { console.log(`ok   ${name}`); }
    else { failures++; console.error(`FAIL ${name}`); }
}

// 1) the static import above evaluated with no window: assert the precondition
//    still holds and the module loaded.
check('no window global exists in plain node (the static import survived it)',
    typeof globalThis.window === 'undefined');
check('utils.js exports modCopyText as a function',
    typeof utils.modCopyText === 'function');

// 2) browser-like context: stub window, re-import with a cache-busting query so
//    the module is evaluated a second time (fresh instance, window now defined).
globalThis.window = {};
const rebound = await import('../js/utils.js?w=1');
check('re-import with window defined succeeds',
    typeof rebound.modCopyText === 'function');
check('window.modCopyText is published on the guarded write',
    typeof globalThis.window.modCopyText === 'function');
// (?w=1) is a SECOND module instance, so its export is a different function OBJECT
// from the first import; "the same function" means the same one within THIS instance.
check('window.modCopyText is the same function as the re-imported export',
    globalThis.window.modCopyText === rebound.modCopyText);

if (failures) { console.error(`\n${failures} check(s) FAILED`); process.exit(1); }
console.log('\nall checks passed');
