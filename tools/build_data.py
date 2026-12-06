#!/usr/bin/env python3
"""
Build web-optimised data for the Sarawak Renewable Energy dashboard.

    python tools/build_data.py hydro
    python tools/build_data.py biomass
    python tools/build_data.py solar
    python tools/build_data.py finalize

What it does (per resource)
  1. Streams the raw GeoJSON from ../data_raw_backup (never modified).  The files are LABELLED
     WGS84/CRS84 but the coordinates are really metres in WGS84 / UTM zone 49N (EPSG:32649),
     so everything is converted properly here, once, instead of in the browser.
  2. Matches every spider line to its site and derives the straight-line distance (needed because
     the hydro file has no distance columns at all).
  3. Drops the one state-wide artifact polygon in biomass, recomputes capacity in kW from exact area.
  4. Writes static Mapbox-Vector-Tile pyramids (z/x/y.pbf) for sites and spider lines, with
     per-zoom simplification, point replacement for tiny sites and a per-tile feature budget so the
     browser only ever loads a few hundred KB at a time.
  5. `finalize` merges the per-resource columns into web_data/sites.bin + web_data/summary.json.

Only numpy + shapely are needed (own UTM inverse + own MVT encoder).
"""
import array
import itertools
import json
import math
import re
import shutil
import struct
import sys
import time
from pathlib import Path

import numpy as np
import shapely

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / 'data_raw_backup'
OUT = ROOT / 'web_data'
CACHE = ROOT / 'tools' / '_cache'

RES_ORDER = ['hydro', 'biomass', 'solar']
CODE = {'hydro': 'HYD', 'biomass': 'BIO', 'solar': 'SOL'}
# Capacity in the source data is land area x a fixed density (verified below against the source columns).
DENSITY_KW_HA = {'hydro': 50.0, 'biomass': 80.0, 'solar': 500.0}
ARTIFACT_HA = 5_000_000          # one biomass polygon covers all of Sarawak (11.5 M ha) -> background mask, not a site
COUNTS = {'hydro': 4792, 'biomass': 21950, 'solar': 324392}   # after artifact removal; used to fix global row offsets
OFFSET = {'hydro': 0, 'biomass': COUNTS['hydro'], 'solar': COUNTS['hydro'] + COUNTS['biomass']}

EXTENT = 4096
R_EARTH = 6378137.0
TOP = math.pi * R_EARTH            # 20037508.34
WORLD = 2 * TOP
Z_SITES = (5, 12)
Z_LINES = (7, 12)
BUDGET_SITES = {5: 1200, 6: 1500, 7: 2000, 8: 2500, 9: 3500, 10: 5000, 11: 8000, 12: 0}
BUDGET_LINES = {7: 500, 8: 900, 9: 1800, 10: 3500, 11: 7000, 12: 16000}


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


# --------------------------------------------------------------------------- streaming GeoJSON
_FEAT = re.compile(r'\{\s*"type"\s*:\s*"Feature"')


def stream_features(path, chunk=1 << 23):
    """Yield GeoJSON features one by one without loading the whole file (works for 1-line and 1-feature-per-line files)."""
    dec = json.JSONDecoder()
    buf = ''
    with open(path, encoding='utf-8') as fh:
        while True:
            data = fh.read(chunk)
            eof = not data
            buf += data
            starts = [m.start() for m in _FEAT.finditer(buf)]
            n = len(starts) if eof else len(starts) - 1
            for k in range(max(n, 0)):
                obj, _ = dec.raw_decode(buf, starts[k])
                yield obj
            if eof:
                return
            if starts:
                buf = buf[starts[-1]:]


# --------------------------------------------------------------------------- projections
def utm_to_lonlat(x, y, lon0=111.0):
    """WGS84 UTM (north) inverse, Krueger series (sub-mm).  Zone 49 (central meridian 111E) - the zone the data uses."""
    a = 6378137.0
    f = 1 / 298.257223563
    k0 = 0.9996
    n = f / (2 - f)
    A = a / (1 + n) * (1 + n ** 2 / 4 + n ** 4 / 64)
    b = [n / 2 - 2 * n ** 2 / 3 + 37 * n ** 3 / 96 - n ** 4 / 360,
         n ** 2 / 48 + n ** 3 / 15 - 437 * n ** 4 / 1440,
         17 * n ** 3 / 480 - 37 * n ** 4 / 840,
         4397 * n ** 4 / 161280]
    d = [2 * n - 2 * n ** 2 / 3 - 2 * n ** 3 + 116 * n ** 4 / 45,
         7 * n ** 2 / 3 - 8 * n ** 3 / 5 - 227 * n ** 4 / 45,
         56 * n ** 3 / 15 - 136 * n ** 4 / 35,
         4279 * n ** 4 / 630]
    xi = y / (k0 * A)
    eta = (x - 500000.0) / (k0 * A)
    xi_p, eta_p = xi.copy(), eta.copy()
    for j in range(1, 5):
        xi_p -= b[j - 1] * np.sin(2 * j * xi) * np.cosh(2 * j * eta)
        eta_p -= b[j - 1] * np.cos(2 * j * xi) * np.sinh(2 * j * eta)
    chi = np.arcsin(np.sin(xi_p) / np.cosh(eta_p))
    lat = chi.copy()
    for j in range(1, 5):
        lat += d[j - 1] * np.sin(2 * j * chi)
    lon = np.radians(lon0) + np.arctan2(np.sinh(eta_p), np.cos(xi_p))
    return np.degrees(lon), np.degrees(lat)


