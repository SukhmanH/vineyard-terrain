"""The tracker's page and API (backend/targets/api.py) and the frost trickle (frost.py).

Requests go through the real FastAPI routing with a small ASGI caller (the repo has no httpx,
so no TestClient), which also checks status codes and headers. Parcel lookups and scans are
replaced by fakes; nothing touches the network.
"""
import asyncio
import json
import os
import threading
import time

import pytest
from fastapi import FastAPI
from shapely.geometry import box

from backend import jobs
from backend.pipeline import parcel
from backend.targets import api as targets_api
from backend.targets import auth, scan
from backend.targets.frost import FrostTrickle
from backend.targets.store import Store

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND = os.path.join(ROOT, "frontend")
X, Y = 1470000.0, 485000.0


class FakeJobs:
    """The parcel-job queue as the trickle sees it."""

    def __init__(self):
        self.submitted, self.status, self.busy = [], {}, False

    def idle(self):
        return not self.busy and not any(s.get("status") not in ("done", "failed",
                                                                  "needs_confirmation")
                                         for s in self.status.values())

    def submit(self, request):
        job_id = f"{len(self.submitted):032x}"
        self.submitted.append(request)
        self.status[job_id] = {"status": "queued", "request": request}
        return job_id

    def read_status(self, job_id):
        return self.status.get(job_id)


def call(app, method, path, token=None, body=None):
    headers = [(b"host", b"vineyard.example")]
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    data = b""
    if body is not None:
        data = json.dumps(body).encode()
        headers.append((b"content-type", b"application/json"))
    path_, _, query = path.partition("?")
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": method, "scheme": "https", "path": path_, "raw_path": path_.encode(),
             "query_string": query.encode(), "headers": headers, "root_path": "",
             "client": ("127.0.0.1", 50000), "server": ("vineyard.example", 443)}
    sent, out = [False], []

    async def receive():
        if not sent[0]:
            sent[0] = True
            return {"type": "http.request", "body": data, "more_body": False}
        await asyncio.sleep(3600)

    async def send(message):
        out.append(message)
    asyncio.run(app(scope, receive, send))
    start = next(m for m in out if m["type"] == "http.response.start")
    raw = b"".join(m.get("body", b"") for m in out if m["type"] == "http.response.body")
    hdrs = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    payload = json.loads(raw) if hdrs.get("content-type", "").startswith("application/json") \
        else raw.decode()
    return start["status"], hdrs, payload


@pytest.fixture
def svc(tmp_path):
    service = targets_api.TargetsService(str(tmp_path), FRONTEND, FakeJobs())
    app = FastAPI()
    app.include_router(service.router)
    service.app = app
    return service


def seed(service, status="lapsed", pid="000-000-001", i=0):
    s = service.store
    sid = s.start_scan("oliver", "Oliver", (-119.6, 49.1, -119.5, 49.2), "test")
    g = box(X + i * 300, Y, X + i * 300 + 150, Y + 150)
    s.save_scan(sid, {"area": "oliver", "candidates": [{
        "pid": pid, "geometry": g, "acres": 5.56, "owner_type": "Private",
        "parcel_class": "Subdivision", "alr_pct": 100.0, "landuse": {
            "status": status, "history": {2019: 90.0, 2026: 5.0}, "clear": {},
            "green_recent": 5.0, "green_peak": 90.0, "idle_acres": 5.0,
            "largest_idle_acres": 5.0, "bright_pct": 0.0}}]})
    s.finish_scan(sid, {})


def signed_in(service, name="Sukhman"):
    return auth.add_user(service.dir, name)


def test_importing_the_app_creates_no_files(tmp_path):
    targets_api.TargetsService(str(tmp_path), FRONTEND, FakeJobs())
    assert os.listdir(tmp_path) == []


def test_the_page_holds_no_data_and_forbids_framing_and_caching(svc):
    status, headers, body = call(svc.app, "GET", "/targets/")
    assert status == 200 and "Land targets" in body
    assert headers["cache-control"] == "no-store"
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert call(svc.app, "GET", "/targets")[0] in (302, 307)


def test_sign_in_is_required_and_checked(svc):
    assert call(svc.app, "GET", "/targets/api/me")[0] == 503          # no users yet
    token = signed_in(svc)
    assert call(svc.app, "GET", "/targets/api/me")[0] == 401
    assert call(svc.app, "GET", "/targets/api/me", token="nope" * 10)[0] == 403
    status, headers, body = call(svc.app, "GET", "/targets/api/me", token=token)
    assert status == 200 and body["user"] == "Sukhman"
    assert headers["cache-control"] == "no-store"
    assert auth.remove_user(svc.dir, "Sukhman")
    assert call(svc.app, "GET", "/targets/api/me", token=token)[0] in (403, 503)


