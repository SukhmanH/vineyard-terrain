"""Named scan areas: lon/lat boxes over the valley floor and benches.

The defaults follow the Hermes listing areas (config/settings.yaml, listings.areas). Every box
sits inside the parcel path's service area (parcel.SOUTHERN_INTERIOR) and under
MAX_AREA_KM2, so one scan's Sentinel-2 composite stays small enough for the API host.
"""
from rasterio.warp import transform_bounds

from ..pipeline import parcel

MAX_AREA_KM2 = 450.0

# key: (display name, (west, south, east, north) in degrees)
AREAS = {
    "oliver": ("Oliver", (-119.62, 49.10, -119.48, 49.27)),
    "osoyoos": ("Osoyoos", (-119.55, 49.00, -119.38, 49.10)),
    "okanagan-falls": ("Okanagan Falls & Kaleden", (-119.65, 49.27, -119.52, 49.42)),
    "penticton": ("Penticton", (-119.68, 49.42, -119.53, 49.53)),
    "naramata": ("Naramata", (-119.63, 49.50, -119.53, 49.64)),
    "summerland": ("Summerland", (-119.76, 49.54, -119.63, 49.66)),
    "keremeos": ("Keremeos & Cawston", (-119.92, 49.12, -119.68, 49.25)),
}

# The core vineyard belt (Hermes listings.top_areas): scored first.
TOP_AREAS = ("oliver", "osoyoos", "penticton", "naramata")


class AreaError(ValueError):
    pass


def bounds_3005(bbox):
    """(west, south, east, north) degrees -> EPSG:3005 bounds."""
    return transform_bounds("EPSG:4326", "EPSG:3005", *bbox, densify_pts=21)


def area_km2(bbox):
    x0, y0, x1, y1 = bounds_3005(bbox)
    return (x1 - x0) * (y1 - y0) / 1e6


def check_bbox(bbox):
    """A box the scan may cover: inside the service area and not too big. Returns it as a
    tuple of floats."""
    try:
        w, s, e, n = (float(v) for v in bbox)
    except (TypeError, ValueError):
        raise AreaError("a box is four numbers: west,south,east,north")
    if not (w < e and s < n):
        raise AreaError("west must be below east and south below north")
    sw, ss, se, sn = parcel.SOUTHERN_INTERIOR
    if w < sw or s < ss or e > se or n > sn:
        raise AreaError("the box is outside the area this service covers")
    if area_km2((w, s, e, n)) > MAX_AREA_KM2:
        raise AreaError(f"the box is over {MAX_AREA_KM2:g} km²; scan it in parts")
    return (w, s, e, n)


def resolve(key=None, bbox=None):
    """(key, display name, bbox) for a named area or a custom box."""
    if key:
        if key not in AREAS:
            raise AreaError(f"unknown area {key!r}; known: {', '.join(AREAS)}")
        name, box = AREAS[key]
        return key, name, check_bbox(box)
    if bbox is None:
        raise AreaError("an area key or a box is needed")
    box = check_bbox(bbox)
    return "custom", "Custom box " + ",".join(f"{v:.3f}" for v in box), box


def area_of(lon, lat):
    """The first named area whose box holds the point, or "other"."""
    for key, (_, (w, s, e, n)) in AREAS.items():
        if w <= lon <= e and s <= lat <= n:
            return key
    return "other"


def public():
    return [{"key": k, "name": name, "bbox": list(box), "top": k in TOP_AREAS,
             "km2": round(area_km2(box))} for k, (name, box) in AREAS.items()]