def lonlat_to_merc(lon, lat):
    return np.radians(lon) * R_EARTH, np.arcsinh(np.tan(np.radians(lat))) * R_EARTH


def merc_to_lonlat(mx, my):
    return np.degrees(mx / R_EARTH), np.degrees(np.arctan(np.sinh(my / R_EARTH)))


def utm_xy_to_merc(xy):
    lon, lat = utm_to_lonlat(xy[:, 0], xy[:, 1])
    mx, my = lonlat_to_merc(lon, lat)
    return np.column_stack([mx, my]), lon, lat


# self-test: central meridian / equator point must land at 111E, 0N
_t = utm_to_lonlat(np.array([500000.0]), np.array([0.0]))
assert abs(_t[0][0] - 111.0) < 1e-9 and abs(_t[1][0]) < 1e-9


# --------------------------------------------------------------------------- loading
def _f(v):
    return float('nan') if v is None else float(v)


def load_sites(res):
    path = RAW / f'{res}_sites.geojson'
    xy = array.array('d')
    ring_len = array.array('i')
    feat_rings = array.array('i')
    cols = {k: array.array('d') for k in ('area', 'cap', 'dg', 'dc', 'dr')}
    nums = array.array('i')
    n = 0
    for f in stream_features(path):
        g = f['geometry']
        if g['type'] != 'Polygon':
            raise ValueError(f'{path.name}: expected Polygon, got {g["type"]}')
        rings = g['coordinates']
        feat_rings.append(len(rings))
        for r in rings:
            ring_len.append(len(r))
            xy.extend(itertools.chain.from_iterable(r))
        p = f['properties']
        cols['area'].append(_f(p.get('area_ha')))
        cols['cap'].append(_f(p.get('cap_mw')))
        cols['dg'].append(_f(p.get('dist_grid_km')))
        cols['dc'].append(_f(p.get('dist_community_km')))
        cols['dr'].append(_f(p.get('dist_road_km')))
        nums.append(int(str(p['site_id']).rsplit('-', 1)[1]))
        n += 1
        if n % 50000 == 0:
            log(f'  {res}: read {n:,} sites')
    D = {
        'xy': np.frombuffer(xy, np.float64).reshape(-1, 2),
        'ring_len': np.frombuffer(ring_len, np.int32).astype(np.int64),
        'feat_rings': np.frombuffer(feat_rings, np.int32).astype(np.int64),
        'num': np.frombuffer(nums, np.int32).astype(np.int64),
    }
    for k, v in cols.items():
        D['src_' + k] = np.frombuffer(v, np.float64).copy()
    return D


def load_spider(res, kind):
    a = array.array('d')
    for f in stream_features(RAW / f'spider_{res}_{kind}.geojson'):
        c = f['geometry']['coordinates']
        s, e = c[0][0], c[-1][-1]
        a.extend((s[0], s[1], e[0], e[1]))
    return np.frombuffer(a, np.float64).reshape(-1, 4).copy()


