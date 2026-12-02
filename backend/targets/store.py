"""The tracker database: parcels the scans found, their summer record and frost scores, and
the outreach on each target.

One SQLite file at $VTA_DATA_DIR/targets/targets.db, in a folder only the service user can
open (mode 700, the file 600). It is never under output/ (served publicly) and never in git:
it holds landowner names and mailing addresses from land titles, and the family's notes.

Rules the database holds itself (triggers), so no code path can skip them:
  - target_events is append-only: who did what, and when, is never edited or deleted.
  - do not contact is permanent: a target that reaches it never leaves it.
  - targets are never deleted: a parcel nobody wants is parked with a stage.

Owner names, addresses and notes are only in the detail view and the export, never in the
list, and events record which fields changed, not their values.
"""
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from . import areas

STAGES = ("new", "shortlisted", "title_pulled", "letter_sent", "talking", "site_walk",
          "offer", "signed", "not_interested", "do_not_contact", "ours")
NO_CONTACT = ("do_not_contact", "ours")        # never in letters or exports
HIDDEN = ("ours",)                              # listed only when asked for
BEFORE_LETTER = ("new", "shortlisted", "title_pulled")
CATEGORIES = ("idle", "orchard", "vineyard", "other")
WATER = ("unknown", "district", "licence", "well", "none")
USER_EVENTS = ("note", "letter", "call", "visit", "reply")
# A scan makes a target of these land-use statuses; built and minor parcels are only recorded.
CATEGORY_FOR_STATUS = {"lapsed": "idle", "partial": "idle", "dry": "idle",
                       "unknown": "idle", "green": "vineyard"}
ORCHARD_CANOPY_PCT = 30.0     # a green parcel with this much canopy over 3 m is an orchard
EDITABLE = ("stage", "category", "label", "assigned_to", "next_action", "next_action_date",
            "water", "owner_name", "owner_mailing_address", "owner_source", "notes")
PERSONAL = ("owner_name", "owner_mailing_address", "owner_source", "notes")
LIMITS = {"label": 80, "assigned_to": 80, "next_action": 300, "owner_name": 200,
          "owner_mailing_address": 500, "owner_source": 200, "notes": 5000, "detail": 2000}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PID_RE = re.compile(r"^\d{3}-\d{3}-\d{3}$")
