// Pure logic for the 🗄️ Database console (no DOM): quick-action queries, result → text conversions, EXPLAIN plan
// flattening, relaxed-JSON sanity checks, Mongo form → shell text. The server does the real parsing and safety checks.

import { markdownTable, quoteIdent, toCsv } from './csv.logic.js';

export const ENV_TAGS = ['', 'local', 'staging', 'prod'];
export const envLabel = (tag) => tag || 'no env';
export const envClass = (tag) => ({ prod: 'err', staging: 'warn', local: 'ok' })[tag] || '';

export const MONGO_READ_OPS = [
  ['find', 'find'], ['find_one', 'findOne'], ['aggregate', 'aggregate'], ['count_documents', 'countDocuments'],
  ['estimated_document_count', 'estimatedDocumentCount'], ['distinct', 'distinct'], ['list_indexes', 'getIndexes'],
];
export const MONGO_WRITE_OPS = [
  ['insert_one', 'insertOne'], ['insert_many', 'insertMany'], ['update_one', 'updateOne'], ['update_many', 'updateMany'],
  ['replace_one', 'replaceOne'], ['delete_one', 'deleteOne'], ['delete_many', 'deleteMany'],
  ['create_index', 'createIndex'], ['drop_index', 'dropIndex'],
];
const SHELL_NAME = Object.fromEntries([...MONGO_READ_OPS, ...MONGO_WRITE_OPS]);
export const isMongoWrite = (op) => MONGO_WRITE_OPS.some(([k]) => k === op);

/** Which form fields an op uses. */
export function mongoFormFields(op) {
  return {
    filter: ['find', 'find_one', 'count_documents', 'distinct', 'update_one', 'update_many', 'replace_one', 'delete_one', 'delete_many', 'create_index'].includes(op),
    projection: ['find', 'find_one'].includes(op),
    sort: ['find', 'find_one'].includes(op),
    paging: op === 'find',
    pipeline: op === 'aggregate',
    field: ['distinct', 'drop_index'].includes(op),
    documents: ['insert_one', 'insert_many'].includes(op),
    update: ['update_one', 'update_many', 'replace_one'].includes(op),
    options: ['update_one', 'update_many', 'replace_one', 'create_index'].includes(op),
  };
}

const qTable = (schema, table) => `${quoteIdent(schema)}.${quoteIdent(table)}`;
const sqlStr = (s) => `'${String(s).replace(/'/g, "''")}'`;
const coll = (name) => `db.getCollection(${JSON.stringify(name)})`;

/** Quick-action query text for a table / collection. action: preview | count | describe | indexes */
export function quickQuery(kind, action, { schema, table, collection, n = 100 }) {
  if (kind === 'postgres') {
    const t = qTable(schema, table);
    if (action === 'preview') return `SELECT *\nFROM ${t}\nLIMIT ${n};`;
    if (action === 'count') return `SELECT count(*) AS rows\nFROM ${t};`;
    if (action === 'describe') {
      return `SELECT column_name, data_type, is_nullable, column_default\nFROM information_schema.columns\n`
        + `WHERE table_schema = ${sqlStr(schema)} AND table_name = ${sqlStr(table)}\nORDER BY ordinal_position;`;
    }
    if (action === 'indexes') {
      return `SELECT indexname, indexdef\nFROM pg_indexes\nWHERE schemaname = ${sqlStr(schema)} AND tablename = ${sqlStr(table)}\nORDER BY indexname;`;
    }
  } else {
    const c = coll(collection);
    if (action === 'preview') return `${c}.find({}).limit(${n})`;
    if (action === 'count') return `${c}.countDocuments({})`;
    if (action === 'describe') return `${c}.aggregate([\n  { $sample: { size: 200 } },\n  { $project: { kv: { $objectToArray: "$$ROOT" } } },\n  { $unwind: "$kv" },\n  { $group: { _id: "$kv.k", types: { $addToSet: { $type: "$kv.v" } }, count: { $sum: 1 } } },\n  { $sort: { _id: 1 } }\n])`;
    if (action === 'indexes') return `${c}.getIndexes()`;
  }
  return '';
}

