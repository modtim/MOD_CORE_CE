// 12-17.APP-SUITES P3 — Suites page logic (pages/suites.html fragment).
//
// Owner owner 12-18: Suites is a main tab on the System page (The City -
// System), immediately after Apps and before Settings — NOT a standalone
// page. js/analytics.js fetches pages/suites.html verbatim into
// #main-panel-suites (Apps pattern) and calls initializeSuitesPage() below.
//
// Backend: routers/suites.py (/v1/suites) via apiCall (api.js fetchApi —
// token, reauth, 204 handling all centralised there).
//
// Redaction is HONORED, never reconstructed: the card payload carries
// secret NAMES + refs only (never values), and members the caller cannot
// read are omitted server-side with a count note — this module renders that
// note and says nothing about the omitted members beyond it (no existence
// oracle).
//
// The PURE RENDERERS below are data-in -> HTML-string-out with the DOM layer
// thin, so tests/suites-tab.check.js can slice the marked block and evaluate
// it without a browser (house pattern: persistent-stacks-*.check.js).
import { apiCall } from './api.js';

// === PURE RENDERERS (suites-tab.check.js slices this block) ===
function _esc(s) {
    return String(s == null ? '' : s)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function _num(n) { const v = Number(n); return Number.isFinite(v) ? v : 0; }
function _json(v) {
    try { return JSON.stringify(v); } catch (_) { return String(v); }
}
function _statusPill(status) {
    const s = String(status || '');
    const cls = ['running', 'active', 'created'].includes(s)
        ? 'bg-green-100 text-green-800'
        : ['deleted', 'failed', 'revoked'].includes(s)
            ? 'bg-red-100 text-red-900'
            : ['deploying', 'provisioning', 'pending'].includes(s)
                ? 'bg-yellow-100 text-yellow-800'
                : 'bg-gray-100 text-gray-700';
    return `<span class="text-xs px-2 py-0.5 rounded-full ${cls}">${_esc(s || '—')}</span>`;
}

function renderSuiteRows(suites) {
    if (!suites || !suites.length) {
        return '<tr><td colspan="5" class="py-3 text-gray-400">No suites yet — create one above.</td></tr>';
    }
    return suites.map(s => {
        const id = _num(s.id);
        return `<tr class="border-b border-gray-100">
      <td class="py-2 pr-4">${id}</td>
      <td class="py-2 pr-4">${_esc(s.name)}</td>
      <td class="py-2 pr-4">${_esc(s.slug)}</td>
      <td class="py-2 pr-4">${s.anchor_app_id == null ? '<span class="text-gray-400">—</span>' : _esc(s.anchor_app_id)}</td>
      <td class="py-2">
        <button data-suites-act="open" data-id="${id}" class="bg-primary text-white px-3 py-1 rounded-md text-xs hover:bg-primary/90" aria-label="Open suite ${_esc(s.name)}">Open</button>
        <button data-suites-act="delete" data-id="${id}" class="bg-red-600 text-white px-3 py-1 rounded-md text-xs hover:bg-red-700" aria-label="Delete suite ${_esc(s.name)}">Delete</button>
      </td>
    </tr>`;
    }).join('');
}

function renderRedaction(redacted) {
    if (!redacted) return '';
    const parts = [];
    if (_num(redacted.stack_members) > 0) {
        parts.push(`${_num(redacted.stack_members)} stack member(s)`);
    }
    if (_num(redacted.app_members) > 0) {
        parts.push(`${_num(redacted.app_members)} app member(s)`);
    }
    if (redacted.anchor_app) parts.push('the anchor app');
    if (!parts.length) return '';
    return `Some of this suite is hidden from you: ${parts.join(', ')} ` +
        'omitted because you lack read access to them. Suite membership never ' +
        'grants access beyond your own permissions.';
}

function renderIdentity(identity, redacted) {
    const anchor = identity && identity.anchor_app;
    if (anchor) {
        return `<div><strong>${_esc(anchor.name)}</strong> ${_statusPill(anchor.status)}</div>` +
            `<div class="text-gray-500 mt-1">hostname: ${_esc(anchor.hostname || '—')} · ` +
            `workflows: ${_esc((anchor.allowed_workflow_ids || []).join(', ') || '—')} · ` +
            `folders: ${_esc((anchor.allowed_folder_ids || []).join(', ') || '—')}</div>` +
            `<pre class="mt-2 bg-gray-50 border border-gray-200 rounded-md p-2 text-xs overflow-x-auto">${_esc(_json(anchor.routes))}</pre>`;
    }
    if (redacted && redacted.anchor_app) {
        return '<span class="text-gray-400">Anchor app omitted — you lack app read access (see the notice above).</span>';
    }
    return '<span class="text-gray-400">No anchor app.</span>';
}

function renderStackRows(stacks) {
    if (!stacks || !stacks.length) {
        return '<tr><td colspan="6" class="py-2 text-gray-400">No readable stack members.</td></tr>';
    }
    return stacks.map(s => `<tr class="border-b border-gray-100">
    <td class="py-2 pr-4">${_num(s.member_id)}</td>
    <td class="py-2 pr-4">${_esc(s.name)}</td>
    <td class="py-2 pr-4">${_statusPill(s.status)}</td>
    <td class="py-2 pr-4">${_esc(s.desired_state)}</td>
    <td class="py-2 pr-4">${_esc(s.worker || '—')}</td>
    <td class="py-2">${_esc((s.health && s.health.grade) || '—')}${s.health && s.health.reason ? ` <span class="text-gray-400 text-xs">(${_esc(s.health.reason)})</span>` : ''}</td>
  </tr>`).join('');
}

function renderServiceRows(services) {
    if (!services || !services.length) {
        return '<tr><td colspan="5" class="py-2 text-gray-400">No services.</td></tr>';
    }
    return services.map(s => `<tr class="border-b border-gray-100">
    <td class="py-2 pr-4">${_num(s.stack_member_id)}</td>
    <td class="py-2 pr-4">${_esc(s.service)}</td>
    <td class="py-2 pr-4">${_esc(s.image || '—')}</td>
    <td class="py-2 pr-4">${_esc((s.env_names || []).join(', '))}</td>
    <td class="py-2">${s.ports == null ? '<span class="text-gray-400">—</span>' : `<code class="text-xs">${_esc(_json(s.ports))}</code>`}</td>
  </tr>`).join('');
}

function renderEnvUrlRows(urls) {
    if (!urls || !urls.length) {
        return '<tr><td colspan="5" class="py-2 text-gray-400">No env URLs.</td></tr>';
    }
    return urls.map(u => `<tr class="border-b border-gray-100">
    <td class="py-2 pr-4">${_esc(u.member_kind)} ${_num(u.member_id)}</td>
    <td class="py-2 pr-4">${_esc(u.env)}</td>
    <td class="py-2 pr-4"><code class="text-xs">${_esc(u.target || '—')}</code></td>
    <td class="py-2 pr-4"><span class="text-xs px-2 py-0.5 rounded-full bg-gray-100 text-gray-700">${_esc(u.kind)}</span></td>
    <td class="py-2">${_esc(u.points_at || '—')}</td>
  </tr>`).join('');
}

function renderServedModels(list) {
    if (!list || !list.length) return '—';
    return list.map(m =>
        `<div>stack ${_num(m.stack_member_id)}: ${_esc((m.models || []).join(', '))}</div>`).join('');
}

function renderMeshNames(list) {
    if (!list || !list.length) return '—';
    return list.map(m => {
        const entries = Object.entries(m.endpoints || {})
            .map(([svc, name]) => `${_esc(svc)} → ${_esc(name)}`).join('<br>');
        return `<div>stack ${_num(m.stack_member_id)}:<br>${entries}</div>`;
    }).join('');
}

function renderEgress(list) {
    if (!list || !list.length) return '—';
    return list.map(e =>
        `<div>stack ${_num(e.stack_member_id)}: <pre class="mt-1 bg-gray-50 border border-gray-200 rounded-md p-2 text-xs overflow-x-auto">${_esc(_json(e.policy))}</pre></div>`).join('');
}

function renderAppMemberRows(rows) {
    if (!rows || !rows.length) {
        return '<tr><td colspan="4" class="py-2 text-gray-400">No readable app members.</td></tr>';
    }
    return rows.map(a => `<tr class="border-b border-gray-100">
    <td class="py-2 pr-4">${_num(a.member_id)}</td>
    <td class="py-2 pr-4">${_esc(a.name || '—')}</td>
    <td class="py-2 pr-4">${_statusPill(a.status)}</td>
    <td class="py-2">${_esc(a.hostname || '—')}</td>
  </tr>`).join('');
}

function renderSecretRows(secrets) {
    if (!secrets || !secrets.length) {
        return '<tr><td colspan="4" class="py-2 text-gray-400">No secret refs declared.</td></tr>';
    }
    return secrets.map(s => `<tr class="border-b border-gray-100">
    <td class="py-2 pr-4">${_num(s.stack_member_id)}</td>
    <td class="py-2 pr-4">${_esc(s.service || '—')}</td>
    <td class="py-2 pr-4">${_esc(s.env)}</td>
    <td class="py-2"><code class="text-xs">${_esc(s.ref)}</code></td>
  </tr>`).join('');
}

function renderReqRows(reqs) {
    if (!reqs || !reqs.length) {
        return '<tr><td colspan="3" class="py-2 text-gray-400">No requirements declared.</td></tr>';
    }
    return reqs.map(r => `<tr class="border-b border-gray-100">
    <td class="py-2 pr-4">${_num(r.stack_member_id)}</td>
    <td class="py-2 pr-4">${_esc(r.target_worker || '—')}</td>
    <td class="py-2">${r.accelerators == null ? '<span class="text-gray-400">—</span>' : `<code class="text-xs">${_esc(_json(r.accelerators))}</code>`}</td>
  </tr>`).join('');
}

function renderEndpoints(list) {
    if (!list || !list.length) return '—';
    return list.map(e => {
        const mesh = Object.entries(e.mesh || {})
            .map(([svc, name]) => `${_esc(svc)} → ${_esc(name)}`).join('<br>');
        const fqdn = Object.entries(e.fqdn || {})
            .map(([svc, host]) => `${_esc(svc)} → ${_esc(host)}`).join('<br>');
        return `<div>stack ${_num(e.stack_member_id)}:<br>` +
            `${mesh ? `mesh:<br>${mesh}` : ''}${fqdn ? `<br>fqdn:<br>${fqdn}` : ''}</div>`;
    }).join('');
}

function renderMemberRows(members) {
    if (!members || !members.length) {
        return '<tr><td colspan="7" class="py-2 text-gray-400">No members — add one below or accept a suggestion.</td></tr>';
    }
    return members.map(m => {
        const row = _num(m.id);
        return `<tr class="border-b border-gray-100">
      <td class="py-2 pr-4">${row}</td>
      <td class="py-2 pr-4">${_esc(m.member_kind)}</td>
      <td class="py-2 pr-4">${_num(m.member_id)}</td>
      <td class="py-2 pr-4">${_esc(m.role)}</td>
      <td class="py-2 pr-4">${_esc(m.confirmed_at ? String(m.confirmed_at).slice(0, 19).replace('T', ' ') : '—')}</td>
      <td class="py-2 pr-4">${_esc(m.notes || '')}</td>
      <td class="py-2"><button data-suites-act="member-remove" data-row="${row}" class="bg-red-600 text-white px-3 py-1 rounded-md text-xs hover:bg-red-700" aria-label="Remove member row ${row}">Remove</button></td>
    </tr>`;
    }).join('');
}

function renderProposals(proposals) {
    if (!proposals || !proposals.length) {
        return '<div class="text-gray-400 text-sm">No proposals — the scan sees no gaps.</div>';
    }
    return proposals.map(p => {
        const stackId = _num(p.target_stack_id);
        const confCls = p.confidence === 'high' ? 'bg-green-100 text-green-800'
            : p.confidence === 'medium' ? 'bg-yellow-100 text-yellow-800'
                : 'bg-red-100 text-red-900';
        return `<div class="border border-gray-200 rounded-lg p-3 mb-2">
      <div><span class="text-xs px-2 py-0.5 rounded-full bg-gray-100 text-gray-700">${_esc(p.kind)}</span>
        <span class="text-xs px-2 py-0.5 rounded-full ${confCls}">${_esc(p.confidence)}</span>
        <strong class="ml-1 text-sm">${_esc(p.target)}</strong></div>
      <ul class="mt-1 ml-5 list-disc text-xs text-gray-500">${(p.evidence || []).map(e => `<li>${_esc(e)}</li>`).join('')}</ul>
      <button data-suites-act="accept" data-stack-id="${stackId}" class="mt-2 bg-primary text-white px-3 py-1 rounded-md text-xs hover:bg-primary/90" aria-label="Add ${_esc(p.target)} as a member">Add as member</button>
    </div>`;
    }).join('');
}
// === END PURE RENDERERS ===

// ---------------------------------------------------------------------------
// DOM layer (thin: fetch -> render -> message)
// ---------------------------------------------------------------------------
let CURRENT = null;   // the open suite {id, name} (SuiteRead shape)
let _boundPanel = null;   // element-identity guard: one bind per mount

function _el(id) { return document.getElementById(id); }
function _setMsg(t) { const m = _el('suites-msg'); if (m) m.textContent = t || ''; }

async function _suitesApi(path, opts = {}) {
    const body = opts.body ? JSON.stringify(opts.body) : undefined;
    return apiCall(path, { method: opts.method || 'GET', body });
}

async function loadSuites() {
    try {
        const suites = await _suitesApi('/suites/');
        const rows = _el('suites-rows');
        if (rows) rows.innerHTML = renderSuiteRows(suites);
    } catch (e) { _setMsg('Load failed: ' + e.message); }
}

async function createSuite() {
    const name = (_el('suites-new-name')?.value || '').trim();
    if (!name) return _setMsg('Name is required.');
    const body = { name };
    const slug = (_el('suites-new-slug')?.value || '').trim();
    if (slug) body.slug = slug;
    const anchor = (_el('suites-new-anchor')?.value || '').trim();
    if (anchor) body.anchor_app_id = _num(anchor);
    const desc = (_el('suites-new-desc')?.value || '').trim();
    if (desc) body.description = desc;
    try {
        const s = await _suitesApi('/suites/', { method: 'POST', body });
        _setMsg(`Created suite "${s.name}".`);
        for (const id of ['suites-new-name', 'suites-new-slug', 'suites-new-anchor', 'suites-new-desc']) {
            const el = _el(id); if (el) el.value = '';
        }
        await loadSuites();
    } catch (e) { _setMsg('Create failed: ' + e.message); }
}

async function deleteSuite(id) {
    if (!confirm(`Delete suite ${id}? Members are soft-deleted too.`)) return;
    try {
        await _suitesApi(`/suites/${_num(id)}`, { method: 'DELETE' });
        _setMsg(`Suite ${id} deleted.`);
        if (CURRENT && _num(CURRENT.id) === _num(id)) closeDetail();
        await loadSuites();
    } catch (e) { _setMsg('Delete failed: ' + e.message); }
}

function closeDetail() {
    CURRENT = null;
    const d = _el('suites-detail'); if (d) d.classList.add('hidden');
    const p = _el('suites-proposals'); if (p) p.innerHTML = '';
}

async function openSuite(id) {
    const sid = _num(id);
    try {
        const [card, members] = await Promise.all([
            _suitesApi(`/suites/${sid}/card`),
            _suitesApi(`/suites/${sid}/members`),
        ]);
        CURRENT = { id: sid, name: card.suite.name };
        const d = _el('suites-detail'); if (d) d.classList.remove('hidden');
        const title = _el('suites-detail-title');
        if (title) title.textContent = `${card.suite.name} (suite ${sid}, slug: ${card.suite.slug})`;
        const desc = _el('suites-detail-desc');
        if (desc) desc.textContent = card.suite.description || '';

        const redactText = renderRedaction(card.redacted);
        const redactEl = _el('suites-redact');
        if (redactEl) {
            redactEl.textContent = redactText;
            redactEl.classList.toggle('hidden', !redactText);
        }

        const set = (id2, html) => { const el = _el(id2); if (el) el.innerHTML = html; };
        set('suites-identity', renderIdentity(card.identity, card.redacted));
        set('suites-stack-rows', renderStackRows(card.stacks));
        set('suites-service-rows', renderServiceRows(card.services));
        set('suites-envurl-rows', renderEnvUrlRows((card.connections || {}).env_urls));
        set('suites-served-models', renderServedModels((card.connections || {}).served_models));
        set('suites-mesh-names', renderMeshNames((card.connections || {}).mesh_endpoints));
        set('suites-egress', renderEgress((card.connections || {}).egress));
        set('suites-app-member-rows', renderAppMemberRows((card.connections || {}).app_members));
        set('suites-secret-rows', renderSecretRows(card.secrets));
        set('suites-req-rows', renderReqRows(card.requirements));
        set('suites-endpoints', renderEndpoints(card.endpoints));
        set('suites-member-rows', renderMemberRows(members));
        set('suites-proposals', '');
        _setMsg('');
    } catch (e) { _setMsg('Open failed: ' + e.message); }
}

async function refreshDetail() {
    if (CURRENT) await openSuite(CURRENT.id);
}

async function addMember() {
    if (!CURRENT) return _setMsg('Open a suite first.');
    const kind = _el('suites-add-kind')?.value || 'stack';
    const idRaw = (_el('suites-add-id')?.value || '').trim();
    if (!idRaw) return _setMsg('Member id is required.');
    const body = {
        member_kind: kind,
        member_id: _num(idRaw),
        role: _el('suites-add-role')?.value || 'dependency',
    };
    const notes = (_el('suites-add-notes')?.value || '').trim();
    if (notes) body.notes = notes;
    try {
        await _suitesApi(`/suites/${_num(CURRENT.id)}/members`, { method: 'POST', body });
        _setMsg(`Added ${kind} ${body.member_id}.`);
        const idEl = _el('suites-add-id'); if (idEl) idEl.value = '';
        const notesEl = _el('suites-add-notes'); if (notesEl) notesEl.value = '';
        await refreshDetail();
    } catch (e) { _setMsg('Add member failed: ' + e.message); }
}

async function removeMember(rowId) {
    if (!CURRENT) return;
    if (!confirm(`Remove member row ${rowId}?`)) return;
    try {
        await _suitesApi(`/suites/${_num(CURRENT.id)}/members/${_num(rowId)}`, { method: 'DELETE' });
        _setMsg(`Member row ${rowId} removed.`);
        await refreshDetail();
    } catch (e) { _setMsg('Remove failed: ' + e.message); }
}

async function scanSuggestions() {
    if (!CURRENT) return _setMsg('Open a suite first.');
    try {
        const result = await _suitesApi(`/suites/${_num(CURRENT.id)}/suggest-connections`, { method: 'POST' });
        const box = _el('suites-proposals');
        if (box) box.innerHTML = renderProposals(result.proposals);
        _setMsg(`Scan done — ${result.proposals.length} proposal(s). The scan wrote nothing.`);
    } catch (e) { _setMsg('Scan failed: ' + e.message); }
}

async function acceptSuggestion(stackId) {
    if (!CURRENT) return;
    if (!confirm(`Add stack ${stackId} as a member? This is the human declaration (confirmed_at + audit).`)) return;
    try {
        await _suitesApi(`/suites/${_num(CURRENT.id)}/members`, {
            method: 'POST',
            body: { member_kind: 'stack', member_id: _num(stackId), role: 'dependency' },
        });
        _setMsg(`Added stack ${stackId} as a member.`);
        await refreshDetail();
    } catch (e) { _setMsg('Add failed: ' + e.message); }
}

// ---------------------------------------------------------------------------
// Initializer (idempotent: element-identity guard — analytics.js re-mounts
// the panel markup on every System-page navigation, so the guard must key
// on the PANEL ELEMENT, not a bare boolean, or a re-mount never re-binds).
// ---------------------------------------------------------------------------
export function initializeSuitesPage() {
    const panel = document.getElementById('main-panel-suites');
    if (!panel || _boundPanel === panel) return;
    _boundPanel = panel;

    _el('suites-btn-create')?.addEventListener('click', createSuite);
    _el('suites-btn-add-member')?.addEventListener('click', addMember);
    _el('suites-btn-scan')?.addEventListener('click', scanSuggestions);
    panel.addEventListener('click', (ev) => {
        const btn = ev.target.closest('[data-suites-act]');
        if (!btn) return;
        const act = btn.dataset.suitesAct;
        if (act === 'open') openSuite(btn.dataset.id);
        else if (act === 'delete') deleteSuite(btn.dataset.id);
        else if (act === 'member-remove') removeMember(btn.dataset.row);
        else if (act === 'accept') acceptSuggestion(btn.dataset.stackId);
    });
    loadSuites();
}
