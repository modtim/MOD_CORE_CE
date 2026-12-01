'use strict';
// WRB.s13#17 (wizard-rebuild s13#17; spec archive/2026-11-22-wizard-rebuild/tasks.md:1377):
// "Token-refresh validation: long wizard session -> access token expires -> next API call
// auto-refreshes via authenticatedFetch."
//
// Two layers, same technique as CORE/Dashboard/tests/*.check.js (read the real source,
// strip the module's `export` keyword, evaluate it against stubs):
//   A) source-text guards: the refresh wiring is actually present in lib/api-client.ts;
//   B) behaviour simulation: a stub fetch 401s while the stored access token is expired,
//      N concurrent background polls hit it at once, and the check asserts EXACTLY ONE
//      /auth/refresh-token round-trip services all of them, every retried call then
//      succeeds, no 401 is ever handed to a caller (no blank-queue storm), and the
//      session keeps working afterwards (long session: a second expiry refreshes once
//      more; an exhausted refresh token degrades to ONE connection-lost event, not N).
//
// The TS slice is erased with literal, asserted patterns: if api-client.ts changes shape
// the check goes RED with a named pattern, never vacuously green.

const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const SRC = fs.readFileSync(path.join(__dirname, '..', 'lib', 'api-client.ts'), 'utf8');

// --- A) source-text guards -------------------------------------------------
const GUARDS = [
  ['export const ACCESS_TOKEN_KEY = "workflow_access_token";', 'access-token storage key'],
  ['export const REFRESH_TOKEN_KEY = "workflow_refresh_token";', 'refresh-token storage key'],
  ['${API_URL}/auth/refresh-token', 'BFF refresh endpoint'],
  ['if (refreshInFlight) return refreshInFlight;', 'shared in-flight refresh (dedupe)'],
  ['refreshInFlight = null;', 'in-flight refresh cleared after'],
  ['const fresh = await tryRefreshToken();', '401 -> silent refresh'],
  ['withReplacedAuthHeader(fetchInit, fresh)', 'retry carries the FRESH token'],
  ['export const REFRESH_FETCH_TIMEOUT_MS = 5_000;', 'bounded refresh fetch'],
  ['export const WB_PROACTIVE_REFRESH_LEAD_MS = 60_000;', 'proactive refresh lead'],
  ['export function startProactiveTokenRefresh(', 'proactive refresh start'],
  ['_emitConnectionLost("401 after refresh");', 'soft-failure banner (no hard logout)'],
];
for (const [needle, what] of GUARDS) {
  assert.ok(SRC.includes(needle), `guard: ${what} — '${needle}' not in api-client.ts`);
}

// --- B) assemble the runnable slice (real function bodies, types erased) ----
function extractFn(name) {
  const re = new RegExp(`^(?:export\\s+)?(?:async\\s+)?function\\s+${name}\\s*\\(`, 'm');
  const m = re.exec(SRC);
  assert.ok(m, `slice: no 'function ${name}' in api-client.ts`);
  const tail = SRC.indexOf('\n}', m.index);
  assert.ok(tail > m.index, `slice: unterminated function ${name}`);
  return SRC.slice(m.index, tail + 2).replace(/^export /, '');
}
function extractLine(re, what) {
  const m = re.exec(SRC);
  assert.ok(m, `slice: ${what} not found`);
  return m[0].replace(/^export /, '');
}
const FN_NAMES = ['getAccessToken', 'getRefreshToken', 'saveWorkflowTokens', 'getTokenClient',
  '_fetchWithRefreshTimeout', '_bffRefresh', 'tryRefreshToken', '_emitConnectionLost',
  '_emitConnectionRestored', 'withAuthHeader', 'withReplacedAuthHeader',
  '_authenticatedFetchInner', 'authenticatedFetch'];
const CONST_NAMES = ['ACCESS_TOKEN_KEY', 'REFRESH_TOKEN_KEY', 'TOKEN_REFRESHED_EVENT',
  'AUTH_CONNECTION_LOST_EVENT', 'AUTH_CONNECTION_RESTORED_EVENT',
  'TOKEN_CLIENT_KEY', 'DEFAULT_TOKEN_CLIENT', 'REFRESH_FETCH_TIMEOUT_MS'];
