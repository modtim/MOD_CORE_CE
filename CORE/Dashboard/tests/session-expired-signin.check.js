// FIX-EXPIRED-SESSION-SIGNIN-1130: a dead refresh token must send the user to
// the sign-in page with a notice (not leave a dead page with no sidebar).
//
// Proves:
//   1. refresh failure 400/401 (invalid_grant) clears the session and triggers
//      exactly ONE redirect to the sign-in route, with the notice flag + the
//      page hash remembered for the post-login return;
//   2. 5xx / 429 / network error do NOT redirect and keep the session;
//   3. no redirect loop (second failure = no second redirect; never while the
//      sign-in page is already showing).
// The real refreshAccessToken() source is sliced out of js/auth.js and run
// against injected stubs, so the wiring is tested, not just the helper.
//
//   node --test CORE/Dashboard/tests/session-expired-signin.check.js
import assert from 'node:assert';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const m = await import('../js/session-expired.js');
const authSrc = fs.readFileSync(path.join(__dirname, '..', 'js', 'auth.js'), 'utf8');

function memStore(init = {}) {
    const d = { ...init };
    return {
        getItem: (k) => (k in d ? d[k] : null), setItem: (k, v) => { d[k] = String(v); },
        removeItem: (k) => { delete d[k]; }, clear: () => { for (const k of Object.keys(d)) delete d[k]; },
        _d: d,
    };
}

function makeRig({ fetchImpl, onSignIn = false, hash = '#logs' }) {
    const storage = memStore({ accessToken: 'a', refreshToken: 'r' });
    const local = memStore();
    const redirects = [];
    const expire = m.createSessionExpiredHandler({
        storage, local, getHash: () => hash, isOnSignIn: () => onSignIn,
        stopTimers: () => {}, redirect: (u) => redirects.push(u), signInUrl: '/?session_expired=1',
    });
    const start = authSrc.indexOf('async function refreshAccessToken() {');
    const end = authSrc.indexOf('// Start proactive token refresh checking', start);
    assert.ok(start > 0 && end > start, 'refreshAccessToken() not found in auth.js');
    const fn = new Function('sessionStorage', 'fetch', 'API_BASE_URL', 'KEYCLOAK_CLIENT_ID', 'console',
        'setActiveIdentity', 'rearmIdleWarning', 'sessionDeadlineContext', 'window', 'CustomEvent',
        'isAuthRefreshFailure', 'expireSession',
        authSrc.slice(start, end) + '\nreturn refreshAccessToken;');
    const refresh = fn(storage, fetchImpl, '/v1', 'dashboard-client', { log() {}, warn() {}, error() {} },
        () => {}, () => {}, {}, { dispatchEvent() {} }, class { constructor() {} },
        m.isAuthRefreshFailure, expire);
    return { refresh, storage, local, redirects };
}
const resp = (status, body = {}) => async () => ({ ok: status < 400, status, json: async () => body });

for (const status of [400, 401]) {
    test(`refresh ${status} (invalid_grant): session cleared, exactly one redirect, notice + hash kept`, async () => {
        const r = makeRig({ fetchImpl: resp(status) });
        assert.strictEqual(await r.refresh(), false);
        assert.deepStrictEqual(r.redirects, ['/?session_expired=1']);
        assert.strictEqual(r.storage.getItem('accessToken'), null);
        assert.strictEqual(r.storage.getItem('refreshToken'), null);
        assert.strictEqual(r.local.getItem(m.POST_LOGIN_HASH_KEY), '#logs');
        assert.strictEqual(m.consumeSessionExpiredNotice(r.local), true);
        assert.strictEqual(m.consumeSessionExpiredNotice(r.local), false, 'notice is one-shot');
        assert.match(m.SESSION_EXPIRED_MESSAGE, /^Your session expired\. Please sign in again\.$/);
    });
}

for (const [label, fetchImpl] of [
    ['500', resp(500)], ['502', resp(502)], ['503', resp(503)], ['429', resp(429)],
    ['network error', async () => { throw new TypeError('Failed to fetch'); }],
]) {
    test(`transient (${label}): no redirect, session kept, retry later`, async () => {
        const r = makeRig({ fetchImpl });
        assert.strictEqual(await r.refresh(), false);
        assert.deepStrictEqual(r.redirects, []);
        assert.strictEqual(r.storage.getItem('accessToken'), 'a');
        assert.strictEqual(r.storage.getItem('refreshToken'), 'r');
        assert.strictEqual(r.local.getItem(m.SESSION_EXPIRED_NOTICE_KEY), null);
    });
}

test('no loop: repeated failures redirect once per page load', async () => {
    const r = makeRig({ fetchImpl: resp(401) });
    await r.refresh(); await r.refresh(); await r.refresh();
    assert.strictEqual(r.redirects.length, 1);
});

test('no loop: never redirects while the sign-in page is already showing', async () => {
    const r = makeRig({ fetchImpl: resp(401), onSignIn: true });
    await r.refresh();
    assert.deepStrictEqual(r.redirects, []);
});

test('successful refresh does not redirect', async () => {
    const r = makeRig({ fetchImpl: resp(200, { access_token: 'n', refresh_token: 'n2' }) });
    assert.strictEqual(await r.refresh(), true);
    assert.deepStrictEqual(r.redirects, []);
    assert.strictEqual(r.storage.getItem('accessToken'), 'n');
});

test('isAuthRefreshFailure only matches 400/401', () => {
    for (const s of [400, 401]) assert.strictEqual(m.isAuthRefreshFailure(s), true);
    for (const s of [0, 200, 403, 404, 429, 500, 502, 503]) assert.strictEqual(m.isAuthRefreshFailure(s), false);
});

test('api.js 401 logout path leaves the notice, guards double redirect; main.js shows it', () => {
    const api = fs.readFileSync(path.join(__dirname, '..', 'js', 'api.js'), 'utf8');
    const fnStart = api.indexOf('function performLogout() {');
    const body = api.slice(fnStart, api.indexOf('// GY.C4b', fnStart));
    assert.match(body, /_loggingOut/);
    assert.match(body, /mod_session_expired_notice/);
    assert.match(body, /post_login_hash/);
    const main = fs.readFileSync(path.join(__dirname, '..', 'js', 'main.js'), 'utf8');
    assert.match(main, /consumeSessionExpiredNotice\(localStorage\)/);
    assert.match(main, /login-session-expired-notice/);
    assert.ok(m.SESSION_EXPIRED_NOTICE_KEY === 'mod_session_expired_notice' && m.POST_LOGIN_HASH_KEY === 'post_login_hash');
});
