// In Dashboard/js/ui-view.js
// V112-ROLE-VIEWS (owner 11-30, [V:1.1.2]) — the three first-login UI views.
// USER / DEVOPS / SYSADMIN are PER-USER DISPLAY PREFERENCES only: any user can
// pick any view at any time in Settings -> View; nothing here changes a
// server-side access check. An item shows only if BOTH its existing permission
// gate AND the current view allow it — this module only ever HIDES (display:none
// / 'hidden'), it never reveals, so the existing gates in ui.js and settings.js
// stay the AND-half of the rule. With no saved preference the default view is
// USER for everybody (new AND existing accounts): SysAdmin must be picked on
// purpose.
//
// VIEW_MAP is the ONE central table the lead can adjust: view -> allowed nav
// ids (the sidebar href minus '#') and allowed Settings tab ids (main-tab-*
// suffix). null means "everything". Pinned by tests/oz-role-views-1.check.js.
//
// Persistence: GET/PUT /me/ui-view backed by the existing per-user `user_settings`
// JSONB table (key ui_view_v1) — no new column, no migration. localStorage is a
// CACHE only (offline paint before the first GET answers); the server row is the
// source of truth and survives reload/re-login on any browser.

import { me, fetchApi } from './api.js';

const _VIEW_CACHE_KEY = 'mod_ui_view_v1';
const _VIEWS = ['user', 'devops', 'sysadmin'];

// ---- THE VIEW MAP (single source of truth) --------------------------------
// nav ids = dashboard-shell.html hrefs ('#files' -> 'files'); ids NOT listed
// for a view are hidden in that view. 'sysadmin' = null = every page.
// 'docker-registry' is a real route/page id (pages/docker-registry.html) that
// has no sidebar anchor today; it stays listed so a future anchor is USER-visible.
export const VIEW_MAP = {
    user: {
        nav: [
            'home', 'files', 'docker-registry', 'workflows', 'marketplace',
            'permissions', 'logs', 'help', 'settings',
        ],
        tabs: ['secrets', 'apikeys', 'ai', 'knowledge', 'permissions', 'view'],
    },
    devops: {
        // DEVOPS is a superset of USER: every USER row stays, plus System,
        // Capture Devices and Drift Events. Permissions stays reachable.
        nav: [
            'home', 'files', 'docker-registry', 'workflows', 'marketplace',
            'permissions', 'system', 'capture-devices', 'logs', 'drift-events',
            'help', 'settings',
        ],
        tabs: ['integrations', 'secrets', 'permissions', 'apikeys', 'ai',
               'knowledge', 'tls', 'byok', 'storage', 'view'],
    },
    sysadmin: { nav: null, tabs: null },
};

export const VIEW_LABELS = {
    user: 'User',
    devops: 'DevOps',
    sysadmin: 'SysAdmin',
};

// The view currently painted (module state) so the sidebar chip and the
// Settings View panel agree without another round-trip.
let _currentView = null;

function _normalizeView(raw) {
    const v = String(raw || '').trim().toLowerCase();
    return _VIEWS.includes(v) ? v : 'user';
}

export function currentView() {
    return _currentView || _normalizeView(localStorage.getItem(_VIEW_CACHE_KEY));
}

// ---- preference: server row + localStorage cache --------------------------
export async function getViewPreference() {
    try {
        const data = await me.getUiView();
        const v = _normalizeView(data && data.view);
        localStorage.setItem(_VIEW_CACHE_KEY, v);
        _currentView = v;
        return v;
    } catch (e) {
        // API unreachable/403: paint from the cache (cache only — the server
        // row stays the truth), else the USER default.
        const cached = _normalizeView(localStorage.getItem(_VIEW_CACHE_KEY));
        _currentView = cached;
        return cached;
    }
}

// Callbacks the shell registers (ui.js: nav-group headings) so a view switch
// repaints everything without ui-view.js importing ui.js (circular import).
const _repaintHooks = [];
export function onViewRepaint(fn) {
    if (typeof fn === 'function' && !_repaintHooks.includes(fn)) _repaintHooks.push(fn);
}

export async function setViewPreference(view) {
    const v = _normalizeView(view);
    await me.setUiView(v);
    localStorage.setItem(_VIEW_CACHE_KEY, v);
    _currentView = v;
    // Switch takes effect immediately, no reload, no re-login.
    repaintView(v);
    return v;
}

// Repaint sidebar + Settings tabs + chip + View panel for `view`. First undoes
// ONLY what a previous view pass hid (elements carrying data-view-hidden), then
// applies the new view. Anything a role/edition gate hid was already hidden
// before the view pass, never carries the marker, and so stays hidden.
export function repaintView(view) {
    const v = _normalizeView(view);
    _undoViewHides();
    applyViewFilter(v);
    applySettingsViewFilter(v);
    _renderViewChip(v);
    _paintViewPanel(v);
    _repaintHooks.forEach((fn) => { try { fn(v); } catch (e) { /* keep painting */ } });
}