def geom_stats(D):
    """Exact planar area (m2), area-weighted centroid and bbox per feature, all vectorised."""
    xy, ring_len, feat_rings = D['xy'], D['ring_len'], D['feat_rings']
    N, R, V = len(feat_rings), len(ring_len), len(xy)
    ring_off = np.concatenate([[0], np.cumsum(ring_len)])
    fro = np.concatenate([[0], np.cumsum(feat_rings)])
    fv_off = ring_off[fro]
    vf = np.repeat(np.arange(N, dtype=np.int32), np.diff(fv_off))
    x, y = xy[:, 0], xy[:, 1]
    bminx = np.minimum.reduceat(x, fv_off[:-1])
    bminy = np.minimum.reduceat(y, fv_off[:-1])
    bmaxx = np.maximum.reduceat(x, fv_off[:-1])
    bmaxy = np.maximum.reduceat(y, fv_off[:-1])
    sx = x - bminx[vf]
    sy = y - bminy[vf]
    cross = np.zeros(V)
    cross[:-1] = sx[:-1] * sy[1:] - sx[1:] * sy[:-1]
    cross[ring_off[1:] - 1] = 0.0
    A2 = np.add.reduceat(cross, ring_off[:-1])                  # 2 x signed ring area
    is_ext = np.zeros(R, bool)
    is_ext[fro[:-1]] = True
    area = np.add.reduceat(np.where(is_ext, np.abs(A2), -np.abs(A2)) / 2.0, fro[:-1])
    tmp = np.zeros(V)
    tmp[:-1] = (sx[:-1] + sx[1:]) * cross[:-1]
    cxr = np.add.reduceat(tmp, ring_off[:-1])
    tmp[:-1] = (sy[:-1] + sy[1:]) * cross[:-1]
    cyr = np.add.reduceat(tmp, ring_off[:-1])
    del tmp, sx, sy, cross
    e = fro[:-1]
    ok = np.abs(A2[e]) > 1e-6
    safe = np.where(ok, A2[e], 1.0)
    cx = np.where(ok, bminx + cxr[e] / (3 * safe), (bminx + bmaxx) / 2)
    cy = np.where(ok, bminy + cyr[e] / (3 * safe), (bminy + bmaxy) / 2)
    D.update(ring_off=ring_off, fro=fro, vf=vf, area_m2=area, cx=cx, cy=cy,
             bbox_utm=np.column_stack([bminx, bminy, bmaxx, bmaxy]))


def match_spiders(D, lines):
    """Match each spider line's start vertex to the site polygon vertex it starts from."""
    xy, vf = D['xy'], D['vf']
    key = (np.rint(xy[:, 0] * 100).astype(np.int64) << 30) | np.rint(xy[:, 1] * 100).astype(np.int64)
    o = np.argsort(key, kind='stable')
    ks, vs = key[o], vf[o]
    kq = (np.rint(lines[:, 0] * 100).astype(np.int64) << 30) | np.rint(lines[:, 1] * 100).astype(np.int64)
    pos = np.minimum(np.searchsorted(ks, kq), len(ks) - 1)
    hit = ks[pos] == kq
    return np.where(hit, vs[pos], -1).astype(np.int64)


def match_fallback(D, lines, site, tol=1.5):
    """~2.5% of spider lines start on a polygon EDGE (not a corner): attach those by exact point-to-polygon distance."""
    um = np.flatnonzero(site < 0)
    if not len(um):
        return site, 0
    bb = D['bbox_utm']
    tree = shapely.STRtree(shapely.box(bb[:, 0], bb[:, 1], bb[:, 2], bb[:, 3]))
    pts = shapely.points(lines[um, 0], lines[um, 1])
    qi, ti = tree.query(pts, predicate='dwithin', distance=tol)
    xy, ro, fro = D['xy'], D['ring_off'], D['fro']
    best = np.full(len(um), np.inf)
    out = site.copy()
    cache = {}
    for a, f in zip(qi, ti):
        poly = cache.get(f)
        if poly is None:
            rr = [xy[ro[r]:ro[r + 1]] for r in range(fro[f], fro[f + 1])]
            poly = cache[f] = shapely.Polygon(rr[0], rr[1:] or None)
        d = poly.distance(pts[a])
        if d < best[a] and d <= tol:
            best[a] = d
            out[um[a]] = f
    return out, int((out[um] >= 0).sum())


# --------------------------------------------------------------------------- MVT encoding
def varint(v, out):
    while v > 0x7F:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    out.append(v)


def vbytes(v):
    b = bytearray()
    varint(v, b)
    return b


def packed(ints):
    b = bytearray()
    for v in ints:
        while v > 0x7F:
            b.append((v & 0x7F) | 0x80)
            v >>= 7
        b.append(v)
    return b


class Layer:
    def __init__(self, name, keys):
        self.name, self.keys = name, keys
        self.vmap, self.vals, self.feats = {}, [], []

    def val(self, kind, v):
        k = (kind, v)
        i = self.vmap.get(k)
        if i is None:
            i = len(self.vals)
            self.vmap[k] = i
            self.vals.append((b'\x28' + vbytes(v)) if kind == 'u' else (b'\x15' + struct.pack('<f', v)))
        return i

    def add(self, fid, gtype, cmds, tags):
        f = bytearray()
        if fid is not None and fid >= 0:
            f += b'\x08' + vbytes(fid)
        if tags:
            t = packed(tags)
            f += b'\x12' + vbytes(len(t)) + t
        f += b'\x18' + vbytes(gtype)
        g = packed(cmds)
        f += b'\x22' + vbytes(len(g)) + g
        self.feats.append(bytes(f))

    def encode(self):
        o = bytearray(b'\x78\x02')
        nm = self.name.encode()
        o += b'\x0a' + vbytes(len(nm)) + nm
        for f in self.feats:
            o += b'\x12' + vbytes(len(f)) + f
        for k in self.keys:
            kb = k.encode()
            o += b'\x1a' + vbytes(len(kb)) + kb
        for v in self.vals:
            o += b'\x22' + vbytes(len(v)) + v
        o += b'\x28' + vbytes(EXTENT)
        return bytes(o)