let body = [
  ...CONST_NAMES.map((n) => extractLine(new RegExp(`^export const ${n} =.*$`, 'm'), `const ${n}`)),
  extractLine(/^let refreshInFlight.*$/m, 'refreshInFlight'),
  extractLine(/^let _connectionLostDispatched = false;$/m, '_connectionLostDispatched'),
  ...FN_NAMES.map((n) => extractFn(n)),
].join('\n');

// Literal type-erasure patterns; every one MUST match (asserted) or the check is RED.
const ERASE = [
  ['): string | null {', ') {'],
  ['  access: string,\n  refresh?: string | null,\n  clientId?: string | null,\n): void {',
    '  access,\n  refresh,\n  clientId,\n) {'],
  ['getTokenClient(): string {', 'getTokenClient() {'],
  ['  url: string,\n  opts: { method?: string; headers?: Record<string, string>; body?: string } = {},\n  timeoutMs: number = REFRESH_FETCH_TIMEOUT_MS,\n): Promise<any> {',
    '  url,\n  opts = {},\n  timeoutMs = REFRESH_FETCH_TIMEOUT_MS,\n) {'],
  ['let handle: unknown = null;', 'let handle = null;'],
  ['new Promise<any>((resolve)', 'new Promise((resolve)'],
  ['{ ...opts, signal: controller.signal } as any)', '{ ...opts, signal: controller.signal })'],
  ['clearTimeout(handle as any)', 'clearTimeout(handle)'],
  ['_bffRefresh(rt: string, clientId: string): Promise<RefreshResult | null> {', '_bffRefresh(rt, clientId) {'],
  ['tryRefreshToken(): Promise<string | null> {', 'tryRefreshToken() {'],
  [': Promise<string | null> | null = null;', ' = null;'],
  ['withAuthHeader(init: RequestInit, token: string | null): RequestInit {', 'withAuthHeader(init, token) {'],
  ['withReplacedAuthHeader(init: RequestInit, token: string): RequestInit {', 'withReplacedAuthHeader(init, token) {'],
  ['init.headers as HeadersInit | undefined', 'init.headers'],
  ['  url: string,\n  init: AuthFetchOptions = {},\n): Promise<Response> {', '  url,\n  init = {},\n) {'],
  ['let first: Response;', 'let first;'],
  ['(err as Error)?.message', '(err)?.message'],
  ['function _emitConnectionLost(reason: string) {', 'function _emitConnectionLost(reason) {'],
];
for (const [old, rep] of ERASE) {
  assert.ok(body.includes(old), `type-erase: pattern no longer matches api-client.ts — ${JSON.stringify(old).slice(0, 90)}`);
  body = body.split(old).join(rep);
}
// Erasure must not have dropped the wiring it was never meant to touch.
for (const keep of ['tryRefreshToken()', 'refreshInFlight', 'saveWorkflowTokens(', 'withReplacedAuthHeader(', 'fetch(url,']) {
  assert.ok(body.includes(keep), `type-erase: '${keep}' vanished`);
}

// --- C) long-session simulation ---------------------------------------------
// The stub fetch 401s for any Bearer token in `expiredSet` (the "access token
// past its exp" case) and mints ACC<n> at /auth/refresh-token unless `refreshDead`.
// The real api-client.ts slice sits between HEAD and TAIL, so the REAL
// authenticatedFetch / tryRefreshToken / _bffRefresh / dedupe code runs.
const HEAD = `'use strict';
(async () => {
  const API_URL = 'http://api.test';
  const expiredSet = new Set(['ACC-expired']);
  let refreshDead = false;
  let apiFetches = 0, refreshFetches = 0;
  const authSeen = [];
  const events = [];
  const store = new Map();
  const sessionStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)); },
  };
  const window = { dispatchEvent: (e) => { events.push(e.type); } };
  class CustomEvent { constructor(type, init) { this.type = type; this.detail = (init || {}).detail; } }
  const attachBusyRequest = (u) => 1;
  const releaseBusyRequest = (t) => {};
  const hardLogout = () => { throw new Error('hardLogout called on a soft-path poll'); };
  const _keycloakDirectRefresh = async () => { throw new Error('refresh routed to the wrong client path'); };
  const fetch = async (u, o) => {
    const url = String(u);
    if (url.includes('/auth/refresh-token')) {
      refreshFetches++;
      await new Promise((r) => setTimeout(r, 20)); // hold it so concurrent 401s pile on
      if (refreshDead) return { ok: false, status: 400, json: async () => ({ detail: 'invalid_grant' }) };
      const next = 'ACC' + refreshFetches;
      return { ok: true, status: 200, json: async () => ({ access_token: next, refresh_token: 'R' + next }) };
    }
    apiFetches++;
    const auth = (o && o.headers && o.headers.get('Authorization')) || '';
    authSeen.push(auth);
    if (expiredSet.has(auth.replace(/^Bearer /, ''))) return { ok: false, status: 401 };
    return { ok: true, status: 200 };
  };
`;
const TAIL = `
  store.set(ACCESS_TOKEN_KEY, 'ACC-expired');
  store.set(REFRESH_TOKEN_KEY, 'R-old');
  return {
    af: (u) => authenticatedFetch(u),
    expire: (t) => { expiredSet.add(t); },
    killRefresh: () => { refreshDead = true; },
    state: () => ({ apiFetches, refreshFetches, authSeen: authSeen.slice(),
      events: events.slice(), access: store.get(ACCESS_TOKEN_KEY) || null }),
  };
})();`;

