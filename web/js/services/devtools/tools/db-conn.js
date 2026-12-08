// Connection form of the Database console (add / edit). The URI is sent to the server once and never comes back:
// the list shows masked targets only. Env-file connections store the file path + variable NAME.

import { post, put } from '../../../core/api.js';
import { browseFiles, segmented } from '../../../core/components.js';
import { clear, h, modal } from '../../../core/dom.js';
import { labelled, notice, show } from '../ui.js';

const PG_VARS = 'POSTGRES_*';
const B = '/api/devtools/db';

/** Field group for segmented controls (a <label> would forward clicks to their first button). */
const group = (label, el) => h('div', { class: 'dbc-field', role: 'group', 'aria-label': label }, h('span', {}, label), el);

/** Opens the form; resolves with the saved (masked) connection, or undefined. existing = masked connection to edit. */
export function connectionForm(existing = null) {
  return modal(existing ? `Edit connection — ${existing.name}` : 'New database connection', (close) => {
    const st = {
      kind: existing?.kind || 'postgres', env_tag: existing?.env_tag || '', source: existing?.source || 'uri',
      env_var: existing?.env_var || '',
    };
    const status = notice();
    const name = h('input', { type: 'text', value: existing?.name || '', placeholder: 'e.g. orders – staging', maxlength: 80, 'aria-label': 'Name' });
    const uri = h('input', { type: 'text', class: 'mono', autocomplete: 'off', spellcheck: false, 'aria-label': 'Connection URI',
      placeholder: existing?.source === 'uri' ? 'leave empty to keep the saved URI' : '' });
    const envFile = h('input', { type: 'text', class: 'mono', value: existing?.env_file || '', placeholder: '~/workspace/project/.env', 'aria-label': 'Env / credentials file' });
    const varSel = h('select', { 'aria-label': 'Variable' });
    const varInfo = h('div', { class: 'muted small' });
    const defaultDb = h('input', { type: 'text', value: existing?.default_db || '', placeholder: 'from the URI / variables', 'aria-label': 'Default database' });
    const notes = h('input', { type: 'text', value: existing?.notes || '', placeholder: 'optional', 'aria-label': 'Notes' });

    const uriPh = () => {
      uri.placeholder = existing?.source === 'uri' && existing?.kind === st.kind ? 'leave empty to keep the saved URI'
        : st.kind === 'postgres' ? 'postgresql://user:password@host:5432/dbname?sslmode=require' : 'mongodb+srv://user:password@cluster.example.net/dbname';
    };

    function fillVars(info) {
      const opts = [];
      if (st.kind === 'postgres') {
        opts.push(h('option', { value: PG_VARS, disabled: info && !info.postgres_vars_complete },
          `POSTGRES_* variables${info && !info.postgres_vars_complete ? ' (incomplete in this file)' : ''}`));
      }
      for (const v of info?.variables || []) {
        if (v.name.startsWith('POSTGRES_') && st.kind === 'postgres' && !/URL|URI|DSN/i.test(v.name)) continue;
        opts.push(h('option', { value: v.name }, `${v.name}${v.set ? '' : ' (empty)'}`));
      }
      if (st.env_var && !opts.some((o) => o.value === st.env_var)) opts.push(h('option', { value: st.env_var }, st.env_var));
      clear(varSel, opts.length ? opts : h('option', { value: '' }, 'no matching variables'));
      if (st.env_var) varSel.value = st.env_var;
      else if (st.kind === 'postgres' && info?.postgres_vars_complete) varSel.value = PG_VARS;
      else if (opts.length) varSel.value = opts.find((o) => !o.disabled)?.value || '';
      st.env_var = varSel.value;
      clear(varInfo, info ? `${info.variables.length} matching variable${info.variables.length === 1 ? '' : 's'} of ${info.total} — names only, values stay on the server.` : '');
    }
    varSel.addEventListener('change', () => { st.env_var = varSel.value; });

    async function loadVars() {
      if (!envFile.value.trim()) { show(status, 'warn', 'Pick the env / credentials file first.'); return; }
      try {
        const info = await post(`${B}/env-vars`, { path: envFile.value.trim() });
        envFile.value = info.path;
        show(status, '');
        fillVars(info);
      } catch (e) { show(status, 'err', e.message); }
    }

    const kindSeg = segmented([{ value: 'postgres', label: '🐘 PostgreSQL' }, { value: 'mongo', label: '🍃 MongoDB' }], st.kind,
      (v) => { st.kind = v; uriPh(); fillVars(null); if (envFile.value.trim()) loadVars(); });
    const envSeg = segmented([{ value: '', label: 'none' }, { value: 'local', label: 'local' }, { value: 'staging', label: 'staging' }, { value: 'prod', label: 'prod' }],
      st.env_tag, (v) => { st.env_tag = v; });
    const uriBox = h('div', { class: 'stack' }, labelled('Connection URI', uri),
      h('p', { class: 'muted small dbc-m0' }, 'Stored in data/devtools/db_connections.json (owner-only, git-ignored). It is never sent back to the browser.'));
    const envBox = h('div', { class: 'stack' },
      labelled('Env / credentials file', h('div', { class: 'row dt-nowrap' }, envFile,
        h('button', { type: 'button', class: 'btn', onclick: async () => {
          const p = await browseFiles(envFile.value.replace(/\/[^/]*$/, '') || '~/workspace', { mode: 'any' });
          if (p) { envFile.value = p; loadVars(); }
        } }, 'Pick file…'),
        h('button', { type: 'button', class: 'btn', onclick: loadVars }, 'Load variables'))),
      labelled('Variable with the connection', varSel), varInfo,
      h('p', { class: 'muted small dbc-m0' }, 'Reads .env lines (KEY=VALUE) and credential scripts (export KEY=VALUE); the file is never executed and is read again each time you connect.'));
    const sourceSeg = segmented([{ value: 'uri', label: 'URI' }, { value: 'env_file', label: 'From an env / credentials file' }], st.source,
      (v) => { st.source = v; uriBox.hidden = v !== 'uri'; envBox.hidden = v !== 'env_file'; });
    uriBox.hidden = st.source !== 'uri';
    envBox.hidden = st.source !== 'env_file';
    uriPh();
    fillVars(null);
    if (existing?.source === 'env_file' && existing.env_file) loadVars();

    async function save(test) {
      const body = { name: name.value.trim(), kind: st.kind, env_tag: st.env_tag, source: st.source, uri: uri.value.trim(),
        env_file: envFile.value.trim(), env_var: st.env_var, default_db: defaultDb.value.trim(), notes: notes.value.trim() };
      try {
        const saved = existing ? await put(`${B}/connections/${existing.id}`, body) : await post(`${B}/connections`, body);
        uri.value = '';
        if (!test) { close(saved); return; }
        existing = saved;
        show(status, '', 'Testing…');
        const r = await post(`${B}/connections/${saved.id}/test`);
        if (r.ok) show(status, 'ok', `✓ Connected · ${r.server_version || ''} · ${r.latency_ms} ms${r.database ? ` · db ${r.database}` : ''}`);
        else show(status, 'err', `✗ ${r.error}`);
      } catch (e) { show(status, 'err', e.message); }
    }

    return h('form', { class: 'stack dbc-form', onsubmit: (e) => { e.preventDefault(); save(false); } },
      group('Database', kindSeg),
      labelled('Name', name),
      group('Environment', envSeg),
      group('Connection details', sourceSeg),
      uriBox, envBox,
      h('div', { class: 'dt-pair' }, labelled('Default database', defaultDb), labelled('Notes', notes)),
      status,
      h('div', { class: 'row end' },
        h('button', { type: 'button', class: 'btn', onclick: () => close(existing && existing.id ? existing : undefined) }, existing ? 'Close' : 'Cancel'),
        h('button', { type: 'button', class: 'btn', onclick: () => save(true) }, 'Save & test'),
        h('button', { type: 'submit', class: 'btn primary' }, 'Save')));
  });
}