function _undoViewHides() {
    document.querySelectorAll('[data-view-hidden="nav"]').forEach((link) => {
        link.style.display = link.getAttribute('data-view-prev-display') || '';
        link.removeAttribute('data-view-hidden');
        link.removeAttribute('data-view-prev-display');
    });
    document.querySelectorAll('[data-view-hidden="tab"]').forEach((tab) => {
        tab.classList.remove('hidden');
        tab.removeAttribute('data-view-hidden');
    });
}

// ---- the hide filter (AND-half: never reveals a gated item) ---------------
// Called by ui.js at the END of updateUIVisibility (after every role gate and
// after the CE helpers, so it can only ever remove more) and by settings.js
// after its own role/edition tab gating. It marks what IT hid so a later view
// switch can restore exactly those and nothing a gate hid.
export function applyViewFilter(view) {
    const v = _normalizeView(view);
    const allowed = VIEW_MAP[v]?.nav;
    if (allowed === null || allowed === undefined) return;
    const set = new Set(allowed);
    const nav = document.getElementById('sidebar-nav');
    if (!nav) return;
    nav.querySelectorAll('a').forEach(link => {
        const href = link.getAttribute('href') || '';
        if (!href.startsWith('#')) return;
        const pageId = href.slice(1);
        if (pageId && !set.has(pageId)) {
            if (link.style.display !== 'none') {
                link.setAttribute('data-view-prev-display', link.style.display || '');
                link.setAttribute('data-view-hidden', 'nav');
            }
            link.style.display = 'none';
        }
    });
}

export function applySettingsViewFilter(view) {
    const v = _normalizeView(view);
    const allowed = VIEW_MAP[v]?.tabs;
    if (allowed === null || allowed === undefined) return;
    const set = new Set(allowed);
    document.querySelectorAll('.main-tab').forEach(tab => {
        const id = (tab.id || '').replace(/^main-tab-/, '');
        // 'view' is ALWAYS visible: every user must be able to switch back.
        if (id && id !== 'view' && !set.has(id)) {
            if (!tab.classList.contains('hidden')) tab.setAttribute('data-view-hidden', 'tab');
            tab.classList.add('hidden');
        }
    });
}

// ---- the "why is something missing" chip (sidebar footer) ------------------
export function _renderViewChip(view) {
    const chip = document.getElementById('shell-view-chip');
    if (!chip) return;
    const label = VIEW_LABELS[_normalizeView(view)] || VIEW_LABELS.user;
    chip.textContent = `View: ${label}`;
    chip.setAttribute('data-view', _normalizeView(view));
    _wireViewChip(chip);
}

// FIX-VIEW-REACHABLE-FOR-ALL-USERS-1130 ([V:1.1.2]) — the chip is the one
// control EVERY signed-in user always has, so it opens Settings > View. It does
// NOT unhide the Settings sidebar row for non-super-admins and adds no tab:
// the Settings page already renders the 'view' tab for everyone (never hidden).
// Deep link = the same ?tab=<id>#settings mechanism tab-state.js restores.
export function openViewSettings() {
    try {
        if (window.location.hash === '#settings') {
            const tab = document.getElementById('main-tab-view');
            if (tab) { tab.click(); return; }
        }
        window.history.replaceState(null, '',
            `${window.location.pathname}?tab=view#settings`);
        window.dispatchEvent(new Event('popstate'));
    } catch (_) { /* non-fatal */ }
}

function _wireViewChip(chip) {
    if (!chip || chip.__viewChipWired) return;
    chip.__viewChipWired = true;
    chip.setAttribute('role', 'button');
    chip.setAttribute('tabindex', '0');
    chip.setAttribute('title', 'Change view (Settings > View)');
    chip.classList.add('cursor-pointer', 'hover:text-primary');
    chip.addEventListener('click', openViewSettings);
    chip.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); openViewSettings(); }
    });
}

// ---- the Settings -> View panel -------------------------------------------
// Rendered from pages/settings.html (main-panel-view). Wires the three choices
// and paints the current view. Idempotent: safe to call on every panel load.
export function initViewPanel() {
    const panel = document.getElementById('main-panel-view');
    if (!panel || panel.__viewWired) return;
    panel.__viewWired = true;

    // Event delegation: the buttons are view-choice-user/-devops/-sysadmin
    // (data-view-choice), so no single id selector matches them.
    panel.addEventListener('click', (ev) => {
        const btn = ev.target && ev.target.closest
            ? ev.target.closest('[id^="view-choice-"][data-view-choice]') : null;
        if (!btn || !panel.contains(btn)) return;
        const picked = btn.getAttribute('data-view-choice');
        if (picked) void setViewPreference(picked);
    });
    _paintViewPanel(currentView());
}

export function _paintViewPanel(view) {
    const v = _normalizeView(view);
    const cur = document.getElementById('view-current-label');
    if (cur) cur.textContent = VIEW_LABELS[v] || VIEW_LABELS.user;
    document.querySelectorAll('[id^="view-choice-"][data-view-choice]').forEach(btn => {
        const picked = btn.getAttribute('data-view-choice');
        const on = picked === v;
        btn.classList.toggle('is-current', on);
        btn.setAttribute('aria-current', on ? 'true' : 'false');
    });
    const note = document.getElementById('view-scope-note');
    if (note) note.textContent =
        'A view is a display preference only: in every view you still see '
        + 'everything your permissions allow, and you can change it at any time.';
}