def tile_bytes(layers):
    out = bytearray()
    for L in layers:
        if L.feats:
            e = L.encode()
            out += b'\x1a' + vbytes(len(e)) + e
    return bytes(out)


def zig(d):
    return (d << 1) ^ (d >> 63)


def enc_point(qx, qy):
    return [9, int(zig(np.int64(qx))), int(zig(np.int64(qy)))]


def enc_line(q):
    d = np.diff(q, axis=0, prepend=np.zeros((1, 2), np.int64))
    z = zig(d)
    return [9, int(z[0, 0]), int(z[0, 1]), 2 | ((len(q) - 1) << 3)] + z[1:].ravel().tolist()


def quant_ring(ring, left, top, S):
    q = np.empty((len(ring), 2), np.int64)
    q[:, 0] = np.rint((ring[:, 0] - left) * S)
    q[:, 1] = np.rint((top - ring[:, 1]) * S)
    if len(q) > 1 and (q[0] == q[-1]).all():
        q = q[:-1]
    if len(q) > 1:
        keep = np.empty(len(q), bool)
        keep[0] = True
        keep[1:] = (q[1:] != q[:-1]).any(axis=1)
        q = q[keep]
        if len(q) > 1 and (q[0] == q[-1]).all():
            q = q[:-1]
    return q


def enc_polygons(polys, left, top, S):
    """polys = [[shell, hole, ...], ...] (float mercator arrays).  Returns MVT command ints or None."""
    cmds = []
    for rings in polys:
        part = []
        for k, r in enumerate(rings):
            q = quant_ring(r, left, top, S)
            if len(q) < 3:
                if k == 0:
                    part = None
                    break
                continue
            x, y = q[:, 0], q[:, 1]
            A = int(np.sum(x * np.roll(y, -1) - np.roll(x, -1) * y))
            if A == 0:
                if k == 0:
                    part = None
                    break
                continue
            if (k == 0 and A < 0) or (k > 0 and A > 0):
                q = q[::-1]
            part.append(q)
        if not part:
            continue
        cx = cy = 0
        for q in part:
            d = np.empty_like(q)
            d[0] = q[0] - (cx, cy)
            d[1:] = q[1:] - q[:-1]
            cx, cy = int(q[-1, 0]), int(q[-1, 1])
            z = zig(d)
            cmds += [9, int(z[0, 0]), int(z[0, 1]), 2 | ((len(q) - 1) << 3)]
            cmds += z[1:].ravel().tolist()
            cmds.append(15)
    return cmds or None


def poly_parts(g):
    if g is None or g.is_empty:
        return []
    t = g.geom_type
    if t == 'Polygon':
        return [g]
    if t in ('MultiPolygon', 'GeometryCollection'):
        return [p for part in g.geoms for p in poly_parts(part)]
    return []


def shp_rings(p):
    return [np.asarray(p.exterior.coords)] + [np.asarray(i.coords) for i in p.interiors]


def clip_segment(x0, y0, x1, y1, xmin, ymin, xmax, ymax):
    dx, dy = x1 - x0, y1 - y0
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x0 - xmin), (dx, xmax - x0), (-dy, y0 - ymin), (dy, ymax - y0)):
        if p == 0:
            if q < 0:
                return None
        else:
            r = q / p
            if p < 0:
                if r > t1:
                    return None
                t0 = max(t0, r)
            else:
                if r < t0:
                    return None
                t1 = min(t1, r)
    return x0 + t0 * dx, y0 + t0 * dy, x0 + t1 * dx, y0 + t1 * dy


# --------------------------------------------------------------------------- tile assignment
def assign_tiles(bb, z):
    """bb: (M,4) merc bbox incl. buffer (minx,miny,maxx,maxy) -> arrays fid, tx, ty (every tile each bbox touches)."""
    n = 1 << z
    tm = WORLD / n
    x0 = np.clip(np.floor((bb[:, 0] + TOP) / tm), 0, n - 1).astype(np.int64)
    x1 = np.clip(np.floor((bb[:, 2] + TOP) / tm), 0, n - 1).astype(np.int64)
    y0 = np.clip(np.floor((TOP - bb[:, 3]) / tm), 0, n - 1).astype(np.int64)
    y1 = np.clip(np.floor((TOP - bb[:, 1]) / tm), 0, n - 1).astype(np.int64)
    nx, ny = x1 - x0 + 1, y1 - y0 + 1
    cnt = nx * ny
    fid = np.repeat(np.arange(len(bb)), cnt)
    start = np.cumsum(cnt) - cnt
    local = np.arange(cnt.sum()) - np.repeat(start, cnt)
    tx = x0[fid] + local % nx[fid]
    ty = y0[fid] + local // nx[fid]
    return fid, tx, ty