def test_tokens_are_stored_only_as_hashes(svc):
    token = signed_in(svc)
    with open(os.path.join(svc.dir, auth.USERS_FILE), encoding="utf-8") as f:
        raw = f.read()
    assert token not in raw
    assert oct(os.stat(os.path.join(svc.dir, auth.USERS_FILE)).st_mode & 0o777) == "0o600"
    assert auth.sign_in_link("https://box.example/", token) == \
        f"https://box.example/targets/#t={token}"


def test_list_edit_and_history_record_who(svc):
    token = signed_in(svc, "Harjit")
    seed(svc)
    status, _, body = call(svc.app, "GET", "/targets/api/targets", token=token)
    assert status == 200 and [t["pid"] for t in body["targets"]] == ["000-000-001"]
    status, _, body = call(svc.app, "PATCH", "/targets/api/targets/000-000-001", token=token,
                           body={"stage": "title_pulled", "owner_name": "Jane"})
    assert status == 200 and sorted(body["changed"]) == ["owner_name", "stage"]
    assert body["target"]["events"][0]["by"] == "Harjit"
    assert call(svc.app, "PATCH", "/targets/api/targets/000-000-001", token=token,
                body={"stage": "maybe"})[0] == 400
    assert call(svc.app, "PATCH", "/targets/api/targets/000-000-001", token=token,
                body={"owner_phone": "x"})[0] == 422
    assert call(svc.app, "GET", "/targets/api/targets/999-999-999", token=token)[0] == 404
    assert call(svc.app, "GET", "/targets/api/targets/..%2Fx", token=token)[0] == 404


def test_the_export_is_safe_to_open_in_a_spreadsheet(svc):
    token = signed_in(svc)
    seed(svc)
    call(svc.app, "PATCH", "/targets/api/targets/000-000-001", token=token,
         body={"owner_name": "=HYPERLINK(\"http://x\")", "owner_mailing_address": "+1 Main"})
    status, headers, body = call(svc.app, "GET", "/targets/api/export.csv", token=token)
    assert status == 200 and headers["content-disposition"].startswith("attachment")
    assert "'=HYPERLINK" in body and "'+1 Main" in body
    assert call(svc.app, "GET", "/targets/api/export.csv?stage=nope", token=token)[0] == 400


def test_letters_compare_terrain_and_never_promise(svc):
    token = signed_in(svc)
    seed(svc)
    seed(svc, "green", "000-000-009", 3)
    s = svc.store
    s.update_target("000-000-009", {"stage": "ours", "label": "Naramata"}, "x")
    for pid, score in (("000-000-009", 71.0), ("000-000-001", 73.0)):
        s.frost_submitted(pid, "d" * 32)
        s.frost_result(pid, "done", {"model_version": "v2+z1", "frost_score": score,
                                     "frost_safe_acres": 4.2,
                                     "largest_contiguous_safe_acres": 3.1})
    call(svc.app, "PATCH", "/targets/api/targets/000-000-001", token=token,
         body={"owner_name": "Jane Example", "owner_mailing_address": "1 Main St\nOliver BC"})
    status, _, body = call(svc.app, "GET", "/targets/api/targets/000-000-001/letter",
                           token=token)
    assert status == 200 and body["warnings"] == []
    text = body["text"]
    assert "Dear Jane Example," in text and "PID 000-000-001" in text
    assert "at our own cost" in text and "4.2 acres" in text
    assert "higher above the cold air than any of the vineyards we farm" in text
    assert "not a promise against frost" in text
    assert "frost-free" not in text.lower() and "frost free" not in text.lower()
    call(svc.app, "PATCH", "/targets/api/targets/000-000-001", token=token,
         body={"stage": "do_not_contact"})
    assert call(svc.app, "GET", "/targets/api/targets/000-000-001/letter",
                token=token)[0] == 409


def test_an_edited_template_wins_and_cannot_reach_into_the_program(svc):
    token = signed_in(svc)
    seed(svc)
    os.makedirs(os.path.join(svc.dir, "templates"), exist_ok=True)
    with open(os.path.join(svc.dir, "templates", "idle.txt"), "w", encoding="utf-8") as f:
        f.write("Hello {owner_name}, PID {pid}. {sender.__class__} {nope}")
    _, _, body = call(svc.app, "GET", "/targets/api/targets/000-000-001/letter", token=token)
    assert body["template"] == "custom"
    assert body["text"].startswith("Hello landowner, PID 000-000-001. {sender.__class__} {nope}")


