// Results area of the Database console: status line, Table / JSON / Explain tabs, copy buttons. DOM is built with
// h() only (cell values are text nodes), big results render in pages of 1000 rows.

import { segmented } from '../../../core/components.js';
import { clear, copyText, fmt, h } from '../../../core/dom.js';
import * as L from './db.logic.js';

const PAGE = 1000;
const TITLE_MAX = 2000;

function cellNode(v) {
  if (v === null || v === undefined) return h('span', { class: 'dbc-null' }, 'NULL');
  if (typeof v === 'boolean') return h('span', { class: 'dbc-bool' }, String(v));
  if (typeof v === 'number') return h('span', { class: 'dbc-num' }, String(v));
  return String(v);
}

/** Collapsible JSON tree; children are built when a node is first opened. */
export function jsonTree(value, key = null, depth = 0) {
  const label = key === null ? null : h('span', { class: 'dbc-jk' }, typeof key === 'number' ? `${key}` : JSON.stringify(key), ': ');
  if (value === null || typeof value !== 'object') {
    const cls = value === null ? 'null' : typeof value;
    return h('div', { class: 'dbc-jleaf' }, label, h('span', { class: `dbc-jv-${cls}` }, JSON.stringify(value)));
  }
  const isArr = Array.isArray(value);
  const entries = isArr ? value.map((v, i) => [i, v]) : Object.entries(value);
  if (!entries.length) return h('div', { class: 'dbc-jleaf' }, label, isArr ? '[]' : '{}');
  // Extended JSON wrappers ({"$oid": …}, {"$date": …}) read better on one line
  if (!isArr && entries.length === 1 && entries[0][0].startsWith('$') && (entries[0][1] === null || typeof entries[0][1] !== 'object')) {
    return h('div', { class: 'dbc-jleaf' }, label, h('span', { class: 'dbc-jv-ext' }, `${entries[0][0].slice(1)}(${JSON.stringify(entries[0][1])})`));
  }
  const preview = isArr ? `[ ${entries.length} item${entries.length === 1 ? '' : 's'} ]` : `{ ${entries.slice(0, 4).map(([k]) => k).join(', ')}${entries.length > 4 ? ', …' : ''} }`;
  const kids = h('div', { class: 'dbc-jkids' });
  const d = h('details', { open: depth < 1 }, h('summary', {}, label, h('span', { class: 'muted' }, preview)), kids);
  let built = false;
  const build = () => {
    if (built) return;
    built = true;
    const shown = entries.slice(0, 500);
    kids.append(...shown.map(([k, v]) => jsonTree(v, k, depth + 1)));
    if (entries.length > shown.length) kids.append(h('div', { class: 'muted small' }, `… ${entries.length - shown.length} more (copy as JSON to see all)`));
  };
  if (d.open) build();
  d.addEventListener('toggle', () => { if (d.open) build(); });
  return d;
}