def groups(fid, tx, ty, z, budget):
    key = tx * (1 << z) + ty
    o = np.argsort(key, kind='stable')
    key, fid, tx, ty = key[o], fid[o], tx[o], ty[o]
    cuts = np.flatnonzero(np.diff(key)) + 1
    starts = np.concatenate([[0], cuts])
    ends = np.concatenate([cuts, [len(key)]])
    for s, e in zip(starts, ends):
        e2 = e if not budget else min(e, s + budget)
        yield int(tx[s]), int(ty[s]), fid[s:e2], e - s


def write_tile(root, z, x, y, data):
    d = root / str(z) / str(x)
    d.mkdir(parents=True, exist_ok=True)
    (d / f'{y}.pbf').write_bytes(data)


# --------------------------------------------------------------------------- site tiles
def tile_sites(res, S, root):
    """S: dict of arrays sorted by capacity (desc): gid, cap_kw, dg, dc, dr, sqa, cx, cy, bbox(merc), f (orig index) + flat geometry."""
    N = len(S['gid'])
    MXY, ro, fro = S['mxy'], S['ring_off'], S['fro']
    f_orig = S['f']
    stats = {}
    big_mask = S['sqa'] >= 2.5 * (WORLD / 512 / 2 ** 11)
    big_idx = np.flatnonzero(big_mask)
    log(f'  {res}: building shapely polygons for {len(big_idx):,} features that are polygons below z12')
    base = np.empty(N, object)
    for k in big_idx:
        f = f_orig[k]
        rr = [MXY[ro[r]:ro[r + 1]] for r in range(fro[f], fro[f + 1])]
        base[k] = shapely.Polygon(rr[0], rr[1:] or None)
    for z in range(Z_SITES[0], Z_SITES[1] + 1):
        t0 = time.time()
        tm = WORLD / (1 << z)
        resm = WORLD / 512 / (1 << z)
        buf = tm / 64
        Sx = EXTENT / tm
        if z < 12:
            is_pt = S['sqa'] < 2.5 * resm
        else:
            is_pt = np.zeros(N, bool)
        geoms = np.empty(N, object)
        bb = np.empty((N, 4))
        pidx = np.flatnonzero(~is_pt)
        if z < 12 and len(pidx):
            simp = shapely.simplify(base[pidx], resm * 0.6, preserve_topology=True)
            geoms[pidx] = simp
            sb = shapely.bounds(simp)
            bb[pidx] = sb
        elif len(pidx):
            bb[pidx] = S['bbox'][pidx]
        qidx = np.flatnonzero(is_pt)
        pr = 8 * resm
        bb[qidx, 0] = S['cx'][qidx] - pr
        bb[qidx, 2] = S['cx'][qidx] + pr
        bb[qidx, 1] = S['cy'][qidx] - pr
        bb[qidx, 3] = S['cy'][qidx] + pr
        ab = bb.copy()
        ab[pidx, 0] -= buf
        ab[pidx, 1] -= buf
        ab[pidx, 2] += buf
        ab[pidx, 3] += buf
        fid, tx, ty = assign_tiles(ab, z)
        ntiles = nfeat = nbytes = maxb = 0
        root_z = root
        for x, y, ids, total in groups(fid, tx, ty, z, BUDGET_SITES[z]):
            left, top = -TOP + x * tm, TOP - y * tm
            lpt = Layer('pt', ['c', 'g', 'm', 'r'])
            lpg = Layer('poly', ['c', 'g', 'm', 'r'])
            for k in ids:
                tags = []
                lyr = lpt if is_pt[k] else lpg
                c = int(round(S['cap_kw'][k]))
                tags += [0, lyr.val('u', c)]
                for ti, nm in ((1, 'dg'), (2, 'dc'), (3, 'dr')):
                    v = S[nm][k]
                    if v == v:
                        tags += [ti, lyr.val('f', round(float(v), 3))]
                if is_pt[k]:
                    qx = int(round((S['cx'][k] - left) * Sx))
                    qy = int(round((top - S['cy'][k]) * Sx))
                    lpt.add(S['gid'][k], 1, enc_point(qx, qy), tags)
                else:
                    inside = (bb[k, 0] >= left - buf and bb[k, 2] <= left + tm + buf and
                              bb[k, 1] >= top - tm - buf and bb[k, 3] <= top + buf)
                    if z < 12:
                        g = geoms[k]
                    else:
                        f = f_orig[k]
                        rr = [MXY[ro[r]:ro[r + 1]] for r in range(fro[f], fro[f + 1])]
                        g = None
                    if inside:
                        polys = [shp_rings(p) for p in poly_parts(g)] if g is not None else [rr]
                    else:
                        if g is None:
                            g = shapely.Polygon(rr[0], rr[1:] or None)
                        try:
                            cg = shapely.clip_by_rect(g, left - buf, top - tm - buf, left + tm + buf, top + buf)
                        except Exception:
                            cg = g
                        polys = [shp_rings(p) for p in poly_parts(cg)]
                    cmds = enc_polygons(polys, left, top, Sx) if polys else None
                    if cmds:
                        lpg.add(S['gid'][k], 3, cmds, tags)
            data = tile_bytes([lpt, lpg])
            if data:
                write_tile(root_z, z, x, y, data)
                ntiles += 1
                nfeat += len(lpt.feats) + len(lpg.feats)
                nbytes += len(data)
                maxb = max(maxb, len(data))
        stats[z] = dict(tiles=ntiles, features=nfeat, kb=round(nbytes / 1024), max_tile_kb=round(maxb / 1024, 1))
        log(f'  {res} z{z}: {ntiles:,} tiles, {nfeat:,} features, {nbytes / 1048576:.1f} MB, max tile {maxb / 1024:.0f} KB, {time.time() - t0:.0f}s')
    return stats


