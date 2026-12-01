// V112-INTEGRATIONS-PAGE-FIX-1130 — structure pin for the Settings > Integrations
// page redesign (owner 11-30: "the connect buttons don't work and it doesn't look
// good at all"). Static guards only (no DOM): the containers pages/settings.html
// ships, and the layout/behavior the three panel modules must now produce.
//
//   node CORE/Dashboard/tests/integrations-page-structure.check.js
//
// Pinned:
//   * settings.html keeps the three panel containers (int-oauth-connections,
//     int-budgets, and NO int-k8s-clusters markup — k8s-clusters.js builds its
//     own host, see its own check), and the Integrations panel carries no
//     <script> tag (innerHTML mount never executes one);
//   * settings-oauth-connections.js: providers render inside an
//     oauth-providers-grid (responsive grid), a not-configured provider gets an
//     inline oauth-provider-setup message naming the exact Vault secrets, the
//     connections host shows an oauth-connections-empty state instead of bare
//     table headers, and the whole panel sits in an oauth-connections-card;
//   * k8s-clusters.js: empty list -> k8s-clusters-empty state (no bare header
//     row), card wrapper k8s-card;
//   * settings-budgets.js: card wrapper budgets-card, keeps its existing
//     "No caps set yet" empty state;
//   * every existing id/function the other checks pin stays present (the
//     redesign moved parents, never ids).
'use strict';
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const oauth = fs.readFileSync(path.join(__dirname, '..', 'js', 'settings-oauth-connections.js'), 'utf8');
const k8s = fs.readFileSync(path.join(__dirname, '..', 'js', 'k8s-clusters.js'), 'utf8');
const budgets = fs.readFileSync(path.join(__dirname, '..', 'js', 'settings-budgets.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '..', 'pages', 'settings.html'), 'utf8');

(function() {
  const at = html.indexOf('<div id="main-panel-integrations"');
  assert.ok(at >= 0, 'Integrations panel must exist');
  const next = html.indexOf('<div id="main-panel-storage"', at);
  assert.ok(next > at, 'Integrations panel end anchor must exist');
  const panel = html.slice(at, next);
  assert.ok((panel.match(/id="int-oauth-connections"/g) || []).length === 1, 'exactly one int-oauth-connections container');
  assert.ok((panel.match(/id="int-budgets"/g) || []).length === 1, 'exactly one int-budgets container');
  assert.ok(!/id="int-k8s-clusters"/.test(panel), 'no int-k8s-clusters markup (module builds its host)');
  assert.ok((panel.match(/<script/g) || []).length === 0, 'no <script> tag in the Integrations panel');
  assert.ok(/id="int-smtp-provider"/.test(panel) && /id="smtp-config-form"/.test(panel), 'SMTP form ids intact');
})();

(function() {
  assert.ok(/oauth-providers-grid/.test(oauth), 'providers render inside a responsive grid');
  assert.ok(/grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3/.test(oauth), 'grid classes present');
  assert.ok(/oauth-provider-setup/.test(oauth), 'not-configured provider gets an inline setup message');
  assert.ok(/oauth_client_id_\$\{name\}.*oauth_client_secret_\$\{name\}/s.test(oauth), 'setup message names the exact Vault secrets');
  assert.ok(/oauth-connections-empty/.test(oauth), 'connections host has an empty state');
  assert.ok(/No connections yet/.test(oauth), 'empty-state text present');
  assert.ok(/oauth-connections-card/.test(oauth), 'panel wrapped in a card');
  // existing behavior intact
  assert.ok(/btn\.disabled = true;/.test(oauth) && /btn\.title = /.test(oauth), 'not-configured Connect stays disabled + tooltip');
  assert.ok(/_oauthConnect\(name\)/.test(oauth), 'configured provider wires a Connect click');
  assert.ok(/oauth-provider-row/.test(oauth), 'provider rows keep their class (pinned by settings-oauth-connections.check.js)');
})();

(function() {
  assert.ok(/k8s-clusters-empty/.test(k8s), 'k8s empty list gets an empty state');
  assert.ok(/No clusters registered yet/.test(k8s), 'k8s empty-state text present');
  assert.ok(/k8s-card/.test(k8s), 'k8s panel wrapped in a card');
  assert.ok(/_k8sRenderClusters\(host, rows, isAdmin\)/.test(k8s), 'render call intact');
})();

(function() {
  assert.ok(/budgets-card/.test(budgets), 'budgets panel wrapped in a card');
  assert.ok(/No caps set yet/.test(budgets), 'budgets keeps its empty state');
  assert.ok(/budgets-table-host/.test(budgets), 'budgets table host intact');
})();

console.log('integrations-page-structure.check.js: all assertions passed');
