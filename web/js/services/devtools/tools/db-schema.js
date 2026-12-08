// Schema tree of the Database console: Postgres schemas → tables / views → columns, indexes, constraints;
// MongoDB collections → sampled fields + indexes. Children load when a node is first opened.

import { get } from '../../../core/api.js';
import { clear, debounce, fmt, h } from '../../../core/dom.js';

const B = '/api/devtools/db';
const MAX_ITEMS = 400;  // per schema / list before "show more"

/**
 * handlers: onInsert(text), onQuick(action, target), onLoaded(data), onShowFields(collection, info)
 * Returns el with load(conn, database) and reload().
 */
export function schemaTree(handlers) {
  const filter = h('input', { type: 'search', placeholder: 'Filter tables / collections…', 'aria-label': 'Filter schema' });
  const body = h('div', { class: 'dbc-tree', role: 'tree', 'aria-label': 'Schema' });
  const info = h('div', { class: 'muted small' });
  let conn = null;
  let database = '';
  let data = null;
  let seq = 0;

  const quick = (target) => h('span', { class: 'dbc-quick' },
    [['preview', 'Preview 100'], ['count', 'Count'], ['describe', 'Describe'], ['indexes', 'Indexes']].map(([a, label]) =>
      h('button', { type: 'button', class: 'btn sm ghost', onclick: (e) => { e.preventDefault(); e.stopPropagation(); handlers.onQuick(a, target); } }, label)));

  const insertBtn = (text, label, title) => h('button', { type: 'button', class: 'dbc-leaf', title: title || `Insert “${text}” at the cursor`,
    onclick: () => handlers.onInsert(text) }, label);

  const lazy = (summary, build, cls = '') => {
    const kids = h('div', { class: 'dbc-kids' });
    const d = h('details', { class: cls, role: 'treeitem' }, summary, kids);
    let built = false;
    d.addEventListener('toggle', async () => {
      if (!d.open || built) return;
      built = true;
      clear(kids, h('div', { class: 'muted small' }, 'Loading…'));
      try { clear(kids, await build()); } catch (e) { built = false; clear(kids, h('div', { class: 'notice err' }, e.message)); }
    });
    return d;
  };

  const sizeText = (n) => (n == null ? '' : fmt.bytes(n));
  const rowsText = (n) => (n == null ? '' : `~${fmt.int(n)}`);

  function pgTable(t) {
    const ident = /^[a-z_][a-z0-9_]*$/.test(t.name) ? t.name : `"${t.name.replace(/"/g, '""')}"`;
    const summary = h('summary', {},
      h('span', { class: 'dbc-node' }, t.kind === 'table' || t.kind === 'partitioned' ? '▦ ' : '◫ ', t.name),
      t.kind !== 'table' ? h('span', { class: 'pill' }, t.kind) : null,
      h('span', { class: 'muted small dbc-meta' }, [rowsText(t.est_rows), sizeText(t.total_bytes)].filter(Boolean).join(' · ')),
      quick({ schema: t.schema, table: t.name }));
    if (t.comment) summary.title = t.comment;
    return lazy(summary, async () => {
      const d = await get(`${B}/schema/${conn.id}/pg-table`, { schema: t.schema, table: t.name, database });
      const pkCols = new Set();
      for (const c of d.constraints || []) {
        if (c.type === 'primary key') (/\(([^)]*)\)/.exec(c.definition)?.[1] || '').split(',').forEach((x) => pkCols.add(x.trim().replace(/^"|"$/g, '')));
      }
      return [
        h('div', { class: 'dbc-leaves' }, insertBtn(`${t.schema}.${ident}`, h('span', { class: 'muted' }, `⤷ ${t.schema}.${t.name}`), 'Insert the qualified table name'),
          (d.columns || []).map((c) => insertBtn(/^[a-z_][a-z0-9_]*$/.test(c.name) ? c.name : `"${c.name}"`, [
            h('span', { class: 'mono' }, pkCols.has(c.name) ? '🔑 ' : '', c.name),
            h('span', { class: 'muted small' }, ` ${c.type}${c.nullable ? '' : ' not null'}${c.default ? ` = ${c.default}` : ''}`)],
          c.comment || undefined))),
        d.indexes?.length ? h('details', { class: 'dbc-sub' }, h('summary', {}, `Indexes (${d.indexes.length})`),
          d.indexes.map((i) => insertBtn(i.definition, h('span', { class: 'mono small' }, i.definition), 'Insert the index definition'))) : null,
        d.constraints?.filter((c) => c.type !== 'not null').length ? h('details', { class: 'dbc-sub' }, h('summary', {}, 'Constraints'),
          d.constraints.filter((c) => c.type !== 'not null').map((c) => h('div', { class: 'small mono dbc-def' }, `${c.type}: ${c.definition}`))) : null,
        d.referenced_by?.length ? h('details', { class: 'dbc-sub' }, h('summary', {}, `Referenced by (${d.referenced_by.length})`),
          d.referenced_by.map((c) => h('div', { class: 'small mono dbc-def' }, `${c.from_table}: ${c.definition}`))) : null,
        d.view_definition ? h('details', { class: 'dbc-sub' }, h('summary', {}, 'View definition'),
          h('pre', { class: 'small mono dbc-def' }, d.view_definition)) : null,
      ];
    }, 'dbc-table');
  }

  function mongoColl(c) {
    const summary = h('summary', {},
      h('span', { class: 'dbc-node' }, c.type === 'view' ? '◫ ' : '▤ ', c.name),
      c.type !== 'collection' ? h('span', { class: 'pill' }, c.type) : null,
      h('span', { class: 'muted small dbc-meta' }, [c.count != null ? fmt.int(c.count) : '', sizeText(c.size)].filter(Boolean).join(' · ')),
      quick({ collection: c.name }));
    return lazy(summary, async () => {
      const d = await get(`${B}/schema/${conn.id}/mongo-fields`, { collection: c.name, database, sample: 200 });
      handlers.onFields?.(c.name, d);
      return [
        h('div', { class: 'muted small' }, `${d.sampled} sampled document${d.sampled === 1 ? '' : 's'}`),
        h('div', { class: 'dbc-leaves' }, (d.fields || []).map((f) => insertBtn(f.path, [
          h('span', { class: 'mono' }, f.path),
          h('span', { class: 'muted small' }, ` ${f.types.join('|')} · ${f.pct}%`)], f.example ? `e.g. ${f.example}` : undefined))),
        d.indexes?.length ? h('details', { class: 'dbc-sub' }, h('summary', {}, `Indexes (${d.indexes.length})`),
          d.indexes.map((i) => insertBtn(JSON.stringify(i.key), h('span', { class: 'mono small' },
            `${i.name}: ${JSON.stringify(i.key)}${i.unique ? ' unique' : ''}${i.expireAfterSeconds != null ? ` ttl ${i.expireAfterSeconds}s` : ''}`), 'Insert the index keys'))) : null,
      ];
    }, 'dbc-table');
  }

  function limited(items, render) {
    const box = h('div', {});
    let shown = 0;
    const more = () => {
      const next = items.slice(shown, shown + MAX_ITEMS);
      shown += next.length;
      box.lastChild?.classList?.contains('dbc-more') && box.lastChild.remove();
      box.append(...next.map(render));
      if (shown < items.length) box.append(h('button', { type: 'button', class: 'btn sm dbc-more', onclick: more }, `Show ${Math.min(MAX_ITEMS, items.length - shown)} more of ${items.length - shown}`));
    };
    more();
    return box;
  }

  function render() {
    if (!data) return;
    const q = filter.value.trim().toLowerCase();
    const match = (name) => !q || name.toLowerCase().includes(q);
    if (data.kind === 'postgres') {
      const bySchema = new Map((data.schemas || []).map((s) => [s, []]));
      for (const t of data.tables || []) {
        if (!match(t.name) && !match(`${t.schema}.${t.name}`)) continue;
        if (!bySchema.has(t.schema)) bySchema.set(t.schema, []);
        bySchema.get(t.schema).push(t);
      }
      const nonEmpty = [...bySchema].filter(([, ts]) => ts.length || !q);
      clear(body, nonEmpty.length ? nonEmpty.map(([s, ts]) => h('details', { class: 'dbc-schema', role: 'treeitem', open: s === 'public' || nonEmpty.length === 1 || !!q },
        h('summary', {}, h('span', { class: 'dbc-node' }, '📁 ', s), h('span', { class: 'muted small dbc-meta' }, `${ts.length}`)),
        h('div', { class: 'dbc-kids' }, ts.length ? limited(ts, pgTable) : h('div', { class: 'muted small' }, 'no tables'))))
        : h('div', { class: 'muted small' }, q ? 'Nothing matches.' : 'No schemas.'));
      clear(info, `${(data.tables || []).length} tables / views${(data.tables || []).length >= 5000 ? ' (first 5000)' : ''}`);
    } else {
      const colls = (data.collections || []).filter((c) => match(c.name));
      clear(body, colls.length ? limited(colls, mongoColl) : h('div', { class: 'muted small' }, data.database ? (q ? 'Nothing matches.' : 'No collections.') : 'Pick a database.'));
      clear(info, data.database ? `${(data.collections || []).length} collections in ${data.database}` : '',
        (data.errors || []).length ? h('div', { class: 'small' }, data.errors.join(' · ')) : null);
    }
  }
  filter.addEventListener('input', debounce(render, 150));

  async function load(c, db) {
    conn = c;
    database = db || '';
    data = null;
    const my = ++seq;
    clear(info);
    if (!c) { clear(body, h('div', { class: 'muted small' }, 'Add or pick a connection.')); return null; }
    clear(body, h('div', { class: 'muted small' }, 'Loading schema…'));
    try {
      const d = await get(`${B}/schema/${c.id}`, { database });
      if (my !== seq) return null;
      data = d;
      render();
      handlers.onLoaded?.(d);
      return d;
    } catch (e) {
      if (my === seq) clear(body, h('div', { class: 'notice err' }, e.message));
      handlers.onLoaded?.(null, e);
      return null;
    }
  }

  const el = h('div', { class: 'stack dbc-schema-box' },
    h('div', { class: 'row dt-nowrap' }, filter,
      h('button', { type: 'button', class: 'btn sm', title: 'Reload schema', 'aria-label': 'Reload schema', onclick: () => load(conn, database) }, '↻')),
    info, body);
  el.load = load;
  el.data = () => data;
  return el;
}
