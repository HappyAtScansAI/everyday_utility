// 🗄️ Database console: MongoDB + PostgreSQL connections, query editor, schema tree, explain, export, history, help.
// Unlike most Dev Tools this one talks to the app server (/api/devtools/db), which runs psql / pymongo: connection
// URIs and passwords never reach the browser. Read-only by default; writes need “Allow writes” (and the typed
// connection name on prod). Only options and placeholder values are remembered here (opt/setOpt).

import { ApiError, del, get, post } from '../../../core/api.js';
import { checkbox, segmented } from '../../../core/components.js';
import { clear, confirmDialog, fmt, h, loadCss, modal, toast, toastError } from '../../../core/dom.js';
import { highlight, placeholders } from '../../../core/highlight.js';
import { labelled, notice, opt, setOpt, show } from '../ui.js';
import { connectionForm } from './db-conn.js';
import { helpPanel } from './db-help.js';
import { resultsPanel } from './db-results.js';
import { schemaTree } from './db-schema.js';
import * as L from './db.logic.js';
import { formatSql } from './sql.logic.js';

const T = 'db';
const B = '/api/devtools/db';
const HIGHLIGHT_LIMIT = 200_000;

/* ------------------------------------------------------------------ editor: textarea over a highlighted <pre> */
function codeEditor({ onRun, onExplain, label }) {
  const pre = h('pre', { class: 'dbc-hl', 'aria-hidden': 'true' });
  const ta = h('textarea', { class: 'dbc-ta', spellcheck: false, autocomplete: 'off', autocapitalize: 'off', wrap: 'off',
    'aria-label': label, 'aria-describedby': 'dbc-editor-keys' });
  const el = h('div', { class: 'dbc-editor' }, pre, ta);
  let lang = 'sql';
  let raf = 0;
  let escaped = false;  // Esc then Tab leaves the editor
  const paint = () => {
    raf = 0;
    const text = ta.value;
    if (text.length > HIGHLIGHT_LIMIT) pre.textContent = `${text}\n`;
    else { clear(pre, highlight(text, lang)); pre.append('\n'); }
    sync();
  };
  const sync = () => { pre.scrollTop = ta.scrollTop; pre.scrollLeft = ta.scrollLeft; };
  const schedule = () => { if (!raf) raf = requestAnimationFrame(paint); };
  ta.addEventListener('input', schedule);
  ta.addEventListener('scroll', sync);
  ta.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); onRun(); return; }
    if ((e.ctrlKey || e.metaKey) && e.shiftKey && (e.key === 'E' || e.key === 'e')) { e.preventDefault(); onExplain(); return; }
    if (e.key === 'Escape') { escaped = true; return; }
    if (e.key === 'Tab' && !escaped && !e.ctrlKey && !e.altKey && !e.metaKey) {
      e.preventDefault();
      indent(e.shiftKey);
      return;
    }
    escaped = false;
  });
  ta.addEventListener('blur', () => { escaped = false; });

  function indent(out) {
    const { selectionStart: s, selectionEnd: en, value } = ta;
    const lineStart = value.lastIndexOf('\n', s - 1) + 1;
    if (s === en && !out) { ta.setRangeText('  ', s, en, 'end'); schedule(); return; }
    const block = value.slice(lineStart, en);
    const lines = block.split('\n');
    const changed = lines.map((l) => (out ? l.replace(/^ {1,2}/, '') : `  ${l}`)).join('\n');
    ta.setRangeText(changed, lineStart, en, 'select');
    schedule();
  }

  return {
    el, ta,
    get value() { return ta.value; },
    set value(v) { ta.value = v; paint(); },
    setLang(l) { lang = l; paint(); },
    selection() { return [ta.selectionStart, ta.selectionEnd]; },
    insert(text) {
      ta.focus();
      ta.setRangeText(text, ta.selectionStart, ta.selectionEnd, 'end');
      ta.dispatchEvent(new Event('input'));
    },
  };
}