# --------------------------------------------------------------------------- spider tiles
def tile_lines(name, L, root):
    """L: dict sorted by site capacity desc: gid, cap_kw, km, seg (M,4) merc x0,y0,x1,y1."""
    M = len(L['gid'])
    seg = L['seg']
    bb0 = np.column_stack([np.minimum(seg[:, 0], seg[:, 2]), np.minimum(seg[:, 1], seg[:, 3]),
                           np.maximum(seg[:, 0], seg[:, 2]), np.maximum(seg[:, 1], seg[:, 3])])
    stats = {}
    for z in range(Z_LINES[0], Z_LINES[1] + 1):
        t0 = time.time()
        tm = WORLD / (1 << z)
        buf = tm / 64
        Sx = EXTENT / tm
        fid, tx, ty = assign_tiles(bb0 + np.array([-buf, -buf, buf, buf]), z)
        ntiles = nfeat = nbytes = maxb = 0
        for x, y, ids, total in groups(fid, tx, ty, z, BUDGET_LINES[z]):
            left, top = -TOP + x * tm, TOP - y * tm
            lay = Layer('ln', ['c', 'k'])
            for k in ids:
                x0, y0, x1, y1 = seg[k]
                c = clip_segment(x0, y0, x1, y1, left - buf, top - tm - buf, left + tm + buf, top + buf)
                if c is None:
                    continue
                q = np.array([[round((c[0] - left) * Sx), round((top - c[1]) * Sx)],
                              [round((c[2] - left) * Sx), round((top - c[3]) * Sx)]], dtype=np.int64)
                if (q[0] == q[1]).all():
                    continue
                tags = [0, lay.val('u', int(round(L['cap_kw'][k]))), 1, lay.val('f', round(float(L['km'][k]), 3))]
                lay.add(L['gid'][k], 2, enc_line(q), tags)
            data = tile_bytes([lay])
            if data:
                write_tile(root, z, x, y, data)
                ntiles += 1
                nfeat += len(lay.feats)
                nbytes += len(data)
                maxb = max(maxb, len(data))
        stats[z] = dict(tiles=ntiles, features=nfeat, kb=round(nbytes / 1024), max_tile_kb=round(maxb / 1024, 1))
        log(f'  {name} z{z}: {ntiles:,} tiles, {nfeat:,} lines, {nbytes / 1048576:.1f} MB, max tile {maxb / 1024:.0f} KB, {time.time() - t0:.0f}s')
    return stats


