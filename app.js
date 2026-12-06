'use strict';
/* Sarawak Renewable Energy Dashboard (MapLibre GL JS + pre-built vector tiles)
   Data flow:   web_data/tiles/**  -> map layers (sites, spider lines)         [streamed, only what is on screen]
                web_data/sites.bin -> typed arrays for KPIs, filters, charts    [one ~13 MB binary, 350k rows]
                web_data/summary.json -> column layout + data-quality notes
   Built by tools/build_data.py - see README.md. */
(() => {
  // ---------- config ----------
  const DATA = './web_data/';
  const SAR_BOUNDS = [[109.4, 0.75], [115.9, 5.25]];
  const RES = [
    { key: 'hydro', label: 'Hydro', code: 'HYD', color: '#2f8fe8', cf: 0.45 },
    { key: 'biomass', label: 'Biomass', code: 'BIO', color: '#4caf50', cf: 0.70 },
    { key: 'solar', label: 'Solar', code: 'SOL', color: '#f0a030', cf: 0.17 },
  ];
  const KIND = {
    grid: { label: 'to power grid', color: '#7aa2ff', dash: null, fkey: 'dg' },
    comm: { label: 'to community', color: '#4de8d0', dash: [2, 2], fkey: 'dc' },
  };
  const ESRI = 'https://server.arcgisonline.com/ArcGIS/rest/services/';
  const TILE = '/MapServer/tile/{z}/{y}/{x}';
  const BASE = {
    dark: ['Esri Dark Gray', ESRI + 'Canvas/World_Dark_Gray_Base' + TILE, 16, ESRI + 'Canvas/World_Dark_Gray_Reference' + TILE],
    light: ['Esri Light Gray', ESRI + 'Canvas/World_Light_Gray_Base' + TILE, 16, ESRI + 'Canvas/World_Light_Gray_Reference' + TILE],
    topo: ['Esri Topographic', ESRI + 'World_Topo_Map' + TILE, 19],
    imagery: ['Esri Satellite', ESRI + 'World_Imagery' + TILE, 18, ESRI + 'Reference/World_Boundaries_and_Places' + TILE],
    none: ['No basemap (offline)', null, 0],
  };
  const CLASSES = ['< 100 kW', '0.1–1 MW', '1–10 MW', '10–100 MW', '> 100 MW'];
  const BANDS = ['0–2 km', '2–5 km', '5–10 km', '10–20 km', '> 20 km', 'no data'];

  // ---------- helpers ----------
  const $ = (id) => document.getElementById(id);
  // absolute URL for vector-tile templates (the web worker needs it); keep the literal {z}/{x}/{y} placeholders
  const PAGE_DIR = new URL('./', location.href).href;
  const abs = (p) => PAGE_DIR + p.replace(/^\.\//, '');
  // build timestamp from summary.json is appended to tile URLs so a rebuilt dataset never shows stale cached tiles
  const tileUrl = (name) => abs(`${DATA}tiles/${name}/{z}/{x}/{y}.pbf`) + (S.sum ? `?v=${encodeURIComponent(S.sum.generated)}` : '');
  const nf = (v, d = 1) => (Number.isFinite(v) ? v.toLocaleString('en-US', { maximumFractionDigits: d }) : '–');
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
  const setStatus = (m, err) => { const s = $('status'); s.textContent = m; s.className = 'status' + (err ? ' error' : ''); };
  function fmtPower(kw) {
    if (!Number.isFinite(kw)) return '–';
    const a = Math.abs(kw);
    if (a >= 1e6) return nf(kw / 1e6, a >= 1e7 ? 1 : 2) + ' GW';
    if (a >= 1e3) return nf(kw / 1e3, a >= 1e5 ? 0 : 1) + ' MW';
    return nf(kw, a >= 100 ? 0 : 1) + ' kW';
  }
  const fmtEnergy = (gwh) => (gwh >= 1000 ? nf(gwh / 1000, 1) + ' TWh/yr' : nf(gwh, gwh >= 100 ? 0 : 1) + ' GWh/yr');
  const km = (v) => (Number.isFinite(v) ? nf(v, 2) + ' km' : '–');

  const S = {
    sum: null, T: null, sel: null, popup: null, view: false, sorted: {},
    on: { hydro: true, biomass: true, solar: true },
    spider: {},
    f: { cap: 0, dg: Infinity, dc: Infinity, dr: Infinity },
    cf: { hydro: 0.45, biomass: 0.70, solar: 0.17 },
    stats: null,
  };
  const siteId = (i) => `SAR-${RES[S.T.res[i]].code}-${String(S.T.num[i]).padStart(4, '0')}`;

  // ---------- map ----------
  const map = new maplibregl.Map({
    container: 'map',
    bounds: SAR_BOUNDS,
    fitBoundsOptions: { padding: 20 },
    renderWorldCopies: false,
    fadeDuration: 0,
    attributionControl: { compact: true },
    style: { version: 8, sources: {}, layers: [{ id: 'bg', type: 'background', paint: { 'background-color': '#0b1d18' } }] },
  });
  map.addControl(new maplibregl.NavigationControl({ showCompass: false }), 'top-right');
  map.addControl(new maplibregl.FullscreenControl(), 'top-right');
  map.addControl(new maplibregl.ScaleControl(), 'bottom-right');
  const mapReady = new Promise((res) => map.on('load', res));

  let baseWarned = false;
  function setBase(k) {
    ['baselabels', 'base'].forEach((id) => { if (map.getLayer(id)) map.removeLayer(id); if (map.getSource(id)) map.removeSource(id); });
    const [, tiles, maxzoom, labels] = BASE[k];
    if (!tiles) return;
    const first = map.getStyle().layers.find((l) => !['bg', 'base', 'baselabels'].includes(l.id));
    map.addSource('base', { type: 'raster', tiles: [tiles], tileSize: 256, maxzoom, attribution: 'Tiles © Esri' });
    map.addLayer({ id: 'base', type: 'raster', source: 'base' }, first && first.id);
    if (labels) {
      map.addSource('baselabels', { type: 'raster', tiles: [labels], tileSize: 256, maxzoom: 13 });
      map.addLayer({ id: 'baselabels', type: 'raster', source: 'baselabels' });
    }
  }

  const vis = (on) => (on ? 'visible' : 'none');
  const capR = (lo, hi, k) => ['+', lo, ['*', k, ['sqrt', ['/', ['coalesce', ['get', 'c'], 0], 1000]]]];
  function addData() {
    // spider lines (underneath the sites)
    RES.forEach((r) => Object.keys(KIND).forEach((k) => {
      const id = `spider_${r.key}_${k}`;
      map.addSource(id, { type: 'vector', tiles: [tileUrl(id)], minzoom: 7, maxzoom: 12 });
      const paint = {
        'line-color': KIND[k].color,
        'line-opacity': ['interpolate', ['linear'], ['zoom'], 7, 0.55, 12, 0.85],
        'line-width': ['interpolate', ['linear'], ['zoom'], 7, 0.6, 12, 1.6],
      };
      if (KIND[k].dash) paint['line-dasharray'] = KIND[k].dash;
      map.addLayer({ id: `l-${id}`, type: 'line', source: id, 'source-layer': 'ln', minzoom: 7, layout: { visibility: 'none', 'line-cap': 'round' }, paint });
    }));
    // site patches: polygons + (for tiny/zoomed-out sites) points, from one vector source per resource
    // Sarawak study-area boundary (OSM relation): soft halo + crisp light outline + faint inner tint, below the site points
    map.addSource('boundary', { type: 'geojson', data: abs(DATA + 'sarawak_boundary.geojson') + (S.sum ? `?v=${encodeURIComponent(S.sum.generated)}` : '') });
    map.addLayer({ id: 'boundary-tint', type: 'fill', source: 'boundary', paint: { 'fill-color': '#ffffff', 'fill-opacity': 0.04 } });
    map.addLayer({ id: 'boundary-halo', type: 'line', source: 'boundary', layout: { 'line-join': 'round' }, paint: { 'line-color': '#ffe27a', 'line-opacity': 0.28, 'line-width': ['interpolate', ['linear'], ['zoom'], 5, 7, 10, 14], 'line-blur': 4 } });
    map.addLayer({ id: 'boundary-line', type: 'line', source: 'boundary', layout: { 'line-join': 'round' }, paint: { 'line-color': '#ffe27a', 'line-width': ['interpolate', ['linear'], ['zoom'], 5, 1.8, 10, 3.2] } });
    // POINTS ONLY: one marker per site from the point tiles (polygon tiles are kept on disk but not drawn)
    RES.forEach((r) => map.addSource(`sites_${r.key}`, { type: 'vector', tiles: [tileUrl('points_' + r.key)], minzoom: 5, maxzoom: 12 }));
    [RES[2], RES[1], RES[0]].forEach((r) => {   // draw order: solar at the bottom, hydro on top
      map.addLayer({
        id: `s-${r.key}-pt`, type: 'circle', source: `sites_${r.key}`, 'source-layer': 'pt', layout: { visibility: vis(S.on[r.key]) },
        paint: {
          'circle-color': r.color,
          'circle-opacity': 0.8,
          'circle-stroke-color': '#ffffff',
          'circle-stroke-width': ['interpolate', ['linear'], ['zoom'], 8, 0, 11, 0.8],
          'circle-radius': ['interpolate', ['linear'], ['zoom'], 5, ['min', 8, capR(1.3, 0, 0.2)], 12, ['min', 14, capR(2.6, 0, 0.55)]],
        },
      });
    });
    // selected-site highlight: its own spider lines (from the same tiles) + a ring
    RES.forEach((r) => Object.keys(KIND).forEach((k) => map.addLayer({
      id: `hl-${r.key}-${k}`, type: 'line', source: `spider_${r.key}_${k}`, 'source-layer': 'ln',
      layout: { visibility: 'none', 'line-cap': 'round' }, filter: ['==', ['id'], -1],
      paint: { 'line-color': KIND[k].color, 'line-width': 3.4, 'line-opacity': 1 },
    })));
    map.addSource('sel', { type: 'geojson', data: { type: 'FeatureCollection', features: [] } });
    map.addLayer({ id: 'sel-glow', type: 'circle', source: 'sel', paint: { 'circle-radius': 20, 'circle-color': '#ffffff', 'circle-opacity': 0.18 } });
    map.addLayer({ id: 'sel-ring', type: 'circle', source: 'sel', paint: { 'circle-radius': 11, 'circle-color': 'rgba(0,0,0,0)', 'circle-stroke-color': '#ffffff', 'circle-stroke-width': 2.5 } });
  }

  // ---------- filters (map side: expressions on tile properties; table side: typed-array loop) ----------
  function siteFilterExpr() {
    const f = S.f, w = ['all'];
    if (f.cap > 0) w.push(['>=', ['coalesce', ['get', 'c'], 0], f.cap]);
    if (Number.isFinite(f.dg)) w.push(['<=', ['coalesce', ['get', 'g'], 1e9], f.dg]);
    if (Number.isFinite(f.dc)) w.push(['<=', ['coalesce', ['get', 'm'], 1e9], f.dc]);
    if (Number.isFinite(f.dr)) w.push(['<=', ['coalesce', ['get', 'r'], 1e9], f.dr]);
    return w.length > 1 ? w : null;
  }
  function lineFilterExpr(kind) {
    const f = S.f, w = ['all'];
    if (f.cap > 0) w.push(['>=', ['coalesce', ['get', 'c'], 0], f.cap]);
    const lim = f[KIND[kind].fkey];
    if (Number.isFinite(lim)) w.push(['<=', ['coalesce', ['get', 'k'], 0], lim]);
    return w.length > 1 ? w : null;
  }
  function applyMapFilters() {
    const e = siteFilterExpr();
    RES.forEach((r) => map.getLayer(`s-${r.key}-pt`) && map.setFilter(`s-${r.key}-pt`, e));
    RES.forEach((r) => Object.keys(KIND).forEach((k) => map.getLayer(`l-spider_${r.key}_${k}`) && map.setFilter(`l-spider_${r.key}_${k}`, lineFilterExpr(k))));
  }

  // ---------- layer panel ----------
  function buildLayerUI() {
    const box = $('layers');
    const group = (title) => box.insertAdjacentHTML('beforeend', `<div class="grp">${title}</div>`);
    const row = (mark, name, key, checked, onchange) => {
      const el = document.createElement('label');
      el.className = 'row';
      el.innerHTML = `${mark}<span class="nm">${name}</span><em id="b-${key}"></em><input class="sw" type="checkbox" aria-label="${esc(name)}" ${checked ? 'checked' : ''}>`;
      el.querySelector('input').addEventListener('change', (e) => onchange(e.target.checked));
      box.appendChild(el);
    };
    group('Renewable sites');
    RES.forEach((r) => row(`<span class="dot" style="--c:${r.color}"></span>`, `${r.label} sites`, r.key, true, (on) => {
      S.on[r.key] = on;
      map.setLayoutProperty(`s-${r.key}-pt`, 'visibility', vis(on));
      refresh();
    }));
    Object.keys(KIND).forEach((k) => {
      group(`Spider lines ${KIND[k].label}`);
      RES.forEach((r) => {
        const id = `spider_${r.key}_${k}`;
        row(`<span class="ln ${KIND[k].dash ? 'd' : ''}" style="--c:${KIND[k].color}"></span>`, `${r.label} ${KIND[k].label}`, id, false, (on) => {
          S.spider[id] = on;
          map.setLayoutProperty(`l-${id}`, 'visibility', vis(on));
          updateHint();
        });
      });
    });
    $('basemap').innerHTML = Object.entries(BASE).map(([k, v]) => `<option value="${k}">${v[0]}</option>`).join('');
    $('basemap').addEventListener('change', (e) => { setBase(e.target.value); if (map.getLayer('baselabels')) map.moveLayer('baselabels'); });
    $('legend').innerHTML = '<b>Legend</b>' +
      RES.map((r) => `<div><span class="dot" style="--c:${r.color}"></span>${r.label} site</div>`).join('') +
      '<div><span class="ln" style="--c:#ffe27a;border-top-width:4px"></span>Sarawak study area</div>' +
      Object.keys(KIND).map((k) => `<div><span class="ln ${KIND[k].dash ? 'd' : ''}" style="--c:${KIND[k].color}"></span>Spider line ${KIND[k].label}</div>`).join('') +
      '<div class="sc">Point size = kW:<span style="width:8px;height:8px"></span>small<span style="width:18px;height:18px"></span>large</div>' +
      '<div class="sc">Zoomed out, each map tile draws its largest sites; KPIs and charts always use every site.</div>';
  }
  function updateHint() {
    const any = Object.values(S.spider).some(Boolean), z = map.getZoom();
    $('zoomhint').textContent = any && z < 7
      ? `Spider lines appear from zoom 7 (now ${z.toFixed(1)}). Zoom in to see them.`
      : 'Layers stream as map tiles, so switching them on or off is instant. Spider lines appear from zoom 7.';
  }

  // ---------- site table (typed arrays) ----------
  async function loadSummary() {
    const sr = await fetch(DATA + 'summary.json', { cache: 'no-cache' });
    if (!sr.ok) throw new Error(`summary.json: HTTP ${sr.status}`);
    S.sum = await sr.json();
    renderNotes();
  }
  async function loadTable() {
    const br = await fetch(`${DATA}sites.bin?v=${encodeURIComponent(S.sum.generated)}`);
    if (!br.ok) throw new Error(`sites.bin: HTTP ${br.status}`);
    const buf = await br.arrayBuffer();
    const col = {};
    S.sum.layout.forEach((c) => {
      const Ctor = c.dtype.includes('u1') ? Uint8Array : c.dtype.includes('u4') ? Uint32Array : Float32Array;
      col[c.name] = new Ctor(buf, c.offset, c.length);
    });
    S.T = { n: S.sum.n_sites, num: col.num, cap: col.cap_kw, area: col.area_ha, dg: col.dg, dc: col.dc, dr: col.dr, lon: col.lon, lat: col.lat, res: col.res };
    RES.forEach((r) => { const el = $('b-' + r.key); if (el) el.textContent = nf(S.sum.res[r.key].n, 0); });
    $('loading').classList.add('hide');
  }

  function compute() {
    const T = S.T;
    if (!T) return null;
    const f = S.f, on = RES.map((r) => S.on[r.key]);
    let w = -Infinity, e = Infinity, s = -Infinity, n = Infinity;
    if (S.view) { const b = map.getBounds(); w = b.getWest(); e = b.getEast(); s = b.getSouth(); n = b.getNorth(); }
    const A = RES.map(() => ({ n: 0, kw: 0, max: 0, sg: 0, ng: 0, sc: 0, nc: 0, sr: 0, nr: 0, near: 0, cls: [0, 0, 0, 0, 0], band: [0, 0, 0, 0, 0, 0] }));
    const top = [];
    const { cap, dg, dc, dr, lon, lat, res } = T;
    const fdg = f.dg !== Infinity, fdc = f.dc !== Infinity, fdr = f.dr !== Infinity;
    for (let i = 0; i < T.n; i++) {
      const r = res[i];
      if (!on[r]) continue;
      const c = cap[i];
      if (c < f.cap) continue;
      const g = dg[i], m = dc[i], d = dr[i];
      if (fdg && !(g <= f.dg)) continue;
      if (fdc && !(m <= f.dc)) continue;
      if (fdr && !(d <= f.dr)) continue;
      if (S.view) { const x = lon[i], y = lat[i]; if (x < w || x > e || y < s || y > n) continue; }
      const a = A[r];
      a.n++; a.kw += c; if (c > a.max) a.max = c;
      if (g === g) { a.sg += g; a.ng++; if (g <= 5) a.near++; a.band[g < 2 ? 0 : g < 5 ? 1 : g < 10 ? 2 : g < 20 ? 3 : 4] += c; } else a.band[5] += c;
      if (m === m) { a.sc += m; a.nc++; }
      if (d === d) { a.sr += d; a.nr++; }
      a.cls[c < 100 ? 0 : c < 1000 ? 1 : c < 10000 ? 2 : c < 100000 ? 3 : 4]++;
      if (top.length < 10 || c > cap[top[9]]) {
        let k = top.length;
        while (k > 0 && cap[top[k - 1]] < c) k--;
        top.splice(k, 0, i);
        if (top.length > 10) top.pop();
      }
    }
    return { A, top };
  }

  // ---------- KPIs, table, top list ----------
  const gwh = (kw, k) => (kw * S.cf[k] * 8760) / 1e6;
  function renderKpis(st) {
    if (!st) { $('kpis').innerHTML = '<div class="kpi"><b>Loading site table…</b><strong>–</strong></div>'; return; }
    const { A } = st;
    const n = A.reduce((x, a) => x + a.n, 0), kw = A.reduce((x, a) => x + a.kw, 0);
    const e = A.reduce((x, a, i) => x + gwh(a.kw, RES[i].key), 0);
    const sg = A.reduce((x, a) => x + a.sg, 0), ng = A.reduce((x, a) => x + a.ng, 0), near = A.reduce((x, a) => x + a.near, 0);
    const chips = RES.map((r, i) => `<i style="--c:${r.color}" title="${r.label}">${nf(A[i].n, 0)}</i>`).join('');
    $('kpis').innerHTML =
      `<div class="kpi"><b>Sites</b><strong>${nf(n, 0)}</strong><div class="chips">${chips}</div></div>` +
      `<div class="kpi"><b>Potential capacity</b><strong>${fmtPower(kw)}</strong><small>${nf(kw, 0)} kW</small></div>` +
      `<div class="kpi"><b>Indicative energy</b><strong>${n ? fmtEnergy(e) : '–'}</strong><small>at assumed capacity factors</small></div>` +
      `<div class="kpi"><b>Average site size</b><strong>${n ? fmtPower(kw / n) : '–'}</strong><small>median site is far smaller</small></div>` +
      `<div class="kpi"><b>Avg. distance to grid</b><strong>${ng ? nf(sg / ng, 1) + ' km' : '–'}</strong><small>straight line</small></div>` +
      `<div class="kpi"><b>Within 5 km of grid</b><strong>${ng ? nf((100 * near) / ng, 0) + '%' : '–'}</strong><small>of sites with a grid distance</small></div>`;
  }
  function renderCompare(st) {
    const head = '<tr><th>Type</th><th>Sites</th><th>Total</th><th>Avg</th><th>Largest</th><th title="average km to power grid">Grid</th><th title="average km to community">Comm</th><th title="average km to road">Road</th></tr>';
    if (!st) { $('cmp').innerHTML = head; return; }
    const avg = (s, c) => (c ? nf(s / c, 1) : '–');
    const rows = RES.map((r, i) => {
      const a = st.A[i];
      if (!S.on[r.key]) return `<tr style="--c:${r.color};opacity:.45"><td>${r.label}</td><td colspan="7">layer off</td></tr>`;
      return `<tr style="--c:${r.color}"><td>${r.label}</td><td>${nf(a.n, 0)}</td><td>${fmtPower(a.kw)}</td><td>${a.n ? fmtPower(a.kw / a.n) : '–'}</td><td>${a.n ? fmtPower(a.max) : '–'}</td><td>${avg(a.sg, a.ng)}</td><td>${avg(a.sc, a.nc)}</td><td>${a.nr ? avg(a.sr, a.nr) : 'n/a'}</td></tr>`;
    }).join('');
    $('cmp').innerHTML = head + rows;
  }
  function renderTop(st) {
    const el = $('top');
    if (!st || !st.top.length) { el.innerHTML = '<li class="empty">No sites match the current layers and filters.</li>'; return; }
    el.innerHTML = st.top.map((i) => {
      const r = RES[S.T.res[i]], g = S.T.dg[i];
      return `<li data-i="${i}"><span class="dot" style="--c:${r.color}"></span><span class="id">${siteId(i)}</span><span class="v">${fmtPower(S.T.cap[i])} · grid ${Number.isFinite(g) ? nf(g, 1) + ' km' : '–'}</span></li>`;
    }).join('');
  }

  // ---------- charts ----------
  const charts = {};
  function initCharts() {
    if (typeof Chart === 'undefined') { setStatus('Chart.js could not load (offline?). The map still works.', true); return; }
    Chart.defaults.animation = false;
    Chart.defaults.color = '#cfe6dc';
    Chart.defaults.borderColor = '#2a5f4f';
    Chart.defaults.font.family = 'Barlow, sans-serif';
    const base = { responsive: true, maintainAspectRatio: false };
    const typeColors = RES.map((r) => r.color);
    const labels = RES.map((r) => r.label);
    charts.cap = new Chart($('cCap'), {
      type: 'bar',
      data: { labels, datasets: [{ data: [0, 0, 0], backgroundColor: typeColors }] },
      options: {
        ...base, plugins: { legend: { display: false }, tooltip: { callbacks: { label: (c) => fmtPower(c.parsed.y) } } },
        scales: {
          y: {
            type: 'logarithmic', min: 0.01, title: { display: true, text: 'GW (log scale)' },
            ticks: { callback: (v) => ([0.01, 0.1, 1, 10, 100, 1000].includes(v) ? nf(v, 2) : '') },
          },
        },
      },
    });
    charts.dist = new Chart($('cDist'), {
      type: 'bar',
      data: { labels, datasets: [['Grid', KIND.grid.color], ['Community', KIND.comm.color], ['Road', '#e6d58a']].map(([l, c]) => ({ label: l, data: [null, null, null], backgroundColor: c })) },
      options: { ...base, plugins: { legend: { position: 'bottom' } }, scales: { y: { beginAtZero: true, title: { display: true, text: 'km' } } } },
    });
    const grouped = (id, cats, ytitle) => new Chart($(id), {
      type: 'bar',
      data: { labels: cats, datasets: RES.map((r) => ({ label: r.label, data: cats.map(() => 0), backgroundColor: r.color })) },
      options: { ...base, plugins: { legend: { position: 'bottom' }, tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${nf(c.parsed.y, 1)}%` } } }, scales: { y: { beginAtZero: true, title: { display: true, text: ytitle } } } },
    });
    charts.size = grouped('cSize', CLASSES, '% of sites');
    charts.band = grouped('cBand', BANDS, '% of capacity');
  }
  function updateCharts(st) {
    if (!charts.cap || !st) return;
    const A = st.A;
    charts.cap.data.datasets[0].data = A.map((a) => a.kw / 1e6);
    const d = (k, c) => A.map((a) => (a[c] ? a[k] / a[c] : null));
    charts.dist.data.datasets[0].data = d('sg', 'ng');
    charts.dist.data.datasets[1].data = d('sc', 'nc');
    charts.dist.data.datasets[2].data = d('sr', 'nr');
    A.forEach((a, i) => {
      charts.size.data.datasets[i].data = a.cls.map((v) => (a.n ? (100 * v) / a.n : 0));
      charts.band.data.datasets[i].data = a.band.map((v) => (a.kw ? (100 * v) / a.kw : 0));
    });
    Object.values(charts).forEach((c) => c.update('none'));
  }

  const refresh = debounce(() => {
    S.stats = compute();
    renderKpis(S.stats); renderCompare(S.stats); renderTop(S.stats); updateCharts(S.stats);
  }, 100);

  // ---------- site popup / selection ----------
  function sortedCaps(r) {
    if (!S.sorted[r]) {
      const { offset, n } = S.sum.res[RES[r].key];
      S.sorted[r] = S.T.cap.slice(offset, offset + n).sort();
    }
    return S.sorted[r];
  }
  function popupHtml(i) {
    const T = S.T, r = RES[T.res[i]], c = T.cap[i];
    const arr = sortedCaps(T.res[i]);
    let lo = 0, hi = arr.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (arr[mid] < c) lo = mid + 1; else hi = mid; }
    const pct = (100 * lo) / arr.length;
    const row = (a, b) => `<tr><td>${a}</td><td>${b}</td></tr>`;
    const noRoad = !S.sum.res[r.key].has_road;
    return `<div class="pop"><h3>${siteId(i)}</h3><div class="sub">${r.label} site (potential)</div>` +
      `<div class="big">${fmtPower(c)}</div><table>` +
      row('Capacity', `${nf(c, 0)} kW`) +
      row('Land area', `${nf(T.area[i], 2)} ha`) +
      row('To power grid', km(T.dg[i])) + row('To community', km(T.dc[i])) +
      row('To road', noRoad ? 'no road data for hydro' : km(T.dr[i])) +
      row('Size rank', c > 0 ? `bigger than ${nf(pct, pct > 99 ? 2 : 0)}% of ${r.label.toLowerCase()} sites` : '–') +
      row('Indicative energy', `${nf(gwh(c, r.key) * 1000, 0)} MWh/yr`) +
      row('Location', `${nf(T.lat[i], 4)}°N, ${nf(T.lon[i], 4)}°E`) +
      `</table><div class="note">Spider lines to the nearest grid / community are highlighted on the map (zoom ≥ 7).</div></div>`;
  }
  function setHighlight(i, at) {
    RES.forEach((r, ri) => Object.keys(KIND).forEach((k) => {
      const id = `hl-${r.key}-${k}`;
      const show = i !== null && S.T.res[i] === ri;
      map.setLayoutProperty(id, 'visibility', vis(show));
      map.setFilter(id, ['==', ['id'], show ? i : -1]);
    }));
    map.getSource('sel').setData({ type: 'FeatureCollection', features: i === null ? [] : [{ type: 'Feature', properties: {}, geometry: { type: 'Point', coordinates: at || [S.T.lon[i], S.T.lat[i]] } }] });
  }
  // `at` = where the user clicked (big, thin patches have a centroid far from the polygon); default is the patch centre
  function selectSite(i, fly, at) {
    if (!S.T || i === null || i === undefined || i < 0 || i >= S.T.n) return;
    S.sel = i;
    if (S.popup) { S.popup.off('close', S.popup._onClose); S.popup.remove(); }
    const T = S.T, pos = at || [T.lon[i], T.lat[i]];
    S.popup = new maplibregl.Popup({ maxWidth: '320px', offset: 14, focusAfterOpen: false }).setLngLat(pos).setHTML(popupHtml(i)).addTo(map);
    S.popup._onClose = () => { S.sel = null; setHighlight(null); };
    S.popup.on('close', S.popup._onClose);
    setHighlight(i, at);
    hoverPopup.remove();
    // keep the whole popup in view: pan down if it sits under the top toolbar
    setTimeout(() => {
      const el = S.popup && S.popup.getElement(), mr = $('map').getBoundingClientRect();
      if (el && !fly) { const r = el.getBoundingClientRect(); if (r.top < mr.top + 64) map.panBy([0, -(mr.top + 64 - r.top)], { duration: 200 }); }
    }, 60);
    if (fly) map.flyTo({ center: pos, zoom: Math.max(map.getZoom(), 10), essential: true });
  }
  function onMapClick(e) {
    const layers = [];
    RES.forEach((r) => { if (S.on[r.key]) layers.push(`s-${r.key}-pt`); });
    if (!layers.length) return;
    const best = pointAt(e.point, layers, 6);
    if (!best) return;
    if (!S.T) { setStatus('Site table is still loading – try again in a moment.', true); return; }
    selectSite(best.id, false, best.geometry.coordinates.slice(0, 2));
  }
  // nearest site marker within r px (ties: biggest capacity)
  function pointAt(p, layers, r) {
    const fs = map.queryRenderedFeatures([[p.x - r, p.y - r], [p.x + r, p.y + r]], { layers }).filter((f) => f.id !== undefined);
    let best = null, bd = Infinity;
    fs.forEach((f) => {
      const q = map.project(f.geometry.coordinates), d = (q.x - p.x) ** 2 + (q.y - p.y) ** 2;
      if (d < bd - 1 || (Math.abs(d - bd) <= 1 && best && S.T && S.T.cap[f.id] > S.T.cap[best.id])) { best = f; bd = d; }
    });
    return best;
  }
  const hoverPopup = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 10, maxWidth: '260px', focusAfterOpen: false, className: 'hover' });
  function onHover(e) {
    const layers = RES.filter((r) => S.on[r.key]).map((r) => `s-${r.key}-pt`);
    const f = layers.length && S.T ? pointAt(e.point, layers, 5) : null;
    map.getCanvas().style.cursor = f ? 'pointer' : '';
    if (!f) { hoverPopup.remove(); return; }
    const i = f.id, r = RES[S.T.res[i]];
    hoverPopup.setLngLat(f.geometry.coordinates.slice(0, 2)).setHTML(
      `<div class="pop"><h3>${siteId(i)}</h3><div class="sub">${r.label} · <b>${fmtPower(S.T.cap[i])}</b> (${nf(S.T.cap[i], 0)} kW)</div>` +
      `<div>${nf(S.T.area[i], 2)} ha · grid ${km(S.T.dg[i])} · community ${km(S.T.dc[i])}</div><div class="note">Click for full details</div></div>`).addTo(map);
  }

  function search(q) {
    q = q.trim();
    if (!q || !S.T) return;
    const m = /(\d+)\s*$/.exec(q), c = /(HYD|BIO|SOL)/i.exec(q);
    if (!m) { setStatus('Type a site ID such as SAR-SOL-1898 (or just 1898).', true); return; }
    const code = c ? c[1].toUpperCase() : null, num = parseInt(m[1], 10);
    const { num: nums, res } = S.T;
    for (let i = 0; i < S.T.n; i++) {
      if (nums[i] === num && (!code || RES[res[i]].code === code)) {
        setStatus(`Found ${siteId(i)}.`);
        if (!S.on[RES[res[i]].key]) setStatus(`Found ${siteId(i)}, but the ${RES[res[i]].label} layer is switched off.`);
        selectSite(i, true);
        return;
      }
    }
    setStatus(`No site "${q}" found (a few giant patches were removed as data errors).`, true);
  }

  // ---------- text panels ----------
  function renderAbout() {
    $('about').innerHTML =
      '<p>The three data streams play different roles:</p><ul>' +
      '<li><b>OpenStreetMap (OSM)</b> – infrastructure context. For every site the data holds the straight-line distance to the nearest <b>road</b>, <b>power-grid line</b> and <b>community</b>. The <i>spider lines</i> draw those links: <span style="color:#7aa2ff">blue = to grid</span>, <span style="color:#4de8d0">dashed teal = to community</span>.</li>' +
      '<li><b>Satellite / raster analysis</b> – the sites themselves. They are blocks of 30 m raster cells grouped into land patches (0.09 ha per cell), which is why a “site” can be a single cell or a 100,000 ha area.</li>' +
      '<li><b>Capacity</b> = patch area × a fixed density (solar 500 kW/ha, biomass 80 kW/ha, hydro 50 kW/ha). It is <b>technical potential</b>, not installed power. No solar-irradiance raster is in the project folder, so energy figures use the editable capacity factors below instead of measured sunshine.</li>' +
      '<li><b>Reading it together</b>: big capacity <i>and</i> short spider lines = easiest sites to connect. Use the distance filters to find them.</li></ul>';
  }
  function renderNotes() {
    const q = S.sum.quality, R = S.sum.res;
    const ex = Object.values(q).flatMap((x) => x.excluded || []);
    const fill = (k) => nf(q.hydro['dist_' + k + '_filled_from_spider'] || 0, 0);
    const tot = (r) => `${nf(q[r].cap_mw_exact_total / 1000, 1)} GW`;
    $('notes').innerHTML = '<ul>' +
      '<li><b>Wrong CRS label fixed.</b> All source files were labelled WGS84 but hold metres in UTM zone 49N (EPSG:32649). They were converted once while building the data, so the browser no longer reprojects 8 million points.</li>' +
      `<li><b>Data error removed.</b> ${ex.length ? ex.map(esc).join('; ') : 'none'} – a single polygon covering all of Sarawak (it would have multiplied biomass capacity ×33).</li>` +
      `<li><b>Hydro distances recovered.</b> The hydro file had no distance columns; ${fill('dg')} grid and ${fill('dc')} community distances were measured from its spider lines. Hydro has no road distance.</li>` +
      `<li><b>Capacity in kW.</b> Recomputed from exact patch area (the source rounded to 0.01 MW, which turned small hydro sites into 0). Totals: hydro ${tot('hydro')}, biomass ${tot('biomass')}, solar ${tot('solar')}.</li>` +
      '<li><b>Speed.</b> 268 MB of solar polygons became pre-built vector tiles; the map only loads what is on screen, and small sites turn into points when zoomed out.</li>' +
      `<li>Site table: ${nf(S.sum.n_sites, 0)} rows (${RES.map((r) => `${r.label} ${nf(R[r.key].n, 0)}`).join(', ')}). Built ${esc(S.sum.generated)}.</li></ul>`;
  }

  // ---------- init ----------
  function readFilters() {
    const v = (id) => { const x = $(id).value.trim(); const n = x === '' ? NaN : Number(x); return Number.isFinite(n) && n >= 0 ? n : null; };
    const c = v('fCap'), g = v('fGrid'), m = v('fComm'), r = v('fRoad');
    S.f = { cap: c === null ? 0 : c, dg: g === null ? Infinity : g, dc: m === null ? Infinity : m, dr: r === null ? Infinity : r };
    S.view = $('fView').checked;
    applyMapFilters();
    refresh();
  }
  function bindUI() {
    ['fCap', 'fGrid', 'fComm', 'fRoad'].forEach((id) => $(id).addEventListener('input', debounce(readFilters, 200)));
    $('fView').addEventListener('change', readFilters);
    $('fReset').addEventListener('click', () => { ['fCap', 'fGrid', 'fComm', 'fRoad'].forEach((id) => ($(id).value = '')); $('fView').checked = false; readFilters(); });
    [['cfHydro', 'hydro'], ['cfBiomass', 'biomass'], ['cfSolar', 'solar']].forEach(([id, k]) => $(id).addEventListener('input', () => {
      const v = Number($(id).value);
      if (v >= 1 && v <= 100) { S.cf[k] = v / 100; refresh(); }
    }));
    $('search').addEventListener('keydown', (e) => { if (e.key === 'Enter') search(e.target.value); });
    $('home').addEventListener('click', () => map.fitBounds(SAR_BOUNDS, { padding: 20 }));
    $('top').addEventListener('click', (e) => { const li = e.target.closest('li[data-i]'); if (li) selectSite(Number(li.dataset.i), true); });
    map.on('click', onMapClick);
    map.on('mousemove', debounce(onHover, 40));
    map.on('mouseout', () => hoverPopup.remove());
    map.on('moveend', () => { updateHint(); if (S.view) refresh(); });
    map.on('error', (e) => {
      const msg = (e && e.error && e.error.message) || 'map error';
      // a failed/aborted tile or basemap fetch is not fatal: MapLibre retries on the next move, so don't show a red banner
      if (/fetch|abort|network|load failed|tile/i.test(msg) || (e && ['base', 'baselabels'].includes(e.sourceId))) {
        console.warn('tile fetch issue (ignored):', msg);
        if (e && ['base', 'baselabels'].includes(e.sourceId) && !baseWarned) { baseWarned = true; setStatus('Some basemap tiles are slow or offline – data layers still work (see “No basemap”).'); }
        return;
      }
      console.error('map error:', msg);
      setStatus(`Map error: ${msg}`, true);
    });
    window.addEventListener('error', (e) => setStatus(`Script error: ${e.message}`, true));
    window.addEventListener('unhandledrejection', (e) => setStatus(`Error: ${(e.reason && e.reason.message) || e.reason}`, true));
  }

  async function init() {
    buildLayerUI();
    renderAbout();
    initCharts();
    renderKpis(null);
    renderCompare(null);
    bindUI();
    let summaryErr = null;
    try { await loadSummary(); } catch (err) { summaryErr = err; }
    await mapReady;
    setBase('dark');
    addData();
    map.moveLayer('baselabels');
    setStatus('Map ready – loading the site table…');
    try {
      if (summaryErr) throw summaryErr;
      await loadTable();
      refresh();
      setStatus(`Ready – ${nf(S.T.n, 0)} sites. Click a site for details; switch on spider lines and zoom in (≥ 7).`);
    } catch (err) {
      console.error(err);
      $('loading').textContent = 'Site table failed to load';
      setStatus(`Could not load site table: ${err.message}. Run tools/build_data.py first.`, true);
    }
  }
  window.__dash = { S, map, compute, fmtPower, search, selectSite };
  init();
})();
