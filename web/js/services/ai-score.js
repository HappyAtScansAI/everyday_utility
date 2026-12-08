// 🧮 AI Damage Score: paste assessment uuids -> POST <score API>/api/ai_damage_score/<uuid> for all of them in
// parallel (with your token) -> scores, stored or not, comments, every damage + the image viewer.

import { api, get, post, put } from '../core/api.js';
import { checkbox, openSettings, segmented } from '../core/components.js';
import { clear, confirmDialog, copyText, debounce, fmt, h, loadCss, modal, toast, toastError } from '../core/dom.js';
import { imagesPanel, openViewer } from './ai-score/viewer.js';

const API = '/api/ai-score';
const TOKEN_KEYS = { score: 'eu.ai-score.token', aicdb: 'eu.ai-score.aicdb-token' };   // sessionStorage: gone when the tab closes
const SCOPES = ['exterior', 'interior'];
const short = (u) => `${String(u).slice(0, 8)}…`;

const session = {
  get: (k) => { try { return sessionStorage.getItem(TOKEN_KEYS[k]) || ''; } catch { return ''; } },
  set: (k, v) => { try { v ? sessionStorage.setItem(TOKEN_KEYS[k], v) : sessionStorage.removeItem(TOKEN_KEYS[k]); } catch { /* ignore */ } },
};
const STATUS_PILL = { kept: 'ok', suppressed: 'warn', removed: 'err', upstream: '' };

const condPill = (c) => ({ Excellent: 'ok', Good: 'ok', Fair: 'warn', Poor: 'err' }[c] || '');
const yesNo = (v, okWhen = true) => (v == null ? h('span', { class: 'muted' }, '—')
  : h('span', { class: `pill ${v === okWhen ? 'ok' : 'warn'}` }, String(v)));

