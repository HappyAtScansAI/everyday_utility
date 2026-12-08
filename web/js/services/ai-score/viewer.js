// AI Damage Score Explainer — image gallery + annotated image viewer.
// Draws each downloaded image on a <canvas> with its car parts and EVERY detection (kept / suppressed / removed /
// upstream) on top. Images come from this app's own image endpoint (same origin: the canvas stays exportable); the
// AICDB token never reaches the browser. AICDB data is untrusted text: DOM text only via h(), canvas text via
// fillText (never parsed as HTML).

import { checkbox } from '../../core/components.js';
import { clear, h, modal, toast } from '../../core/dom.js';

const STATUSES = ['kept', 'suppressed', 'removed', 'upstream'];
const STATUS_PILL = { kept: 'ok', removed: 'err', suppressed: 'warn', upstream: '' };
const SEV_COLORS = { LOW: '#e6b800', MEDIUM: '#f08c00', HIGH: '#e03131', UNKNOWN: '#1c7ed6' };
const STYLE = {
  suppressed: { color: '#f59f00', dash: [7, 4], width: 2 },
  removed: { color: '#868e96', dash: [6, 4], width: 2 },
  upstream: { color: '#adb5bd', dash: [1.5, 3.5], width: 1.2 },
};
const NO_ANGLE = 'no angle — polygon fallback';

export function sevKey(sev) {
  const s = String(sev || '').toUpperCase();
  if (!s) return 'UNKNOWN';
  if (/HIGH|SEVERE|MAJOR/.test(s)) return 'HIGH';
  if (/MED|MODERATE/.test(s)) return 'MEDIUM';
  if (/LOW|MINOR|LIGHT/.test(s)) return 'LOW';
  return 'UNKNOWN';
}

function hue(text) {
  let x = 0;
  for (const c of String(text || '')) x = (x * 31 + c.charCodeAt(0)) >>> 0;
  return x % 360;
}

function trunc(s, n = 42) { s = String(s ?? ''); return s.length > n ? `${s.slice(0, n - 1)}…` : s; }

export function damageLabel(d) {
  const where = d.area ? `${d.area}|${d.sub_area ?? ''}` : '';
  return [d.damage_type || '?', d.severity ? String(d.severity).toUpperCase() : '', where].filter(Boolean).join(' · ');
}

function angleText(im) {
  return im.angle_label ? `${im.angle_label} (${im.angle_source || '?'})` : NO_ANGLE;
}

function angleBadge(im) {
  return im.angle_label
    ? h('span', { class: 'pill ais-angle', title: `car angle from ${im.angle_source}` }, `📐 ${im.angle_label}`)
    : h('span', { class: 'pill warn ais-angle', title: 'No car-angle label: the polygon-visibility rule applied' }, NO_ANGLE);
}

function countPills(c = {}) {
  return h('span', { class: 'ais-cpills' },
    h('span', { class: 'pill ok', title: 'kept' }, `${c.kept || 0} kept`),
    c.removed ? h('span', { class: 'pill err', title: 'removed' }, `${c.removed} removed`) : null,
    c.suppressed ? h('span', { class: 'pill warn', title: 'kept, not deducted' }, `${c.suppressed} supp.`) : null,
    c.upstream ? h('span', { class: 'pill', title: 'rejected upstream (AICDB)' }, `${c.upstream} upstr.`) : null);
}

function fileNote(im) {
  if (im.file) return '';
  if (im._fetch) return 'downloading this image now…';
  if (im._fetchError) return `download failed — ${im._fetchError}`;
  if (im.download === 'pending') return 'downloading…';
  if (im.download === 'disabled') return 'image download was off for this run';
  return im.download_error || 'not downloaded';
}

/* ------------------------------------------------------------------------------------------------------------ */
/* gallery                                                                                                        */
/* ------------------------------------------------------------------------------------------------------------ */
/**
 * imagesPanel(images, { urlFor(im, size), reload(), filters? }) -> element
 * filters: optional object kept by the caller so filter/sort choices survive an auto-refresh.
 * urlFor returns null when the image has no file.
 */
