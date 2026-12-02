"""Is a parcel being farmed? Summer greenness from Sentinel-2.

The South Okanagan is semi-arid. In July and August irrigated ground (vines with a cover
crop, orchards, hay) is green and unirrigated ground (sagebrush, dry grass, bare soil) is
brown, so one number per summer says a lot: the share of a parcel that was green.

Each summer gets one composite on a fixed 10 m grid in UTM 11N: the per-cell median NDVI and
blue reflectance over the clearest acquisitions, with clouds, shadows and snow masked by the
scene classification layer (SCL). A parcel's history is its green share in each summer, and
classify() turns the history into lapsed / partial / dry / green / built / minor / unknown.

Bare ground and a greenhouse roof are both "not green". Blue reflectance tells them apart:
roofs, plastic and gravel yards are bright, dry soil and sagebrush are not. Bright cells are
never counted as idle land, and a parcel that is mostly bright is "built".

Sources: Sentinel-2 Collection 1 L2A (`sentinel-2-c1-l2a`) listed by the Earth Search STAC API
and read over GDAL /vsicurl/ from its public bucket. Every field read here was seen in a live
response (docs/data-sources.md). Contains modified Copernicus Sentinel data.
"""
import json
import math
import os
import re
import urllib.parse
import warnings
from datetime import date, datetime, timedelta, timezone

import numpy as np
import rasterio
import rasterio.windows
from rasterio.enums import Resampling
from rasterio.features import geometry_mask
from rasterio.transform import from_origin, rowcol
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform_bounds, transform_geom
from rasterio.windows import Window
from scipy import ndimage
from shapely.geometry import mapping

from ..pipeline import net, tiles

COLLECTION = "sentinel-2-c1-l2a"
GRID_CRS = "EPSG:32611"           # UTM 11N, the Sentinel-2 tile CRS over the valley
GRID_EPSG = 32611
RES = 10.0                        # metres; the grid snaps to the Sentinel-2 10 m pixel grid
SUMMER = ((7, 1), (8, 31))        # July and August: irrigated green, the rest brown
SUMMER_SETTLED_DAYS = 14          # a summer is cached only once it ended this long ago
YEARS = 8                         # summers read; Collection 1 has no summer 2022 over the
                                  # valley (docs/data-sources.md), so 7 of them have data
MAX_SCENES = 6                    # clearest acquisitions per summer in the median
SCENE_CLOUD_MAX = 40.0            # eo:cloud_cover (tile level); SCL masks the rest per cell
VALID_SCL = (4, 5, 6, 7)          # vegetation, not vegetated, water, unclassified
DN_SCALE, DN_OFFSET = 0.0001, -0.1    # reflectance = DN * scale + offset (raster:bands)
SEARCH_LIMIT = 100
SEARCH_MAX_PAGES = 5
COVERED_PCT = 99.5                # once a date covers this much of the grid, skip its other tiles
MAX_GRID_CELLS = 6_000_000        # 600 km² at 10 m: a summer's two stacks stay near 300 MB

# Classification, calibrated on the owner's six vineyards and on parcels checked against
# imagery near Oliver (docs/data-sources.md, "Calibration"). Tests pin each rule.
GREEN_NDVI = 0.30                 # a cell at or above this in a summer median is green
IDLE_NDVI = 0.28                  # a cell whose mean over the recent summers is below this
                                  # is idle (a sparse vineyard stays above it)
BRIGHT_BLUE = 0.13                # blue reflectance at or above this: a roof, plastic, gravel
BUILT_PCT = 25.0                  # this much of a parcel bright, and not farmed: "built"
MIN_VALID_PCT = 50.0              # a summer counts for a parcel only if this much was seen
FARMED_PCT = 40.0                 # a green share at or above this is a farmed parcel
DRY_PCT = 10.0                    # under this in every summer: never farmed in the record
DROP_PCT = 30.0                   # lapsed: the green share fell by at least this many points
RECENT = 2                        # the last summers with data that decide "now"
MIN_SUMMERS = 3                   # fewer summers with data than this: status unknown

STATUSES = ("lapsed", "partial", "dry", "green", "built", "minor", "unknown")

HREF_RE = re.compile(
    r"^https://e84-earth-search-sentinel-data\.s3\.us-west-2\.amazonaws\.com/"
    r"sentinel-2-c1-l2a/\d{1,2}/[C-X]/[A-Z]{2}/\d{4}/\d{1,2}/"
    r"S2[A-D]_T\d{2}[C-X][A-Z]{2}_\d{8}T\d{6}_L2A/(B02|B04|B08|SCL)\.tif$")
