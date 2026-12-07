// AI Damage Score Explainer: paste assessment uuids, run the platform's AI damage scoring path read-only (one
// background job, N assessments in parallel) and see — per damage — whether it was kept, removed (by which step and
// which rule) or kept but not deducted. Nothing is written to any database.
// The AICDB token stays in this page (sessionStorage) unless "Remember on this computer" is ticked; the server only
// ever returns a masked preview of it. AICDB data is untrusted text: everything is rendered with h().

import { api, del, get, post } from '../core/api.js';
import { checkbox, jobConsole, openSettings, segmented, statusPill } from '../core/components.js';
import { clear, confirmDialog, copyText, debounce, downloadText, fmt, h, loadCss, modal, store, toast, toastError } from '../core/dom.js';
import { imagesPanel, openViewer } from './ai-score/viewer.js';

const API = '/api/ai-score';
const RUN_KEY = 'eu.aiscore.run';
const DRAFT_KEY = 'eu.aiscore.draft';
const SCOPE_KEY = 'eu.aiscore.scope';
const TOKEN_KEY = 'eu.aiscore.token';  // sessionStorage: gone when the tab closes
const VIEW_KEY = 'eu.aiscore.detailview';
const EXAMPLE = '0f1e2d3c-4b5a-4697-8877-665544332211';

const session = {
  get() { try { return sessionStorage.getItem(TOKEN_KEY) || ''; } catch { return ''; } },
  set(v) { try { if (v) sessionStorage.setItem(TOKEN_KEY, v); else sessionStorage.removeItem(TOKEN_KEY); } catch { /* ignore */ } },
};

const STATUS_PILL = { kept: ['ok', 'kept'], removed: ['err', 'removed'], suppressed: ['warn', 'suppressed'], upstream: ['', 'upstream'] };
const OUTCOME_PILL = { eligible: 'ok', incomplete: 'warn', below_threshold: 'err', missing_images: 'err' };
const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString() : '');
const short = (u) => `${String(u).slice(0, 8)}…`;
// Node.append() would print false / undefined; keep only real children
const add = (el, ...kids) => { el.append(...kids.flat().filter((k) => k !== null && k !== undefined && k !== false && k !== '')); return el; };

function copyBtn(value, label) {
  return h('button', { class: 'btn ghost sm ais-copy', type: 'button', title: `Copy ${label}`, 'aria-label': `Copy ${label}`,
    onclick: (e) => { e.stopPropagation(); copyText(String(value), `${label} copied`); } }, '⧉');
}

function scoreCell(s) {
  if (!s) return h('span', { class: 'muted' }, '—');
  if (s.missing_images) return h('span', { class: 'pill err', title: 'no images for this scope' }, 'no images');
  return h('span', { class: 'ais-score' }, h('b', {}, s.score ?? '—'), ' ', h('span', { class: 'muted small' }, s.condition || ''));
}

function outcomePill(s) {
  if (!s || !s.outcome) return null;
  return h('span', { class: `pill ${OUTCOME_PILL[s.outcome] || ''}`, title: s.comment || '' }, s.outcome.replace('_', ' '));
}