/* ------------------------------------------------------------------ Mongo form mode */
function mongoForm({ onChange, onRun }) {
  const fields = {};
  const msgs = {};
  const mkArea = (key, ph, rows = 3) => {
    const a = h('textarea', { class: 'dt-input mono dbc-farea', rows, spellcheck: false, placeholder: ph, 'aria-label': key });
    const m = h('div', { class: 'small dbc-fmsg', role: 'status' });
    a.addEventListener('input', () => { m.textContent = L.checkBalanced(a.value); onChange(); });
    a.addEventListener('keydown', (e) => { if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); onRun(); } });
    fields[key] = a; msgs[key] = m;
    return h('div', { class: 'stack dbc-fgroup', dataset: { f: key } }, labelled(key[0].toUpperCase() + key.slice(1), a), m);
  };
  const collList = h('datalist', { id: 'dbc-collections' });
  const collection = h('input', { type: 'text', class: 'mono', list: 'dbc-collections', placeholder: 'collection', 'aria-label': 'Collection', oninput: onChange });
  const op = h('select', { 'aria-label': 'Operation' },
    h('optgroup', { label: 'Read' }, L.MONGO_READ_OPS.map(([v, l]) => h('option', { value: v }, l))),
    h('optgroup', { label: 'Write (needs Allow writes)' }, L.MONGO_WRITE_OPS.map(([v, l]) => h('option', { value: v }, l))));
  const field = h('input', { type: 'text', class: 'mono', placeholder: 'field.path', 'aria-label': 'Field', oninput: onChange });
  const skip = h('input', { type: 'number', min: 0, step: 1, placeholder: '0', 'aria-label': 'Skip', class: 'dbc-num-in' });
  const limit = h('input', { type: 'number', min: 0, step: 1, placeholder: 'row limit', 'aria-label': 'Limit', class: 'dbc-num-in' });
  const groups = {
    filter: mkArea('filter', '{ status: "open", createdAt: { $gte: ISODate("2024-01-01") } }'),
    projection: mkArea('projection', '{ _id: 0, name: 1 }', 2),
    sort: mkArea('sort', '{ createdAt: -1 }', 1),
    pipeline: mkArea('pipeline', '[\n  { $match: { status: "open" } },\n  { $group: { _id: "$type", n: { $sum: 1 } } }\n]', 8),
    documents: mkArea('documents', '{ name: "x" }  or  [{ … }, { … }]', 4),
    update: mkArea('update', '{ $set: { status: "closed" } }', 3),
    options: mkArea('options', '{ upsert: false }', 1),
  };
  const fieldBox = labelled('Field', field);
  const paging = h('div', { class: 'row' }, labelled('Skip', skip), labelled('Limit', limit));
  const layout = (initial = false) => {
    const f = L.mongoFormFields(op.value);
    for (const [k, g] of Object.entries(groups)) g.hidden = !f[k];
    fieldBox.hidden = !f.field;
    fieldBox.querySelector('span').textContent = op.value === 'drop_index' ? 'Index name' : 'Field';
    paging.hidden = !f.paging;
    groups.filter.querySelector('label > span').textContent = op.value === 'create_index' ? 'Keys' : 'Filter';
    if (!initial) onChange();
  };
  op.addEventListener('change', () => layout());
  const el = h('div', { class: 'stack dbc-mform' },
    h('div', { class: 'row' }, labelled('Collection', collection), labelled('Operation', op), fieldBox, paging), collList,
    ...Object.values(groups));
  layout(true);
  return {
    el,
    areas: () => Object.values(fields),
    setCollections(names) { clear(collList, names.map((n) => h('option', { value: n }))); },
    values() {
      const f = L.mongoFormFields(op.value);
      const out = { mode: 'form', collection: collection.value.trim(), op: op.value, field: field.value.trim() };
      for (const k of Object.keys(groups)) if (f[k] && fields[k].value.trim()) out[k] = fields[k].value;
      if (f.paging && skip.value) out.skip = Number(skip.value) || 0;
      if (f.paging && limit.value) out.limit = Number(limit.value) || 0;
      return out;
    },
    texts() { return Object.values(fields).map((a) => a.value).join('\n'); },
    load(m) {
      collection.value = m.collection || '';
      op.value = m.op || 'find';
      field.value = m.field || '';
      skip.value = m.skip ?? '';
      limit.value = m.limit ?? '';
      for (const [k, a] of Object.entries(fields)) a.value = typeof m[k] === 'string' ? m[k] : m[k] != null ? JSON.stringify(m[k], null, 2) : '';
      layout();
    },
    setCollection(name) { collection.value = name; onChange(); },
  };
}