ITEM_ID_RE = re.compile(r"^(S2[A-D])_T(\d{2}[C-X][A-Z]{2})_(\d{8}T\d{6})_L2A$")
ASSETS = {"blue": "B02", "red": "B04", "nir": "B08", "scl": "SCL"}

SQM_PER_ACRE = 4046.8564224
CELL_ACRES = RES * RES / SQM_PER_ACRE


class LanduseError(RuntimeError):
    """The satellite record could not be read for an area."""


# --------------------------------------------------------------------- search
def check_href(href):
    """A scene file URL from the catalogue, if it is exactly the shape we expect on the
    allowed bucket. The catalogue is outside data: GDAL opens nothing else."""
    if not isinstance(href, str) or not HREF_RE.match(href):
        raise LanduseError(f"unexpected scene file URL: {str(href)[:120]!r}")
    return net.check_url(href)


def parse_item(feature):
    """What a composite needs from a STAC item, or None when the item is not usable."""
    m = ITEM_ID_RE.match(str(feature.get("id") or ""))
    props = feature.get("properties") or {}
    assets = feature.get("assets") or {}
    if not m:
        return None
    try:
        hrefs = {k: check_href((assets.get(k) or {}).get("href")) for k in ASSETS}
    except (LanduseError, net.NetError):
        return None
    for k, name in ASSETS.items():
        if not hrefs[k].endswith(f"/{name}.tif") or f"/{feature['id']}/" not in hrefs[k]:
            return None
    bands = (assets["red"].get("raster:bands") or [{}])[0]
    scale = bands.get("scale", DN_SCALE)
    offset = bands.get("offset", DN_OFFSET)
    epsg = props.get("proj:epsg")
    if epsg is None and str(props.get("proj:code", "")).startswith("EPSG:"):
        epsg = int(props["proj:code"].split(":")[1])
    cloud = props.get("eo:cloud_cover")
    if not isinstance(cloud, (int, float)) or epsg is None:
        return None
    return {"id": feature["id"], "platform": m.group(1), "tile": m.group(2),
            "acquired": m.group(3), "date": m.group(3)[:8], "cloud": float(cloud),
            "epsg": int(epsg), "scale": float(scale), "offset": float(offset), **hrefs}


def summer_range(year):
    (m0, d0), (m1, d1) = SUMMER
    return date(year, m0, d0), date(year, m1, d1)


def search(bbox_wgs84, year):
    """Usable Sentinel-2 items over the box for one summer."""
    d0, d1 = summer_range(year)
    params = {"collections": COLLECTION,
              "bbox": ",".join(f"{v:.5f}" for v in bbox_wgs84),
              "datetime": f"{d0.isoformat()}T00:00:00Z/{d1.isoformat()}T23:59:59Z",
              "limit": SEARCH_LIMIT}
    url = f"{net.STAC}/search?{urllib.parse.urlencode(params)}"
    items = []
    for _ in range(SEARCH_MAX_PAGES):
        doc = net.get_json(url)
        items.extend(i for i in (parse_item(f) for f in doc.get("features") or []) if i)
        nxt = [link for link in doc.get("links") or []
               if link.get("rel") == "next" and link.get("method", "GET") == "GET"]
        if not nxt:
            return items
        url = str(nxt[0].get("href") or "")
        if not url.startswith(f"{net.STAC}/search?"):
            raise LanduseError("the catalogue's next link points somewhere unexpected")
    raise LanduseError(f"more than {SEARCH_MAX_PAGES} result pages for one summer")


def acquisitions(items):
    """Items grouped by acquisition (one satellite pass, several tiles), clearest first,
    each acquisition's tiles in reading order: UTM 11 first, then the clearer tile."""
    groups = {}
    for it in items:
        groups.setdefault((it["platform"], it["acquired"]), []).append(it)
    out = []
    for (_, acquired), group in groups.items():
        group.sort(key=lambda i: (i["epsg"] != GRID_EPSG, i["cloud"]))
        cloud = min(i["cloud"] for i in group)
        if cloud <= SCENE_CLOUD_MAX:
            out.append({"acquired": acquired, "cloud": cloud, "items": group})
    out.sort(key=lambda a: (a["cloud"], a["acquired"]))
    return out


