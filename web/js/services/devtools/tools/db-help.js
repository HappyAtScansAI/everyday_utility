// ❓ Help panel of the Database console: Postgres + MongoDB cheat sheets with click-to-insert snippets and a short
// "how this console works". Snippets are plain text; insert(text) puts them into the editor at the cursor.

import { segmented } from '../../../core/components.js';
import { clear, h } from '../../../core/dom.js';
import { highlight } from '../../../core/highlight.js';

const PG = [
  ['Sizes & rows', [
    ['Biggest tables (total size incl. indexes + TOAST)', `SELECT n.nspname AS schema, c.relname AS table,
       pg_size_pretty(pg_total_relation_size(c.oid)) AS total,
       pg_size_pretty(pg_relation_size(c.oid)) AS heap,
       pg_size_pretty(pg_indexes_size(c.oid)) AS indexes
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema')
ORDER BY pg_total_relation_size(c.oid) DESC
LIMIT 20;`],
    ['Row estimates (fast, from statistics)', `SELECT schemaname, relname, n_live_tup AS est_rows, n_dead_tup, last_autovacuum, last_autoanalyze
FROM pg_stat_user_tables
ORDER BY n_live_tup DESC
LIMIT 30;`],
    ['Database size', 'SELECT pg_size_pretty(pg_database_size(current_database()));'],
  ]],
  ['Activity & locks', [
    ['Running queries', `SELECT pid, usename, state, now() - query_start AS running_for, wait_event_type, wait_event,
       left(query, 200) AS query
FROM pg_stat_activity
WHERE state <> 'idle' AND pid <> pg_backend_pid()
ORDER BY query_start;`],
    ['Cancel / terminate a query — needs Allow writes', `-- needs “Allow writes”: cancel first, terminate only if cancel does not help
SELECT pg_cancel_backend({{pid}});
-- SELECT pg_terminate_backend({{pid}});`],
    ['Who blocks whom', `SELECT blocked.pid AS blocked_pid, left(blocked.query, 80) AS blocked_query,
       blocking.pid AS blocking_pid, left(blocking.query, 80) AS blocking_query,
       now() - blocked.query_start AS waiting_for
FROM pg_stat_activity blocked
JOIN LATERAL unnest(pg_blocking_pids(blocked.pid)) AS b(pid) ON true
JOIN pg_stat_activity blocking ON blocking.pid = b.pid;`],
    ['Locks by relation', `SELECT l.locktype, l.mode, l.granted, l.pid, c.relname
FROM pg_locks l LEFT JOIN pg_class c ON c.oid = l.relation
WHERE l.pid <> pg_backend_pid()
ORDER BY l.granted, c.relname;`],
  ]],
  ['Indexes & performance', [
    ['Index usage (unused indexes first)', `SELECT schemaname, relname AS table, indexrelname AS index, idx_scan,
       pg_size_pretty(pg_relation_size(indexrelid)) AS size
FROM pg_stat_user_indexes
ORDER BY idx_scan, pg_relation_size(indexrelid) DESC
LIMIT 30;`],
    ['Tables read by sequential scans', `SELECT relname, seq_scan, seq_tup_read, idx_scan, n_live_tup
FROM pg_stat_user_tables
ORDER BY seq_tup_read DESC
LIMIT 20;`],
    ['Slowest queries (pg_stat_statements, if installed)', `-- needs the pg_stat_statements extension (see \\dx)
SELECT calls, round(total_exec_time) AS total_ms, round(mean_exec_time::numeric, 1) AS mean_ms, rows,
       left(query, 200) AS query
FROM pg_stat_statements
ORDER BY total_exec_time DESC
LIMIT 20;`],
    ['EXPLAIN tips', `-- Use the Explain button (Ctrl+Shift+E). Tick ANALYZE to really run a SELECT and see actual times.
-- Look for: Seq Scan on big tables with a selective Filter → missing index;
-- estimated rows far from actual rows → ANALYZE the table / stale statistics;
-- Nested Loop with many loops → consider a Hash Join (check join keys are indexed);
-- Sort / Hash with "Disk" → work_mem too small for this query.`],
  ]],
  ['JSONB', [
    ['Operators -> ->> @> ?', `SELECT data -> 'customer' AS customer_json,      -- json value
       data ->> 'status' AS status,                -- text
       data #>> '{address,city}' AS city           -- text at a path
FROM {{table}}
WHERE data @> '{"status": "open"}'                 -- contains (uses a GIN index)
  AND data ? 'customer'                           -- key exists
LIMIT 50;`],
    ['jsonb_path_query / expand arrays', `SELECT id, jsonb_path_query(data, '$.items[*] ? (@.qty > 1)') AS item
FROM {{table}}
LIMIT 50;
-- SELECT id, e.value FROM {{table}}, jsonb_array_elements(data -> 'items') AS e;`],
  ]],
  ['Dates & time', [
    ['Last N days, per day', `SELECT date_trunc('day', created_at) AS day, count(*)
FROM {{table}}
WHERE created_at >= now() - interval '7 days'
GROUP BY 1
ORDER BY 1;`],
    ['Formatting & time zones', `SELECT to_char(now(), 'YYYY-MM-DD HH24:MI:SS') AS local_text,
       now() AT TIME ZONE 'UTC' AS utc,
       now() AT TIME ZONE 'Asia/Kolkata' AS ist,
       extract(epoch FROM now())::bigint AS epoch,
       to_timestamp(1700000000) AS from_epoch;`],
  ]],
  ['Query patterns', [
    ['Window functions: latest row per group', `SELECT *
FROM (
  SELECT t.*, row_number() OVER (PARTITION BY {{key}} ORDER BY created_at DESC) AS rn
  FROM {{table}} t
) x
WHERE rn = 1;`],
    ['Running total / lag', `SELECT day, amount,
       sum(amount) OVER (ORDER BY day) AS running_total,
       amount - lag(amount) OVER (ORDER BY day) AS change
FROM daily_totals;`],
    ['CTE', `WITH recent AS (
  SELECT * FROM {{table}} WHERE created_at >= now() - interval '1 day'
)
SELECT status, count(*) FROM recent GROUP BY status ORDER BY 2 DESC;`],
    ['string_agg / array_agg', `SELECT customer_id, string_agg(DISTINCT status, ', ' ORDER BY status) AS statuses,
       array_agg(id ORDER BY id) AS ids
FROM {{table}}
GROUP BY customer_id;`],
    ['Upsert — needs Allow writes', `INSERT INTO {{table}} (id, name, updated_at)
VALUES (1, 'x', now())
ON CONFLICT (id) DO UPDATE
SET name = EXCLUDED.name, updated_at = EXCLUDED.updated_at;`],
    ['Duplicates', `SELECT {{key}}, count(*)
FROM {{table}}
GROUP BY {{key}}
HAVING count(*) > 1
ORDER BY 2 DESC;`],
  ]],
  ['psql describe commands', [
    ['List tables / describe one', '\\dt+\n\\d+ {{table}}'],
    ['Databases, schemas, extensions', '\\l\n\\dn\n\\dx'],
  ]],
];