/* ------------------------------------------------------------------ main */
export default async function build() {
  loadCss('/static/css/devtools-db.css');
  const st = {
    conns: [], conn: null, database: '', allowWrites: false, confirmName: '', running: null,
    texts: new Map(), mongoMode: opt(T, 'mongoMode', 'shell'), lastQuick: '', ph: {},
  };
  const isMongo = () => st.conn?.kind === 'mongo';
  const clampInt = (v, lo, hi, d) => { const n = Math.round(Number(v)); return Number.isFinite(n) ? Math.min(hi, Math.max(lo, n)) : d; };
  const status = notice();
  const connSel = h('select', { 'aria-label': 'Connection', class: 'dbc-conn-sel' });
  const connInfo = h('div', { class: 'small muted dbc-conn-info' });
  const testOut = h('div', { class: 'small', role: 'status' });
  const badge = h('span', { class: 'dbc-badge' });
  const dbSel = h('select', { 'aria-label': 'Database', class: 'dbc-db-sel' });
  const writesBox = h('input', { type: 'checkbox', 'aria-label': 'Allow writes' });
  const writesLabel = h('label', { class: 'check dbc-writes', title: 'Read-only unless ticked' }, writesBox, h('span', {}, 'Allow writes'));
  const modeLabel = h('span', { class: 'pill ok dbc-mode' }, '🔒 Read-only');
  const phBox = h('div', { class: 'dbc-ph' });
  const limitIn = h('input', { type: 'number', min: 1, max: 50000, step: 100, value: String(opt(T, 'limit', 500)), class: 'dbc-num-in', 'aria-label': 'Row limit',
    onchange: () => setOpt(T, 'limit', clampInt(limitIn.value, 1, 50000, 500)) });
  const timeoutIn = h('input', { type: 'number', min: 1, max: 600, step: 5, value: String(opt(T, 'timeout', 30)), class: 'dbc-num-in', 'aria-label': 'Statement timeout in seconds',
    onchange: () => setOpt(T, 'timeout', clampInt(timeoutIn.value, 1, 600, 30)) });
  const autoLimit = checkbox('auto-limit', opt(T, 'autoLimit', true), (v) => setOpt(T, 'autoLimit', v),
    'Wrap a single SELECT as SELECT * FROM (…) LIMIT n+1 so the database stops early');
  const analyze = checkbox('ANALYZE', false, null, 'EXPLAIN ANALYZE really runs the SELECT (still read-only)');

  const results = resultsPanel({ onExport: () => exportDialog() });
  const editor = codeEditor({ onRun: () => run('query'), onExplain: () => run('explain'), label: 'Query editor' });
  const form = mongoForm({ onChange: () => refreshPlaceholders(), onRun: () => run('query') });
  let lastFocus = editor.ta;
  editor.ta.addEventListener('focus', () => { lastFocus = editor.ta; });
  form.areas().forEach((a) => a.addEventListener('focus', () => { lastFocus = a; }));
  editor.ta.addEventListener('input', () => refreshPlaceholders());

  const insertAtCursor = (text) => {
    if (lastFocus === editor.ta || !isMongo() || st.mongoMode === 'shell') { editor.insert(text); return; }
    lastFocus.focus();
    lastFocus.setRangeText(text, lastFocus.selectionStart, lastFocus.selectionEnd, 'end');
    lastFocus.dispatchEvent(new Event('input'));
  };
  const help = helpPanel((code) => { insertAtCursor(code); }, 'postgres');
  help.hidden = !opt(T, 'help', false);
  const helpBtn = h('button', { type: 'button', class: 'btn sm', 'aria-expanded': String(!help.hidden), onclick: () => {
    help.hidden = !help.hidden; setOpt(T, 'help', !help.hidden); helpBtn.setAttribute('aria-expanded', String(!help.hidden));
  } }, '❓ Help');

  const modeSeg = segmented([{ value: 'shell', label: 'Shell' }, { value: 'form', label: 'Form' }], st.mongoMode, (v) => setMongoMode(v));
  const toShellBtn = h('button', { type: 'button', class: 'btn sm ghost', title: 'Write the form as a mongosh query in the editor',
    onclick: () => { editor.value = L.formToShell(form.values()); setMongoMode('shell'); } }, '→ as shell text');
  const mongoBar = h('div', { class: 'row dbc-mongo-bar' }, h('span', { class: 'muted small' }, 'Mongo input'), modeSeg, toShellBtn);

  const runBtn = h('button', { type: 'button', class: 'btn primary', onclick: () => run('query'), title: 'Ctrl+Enter' }, '▶ Run');
  const explainBtn = h('button', { type: 'button', class: 'btn', onclick: () => run('explain'), title: 'Ctrl+Shift+E' }, 'Explain');
  const cancelBtn = h('button', { type: 'button', class: 'btn danger', hidden: true, onclick: () => cancelRun() }, '■ Cancel');
  const formatBtn = h('button', { type: 'button', class: 'btn', onclick: () => formatEditor() }, 'Format SQL');
  const saveBtn = h('button', { type: 'button', class: 'btn', onclick: () => saveToLibrary() }, '💾 Save to Library');

  const historyList = h('div', { class: 'dbc-history-list' });
  const history = h('details', { class: 'card dbc-history' },
    h('summary', {}, h('strong', {}, '🕘 History'), h('span', { class: 'muted small' }, ' last runs of this connection')),
    h('div', { class: 'stack' }, h('div', { class: 'row' }, h('button', { type: 'button', class: 'btn sm', onclick: () => loadHistory() }, '↻ Refresh'),
      h('button', { type: 'button', class: 'btn sm danger', onclick: () => clearHistory() }, 'Clear history')), historyList));
  history.addEventListener('toggle', () => { if (history.open) loadHistory(); });

  const schema = schemaTree({
    onInsert: (text) => insertAtCursor(text),
    onQuick: (action, target) => quickAction(action, target),
    onLoaded: (d) => schemaLoaded(d),
  });

  /* ---------------- connections */
  async function loadConnections(selectId) {
    try { st.conns = await get(`${B}/connections`); } catch (e) { show(status, 'err', e.message); st.conns = []; }
    clear(connSel, st.conns.length ? st.conns.map((c) => h('option', { value: c.id }, `${c.kind === 'mongo' ? '🍃' : '🐘'} ${c.name}${c.env_tag ? ` · ${c.env_tag}` : ''}`))
      : h('option', { value: '' }, '— no connections yet —'));
    const want = selectId || st.conn?.id || opt(T, 'conn', '');
    const c = st.conns.find((x) => x.id === want) || st.conns[0] || null;
    if (c) connSel.value = c.id;
    selectConn(c, true);
  }

  function selectConn(c, force = false) {
    if (!force && c?.id === st.conn?.id) return;
    if (st.conn) st.texts.set(st.conn.id, { text: editor.value, form: form.values() });
    st.conn = c;
    setWrites(false);
    clear(testOut);
    if (c) setOpt(T, 'conn', c.id);
    st.ph = c ? opt(T, `ph.${c.id}`, {}) : {};
    const saved = c ? st.texts.get(c.id) : null;
    editor.setLang(c?.kind === 'mongo' ? 'mongo' : 'sql');
    editor.value = saved?.text ?? '';
    if (saved?.form) form.load(saved.form);
    help.setKind(c?.kind === 'mongo' ? 'mongo' : 'postgres');
    renderHeader();
    clear(connInfo, c ? L.describeConn(c) : 'Add a connection to start.', c?.problem ? h('div', { class: 'notice err' }, c.problem) : null,
      c?.notes ? h('div', {}, c.notes) : null);
    st.database = c ? opt(T, `database.${c.id}`, '') : '';
    clear(dbSel, h('option', { value: st.database }, st.database || '(default)'));
    results.reset();
    schema.load(c, st.database);
    if (history.open) loadHistory();
    refreshPlaceholders();
  }

  function schemaLoaded(d) {
    if (!d) return;
    const dbs = d.databases || [];
    const current = st.database || d.database || '';
    const list = [...new Set([current, ...dbs].filter(Boolean))];
    clear(dbSel, list.length ? list.map((n) => h('option', { value: n }, n)) : h('option', { value: '' }, '(default)'));
    dbSel.value = current;
    if (d.kind === 'mongo') form.setCollections((d.collections || []).map((x) => x.name));
  }

  dbSel.addEventListener('change', () => {
    st.database = dbSel.value;
    if (st.conn) setOpt(T, `database.${st.conn.id}`, st.database);
    schema.load(st.conn, st.database);
  });
  connSel.addEventListener('change', () => selectConn(st.conns.find((c) => c.id === connSel.value) || null));

  async function testConn() {
    if (!st.conn) return;
    clear(testOut, h('span', { class: 'pill run' }, 'Testing…'));
    try {
      const r = await post(`${B}/connections/${st.conn.id}/test`);
      clear(testOut, r.ok
        ? h('span', { class: 'pill ok' }, `✓ ${r.latency_ms} ms · ${String(r.server_version || '').split(' ')[0]}${r.database ? ` · ${r.database}` : ''}`)
        : h('div', { class: 'notice err' }, `✗ ${r.error}`));
    } catch (e) { clear(testOut, h('div', { class: 'notice err' }, e.message)); }
  }

  async function removeConn() {
    if (!st.conn) return;
    if (!await confirmDialog('Delete connection', `Delete “${st.conn.name}” and its query history? The database itself is not touched.`, { okLabel: 'Delete', danger: true })) return;
    try { await del(`${B}/connections/${st.conn.id}`); st.texts.delete(st.conn.id); st.conn = null; await loadConnections(); } catch (e) { toastError(e); }
  }

  /* ---------------- header / writes */
  function renderHeader() {
    const c = st.conn;
    clear(badge, c ? [h('span', {}, c.kind === 'mongo' ? '🍃 ' : '🐘 ', h('strong', {}, c.name)),
      h('span', { class: `pill ${L.envClass(c.env_tag)}` }, L.envLabel(c.env_tag))] : h('span', { class: 'muted' }, 'No connection'));
    mongoBar.hidden = !isMongo();
    formatBtn.hidden = isMongo();
    analyze.hidden = isMongo();
    autoLimit.hidden = isMongo();
    editor.el.hidden = isMongo() && st.mongoMode === 'form';
    form.el.hidden = !(isMongo() && st.mongoMode === 'form');
    for (const b of [runBtn, explainBtn, saveBtn]) b.disabled = !c || !!st.running;
  }

  function setMongoMode(v) {
    st.mongoMode = v;
    setOpt(T, 'mongoMode', v);
    modeSeg.value = v;
    renderHeader();
    refreshPlaceholders();
  }

  function setWrites(on) {
    st.allowWrites = on;
    if (!on) st.confirmName = '';
    writesBox.checked = on;
    modeLabel.className = `pill ${on ? 'err' : 'ok'} dbc-mode`;
    modeLabel.textContent = on ? '✏️ Writes allowed' : '🔒 Read-only';
    root.classList.toggle('dbc-writing', on);
  }

  writesBox.addEventListener('change', async () => {
    if (!writesBox.checked) { setWrites(false); return; }
    writesBox.checked = false;
    const c = st.conn;
    if (!c) return;
    if (c.env_tag === 'prod') {
      const typed = await modal('Allow writes on PROD', (close) => {
        const input = h('input', { type: 'text', autocomplete: 'off', 'aria-label': 'Connection name', placeholder: c.name });
        const ok = h('button', { type: 'submit', class: 'btn danger', disabled: true }, 'Allow writes');
        input.addEventListener('input', () => { ok.disabled = input.value !== c.name; });
        return h('form', { class: 'stack', onsubmit: (e) => { e.preventDefault(); if (input.value === c.name) close(input.value); } },
          h('p', { class: 'dbc-m0' }, 'Statements will be able to change data on ', h('strong', {}, c.name), '. Type the connection name to confirm:'),
          input, h('div', { class: 'row end' }, h('button', { type: 'button', class: 'btn', onclick: () => close() }, 'Cancel'), ok));
      });
      if (typed !== c.name) return;
      st.confirmName = typed;
    } else if (!await confirmDialog('Allow writes', `Statements on “${c.name}” will be able to change data until you untick “Allow writes”.`, { okLabel: 'Allow writes', danger: true })) {
      return;
    }
    setWrites(true);
  });

  /* ---------------- placeholders */
  function refreshPlaceholders() {
    const text = isMongo() && st.mongoMode === 'form' ? form.texts() : editor.value;
    const names = placeholders(text);
    if (!names.length) { clear(phBox); phBox.hidden = true; return; }
    phBox.hidden = false;
    const have = new Set([...phBox.querySelectorAll('[data-ph]')].map((n) => n.dataset.ph));
    if (names.length === have.size && names.every((n) => have.has(n.name))) return;
    clear(phBox, h('span', { class: 'muted small' }, 'Values'), names.map(({ name, default: def }) => {
      const v = st.ph[name] || { value: '', type: 'auto' };
      const save = () => { st.ph[name] = { value: input.value, type: type.value }; if (st.conn) setOpt(T, `ph.${st.conn.id}`, st.ph); };
      const input = h('input', { type: 'text', class: 'mono', value: v.value, placeholder: def ?? '', 'aria-label': `Value for ${name}`, oninput: save });
      const type = h('select', { 'aria-label': `Type of ${name}`, onchange: save, title: 'auto: numbers bare, text quoted · list: a, b, c for IN (…) · raw: inserted as typed (table names)' },
        ['auto', 'text', 'number', 'list', 'raw'].map((t) => h('option', { value: t }, t)));
      type.value = v.type || 'auto';
      return h('div', { class: 'dbc-ph-item', dataset: { ph: name } }, h('span', { class: 'mono tk-var' }, `{{${name}}}`), input, type);
    }));
  }

  /* ---------------- running */
  function requestBody(kind, override) {
    const c = st.conn;
    const [s, e] = editor.selection();
    const body = {
      conn_id: c.id, database: st.database, limit: clampInt(limitIn.value, 1, 50000, 500), auto_limit: autoLimit.querySelector('input').checked,
      allow_writes: st.allowWrites, confirm_name: st.confirmName, timeout_s: clampInt(timeoutIn.value, 1, 600, 30),
      analyze: analyze.querySelector('input').checked, request_id: L.newRequestId(),
    };
    const text = override ?? L.runText(editor.value, s, e);
    const names = placeholders(isMongo() && st.mongoMode === 'form' && override == null ? form.texts() : text);
    body.params = L.placeholderParams(names, st.ph);
    if (c.kind === 'postgres') { body.language = 'sql'; body.text = text; } else {
      body.language = 'mongo';
      body.mongo = st.mongoMode === 'form' && override == null ? form.values() : { mode: 'shell', text };
    }
    return body;
  }

  async function run(kind, override) {
    if (!st.conn || st.running) return;
    const body = requestBody(kind, override);
    if (body.language === 'sql' ? !body.text.trim() : (body.mongo.mode === 'shell' && !body.mongo.text.trim())) {
      results.error('Nothing to run — type a query first.'); return;
    }
    st.running = { id: body.request_id, t0: Date.now() };
    cancelBtn.hidden = false;
    renderHeader();
    const tick = setInterval(() => results.running(`${kind === 'explain' ? 'Explaining' : 'Running'}… ${Math.round((Date.now() - st.running.t0) / 1000)} s`), 1000);
    results.running(kind === 'explain' ? 'Explaining…' : 'Running…');
    try {
      const r = await post(`${B}/${kind === 'explain' ? 'explain' : 'query'}`, body);
      if (kind === 'explain') results.showExplain(r); else results.showQuery(r);
    } catch (e) {
      results.error(e.message);
    } finally {
      clearInterval(tick);
      st.running = null;
      cancelBtn.hidden = true;
      renderHeader();
      if (history.open && kind !== 'explain') loadHistory();
    }
  }

  async function cancelRun() {
    if (!st.running) return;
    try { await post(`${B}/cancel/${encodeURIComponent(st.running.id)}`); } catch (e) { toastError(e); }
  }

  async function quickAction(action, target) {
    if (!st.conn) return;
    if (isMongo() && action === 'describe') {
      results.running('Sampling documents…');
      try {
        const d = await get(`${B}/schema/${st.conn.id}/mongo-fields`, { collection: target.collection, database: st.database, sample: 200 });
        results.showLocal(['path', 'types', '% present', 'example'], d.fields.map((f) => [f.path, f.types.join(' | '), f.pct, f.example]),
          `${d.collection}: ${d.sampled} sampled`);
      } catch (e) { results.error(e.message); }
      return;
    }
    const text = L.quickQuery(st.conn.kind, action, target);
    if (isMongo() && st.mongoMode === 'form') setMongoMode('shell');
    if (!editor.value.trim() || editor.value === st.lastQuick) { editor.value = text; st.lastQuick = text; refreshPlaceholders(); }
    await run('query', text);
  }

  function formatEditor() {
    const [s, e] = editor.selection();
    try {
      if (s !== e) editor.ta.setRangeText(formatSql(editor.value.slice(s, e)), s, e, 'select');
      else editor.value = formatSql(editor.value);
      editor.ta.dispatchEvent(new Event('input'));
    } catch (err) { toastError(err); }
  }

  /* ---------------- history */
  async function loadHistory() {
    if (!st.conn) { clear(historyList); return; }
    try {
      const items = await get(`${B}/history`, { conn_id: st.conn.id });
      clear(historyList, items.length ? items.slice(0, 100).map((it) => {
        const text = it.text || (it.mongo ? L.formToShell(it.mongo) : '');
        const first = text.split('\n').map((x) => x.trim()).find((x) => x && !x.startsWith('--') && !x.startsWith('//')) || text.trim();
        return h('button', { type: 'button', class: `dbc-hitem ${it.ok ? '' : 'bad'}`, title: it.error || text.slice(0, 1000),
          onclick: () => {
            if (it.mongo?.mode === 'form') { form.load(it.mongo); setMongoMode('form'); } else {
              if (isMongo()) setMongoMode('shell');
              editor.value = text;
            }
            if (it.database && it.database !== st.database) toast(`ran on database ${it.database}`);
            refreshPlaceholders();
            editor.ta.focus();
          } },
        h('span', { class: it.ok ? 'dbc-ok' : 'dbc-bad', 'aria-label': it.ok ? 'succeeded' : 'failed' }, it.ok ? '✓' : '✗'),
        h('span', { class: 'mono dbc-htext' }, first.slice(0, 160)),
        h('span', { class: 'muted small' }, [it.ok && it.row_count != null ? `${fmt.int(it.row_count)} rows` : '', it.elapsed_ms != null ? L.fmtMs(it.elapsed_ms) : '', fmt.ago(it.ts)].filter(Boolean).join(' · ')));
      }) : h('p', { class: 'muted small' }, 'No runs yet.'));
    } catch (e) { clear(historyList, h('div', { class: 'notice err' }, e.message)); }
  }

  async function clearHistory() {
    if (!st.conn) return;
    if (!await confirmDialog('Clear history', `Delete the saved query history of “${st.conn.name}”?`, { okLabel: 'Clear', danger: true })) return;
    try { await del(`${B}/history?${new URLSearchParams({ conn_id: st.conn.id })}`); loadHistory(); } catch (e) { toastError(e); }
  }

  /* ---------------- library */
  function currentText() {
    if (isMongo() && st.mongoMode === 'form') return L.formToShell(form.values());
    return editor.value;
  }

  async function saveToLibrary() {
    const c = st.conn;
    const content = currentText();
    if (!c || !content.trim()) { toast('Nothing to save', 'err'); return; }
    const first = content.split('\n').map((x) => x.replace(/^\s*(--|\/\/)\s*/, '').trim()).find(Boolean) || 'query';
    await modal('Save to Library', (close) => {
      const name = h('input', { type: 'text', value: first.replace(/[\\/:*?"<>|]+/g, ' ').slice(0, 60).trim(), 'aria-label': 'Name' });
      const desc = h('input', { type: 'text', placeholder: 'optional', 'aria-label': 'Description' });
      const msg = notice();
      return h('form', { class: 'stack', onsubmit: async (e) => {
        e.preventDefault();
        try {
          const item = await post('/api/library/items', { collection: 'DB queries', name: name.value.trim() || 'query', type: isMongo() ? 'mongo' : 'sql',
            content, description: desc.value.trim(), tags: [c.name], env: c.env_tag || '' });
          toast(`Saved to Library: ${item.path || name.value}`, 'ok');
          close(true);
        } catch (err) {
          show(msg, 'err', err instanceof ApiError && err.status === 409 ? `Not saved: ${err.message}` : err.message);
        }
      } },
      labelled('Name', name), labelled('Description', desc),
      h('p', { class: 'muted small dbc-m0' }, `Collection “DB queries” · tag “${c.name}”${c.env_tag ? ` · env ${c.env_tag}` : ''} · ${isMongo() ? 'Mongo (.js)' : 'SQL (.sql)'}`),
      msg, h('div', { class: 'row end' }, h('button', { type: 'button', class: 'btn', onclick: () => close() }, 'Cancel'),
        h('button', { type: 'submit', class: 'btn primary' }, 'Save')));
    });
  }

  /* ---------------- export */
  function exportDialog() {
    if (!st.conn) return;
    const c = st.conn;
    modal('Export all rows', (close) => {
      let fmtVal = opt(T, 'exportFormat', 'csv');
      const tableName = h('input', { type: 'text', class: 'mono', placeholder: 'target table (default: the source table)', 'aria-label': 'Table name for INSERT' });
      const tableBox = labelled('Table name for INSERT', tableName);
      const maxRows = h('input', { type: 'number', min: 1, max: 2000000, step: 1000, value: String(opt(T, 'exportMax', 100000)), 'aria-label': 'Max rows' });
      const formatSeg = segmented([{ value: 'csv', label: 'CSV' }, { value: 'json', label: 'JSON' }, { value: 'jsonl', label: 'JSONL' },
        { value: 'sql_insert', label: 'SQL INSERT' }, { value: 'markdown', label: 'Markdown' }], fmtVal,
      (v) => { fmtVal = v; setOpt(T, 'exportFormat', v); tableBox.hidden = v !== 'sql_insert'; });
      tableBox.hidden = fmtVal !== 'sql_insert';
      const progress = notice();
      const go = h('button', { type: 'submit', class: 'btn primary' }, '⬇ Export');
      const stop = h('button', { type: 'button', class: 'btn', onclick: () => { if (ctl) { ctl.abort(); post(`${B}/cancel/${encodeURIComponent(rid)}`).catch(() => {}); } else close(); } }, 'Cancel');
      let ctl = null;
      let rid = '';
      const submit = async (e) => {
        e.preventDefault();
        const body = { ...requestBody('query'), format: fmtVal, max_rows: clampInt(maxRows.value, 1, 2000000, 100000), table_name: tableName.value.trim() };
        setOpt(T, 'exportMax', body.max_rows);
        delete body.limit;
        rid = body.request_id;
        ctl = new AbortController();
        go.disabled = true;
        show(progress, '', 'Running the query…');
        try {
          const res = await fetch(`${B}/export`, { method: 'POST', signal: ctl.signal,
            headers: { 'x-everyday-utility': '1', 'content-type': 'application/json' }, body: JSON.stringify(body) });
          if (!res.ok) {
            let msg = `${res.status} ${res.statusText}`;
            try { const j = await res.json(); if (typeof j.detail === 'string') msg = j.detail; } catch { /* not JSON */ }
            throw new Error(msg);
          }
          const reader = res.body.getReader();
          const chunks = [];
          let bytes = 0;
          for (;;) {
            const { done, value } = await reader.read();
            if (done) break;
            chunks.push(value);
            bytes += value.length;
            show(progress, '', `Receiving… ${fmt.bytes(bytes)}`);
          }
          const name = L.filenameFromDisposition(res.headers.get('content-disposition'), `export.${fmtVal}`);
          const url = URL.createObjectURL(new Blob(chunks, { type: res.headers.get('content-type') || 'application/octet-stream' }));
          h('a', { href: url, download: name }).click();
          setTimeout(() => URL.revokeObjectURL(url), 5000);
          show(progress, 'ok', `✓ Downloaded ${name} (${fmt.bytes(bytes)})`);
        } catch (err) {
          show(progress, 'err', err.name === 'AbortError' ? 'Export cancelled.' : err.message);
        } finally {
          ctl = null;
          go.disabled = false;
        }
      };
      return h('form', { class: 'stack dbc-export', onsubmit: submit },
        h('p', { class: 'muted small dbc-m0' }, `Runs the ${isMongo() && st.mongoMode === 'form' ? 'form query' : 'editor text (or the selection)'} again on `,
          h('strong', {}, c.name), ' without the row limit — read-only — and streams the file.'),
        h('div', { class: 'dbc-field', role: 'group', 'aria-label': 'Format' }, h('span', {}, 'Format'), formatSeg),
        labelled('Max rows', maxRows), tableBox, progress,
        h('div', { class: 'row end' }, stop, go));
    });
  }

  /* ---------------- layout */
  const side = h('aside', { class: 'card dbc-side', 'aria-label': 'Connections and schema' },
    h('div', { class: 'stack' },
      h('div', { class: 'row dt-nowrap' }, connSel),
      h('div', { class: 'row' },
        h('button', { type: 'button', class: 'btn sm primary', onclick: async () => { const c = await connectionForm(); if (c) loadConnections(c.id); } }, '＋ Connection'),
        h('button', { type: 'button', class: 'btn sm', onclick: async () => { if (!st.conn) return; const c = await connectionForm(st.conn); if (c) loadConnections(c.id); } }, '✎ Edit'),
        h('button', { type: 'button', class: 'btn sm', onclick: testConn }, 'Test'),
        h('button', { type: 'button', class: 'btn sm ghost', 'aria-label': 'Delete connection', title: 'Delete connection', onclick: removeConn }, '🗑')),
      connInfo, testOut),
    h('h4', { class: 'dbc-h' }, 'Schema'), schema);

  const head = h('div', { class: 'row dbc-head' }, badge,
    labelled('Database', dbSel), h('span', { class: 'spacer' }), modeLabel, writesLabel, helpBtn);
  const toolbar = h('div', { class: 'row dbc-toolbar' }, runBtn, explainBtn, cancelBtn, formatBtn,
    h('span', { class: 'spacer' }),
    analyze,
    h('label', { class: 'dbc-inline' }, 'rows', limitIn), autoLimit,
    h('label', { class: 'dbc-inline' }, 'timeout s', timeoutIn), saveBtn);
  const main = h('div', { class: 'stack dbc-main' }, head, help, status, mongoBar, editor.el, form.el,
    h('div', { id: 'dbc-editor-keys', class: 'muted small' }, 'Ctrl+Enter run (selection only, if any) · Ctrl+Shift+E explain · Tab indents, Esc then Tab leaves the editor · {{name}} adds a value field'),
    phBox, toolbar, results, history);
  const root = h('div', { class: 'dt-tool dbc' },
    h('p', { class: 'muted small dbc-m0' }, 'This tool connects through the app server (psql / pymongo) — URIs and passwords stay there. Read-only unless you allow writes.'),
    h('div', { class: 'dbc-grid' }, side, main));

  setWrites(false);
  get(`${B}/status`).then((s) => {
    const msgs = [];
    if (!s.psql) msgs.push('psql was not found on the server — PostgreSQL connections need the PostgreSQL client installed.');
    if (!s.pymongo) msgs.push('pymongo is not installed — run “pip install -r requirements.txt” and restart for MongoDB connections.');
    if (msgs.length) show(status, 'warn', ...msgs.map((m) => h('div', {}, m)));
  }).catch(() => {});
  await loadConnections();

  return {
    el: root,
    clear() { editor.value = ''; form.load({}); results.reset(); refreshPlaceholders(); },
    focus() { editor.ta.focus(); },
  };
}
