"""Summer greenness from Sentinel-2 (backend/targets/landuse.py).

The catalogue page is a trimmed real Earth Search response (tests/fixtures/stac/); scene
reads are replaced by synthetic arrays on the composite grid, so nothing here touches the
network.
"""
import copy
import json
import os
from datetime import date

import numpy as np
import pytest
from shapely.geometry import box

from backend.pipeline import net
from backend.targets import landuse

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
AREA = (1470000.0, 485000.0, 1470400.0, 485400.0)        # EPSG:3005, near Oliver
PARCEL = box(1470100.0, 485100.0, 1470300.0, 485300.0)    # 200 m square, 9.9 acres


def stac_page():
    with open(os.path.join(FIX, "stac", "search_oliver_2025.json"), encoding="utf-8") as f:
        return json.load(f)


# ------------------------------------------------------------------- catalogue
def test_recorded_items_parse_with_their_scale_offset_and_tiles():
    items = [landuse.parse_item(f) for f in stac_page()["features"]]
    assert all(items)
    assert {i["tile"] for i in items} == {"10UGV", "11ULQ"}
    utm11 = next(i for i in items if i["tile"] == "11ULQ")
    assert utm11["epsg"] == 32611 and utm11["platform"] == "S2B"
    assert (utm11["scale"], utm11["offset"]) == (0.0001, -0.1)
    assert utm11["acquired"] == "20250831T190042"
    for band, name in landuse.ASSETS.items():
        assert utm11[band].endswith(f"/{utm11['id']}/{name}.tif")


@pytest.mark.parametrize("bad", [
    "https://example.com/sentinel-2-c1-l2a/11/U/LQ/2025/8/S2B_T11ULQ_20250831T190042_L2A/B04.tif",
    "http://e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com/sentinel-2-c1-l2a/11/U/LQ/"
    "2025/8/S2B_T11ULQ_20250831T190042_L2A/B04.tif",
    "https://e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com/sentinel-2-c1-l2a/11/U/LQ/"
    "2025/8/S2B_T11ULQ_20250831T190042_L2A/../../B04.tif",
    "https://e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com/sentinel-2-c1-l2a/11/U/LQ/"
    "2025/8/S2B_T11ULQ_20250831T190042_L2A/B04.tif?x=1",
    "https://e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com/sentinel-2-c1-l2a/11/U/LQ/"
    "2025/8/S2B_T10UGV_20250831T190042_L2A/B04.tif",              # another item's file
])
def test_a_scene_url_off_the_expected_shape_is_never_opened(bad):
    f = copy.deepcopy(stac_page()["features"][1])
    f["assets"]["red"]["href"] = bad
    assert landuse.parse_item(f) is None


def test_search_follows_next_links_only_on_the_catalogue(monkeypatch):
    page = stac_page()
    calls = []

    def get_json(url, params=None, **kw):
        calls.append(url)
        if len(calls) == 1:
            return page
        return {"features": [], "links": []}
    monkeypatch.setattr(net, "get_json", get_json)
    items = landuse.search((-119.54, 49.18, -119.53, 49.19), 2025)
    assert len(items) == 2 and len(calls) == 2
    assert calls[0].startswith(net.STAC + "/search?") and "2025-07-01" in calls[0]
    assert calls[1] == next(l["href"] for l in page["links"] if l["rel"] == "next")

    page["links"] = [{"rel": "next", "href": "https://example.com/search?token=x"}]
    calls.clear()
    with pytest.raises(landuse.LanduseError):
        landuse.search((-119.54, 49.18, -119.53, 49.19), 2025)


def test_the_recorded_pass_was_cloudy_and_is_left_out():
    """31 Aug 2025 was 90-92 % cloud over the valley: not worth reading."""
    items = [landuse.parse_item(f) for f in stac_page()["features"]]
    assert min(i["cloud"] for i in items) > landuse.SCENE_CLOUD_MAX
    assert landuse.acquisitions(items) == []


def test_one_acquisition_groups_its_tiles_utm11_first():
    items = [dict(landuse.parse_item(f), cloud=5.0) for f in stac_page()["features"]]
    acqs = landuse.acquisitions(items)
    assert len(acqs) == 1
    assert [i["tile"] for i in acqs[0]["items"]] == ["11ULQ", "10UGV"]


# ----------------------------------------------------------------- pixels
def test_ndvi_applies_the_reflectance_offset():
    red, nir = np.array([[1500]], "uint16"), np.array([[4000]], "uint16")
    v = landuse.ndvi_of(red, nir, 0.0001, -0.1)
    assert v[0, 0] == pytest.approx((0.30 - 0.05) / (0.30 + 0.05), abs=1e-4)
    assert np.isnan(landuse.ndvi_of(np.array([[900]]), np.array([[950]]), 0.0001, -0.1)[0, 0])