/** Mongo form fields (texts) → mongosh text, for saving / switching to the shell. */
export function formToShell(f) {
  const op = f.op || 'find';
  const t = (s, fallback = '{}') => (String(s ?? '').trim() || fallback);
  const c = coll(f.collection || 'collection');
  const name = SHELL_NAME[op] || op;
  let s;
  switch (op) {
    case 'find': case 'find_one': {
      const proj = String(f.projection ?? '').trim();
      s = `${c}.${name}(${t(f.filter)}${proj ? `, ${proj}` : ''})`;
      if (String(f.sort ?? '').trim()) s += `.sort(${f.sort.trim()})`;
      if (op === 'find' && Number(f.skip)) s += `.skip(${Number(f.skip)})`;
      if (op === 'find' && Number(f.limit)) s += `.limit(${Number(f.limit)})`;
      return s;
    }
    case 'aggregate': return `${c}.aggregate(${t(f.pipeline, '[]')})`;
    case 'count_documents': return `${c}.countDocuments(${t(f.filter)})`;
    case 'estimated_document_count': return `${c}.estimatedDocumentCount()`;
    case 'distinct': return `${c}.distinct(${JSON.stringify(f.field || '')}, ${t(f.filter)})`;
    case 'list_indexes': return `${c}.getIndexes()`;
    case 'insert_one': case 'insert_many': return `${c}.${name}(${t(f.documents, op === 'insert_many' ? '[]' : '{}')})`;
    case 'update_one': case 'update_many': case 'replace_one': {
      const o = String(f.options ?? '').trim();
      return `${c}.${name}(${t(f.filter)}, ${t(f.update)}${o ? `, ${o}` : ''})`;
    }
    case 'delete_one': case 'delete_many': return `${c}.${name}(${t(f.filter)})`;
    case 'create_index': {
      const o = String(f.options ?? '').trim();
      return `${c}.createIndex(${t(f.filter)}${o ? `, ${o}` : ''})`;
    }
    case 'drop_index': return `${c}.dropIndex(${JSON.stringify(f.field || '')})`;
    default: return `${c}.${name}()`;
  }
}

/**
 * Cheap sanity check for relaxed JSON / shell text: balanced brackets and closed strings / comments.
 * Returns '' when it looks fine, else a message (the server reports exact positions).
 */
export function checkBalanced(text) {
  const stack = [];
  const pairs = { ')': '(', ']': '[', '}': '{' };
  let i = 0;
  let line = 1;
  const s = String(text ?? '');
  while (i < s.length) {
    const c = s[i];
    if (c === '\n') line++;
    if (c === '"' || c === "'" || c === '`') {
      let j = i + 1;
      while (j < s.length && s[j] !== c) { if (s[j] === '\\') j++; if (s[j] === '\n' && c !== '`') return `unclosed string on line ${line}`; j++; }
      if (j >= s.length) return `unclosed string on line ${line}`;
      i = j + 1; continue;
    }
    if (c === '/' && s[i + 1] === '/') { while (i < s.length && s[i] !== '\n') i++; continue; }
    if (c === '/' && s[i + 1] === '*') {
      const j = s.indexOf('*/', i + 2);
      if (j < 0) return `unclosed comment on line ${line}`;
      line += (s.slice(i, j).match(/\n/g) || []).length;
      i = j + 2; continue;
    }
    if ('([{'.includes(c)) stack.push([c, line]);
    else if (')]}'.includes(c)) {
      const top = stack.pop();
      if (!top) return `unexpected “${c}” on line ${line}`;
      if (top[0] !== pairs[c]) return `“${top[0]}” from line ${top[1]} closed by “${c}” on line ${line}`;
    }
    i++;
  }
  if (stack.length) { const [c, l] = stack[stack.length - 1]; return `“${c}” on line ${l} is never closed`; }
  return '';
}

/** Text the user wants to run: the selection when there is one, else everything. */
export function runText(value, start, end) {
  const sel = start !== end ? value.slice(Math.min(start, end), Math.max(start, end)) : '';
  return sel.trim() ? sel : value;
}

/* ------------------------------------------------------------------ results → text */
const cellText = (v) => (v === null || v === undefined ? '' : typeof v === 'object' ? JSON.stringify(v) : String(v));

export function resultCsv(columns, rows) { return toCsv(columns, rows.map((r) => r.map(cellText))); }
export function resultMarkdown(columns, rows) { return markdownTable(columns, rows.map((r) => r.map(cellText))); }

/** Rows as JSON objects (Postgres values typed by their column type when known). */
export function resultObjects(columns, rows, types = []) {
  const conv = types.map((t) => {
    const s = String(t || '').toLowerCase();
    if (s.endsWith('[]')) return null;
    if (s === 'boolean') return (v) => (v === 't' ? true : v === 'f' ? false : v);
    if (s === 'json' || s === 'jsonb') return (v) => { try { return JSON.parse(v); } catch { return v; } };
    if (/^(smallint|integer|bigint|real|double precision|numeric|oid)/.test(s)) {
      // big integers stay strings (JSON numbers would lose digits)
      return (v) => { const n = Number(v); return Number.isFinite(n) && (Number.isSafeInteger(n) || !/^-?\d+$/.test(v)) ? n : v; };
    }
    return null;
  });
  return rows.map((r) => Object.fromEntries(columns.map((c, i) => [c, r[i] === null || r[i] === undefined || !conv[i] ? r[i] ?? null : conv[i](r[i])])));
}

