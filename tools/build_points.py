#!/usr/bin/env python3
"""Point-only tiles: one marker per site (centroid) for every zoom, built from tools/_cache/<res>.npz.
Output: web_data/tiles/points_<res>/z/x/y.pbf (layer 'pt', feature id = row in sites.bin).
Run after build_data.py (needs its cache):  python tools/build_points.py"""
import shutil
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_data as B

BUDGET = {5: 1500, 6: 2500, 7: 4000, 8: 6000, 9: 10000, 10: 16000, 11: 30000, 12: 0}

for res in B.RES_ORDER:
    t0 = time.time()
    z = np.load(B.CACHE / f'{res}.npz')
    n = len(z['num'])
    gid = B.OFFSET[res] + np.arange(n)
    order = np.argsort(-z['cap_kw'], kind='stable')
    mx, my = B.lonlat_to_merc(z['lon'][order].astype(np.float64), z['lat'][order].astype(np.float64))
    cap, dg, dc, dr, g = z['cap_kw'][order], z['dg'][order], z['dc'][order], z['dr'][order], gid[order]
    root = B.OUT / 'tiles' / f'points_{res}'
    shutil.rmtree(root, ignore_errors=True)
    for zoom in range(5, 13):
        tm = B.WORLD / (1 << zoom)
        pr = 8 * B.WORLD / 512 / (1 << zoom)
        bb = np.column_stack([mx - pr, my - pr, mx + pr, my + pr])
        fid, tx, ty = B.assign_tiles(bb, zoom)
        S = B.EXTENT / tm
        nt = 0
        for x, y, ids, _ in B.groups(fid, tx, ty, zoom, BUDGET[zoom]):
            left, top = -B.TOP + x * tm, B.TOP - y * tm
            lay = B.Layer('pt', ['c', 'g', 'm', 'r'])
            for k in ids:
                tags = [0, lay.val('u', int(round(float(cap[k]))))]
                for ti, arr in ((1, dg), (2, dc), (3, dr)):
                    v = arr[k]
                    if v == v:
                        tags += [ti, lay.val('f', round(float(v), 3))]
                lay.add(int(g[k]), 1, B.enc_point(int(round((mx[k] - left) * S)), int(round((top - my[k]) * S))), tags)
            B.write_tile(root, zoom, x, y, B.tile_bytes([lay]))
            nt += 1
        print(f'{res} z{zoom}: {nt} tiles', flush=True)
    print(f'{res} done {time.time() - t0:.0f}s', flush=True)