export function resultsPanel({ onExport }) {
  let res = null;          // last query result
  let explainRes = null;
  let view = 'table';
  const status = h('div', { class: 'dbc-status', role: 'status', 'aria-live': 'polite' });
  const body = h('div', { class: 'dbc-results-body' });
  const tabs = segmented([{ value: 'table', label: 'Table' }, { value: 'json', label: 'JSON' }, { value: 'explain', label: 'Explain' }], view,
    (v) => { view = v; render(); });

  const shown = () => {
    if (!res) return { columns: [], rows: [] };
    return { columns: res.columns || [], rows: res.rows || [] };
  };
  const asObjects = () => (res?.docs ? res.docs : L.resultObjects(res?.columns || [], res?.rows || [], res?.types || []));
  const copyBar = h('div', { class: 'row dbc-copy' },
    h('button', { type: 'button', class: 'btn sm', onclick: () => { const s = shown(); copyText(L.resultCsv(s.columns, s.rows), 'Copied as CSV'); } }, 'Copy CSV'),
    h('button', { type: 'button', class: 'btn sm', onclick: () => { const s = shown(); copyText(L.resultMarkdown(s.columns, s.rows), 'Copied as Markdown'); } }, 'Copy Markdown'),
    h('button', { type: 'button', class: 'btn sm', onclick: () => copyText(JSON.stringify(asObjects(), null, 2), 'Copied as JSON') }, 'Copy JSON'),
    h('button', { type: 'button', class: 'btn sm primary', onclick: () => onExport() }, '⬇ Export all…'));

  function table() {
    const { columns, rows } = shown();
    if (!columns.length) {
      return h('p', { class: 'muted small' }, res?.messages?.length ? res.messages.join(' · ') : 'No rows returned.');
    }
    const tbody = h('tbody');
    let n = 0;
    const more = h('button', { type: 'button', class: 'btn sm' });
    const addPage = () => {
      const page = rows.slice(n, n + PAGE);
      n += page.length;
      tbody.append(...page.map((r, ri) => h('tr', {}, h('td', { class: 'dbc-rn' }, String(n - page.length + ri + 1)),
        r.map((v) => {
          const full = v === null || v === undefined ? '' : String(v);
          return h('td', { title: full.length > TITLE_MAX ? `${full.slice(0, TITLE_MAX)}…` : full || undefined,
            tabindex: 0, onclick: () => copyText(full, 'Cell copied'), onkeydown: (e) => { if (e.key === 'Enter') copyText(full, 'Cell copied'); } }, cellNode(v));
        }))));
      more.hidden = n >= rows.length;
      more.textContent = `Show ${Math.min(PAGE, rows.length - n)} more (${fmt.int(rows.length - n)} hidden)`;
    };
    more.onclick = addPage;
    addPage();
    const types = res?.types || [];
    return h('div', { class: 'stack' },
      h('div', { class: 'table-wrap dbc-table-wrap' }, h('table', { class: 'data dbc-table' },
        h('thead', {}, h('tr', {}, h('th', { class: 'dbc-rn' }, '#'), columns.map((c, i) => h('th', { title: types[i] ? `${c} (${types[i]})` : c }, c,
          types[i] ? h('span', { class: 'dbc-type' }, types[i]) : null)))),
        tbody)),
      more,
      h('p', { class: 'muted small dbc-m0' }, 'Click a cell to copy its value.'));
  }

  function json() {
    const objs = asObjects();
    if (!objs.length) return h('p', { class: 'muted small' }, 'No documents.');
    const box = h('div', { class: 'dbc-json mono' });
    let n = 0;
    const more = h('button', { type: 'button', class: 'btn sm' });
    const addPage = () => {
      const page = objs.slice(n, n + 200);
      n += page.length;
      box.append(...page.map((o, i) => jsonTree(o, n - page.length + i, objs.length > 1 ? 1 : 0)));
      more.hidden = n >= objs.length;
      more.textContent = `Show more (${fmt.int(objs.length - n)} hidden)`;
    };
    more.onclick = addPage;
    addPage();
    return h('div', { class: 'stack' }, box, more);
  }

  function explainView() {
    if (!explainRes) return h('p', { class: 'muted small' }, 'Press Explain (Ctrl+Shift+E) to see the query plan.');
    const e = explainRes;
    const notes = (e.notes || []).map((n) => h('div', { class: 'notice warn' }, n));
    if (e.language === 'sql') {
      const { rows, planning, execution } = L.pgPlanRows(e.plan);
      const worst = L.mostExpensive(rows);
      return h('div', { class: 'stack' }, notes,
        h('div', { class: 'row small muted' }, e.analyze ? 'EXPLAIN ANALYZE (the query ran)' : 'EXPLAIN (estimates — tick ANALYZE for actual times)',
          planning != null ? `· planning ${L.fmtMs(planning)}` : '', execution != null ? `· execution ${L.fmtMs(execution)}` : ''),
        h('div', { class: 'dbc-plan', role: 'tree', 'aria-label': 'Query plan' }, rows.map((r, i) => h('div', {
          class: `dbc-plan-node${i === worst ? ' worst' : ''}`, style: { paddingLeft: `${8 + r.depth * 18}px` }, role: 'treeitem' },
        h('div', {}, h('strong', {}, r.depth ? '↳ ' : '', r.type), r.relation ? h('span', {}, ' on ', h('span', { class: 'mono' }, r.relation)) : null,
          r.index ? h('span', {}, ' using ', h('span', { class: 'mono' }, r.index)) : null,
          i === worst ? h('span', { class: 'pill err' }, e.analyze ? 'slowest step' : 'most expensive') : null),
        h('div', { class: 'small muted' },
          `cost ${r.startup?.toFixed?.(2) ?? r.startup}..${r.cost?.toFixed?.(2) ?? r.cost} · est. rows ${fmt.int(r.rows)}`,
          r.actualTime != null ? ` · actual ${L.fmtMs(r.actualTime)} × ${r.loops} loop${r.loops === 1 ? '' : 's'}, rows ${fmt.int(r.actualRows)}` : '',
          r.selfTime != null ? ` · self ${L.fmtMs(r.selfTime)}` : ''),
        r.detail.length ? h('div', { class: 'small mono dbc-plan-detail' }, r.detail.join(' · ')) : null))),
        h('details', {}, h('summary', { class: 'small' }, 'Raw plan (JSON)'), h('div', { class: 'dbc-json mono' }, jsonTree(e.plan, null, 0))));
    }
    const s = e.summary || {};
    return h('div', { class: 'stack' },
      h('div', { class: 'row' },
        s.collscan ? h('span', { class: 'pill err' }, 'COLLSCAN — no index used') : s.indexes?.length ? h('span', { class: 'pill ok' }, `index: ${s.indexes.join(', ')}`) : null,
        h('span', { class: 'pill' }, `returned ${fmt.int(s.n_returned)}`),
        h('span', { class: 'pill' }, `docs examined ${fmt.int(s.docs_examined)}`),
        h('span', { class: 'pill' }, `keys examined ${fmt.int(s.keys_examined)}`),
        s.time_ms != null ? h('span', { class: 'pill' }, `${s.time_ms} ms`) : null,
        s.rejected_plans ? h('span', { class: 'pill' }, `${s.rejected_plans} rejected plan${s.rejected_plans === 1 ? '' : 's'}`) : null),
      s.n_returned && s.docs_examined > s.n_returned * 10
        ? h('div', { class: 'notice warn' }, `Examined ${fmt.int(s.docs_examined)} documents to return ${fmt.int(s.n_returned)} — an index on the filter / sort fields would help.`) : null,
      s.pipeline_stages?.length ? h('div', { class: 'small muted' }, `pipeline: ${s.pipeline_stages.join(' → ')}`) : null,
      h('div', { class: 'dbc-plan' }, (s.stages || []).map((st) => h('div', { class: `dbc-plan-node${st.stage === 'COLLSCAN' ? ' worst' : ''}`, style: { paddingLeft: `${8 + st.depth * 18}px` } },
        h('strong', {}, st.depth ? '↳ ' : '', st.stage), st.index ? h('span', {}, ' using ', h('span', { class: 'mono' }, st.index)) : null,
        st.keys ? h('span', { class: 'small muted mono' }, ` ${JSON.stringify(st.keys)}`) : null))),
      h('details', {}, h('summary', { class: 'small' }, 'Raw explain output'), h('div', { class: 'dbc-json mono' }, jsonTree(e.raw, null, 0))));
  }

  function render() {
    tabs.value = view;
    copyBar.hidden = view === 'explain' || !res;
    if (view === 'explain') { clear(body, explainView()); return; }
    if (!res) { clear(body, h('p', { class: 'muted small' }, 'Run a query (Ctrl+Enter) to see results here.')); return; }
    clear(body, view === 'json' ? json() : table());
  }

  function statusLine(kind, ...parts) {
    clear(status, h('div', { class: `row dbc-status-${kind}` }, ...parts));
  }

  const el = h('section', { class: 'card dbc-results', 'aria-label': 'Results' },
    h('div', { class: 'row dbc-results-head' }, tabs, h('span', { class: 'spacer' }), copyBar), status, body);

  el.running = (label) => statusLine('run', h('span', { class: 'pill run' }, label || 'Running…'));
  el.error = (msg) => statusLine('err', h('div', { class: 'notice err dbc-err' }, h('pre', {}, msg)));
  el.showQuery = (r) => {
    res = r;
    if (view === 'explain') view = 'table';
    statusLine('ok',
      h('span', { class: 'pill ok' }, `${fmt.int(r.row_count)} ${r.language === 'mongo' ? 'document' : 'row'}${r.row_count === 1 ? '' : 's'}`),
      r.truncated ? h('span', { class: 'pill warn' }, `showing first ${fmt.int(r.row_count)}`) : null,
      h('span', { class: 'pill' }, L.fmtMs(r.elapsed_ms)),
      r.statement_kind ? h('span', { class: 'pill' }, r.statement_kind) : null,
      r.notice ? h('span', { class: 'muted small' }, r.notice) : null);
    render();
  };
  el.showExplain = (r) => {
    explainRes = r;
    view = 'explain';
    statusLine('ok', h('span', { class: 'pill ok' }, 'plan'), h('span', { class: 'pill' }, L.fmtMs(r.elapsed_ms)),
      r.statement_kind ? h('span', { class: 'pill' }, r.statement_kind) : null);
    render();
  };
  /** Show client-side rows (e.g. sampled Mongo fields) as if they were a result. */
  el.showLocal = (columns, rows, label) => {
    el.showQuery({ columns, rows, row_count: rows.length, elapsed_ms: 0, statement_kind: label, language: 'local' });
  };
  el.reset = () => { res = null; explainRes = null; clear(status); render(); };
  el.current = () => res;
  render();
  return el;
}