# --------------------------------------------------------------------------- per-resource build
def build(res, zmax=None):
    CACHE.mkdir(parents=True, exist_ok=True)
    t_all = time.time()
    rep = {'res': res}
    log(f'== {res}: loading sites')
    D = load_sites(res)
    rep['n_raw'] = int(len(D['num']))
    geom_stats(D)
    N = rep['n_raw']

    # --- data-quality: artifact removal + capacity density check -------------------------------------
    keep = D['src_area'] <= ARTIFACT_HA
    rep['excluded'] = [f'SAR-{CODE[res]}-{int(n):04d} ({a:,.0f} ha, {c:,.0f} MW in source)'
                       for n, a, c in zip(D['num'][~keep], D['src_area'][~keep], D['src_cap'][~keep])]
    log(f'  excluded {int((~keep).sum())}: {rep["excluded"]}')
    if int(keep.sum()) != COUNTS[res]:
        raise SystemExit(f'expected {COUNTS[res]} sites after exclusion for {res}, got {int(keep.sum())} - update COUNTS')
    area_ha = D['area_m2'] / 1e4
    big = keep & (D['src_area'] > 100)
    dens = float(np.nansum(D['src_cap'][big]) * 1000 / np.nansum(D['src_area'][big])) if big.any() else float('nan')
    rep['density_kw_ha_observed'] = dens
    rep['density_kw_ha_used'] = DENSITY_KW_HA[res]
    log(f'  observed density on patches >100 ha: {dens:.2f} kW/ha (using {DENSITY_KW_HA[res]})')
    if abs(dens / DENSITY_KW_HA[res] - 1) > 0.01:
        raise SystemExit('density mismatch - check DENSITY_KW_HA')
    cap_kw = area_ha * DENSITY_KW_HA[res]
    rep['area_ha_max_abs_err_vs_source'] = float(np.nanmax(np.abs(area_ha[keep] - D['src_area'][keep])))
    rep['cap_mw_source_total'] = float(np.nansum(D['src_cap'][keep]))
    rep['cap_mw_exact_total'] = float(cap_kw[keep].sum() / 1000)

    # --- spiders -> distances --------------------------------------------------------------------
    mx_all, lon_v, lat_v = utm_xy_to_merc(D['xy'])
    dist = {'dg': D['src_dg'].copy(), 'dc': D['src_dc'].copy()}
    seg_all = {}
    for kind, key in (('grid', 'dg'), ('comm', 'dc')):
        log(f'  spider {kind}')
        ln = load_spider(res, kind)
        site = match_spiders(D, ln)
        n_vertex = int((site >= 0).sum())
        site, n_edge = match_fallback(D, ln, site)
        length_km = np.hypot(ln[:, 2] - ln[:, 0], ln[:, 3] - ln[:, 1]) / 1000
        best = np.full(N, np.inf)
        m = site >= 0
        np.minimum.at(best, site[m], length_km[m])
        best[np.isinf(best)] = np.nan
        both = np.isfinite(best) & np.isfinite(D['src_' + key]) & keep
        rep[f'spider_{kind}'] = dict(lines=int(len(ln)), matched=int(m.sum()), matched_at_vertex=n_vertex, matched_on_edge=n_edge,
                                     sites_with_line=int(np.isfinite(best).sum()),
                                     median_abs_diff_vs_source_km=float(np.median(np.abs(best[both] - D['src_' + key][both]))) if both.any() else None,
                                     p95_abs_diff_vs_source_km=float(np.percentile(np.abs(best[both] - D['src_' + key][both]), 95)) if both.any() else None)
        log('   ', rep[f'spider_{kind}'])
        fill = ~np.isfinite(dist[key]) & np.isfinite(best)
        rep[f'dist_{key}_filled_from_spider'] = int((fill & keep).sum())
        dist[key][fill] = best[fill]
        sx, sy = lonlat_to_merc(*utm_to_lonlat(ln[:, 0], ln[:, 1]))
        ex, ey = lonlat_to_merc(*utm_to_lonlat(ln[:, 2], ln[:, 3]))
        seg_all[kind] = dict(site=site, seg=np.column_stack([sx, sy, ex, ey]), km=length_km)
    dist['dr'] = D['src_dr'].copy()

    # --- table columns ---------------------------------------------------------------------------
    gid = np.full(N, -1, np.int64)
    gid[keep] = OFFSET[res] + np.arange(int(keep.sum()))
    lon_c, lat_c = merc_to_lonlat(*lonlat_to_merc(*utm_to_lonlat(D['cx'], D['cy'])))
    cols = {k: v[keep] for k, v in dict(num=D['num'], cap_kw=cap_kw, area_ha=area_ha, dg=dist['dg'], dc=dist['dc'],
                                         dr=dist['dr'], lon=lon_c, lat=lat_c).items()}
    np.savez(CACHE / f'{res}.npz', **cols)
    rep['bounds'] = [float(cols['lon'].min()), float(cols['lat'].min()), float(cols['lon'].max()), float(cols['lat'].max())]
    log(f'  centroid bounds lon/lat: {rep["bounds"]}')

    # --- tiles -----------------------------------------------------------------------------------
    cx, cy = lonlat_to_merc(lon_c, lat_c)
    bb = np.empty((N, 4))
    bmin = D['bbox_utm']
    p0 = utm_to_lonlat(bmin[:, 0], bmin[:, 1])
    p1 = utm_to_lonlat(bmin[:, 2], bmin[:, 3])
    m0 = lonlat_to_merc(*p0)
    m1 = lonlat_to_merc(*p1)
    bb[:, 0], bb[:, 1], bb[:, 2], bb[:, 3] = m0[0], m0[1], m1[0], m1[1]
    sqa = np.sqrt(np.maximum(D['area_m2'], 0))
    order = np.flatnonzero(keep)
    order = order[np.argsort(-cap_kw[order], kind='stable')]
    S = dict(gid=gid[order], cap_kw=cap_kw[order], dg=dist['dg'][order], dc=dist['dc'][order], dr=dist['dr'][order],
             sqa=sqa[order], cx=cx[order], cy=cy[order], bbox=bb[order], f=order,
             mxy=mx_all, ring_off=D['ring_off'], fro=D['fro'])
    troot = OUT / 'tiles'
    zs = Z_SITES
    if zmax:
        globals()['Z_SITES'] = (zs[0], zmax)
        globals()['Z_LINES'] = (Z_LINES[0], min(Z_LINES[1], zmax))
    shutil.rmtree(troot / res, ignore_errors=True)
    rep['tiles_sites'] = tile_sites(res, S, troot / res)
    del S, bb, mx_all, D['xy'], D['vf']
    rep['tiles_spiders'] = {}
    for kind in ('grid', 'comm'):
        sd = seg_all[kind]
        site = sd['site']
        g = np.where(site >= 0, gid[np.maximum(site, 0)], -1)
        cap_l = np.where(site >= 0, cap_kw[np.maximum(site, 0)], 0.0)
        sel = np.flatnonzero((sd['km'] > 0))
        sel = sel[np.argsort(-cap_l[sel], kind='stable')]
        L = dict(gid=g[sel], cap_kw=cap_l[sel], km=sd['km'][sel], seg=sd['seg'][sel])
        name = f'spider_{res}_{kind}'
        shutil.rmtree(troot / name, ignore_errors=True)
        rep['tiles_spiders'][kind] = tile_lines(name, L, troot / name)
    rep['seconds'] = round(time.time() - t_all)
    (CACHE / f'{res}_report.json').write_text(json.dumps(rep, indent=1))
    log(f'== {res} done in {rep["seconds"]} s')


