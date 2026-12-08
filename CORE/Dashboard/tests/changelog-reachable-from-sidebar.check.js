'use strict';
// UI-READABILITY-BLOCKER-AND-CHANGELOG-LINK (1.1.4, Tim's rc2 test 7: "I can't see
// this... where is it?"). The What's New page (#changelog) was only reachable from a
// tiny grey version number. Pin: the shell has a visible "What's New" sidebar link to
// #changelog, the version badge is still a link and is no longer faint grey.
//
//   node CORE/Dashboard/tests/changelog-reachable-from-sidebar.check.js
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const shell = fs.readFileSync(path.join(__dirname, '..', 'pages', 'dashboard-shell.html'), 'utf8');

assert.ok(/<a href="#changelog" id="changelog-nav-link"[^>]*class="nav-link[^"]*"/.test(shell),
  'A1 sidebar carries a nav-link to #changelog');
assert.ok(/id="changelog-nav-link"[\s\S]{0,900}What's New/.test(shell),
  "A2 the sidebar link reads What's New");
assert.ok(!/id="changelog-nav-link"[^>]*style="display:none"/.test(shell),
  'A3 the sidebar link is not hidden');
assert.ok(/id="shell-product-version" href="#changelog"[^>]*underline/.test(shell),
  'A4 the version badge is still a #changelog link and is underlined');
assert.ok(!/id="shell-product-version"[^>]*text-gray-400/.test(shell),
  'A5 the version badge is no longer faint grey-400');
console.log('changelog-reachable-from-sidebar: ok');