const MONGO = [
  ['Query operators', [
    ['$in $nin $gt $exists', `db.getCollection("{{collection}}").find({
  status: { $in: ["open", "pending"] },
  type: { $nin: ["test"] },
  amount: { $gt: 100, $lte: 1000 },
  deletedAt: { $exists: false }
}).limit(50)`],
    ['$regex (case-insensitive) / $type / $size', `db.getCollection("{{collection}}").find({
  email: { $regex: "@example\\\\.com$", $options: "i" },
  phone: { $type: "string" },
  tags: { $size: 3 }
})`],
    ['$elemMatch (array of objects)', `db.getCollection("{{collection}}").find({
  items: { $elemMatch: { sku: "A1", qty: { $gte: 2 } } }
})`],
    ['$or / $and', `db.getCollection("{{collection}}").find({
  $or: [{ status: "open" }, { priority: { $gte: 3 } }]
})`],
  ]],
  ['Projection, sort, limit', [
    ['Only some fields, newest first', `db.getCollection("{{collection}}").find({}, { _id: 0, name: 1, createdAt: 1 })
  .sort({ createdAt: -1 })
  .skip(0)
  .limit(20)`],
    ['Distinct values', 'db.getCollection("{{collection}}").distinct("status", {})'],
    ['Count', 'db.getCollection("{{collection}}").countDocuments({ status: "open" })'],
  ]],
  ['Dates & ObjectId', [
    ['Date range with ISODate', `db.getCollection("{{collection}}").find({
  createdAt: { $gte: ISODate("2024-01-01T00:00:00Z"), $lt: ISODate("2024-02-01T00:00:00Z") }
})`],
    ['Documents created after a time (by _id)', `// an ObjectId starts with its creation time: shell ObjectId("…").getTimestamp()
db.getCollection("{{collection}}").find({
  $expr: { $gte: [{ $toDate: "$_id" }, ISODate("2024-01-01")] }
}).limit(20)`],
    ['_id → creation date column', `db.getCollection("{{collection}}").aggregate([
  { $project: { created: { $toDate: "$_id" } } },
  { $limit: 20 }
])`],
  ]],
  ['Aggregation', [
    ['$match → $group → $sort', `db.getCollection("{{collection}}").aggregate([
  { $match: { status: "done" } },
  { $group: { _id: "$customerId", orders: { $sum: 1 }, total: { $sum: "$amount" } } },
  { $sort: { total: -1 } },
  { $limit: 20 }
])`],
    ['Per day ($dateToString)', `db.getCollection("{{collection}}").aggregate([
  { $match: { createdAt: { $gte: ISODate("2024-01-01") } } },
  { $group: { _id: { $dateToString: { format: "%Y-%m-%d", date: "$createdAt" } }, n: { $sum: 1 } } },
  { $sort: { _id: 1 } }
])`],
    ['$unwind + $project', `db.getCollection("{{collection}}").aggregate([
  { $unwind: "$items" },
  { $project: { _id: 0, orderId: "$_id", sku: "$items.sku", qty: "$items.qty" } },
  { $limit: 100 }
])`],
    ['$lookup (join)', `db.getCollection("{{collection}}").aggregate([
  { $lookup: { from: "customers", localField: "customerId", foreignField: "_id", as: "customer" } },
  { $unwind: { path: "$customer", preserveNullAndEmptyArrays: true } },
  { $limit: 20 }
])`],
    ['$facet / $bucket / $count', `db.getCollection("{{collection}}").aggregate([
  { $facet: {
      total: [{ $count: "n" }],
      byAmount: [{ $bucket: { groupBy: "$amount", boundaries: [0, 100, 1000, 10000], default: "more" } }]
  } }
])`],
    ['Text search (needs a text index)', `db.getCollection("{{collection}}").find(
  { $text: { $search: "coffee shop" } },
  { score: { $meta: "textScore" } }
).sort({ score: { $meta: "textScore" } })`],
  ]],
  ['Indexes & explain', [
    ['List indexes', 'db.getCollection("{{collection}}").getIndexes()'],
    ['Explain a query', `// put the query in the editor and press Explain (Ctrl+Shift+E):
// IXSCAN = index used, COLLSCAN = full scan; compare docs examined vs returned
db.getCollection("{{collection}}").find({ status: "open" }).sort({ createdAt: -1 })`],
    ['Create an index — needs Allow writes', 'db.getCollection("{{collection}}").createIndex({ status: 1, createdAt: -1 }, { name: "status_createdAt" })'],
  ]],
  ['Gotchas', [
    ['Common mistakes', `// • Types matter: { _id: "65a…" } does not match an ObjectId — use ObjectId("65a…").
// • Numbers: 5 and "5" are different; NumberLong(5) equals 5 in queries.
// • Dates: compare with ISODate(…), not strings; stored times are UTC.
// • { tags: "x" } matches arrays containing "x"; use $elemMatch for several conditions on one element.
// • $regex without ^ cannot use an index well; case-insensitive regex never uses one efficiently.
// • countDocuments({}) scans; estimatedDocumentCount() is instant but approximate.
// • $sample, $lookup and big $group stages can be slow on prod — add $match first and a $limit.`],
  ]],
];