export async function mount(root, { service }) {
  loadCss('/static/css/ai-score.css');
  let st = await get(`${API}/status`);
  let current = null;   // the run on screen
  let pollTimer = null;
  // run overview: scope shown + the filter applied to the assessments list (step / rule / quick filters)
  const view = { scope: 'exterior', pick: null, condition: '', stored: '', complete: '', flag: '' };

  /* ---------------- settings strip ---------------- */
  const baseInput = h('input', { type: 'text', class: 'mono', value: st.base_url, 'aria-label': 'Score API base URL',
    placeholder: 'http://localhost:8001/au' });
  const aicdbInput = h('input', { type: 'text', class: 'mono', value: st.aicdb_base_url, 'aria-label': 'AICDB base URL',
    placeholder: 'http://127.0.0.1:8000/aicdb' });
  async function saveSetting(patch) {
    try {
      const s = await get(`/api/services/${service.id}/settings`);
      await put(`/api/services/${service.id}/settings`, { ...s, ...patch });
      st = await get(`${API}/status`);
      toast('Saved', 'ok');
    } catch (e) { toastError(e); }
  }
  baseInput.addEventListener('change', () => saveSetting({ score_api_base_url: baseInput.value.trim() }));
  aicdbInput.addEventListener('change', () => saveSetting({ aicdb_base_url: aicdbInput.value.trim() }));

  let breakdown = !!st.breakdown;
  let tagValue = st.tag_value || 'both';
  let loadImages = !!st.load_images;
  let explain = !!st.explain;
  const explainWarn = h('span', { class: 'small ais-c-warn' });
  function showExplainWarn() {
    explainWarn.textContent = explain && (!st.platform_dir_ok || !st.platform_python?.found)
      ? `Explain rules needs the platform folder + its python (⚙ Settings → Explain): ${st.platform_dir_ok ? '' : 'folder not found '}${st.platform_python?.found ? '' : 'python not found'}` : '';
  }
  showExplainWarn();

  /* ---------------- tokens (score API + AICDB) ---------------- */
  function tokenWidget(kind, label, hint) {
    const input = h('input', { type: 'password', class: 'mono', autocomplete: 'off', 'aria-label': label,
      placeholder: 'Bearer token (with or without "Bearer ")', value: session.get(kind),
      oninput: () => session.set(kind, input.value.trim()) });
    const state = h('span', { class: 'small muted' });
    const remember = checkbox('Remember on this computer', false, async (on) => {
      try {
        if (on) {
          if (!input.value.trim()) { toast('Paste the token first', 'err'); remember.querySelector('input').checked = false; return; }
          await post(`${API}/token?kind=${kind}`, { token: input.value.trim() });
        } else {
          await api(`${API}/token?kind=${kind}`, { method: 'DELETE' });
        }
        st.tokens[kind] = await get(`${API}/token?kind=${kind}`);
        show();
      } catch (e) { toastError(e); }
    }, 'Saved in this app\'s git-ignored data folder (owner-only file). Unticked: kept only until you close this tab.');
    function show() {
      const t = st.tokens?.[kind] || {};
      remember.querySelector('input').checked = !!t.saved;
      state.textContent = t.saved ? `remembered: ${t.preview}` : '';
    }
    show();
    const el = h('label', { class: 'field', style: { flex: 1 } }, label,
      h('div', { class: 'row', style: { flexWrap: 'nowrap' } }, input,
        h('button', { type: 'button', class: 'btn sm', 'aria-label': `Show / hide ${label}`,
          onclick: () => { input.type = input.type === 'password' ? 'text' : 'password'; } }, '👁')),
      h('span', { class: 'row', style: { gap: '12px' } }, remember, state), h('span', { class: 'hint' }, hint));
    return { el, value: () => input.value.trim() };
  }
  const scoreTok = tokenWidget('score', 'Score API token', 'Authorization for POST /api/ai_damage_score');
  const aicdbTok = tokenWidget('aicdb', 'AICDB token', 'images + the rule explainer (empty = the remembered one, else the score API token)');

  /* ---------------- uuids ---------------- */
  const uuidBox = h('textarea', { class: 'mono', rows: 6, 'aria-label': 'Assessment uuids',
    placeholder: 'Assessment uuids — one per line, or separated by commas / spaces' });
  const uuidInfo = h('span', { class: 'small muted' }, '0 assessments');
  const checkUuids = debounce(async () => {
    try {
      const r = await post(`${API}/uuids/check`, { text: uuidBox.value });
      clear(uuidInfo, `${r.uuids.length} assessment(s)`,
        r.duplicates ? ` · ${r.duplicates} duplicate(s) removed` : '',
        r.rejected_count ? h('span', { class: 'ais-c-warn' }, ` · ${r.rejected_count} not a uuid: ${r.rejected.slice(0, 3).join(', ')}`) : '',
        r.too_many ? h('span', { class: 'ais-c-warn' }, ` · max ${r.max} per run`) : '');
      runBtn.disabled = !r.uuids.length || st.running;
      runBtn.textContent = `▶ Score ${r.uuids.length || ''} assessment(s)`;
    } catch { /* typing */ }
  }, 250);
  uuidBox.addEventListener('input', checkUuids);

  const runBtn = h('button', { type: 'button', class: 'btn primary', disabled: true, onclick: startRun }, '▶ Score');
  const cancelBtn = h('button', { type: 'button', class: 'btn danger', hidden: true, onclick: async () => {
    if (current) { await post(`${API}/runs/${current.id}/cancel`).catch(toastError); toast('Cancelling…'); }
  } }, '■ Cancel');

  async function startRun() {
    runBtn.disabled = true;
    try {
      const run = await post(`${API}/runs`, { uuids: uuidBox.value, token: scoreTok.value() || null,
        aicdb_token: aicdbTok.value() || null, breakdown, tag_value: tagValue, load_images: loadImages, explain });
      if (run.rejected?.length) toast(`${run.rejected.length} token(s) were not uuids and were skipped`);
      st.running = true;
      showRun(run);
      loadHistory();
    } catch (e) { toastError(e); runBtn.disabled = false; }
  }

  const form = h('div', { class: 'card' }, h('div', { class: 'card-body stack' },
    h('div', { class: 'row', style: { flexWrap: 'nowrap', gap: '8px' } },
      h('label', { class: 'field', style: { flex: 2 } }, 'Score API base URL', baseInput,
        h('span', { class: 'hint' }, 'POST <base>/api/ai_damage_score/<uuid> — the API scores AND stores to its MongoDB')),
      h('label', { class: 'field', style: { flex: 2 } }, 'AICDB base URL (images)', aicdbInput,
        h('span', { class: 'hint' }, 'only for the image viewer: images, car parts, raw detections'))),
    h('div', { class: 'row', style: { gap: '18px', alignItems: 'center' } },
      checkbox('Breakdown', breakdown, (v) => { breakdown = v; }, 'Per-damage deduction rows (priority, deduction, suppressed)'),
      checkbox('Explain rules', explain, (v) => { explain = v; showExplainWarn(); }, 'Which step + rule removed each damage (read-only explainer in the platform venv)'),
      checkbox('Load images', loadImages, (v) => { loadImages = v; }, 'Image viewer: images + car parts + removed detections from AICDB'),
      h('span', { class: 'small muted' }, 'Scope'),
      segmented([{ value: 'both', label: 'Both' }, { value: 'exterior', label: 'Exterior' }, { value: 'interior', label: 'Interior' }],
        tagValue, (v) => { tagValue = v; }),
      h('span', { class: 'small muted' }, `${st.concurrency} in parallel · images ${st.image_workers} at a time`),
      h('span', { style: { flex: 1 } }),
      h('button', { type: 'button', class: 'btn sm', onclick: async () => openSettings(service, await get(`/api/services/${service.id}/settings`),
        async () => { st = await get(`${API}/status`); showExplainWarn(); }) }, '⚙ Settings')),
    explainWarn,
    h('div', { class: 'row', style: { gap: '12px', alignItems: 'flex-start' } }, scoreTok.el, aicdbTok.el),
    h('label', { class: 'field' }, 'Assessment uuids', uuidBox),
    h('div', { class: 'row' }, uuidInfo, h('span', { style: { flex: 1 } }), cancelBtn, runBtn)));

  /* ---------------- results ---------------- */
  const progress = h('div', { class: 'stack' });
  const resultsBox = h('div', {});
  const historyBox = h('div', { class: 'stack' });
  root.append(form, progress, resultsBox,
    h('div', { class: 'card' }, h('div', { class: 'card-head' }, h('h2', {}, 'Previous runs')), h('div', { class: 'card-body' }, historyBox)));

  const busy = (r) => r.running || ['running', 'waiting'].includes(r.explain?.state);
  function showRun(run) {
    current = run;
    clearTimeout(pollTimer);
    render();
    if (busy(run)) pollTimer = setTimeout(refresh, 1500);
  }

  async function refresh() {
    if (!current || !root.isConnected) return;
    try { showRun(await get(`${API}/runs/${current.id}`)); } catch (e) { toastError(e); }
    if (!busy(current)) { st.running = false; checkUuids(); loadHistory(); }
  }

  function render() {
    const r = current;
    const c = r.counts;
    cancelBtn.hidden = !busy(r);
    const ex = r.explain || { state: 'off' };
    const pct = c.total ? Math.round((100 * c.done) / c.total) : 0;
    clear(progress, h('div', { class: 'card' }, h('div', { class: 'card-body stack' },
      h('div', { class: 'row' }, h('b', {}, `Run ${r.id}`),
        h('span', { class: `pill ${r.running ? 'run' : r.status === 'done' ? 'ok' : 'warn'}` }, r.status),
        h('span', { class: 'small muted' }, `${c.done}/${c.total} answered · ${c.ok} ok · ${c.error} failed · ${c.persisted} stored in Mongo`
          + (r.elapsed_s ? ` · ${r.elapsed_s} s` : '')),
        h('span', { style: { flex: 1 } }),
        h('a', { class: 'btn sm', href: `${API}/runs/${r.id}/export?format=csv` }, '⬇ CSV'),
        h('a', { class: 'btn sm', href: `${API}/runs/${r.id}/export?format=json` }, '⬇ JSON')),
      h('div', { class: 'progress', role: 'progressbar', 'aria-valuenow': pct, 'aria-valuemin': 0, 'aria-valuemax': 100 },
        h('div', { style: { width: `${pct}%` } })),
      ex.state !== 'off' && h('div', { class: 'row small' }, h('b', {}, 'Rule explainer'),
        h('span', { class: `pill ${{ running: 'run', waiting: 'run', done: 'ok', failed: 'err', lost: 'warn' }[ex.state] || ''}` }, ex.state),
        h('span', { class: 'muted' }, ex.state === 'waiting' ? 'starts after the score API answers (it uses the same car angles)' : `${ex.explained}/${c.total} explained`),
        ex.state === 'lost' && h('span', { class: 'muted' }, '(the server restarted while it ran)')),
      ex.error && h('pre', { class: 'ais-json mono small' }, ex.error))));
    clear(resultsBox, overviewCard(r), summaryTable(r));
  }

  /* ---------------- run overview: funnel + rules across all assessments, click to filter ---------------- */
  const KIND_LABEL = { removed: 'removed', suppressed: 'kept, not deducted', upstream: 'rejected by AICDB' };

  function explained(r) {
    return r.uuids.map((u) => ({ u, e: r.explain_results?.[u]?.scopes?.[view.scope] })).filter((x) => x.e);
  }

  function matches(r, u) {
    const x = r.results?.[u];
    const sc = r.explain_results?.[u]?.scopes?.[view.scope];
    const p = view.pick;
    if (p?.type === 'step') {
      const f = sc?.funnel || [];
      if (!(f[p.index - 1] && f[p.index] && f[p.index - 1].count - f[p.index].count > 0)) return false;
    }
    if (p?.type === 'rule' && !(sc?.rules || []).some((rr) => rr.rule === p.rule && rr.kind === p.kind)) return false;
    if (view.condition && x?.[view.scope]?.condition !== view.condition) return false;
    if (view.stored && String(!!x?.persisted) !== view.stored) return false;
    if (view.complete && String(!!x?.complete) !== view.complete) return false;
    if (view.flag === 'error' && x?.status === 'ok') return false;
    if (view.flag === 'mismatch' && !r.explain_results?.[u]?.mismatch) return false;
    if (view.flag === 'no-angle' && !(x?.[view.scope]?.missing_car_angle > 0)) return false;
    return true;
  }

  function overviewCard(r) {
    const rows = explained(r);
    const pick = (p) => { view.pick = p; render(); resultsBox.querySelector('.ais-table')?.scrollIntoView({ behavior: 'smooth', block: 'start' }); };
    const scopeSeg = segmented([{ value: 'exterior', label: 'Exterior' }, { value: 'interior', label: 'Interior' }], view.scope,
      (v) => { view.scope = v; if (view.pick) view.pick = null; render(); });

    // funnel: totals per step + assessments that lost damages at that step
    const labels = rows[0]?.e.funnel.map((f) => f.label) || [];
    const steps = labels.map((label, i) => {
      let total = 0; let withAny = 0; let lost = 0;
      for (const { e } of rows) {
        const c = e.funnel[i]?.count || 0;
        total += c; if (c > 0) withAny += 1;
        if (i > 0 && (e.funnel[i - 1]?.count || 0) - c > 0) lost += 1;
      }
      return { label, total, withAny, lost, i };
    });
    const maxT = Math.max(1, ...steps.map((x) => x.total));
    const funnelEl = h('div', { class: 'stack' }, h('b', { class: 'small' }, `Damages left after each step — ${rows.length} assessment(s)`),
      !steps.length ? h('p', { class: 'muted small' }, r.explain?.state === 'off' ? 'The rule explainer was off for this run.' : 'No explained assessments yet.')
        : h('ol', { class: 'ais-funnel' }, steps.map((x) => h('li', { class: 'ais-ov-step' },
          h('span', { class: 'ais-funnel-label' }, x.label, h('span', { class: 'muted small' }, ` · ${x.withAny} with damages`)),
          h('span', { class: 'ais-bar-track', 'aria-hidden': 'true' }, h('span', { class: 'ais-bar-fill', style: { width: `${Math.max(2, (100 * x.total) / maxT)}%` } })),
          h('b', {}, x.total),
          x.i > 0 && x.lost ? h('button', { type: 'button', class: `btn sm ${view.pick?.type === 'step' && view.pick.index === x.i ? 'primary' : ''}`,
            title: `Show the ${x.lost} assessment(s) that lost damages at "${x.label}"`,
            onclick: () => pick({ type: 'step', index: x.i, label: x.label }) }, `${x.lost} lost here →`) : h('span', {})))));

    // rules: how many assessments each rule hit
    const agg = new Map();
    for (const { u, e } of rows) {
      for (const rr of e.rules || []) {
        const k = `${rr.kind}|${rr.rule}`;
        const a = agg.get(k) || { rule: rr.rule, kind: rr.kind, n: 0, uuids: new Set() };
        a.n += rr.n; a.uuids.add(u); agg.set(k, a);
      }
    }
    const order = { removed: 0, suppressed: 1, upstream: 2 };
    const rules = [...agg.values()].sort((a, b) => order[a.kind] - order[b.kind] || b.uuids.size - a.uuids.size);
    const maxA = Math.max(1, ...rules.map((x) => x.uuids.size));
    const rulesEl = h('div', { class: 'stack' }, h('b', { class: 'small' }, 'Which rules hit which assessments (click to list them)'),
      !rules.length ? h('p', { class: 'muted small' }, 'No rule removed anything.')
        : h('ol', { class: 'ais-funnel' }, rules.map((x) => h('li', { class: 'ais-ov-step' },
          h('button', { type: 'button', class: `btn sm ghost ais-funnel-label ${view.pick?.type === 'rule' && view.pick.rule === x.rule && view.pick.kind === x.kind ? 'ais-picked' : ''}`,
            title: `Show the ${x.uuids.size} assessment(s) hit by: ${x.rule}`,
            onclick: () => pick({ type: 'rule', rule: x.rule, kind: x.kind, label: x.rule }) },
            h('span', { class: `pill ${STATUS_PILL[x.kind]}` }, KIND_LABEL[x.kind]), ' ', x.rule),
          h('span', { class: 'ais-bar-track', 'aria-hidden': 'true' }, h('span', { class: 'ais-bar-fill', style: { width: `${Math.max(2, (100 * x.uuids.size) / maxA)}%` } })),
          h('b', { title: `${x.uuids.size} assessment(s), ${x.n} damage(s)` }, `${x.uuids.size}`),
          h('span', { class: 'muted small' }, `${x.n} dmg`)))));

    const sel = (key, label, opts) => h('select', { 'aria-label': label, value: view[key], onchange: (e) => { view[key] = e.target.value; render(); } },
      opts.map(([v, t]) => h('option', { value: v }, t)));
    const conditions = [...new Set(r.uuids.map((u) => r.results?.[u]?.[view.scope]?.condition).filter(Boolean))].sort();
    const shown = r.uuids.filter((u) => matches(r, u)).length;
    const active = view.pick || view.condition || view.stored || view.complete || view.flag;
    return h('div', { class: 'card' }, h('div', { class: 'card-body stack' },
      h('div', { class: 'row ais-ov-filters' }, h('h2', {}, 'Run overview'), scopeSeg, h('span', { style: { flex: 1 } }),
        sel('condition', 'Condition', [['', `${view.scope} condition: all`], ...conditions.map((c) => [c, c])]),
        sel('stored', 'Stored', [['', 'stored: all'], ['true', 'stored in Mongo'], ['false', 'not stored']]),
        sel('complete', 'Complete', [['', 'complete: all'], ['true', 'complete'], ['false', 'incomplete']]),
        sel('flag', 'Flags', [['', 'flags: none'], ['no-angle', 'missing car angle'], ['mismatch', 'explainer mismatch'], ['error', 'errors']])),
      h('div', { class: 'ais-ov-grid' }, funnelEl, rulesEl),
      active && h('div', { class: 'row' },
        view.pick && h('span', { class: 'pill run' }, `${view.scope} · ${view.pick.type === 'step' ? `lost damages at "${view.pick.label}"` : `hit by "${view.pick.label}"`}`),
        h('span', { class: 'small' }, `showing ${shown} of ${r.uuids.length} assessment(s)`),
        h('button', { type: 'button', class: 'btn sm', onclick: () => { Object.assign(view, { pick: null, condition: '', stored: '', complete: '', flag: '' }); render(); } }, '✕ Clear filters'))));
  }

  function summaryTable(r) {
    const rows = r.uuids.filter((u) => matches(r, u)).map((u) => ({ u, x: r.results?.[u] }));
    return h('div', { class: 'card' }, h('div', { class: 'table-wrap', style: { maxHeight: 'none' } }, h('table', { class: 'data ais-table' },
      h('thead', {}, h('tr', {}, ['Assessment', 'Status', 'Exterior', 'Interior', 'Stored', 'Complete', 'Labeler override', 'Comments', 'Damages', 'Why removed', 'Time']
        .map((t) => h('th', {}, t)))),
      h('tbody', {}, rows.map(({ u, x }) => h('tr', { class: x?.status === 'ok' ? 'ais-click' : '', tabindex: x?.status === 'ok' ? 0 : null,
        onclick: () => x?.status === 'ok' && openDetail(r.id, u),
        onkeydown: (e) => { if (e.key === 'Enter' && x?.status === 'ok') openDetail(r.id, u); } },
      h('td', { class: 'mono' }, short(u), ' ', h('button', { type: 'button', class: 'btn sm ghost', 'aria-label': 'Copy uuid',
        onclick: (e) => { e.stopPropagation(); copyText(u); } }, '⧉')),
      h('td', {}, !x ? h('span', { class: 'pill run' }, 'waiting') : x.status === 'ok' ? h('span', { class: 'pill ok' }, 'ok')
        : h('span', { class: 'pill err', title: x.error || '' }, x.status), x?.error ? h('div', { class: 'small ais-c-warn' }, x.error) : null),
      SCOPES.map((s) => h('td', {}, x?.[s] ? [h('b', {}, x[s].score ?? '—'), ' ', x[s].condition ? h('span', { class: `pill ${condPill(x[s].condition)}` }, x[s].condition) : '']
        : h('span', { class: 'muted' }, '—'))),
      h('td', {}, x?.status === 'ok' ? [yesNo(x.persisted), x.removed ? h('span', { class: 'pill warn', title: 'an earlier stored doc was removed' }, 'removed') : '',
        x.exception_logged ? h('span', { class: 'pill warn', title: 'sent to ai_model_score_exceptions' }, 'exception') : ''] : ''),
      h('td', {}, x?.status === 'ok' ? yesNo(x.complete) : ''),
      h('td', {}, x?.status === 'ok' ? yesNo(x.labeler_override_enabled) : ''),
      h('td', { class: 'small' }, x?.additional_comments && typeof x.additional_comments === 'object'
        ? SCOPES.filter((s) => x.additional_comments[s]).map((s) => h('div', {}, h('span', { class: 'muted' }, `${s}: `), x.additional_comments[s])) : ''),
      h('td', { class: 'small' }, x?.status === 'ok' ? SCOPES.filter((s) => x[s]).map((s) => h('div', {}, `${s[0].toUpperCase()}: ${x[s].damages}`,
        x[s].missing_car_angle ? h('span', { class: 'ais-c-warn' }, ` (${x[s].missing_car_angle} no angle)`) : '')) : ''),
      h('td', { class: 'small' }, whyCell(r.explain_results?.[u], r.explain)),
      h('td', { class: 'small muted' }, x?.elapsed_s != null ? `${x.elapsed_s} s` : '')))))));
  }

  function whyCell(e, ex) {
    if (!ex || ex.state === 'off') return h('span', { class: 'muted' }, '—');
    if (!e) return h('span', { class: 'muted' }, ex.state === 'running' ? 'explaining…' : '—');
    if (e.status !== 'ok') return h('span', { class: 'ais-c-warn', title: e.error || '' }, `explainer: ${e.status}`);
    return h('div', {}, e.removed ? `${e.removed} removed` : 'nothing removed',
      e.top_rule && h('div', { class: 'muted' }, `most: ${e.top_rule}`),
      e.mismatch && h('span', { class: 'pill warn', title: 'the explainer and the platform code disagree' }, 'mismatch'));
  }

  /* ---------------- one assessment ---------------- */
  function imageCtx(runId, uuid) {
    return {
      urlFor: (im, size) => (im && im.file && im.file_key
        ? `${API}/runs/${encodeURIComponent(runId)}/assessments/${encodeURIComponent(uuid)}/images/${encodeURIComponent(im.file_key)}?size=${size}` : null),
      fetchNow: (im) => post(`${API}/runs/${encodeURIComponent(runId)}/assessments/${encodeURIComponent(uuid)}/images/${encodeURIComponent(im.file_key)}/fetch`,
        { aicdb_token: aicdbTok.value() || null }),
      title: `Assessment ${short(uuid)} — images`,
    };
  }

  async function openDetail(runId, uuid) {
    let d;
    try { d = await get(`${API}/runs/${runId}/assessments/${uuid}`); } catch (e) { toastError(e); return; }
    modal(`Assessment ${uuid}`, () => detailView(d, runId), { drawer: true });
  }

  function detailView(d, runId) {
    const body = d.response || {};
    const scopes = SCOPES.filter((s) => d.scopes?.[s]);
    let sc = scopes[0];
    let view = 'damages';
    const galleryFilters = {};
    const tableFilter = { rule: '' };   // survives re-renders (rule bars switch to the table filtered)
    let imageTimer = null;
    const wrap = h('div', { class: 'stack' });
    const inner = h('div', { class: 'stack' });

    async function reloadImages({ quiet = false } = {}) {
      try {
        const fresh = await get(`${API}/runs/${runId}/assessments/${d.uuid}`);
        if (fresh?.scopes) { d.scopes = fresh.scopes; renderScope(); }
      } catch (e) { if (!quiet) toastError(e); }
    }
    function scheduleImageRefresh() {
      clearTimeout(imageTimer);
      const pending = Object.values(d.scopes || {}).some((s) => (s?.images || []).some((im) => im.download === 'pending'));
      if (pending) imageTimer = setTimeout(() => { if (inner.isConnected) reloadImages({ quiet: true }); }, 2000);
    }

    const cm = body.additional_comments || {};
    clear(wrap,
      h('div', { class: 'ais-endpoint' },
        h('div', { class: 'small muted' }, `POST ${d.url} · HTTP ${d.http_status} · ${d.elapsed_s} s`),
        h('div', { class: 'row' },
          SCOPES.map((s) => body[`${s}_model_score`] != null && h('span', { class: 'ais-ep' }, h('span', { class: 'muted small' }, s), ' ',
            h('b', {}, body[`${s}_model_score`]), ' ', body[`${s}_condition`] ? h('span', { class: `pill ${condPill(body[`${s}_condition`])}` }, body[`${s}_condition`]) : '',
            cm[s] && h('span', { class: 'small ais-c-warn' }, ` ${cm[s]}`))),
          h('span', { class: `pill ${body.persisted ? 'ok' : 'warn'}` }, `persisted: ${body.persisted}`),
          body.removed ? h('span', { class: 'pill warn' }, 'removed earlier doc') : '',
          body.exception_logged ? h('span', { class: 'pill warn' }, 'exception logged') : '',
          h('span', { class: `pill ${body.complete ? 'ok' : 'warn'}` }, `complete: ${body.complete}`),
          h('span', { class: `pill ${body.labeler_override_enabled ? 'ok' : ''}` }, `labeler_override_enabled: ${body.labeler_override_enabled}`),
          body.min_score != null && h('span', { class: 'muted small' }, `min_score ${body.min_score}`))),
      (d.notes || []).length ? h('div', { class: 'notice warn small' }, d.notes.map((n) => h('div', {}, n))) : null,
      h('div', { class: 'row' }, h('span', { class: 'mono small' }, d.uuid), h('button', { type: 'button', class: 'btn sm ghost', onclick: () => copyText(d.uuid) }, '⧉'),
        h('span', { style: { flex: 1 } }),
        scopes.length > 1 ? segmented(scopes.map((s) => ({ value: s, label: s[0].toUpperCase() + s.slice(1) })), sc, (v) => { sc = v; renderScope(); }) : null),
      inner,
      h('details', {}, h('summary', { class: 'small muted' }, 'Raw API answer (JSON)'),
        h('div', { class: 'row end' }, h('button', { type: 'button', class: 'btn sm', onclick: () => copyText(JSON.stringify(body, null, 2), 'JSON copied') }, 'Copy JSON')),
        h('pre', { class: 'ais-json mono small' }, JSON.stringify(body, null, 2))));

    function renderScope() {
      const s = d.scopes[sc];
      if (!s) { clear(inner, h('p', { class: 'muted' }, 'Nothing for this scope.')); return; }
      const images = (s.images || []).filter((im) => im && 'damages' in im && Array.isArray(im.damages));
      const ictx = { ...imageCtx(runId, d.uuid), reload: () => reloadImages(), filters: galleryFilters };
      const viewSeg = segmented([{ value: 'damages', label: 'Damage table' }, { value: 'images', label: `🖼 Images (${images.length})` }],
        view, (v) => { view = v; renderScope(); });
      const openImage = (x) => {
        const i = images.findIndex((im) => im.image_name === x.image_name);
        if (i < 0) return toast('Images are not loaded for this run (tick "Load images")', 'err');
        openViewer(images, i, { ...ictx, selectedKey: x.key });
      };
      const ex = s.explain;
      const table = damageTable(s.all_damages || s.damages || [], images.length ? openImage : null, tableFilter);
      clear(inner,
        h('div', { class: 'row' }, h('b', {}, `${sc} score ${s.score ?? '—'} · ${s.condition ?? '—'}`),
          s.total_deduction != null && h('span', { class: 'muted small' }, `total deduction ${s.total_deduction}`),
          s.missing_car_angle ? h('span', { class: 'pill warn' }, `${s.missing_car_angle} damage(s) without car angle`) : '',
          ex?.broken_fp && h('span', { class: 'pill' }, `Broken-FP: ${ex.broken_fp.status}`),
          h('span', { style: { flex: 1 } }), viewSeg),
        explainBanner(d, s),
        ex && h('div', { class: 'grid-2' }, funnel(ex.funnel), ruleBars(ex.rules, (rule) => {
          tableFilter.rule = rule;
          if (view !== 'damages') { view = 'damages'; renderScope(); } else table.setRule(rule);
        })),
        view === 'images'
          ? (images.length ? imagesPanel(images, ictx) : h('p', { class: 'muted' }, 'No images for this run (tick "Load images" and run again).'))
          : table.el);
      scheduleImageRefresh();
    }
    renderScope();
    return wrap;
  }

  function explainBanner(d, s) {
    const st = d.explain_state;
    if (st === 'off') return h('div', { class: 'notice small' }, 'Rule explainer was off for this run — statuses come from the score API only (tick "Explain rules" to see why damages were removed).');
    if (st === 'running') return h('div', { class: 'notice small' }, 'The rule explainer is still running for this assessment — reopen in a moment for the rules.');
    if (st === 'missing') return h('div', { class: 'notice warn small' }, `No rule explanation for this assessment${d.explain_error ? `: ${d.explain_error}` : ' (the explainer failed or was cancelled — see the run header)'}.`);
    const ex = s.explain || {};
    return [
      ex.attribution_mismatch && h('div', { class: 'notice warn small' }, '⚠ The explainer\'s step-by-step run and the platform\'s own function keep different damages — the platform code changed; read the rules with care.'),
      ex.score_differs && h('div', { class: 'notice warn small' }, `⚠ The explainer computed ${ex.score} where the score API answered ${s.score} — inputs differed (e.g. car angles) or the platform changed.`),
      s.disagreements ? h('div', { class: 'notice warn small' }, `⚠ ${s.disagreements} damage(s) where the score API and the explainer disagree (marked ⚠ in the table and the viewer).`) : null,
    ];
  }

  function funnel(steps) {
    const max = Math.max(1, ...(steps || []).map((x) => x.count));
    return h('div', { class: 'stack' }, h('b', { class: 'small' }, 'Damages left after each step'),
      h('ol', { class: 'ais-funnel', 'aria-label': 'Damages left after each step' }, (steps || []).map((x) =>
        h('li', {}, h('span', { class: 'ais-funnel-label' }, x.label),
          h('span', { class: 'ais-bar-track', 'aria-hidden': 'true' }, h('span', { class: 'ais-bar-fill', style: { width: `${Math.max(2, (100 * x.count) / max)}%` } })),
          h('b', {}, x.count)))));
  }

  function ruleBars(rules, onPick) {
    const max = Math.max(1, ...(rules || []).map((r) => r.n));
    const kindLabel = { removed: 'removed', suppressed: 'kept, not deducted', upstream: 'rejected by AICDB' };
    return h('div', { class: 'stack' }, h('b', { class: 'small' }, 'Why were damages removed?'),
      !(rules || []).length ? h('p', { class: 'muted small' }, 'Nothing was removed.')
        : h('ol', { class: 'ais-funnel' }, rules.map((r) => h('li', {},
          h('button', { type: 'button', class: 'btn sm ghost ais-funnel-label', title: `Show only: ${r.rule}`, onclick: () => onPick(r.rule) },
            h('span', { class: `pill ${STATUS_PILL[r.kind]}` }, kindLabel[r.kind]), ' ', r.rule),
          h('span', { class: 'ais-bar-track', 'aria-hidden': 'true' }, h('span', { class: 'ais-bar-fill', style: { width: `${Math.max(2, (100 * r.n) / max)}%` } })),
          h('b', {}, r.n)))));
  }

  function damageTable(damages, openImage, f) {
    let q = '';
    let status = '';
    const box = h('div', {});
    const rules = [...new Set(damages.map((x) => x.rule).filter(Boolean))].sort();
    const statusSel = h('select', { 'aria-label': 'Status', onchange: () => { status = statusSel.value; draw(); } },
      [['', 'status: all'], ['kept', 'kept'], ['suppressed', 'kept, not deducted'], ['removed', 'removed'], ['upstream', 'rejected by AICDB']].map(([v, t]) => h('option', { value: v }, t)));
    const ruleSel = h('select', { 'aria-label': 'Rule', onchange: () => { f.rule = ruleSel.value; draw(); } },
      h('option', { value: '' }, 'rule: all'), rules.map((r) => h('option', { value: r }, r)));
    const search = h('input', { type: 'search', placeholder: 'Filter: type, part, area, angle, image, rule…', 'aria-label': 'Filter damages',
      oninput: debounce(() => { q = search.value.trim().toLowerCase(); draw(); }, 150) });
    const cols = ['Image', 'Status', 'Damage', 'Severity', 'Part', 'Car angle', 'Area | sub area', 'Removed by', 'Rule / detail', 'Deduction', 'BBox'];
    function draw() {
      const xs = damages.filter((x) => (!status || x.status === status) && (!f.rule || x.rule === f.rule) && (!q
        || [x.image_name, x.damage_type, x.part_name, x.car_part, x.car_angle, x.area, x.sub_area, x.severity, x.rule, x.detail, x.removed_by]
          .some((v) => String(v ?? '').toLowerCase().includes(q))));
      ruleSel.value = f.rule;
      clear(box, h('div', { class: 'small muted' }, `${xs.length} of ${damages.length} detection(s)`),
        h('div', { class: 'table-wrap' }, h('table', { class: 'data ais-table' },
          h('thead', {}, h('tr', {}, cols.map((c) => h('th', {}, c)))),
          h('tbody', {}, xs.map((x) => h('tr', { class: x.disagree ? 'ais-disagree' : '' },
            h('td', {}, openImage ? h('button', { type: 'button', class: 'btn sm ghost mono', onclick: () => openImage(x) }, `🖼 ${x.image_name}`)
              : h('span', { class: 'mono small' }, x.image_name)),
            h('td', {}, h('span', { class: `pill ${STATUS_PILL[x.status] || ''}` }, x.status === 'suppressed' ? 'not deducted' : (x.status || 'kept')),
              x.disagree && h('div', { class: 'small ais-c-warn', title: x.disagree }, '⚠ API ≠ explainer')),
            h('td', {}, x.damage_type), h('td', {}, x.severity ?? '—'), h('td', {}, x.part_name || x.car_part || '—'),
            h('td', {}, x.car_angle ? x.car_angle : (x.status === 'kept' || x.status === 'suppressed' ? h('span', { class: 'pill warn' }, 'missing') : '—')),
            h('td', { class: 'mono small' }, `${x.area ?? '—'} | ${x.sub_area ?? '—'}`),
            h('td', { class: 'small' }, x.removed_by || ''),
            h('td', { class: 'small' }, x.rule ? h('div', {}, h('b', {}, x.rule)) : '', x.detail ? h('div', { class: 'muted' }, x.detail) : '',
              x.broken_fp_p != null ? h('div', { class: 'muted' }, `Broken-FP p=${x.broken_fp_p}`) : ''),
            h('td', {}, x.deduction ?? ''),
            h('td', { class: 'mono small' }, Array.isArray(x.bounding_box) ? x.bounding_box.map((v) => Math.round(v)).join(', ') : String(x.bounding_box ?? ''))))))));
    }
    draw();
    return { el: h('div', { class: 'stack' }, h('div', { class: 'row', style: { gap: '8px' } }, statusSel, ruleSel, search), box),
      setRule: (r) => { f.rule = r; draw(); box.scrollIntoView({ behavior: 'smooth', block: 'start' }); } };
  }

  /* ---------------- history ---------------- */
  async function loadHistory() {
    try {
      const list = await get(`${API}/runs`);
      clear(historyBox, !list.length ? h('p', { class: 'muted' }, 'No runs yet.') : list.map((r) => h('div', { class: 'row' },
        h('button', { type: 'button', class: 'btn sm ghost', onclick: async () => showRun(await get(`${API}/runs/${r.id}`)) },
          `${fmt.ago(r.created_at)} · ${r.counts.total} assessment(s) · ${r.counts.ok} ok · ${r.counts.persisted} stored`),
        h('span', { class: `pill ${r.running ? 'run' : r.status === 'done' ? 'ok' : 'warn'}` }, r.status),
        h('span', { style: { flex: 1 } }),
        !r.running && h('button', { type: 'button', class: 'btn sm danger', onclick: async () => {
          if (!(await confirmDialog('Delete run?', 'Removes its answers and downloaded images from this app (not from Mongo).', { okLabel: 'Delete', danger: true }))) return;
          try { await api(`${API}/runs/${r.id}`, { method: 'DELETE' }); if (current?.id === r.id) { current = null; clear(progress); clear(resultsBox); } loadHistory(); } catch (e) { toastError(e); }
        } }, 'Delete'))));
    } catch (e) { toastError(e); }
  }

  loadHistory();
  const latest = (await get(`${API}/runs`).catch(() => []))[0];
  if (latest) showRun(await get(`${API}/runs/${latest.id}`));

  return {
    onShow: () => { if (current?.running) refresh(); },
    async open(ref) {
      const [, runId, uuid] = String(ref).split(':');
      if (!runId) return;
      showRun(await get(`${API}/runs/${runId}`));
      if (uuid) openDetail(runId, uuid);
    },
  };
}