# ----------------------------------------------------------------------- grid
def grid_for(bounds_3005):
    """The composite grid for an area: EPSG:32611 at 10 m, snapped to the Sentinel-2 pixel
    grid, so tiles in UTM 11 are read without resampling."""
    x0, y0, x1, y1 = transform_bounds("EPSG:3005", GRID_CRS, *bounds_3005, densify_pts=21)
    x0, y0 = math.floor(x0 / RES) * RES, math.floor(y0 / RES) * RES
    x1, y1 = math.ceil(x1 / RES) * RES, math.ceil(y1 / RES) * RES
    width, height = int(round((x1 - x0) / RES)), int(round((y1 - y0) / RES))
    if width * height > MAX_GRID_CELLS:
        raise LanduseError(f"the area is {width * height:,} cells at {RES:g} m, over "
                           f"{MAX_GRID_CELLS:,}; scan it in parts")
    return {"crs": GRID_CRS, "transform": from_origin(x0, y1, RES, RES),
            "width": width, "height": height, "bounds": (x0, y0, x1, y1)}


def gdal_path(href):
    """Where GDAL reads a checked scene URL. Tests point this at local files."""
    return "/vsicurl/" + check_href(href)


def read_band(href, grid):
    """One scene file warped onto the grid (nearest neighbour: 10 m bands in UTM 11 map
    one to one, the 20 m SCL repeats). 0 where the file has no data."""
    with rasterio.Env(**tiles.GDAL_ENV), rasterio.open(gdal_path(href)) as src, \
            WarpedVRT(src, crs=grid["crs"], transform=grid["transform"], width=grid["width"],
                      height=grid["height"], resampling=Resampling.nearest,
                      src_nodata=0, nodata=0) as vrt:
        return vrt.read(1)


def reflectance(dn, scale, offset):
    return np.clip(dn.astype("float32") * scale + offset, 0.0, None)


def ndvi_of(red_dn, nir_dn, scale, offset):
    red, nir = reflectance(red_dn, scale, offset), reflectance(nir_dn, scale, offset)
    total = red + nir
    with np.errstate(divide="ignore", invalid="ignore"):
        v = (nir - red) / total
    return np.where(total > 0.01, v, np.nan).astype("float32")


def read_acquisition(acq, grid, reader=read_band):
    """NDVI and blue reflectance on the grid for one acquisition, NaN where cloudy, shadowed
    or unseen. Returns (ndvi, blue, seen) where seen marks cells some tile had data for."""
    shape = (grid["height"], grid["width"])
    ndvi = np.full(shape, np.nan, dtype="float32")
    blue = np.full(shape, np.nan, dtype="float32")
    seen = np.zeros(shape, dtype=bool)
    for it in acq["items"]:
        if 100.0 * seen.mean() >= COVERED_PCT:
            break
        red, nir, scl, b = (reader(it[k], grid) for k in ("red", "nir", "scl", "blue"))
        here = (red > 0) & (nir > 0) & ~seen
        if not here.any():
            continue
        ok = here & np.isin(scl, VALID_SCL) & (b > 0)
        v = ndvi_of(red, nir, it["scale"], it["offset"])
        ndvi[ok] = v[ok]
        blue[ok] = reflectance(b, it["scale"], it["offset"])[ok]
        seen |= here
    return ndvi, blue, seen


# ------------------------------------------------------------------ composite
def _cache_name(year, grid):
    x0, y0, _, _ = grid["bounds"]
    return f"s2_summer_v2_{year}_{x0:.0f}_{y0:.0f}_{grid['width']}x{grid['height']}"


def settled(year, today=None):
    """True once a summer ended long enough ago that no more scenes will arrive."""
    today = today or date.today()
    return today >= summer_range(year)[1] + timedelta(days=SUMMER_SETTLED_DAYS)


def _median(stack, shape):
    if not stack:
        return np.full(shape, np.nan, dtype="float32")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)       # all-NaN cells stay NaN
        return np.nanmedian(np.stack(stack), axis=0).astype("float32")


