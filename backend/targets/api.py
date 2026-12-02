"""The tracker's page and API, under /targets/ on the analysis server.

Everything here needs a personal sign-in token (auth.py) except the page itself, which holds
no data. Responses are never cached. The website's /lidar-api rewrite forwards only /api/* and
/output/*, so none of this is reachable through hbvineyards.com.
"""
import csv
import io
import logging
import os
import re
import threading

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import jobs
from ..pipeline import net, zonal
from ..pipeline import parcel as parcels
from . import areas, auth, letters, scan
from .frost import FrostTrickle
from .store import CATEGORIES, STAGES, WATER, Store, StoreError

log = logging.getLogger("vta.targets.api")

PID_PATTERN = r"^\d{3}-\d{3}-\d{3}$"
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline' https://unpkg.com; "
        "style-src 'self' 'unsafe-inline' https://unpkg.com; "
        "img-src 'self' data: https://server.arcgisonline.com; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"),
}
EXPORT_COLUMNS = ("pid", "stage", "category", "owner_name", "owner_mailing_address",
                  "owner_source", "area", "acres", "alr_pct", "land_status",
                  "largest_idle_acres", "frost_score", "frost_safe_acres", "largest_safe_acres",
                  "confidence", "assigned_to", "next_action", "next_action_date", "lat", "lon")
ATTRIBUTION = ("Contains modified Copernicus Sentinel data. Parcels: ParcelMap BC (LTSA). "
               "ALR: Agricultural Land Commission. Both under the Open Government Licence - "
               "British Columbia. Imagery: Esri World Imagery.")


class TargetPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stage: str | None = None
    category: str | None = None
    label: str | None = None
    assigned_to: str | None = None
    next_action: str | None = None
    next_action_date: str | None = None
    water: str | None = None
    owner_name: str | None = None
    owner_mailing_address: str | None = None
    owner_source: str | None = None
    notes: str | None = None


class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str = Field(max_length=20)
    detail: str | None = Field(None, max_length=2000)


class TargetIn(BaseModel):
    """A parcel added by hand: a PID, an address, or a point on the map."""
    model_config = ConfigDict(extra="forbid")
    pid: str | None = Field(None, max_length=20)
    address: str | None = Field(None, max_length=200)
    town: str | None = Field(None, max_length=80)
    lat: float | None = Field(None, ge=48.0, le=51.0)
    lon: float | None = Field(None, ge=-121.0, le=-118.0)
    category: str = Field("idle", max_length=20)


class ScanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    area: str = Field(max_length=40)


def _cell(v):
    """A CSV cell a spreadsheet will not run as a formula."""
    if v is None:
        return ""
    s = str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