const HOW = [
  ['Read-only by default', 'Postgres sessions run with default_transaction_read_only=on; Mongo only allows find / aggregate / count / distinct / indexes. Tick “Allow writes” for changes — on a connection tagged prod you type its name to confirm, every time.'],
  ['Limits', 'Each run returns at most the row limit (default 500). For a single SELECT, “auto-limit” wraps it as SELECT * FROM (…) LIMIT n+1, so the database does less work. Statement timeout defaults to 30 s.'],
  ['Run part of the text', 'Select text in the editor to run only that. Several statements run in order; the last result set is shown.'],
  ['Placeholders', 'Write {{name}} or {{name:default}} — fields appear below the editor. Values are quoted for you (numbers bare, text in quotes, lists for IN (…)). Pick “raw” for table names. {{today}} and {{now}} are built in.'],
  ['Shortcuts', 'Ctrl+Enter run · Ctrl+Shift+E explain · Tab / Shift+Tab indent · Esc then Tab leaves the editor.'],
  ['Export', '“⬇ Export all…” runs the query again without the row limit (up to the export max) and streams a CSV / JSON / JSONL / SQL INSERT / Markdown file. Exports are always read-only.'],
  ['Privacy', 'Connection URIs and passwords stay on the server. The activity log gets the connection name, statement kind, table and row count — never the query text. Your query history is kept locally (data/devtools/db_history.json).'],
];

export function helpPanel(insert, kind = 'postgres') {
  const body = h('div', { class: 'stack dbc-help-body' });
  const render = (which) => {
    const sheet = which === 'mongo' ? MONGO : PG;
    const lang = which === 'mongo' ? 'mongo' : 'sql';
    if (which === 'how') {
      clear(body, h('dl', { class: 'dbc-how' }, HOW.map(([t, d]) => [h('dt', {}, t), h('dd', {}, d)])));
      return;
    }
    clear(body, sheet.map(([group, items]) => h('section', { class: 'dbc-help-group' },
      h('h4', {}, group),
      items.map(([title, code]) => h('button', { type: 'button', class: 'dbc-snippet', title: 'Insert into the editor',
        onclick: () => insert(code) },
      h('span', { class: 'dbc-snippet-t' }, title, /needs Allow writes/.test(title) ? h('span', { class: 'pill warn' }, 'writes') : null),
      h('pre', { class: 'dbc-snippet-code' }, highlight(code, lang)))))));
  };
  const tabs = segmented([{ value: 'postgres', label: 'PostgreSQL' }, { value: 'mongo', label: 'MongoDB' }, { value: 'how', label: 'How this console works' }],
    kind, render);
  render(kind);
  const el = h('div', { class: 'dbc-help card', role: 'region', 'aria-label': 'Help' },
    h('div', { class: 'row' }, h('strong', {}, '❓ Help'), tabs, h('span', { class: 'muted small' }, 'Click a snippet to insert it at the cursor.')), body);
  el.setKind = (k) => { tabs.value = k; render(k); };
  return el;
}
