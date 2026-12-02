"""The land scan: every private ALR parcel in an area, with its summer record.

1. Parcels: ParcelMap BC over the area. The layer cannot be paged (docs/data-sources.md), so
   the area is counted first (resultType=hits) and split into quarters until each box fits in
   one page, then parcels are de-duplicated by PID.
2. ALR: the reserve polygons over the area, fetched once and intersected here.
3. Candidates: private, subdivision parcels with a PID, between min_acres and
   parcel.MAX_PARCEL_ACRES, at least ALR_MIN_PCT inside the ALR. Reserve land is Federal in
   ParcelMap BC and never a candidate.
4. Summers: one Sentinel-2 composite per summer (landuse.py), each built under jobs.HEAVY so a
   scan never runs beside a parcel analysis, then each candidate's history and status.

Results go to the tracker store; frost scores follow through frost.py, one parcel job at a time.
"""
import logging
import re
import time
from datetime import date

from shapely.geometry import box as shapely_box
from shapely.geometry import shape
from shapely.ops import unary_union
from shapely.prepared import prep

from ..pipeline import net, parcel
from . import areas, landuse

log = logging.getLogger("vta.targets.scan")

ALR_LAYER = "pub:WHSE_LEGAL_ADMIN_BOUNDARIES.OATS_ALR_POLYS"
ALR_MIN_PCT = 50.0
MIN_ACRES = 2.0                 # Hermes listings.min_acres: the smallest block worth a letter
MAX_SPLIT_DEPTH = 8
HITS_RE = re.compile(rb'numberMatched="(\d+)"')


class ScanError(RuntimeError):
    pass


# -------------------------------------------------------------------- parcels
def _bbox_cql(field, bounds):
    return "BBOX({},{:.1f},{:.1f},{:.1f},{:.1f},'EPSG:3005')".format(field, *bounds)


def count_parcels(bounds):
    """How many parcels the WFS matches in a box, without fetching them."""
    body = net.get(net.WFS, {
        "service": "WFS", "version": "2.0.0", "request": "GetFeature",
        "typeNames": parcel.PARCEL_LAYER, "resultType": "hits",
        "CQL_FILTER": _bbox_cql("SHAPE", bounds),
    })
    m = HITS_RE.search(body)
    if not m:
        raise ScanError("the parcel count came back without numberMatched")
    return int(m.group(1))


def _quarters(bounds):
    x0, y0, x1, y1 = bounds
    xm, ym = (x0 + x1) / 2, (y0 + y1) / 2
    return [(x0, y0, xm, ym), (xm, y0, x1, ym), (x0, ym, xm, y1), (xm, ym, x1, y1)]


def parcels_in_area(bounds, on_box=None):
    """Every active parcel in the box, de-duplicated (a parcel on a split line comes back
    from both sides). Parcels without a PID (roads, strata common property) are dropped."""
    found, stack = {}, [(tuple(bounds), 0)]
    while stack:
        box, depth = stack.pop()
        n = count_parcels(box)
        if n > parcel.WFS_COUNT:
            if depth >= MAX_SPLIT_DEPTH:
                raise ScanError(f"{n} parcels in a box split {depth} times; area too dense")
            stack.extend((q, depth + 1) for q in _quarters(box))
            continue
        if n == 0:
            continue
        try:
            page = parcel.parcels_in(box)
        except parcel.ResolveError:                    # the count grew between the calls
            stack.extend((q, depth + 1) for q in _quarters(box))
            continue
        for p in page:
            if p.get("pid") and p["pid"] not in found:
                found[p["pid"]] = p
        if on_box:
            on_box(len(found))
    return list(found.values())


# ------------------------------------------------------------------------ ALR
def alr_geometry(bounds):
    """The ALR inside a box as one (multi)polygon in EPSG:3005, or None."""
    doc = net.get_json(net.WFS, {
        "service": "WFS", "version": "2.0.0", "request": "GetFeature",
        "typeNames": ALR_LAYER, "outputFormat": "application/json",
        "srsName": "EPSG:3005", "count": parcel.WFS_COUNT,
        "propertyName": "ALR_POLY_ID,STATUS,GEOMETRY",
        "CQL_FILTER": _bbox_cql("GEOMETRY", bounds),
    })
    feats = doc.get("features") or []
    matched = doc.get("numberMatched")
    if isinstance(matched, int) and matched > len(feats):
        raise ScanError(f"the ALR layer matched {matched} polygons, more than one page")
    polys = [shape(f["geometry"]) for f in feats
             if f.get("geometry") and (f.get("properties") or {}).get("STATUS") in (None, "ALR")]
    if not polys:
        return None
    return unary_union([p if p.is_valid else p.buffer(0) for p in polys])