/* ------------------------------------------------------------------ EXPLAIN (Postgres) */
/**
 * Flattens a FORMAT JSON plan into rows {depth, type, relation, index, cost, startup, rows, actualTime, actualRows,
 * loops, selfTime, detail}. selfTime / selfCost exclude children so the most expensive node can be highlighted.
 */
export function pgPlanRows(planJson) {
  const root = Array.isArray(planJson) ? planJson[0] : planJson;
  const out = [];
  const walk = (n, depth) => {
    if (!n) return;
    const kids = n.Plans || [];
    const total = n['Actual Total Time'] != null ? n['Actual Total Time'] * (n['Actual Loops'] || 1) : null;
    const kidsTime = kids.reduce((a, k) => a + (k['Actual Total Time'] != null ? k['Actual Total Time'] * (k['Actual Loops'] || 1) : 0), 0);
    const kidsCost = kids.reduce((a, k) => a + (k['Total Cost'] || 0), 0);
    const detail = [];
    for (const k of ['Join Type', 'Strategy', 'Scan Direction', 'Hash Cond', 'Merge Cond', 'Index Cond', 'Recheck Cond', 'Filter', 'Join Filter', 'Sort Key', 'Group Key', 'Rows Removed by Filter', 'Sort Method', 'Workers Launched']) {
      if (n[k] != null) detail.push(`${k}: ${Array.isArray(n[k]) ? n[k].join(', ') : n[k]}`);
    }
    out.push({
      depth, type: n['Node Type'],
      relation: n['Relation Name'] ? `${n.Schema ? `${n.Schema}.` : ''}${n['Relation Name']}${n.Alias && n.Alias !== n['Relation Name'] ? ` ${n.Alias}` : ''}` : (n['CTE Name'] || n['Function Name'] || ''),
      index: n['Index Name'] || '', startup: n['Startup Cost'], cost: n['Total Cost'], rows: n['Plan Rows'],
      actualTime: n['Actual Total Time'], actualRows: n['Actual Rows'], loops: n['Actual Loops'],
      selfTime: total != null ? Math.max(0, total - kidsTime) : null, selfCost: Math.max(0, (n['Total Cost'] || 0) - kidsCost), detail,
    });
    for (const k of kids) walk(k, depth + 1);
  };
  walk(root?.Plan, 0);
  return { rows: out, planning: root?.['Planning Time'], execution: root?.['Execution Time'] };
}

/** Index of the node with the highest self time (ANALYZE) or self cost. */
export function mostExpensive(rows) {
  if (!rows.length) return -1;
  const key = rows.some((r) => r.selfTime != null) ? 'selfTime' : 'selfCost';
  let best = 0;
  rows.forEach((r, i) => { if ((r[key] ?? 0) > (rows[best][key] ?? 0)) best = i; });
  return best;
}

export const fmtMs = (ms) => (ms == null ? '' : ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(ms < 10000 ? 2 : 1)} s`);

/** "eu@host:5432/db" style summary of a masked connection (never has a password). */
export function describeConn(c) {
  if (!c) return '';
  if (c.source === 'env_file') {
    const st = Object.entries(c.env_status || {}).map(([k, v]) => `${k} ${v ? '✓' : '✗'}`).join(', ');
    return `${c.env_file} · ${c.env_var}${st ? ` (${st})` : ''}`;
  }
  const t = c.target || {};
  if (t.problem) return t.problem;
  return `${t.scheme}://${t.user ? `${t.user}@` : ''}${(t.hosts || []).join(',')}/${t.database || ''}`;
}

/** Placeholder values remembered per connection, filtered to the names in the text. */
export function placeholderParams(names, values) {
  const out = {};
  for (const { name } of names) {
    const v = values[name];
    if (v && v.value !== '') out[name] = { value: v.value, type: v.type || 'auto' };
  }
  return out;
}

export const newRequestId = () => `r${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`;

export function filenameFromDisposition(header, fallback) {
  const m = /filename="?([^";]+)"?/i.exec(header || '');
  return m ? m[1] : fallback;
}