def grid():
    return landuse.grid_for(AREA)


def acq(*tiles):
    return {"acquired": "20250811T185350", "cloud": 1.0, "items": list(tiles)}


def tile(name, red, nir, scl, blue=900):
    return {"id": name, "red": f"{name}/red", "nir": f"{name}/nir", "scl": f"{name}/scl",
            "blue": f"{name}/blue", "scale": 0.0001, "offset": -0.1,
            "_bands": {"red": red, "nir": nir, "scl": scl, "blue": blue}}


def reader_for(*tiles):
    calls = []
    by_href = {}
    for t in tiles:
        for band in ("red", "nir", "scl", "blue"):
            by_href[t[band]] = t["_bands"][band]

    def read(href, g):
        calls.append(href)
        v = by_href[href]
        shape = (g["height"], g["width"])
        return v(shape) if callable(v) else np.full(shape, v, dtype="uint16")
    return read, calls


def test_a_second_tile_fills_only_what_the_first_did_not_see():
    g = grid()

    def left_only(shape):
        a = np.zeros(shape, "uint16")
        a[:, : shape[1] // 2] = 1500
        return a
    a = tile("A", left_only, 4000, 4)
    b = tile("B", 1500, 2500, 4)
    read, calls = reader_for(a, b)
    ndvi, blue, seen = landuse.read_acquisition(acq(a, b), g, read)
    assert seen.all()
    assert ndvi[0, 0] == pytest.approx(0.714, abs=1e-3)        # A: (0.30-0.05)/(0.30+0.05)
    assert ndvi[0, -1] == pytest.approx(0.5, abs=1e-3)          # B: (0.15-0.05)/(0.15+0.05)
    assert np.isfinite(blue).all()
    assert calls.count("B/red") == 1


def test_a_tile_that_covers_everything_stops_the_reading():
    a = tile("A", 1500, 4000, 4)
    b = tile("B", 1500, 2500, 4)
    read, calls = reader_for(a, b)
    landuse.read_acquisition(acq(a, b), grid(), read)
    assert not any(c.startswith("B/") for c in calls)


def test_clouds_and_shadows_are_masked():
    def scl(shape):
        s = np.full(shape, 4, "uint8")
        s[0, 0], s[0, 1], s[0, 2] = 9, 3, 10                     # cloud, shadow, cirrus
        return s
    a = tile("A", 1500, 4000, scl)
    read, _ = reader_for(a)
    ndvi, _, seen = landuse.read_acquisition(acq(a), grid(), read)
    assert np.isnan(ndvi[0, :3]).all() and seen[0, :3].all()
    assert np.isfinite(ndvi[1, :]).all()


def test_the_composite_is_the_median_and_a_settled_summer_is_cached(tmp_path):
    g = grid()
    tiles = [tile(f"T{i}", 1500, nir, 4) for i, nir in enumerate((2000, 4000, 9000))]
    acqs = [dict(acq(t), acquired=f"2025080{i}T000000", cloud=float(i))
            for i, t in enumerate(tiles)]
    read, calls = reader_for(*tiles)
    # The searcher's items group into three acquisitions, one tile each.
    items = [dict(t, platform="S2B", acquired=a["acquired"], cloud=a["cloud"], epsg=32611)
             for a, t in zip(acqs, tiles)]
    comp = landuse.summer_composite(AREA, (0, 0, 1, 1), 2025, str(tmp_path), reader=read,
                                    searcher=lambda b, y: items, today=date(2026, 12, 1))
    mid = landuse.ndvi_of(np.array([[1500]]), np.array([[4000]]), 0.0001, -0.1)[0, 0]
    assert comp["ndvi"][3, 3] == pytest.approx(mid, abs=1e-5)
    assert len(comp["meta"]["acquisitions"]) == 3
    n = len(calls)
    again = landuse.summer_composite(AREA, (0, 0, 1, 1), 2025, str(tmp_path), reader=read,
                                     searcher=lambda b, y: items, today=date(2026, 12, 1))
    assert len(calls) == n                                       # read from the cache
    assert np.allclose(again["ndvi"], comp["ndvi"], equal_nan=True)
    assert np.allclose(again["blue"], comp["blue"], equal_nan=True)


def test_an_unsettled_summer_is_not_cached(tmp_path):
    item = dict(tile("A", 1500, 4000, 4), platform="S2B", acquired="20260815T000000",
                cloud=1.0, epsg=32611)
    read, _ = reader_for(item)
    landuse.summer_composite(AREA, (0, 0, 1, 1), 2026, str(tmp_path), reader=read,
                             searcher=lambda b, y: [item], today=date(2026, 9, 1))
    assert os.listdir(tmp_path) == []


def test_summers_start_with_july():
    assert landuse.summers(date(2026, 6, 30), 3) == [2023, 2024, 2025]
    assert landuse.summers(date(2026, 7, 1), 3) == [2024, 2025, 2026]


# --------------------------------------------------------------- parcel record
def comps(ndvi_by_year, blue=0.08):
    """Uniform composites over the test area: {year: ndvi or None (no data)}."""
    g = grid()
    shape = (g["height"], g["width"])
    out = []
    for year, v in ndvi_by_year.items():
        out.append({"year": year, "grid": g,
                    "ndvi": np.full(shape, np.nan if v is None else v, "float32"),
                    "blue": np.full(shape, np.nan if v is None else blue, "float32")})
    return out


def test_a_field_that_stopped_being_farmed_is_lapsed_with_an_idle_block():
    h = landuse.parcel_history(PARCEL, comps({2019: .6, 2020: .6, 2021: .55, 2022: None,
                                              2023: .5, 2024: .45, 2025: .15, 2026: .2}), 2.0)
    assert h["status"] == "lapsed"
    assert h["history"][2022] is None and h["history"][2019] == 100.0
    assert h["green_recent"] == 0.0 and h["green_peak"] == 100.0
    assert h["largest_idle_acres"] == pytest.approx(9.88, abs=0.6)


def test_a_sparse_vineyard_between_the_thresholds_is_farmed_not_idle():
    h = landuse.parcel_history(PARCEL, comps({y: .31 for y in (2020, 2021, 2023, 2024, 2025,
                                                               2026)}), 2.0)
    assert h["status"] == "green" and h["largest_idle_acres"] == 0.0


def test_roofs_and_plastic_are_built_never_idle():
    h = landuse.parcel_history(PARCEL, comps({y: .08 for y in (2020, 2021, 2023, 2024, 2025,
                                                               2026)}, blue=0.2), 2.0)
    assert h["status"] == "built" and h["idle_acres"] == 0.0 and h["bright_pct"] == 100.0


def test_never_green_land_is_dry():
    h = landuse.parcel_history(PARCEL, comps({y: .18 for y in (2020, 2021, 2023, 2024, 2025,
                                                               2026)}), 2.0)
    assert h["status"] == "dry"


def test_too_few_clear_summers_is_unknown():
    h = landuse.parcel_history(PARCEL, comps({2025: .6, 2026: .6, 2022: None}), 2.0)
    assert h["status"] == "unknown"


def test_a_parcel_outside_the_grid_is_unknown_not_an_error():
    far = box(1500000.0, 500000.0, 1500100.0, 500100.0)
    assert landuse.parcel_history(far, comps({2025: .6}), 2.0)["status"] == "unknown"


@pytest.mark.parametrize("history, block, bright, status", [
    ({2019: 90, 2020: 88, 2021: 85, 2023: 80, 2025: 10, 2026: 12}, 3.0, 0, "lapsed"),
    ({2019: 90, 2020: 88, 2021: 85, 2023: 80, 2025: 10, 2026: 12}, 1.0, 0, "minor"),
    ({2019: 60, 2020: 55, 2021: 58, 2023: 60, 2025: 55, 2026: 57}, 4.0, 0, "partial"),
    ({2019: 92, 2020: 95, 2021: 93, 2023: 94, 2025: 90, 2026: 91}, 0.5, 0, "green"),
    ({2019: 3, 2020: 2, 2021: 4, 2023: 5, 2025: 2, 2026: 3}, 6.0, 0, "dry"),
    ({2019: 3, 2020: 2, 2021: 4, 2023: 5, 2025: 2, 2026: 3}, 1.0, 0, "minor"),
    ({2019: 20, 2020: 15, 2021: 18, 2023: 20, 2025: 5, 2026: 6}, 5.0, 0, "dry"),
    ({2019: 90, 2020: 88, 2021: 85, 2023: 50, 2025: 20, 2026: 25}, 0.1, 60, "built"),
    ({2019: 90, 2020: 90, 2021: 90, 2023: 90, 2025: 90, 2026: 90}, 0.1, 60, "green"),
    ({2025: 90, 2026: 10}, 5.0, 0, "unknown"),
])
def test_classification_rules(history, block, bright, status):
    assert landuse.classify(history, block, 2.0, bright) == status
