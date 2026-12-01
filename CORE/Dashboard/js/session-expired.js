// Expired-session handling (FIX-EXPIRED-SESSION-SIGNIN-1130).
//
// When the refresh token is dead, the access token lapses after a few minutes
// and the shell used to lose its sidebar with no way forward. The Dashboard
// now clears the stored session and sends the user to the sign-in page with a
// one-line notice, remembering the page hash so the existing post-login flow
// returns them to where they were.
//
// Pure module (no imports, every browser object injected) so a node --test
// check can drive it. api.js is a classic script and cannot import this; it
// writes the same two localStorage keys inline (SESSION_EXPIRED_NOTICE_KEY /
// POST_LOGIN_HASH_KEY must stay in step with performLogout() there).

export const SESSION_EXPIRED_NOTICE_KEY = 'mod_session_expired_notice';
export const POST_LOGIN_HASH_KEY = 'post_login_hash';
export const SESSION_EXPIRED_MESSAGE = 'Your session expired. Please sign in again.';

// Only a definite auth rejection of the refresh counts as "session is dead".
// 429 (rate limit), 5xx and network errors are transient: keep the session.
export function isAuthRefreshFailure(status) {
    return status === 400 || status === 401;
}

// Returns a function `expire(reason)` that performs the redirect at most once
// per page load and never while already on the sign-in route.
//   env.storage      sessionStorage-like (cleared)
//   env.local        localStorage-like (notice + return hash)
//   env.getHash()    current location hash
//   env.isOnSignIn() true when the sign-in page is already showing
//   env.stopTimers() stop refresh interval / idle warning / polling
//   env.redirect(u)  navigate to the sign-in route
//   env.signInUrl    sign-in route URL
export function createSessionExpiredHandler(env) {
    let fired = false;
    return function expire(reason) {
        if (fired) return false;
        if (env.isOnSignIn && env.isOnSignIn()) return false;
        fired = true;
        try { if (env.stopTimers) env.stopTimers(); } catch (_) { /* best effort */ }
        let hash = '';
        try { hash = (env.getHash && env.getHash()) || ''; } catch (_) { hash = ''; }
        try { env.storage.clear(); } catch (_) { /* ignore */ }
        try {
            env.local.setItem(SESSION_EXPIRED_NOTICE_KEY, '1');
            if (hash && hash !== '#home' && hash !== '#login') {
                env.local.setItem(POST_LOGIN_HASH_KEY, hash);
            }
        } catch (_) { /* storage blocked: still redirect */ }
        console.warn('Session expired (' + (reason || 'unknown') + '). Redirecting to sign-in.');
        env.redirect(env.signInUrl);
        return true;
    };
}

// One-shot: true if a session-expired notice is pending; clears the flag.
export function consumeSessionExpiredNotice(local) {
    try {
        if (local.getItem(SESSION_EXPIRED_NOTICE_KEY)) {
            local.removeItem(SESSION_EXPIRED_NOTICE_KEY);
            return true;
        }
    } catch (_) { /* ignore */ }
    return false;
}