# --------------------------------------------------------------------------- finalize
def finalize():
    cols, rep = {}, {}
    for r in RES_ORDER:
        z = np.load(CACHE / f'{r}.npz')
        cols[r] = {k: z[k] for k in z.files}
        rep[r] = json.loads((CACHE / f'{r}_report.json').read_text())
        assert len(cols[r]['num']) == COUNTS[r], r
    N = sum(COUNTS.values())
    cat = lambda k, dt: np.concatenate([cols[r][k] for r in RES_ORDER]).astype(dt)
    table = [('num', cat('num', '<u4')), ('cap_kw', cat('cap_kw', '<f4')), ('area_ha', cat('area_ha', '<f4')),
             ('dg', cat('dg', '<f4')), ('dc', cat('dc', '<f4')), ('dr', cat('dr', '<f4')),
             ('lon', cat('lon', '<f4')), ('lat', cat('lat', '<f4')),
             ('res', np.concatenate([np.full(COUNTS[r], i) for i, r in enumerate(RES_ORDER)]).astype('u1'))]
    layout, off = [], 0
    with open(OUT / 'sites.bin', 'wb') as fh:
        for name, arr in table:
            fh.write(arr.tobytes())
            layout.append(dict(name=name, dtype=arr.dtype.str, offset=off, length=int(arr.size)))
            off += arr.nbytes
    res_info = {}
    for i, r in enumerate(RES_ORDER):
        c = cols[r]
        res_info[r] = dict(index=i, code=CODE[r], n=COUNTS[r], offset=OFFSET[r], density_kw_ha=DENSITY_KW_HA[r],
                           bounds=rep[r]['bounds'],
                           total_kw=float(c['cap_kw'].sum()),
                           has_road=bool(np.isfinite(c['dr']).any()))
    summary = dict(
        generated=time.strftime('%Y-%m-%d %H:%M'),
        n_sites=N,
        layout=layout,
        res=res_info,
        tiles=dict(site_zoom=list(Z_SITES), line_zoom=list(Z_LINES), budget_sites=BUDGET_SITES, budget_lines=BUDGET_LINES),
        quality={r: {k: v for k, v in rep[r].items() if k not in ('tiles_sites', 'tiles_spiders')} for r in RES_ORDER},
        tile_stats={r: dict(sites=rep[r]['tiles_sites'], spiders=rep[r]['tiles_spiders']) for r in RES_ORDER},
    )
    (OUT / 'summary.json').write_text(json.dumps(summary, indent=1))
    log(f'sites.bin {off / 1048576:.1f} MB, {N:,} rows; summary.json written')


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    if cmd in RES_ORDER:
        build(cmd, int(sys.argv[2]) if len(sys.argv) > 2 else None)
    elif cmd == 'finalize':
        finalize()
    else:
        print(__doc__)