class TargetsService:
    """The tracker inside the API process. Nothing touches the disk until the first request
    or start(), so importing backend.app (as the tests do) creates no files."""

    def __init__(self, data_dir, frontend_dir, parcel_jobs, *, trickle_interval_s=60):
        self.data_dir = data_dir
        self.dir = os.path.join(data_dir, "targets")
        self.cache_dir = os.path.join(self.dir, "cache")
        self.page = os.path.join(frontend_dir, "targets.html")
        self.parcel_jobs = parcel_jobs
        self.trickle_interval_s = trickle_interval_s
        self._store = None
        self._trickle = None
        self._lock = threading.Lock()
        self.router = self._routes()

    @property
    def store(self):
        with self._lock:
            if self._store is None:
                self._store = Store(self.data_dir)
            return self._store

    @property
    def trickle(self):
        if self._trickle is None:
            self._trickle = FrostTrickle(self.store, self.parcel_jobs, zonal.MODEL_VERSION,
                                         self.trickle_interval_s)
        return self._trickle

    def start(self):
        self.store.interrupted_scans()
        self.trickle.start()

    def stop(self):
        if self._trickle is not None:
            self._trickle.stop()

    # ----------------------------------------------------------------- scans
    def start_scan(self, area_key, user):
        if area_key not in areas.AREAS:
            raise StoreError(f"unknown area {area_key!r}")
        key, name, box = areas.resolve(area_key)
        scan_id = self.store.start_scan(key, name, box, user)
        threading.Thread(target=self._scan, args=(scan_id, key), name=f"targets-scan-{scan_id}",
                         daemon=True).start()
        return scan_id

    def _scan(self, scan_id, key):
        try:
            result = scan.scan_area(
                key, cache_dir=self.cache_dir, heavy=jobs.HEAVY,
                progress=lambda step, detail=None: self.store.update_scan(scan_id, step,
                                                                          detail))
            result["counts"]["new_targets"] = self.store.save_scan(scan_id, result)
            self.store.finish_scan(scan_id, result)
        except Exception as exc:                        # recorded, never fatal
            log.exception("scan %s failed", scan_id)
            self.store.finish_scan(scan_id, error=f"{type(exc).__name__}: {exc}")

    # ---------------------------------------------------------------- routes
    def _routes(self):
        r = APIRouter()
        folder = self.dir

        def user(response: Response, authorization: str | None = Header(None)):
            response.headers["Cache-Control"] = "no-store"
            if not auth.has_users(folder):
                raise HTTPException(503, "the tracker has no users yet: on the server run "
                                         "python -m backend.targets user add NAME")
            scheme, _, token = (authorization or "").partition(" ")
            if scheme.lower() != "bearer" or not token.strip():
                raise HTTPException(401, "sign in with your link",
                                    headers={"WWW-Authenticate": "Bearer"})
            name = auth.user_for(folder, token.strip())
            if name is None:
                raise HTTPException(403, "this sign-in link is not valid (any more)")
            return name

        def found(pid):
            t = self.store.target(pid)
            if t is None:
                raise HTTPException(404, "no such target")
            return t

        @r.get("/targets", include_in_schema=False)
        def page_redirect():
            return RedirectResponse("/targets/")

        @r.get("/targets/", include_in_schema=False)
        def page():
            return FileResponse(self.page, media_type="text/html", headers=PAGE_HEADERS)

        @r.get("/targets/api/me")
        def me(name: str = Depends(user)):
            return {"user": name, "areas": areas.public(), "stages": STAGES,
                    "categories": CATEGORIES, "water": WATER,
                    "scale": self.store.ours_scale(), "frost": self.store.frost_counts(),
                    "model_version": zonal.MODEL_VERSION, "attribution": ATTRIBUTION}

        @r.get("/targets/api/targets")
        def list_targets(include_ours: bool = False, name: str = Depends(user)):
            return {"targets": self.store.targets(include_hidden=include_ours)}

        @r.get("/targets/api/targets/{pid}")
        def detail(pid: str, name: str = Depends(user)):
            _check_pid(pid)
            return found(pid)

        @r.patch("/targets/api/targets/{pid}")
        def update(pid: str, body: TargetPatch, name: str = Depends(user)):
            _check_pid(pid)
            found(pid)
            try:
                changed = self.store.update_target(pid, body.model_dump(exclude_unset=True),
                                                   name)
            except StoreError as exc:
                raise HTTPException(400, str(exc))
            return {"changed": changed, "target": found(pid)}

        @r.post("/targets/api/targets/{pid}/events", status_code=201)
        def event(pid: str, body: EventIn, name: str = Depends(user)):
            _check_pid(pid)
            found(pid)
            try:
                self.store.log_event(pid, body.kind, body.detail, name)
            except StoreError as exc:
                raise HTTPException(400, str(exc))
            return found(pid)

        @r.post("/targets/api/targets/{pid}/rescore", status_code=202)
        def rescore(pid: str, name: str = Depends(user)):
            _check_pid(pid)
            found(pid)
            self.store.request_rescore(pid, name)
            return {"queued": True}

        @r.get("/targets/api/targets/{pid}/letter")
        def letter(pid: str, name: str = Depends(user)):
            _check_pid(pid)
            t = found(pid)
            try:
                return letters.render(folder, t, self.store.ours_scale(), name)
            except letters.LetterError as exc:
                raise HTTPException(409, str(exc))

        @r.post("/targets/api/targets", status_code=201)
        def add(body: TargetIn, name: str = Depends(user)):
            if body.category not in CATEGORIES:
                raise HTTPException(400, f"unknown category {body.category!r}")
            req = {k: v for k, v in body.model_dump().items()
                   if k in ("pid", "address", "town", "lat", "lon") and v is not None}
            if not req:
                raise HTTPException(400, "give a PID, an address or a point")
            try:
                res = parcels.resolve(req)
            except ValueError as exc:
                raise HTTPException(400, str(exc))
            except (net.NetError, parcels.ResolveError) as exc:
                raise HTTPException(502, f"parcel lookup failed: {exc}")
            if res["status"] != "resolved" or not res.get("pid"):
                return _needs_choice(res)
            p = {"pid": res["pid"], "geometry": res["geometry_3005"],
                 "acres": res["area_acres"], "owner_type": res.get("owner_type"),
                 "parcel_class": res.get("parcel_class")}
            try:
                alr = scan.alr_geometry(res["geometry_3005"].bounds)
                p["alr_pct"] = scan.alr_pct(res["geometry_3005"], alr)
            except (net.NetError, scan.ScanError):
                p["alr_pct"] = None
            try:
                self.store.add_target(p, body.category, name)
            except StoreError as exc:
                raise HTTPException(400, str(exc))
            return found(res["pid"])

        @r.get("/targets/api/scans")
        def scans(name: str = Depends(user)):
            return {"scans": self.store.scans(), "areas": areas.public()}

        @r.post("/targets/api/scans", status_code=202)
        def start(body: ScanIn, name: str = Depends(user)):
            try:
                return {"scan_id": self.start_scan(body.area, name)}
            except StoreError as exc:
                raise HTTPException(409 if "running" in str(exc) else 400, str(exc))

        @r.get("/targets/api/export.csv")
        def export(stage: str | None = None, name: str = Depends(user)):
            stages = [s for s in (stage or "").split(",") if s]
            bad = [s for s in stages if s not in STAGES]
            if bad:
                raise HTTPException(400, f"unknown stage {bad[0]!r}")
            out = io.StringIO()
            w = csv.writer(out)
            w.writerow(EXPORT_COLUMNS)
            for row in self.store.export_rows(stages):
                w.writerow([_cell(row.get(k)) for k in EXPORT_COLUMNS])
            return Response(out.getvalue(), media_type="text/csv; charset=utf-8", headers={
                "Content-Disposition": 'attachment; filename="land-targets.csv"',
                "Cache-Control": "no-store"})

        return r


def _check_pid(pid):
    if not re.fullmatch(PID_PATTERN, pid or ""):
        raise HTTPException(404, "no such target")


def _needs_choice(res):
    cands = [{"index": c["index"], "pid": c.get("pid"), "acres": c.get("acres"),
              "distance_m": c.get("distance_m"), "parcel_class": c.get("parcel_class")}
             for c in res.get("candidates") or [] if c.get("pid")]
    raise HTTPException(409, {"message": "pick the parcel you mean",
                              "reasons": res.get("reasons") or [], "candidates": cands})