LAND_ORDER = {"lapsed": 0, "partial": 1, "dry": 2, "unknown": 5}
CATEGORY_ORDER = {"idle": 0, "orchard": 3, "vineyard": 4, "other": 6}

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  area TEXT NOT NULL, name TEXT, bbox TEXT,
  started_at TEXT NOT NULL, started_by TEXT NOT NULL, finished_at TEXT,
  status TEXT NOT NULL,                     -- running | done | failed
  step TEXT, detail TEXT, counts TEXT, summers TEXT, thresholds TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS parcels (
  pid TEXT PRIMARY KEY,
  area TEXT, municipality TEXT, plan TEXT, parcel_class TEXT, owner_type TEXT,
  acres REAL, alr_pct REAL, lat REAL, lon REAL,
  geometry TEXT,                            -- GeoJSON, WGS84
  first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, last_scan_id INTEGER
);
CREATE TABLE IF NOT EXISTS landuse (
  pid TEXT PRIMARY KEY REFERENCES parcels(pid),
  status TEXT NOT NULL, history TEXT, clear TEXT,
  green_recent REAL, green_peak REAL, idle_acres REAL, largest_idle_acres REAL,
  bright_pct REAL, scan_id INTEGER, computed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS frost (
  pid TEXT PRIMARY KEY REFERENCES parcels(pid),
  status TEXT NOT NULL,                     -- submitted | done | failed | needs_confirmation | rescore
  job_id TEXT, model_version TEXT, submitted_at TEXT, finished_at TEXT, error TEXT,
  frost_score REAL, frost_safe_acres REAL, largest_safe_acres REAL, plantable_acres REAL,
  scorable_acres REAL, pct_high_risk REAL, canopy_acres REAL, confidence TEXT, flags TEXT
);
CREATE TABLE IF NOT EXISTS targets (
  pid TEXT PRIMARY KEY REFERENCES parcels(pid),
  category TEXT NOT NULL, category_source TEXT NOT NULL,   -- scan | canopy | owner
  stage TEXT NOT NULL DEFAULT 'new', label TEXT,
  assigned_to TEXT, next_action TEXT, next_action_date TEXT,
  water TEXT NOT NULL DEFAULT 'unknown',
  owner_name TEXT, owner_mailing_address TEXT, owner_source TEXT, notes TEXT,
  created_at TEXT NOT NULL, created_by TEXT NOT NULL,
  updated_at TEXT NOT NULL, updated_by TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS target_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  pid TEXT NOT NULL REFERENCES targets(pid),
  at TEXT NOT NULL, by TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_target_events_pid ON target_events (pid, id);
CREATE TRIGGER IF NOT EXISTS target_events_no_update BEFORE UPDATE ON target_events
BEGIN SELECT RAISE(ABORT, 'target_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS target_events_no_delete BEFORE DELETE ON target_events
BEGIN SELECT RAISE(ABORT, 'target_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS do_not_contact_is_permanent BEFORE UPDATE OF stage ON targets
WHEN OLD.stage = 'do_not_contact' AND NEW.stage <> 'do_not_contact'
BEGIN SELECT RAISE(ABORT, 'do not contact is permanent'); END;
CREATE TRIGGER IF NOT EXISTS targets_never_deleted BEFORE DELETE ON targets
BEGIN SELECT RAISE(ABORT, 'targets are never deleted; park one with a stage'); END;
"""

LIST_COLUMNS = """
  t.pid, t.category, t.category_source, t.stage, t.label, t.assigned_to, t.next_action,
  t.next_action_date, t.water, t.updated_at, t.updated_by,
  p.area, p.municipality, p.acres, p.alr_pct, p.lat, p.lon,
  l.status AS land_status, l.history, l.green_recent, l.green_peak, l.idle_acres,
  l.largest_idle_acres, l.bright_pct,
  f.status AS frost_status, f.job_id, f.model_version, f.frost_score, f.frost_safe_acres,
  f.largest_safe_acres, f.plantable_acres, f.scorable_acres, f.pct_high_risk,
  f.canopy_acres, f.confidence, f.flags, f.error AS frost_error
"""
FROM = """FROM targets t JOIN parcels p USING (pid) LEFT JOIN landuse l USING (pid)
          LEFT JOIN frost f USING (pid)"""


class StoreError(ValueError):
    """A change the tracker refuses (bad value, unknown target, a rule it holds)."""


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json(v):
    return None if v is None else json.dumps(v, separators=(",", ":"))


def _row(r, json_fields=("history", "flags", "counts", "summers", "thresholds", "bbox",
                         "clear")):
    d = dict(r)
    for k in json_fields:
        if d.get(k):
            d[k] = json.loads(d[k])
    return d


class Store:
    def __init__(self, data_dir):
        self.dir = os.path.join(data_dir, "targets")
        os.makedirs(self.dir, exist_ok=True)
        os.chmod(self.dir, 0o700)
        self.path = os.path.join(self.dir, "targets.db")
        if not os.path.exists(self.path):
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        os.chmod(self.path, 0o600)
        with self.connect() as c:
            c.executescript(SCHEMA)

    # --------------------------------------------------------- connections
    @contextmanager
    def connect(self):
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys = ON")
        try:
            yield c
        finally:
            c.close()

    @contextmanager
    def tx(self):
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
            except BaseException:
                c.execute("ROLLBACK")
                raise
            c.execute("COMMIT")

    @staticmethod
    def _event(c, pid, by, kind, detail=None, at=None):
        c.execute("INSERT INTO target_events (pid, at, by, kind, detail) VALUES (?,?,?,?,?)",
                  (pid, at or now_iso(), by, kind, detail))

    # --------------------------------------------------------------- scans
    def start_scan(self, area, name, bbox, user):
        with self.tx() as c:
            if c.execute("SELECT 1 FROM scans WHERE status = 'running'").fetchone():
                raise StoreError("a scan is already running")
            cur = c.execute("INSERT INTO scans (area, name, bbox, started_at, started_by, status,"
                            " step) VALUES (?,?,?,?,?, 'running', 'starting')",
                            (area, name, _json(list(bbox)), now_iso(), user))
            return cur.lastrowid

    def update_scan(self, scan_id, step, detail=None):
        with self.connect() as c:
            c.execute("UPDATE scans SET step = ?, detail = ? WHERE id = ?",
                      (step, None if detail is None else str(detail), scan_id))

    def finish_scan(self, scan_id, result=None, error=None):
        with self.connect() as c:
            c.execute("UPDATE scans SET status = ?, finished_at = ?, step = ?, counts = ?, "
                      "summers = ?, thresholds = ?, error = ? WHERE id = ?",
                      ("failed" if error else "done", now_iso(), "failed" if error else "done",
                       _json((result or {}).get("counts")), _json((result or {}).get("summers")),
                       _json((result or {}).get("thresholds")), error, scan_id))

    def interrupted_scans(self):
        """At start-up: a scan still 'running' was cut off by a restart."""
        with self.connect() as c:
            c.execute("UPDATE scans SET status = 'failed', step = 'failed', finished_at = ?, "
                      "error = 'interrupted by a restart; start it again' "
                      "WHERE status = 'running'", (now_iso(),))

    def scans(self, limit=20):
        with self.connect() as c:
            rows = c.execute("SELECT * FROM scans ORDER BY id DESC LIMIT ?", (limit,))
            return [_row(r) for r in rows]

    def save_scan(self, scan_id, result):
        """Record a scan's candidates: parcels, their summer record, and a target for each
        parcel that may be worth a letter. A target's stage, owner fields and notes are never
        touched by a scan; its category follows the scan only while the scan set it."""
        from ..pipeline import parcel as parcels   # shapely/rasterio only when scanning
        now = now_iso()
        made = 0
        with self.tx() as c:
            for p in result["candidates"]:
                pt = p["geometry"].representative_point()
                lon, lat = _lonlat(pt)
                area = (result["area"] if result["area"] in areas.AREAS
                        else areas.area_of(lon, lat))       # a custom box: name by location
                geom = parcels.to_wgs84(p["geometry"].simplify(1.0, preserve_topology=True))
                c.execute("""INSERT INTO parcels (pid, area, municipality, plan, parcel_class,
                    owner_type, acres, alr_pct, lat, lon, geometry, first_seen, last_seen,
                    last_scan_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT (pid) DO UPDATE SET area = excluded.area,
                    municipality = excluded.municipality, plan = excluded.plan,
                    parcel_class = excluded.parcel_class, owner_type = excluded.owner_type,
                    acres = excluded.acres, alr_pct = excluded.alr_pct, lat = excluded.lat,
                    lon = excluded.lon, geometry = excluded.geometry,
                    last_seen = excluded.last_seen, last_scan_id = excluded.last_scan_id""",
                          (p["pid"], area, p.get("municipality"), p.get("plan"),
                           p.get("parcel_class"), p.get("owner_type"), p["acres"],
                           p.get("alr_pct"), lat, lon, json.dumps(_round(geom)), now, now,
                           scan_id))
                lu = p["landuse"]
                c.execute("""INSERT INTO landuse (pid, status, history, clear, green_recent,
                    green_peak, idle_acres, largest_idle_acres, bright_pct, scan_id,
                    computed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT (pid) DO UPDATE SET status = excluded.status,
                    history = excluded.history, clear = excluded.clear,
                    green_recent = excluded.green_recent, green_peak = excluded.green_peak,
                    idle_acres = excluded.idle_acres,
                    largest_idle_acres = excluded.largest_idle_acres,
                    bright_pct = excluded.bright_pct, scan_id = excluded.scan_id,
                    computed_at = excluded.computed_at""",
                          (p["pid"], lu["status"], _json(lu["history"]), _json(lu["clear"]),
                           lu["green_recent"], lu["green_peak"], lu["idle_acres"],
                           lu["largest_idle_acres"], lu.get("bright_pct"), scan_id, now))
                category = CATEGORY_FOR_STATUS.get(lu["status"])
                if category is None:
                    continue
                t = c.execute("SELECT category, category_source FROM targets WHERE pid = ?",
                              (p["pid"],)).fetchone()
                if t is None:
                    c.execute("""INSERT INTO targets (pid, category, category_source, stage,
                        created_at, created_by, updated_at, updated_by)
                        VALUES (?,?, 'scan', 'new', ?, 'scan', ?, 'scan')""",
                              (p["pid"], category, now, now))
                    self._event(c, p["pid"], "scan", "created",
                                f"found by scan {scan_id} ({lu['status']})", now)
                    made += 1
                elif t["category_source"] == "scan" and t["category"] != category:
                    c.execute("UPDATE targets SET category = ?, updated_at = ?, "
                              "updated_by = 'scan' WHERE pid = ?", (category, now, p["pid"]))
                    self._event(c, p["pid"], "scan", "category",
                                f"{t['category']} → {category} (scan {scan_id})", now)
        return made

    # -------------------------------------------------------------- targets
    def targets(self, include_hidden=False):
        sql = f"SELECT {LIST_COLUMNS}, p.geometry {FROM}"
        if not include_hidden:
            sql += f" WHERE t.stage NOT IN ({','.join('?' * len(HIDDEN))})"
        with self.connect() as c:
            rows = c.execute(sql, () if include_hidden else HIDDEN).fetchall()
        return [_row(r, ("history", "flags", "geometry")) for r in rows]

    def target(self, pid):
        with self.connect() as c:
            r = c.execute(f"SELECT {LIST_COLUMNS}, p.geometry, p.plan, p.parcel_class, "
                          "p.owner_type, p.first_seen, p.last_seen, l.clear, l.computed_at, "
                          "f.submitted_at, f.finished_at, t.owner_name, "
                          "t.owner_mailing_address, t.owner_source, t.notes, t.created_at, "
                          f"t.created_by {FROM} WHERE t.pid = ?", (pid,)).fetchone()
            if r is None:
                return None
            events = c.execute("SELECT id, at, by, kind, detail FROM target_events "
                               "WHERE pid = ? ORDER BY id DESC", (pid,)).fetchall()
        d = _row(r, ("history", "flags", "geometry", "clear"))
        d["events"] = [dict(e) for e in events]
        return d

    def update_target(self, pid, changes, user):
        """Apply edits from the tracker. Returns the fields that changed."""
        unknown = set(changes) - set(EDITABLE)
        if unknown:
            raise StoreError(f"not editable: {', '.join(sorted(unknown))}")
        clean = {k: _clean(k, v) for k, v in changes.items()}
        now = now_iso()
        with self.tx() as c:
            old = c.execute("SELECT * FROM targets WHERE pid = ?", (pid,)).fetchone()
            if old is None:
                raise StoreError("no such target")
            changed = {k: v for k, v in clean.items() if old[k] != v}
            if not changed:
                return []
            if old["stage"] == "do_not_contact" and changed.get("stage") not in (None,
                                                                                "do_not_contact"):
                raise StoreError("do not contact is permanent")
            sets = dict(changed)
            if "category" in changed:
                sets["category_source"] = "owner"
            sets.update(updated_at=now, updated_by=user)
            try:
                c.execute(f"UPDATE targets SET {', '.join(f'{k} = ?' for k in sets)} "
                          "WHERE pid = ?", (*sets.values(), pid))
            except sqlite3.IntegrityError as exc:
                raise StoreError(str(exc)) from exc
            if "stage" in changed:
                self._event(c, pid, user, "stage", f"{old['stage']} → {changed['stage']}", now)
            if "category" in changed:
                self._event(c, pid, user, "category",
                            f"{old['category']} → {changed['category']}", now)
            rest = [k for k in changed if k not in ("stage", "category")]
            if rest:
                self._event(c, pid, user, "edit", "changed: " + ", ".join(rest), now)
            return list(changed)

    def log_event(self, pid, kind, detail, user):
        """A note or a contact. A letter moves a target that had none yet to letter_sent."""
        if kind not in USER_EVENTS:
            raise StoreError(f"unknown event kind {kind!r}")
        detail = _clean("detail", detail)
        now = now_iso()
        with self.tx() as c:
            t = c.execute("SELECT stage FROM targets WHERE pid = ?", (pid,)).fetchone()
            if t is None:
                raise StoreError("no such target")
            if kind in ("letter", "call", "visit") and t["stage"] in NO_CONTACT:
                raise StoreError(f"this target is {t['stage'].replace('_', ' ')}: no contact")
            self._event(c, pid, user, kind, detail, now)
            if kind == "letter" and t["stage"] in BEFORE_LETTER:
                c.execute("UPDATE targets SET stage = 'letter_sent', updated_at = ?, "
                          "updated_by = ? WHERE pid = ?", (now, user, pid))
                self._event(c, pid, user, "stage", f"{t['stage']} → letter_sent", now)

    def add_target(self, p, category, user, stage="new", label=None):
        """A parcel added by hand (PID, address or map click) or marked as ours. p is a
        resolved parcel: pid, geometry (EPSG:3005) and the ParcelMap BC fields."""
        from ..pipeline import parcel as parcels
        if category not in CATEGORIES:
            raise StoreError(f"unknown category {category!r}")
        if stage not in STAGES:
            raise StoreError(f"unknown stage {stage!r}")
        label = _clean("label", label)
        now = now_iso()
        pt = p["geometry"].representative_point()
        lon, lat = _lonlat(pt)
        area = areas.area_of(lon, lat)
        geom = parcels.to_wgs84(p["geometry"].simplify(1.0, preserve_topology=True))
        with self.tx() as c:
            c.execute("""INSERT INTO parcels (pid, area, municipality, plan, parcel_class,
                owner_type, acres, alr_pct, lat, lon, geometry, first_seen, last_seen)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (pid) DO NOTHING""",
                      (p["pid"], area, p.get("municipality"), p.get("plan"),
                       p.get("parcel_class"), p.get("owner_type"), p.get("acres"),
                       p.get("alr_pct"), lat, lon, json.dumps(_round(geom)), now, now))
            t = c.execute("SELECT stage FROM targets WHERE pid = ?", (p["pid"],)).fetchone()
            if t is None:
                c.execute("""INSERT INTO targets (pid, category, category_source, stage, label,
                    created_at, created_by, updated_at, updated_by)
                    VALUES (?,?, 'owner', ?,?,?,?,?,?)""",
                          (p["pid"], category, stage, label, now, user, now, user))
                self._event(c, p["pid"], user, "created", f"added by hand ({stage})", now)
                return True
            if stage != t["stage"] and t["stage"] != "do_not_contact":
                c.execute("UPDATE targets SET stage = ?, label = COALESCE(?, label), "
                          "updated_at = ?, updated_by = ? WHERE pid = ?",
                          (stage, label, now, user, p["pid"]))
                self._event(c, p["pid"], user, "stage", f"{t['stage']} → {stage}", now)
            return False

    def export_rows(self, stages=None):
        """Targets that may be contacted, with owner fields, for a mail merge."""
        sql = (f"SELECT {LIST_COLUMNS}, t.owner_name, t.owner_mailing_address, t.owner_source "
               f"{FROM} WHERE t.stage NOT IN ({','.join('?' * len(NO_CONTACT))})")
        args = list(NO_CONTACT)
        if stages:
            sql += f" AND t.stage IN ({','.join('?' * len(stages))})"
            args += list(stages)
        with self.connect() as c:
            rows = c.execute(sql + " ORDER BY t.stage, f.frost_score DESC", args).fetchall()
        return [dict(r) for r in rows]

    def ours_scale(self):
        """Our own parcels' frost scores, best first: the scale every other score is read
        against."""
        with self.connect() as c:
            rows = c.execute("SELECT t.pid, COALESCE(t.label, t.pid) AS name, f.frost_score "
                             "FROM targets t JOIN frost f USING (pid) WHERE t.stage = 'ours' "
                             "AND f.status = 'done' AND f.frost_score IS NOT NULL "
                             "ORDER BY f.frost_score DESC").fetchall()
        return [dict(r) for r in rows]

    # ---------------------------------------------------------------- frost
    def frost_next(self, model_version, top_areas=areas.TOP_AREAS):
        """The next parcel to score: ours first (they are the scale), then re-score
        requests, then lapsed, partial and dry land, orchards, vineyards; the core areas and
        the biggest idle blocks first. Parcels already scored with this model are skipped."""
        land = " ".join(f"WHEN '{k}' THEN {v}" for k, v in LAND_ORDER.items())
        cat = " ".join(f"WHEN '{k}' THEN {v}" for k, v in CATEGORY_ORDER.items())
        top = ",".join("?" * len(top_areas)) or "''"
        sql = f"""SELECT t.pid {FROM}
            WHERE t.stage NOT IN ('do_not_contact', 'not_interested')
              AND (f.pid IS NULL OR f.status = 'rescore'
                   OR (f.status = 'done' AND COALESCE(f.model_version, '') <> ?))
            ORDER BY CASE WHEN t.stage = 'ours' THEN 0 WHEN f.status = 'rescore' THEN 1
                          ELSE 2 END,
                     CASE WHEN t.category = 'idle' THEN CASE l.status {land} ELSE 4 END
                          ELSE CASE t.category {cat} ELSE 7 END END,
                     CASE WHEN p.area IN ({top}) THEN 0 ELSE 1 END,
                     COALESCE(l.largest_idle_acres, 0) DESC, p.acres DESC
            LIMIT 1"""
        with self.connect() as c:
            r = c.execute(sql, (model_version, *top_areas)).fetchone()
        return r["pid"] if r else None

    def frost_counts(self):
        with self.connect() as c:
            rows = c.execute("SELECT status, COUNT(*) AS n FROM frost GROUP BY status")
            out = {r["status"]: r["n"] for r in rows}
            out["unscored"] = c.execute(
                "SELECT COUNT(*) FROM targets t LEFT JOIN frost f USING (pid) "
                "WHERE f.pid IS NULL AND t.stage NOT IN ('do_not_contact', 'not_interested')"
            ).fetchone()[0]
        return out

    def frost_in_flight(self):
        with self.connect() as c:
            return [dict(r) for r in c.execute(
                "SELECT pid, job_id FROM frost WHERE status = 'submitted'")]

    def frost_submitted(self, pid, job_id):
        with self.connect() as c:
            c.execute("""INSERT INTO frost (pid, status, job_id, submitted_at)
                VALUES (?, 'submitted', ?, ?) ON CONFLICT (pid) DO UPDATE SET
                status = 'submitted', job_id = excluded.job_id,
                submitted_at = excluded.submitted_at, finished_at = NULL, error = NULL""",
                      (pid, job_id, now_iso()))

    def frost_result(self, pid, status, metrics=None, error=None):
        """Record a finished parcel job. A green parcel the scan called a vineyard becomes an
        orchard when the lidar shows trees over most of it."""
        m = metrics or {}
        now = now_iso()
        with self.tx() as c:
            c.execute("""UPDATE frost SET status = ?, finished_at = ?, error = ?,
                model_version = COALESCE(?, model_version), frost_score = ?,
                frost_safe_acres = ?, largest_safe_acres = ?, plantable_acres = ?,
                scorable_acres = ?, pct_high_risk = ?, canopy_acres = ?, confidence = ?,
                flags = ? WHERE pid = ?""",
                      (status, now, error, m.get("model_version"), m.get("frost_score"),
                       m.get("frost_safe_acres"), m.get("largest_contiguous_safe_acres"),
                       m.get("plantable_acres"), m.get("scorable_acres"),
                       m.get("pct_high_risk"), m.get("canopy_over_3m_acres"),
                       m.get("confidence"), _json(m.get("flags")), pid))
            if status != "done":
                return
            t = c.execute("SELECT t.category, t.category_source, l.status AS land FROM targets t "
                          "LEFT JOIN landuse l USING (pid) WHERE t.pid = ?", (pid,)).fetchone()
            canopy, scorable = m.get("canopy_over_3m_acres"), m.get("scorable_acres")
            if (t and t["category_source"] == "scan" and t["category"] == "vineyard"
                    and t["land"] == "green" and canopy and scorable
                    and 100.0 * canopy / scorable >= ORCHARD_CANOPY_PCT):
                c.execute("UPDATE targets SET category = 'orchard', category_source = 'canopy',"
                          " updated_at = ?, updated_by = 'frost' WHERE pid = ?", (now, pid))
                self._event(c, pid, "frost", "category",
                            f"vineyard → orchard (trees over 3 m on "
                            f"{100.0 * canopy / scorable:.0f}% of the land)", now)

    def request_rescore(self, pid, user):
        with self.tx() as c:
            if c.execute("SELECT 1 FROM targets WHERE pid = ?", (pid,)).fetchone() is None:
                raise StoreError("no such target")
            c.execute("""INSERT INTO frost (pid, status) VALUES (?, 'rescore')
                ON CONFLICT (pid) DO UPDATE SET status = 'rescore'
                WHERE frost.status <> 'submitted'""", (pid,))
            self._event(c, pid, user, "note", "frost score requested again")


# ------------------------------------------------------------------ helpers
def _lonlat(pt_3005):
    from rasterio.warp import transform
    xs, ys = transform("EPSG:3005", "EPSG:4326", [pt_3005.x], [pt_3005.y])
    return round(xs[0], 6), round(ys[0], 6)


def _round(geom, nd=6):
    def walk(c):
        return [walk(x) for x in c] if isinstance(c[0], (list, tuple)) else \
            [round(c[0], nd), round(c[1], nd)]
    return {"type": geom["type"], "coordinates": walk(geom["coordinates"])}


def _clean(field, value):
    """A tracker field as stored: trimmed text within its limit, or None for blank."""
    if value is None:
        if field in ("stage", "category", "water"):
            raise StoreError(f"{field} cannot be blank")
        return None
    if not isinstance(value, str):
        raise StoreError(f"{field} must be text")
    value = value.strip()
    if field in LIMITS and len(value) > LIMITS[field]:
        raise StoreError(f"{field} is over {LIMITS[field]} characters")
    if not value:
        if field in ("stage", "category", "water"):
            raise StoreError(f"{field} cannot be blank")
        return None
    if field == "stage" and value not in STAGES:
        raise StoreError(f"unknown stage {value!r}")
    if field == "category" and value not in CATEGORIES:
        raise StoreError(f"unknown category {value!r}")
    if field == "water" and value not in WATER:
        raise StoreError(f"unknown water source {value!r}")
    if field == "next_action_date" and not DATE_RE.match(value):
        raise StoreError("next_action_date is YYYY-MM-DD")
    return value