export function imagesPanel(images, ctx) {
  const f = Object.assign(ctx.filters || {}, { show: 'all', angle: '', type: '', sort: 'name', ...(ctx.filters || {}) });
  const grid = h('div', { class: 'ais-gallery', role: 'list' });
  const info = h('span', { class: 'small muted' });
  const angles = [...new Set(images.map((im) => im.angle_label || NO_ANGLE))].sort();
  const types = [...new Set(images.flatMap((im) => (im.damages || []).map((d) => d.damage_type)).filter(Boolean))].sort();
  const sel = (key, label, opts) => h('select', { 'aria-label': label, value: f[key], onchange: (e) => { f[key] = e.target.value; draw(); } },
    opts.map(([v, t]) => h('option', { value: v }, t)));
  const pending = images.some((im) => im.download === 'pending');
  const failed = images.filter((im) => !im.file && im.download === 'failed').length;

  function visible() {
    let xs = images.map((im, i) => ({ im, i }));
    if (f.show === 'removed') xs = xs.filter(({ im }) => im.counts?.removed);
    if (f.show === 'kept') xs = xs.filter(({ im }) => im.counts?.kept);
    if (f.angle) xs = xs.filter(({ im }) => (im.angle_label || NO_ANGLE) === f.angle);
    if (f.type) xs = xs.filter(({ im }) => (im.damages || []).some((d) => d.damage_type === f.type));
    const name = (x) => String(x.im.image_name || x.im.image_id || '');
    xs.sort(f.sort === 'removed' ? (a, b) => (b.im.counts?.removed || 0) - (a.im.counts?.removed || 0) || name(a).localeCompare(name(b))
      : (a, b) => name(a).localeCompare(name(b)));
    return xs;
  }

  function card({ im, i }, order) {
    const thumb = ctx.urlFor(im, 'thumb');
    const c = im.counts || {};
    return h('div', { role: 'listitem', class: 'ais-gcell' },
      h('button', { type: 'button', class: `ais-gcard ${c.removed ? 'has-removed' : ''}`,
        'aria-label': `Open ${im.image_name || im.image_id}: ${c.kept || 0} kept, ${c.removed || 0} removed, ${c.suppressed || 0} suppressed. Angle ${angleText(im)}`,
        onclick: () => openViewer(images, i, { ...ctx, order }) },
      h('span', { class: 'ais-gthumb' },
        thumb ? h('img', { src: thumb, alt: '', loading: 'lazy', decoding: 'async' })
          : h('span', { class: 'ais-gmissing small' }, fileNote(im)),
        c.removed ? h('span', { class: 'ais-gbadge', 'aria-hidden': 'true', title: `${c.removed} removed` }, `✕ ${c.removed}`) : null),
      h('span', { class: 'ais-gname small', title: im.image_name || '' }, im.image_name || String(im.image_id)),
      angleBadge(im),
      countPills(c)));
  }

  function draw() {
    const xs = visible();
    const order = xs.map((x) => x.i);
    info.textContent = `${xs.length} of ${images.length} image(s)`;
    clear(grid, xs.length ? xs.map((x) => card(x, order)) : h('p', { class: 'muted small' }, 'No images match.'));
  }
  draw();
  return h('div', { class: 'stack' },
    h('div', { class: 'row ais-filters' },
      sel('show', 'show', [['all', 'All images'], ['removed', 'With removed damages'], ['kept', 'With kept damages']]),
      sel('angle', 'car angle', [['', 'Angle: all'], ...angles.map((a) => [a, a])]),
      sel('type', 'damage type', [['', 'Damage type: all'], ...types.map((t) => [t, t])]),
      sel('sort', 'sort', [['name', 'Sort: name'], ['removed', 'Sort: most removed']]),
      info,
      pending && ctx.reload && h('button', { class: 'btn sm', type: 'button', onclick: ctx.reload, title: 'Images are still downloading' }, '↻ Reload images')),
    pending && h('div', { class: 'notice small' }, 'Images are still downloading in the background — they appear here as they arrive (refreshing every few seconds).'),
    failed > 0 && h('div', { class: 'notice warn small' }, `${failed} image(s) could not be downloaded — the overlays are drawn on a blank canvas.`),
    grid);
}

/* ------------------------------------------------------------------------------------------------------------ */
/* viewer                                                                                                         */
/* ------------------------------------------------------------------------------------------------------------ */
/**
 * openViewer(images, index, { urlFor, selectedKey, order, title })
 * order: the image indexes ←/→ walk through (the gallery's filtered order); default all.
 */