def test_adding_a_parcel_by_pid_and_choosing_among_candidates(svc, monkeypatch):
    token = signed_in(svc)
    g = box(X, Y, X + 150, Y + 150)

    def resolve(req):
        if req.get("pid"):
            return {"status": "resolved", "pid": "011-222-333", "geometry_3005": g,
                    "area_acres": 5.56, "owner_type": "Private", "parcel_class": "Subdivision"}
        return {"status": "needs_confirmation", "reasons": ["2 parcels overlap"],
                "candidates": [{"index": 1, "pid": "011-222-333", "acres": 5.56,
                                "distance_m": 0.0, "parcel_class": "Subdivision"}]}
    monkeypatch.setattr(parcel, "resolve", resolve)
    monkeypatch.setattr(scan, "alr_geometry", lambda bounds: box(*bounds))
    status, _, body = call(svc.app, "POST", "/targets/api/targets", token=token,
                           body={"lat": 49.2, "lon": -119.55})
    assert status == 409 and body["detail"]["candidates"][0]["pid"] == "011-222-333"
    status, _, body = call(svc.app, "POST", "/targets/api/targets", token=token,
                           body={"pid": "011222333", "category": "orchard"})
    assert status == 201 and body["category"] == "orchard" and body["alr_pct"] == 100.0
    assert body["events"][0]["by"] == "Sukhman"
    assert call(svc.app, "POST", "/targets/api/targets", token=token, body={})[0] == 400


def test_a_scan_runs_in_the_background_and_is_recorded(svc, monkeypatch):
    token = signed_in(svc)
    done = threading.Event()

    def fake_scan(key, cache_dir=None, heavy=None, progress=None, **kw):
        assert heavy is jobs.HEAVY
        progress("summer", 2025)
        g = box(X, Y, X + 150, Y + 150)
        done.set()
        return {"area": key, "counts": {"candidates": 1}, "summers": [], "thresholds": {},
                "candidates": [{"pid": "000-000-007", "geometry": g, "acres": 5.56,
                                "owner_type": "Private", "parcel_class": "Subdivision",
                                "alr_pct": 100.0, "landuse": {
                                    "status": "dry", "history": {}, "clear": {},
                                    "green_recent": 0.0, "green_peak": 0.0, "idle_acres": 5.0,
                                    "largest_idle_acres": 5.0, "bright_pct": 0.0}}]}
    monkeypatch.setattr(scan, "scan_area", fake_scan)
    assert call(svc.app, "POST", "/targets/api/scans", token=token,
                body={"area": "atlantis"})[0] == 400
    status, _, body = call(svc.app, "POST", "/targets/api/scans", token=token,
                           body={"area": "oliver"})
    assert status == 202
    assert done.wait(5)
    for _ in range(100):
        scans = call(svc.app, "GET", "/targets/api/scans", token=token)[2]["scans"]
        if scans[0]["status"] != "running":
            break
        time.sleep(0.05)
    assert scans[0]["status"] == "done" and scans[0]["counts"]["new_targets"] == 1
    assert [t["pid"] for t in svc.store.targets()] == ["000-000-007"]


def test_the_tracker_data_is_never_under_the_public_output_folder(tmp_path):
    from backend import app as server
    data = os.path.realpath(server.TARGETS.dir)
    output = os.path.realpath(server.OUTPUT)
    assert os.path.commonpath([data, output]) != output


# ------------------------------------------------------------------- the trickle
def test_the_trickle_waits_for_an_idle_queue_and_keeps_one_target_in_flight(tmp_path):
    s = Store(str(tmp_path))
    fake = FakeJobs()
    svc = targets_api.TargetsService(str(tmp_path), FRONTEND, fake)
    seed(svc, "lapsed", "000-000-001", 0)
    seed(svc, "dry", "000-000-002", 1)
    trickle = FrostTrickle(s, fake, "v2+z1")

    fake.busy = True                                   # a Hermes listing is running
    assert trickle.tick() is None and fake.submitted == []
    fake.busy = False
    assert trickle.tick() == "000-000-001"
    assert fake.submitted == [{"pid": "000-000-001", "ref": "target:000-000-001"}]
    assert trickle.tick() is None                      # one in flight: nothing more

    job_id = next(iter(fake.status))
    fake.status[job_id] = {"status": "done", "metrics": {
        "model_version": "v2+z1", "frost_score": 64.2, "frost_safe_acres": 3.3,
        "largest_contiguous_safe_acres": 2.9, "confidence": "high", "flags": []}}
    assert trickle.tick() == "000-000-002"
    t = s.target("000-000-001")
    assert (t["frost_status"], t["frost_score"], t["largest_safe_acres"]) == ("done", 64.2, 2.9)

    job2 = list(fake.status)[1]
    fake.status[job2] = {"status": "failed", "error": "no LidarBC coverage"}
    trickle.collect()
    assert s.target("000-000-002")["frost_error"] == "no LidarBC coverage"
    assert trickle.tick() is None                      # failures are not retried on their own


def test_a_full_queue_is_not_an_error(tmp_path):
    s = Store(str(tmp_path))

    class Full(FakeJobs):
        def submit(self, request):
            raise jobs.QueueFull("50 waiting")
    svc = targets_api.TargetsService(str(tmp_path), FRONTEND, Full())
    seed(svc)
    assert FrostTrickle(s, Full(), "v2+z1").tick() is None
    assert s.frost_in_flight() == []
