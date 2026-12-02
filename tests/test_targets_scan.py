"""The land scan (backend/targets/scan.py): parcel enumeration, the ALR, candidates.

The parcel count and the ALR polygon are trimmed real DataBC responses (tests/fixtures/wfs/,
see its README); everything else is synthetic, and nothing touches the network.
"""
import json
import os
from datetime import date

import numpy as np
import pytest
from shapely.geometry import box

from backend.pipeline import net, parcel
from backend.targets import areas, landuse, scan

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def read(rel, mode="r"):
    with open(os.path.join(FIX, rel), mode) as f:
        return f.read()


def test_the_count_comes_from_number_matched(monkeypatch):
    calls = []

    def get(url, params=None, **kw):
        calls.append(params)
        return read("wfs/hits_oliver_1km.xml", "rb")
    monkeypatch.setattr(net, "get", get)
    assert scan.count_parcels((1470000.0, 485000.0, 1471000.0, 486000.0)) == 561
    assert calls[0]["resultType"] == "hits"
    assert calls[0]["CQL_FILTER"].startswith("BBOX(SHAPE,1470000.0,485000.0")


def lot(i, x, y, **kw):
    p = {"kind": "pmbc", "pid": f"{i:09d}"[:3] + "-" + f"{i:09d}"[3:6] + "-" + f"{i:09d}"[6:],
         "parcel_class": "Subdivision", "owner_type": "Private", "municipality": None,
         "plan": "KAP1", "geometry": box(x, y, x + 150, y + 150)}
    p.update(kw)
    p["acres"] = round(p["geometry"].area / parcel.SQM_PER_ACRE, 2)
    return p


def fake_wfs(monkeypatch, lots):
    """count_parcels and parcels_in over synthetic lots (bbox intersection, like the WFS)."""
    seen = {"count": 0, "fetch": 0}

    def hits(bounds):
        seen["count"] += 1
        return sum(1 for p in lots if p["geometry"].intersects(box(*bounds)))

    def fetch(bounds):
        seen["fetch"] += 1
        found = [dict(p) for p in lots if p["geometry"].intersects(box(*bounds))]
        if len(found) > parcel.WFS_COUNT:
            raise parcel.ResolveError("more than one page")
        return found
    monkeypatch.setattr(scan, "count_parcels", hits)
    monkeypatch.setattr(parcel, "parcels_in", fetch)
    return seen


def test_a_busy_area_is_split_until_each_box_fits_and_nothing_is_found_twice(monkeypatch):
    lots = [lot(1000 + i * 30 + j, 1470000 + i * 160, 485000 + j * 160)
            for i in range(30) for j in range(30)]
    seen = fake_wfs(monkeypatch, lots)
    found = scan.parcels_in_area((1470000.0, 485000.0, 1474800.0, 489800.0))
    assert len(found) == len(lots) == len({p["pid"] for p in found})
    assert seen["fetch"] > 1 and seen["count"] > seen["fetch"]


def test_parcels_without_a_pid_are_dropped(monkeypatch):
    lots = [lot(1, 1470000, 485000), lot(2, 1470200, 485000, pid=None)]
    fake_wfs(monkeypatch, lots)
    assert [p["pid"] for p in scan.parcels_in_area((1469000.0, 484000.0, 1471000.0,
                                                    486000.0))] == ["000-000-001"]


def test_a_box_that_never_fits_is_an_error(monkeypatch):
    monkeypatch.setattr(scan, "count_parcels", lambda b: 10_000)
    with pytest.raises(scan.ScanError):
        scan.parcels_in_area((1470000.0, 485000.0, 1470100.0, 485100.0))


def test_alr_share_from_the_recorded_polygon(monkeypatch):
    doc = json.loads(read("wfs/alr_oliver_1km.json"))
    calls = []

    def get_json(url, params=None, **kw):
        calls.append(params)
        return doc
    monkeypatch.setattr(net, "get_json", get_json)
    alr = scan.alr_geometry((1470000.0, 485000.0, 1471000.0, 486000.0))
    assert alr is not None and alr.area > 0
    assert calls[0]["typeNames"] == scan.ALR_LAYER
    inside = alr.representative_point().buffer(20).envelope
    assert scan.alr_pct(inside, alr) == pytest.approx(100.0)
    assert scan.alr_pct(box(1600000, 600000, 1600100, 600100), alr) == 0.0