export async function mount(root, { service }) {
  loadCss('/static/css/ai-score.css');
  root.classList.add('ais-root');

  let settings = await get(`/api/services/${service.id}/settings`);
  let status = null;
  let runs = [];
  let current = null;
  let pollTimer = null;
  let consoleJob = null;
  let ruleFilter = null;
  let validCount = 0;
  let scope = store.get(SCOPE_KEY, 'both');
  let loadImages = settings.load_images !== false && settings.load_images !== 'false';

  /* ---------------- status strip ---------------- */
  const statusEl = h('section', { class: 'card ais-status' });
  const checkOut = h('div', {});
  const urlInput = h('input', { type: 'text', class: 'mono ais-url', 'aria-label': 'AICDB base URL', spellcheck: false });
  const urlSave = h('button', { class: 'btn sm', type: 'button', onclick: saveUrl }, 'Save URL');
  const openSet = () => openSettings(service, settings, (v) => { settings = v; loadStatus(); });

  function mark(ok, label, title) {
    return h('span', { class: `ais-check ${ok ? 'ok' : 'bad'}`, title }, ok ? '✓' : '✗', ' ', label);
  }

  function renderStatus() {
    if (!status) { clear(statusEl, h('span', { class: 'muted small' }, 'Checking…')); return; }
    if (document.activeElement !== urlInput) urlInput.value = status.aicdb_base_url;
    clear(statusEl,
      h('div', { class: 'row' },
        mark(status.platform_dir.exists && status.platform_dir.looks_right, 'platform folder',
          status.platform_dir.path + (status.platform_dir.exists && !status.platform_dir.looks_right ? ' (no main.py / services/pipeline.py here)' : '')),
        mark(status.python.found, 'platform python', status.python.path),
        h('button', { class: 'btn sm', type: 'button', title: 'Import the platform modules with its python (no network, no .env)', onclick: checkPlatform }, 'Check platform'),
        h('span', { class: 'spacer' }),
        h('button', { class: 'btn sm', type: 'button', onclick: openSet }, '⚙ Settings'),
        h('button', { class: 'btn sm', type: 'button', title: 'Refresh', 'aria-label': 'Refresh', onclick: () => { loadStatus(); loadRuns(false); } }, '↻')),
      h('div', { class: 'row' },
        h('label', { class: 'small muted', for: 'ais-url' }, 'AICDB base URL'),
        Object.assign(urlInput, { id: 'ais-url' }), urlSave,
        h('span', { class: 'muted small' }, '→ …/visionplatform/assessments/<uuid>/tag-analysis')),
      status.image_aicdb_base_url && h('div', { class: 'small muted' },
        'Image presign URL: ', h('code', {}, `${status.image_aicdb_base_url}/imagesdata/<image_id>/presign_url`), ' (set in ⚙ Settings)'),
      checkOut);
  }

  async function saveUrl() {
    const v = urlInput.value.trim();
    if (!/^https?:\/\//i.test(v)) return toastError(new Error('The URL must start with http:// or https://'));
    try {
      settings = await api(`/api/services/${service.id}/settings`, { method: 'PUT', body: { ...settings, aicdb_base_url: v } });
      toast('AICDB URL saved', 'ok');
      loadStatus();
    } catch (e) { toastError(e); }
  }

  async function checkPlatform() {
    clear(checkOut, h('span', { class: 'muted small' }, 'Importing the platform modules…'));
    try {
      const r = await post(`${API}/check`);
      clear(checkOut, h('div', { class: `notice ${r.ok ? 'ok' : 'err'} small` }, h('pre', { class: 'ais-pre' }, r.output)));
    } catch (e) { clear(checkOut); toastError(e); }
  }

  async function loadStatus() {
    try { status = await get(`${API}/status`); renderStatus(); renderToken(); renderRunBtn(); } catch (e) { toastError(e); }
  }

  /* ---------------- token ---------------- */
  const tokenInput = h('input', { type: 'password', class: 'mono', autocomplete: 'off', spellcheck: false, 'aria-label': 'AICDB token',
    placeholder: 'AICDB bearer token (with or without “Bearer ”)', value: session.get(),
    oninput: () => { session.set(tokenInput.value.trim()); renderRunBtn(); } });
  const eye = h('button', { class: 'btn sm', type: 'button', 'aria-label': 'Show or hide the token', title: 'Show / hide',
    onclick: () => { tokenInput.type = tokenInput.type === 'password' ? 'text' : 'password'; } }, '👁');
  let remember = false;
  const rememberBox = checkbox('Remember on this computer', false, (v) => { remember = v; renderToken(); },
    'Stores the token in data/ai_score/token (owner-only, git-ignored) so you do not have to paste it again');
  const tokenInfo = h('div', { class: 'row' });

  function renderToken() {
    const saved = status?.token;
    clear(tokenInfo,
      saved?.saved ? [h('span', { class: 'pill ok', title: 'A token is remembered on this computer' }, `saved: ${saved.preview}`),
        h('button', { class: 'btn sm danger', type: 'button', onclick: forgetToken }, 'Forget')]
        : h('span', { class: 'muted small' }, 'Kept in this page only (cleared when the tab closes).'),
      remember && h('span', { class: 'notice warn small' }, 'The token will be saved in plain text under data/ (owner-only file, git-ignored). Anyone with access to your user account can read it.'));
  }

  async function forgetToken() {
    try { const s = await del(`${API}/token`); status = { ...status, token: s }; renderToken(); renderRunBtn(); toast('Saved token forgotten', 'ok'); } catch (e) { toastError(e); }
  }

  /* ---------------- uuids + run ---------------- */
  const idsBox = h('textarea', { class: 'mono', rows: 6, id: 'ais-ids', value: store.get(DRAFT_KEY, ''),
    placeholder: `${EXAMPLE}\n(one per line, or separated by commas / spaces)`,
    oninput: () => { store.set(DRAFT_KEY, idsBox.value); checkIds(); } });
  const idsInfo = h('div', { class: 'stack', 'aria-live': 'polite' });
  const scopeSeg = segmented([{ value: 'both', label: 'Both' }, { value: 'exterior', label: 'Exterior' }, { value: 'interior', label: 'Interior' }],
    scope, (v) => { scope = v; store.set(SCOPE_KEY, v); });
  const runBtn = h('button', { class: 'btn primary', type: 'button', onclick: startRun }, '▶ Run explain');
  const imagesBox = checkbox('Load images', loadImages, (v) => { loadImages = v; },
    'Download every image of the requested scopes for the image viewer (car parts, angle and every damage drawn on it)');
  const consoleSlot = h('div', {});
  const progress = h('div', { class: 'ais-progress', hidden: true });

  const checkIds = debounce(async () => {
    try {
      const r = await post(`${API}/uuids/check`, { text: idsBox.value });
      validCount = r.uuids.length;
      clear(idsInfo,
        h('span', { class: 'small' }, `${fmt.int(validCount)} valid uuid${validCount === 1 ? '' : 's'}`,
          r.duplicates ? ` · ${r.duplicates} duplicate${r.duplicates === 1 ? '' : 's'} dropped` : '',
          r.rejected_count ? ` · ${r.rejected_count} rejected` : ''),
        r.too_many && h('div', { class: 'notice err small' }, `At most ${r.max} uuids per run.`),
        r.rejected_count > 0 && h('div', { class: 'notice warn small' }, 'Not assessment uuids (ignored): ',
          r.rejected.slice(0, 8).map((t, i) => [i ? ', ' : '', h('code', {}, t)]), r.rejected_count > 8 ? ', …' : ''));
      renderRunBtn(r.too_many);
    } catch (e) { toastError(e); }
  }, 250);

  function isRunning() { return current?.running; }

  function renderRunBtn(tooMany = false) {
    const par = Math.min(status?.concurrency || 6, validCount || 1);
    const hasToken = !!tokenInput.value.trim() || !!status?.token?.saved;
    runBtn.textContent = `▶ Run explain (${validCount} assessment${validCount === 1 ? '' : 's'}, ${par} in parallel)`;
    runBtn.disabled = !validCount || tooMany || !hasToken || isRunning();
    runBtn.title = !hasToken ? 'Paste an AICDB token first' : isRunning() ? 'A run is in progress' : '';
  }

  async function startRun() {
    const token = tokenInput.value.trim();
    try {
      runBtn.disabled = true;
      if (remember && token) {
        const s = await post(`${API}/token`, { token });
        status = { ...status, token: s };
        renderToken();
      }
      const run = await post(`${API}/runs`, { uuids: idsBox.value, token: token || null, scopes: scope, load_images: loadImages });
      ruleFilter = null;
      select(run);
      loadRuns(false);
    } catch (e) { toastError(e); renderRunBtn(); }
  }

  root.append(
    statusEl,
    h('section', { class: 'card' },
      h('div', { class: 'card-body stack' },
        h('label', { class: 'field' }, 'AICDB token', h('div', { class: 'row ais-token' }, tokenInput, eye)),
        h('div', { class: 'row' }, rememberBox, tokenInfo),
        h('label', { class: 'field', for: 'ais-ids' }, 'Assessment UUIDs — one per line, or separated by commas / spaces'),
        idsBox, idsInfo,
        h('div', { class: 'row' }, h('span', { class: 'small muted' }, 'Scopes'), scopeSeg, imagesBox, h('span', { class: 'spacer' }), runBtn),
        h('div', { class: 'small muted' }, 'Images are downloaded into this app\'s data folder (git-ignored) using your token; the token never reaches the browser.'),
        progress, consoleSlot)));

  /* ---------------- results ---------------- */
  const resultsEl = h('section', { class: 'card' });
  const historyEl = h('section', { class: 'card' });
  root.append(resultsEl, historyEl);

  function renderProgress() {
    if (!current) { progress.hidden = true; return; }
    const c = current.counts;
    progress.hidden = false;
    const pct = c.total ? Math.round((100 * c.done) / c.total) : 0;
    clear(progress,
      h('div', { class: 'row small' }, h('b', {}, `${c.done}/${c.total}`), ' assessments explained',
        c.error + c.timeout ? h('span', { class: 'ais-c-bad' }, ` · ${c.error + c.timeout} failed`) : '',
        c.mismatch ? h('span', { class: 'ais-c-warn' }, ` · ${c.mismatch} attribution mismatch`) : ''),
      h('div', { class: 'progress', role: 'progressbar', 'aria-valuemin': 0, 'aria-valuemax': c.total, 'aria-valuenow': c.done },
        h('div', { style: { width: `${pct}%` } })));
  }

  function attachConsole() {
    const job = current?.job;
    if (!job || job.gone) { if (consoleJob) { clear(consoleSlot); consoleJob = null; } return; }
    if (consoleJob === job.id) return;
    consoleSlot.querySelector('.job')?.close?.();
    consoleJob = job.id;
    const wasRunning = job.status === 'running';
    clear(consoleSlot, jobConsole(job, { onDone: (j) => {
      if (wasRunning) toast(`${j.title}: ${j.status}`, j.status === 'succeeded' ? 'ok' : 'err');
      reloadCurrent();
    } }));
  }

  function rulesPanel(rules) {
    const kindOf = (r) => r.kind || (r.rule_id === 'suppressed' ? 'suppressed' : r.rule_id.startsWith('aicdb') ? 'upstream' : 'removed');
    const removal = rules.filter((r) => kindOf(r) === 'removed');
    const supp = rules.find((r) => kindOf(r) === 'suppressed');
    const upstream = rules.filter((r) => kindOf(r) === 'upstream');
    const max = Math.max(1, ...removal.map((r) => r.n), supp ? supp.n : 0);
    const upMax = Math.max(1, ...upstream.map((r) => r.n));
    const bar = (r, cls, top = max) => h('li', {},
      h('button', { type: 'button', class: `ais-bar ${cls} ${ruleFilter === r.rule_id ? 'on' : ''}`, 'aria-pressed': String(ruleFilter === r.rule_id),
        'aria-label': `${r.label}: ${r.n} damage(s) in ${r.assessments} assessment(s). Click to filter the table.`,
        onclick: () => { ruleFilter = ruleFilter === r.rule_id ? null : r.rule_id; renderResults(); } },
        h('span', { class: 'ais-bar-label' }, r.label),
        h('span', { class: 'ais-bar-track', 'aria-hidden': 'true' }, h('span', { class: 'ais-bar-fill', style: { width: `${Math.max(2, (100 * r.n) / top)}%` } })),
        h('span', { class: 'ais-bar-n' }, `${r.n}`, h('span', { class: 'muted small' }, ` · ${r.assessments} asmt`))));
    return h('div', { class: 'ais-rules' },
      h('h3', {}, 'Why were damages removed?'),
      !rules.length ? h('p', { class: 'muted small' }, 'Nothing removed yet.') : [
        removal.length ? h('ul', { class: 'ais-bars' }, removal.map((r) => bar(r, 'rm'))) : h('p', { class: 'muted small' }, 'No detected damage was removed by the scoring code.'),
        supp && h('ul', { class: 'ais-bars' }, bar(supp, 'sup')),
        upstream.length > 0 && h('h4', { class: 'ais-sub', title: 'On an AICDB-side list: these predictions never reached the scoring code.' }, 'Not sent to scoring (AICDB)'),
        upstream.length > 0 && h('ul', { class: 'ais-bars' }, upstream.map((r) => bar(r, 'up', upMax))),
        ruleFilter && h('button', { class: 'btn sm', type: 'button', onclick: () => { ruleFilter = null; renderResults(); } }, '✕ Clear rule filter')]);
  }

  function counts(s) {
    if (!s || s.missing_images) return '';
    return h('span', { class: 'small', title: 'detected → kept / removed / suppressed (upstream = AICDB-rejected)' },
      `${s.detected} → `, h('span', { class: 'ais-c-ok' }, `${s.kept}`), ' / ', h('span', { class: 'ais-c-bad' }, `${s.removed}`),
      ' / ', h('span', { class: 'ais-c-warn' }, `${s.suppressed}`), s.upstream ? h('span', { class: 'muted' }, ` (+${s.upstream} upstream)`) : '');
  }

  function renderResults() {
    if (!current) {
      clear(resultsEl, h('div', { class: 'card-body' }, h('p', { class: 'muted', style: { margin: 0 } }, 'No run selected. Paste uuids above and press Run.')));
      return;
    }
    const r = current;
    let rows = r.results;
    if (ruleFilter) rows = rows.filter((x) => (x.rules && x.rules[ruleFilter]) || (x.upstream && x.upstream[ruleFilter]));
    clear(resultsEl,
      h('div', { class: 'card-head' }, h('h2', {}, 'Results'),
        h('span', { class: 'muted small' }, `${when(r.created_at)} · ${r.count} assessment(s) · ${r.scopes} · ${r.aicdb_base_url}`),
        h('span', { class: 'spacer' }), statusPill(r.job.status === 'lost' ? 'failed' : r.job.status)),
      h('div', { class: 'card-body stack' },
        r.fatal && h('div', { class: 'notice err small' }, h('b', {}, 'The runner stopped: '), r.fatal,
          r.fatal.startsWith('PLATFORM_IMPORT_ERROR') ? h('div', {}, 'Check the platform folder / python in ⚙ Settings (try “Check platform”).') : ''),
        r.counts.mismatch > 0 && h('div', { class: 'notice warn small' }, h('b', {}, '⚠ attribution mismatch'),
          ` in ${r.counts.mismatch} assessment(s): the step-by-step run disagrees with pipeline.resolve_ai_model_damages — the platform code changed, explanations may be stale.`),
        h('div', { class: 'row' },
          h('button', { class: 'btn sm', type: 'button', onclick: () => exportRun('csv') }, '⬇ Export CSV (one row per damage)'),
          h('button', { class: 'btn sm', type: 'button', onclick: () => exportRun('json') }, '⬇ Export JSON'),
          h('button', { class: 'btn sm', type: 'button', onclick: () => copyText(r.results.map((x) => x.uuid).join('\n'), 'uuids copied') }, 'Copy uuids'),
          ruleFilter && h('span', { class: 'pill run' }, `filtered by rule · ${rows.length} of ${r.results.length}`)),
        h('div', { class: 'ais-grid' },
          h('div', { class: 'table-wrap ais-summary' }, h('table', { class: 'data' },
            h('thead', {}, h('tr', {}, ['assessment', 'exterior', 'interior', 'eligible', 'exterior dmg', 'interior dmg', 'top removal rule', 'status'].map((t) => h('th', {}, t)))),
            h('tbody', {}, rows.map((x) => h('tr', { class: `ais-row ${x.status}`, tabindex: 0, role: 'button', 'aria-label': `Open the explanation for ${x.uuid}`,
              onclick: () => openDetail(x.uuid), onkeydown: (e) => { if (e.key === 'Enter') openDetail(x.uuid); } },
              h('td', {}, h('span', { class: 'ais-id' }, h('span', { class: 'mono', title: x.uuid }, short(x.uuid)), copyBtn(x.uuid, 'uuid'))),
              h('td', {}, scoreCell(x.exterior)),
              h('td', {}, scoreCell(x.interior)),
              h('td', { class: 'ais-pills' }, outcomePill(x.exterior), outcomePill(x.interior),
                x.labeler_override_enabled != null && h('span', { class: `pill ${x.labeler_override_enabled ? 'ok' : ''}`, title: 'labeler_override_enabled' }, x.labeler_override_enabled ? 'override ✓' : 'override ✗')),
              h('td', {}, counts(x.exterior)),
              h('td', {}, counts(x.interior)),
              h('td', { class: 'small ais-wrap' }, x.top_rule || ''),
              h('td', { class: 'ais-errcell' }, x.status === 'pending' ? h('span', { class: 'pill run' }, 'running')
                : x.status === 'ok' ? [h('span', { class: 'pill ok' }, 'ok'), x.attribution_mismatch && h('span', { class: 'pill warn', title: 'attribution_mismatch' }, '⚠ mismatch')]
                : h('span', { class: 'ais-err small', title: x.error || '' }, h('span', { class: 'pill err' }, x.status), ' ', x.error || ''))))))),
          rulesPanel(r.rules || []))));
  }

  async function exportRun(format) {
    try {
      const body = await api(`${API}/runs/${current.id}/export`, { query: { format } });
      downloadText(typeof body === 'string' ? body : JSON.stringify(body, null, 1), `ai-score-${current.id}.${format}`);
    } catch (e) { toastError(e); }
  }

  /* ---------------- per-assessment detail ---------------- */
  async function openDetail(uuid, runId = current?.id) {
    let d;
    try { d = await get(`${API}/runs/${runId}/assessments/${uuid}`); } catch (e) { return toastError(e); }
    modal(`Assessment ${uuid}`, () => detailView(d, runId));
  }

  function imageCtx(runId, uuid) {
    return {
      urlFor: (im, size) => (im && im.file && im.file_key
        ? `${API}/runs/${encodeURIComponent(runId)}/assessments/${encodeURIComponent(uuid)}/images/${encodeURIComponent(im.file_key)}?size=${size}` : null),
      title: `Assessment ${short(uuid)} — images`,
    };
  }

  function detailView(d, runId) {
    const wrap = h('div', { class: 'stack ais-detail' });
    if (d.status !== 'ok') {
      add(wrap, h('div', { class: 'notice err' }, h('b', {}, d.status === 'pending' ? 'Still running…' : `Failed${d.stage ? ` (${d.stage})` : ''}: `), d.error || ''),
        d.traceback && h('details', {}, h('summary', {}, 'Traceback'), h('pre', { class: 'ais-pre' }, d.traceback)));
      return wrap;
    }
    const scopes = Object.keys(d.scopes || {});
    let sc = ruleFilter && scopes.find((s) => d.scopes[s].rules?.[ruleFilter] || d.scopes[s].upstream_rules?.[ruleFilter]) || scopes[0];
    const body = h('div', { class: 'stack' });
    const tabs = scopes.length > 1 ? segmented(scopes.map((s) => ({ value: s, label: s[0].toUpperCase() + s.slice(1) })), sc, (v) => { sc = v; renderScope(); }) : null;
    add(wrap,
      d.attribution_mismatch && h('div', { class: 'notice warn' }, h('b', {}, '⚠ attribution_mismatch: '),
        'the step-by-step run and pipeline.resolve_ai_model_damages keep different damages — the platform code changed; this explanation may be stale.'),
      (d.drift || []).length > 0 && h('div', { class: 'notice warn small' }, h('b', {}, 'Platform drift: '), d.drift.join(' · ')),
      (d.notes || []).length > 0 && h('div', { class: 'notice small' }, d.notes.map((n) => h('div', {}, n))),
      endpointCard(d.endpoint),
      h('div', { class: 'row' }, h('span', { class: 'mono small' }, d.uuid), copyBtn(d.uuid, 'uuid'), h('span', { class: 'spacer' }), tabs),
      body);

    let view = store.get(VIEW_KEY, 'damages');
    const galleryFilters = {};   // survives the auto-refresh below
    let imageTimer = null;
    async function reloadImages({ quiet = false } = {}) {
      try {
        const fresh = await get(`${API}/runs/${runId}/assessments/${d.uuid}`);
        if (fresh?.scopes) { d.scopes = fresh.scopes; renderScope(); }
      } catch (e) { if (!quiet) toastError(e); }
    }
    // while images are still downloading, refresh the gallery every 4 s (stops once the detail view is closed
    // or no image is pending any more)
    function scheduleImageRefresh() {
      clearTimeout(imageTimer);
      const pending = Object.values(d.scopes || {}).some((s) => (s?.images || []).some((im) => im.download === 'pending'));
      if (!pending) return;
      imageTimer = setTimeout(() => { if (body.isConnected) reloadImages({ quiet: true }); }, 4000);
    }

    function renderScope() {
      const s = d.scopes[sc];
      if (!s || s.missing_images) { clear(body, h('p', { class: 'muted' }, `No ${sc} images.`)); return; }
      const images = s.images || [];
      const ictx = { ...imageCtx(runId, d.uuid), reload: () => reloadImages(), filters: galleryFilters };
      const viewSeg = segmented([{ value: 'damages', label: 'Damage table' }, { value: 'images', label: `🖼 Images (${images.length})` }],
        view, (v) => { view = v; store.set(VIEW_KEY, v); renderScope(); });
      const openImage = (x) => {
        const i = images.findIndex((im) => im.image_id === x.image_id || (x.image_id == null && im.image_name === x.image_name));
        if (i < 0) return toast('This image is not in the detail file (an older run?)', 'err');
        openViewer(images, i, { ...ictx, selectedKey: x.key });
      };
      clear(body,
        h('div', { class: 'row' }, h('b', {}, `${sc} score ${s.score} · ${s.condition}`), h('span', { class: 'muted small' }, `total deduction ${s.total_deduction ?? '—'}`),
          s.broken_fp && h('span', { class: 'pill', title: 'Broken false-positive model report' },
            `Broken-FP: ${s.broken_fp.status}${s.broken_fp.status === 'applied' ? ` · removed ${s.broken_fp.removed}/${s.broken_fp.checked} · ${s.broken_fp.keep}` : ''}`)),
        funnel(s.funnel),
        h('div', { class: 'row' }, viewSeg, !images.length && h('span', { class: 'muted small' }, 'No image data in this run (made before images were added).')),
        view === 'images' && images.length ? imagesPanel(images, ictx) : damageTable(s.damages, images.length ? openImage : null));
      scheduleImageRefresh();
    }
    renderScope();
    return wrap;
  }

  function endpointCard(ep) {
    if (!ep) return null;
    const cm = ep.additional_comments || {};
    return h('div', { class: 'ais-endpoint' },
      h('div', { class: 'small muted' }, 'What POST /api/ai_damage_score would answer (computed, nothing stored)'),
      h('div', { class: 'row' },
        ['exterior', 'interior'].map((s) => ep[`${s}_model_score`] != null && h('span', { class: 'ais-ep' }, h('span', { class: 'muted small' }, s), ' ',
          h('b', {}, ep[`${s}_model_score`]), ' ', ep[`${s}_condition`] || '',
          ep.outcomes?.[s] && h('span', { class: `pill ${OUTCOME_PILL[ep.outcomes[s]] || ''}` }, ep.outcomes[s].replace('_', ' ')),
          cm[s] && h('span', { class: 'small ais-c-warn' }, ` ${cm[s]}`))),
        h('span', { class: `pill ${ep.labeler_override_enabled ? 'ok' : ''}` }, `labeler_override_enabled: ${ep.labeler_override_enabled}`),
        h('span', { class: `pill ${ep.complete ? 'ok' : 'warn'}` }, `complete: ${ep.complete}`),
        h('span', { class: 'muted small' }, `min_score ${ep.min_score}`)),
      h('ul', { class: 'ais-would' }, (ep.would || []).map((w) => h('li', { class: 'small' }, w)),
        h('li', { class: 'small muted' }, `action=${ep.action} reason=${ep.reason}`)));
  }

  function funnel(steps) {
    const max = Math.max(1, ...(steps || []).map((s) => s.count));
    return h('ol', { class: 'ais-funnel', 'aria-label': 'Damages left after each step' }, (steps || []).map((s) =>
      h('li', {}, h('span', { class: 'ais-funnel-label' }, s.label),
        h('span', { class: 'ais-bar-track', 'aria-hidden': 'true' }, h('span', { class: 'ais-bar-fill', style: { width: `${Math.max(2, (100 * s.count) / max)}%` } })),
        h('b', {}, s.count))));
  }

  function damageTable(damages, openImage) {
    const f = { status: '', rule: ruleFilter || '', image: '', type: '', q: '', group: false };
    const uniq = (k) => [...new Set(damages.map((x) => x[k]).filter((v) => v !== null && v !== undefined && v !== ''))].sort();
    const sel = (key, label, values, fmtv = (v) => v) => h('select', { 'aria-label': label, value: f[key], onchange: (e) => { f[key] = e.target.value; draw(); } },
      h('option', { value: '' }, `${label}: all`), values.map((v) => h('option', { value: v }, fmtv(v))));
    const ruleLabels = Object.fromEntries(damages.filter((x) => x.rule_id).map((x) => [x.rule_id, x.rule_id.replaceAll('_', ' ')]));
    const tableSlot = h('div', {});
    const search = h('input', { type: 'search', placeholder: 'Search rule, part, image…', 'aria-label': 'Search damages',
      oninput: debounce(() => { f.q = search.value.trim().toLowerCase(); draw(); }, 150) });
    const controls = h('div', { class: 'row ais-filters' },
      sel('status', 'status', ['kept', 'removed', 'suppressed', 'upstream']),
      sel('rule', 'rule', Object.keys(ruleLabels).sort(), (v) => ruleLabels[v]),
      sel('image', 'image', uniq('image_name')),
      sel('type', 'damage type', uniq('damage_type')),
      search,
      checkbox('group by image', false, (v) => { f.group = v; draw(); }));

    function row(x) {
      const [cls, label] = STATUS_PILL[x.status] || ['', x.status];
      return h('tr', { class: `ais-d ${x.status}` },
        h('td', { class: 'small' }, openImage && x.image_name
          ? h('button', { type: 'button', class: 'ais-imglink', title: 'Open the image with this damage selected',
            onclick: () => openImage(x) }, '🖼 ', x.image_name) : (x.image_name || '')),
        h('td', {}, x.damage_type || '', x.damage_subtype && x.damage_subtype !== x.damage_type ? h('div', { class: 'muted small' }, x.damage_subtype) : ''),
        h('td', { class: 'small' }, x.car_part || x.part || h('span', { class: 'muted' }, '—'), x.area ? h('div', { class: 'muted small mono' }, `${x.area}|${x.sub_area}`) : ''),
        h('td', {}, h('span', { class: `pill ${cls}` }, label)),
        h('td', { class: 'small' }, x.step_label || ''),
        h('td', { class: 'small ais-rule' }, x.rule ? [h('div', {}, x.rule,
          h('button', { class: 'btn ghost sm ais-copy', type: 'button', 'aria-label': 'Copy rule and detail', title: 'Copy rule and detail',
            onclick: () => copyText([x.rule, x.detail].filter(Boolean).join(' — '), 'Rule copied') }, '⧉')),
          x.detail && h('div', { class: 'muted' }, x.detail)] : '',
          x.note && h('div', { class: 'ais-note' }, x.note)),
        h('td', { class: 'small' }, x.severity || ''),
        h('td', { class: 'small' }, x.deduction == null ? '' : x.deduction),
        h('td', { class: 'small' }, x.broken_fp_p == null ? '' : x.broken_fp_p),
        h('td', { class: 'small mono muted' }, x.prediction_id ?? ''));
    }

    function draw() {
      let rows = damages.filter((x) => (!f.status || x.status === f.status) && (!f.rule || x.rule_id === f.rule)
        && (!f.image || x.image_name === f.image) && (!f.type || x.damage_type === f.type));
      if (f.q) rows = rows.filter((x) => [x.rule, x.detail, x.note, x.car_part, x.area, x.sub_area, x.image_name, x.damage_type, x.step_label]
        .some((v) => v && String(v).toLowerCase().includes(f.q)));
      const head = h('thead', {}, h('tr', {}, ['image', 'damage', 'part (area|sub_area)', 'status', 'removed by', 'rule / detail', 'severity', 'deduction', 'Broken-FP p', 'pred id'].map((t) => h('th', {}, t))));
      let tbody;
      if (f.group) {
        const groups = new Map();
        for (const x of rows) { const k = x.image_name || '(no image)'; if (!groups.has(k)) groups.set(k, []); groups.get(k).push(x); }
        tbody = [...groups].map(([name, xs]) => h('tbody', {}, h('tr', { class: 'ais-group' }, h('th', { colspan: 10, scope: 'rowgroup' },
          name, h('span', { class: 'muted small' }, ` · ${xs.length} damage(s) · ${xs.filter((x) => x.status === 'kept').length} kept`))), xs.map(row)));
      } else tbody = h('tbody', {}, rows.map(row));
      clear(tableSlot, h('div', { class: 'small muted' }, `${rows.length} of ${damages.length} damage(s)`),
        rows.length ? h('div', { class: 'table-wrap ais-damages' }, h('table', { class: 'data' }, head, tbody)) : h('p', { class: 'muted small' }, 'No damages match.'));
    }
    draw();
    return h('div', { class: 'stack' }, controls, tableSlot);
  }

  /* ---------------- history ---------------- */
  function renderHistory() {
    clear(historyEl,
      h('div', { class: 'card-head' }, h('h2', {}, 'Past runs'), h('span', { class: 'muted small' }, `${runs.length} (last 50 kept)`)),
      h('div', { class: 'card-body' }, !runs.length ? h('p', { class: 'muted small', style: { margin: 0 } }, 'No runs yet.')
        : h('ul', { class: 'ais-runs' }, runs.map((r) => h('li', { class: `ais-run ${current?.id === r.id ? 'on' : ''}` },
          h('button', { class: 'ais-run-open', type: 'button', onclick: () => pick(r.id) },
            h('span', { class: 'small' }, when(r.created_at)),
            h('span', { class: 'small' }, `${r.count} assessment(s)`),
            h('span', { class: 'pill' }, r.scopes),
            h('span', { class: 'small ais-c-ok' }, `${r.counts.ok} ok`),
            r.counts.error + r.counts.timeout > 0 && h('span', { class: 'small ais-c-bad' }, `${r.counts.error + r.counts.timeout} failed`),
            r.counts.mismatch > 0 && h('span', { class: 'small ais-c-warn' }, `${r.counts.mismatch} mismatch`),
            r.running && h('span', { class: 'pill run' }, 'running'),
            h('span', { class: 'muted small mono ais-ellipsis' }, (r.uuids_preview || []).map(short).join(' '))),
          h('button', { class: 'btn ghost sm', type: 'button', title: 'Delete this run', 'aria-label': 'Delete run', disabled: r.running, onclick: () => remove(r) }, '🗑'))))));
  }

  async function remove(r) {
    if (!(await confirmDialog('Delete this run?', `Removes the explain run from ${when(r.created_at)} (${r.count} assessment(s)) and its detail files. Nothing else changes.`, { okLabel: 'Delete', danger: true }))) return;
    try {
      await del(`${API}/runs/${r.id}`);
      if (current?.id === r.id) { current = null; store.set(RUN_KEY, null); }
      await loadRuns(false);
      toast('Run deleted', 'ok');
    } catch (e) { toastError(e); }
  }

  /* ---------------- selection + polling ---------------- */
  function render() {
    attachConsole();
    renderProgress();
    renderResults();
    renderHistory();
    renderRunBtn();
  }

  function select(run) {
    current = run;
    store.set(RUN_KEY, run?.id || null);
    render();
    clearTimeout(pollTimer);
    if (current?.running) pollTimer = setTimeout(reloadCurrent, 2000);
  }

  async function pick(id) {
    try { ruleFilter = null; select(await get(`${API}/runs/${id}`)); resultsEl.scrollIntoView({ behavior: 'smooth' }); } catch (e) { toastError(e); }
  }

  async function reloadCurrent() {
    if (!current || !root.isConnected) return;
    try {
      const run = await get(`${API}/runs/${current.id}`);
      if (current?.id !== run.id) return;
      const finished = current.running && !run.running;
      select(run);
      if (finished) loadRuns(false);
    } catch (e) {
      if (e.status === 404) { current = null; render(); } else toastError(e);
    }
  }

  async function loadRuns(pickSaved = true) {
    try {
      runs = await get(`${API}/runs`);
      const wanted = pickSaved ? store.get(RUN_KEY, null) : current?.id;
      const id = runs.find((r) => r.id === wanted)?.id || (pickSaved ? runs[0]?.id : null);
      if (id && id !== current?.id) select(await get(`${API}/runs/${id}`));
      else if (!id && pickSaved) { current = null; render(); } else renderHistory();
    } catch (e) { toastError(e); }
  }

  renderStatus();
  renderToken();
  render();
  checkIds();
  await Promise.all([loadStatus(), loadRuns()]);

  return {
    onShow() { loadRuns(false); },
    async open(ref) {
      // ref = "run:<run id>:<uuid>" (global search) or a bare run id
      const m = /^run:([^:]+):(.+)$/.exec(String(ref || ''));
      const runId = m ? m[1] : ref;
      try { select(await get(`${API}/runs/${runId}`)); } catch { return toast('That run no longer exists', 'err'); }
      resultsEl.scrollIntoView({ behavior: 'smooth' });
      if (m) openDetail(m[2], runId);
    },
  };
}