(async () => {
  const api = await eval(HEAD + body + TAIL);

  // Phase 1: the long session's first expiry. N concurrent background polls
  // (BuildQueueRow-style, hardLogoutOnFailure default false) hit the dead token
  // at the same moment -> ONE shared refresh, every caller retried successfully.
  const N = 6;
  const res1 = await Promise.all(Array.from({ length: N }, () => api.af('/api/node-queue')));
  const s1 = api.state();
  assert.strictEqual(s1.refreshFetches, 1,
    `phase1: expected exactly ONE /auth/refresh-token round-trip for ${N} concurrent 401s, got ${s1.refreshFetches}`);
  assert.strictEqual(s1.apiFetches, 2 * N, 'phase1: expected N first calls + N retries');
  for (let i = 0; i < N; i++) {
    assert.ok(res1[i].ok && res1[i].status === 200,
      `phase1: caller ${i} got a ${res1[i].status} (blank-queue 401 storm)`);
  }
  for (const a of s1.authSeen.slice(0, N)) {
    assert.strictEqual(a, 'Bearer ACC-expired', `phase1: first call did not carry the stored token — '${a}'`);
  }
  for (const a of s1.authSeen.slice(N)) {
    assert.strictEqual(a, 'Bearer ACC1', `phase1: retry did not carry the FRESH token — '${a}'`);
  }
  assert.strictEqual(s1.events.filter((t) => t === 'mod:auth:token-refreshed').length, 1,
    'phase1: the shared refresh must dispatch exactly one token-refreshed event');
  assert.strictEqual(s1.access, 'ACC1', 'phase1: rotated token not stored for the session');

  // Phase 2: the session keeps running (LONG session): ACC1 expires later too,
  // and the next call auto-refreshes again without any user action.
  api.expire('ACC1');
  const res2 = await api.af('/api/node-queue');
  const s2 = api.state();
  assert.ok(res2.ok && res2.status === 200, 'phase2: later session call did not auto-refresh + succeed');
  assert.strictEqual(s2.refreshFetches, 2, 'phase2: expected one more refresh round-trip');
  assert.strictEqual(s2.access, 'ACC2', 'phase2: second rotation not stored');

  // Phase 3: the refresh token itself is dead (session truly over): the soft
  // path returns the 401 to each caller, still ONE shared refresh round-trip
  // for the whole wave, and exactly ONE connection-lost event (banner, not N).
  api.killRefresh();
  api.expire('ACC2');
  const res3 = await Promise.all(Array.from({ length: 3 }, () => api.af('/api/node-queue')));
  const s3 = api.state();
  assert.strictEqual(s3.refreshFetches, 3, 'phase3: dead-refresh wave must still share ONE round-trip');
  for (let i = 0; i < 3; i++) {
    assert.strictEqual(res3[i].status, 401, `phase3: caller ${i} expected the soft 401, got ${res3[i].status}`);
  }
  assert.strictEqual(s3.events.filter((t) => t === 'mod:auth:connection-lost').length, 1,
    'phase3: the soft path must emit exactly one connection-lost event');

  console.log(`token-refresh-long-session: check_file=1, guards=${GUARDS.length}, concurrent_callers=${N}, refresh_round_trips=1 (per wave; total=${s3.refreshFetches} over 3 expiries), retried_ok=${N}, soft_401s=3, connection_lost=1 -> OK`);
})();