export function openViewer(images, index, ctx) {
  const order = ctx.order?.length ? ctx.order : images.map((_, i) => i);
  let pos = Math.max(0, order.indexOf(index));
  let selectedKey = ctx.selectedKey || null;
  let hoverKey = null;
  let zoom = 1;
  let pan = { x: 0, y: 0 };
  const layers = { parts: true, kept: true, suppressed: true, removed: true, upstream: true, labels: true };
  const imgCache = new Map();
  let onKey = null;

  const title = h('h3', { class: 'ais-vtitle' });
  const angleEl = h('div', { class: 'ais-vangle' });
  const canvas = h('canvas', { class: 'ais-canvas', role: 'img', tabindex: 0 });
  const tip = h('div', { class: 'ais-tip', hidden: true, role: 'tooltip' });
  const stage = h('div', { class: 'ais-stage' }, canvas, tip);
  const notice = h('div', { class: 'ais-vnotice small', hidden: true });
  const list = h('ul', { class: 'ais-dlist', 'aria-label': 'Damages on this image' });
  const detail = h('div', { class: 'ais-ddetail small', 'aria-live': 'polite' });
  const zoomInfo = h('span', { class: 'small muted ais-zoominfo' });
  const pos_ = h('span', { class: 'small muted' });
  const layerBoxes = h('div', { class: 'row ais-layers', role: 'group', 'aria-label': 'Layers' });

  const cur = () => images[order[pos]];

  function layerToggles() {
    const names = { parts: 'Parts (F)', kept: 'Kept', suppressed: 'Suppressed', removed: 'Removed', upstream: 'Upstream', labels: 'Labels' };
    clear(layerBoxes, Object.keys(names).map((k) => checkbox(names[k], layers[k], (v) => { layers[k] = v; draw(); })));
  }

  function legend() {
    const sw = (color, dash, text) => h('span', { class: 'ais-leg' },
      h('span', { class: `ais-sw ${dash || ''}`, style: { borderColor: color }, 'aria-hidden': 'true' }), text);
    return h('div', { class: 'row ais-legend small' },
      sw(SEV_COLORS.LOW, '', 'kept · LOW'), sw(SEV_COLORS.MEDIUM, '', 'kept · MEDIUM'), sw(SEV_COLORS.HIGH, '', 'kept · HIGH'),
      sw(SEV_COLORS.UNKNOWN, '', 'kept · unknown severity'), sw(STYLE.suppressed.color, 'dashed', 'suppressed'),
      sw(STYLE.removed.color, 'dashed', 'removed ✕'), sw(STYLE.upstream.color, 'dotted', 'upstream'),
      h('span', { class: 'ais-leg muted' }, h('span', { class: 'ais-sw part', 'aria-hidden': 'true' }), 'car part'));
  }

  function dims(im, img) {
    const W = Number(im.width) || img?.naturalWidth || 1000;
    const H = Number(im.height) || img?.naturalHeight || 750;
    return [W, H];
  }

  /** Not downloaded yet (queued, failed, cancelled)? Download it now — ahead of the background queue. */
  function ensure(im) {
    if (!im || im.file || im._fetch || im._fetchError || !ctx.fetchNow || im.download === 'disabled' || !im.file_key) return;
    im._fetch = ctx.fetchNow(im)
      .then((res) => { Object.assign(im, res || {}); if (!im.file) im._fetchError = im.download_error || 'not downloaded'; })
      .catch((e) => { im._fetchError = e?.message || String(e); })
      .finally(() => { im._fetch = null; if (cur() === im) draw(); });
    if (cur() === im) draw();
  }

  function getImg(im) {
    const url = ctx.urlFor(im, 'full');
    if (!url) return null;
    if (!imgCache.has(url)) {
      const img = new Image();
      const entry = { img, ok: false, failed: false };
      img.onload = () => { entry.ok = true; if (cur() === im) draw(); };
      img.onerror = () => { entry.failed = true; if (cur() === im) draw(); };
      img.src = url;
      imgCache.set(url, entry);
    }
    return imgCache.get(url);
  }

  function damageVisible(d) { return layers[d.status] !== false; }

  function styleOf(d) {
    if (d.status === 'kept') return { color: SEV_COLORS[sevKey(d.severity)], dash: [], width: 2.6 };
    return STYLE[d.status] || STYLE.upstream;
  }

  function view() {
    const im = cur();
    const entry = getImg(im);
    const [W, H] = dims(im, entry?.ok ? entry.img : null);
    const cw = stage.clientWidth || 800;
    const ch = stage.clientHeight || 560;
    const fit = Math.min(cw / W, ch / H);
    const s = fit * zoom;
    const ox = (cw - W * s) / 2 + pan.x;
    const oy = (ch - H * s) / 2 + pan.y;
    return { im, entry, W, H, cw, ch, s, ox, oy };
  }

  function tracePoly(ctx2, ring) {
    ctx2.beginPath();
    ring.forEach(([x, y], i) => (i ? ctx2.lineTo(x, y) : ctx2.moveTo(x, y)));
    ctx2.closePath();
  }

  function centroid(cp) {
    const ring = cp.polygon;
    if (ring?.length) {
      let x = 0, y = 0;
      for (const p of ring) { x += p[0]; y += p[1]; }
      return [x / ring.length, y / ring.length];
    }
    const b = cp.bounding_box;
    return b ? [(b[0] + b[2]) / 2, (b[1] + b[3]) / 2] : null;
  }

  /** Paints into ctx2 with image->screen scale s and offset (ox, oy); labels are drawn in screen space (crisp). */
  function paint(ctx2, v, { dpr = 1, exporting = false } = {}) {
    const { im, entry, W, H, s, ox, oy } = v;
    const toScreen = (x, y) => [ox + x * s, oy + y * s];
    ctx2.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx2.clearRect(0, 0, ctx2.canvas.width / dpr, ctx2.canvas.height / dpr);
    if (!exporting) { ctx2.fillStyle = getComputedStyle(stage).getPropertyValue('--surface-2').trim() || '#eee'; ctx2.fillRect(0, 0, v.cw, v.ch); }
    ctx2.setTransform(dpr * s, 0, 0, dpr * s, dpr * ox, dpr * oy);
    if (entry?.ok) ctx2.drawImage(entry.img, 0, 0, W, H);
    else {
      ctx2.fillStyle = '#d9dde3';
      ctx2.fillRect(0, 0, W, H);
      ctx2.strokeStyle = '#adb5bd';
      ctx2.lineWidth = 1 / s;
      ctx2.strokeRect(0, 0, W, H);
    }
    // car parts: translucent fill + outline, one hue per car_part
    if (layers.parts) {
      for (const cp of im.car_parts || []) {
        const hh = hue(cp.car_part);
        ctx2.fillStyle = `hsla(${hh}, 70%, 50%, 0.10)`;
        ctx2.strokeStyle = `hsla(${hh}, 70%, 42%, 0.65)`;
        ctx2.lineWidth = 1.2 / s;
        ctx2.setLineDash([]);
        const rings = cp.polygon_rings || (cp.polygon ? [cp.polygon] : null);
        if (rings) for (const r of rings) { tracePoly(ctx2, r); ctx2.fill(); ctx2.stroke(); }
        else if (cp.bounding_box) {
          const [x1, y1, x2, y2] = cp.bounding_box;
          ctx2.fillRect(x1, y1, x2 - x1, y2 - y1);
          ctx2.strokeRect(x1, y1, x2 - x1, y2 - y1);
        }
      }
    }
    // damages: upstream first, kept last (on top); the hovered / selected one again at the very end
    const ds = (im.damages || []).filter(damageVisible).filter((d) => d.bounding_box || d.polygon)
      .sort((a, b) => STATUSES.indexOf(b.status) - STATUSES.indexOf(a.status));
    const focus = ds.filter((d) => d.key === selectedKey || d.key === hoverKey);
    for (const d of [...ds, ...focus]) {
      const st = styleOf(d);
      const hot = d.key === selectedKey || d.key === hoverKey;
      ctx2.strokeStyle = st.color;
      ctx2.lineWidth = (hot ? st.width + 2 : st.width) / s;
      ctx2.setLineDash(st.dash.map((x) => x / s));
      ctx2.shadowColor = hot ? 'rgba(0,0,0,.55)' : 'transparent';
      ctx2.shadowBlur = hot ? 6 * dpr : 0;
      if (d.bounding_box) {
        const [x1, y1, x2, y2] = d.bounding_box;
        if (d.status === 'kept') { ctx2.fillStyle = `${st.color}22`; ctx2.fillRect(x1, y1, x2 - x1, y2 - y1); }
        ctx2.strokeRect(x1, y1, x2 - x1, y2 - y1);
      }
      if (d.polygon) { ctx2.globalAlpha = 0.75; tracePoly(ctx2, d.polygon); ctx2.stroke(); ctx2.globalAlpha = 1; }
      ctx2.shadowBlur = 0;
      if (d.status === 'removed' && d.bounding_box) {          // ✕ marker at the box's top-left corner
        const [x1, y1] = d.bounding_box;
        const m = 7 / s;
        ctx2.setLineDash([]);
        ctx2.lineWidth = 2 / s;
        ctx2.beginPath();
        ctx2.moveTo(x1 - m, y1 - m); ctx2.lineTo(x1 + m, y1 + m);
        ctx2.moveTo(x1 + m, y1 - m); ctx2.lineTo(x1 - m, y1 + m);
        ctx2.stroke();
      }
    }
    ctx2.setLineDash([]);
    // labels in screen space
    ctx2.setTransform(dpr, 0, 0, dpr, 0, 0);
    const vw = exporting ? W * s : v.cw;
    const vh = exporting ? H * s : v.ch;
    const fs = exporting ? Math.max(12, Math.round(W / 90)) : 11;
    if (layers.parts && layers.labels) {
      ctx2.font = `${fs}px system-ui, sans-serif`;
      ctx2.textAlign = 'center';
      ctx2.textBaseline = 'middle';
      for (const cp of im.car_parts || []) {
        const c = centroid(cp);
        if (!c) continue;
        const [sx, sy] = toScreen(...c);
        const text = trunc([cp.car_part, cp.sub_part].filter(Boolean).join(' / '), 34);
        ctx2.fillStyle = 'rgba(255,255,255,.7)';
        const w = ctx2.measureText(text).width;
        ctx2.fillRect(sx - w / 2 - 3, sy - fs / 2 - 2, w + 6, fs + 4);
        ctx2.fillStyle = `hsla(${hue(cp.car_part)}, 70%, 28%, 0.95)`;
        ctx2.fillText(text, sx, sy);
      }
    }
    if (layers.labels) {
      ctx2.font = `600 ${fs}px system-ui, sans-serif`;
      ctx2.textAlign = 'left';
      ctx2.textBaseline = 'top';
      const placed = [];
      for (const d of ds) {
        if (!d.bounding_box || (d.status === 'upstream' && d.key !== selectedKey && d.key !== hoverKey)) continue;
        const text = trunc(damageLabel(d), 44);
        const w = ctx2.measureText(text).width + 8;
        const th = fs + 6;
        const [bx, by] = toScreen(d.bounding_box[0], d.bounding_box[1]);
        const [, by2] = toScreen(d.bounding_box[2], d.bounding_box[3]);
        let x = Math.min(Math.max(0, bx), Math.max(0, vw - w));
        let y = by - th - 2 >= 0 ? by - th - 2 : Math.min(by2 + 2, vh - th);
        for (const p of placed) if (Math.abs(p[0] - x) < w && Math.abs(p[1] - y) < th) y = Math.min(y + th + 1, vh - th);
        placed.push([x, y]);
        const st = styleOf(d);
        ctx2.fillStyle = d.status === 'kept' ? st.color : 'rgba(40,44,52,.82)';
        ctx2.fillRect(x, y, w, th);
        ctx2.fillStyle = d.status === 'kept' && sevKey(d.severity) === 'LOW' ? '#222' : '#fff';
        ctx2.fillText(text, x + 4, y + 3);
      }
    }
  }

  function draw() {
    const v = view();
    const dpr = window.devicePixelRatio || 1;
    const cssW = v.cw, cssH = v.ch;
    if (canvas.width !== Math.round(cssW * dpr) || canvas.height !== Math.round(cssH * dpr)) {
      canvas.width = Math.round(cssW * dpr);
      canvas.height = Math.round(cssH * dpr);
      canvas.style.width = `${cssW}px`;
      canvas.style.height = `${cssH}px`;
    }
    paint(canvas.getContext('2d'), v, { dpr });
    zoomInfo.textContent = `${Math.round(zoom * 100)}%`;
    const im = v.im;
    if (!ctx.urlFor(im, 'full')) ensure(im);
    const missing = !ctx.urlFor(im, 'full') || v.entry?.failed;
    notice.hidden = !missing;
    notice.textContent = missing ? `Image not shown (${fileNote(im) || 'could not be loaded'}) — overlays drawn on a blank ${v.W}×${v.H} canvas.` : '';
    canvas.style.cursor = zoom > 1 ? 'grab' : hoverKey ? 'pointer' : 'default';
  }

  function hit(ev) {
    const v = view();
    const r = canvas.getBoundingClientRect();
    const x = (ev.clientX - r.left - v.ox) / v.s;
    const y = (ev.clientY - r.top - v.oy) / v.s;
    const pad = 3 / v.s;
    const cands = (v.im.damages || []).filter(damageVisible).filter((d) => {
      const b = d.bounding_box;
      return b && x >= b[0] - pad && x <= b[2] + pad && y >= b[1] - pad && y <= b[3] + pad;
    });
    cands.sort((a, b) => (a.bounding_box[2] - a.bounding_box[0]) * (a.bounding_box[3] - a.bounding_box[1])
      - (b.bounding_box[2] - b.bounding_box[0]) * (b.bounding_box[3] - b.bounding_box[1]));
    return cands[0] || null;
  }

  function showTip(d, ev) {
    if (!d) { tip.hidden = true; return; }
    const r = stage.getBoundingClientRect();
    clear(tip, h('b', {}, damageLabel(d)), h('div', {}, `${d.status}${d.removed_by ? ` · by ${d.removed_by}` : ''}`),
      d.rule && h('div', { class: 'muted' }, trunc(d.rule, 140)));
    tip.hidden = false;
    const x = Math.min(ev.clientX - r.left + 14, r.width - 260);
    const y = Math.min(ev.clientY - r.top + 14, r.height - 70);
    tip.style.left = `${Math.max(0, x)}px`;
    tip.style.top = `${Math.max(0, y)}px`;
  }

  let drag = null;
  canvas.addEventListener('mousedown', (ev) => {
    if (zoom > 1) { drag = { x: ev.clientX, y: ev.clientY, px: pan.x, py: pan.y, moved: false }; canvas.style.cursor = 'grabbing'; }
  });
  window.addEventListener('mouseup', function up() {
    if (!canvas.isConnected) { window.removeEventListener('mouseup', up); return; }
    if (drag) { setTimeout(() => { drag = null; }, 0); canvas.style.cursor = zoom > 1 ? 'grab' : 'default'; }
  });
  canvas.addEventListener('mousemove', (ev) => {
    if (drag && (ev.buttons & 1)) {
      pan = { x: drag.px + ev.clientX - drag.x, y: drag.py + ev.clientY - drag.y };
      if (Math.abs(ev.clientX - drag.x) + Math.abs(ev.clientY - drag.y) > 3) drag.moved = true;
      tip.hidden = true;
      draw();
      return;
    }
    const d = hit(ev);
    const k = d?.key || null;
    if (k !== hoverKey) { hoverKey = k; draw(); }
    showTip(d, ev);
  });
  canvas.addEventListener('mouseleave', () => { hoverKey = null; tip.hidden = true; draw(); });
  canvas.addEventListener('click', (ev) => {
    if (drag?.moved) return;
    const d = hit(ev);
    select(d ? d.key : null);
  });
  canvas.addEventListener('wheel', (ev) => {
    if (!ev.ctrlKey && !ev.metaKey) return;
    ev.preventDefault();
    setZoom(zoom * (ev.deltaY < 0 ? 1.2 : 1 / 1.2));
  }, { passive: false });

  function setZoom(z) {
    const nz = Math.min(12, Math.max(1, z));
    pan = nz === 1 ? { x: 0, y: 0 } : { x: pan.x * (nz / zoom), y: pan.y * (nz / zoom) };
    zoom = nz;
    draw();
  }

  function select(key) {
    selectedKey = key;
    renderSide();
    draw();
    list.querySelector('[aria-pressed="true"]')?.scrollIntoView({ block: 'nearest' });
  }

  function field(label, value) {
    if (value === null || value === undefined || value === '') return null;
    return [h('dt', {}, label), h('dd', {}, typeof value === 'object' ? JSON.stringify(value) : String(value))];
  }

  function renderSide() {
    const im = cur();
    const ds = im.damages || [];
    clear(list, ds.length ? ds.map((d) => h('li', {},
      h('button', { type: 'button', class: `ais-ditem ${d.status} ${d.key === selectedKey ? 'on' : ''}`, 'aria-pressed': String(d.key === selectedKey),
        onclick: () => select(d.key === selectedKey ? null : d.key), onmouseenter: () => { hoverKey = d.key; draw(); }, onmouseleave: () => { hoverKey = null; draw(); } },
      h('span', { class: `pill ${STATUS_PILL[d.status] || ''}` }, d.status),
      h('span', { class: 'ais-dtext' }, damageLabel(d)),
      d.bounding_box ? null : h('span', { class: 'muted small', title: 'no box: not drawn' }, '(no box)'))))
      : h('li', { class: 'muted small' }, 'No damage detected on this image.'));
    const d = ds.find((x) => x.key === selectedKey);
    if (!d) {
      clear(detail, h('p', { class: 'muted', style: { margin: 0 } }, 'Hover a damage for a quick look; click it (or pick it in the list) for every field.'));
      return;
    }
    clear(detail, h('dl', { class: 'ais-dl' },
      field('status', d.status), field('damage type', d.damage_type), field('subtype', d.damage_subtype),
      field('score', d.score), field('severity', d.severity ?? d.severity_note), field('part', d.car_part || d.part),
      field('sub part', d.sub_part), field('area', d.area), field('sub_area', d.sub_area), field('bbox (px)', d.bounding_box),
      field('coords', d.coords && d.coords !== 'xyxy' ? `${d.coords} (original ${JSON.stringify(d.bounding_box_raw)})` : null),
      field('removed by', d.removed_by), field('rule', d.rule), field('detail', d.detail), field('note', d.note),
      field('deduction', d.deduction), field('Broken-FP p', d.broken_fp_p), field('nested subpart', d.nested_subpart),
      field('prediction id', d.prediction_id), field('angle', angleText(im))));
  }

  function render() {
    const im = cur();
    title.textContent = im.image_name || String(im.image_id);
    clear(angleEl, h('b', {}, `📐 Angle: ${im.angle_label || NO_ANGLE}`),
      h('span', { class: 'muted small' }, ` (${im.angle_label ? im.angle_source : 'polygon visibility fallback'})`),
      im.angle_row && Object.keys(im.angle_row).length > 1
        ? h('span', { class: 'muted small' }, ` · ${Object.entries(im.angle_row).filter(([k]) => k !== 'label').map(([k, val]) => `${k} ${val}`).join(' · ')}`) : null);
    pos_.textContent = `${pos + 1} / ${order.length}`;
    const c = im.counts || {};
    canvas.setAttribute('aria-label', `${im.image_name || im.image_id}: ${(im.damages || []).length} detections — ${c.kept || 0} kept, `
      + `${c.removed || 0} removed, ${c.suppressed || 0} suppressed, ${c.upstream || 0} upstream; ${(im.car_parts || []).length} car parts; `
      + `angle ${angleText(im)}. The list of damages next to the image has the same information.`);
    if (selectedKey && !(im.damages || []).some((d) => d.key === selectedKey)) selectedKey = null;
    renderSide();
    draw();
    if (order.length > 1) ensure(images[order[(pos + 1) % order.length]]);   // the next one is ready when you get there
  }

  function go(delta) {
    if (order.length < 2) return;
    pos = (pos + delta + order.length) % order.length;
    delete cur()._fetchError;                         // coming back to a failed image retries it
    selectedKey = null; hoverKey = null; zoom = 1; pan = { x: 0, y: 0 };
    render();
  }

  function exportPng() {
    const v0 = view();
    if (v0.entry && !v0.entry.ok && !v0.entry.failed) return toast('The image is still loading', 'err');
    const W = v0.W, H = v0.H;
    const scale = Math.min(1, 4096 / Math.max(W, H));
    const off = document.createElement('canvas');
    off.width = Math.round(W * scale);
    off.height = Math.round(H * scale);
    paint(off.getContext('2d'), { ...v0, s: scale, ox: 0, oy: 0, cw: off.width, ch: off.height }, { exporting: true });
    off.toBlob((blob) => {
      if (!blob) return toast('Could not export the image', 'err');
      const url = URL.createObjectURL(blob);
      const name = String(v0.im.image_name || v0.im.image_id).replace(/\.[A-Za-z0-9]+$/, '').replace(/[^A-Za-z0-9_.-]+/g, '_');
      h('a', { href: url, download: `${name}-annotated.png` }).click();
      setTimeout(() => URL.revokeObjectURL(url), 2000);
    }, 'image/png');
  }

  const bar = h('div', { class: 'row ais-vbar' },
    h('button', { class: 'btn sm', type: 'button', onclick: () => go(-1), 'aria-label': 'Previous image (←)', title: 'Previous (←)' }, '←'),
    pos_,
    h('button', { class: 'btn sm', type: 'button', onclick: () => go(1), 'aria-label': 'Next image (→)', title: 'Next (→)' }, '→'),
    h('span', { class: 'ais-sep' }),
    h('button', { class: 'btn sm', type: 'button', onclick: () => setZoom(zoom / 1.25), 'aria-label': 'Zoom out (-)', title: 'Zoom out (-)' }, '−'),
    zoomInfo,
    h('button', { class: 'btn sm', type: 'button', onclick: () => setZoom(zoom * 1.25), 'aria-label': 'Zoom in (+)', title: 'Zoom in (+)' }, '+'),
    h('button', { class: 'btn sm', type: 'button', onclick: () => setZoom(1), title: 'Fit (0)' }, 'Fit'),
    h('span', { class: 'spacer' }),
    h('button', { class: 'btn sm', type: 'button', onclick: exportPng, title: 'The image with the overlays as drawn (current layers), at full resolution' }, '⬇ Download annotated PNG'));

  const ro = new ResizeObserver(() => { if (stage.isConnected) draw(); });

  modal(ctx.title || 'Image viewer', (close) => {
    layerToggles();
    const wrap = h('div', { class: 'ais-viewer' },
      h('div', { class: 'ais-vhead' }, title, angleEl),
      bar, layerBoxes,
      h('div', { class: 'ais-vbody' },
        h('div', { class: 'ais-vmain' }, stage, notice, legend()),
        h('aside', { class: 'ais-vside' }, h('h4', {}, 'Damages on this image'), list, h('h4', {}, 'Selected'), detail)),
      h('p', { class: 'muted small', style: { margin: 0 } }, 'Keys: ← / → image · + / − zoom · 0 fit · F parts · Esc close · drag to pan when zoomed · Ctrl+wheel zoom'));
    // modal() appends the overlay synchronously after build(): a microtask sees the stage laid out
    queueMicrotask(() => { ro.observe(stage); render(); canvas.focus(); });
    // capture phase on window: runs before the modal(s) underneath, so Esc closes only this viewer
    onKey = (e) => {
      if (!wrap.isConnected) return;
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(undefined); return; }
      const tag = (e.target?.tagName || '').toLowerCase();
      if (tag === 'input' || tag === 'select' || tag === 'textarea') return;
      if (e.key === 'ArrowLeft') { e.preventDefault(); go(-1); }
      else if (e.key === 'ArrowRight') { e.preventDefault(); go(1); }
      else if (e.key === '+' || e.key === '=') { e.preventDefault(); setZoom(zoom * 1.25); }
      else if (e.key === '-' || e.key === '_') { e.preventDefault(); setZoom(zoom / 1.25); }
      else if (e.key === '0') { e.preventDefault(); setZoom(1); }
      else if (e.key === 'f' || e.key === 'F') { e.preventDefault(); layers.parts = !layers.parts; layerToggles(); draw(); }
    };
    window.addEventListener('keydown', onKey, true);
    return wrap;
  }, { drawer: false }).then(() => {
    window.removeEventListener('keydown', onKey, true);
    ro.disconnect();
  });
}