def test_an_alr_page_that_overflows_is_an_error(monkeypatch):
    monkeypatch.setattr(net, "get_json", lambda url, params=None, **kw:
                        {"features": [], "numberMatched": 900})
    with pytest.raises(scan.ScanError):
        scan.alr_geometry((0.0, 0.0, 1.0, 1.0))


def test_candidates_are_private_alr_subdivision_parcels_inside_the_area():
    alr = box(1469000, 484000, 1475000, 490000)
    area = (1469500.0, 484500.0, 1474000.0, 489000.0)
    keep = lot(1, 1470000, 485000)
    lots = [
        keep,
        lot(2, 1470300, 485000, owner_type="Crown Provincial"),
        lot(3, 1470600, 485000, parcel_class="Building Strata"),
        lot(4, 1470900, 485000, geometry=box(1470900, 485000, 1470950, 485050)),  # 0.6 ac
        lot(5, 1474500, 489500),                                     # outside the area
        lot(6, 1468000, 485000, geometry=box(1468000, 485000, 1469100, 485200)),  # ALR 18%
    ]
    lots[3]["acres"] = 0.62
    out = scan.candidates(lots, alr, bounds=area)
    assert [p["pid"] for p in out] == [keep["pid"]]
    assert out[0]["alr_pct"] == 100.0


def test_scan_area_end_to_end_offline(monkeypatch, tmp_path):
    key, name, bbox = areas.resolve("oliver")
    b = areas.bounds_3005(bbox)
    x0, y0 = b[0] + 2000, b[1] + 2000
    lots = [lot(10, x0, y0), lot(11, x0 + 400, y0), lot(12, x0 + 800, y0)]
    fake_wfs(monkeypatch, lots)
    monkeypatch.setattr(scan, "alr_geometry", lambda bounds: box(*bounds))

    def composite(bounds, bbox_, year, cache_dir=None, today=None, **kw):
        g = landuse.grid_for(bounds)
        nd = np.full((g["height"], g["width"]), 0.6, "float32")
        mask_old = landuse.parcel_cells(lots[1]["geometry"], g)
        if year >= 2025:                       # the second lot stops being farmed
            win, m = mask_old
            r0, c0 = int(win.row_off), int(win.col_off)
            view = nd[r0:r0 + int(win.height), c0:c0 + int(win.width)]
            view[m] = 0.15
        if year == 2022:
            nd[:] = np.nan
        return {"year": year, "grid": g, "ndvi": nd,
                "blue": np.full_like(nd, 0.07), "meta": {"acquisitions": [], "clear_pct": 100.0}}
    monkeypatch.setattr(landuse, "summer_composite", composite)
    steps = []
    res = scan.scan_area("oliver", cache_dir=str(tmp_path), today=date(2026, 12, 1),
                         progress=lambda s, d=None: steps.append(s))
    status = {p["pid"]: p["landuse"]["status"] for p in res["candidates"]}
    assert status == {lots[0]["pid"]: "green", lots[1]["pid"]: "lapsed",
                      lots[2]["pid"]: "green"}
    assert res["years"] == list(range(2019, 2027))
    assert res["counts"]["candidates"] == 3 and res["counts"]["lapsed"] == 1
    assert steps[0] == "parcels" and "summer" in steps and steps[-1] == "parcels_history"


def test_named_areas_sit_inside_the_service_area_and_under_the_size_cap():
    for key in areas.AREAS:
        assert areas.resolve(key)[0] == key
    with pytest.raises(areas.AreaError):
        areas.check_bbox((-121.0, 49.0, -120.9, 49.1))          # west of the service area
    with pytest.raises(areas.AreaError):
        areas.check_bbox((-119.9, 49.0, -119.3, 49.5))          # too big
    assert areas.area_of(-119.55, 49.2) == "oliver"
    assert areas.area_of(-118.0, 49.0) == "other"