def alr_pct(geom, alr, alr_prepared=None):
    if alr is None or geom.area <= 0:
        return 0.0
    if alr_prepared is not None and not alr_prepared.intersects(geom):
        return 0.0
    if alr_prepared is not None and alr_prepared.contains(geom):
        return 100.0
    return round(100.0 * geom.intersection(alr).area / geom.area, 1)


# ----------------------------------------------------------------- candidates
def is_candidate(p, min_acres=MIN_ACRES):
    return (bool(p.get("pid")) and p.get("owner_type") == "Private"
            and p.get("parcel_class") == "Subdivision"
            and min_acres <= (p.get("acres") or 0) <= parcel.MAX_PARCEL_ACRES)


def candidates(parcels, alr, min_acres=MIN_ACRES, alr_min_pct=ALR_MIN_PCT, bounds=None):
    """Candidate parcels with their ALR share. With bounds (EPSG:3005), a parcel belongs to
    the area only if its representative point is inside: the WFS also returns parcels that
    just touch the box, and those belong to the neighbouring area."""
    prepared = prep(alr) if alr is not None else None
    area = shapely_box(*bounds) if bounds is not None else None
    out = []
    for p in parcels:
        if not is_candidate(p, min_acres):
            continue
        if area is not None and not area.contains(p["geometry"].representative_point()):
            continue
        pct = alr_pct(p["geometry"], alr, prepared)
        if pct >= alr_min_pct:
            out.append(dict(p, alr_pct=pct))
    return out


# ----------------------------------------------------------------------- scan
def scan_area(area_key=None, bbox=None, *, min_acres=MIN_ACRES, years=None, cache_dir=None,
              heavy=None, progress=None, today=None):
    """Find an area's candidates and their summer records. Returns
    {"area", "name", "bbox", "years", "candidates": [parcel + "landuse"], "counts", "summers"}.

    heavy: a lock held while each summer composite is built (jobs.HEAVY in the API).
    progress: called with (step, detail) as the scan moves along."""
    say = progress or (lambda step, detail=None: None)
    key, name, box = areas.resolve(area_key, bbox)
    b3005 = areas.bounds_3005(box)
    t0 = time.time()

    say("parcels", 0)
    found = parcels_in_area(b3005, on_box=lambda n: say("parcels", n))
    say("alr", len(found))
    alr = alr_geometry(b3005)
    cands = candidates(found, alr, min_acres, bounds=b3005)
    say("candidates", len(cands))

    composites, summer_meta = [], []
    for year in (years or landuse.summers(today)):
        say("summer", year)
        if heavy is not None:
            with heavy:
                comp = landuse.summer_composite(b3005, box, year, cache_dir, today=today)
        else:
            comp = landuse.summer_composite(b3005, box, year, cache_dir, today=today)
        composites.append(comp)
        m = comp["meta"]
        summer_meta.append({"year": year, "acquisitions": len(m["acquisitions"]),
                            "clear_pct": m["clear_pct"]})

    say("parcels_history", len(cands))
    for p in cands:
        p["landuse"] = landuse.parcel_history(p["geometry"], composites, min_acres)
    counts = {"parcels": len(found), "candidates": len(cands)}
    for s in landuse.STATUSES:
        counts[s] = sum(1 for p in cands if p["landuse"]["status"] == s)
    log.info("scan %s: %s in %.0fs", key, counts, time.time() - t0)
    return {"area": key, "name": name, "bbox": list(box), "candidates": cands,
            "counts": counts, "summers": summer_meta,
            "years": [c["year"] for c in composites],
            "thresholds": dict(landuse.THRESHOLDS, min_acres=min_acres,
                               alr_min_pct=ALR_MIN_PCT),
            "date": (today or date.today()).isoformat()}
