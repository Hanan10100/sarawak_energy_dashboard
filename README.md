# Sarawak Renewable Energy Potential & Connectivity Dashboard

Interactive map of **Hydro**, **Biomass** and **Solar** sites in Sarawak: capacity (kW / MW / GW), spider lines to the
nearest power grid and community, distance-to-road, and live summary calculations.

## Run it

Double-click **`start_dashboard.bat`** (or run it in a terminal). It starts a small local server and opens
<http://localhost:8000/>. Press `Ctrl+C` in that window to stop.

The page loads MapLibre GL, Chart.js, fonts and the Esri basemap from the internet. The site data itself is local.
No internet? Pick **"No basemap (offline)"** in the map's dropdown (the JS libraries still need a connection).

Do not open `index.html` by double-click (`file://`): browsers block the data requests. Use the launcher.

## Folder layout

| Path | What it is |
|---|---|
| `index.html`, `app.js`, `style.css` | The dashboard (original files are in `data_raw_backup/`) |
| `web_data/tiles/` | Pre-built vector tiles: `hydro/`, `biomass/`, `solar/` (sites) and `spider_<type>_<grid|comm>/` (lines) |
| `web_data/sites.bin` | One row per site (id, kW, area, 3 distances, lon/lat) as typed arrays: powers KPIs, filters, charts, search |
| `web_data/summary.json` | Column layout of `sites.bin`, totals, data-quality log |
| `data_raw_backup/` | **Untouched originals** (22 files, 480 MB). Everything is rebuilt from here |
| `tools/build_data.py` | Rebuilds `web_data/` from the raw files |
| `tools/serve.py` | The local web server |

## Rebuild the data

Needs Python with `numpy` and `shapely` (QGIS's bundled Python works):

```powershell
$py = "C:\Program Files\QGIS 3.44.7\apps\Python312\python.exe"
& $py -I tools\build_data.py hydro
& $py -I tools\build_data.py biomass
& $py -I tools\build_data.py solar      # ~35 min, needs ~1 GB RAM
& $py -I tools\build_data.py finalize
```

## What was wrong with the raw data (and what the build does about it)

1. **Wrong CRS labels.** Every GeoJSON says WGS84/CRS84 (or has no label) but the coordinates are metres in
   **WGS 84 / UTM zone 49N (EPSG:32649)**. They are converted to lon/lat once in the build.
2. **One impossible polygon.** Biomass `SAR-BIO-2195` is a single 11.5 million ha polygon covering all of Sarawak
   (917,179 MW, distances 0). It is a mask/background, not a site, and is excluded (it would inflate biomass capacity ~33x).
3. **Hydro had no distance columns.** Distances to grid and community were recovered from the spider lines
   (verified on biomass/solar: derived vs. the file's own distances agree to ~0.25 m median). Hydro has **no road distance**.
4. **Capacity precision.** `cap_mw` was rounded to 0.01 MW, so small hydro sites showed 0. Capacity is now
   `exact patch area x density` (solar 500, biomass 80, hydro 50 kW/ha; the densities were verified against the source).
5. **`sites_summary.json` was not a summary.** It was a 48 MB per-site table duplicating the site files; it is replaced by
   the compact `sites.bin` + `summary.json`.
6. **Size.** 268 MB of solar polygons (8.2 M vertices) + 110 MB of spider lines became static vector tiles. Tiny
   sites are drawn as points when zoomed out, each tile keeps only its largest sites at low zoom, and the page only
   fetches tiles in view.

## How to read the numbers

* The "sites" are blocks of 30 m raster cells (0.09 ha each) grouped into land patches, so **capacity is technical
  potential** (area x density), not installed power, and one "site" can be a single cell or a 100,000 ha patch.
* The folder contains **no solar-irradiance raster and no raw OSM road/grid/settlement layers** - only the per-site
  distances and spider lines derived from them. "Indicative energy" therefore uses **editable capacity factors**
  (default hydro 45 %, biomass 70 %, solar 17 %), which are assumptions, not data.
* Spider lines are straight lines (not routed paths) from a patch edge to the nearest grid line / community.
* Distance filters hide sites that have no value for that distance.