def summer_composite(bounds_3005, bbox_wgs84, year, cache_dir=None, *, reader=read_band,
                     searcher=None, today=None):
    """The summer's median NDVI and blue on the area grid, with the acquisitions used.

    Returns {"year", "ndvi", "blue" (float32, NaN where never seen clear), "grid", "meta"}. A
    settled summer is cached under cache_dir and read back on later scans."""
    grid = grid_for(bounds_3005)
    shape = (grid["height"], grid["width"])
    path = os.path.join(cache_dir, _cache_name(year, grid)) if cache_dir else None
    if path and os.path.exists(path + ".tif") and os.path.exists(path + ".json"):
        with open(path + ".json", encoding="utf-8") as f:
            meta = json.load(f)
        with rasterio.open(path + ".tif") as ds:
            return {"year": year, "ndvi": ds.read(1), "blue": ds.read(2), "grid": grid,
                    "meta": meta}

    acqs = acquisitions((searcher or search)(bbox_wgs84, year))[:MAX_SCENES]
    ndvis, blues, used = [], [], []
    for acq in acqs:
        ndvi, blue, seen = read_acquisition(acq, grid, reader)
        if np.isfinite(ndvi).any():
            ndvis.append(ndvi)
            blues.append(blue)
            used.append({"acquired": acq["acquired"], "cloud": round(acq["cloud"], 2),
                         "items": [i["id"] for i in acq["items"]],
                         "seen_pct": round(100.0 * float(seen.mean()), 1)})
    med, blue = _median(ndvis, shape), _median(blues, shape)
    meta = {"year": year, "acquisitions": used, "cells": grid["width"] * grid["height"],
            "clear_pct": round(100.0 * float(np.isfinite(med).mean()), 1),
            "computed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if path and settled(year, today) and ndvis:
        _write_cache(path, med, blue, grid, meta)
    return {"year": year, "ndvi": med, "blue": blue, "grid": grid, "meta": meta}


def _write_cache(path, med, blue, grid, meta):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part.tif"
    with rasterio.open(tmp, "w", driver="GTiff", width=grid["width"], height=grid["height"],
                       count=2, dtype="float32", crs=grid["crs"], transform=grid["transform"],
                       nodata=float("nan"), compress="deflate", tiled=True) as ds:
        ds.write(med, 1)
        ds.write(blue, 2)
    os.replace(tmp, path + ".tif")
    with open(path + ".json.part", "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=1)
    os.replace(path + ".json.part", path + ".json")


# -------------------------------------------------------------------- parcels
def parcel_cells(geom_3005, grid):
    """(window, mask) of the grid cells whose centres fall in the parcel; a sliver too thin
    for any centre gets every cell it touches."""
    geom = transform_geom("EPSG:3005", grid["crs"], mapping(geom_3005))
    xs = [c[0] for ring in _rings(geom) for c in ring]
    ys = [c[1] for ring in _rings(geom) for c in ring]
    rows, cols = rowcol(grid["transform"], [min(xs), max(xs)], [max(ys), min(ys)],
                        op=math.floor)
    r0, c0 = max(0, int(rows[0])), max(0, int(cols[0]))
    r1, c1 = min(grid["height"], int(rows[1]) + 1), min(grid["width"], int(cols[1]) + 1)
    if r1 <= r0 or c1 <= c0:
        raise LanduseError("the parcel is outside the area grid")
    win = Window(c0, r0, c1 - c0, r1 - r0)
    t = rasterio.windows.transform(win, grid["transform"])
    shape = (int(win.height), int(win.width))
    mask = geometry_mask([geom], out_shape=shape, transform=t, invert=True)
    if not mask.any():
        mask = geometry_mask([geom], out_shape=shape, transform=t, invert=True,
                             all_touched=True)
    return win, mask


def _rings(geom):
    if geom["type"] == "Polygon":
        return geom["coordinates"]
    if geom["type"] == "MultiPolygon":
        return [ring for poly in geom["coordinates"] for ring in poly]
    raise LanduseError(f"not a polygon: {geom['type']}")


def _window(arr, win):
    r0, c0 = int(win.row_off), int(win.col_off)
    return arr[r0:r0 + int(win.height), c0:c0 + int(win.width)]


def summer_stats(comp, win, mask):
    """One parcel in one summer: (green_pct or None, clear_pct, ndvi, bright, clear), the
    last three on the parcel window."""
    ndvi = _window(comp["ndvi"], win)
    blue = _window(comp["blue"], win)
    clear = np.isfinite(ndvi) & mask
    n, nc = int(mask.sum()), int(clear.sum())
    clear_pct = 100.0 * nc / n if n else 0.0
    green = clear & (np.nan_to_num(ndvi, nan=-1.0) >= GREEN_NDVI)
    bright = clear & (np.nan_to_num(blue, nan=0.0) >= BRIGHT_BLUE)
    green_pct = 100.0 * int(green.sum()) / nc if nc and clear_pct >= MIN_VALID_PCT else None
    return green_pct, clear_pct, ndvi, bright, clear


def recent_ground(layers, mask):
    """From the recent summers' (ndvi, bright, clear) layers: (idle acres, largest connected
    idle block in acres, bright % of the parcel). A cell is idle when it was clear in every
    recent summer, its mean NDVI is under IDLE_NDVI and it was never bright."""
    if not layers:
        return 0.0, 0.0, 0.0
    clear_all = mask.copy()
    bright_any = np.zeros_like(mask)
    for _, bright, clear in layers:
        clear_all &= clear
        bright_any |= bright
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        mean = np.nanmean(np.stack([ndvi for ndvi, _, _ in layers]), axis=0)
    idle = clear_all & ~bright_any & (np.nan_to_num(mean, nan=1.0) < IDLE_NDVI)
    labels, n = ndimage.label(idle, structure=ndimage.generate_binary_structure(2, 1))
    largest = int(np.bincount(labels.ravel())[1:].max()) if n else 0
    n_cells = int(mask.sum())
    bright_pct = 100.0 * int((bright_any & mask).sum()) / n_cells if n_cells else 0.0
    return (round(float(idle.sum()) * CELL_ACRES, 2), round(largest * CELL_ACRES, 2),
            round(bright_pct, 1))


def classify(history, largest_idle_acres, min_acres, bright_pct=0.0):
    """lapsed / partial / dry / green / built / minor / unknown from the green share per
    summer.

    history: {year: green_pct or None}, any order. built: mostly bright (roofs, plastic,
    gravel) and not farmed. lapsed: farmed before (a summer at or above FARMED_PCT) and the
    last summers DROP_PCT points lower, with an idle block of min_acres. partial: still
    farmed in part, with such a block. dry: never as much as DRY_PCT green. green: farmed now
    with no block that large. minor: not farmed and no block that large (a house, a yard)."""
    series = [history[y] for y in sorted(history) if history[y] is not None]
    if len(series) < MIN_SUMMERS:
        return "unknown"
    recent, earlier = series[-RECENT:], series[:-RECENT]
    g_recent = sum(recent) / len(recent)
    g_peak = max(earlier) if earlier else g_recent
    block = largest_idle_acres >= min_acres
    if bright_pct >= BUILT_PCT and g_recent < FARMED_PCT:
        return "built"
    if max(series) < DRY_PCT:
        return "dry" if block else "minor"
    if g_peak >= FARMED_PCT and g_recent <= g_peak - DROP_PCT and block:
        return "lapsed"
    if block:
        return "partial" if g_recent >= DRY_PCT else "dry"
    return "green" if g_recent >= FARMED_PCT else "minor"


def _empty():
    return {"status": "unknown", "history": {}, "clear": {}, "green_recent": None,
            "green_peak": None, "idle_acres": 0.0, "largest_idle_acres": 0.0,
            "bright_pct": 0.0}


def parcel_history(geom_3005, composites, min_acres):
    """A parcel's summer record over the given composites (one area grid). Returns
    {status, history {year: green_pct}, clear {year: clear_pct}, green_recent, green_peak,
    idle_acres, largest_idle_acres, bright_pct}."""
    composites = sorted(composites, key=lambda c: c["year"])
    if not composites:
        return _empty()
    try:
        win, mask = parcel_cells(geom_3005, composites[0]["grid"])
    except LanduseError:
        return _empty()
    history, clear_pct, layers = {}, {}, []
    for comp in composites:
        g, c, ndvi, bright, clear = summer_stats(comp, win, mask)
        history[comp["year"]] = None if g is None else round(g, 1)
        clear_pct[comp["year"]] = round(c, 1)
        if g is not None:
            layers.append((ndvi, bright, clear))
    idle_ac, largest, bright_pct = recent_ground(layers[-RECENT:], mask)
    series = [history[y] for y in sorted(history) if history[y] is not None]
    recent = series[-RECENT:]
    return {
        "status": classify(history, largest, min_acres, bright_pct),
        "history": history, "clear": clear_pct,
        "green_recent": round(sum(recent) / len(recent), 1) if recent else None,
        "green_peak": round(max(series[:-RECENT]), 1) if len(series) > RECENT else None,
        "idle_acres": idle_ac, "largest_idle_acres": largest, "bright_pct": bright_pct,
    }


def summers(today=None, years=YEARS):
    """The summers a scan reads: the last `years` that have started, oldest first."""
    today = today or date.today()
    last = today.year if today >= summer_range(today.year)[0] else today.year - 1
    return list(range(last - years + 1, last + 1))


THRESHOLDS = {"green_ndvi": GREEN_NDVI, "idle_ndvi": IDLE_NDVI, "bright_blue": BRIGHT_BLUE,
              "built_pct": BUILT_PCT, "min_valid_pct": MIN_VALID_PCT,
              "farmed_pct": FARMED_PCT, "dry_pct": DRY_PCT, "drop_pct": DROP_PCT,
              "recent": RECENT, "summer": "Jul-Aug", "max_scenes": MAX_SCENES}
