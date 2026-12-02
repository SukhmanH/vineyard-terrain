"""Land targets on the command line (run on the server, from the repo):

    python -m backend.targets user add Sukhman       # prints Sukhman's sign-in link, once
    python -m backend.targets user remove Sukhman    # revokes it
    python -m backend.targets user list
    python -m backend.targets ours 004-209-923 --label "Upper Bench"
    python -m backend.targets scan oliver            # see below
    python -m backend.targets ranking --top 20
    python -m backend.targets export > targets.csv   # owner names: keep the file private
    python -m backend.targets letters init           # editable letter templates
    python -m backend.targets areas

Scans normally start from the tracker page, inside the API process, where they take turns with
parcel jobs. `scan` here runs in this process instead: use it while the service is stopped,
or on a development machine.
"""
import argparse
import csv
import os
import sys

from ..pipeline import net, parcel
from . import areas, auth, letters, scan
from .store import CATEGORIES, Store, StoreError

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def data_dir():
    return os.environ.get("VTA_DATA_DIR") or ROOT


def _store():
    return Store(data_dir())


def cmd_user(a):
    folder = _store().dir
    if a.action == "add":
        token = auth.add_user(folder, a.name)
        base = a.base or os.environ.get("VTA_MAP_BASE_URL") or "http://localhost:8000"
        print(f"Sign-in link for {a.name.strip()} (shown once; send it privately):")
        print(auth.sign_in_link(base, token))
    elif a.action == "remove":
        print("removed" if auth.remove_user(folder, a.name) else "no such user")
    else:
        for u in auth.list_users(folder):
            print(f"{u['name']:20s} since {u['created_at']}")


def cmd_ours(a):
    st = _store()
    for pid in a.pids:
        pid = parcel.normalize_pid(pid)
        hits = parcel.parcels_by_pid(pid)
        if not hits:
            print(f"{pid}: not in ParcelMap BC", file=sys.stderr)
            continue
        p = dict(hits[0])
        try:
            alr = scan.alr_geometry(p["geometry"].bounds)
            p["alr_pct"] = scan.alr_pct(p["geometry"], alr)
        except (net.NetError, scan.ScanError):
            p["alr_pct"] = None
        st.add_target(p, "vineyard", "cli", stage="ours",
                      label=a.label if len(a.pids) == 1 else None)
        print(f"{pid}: marked ours ({p['acres']} ac)")


def cmd_scan(a):
    st = _store()
    bbox = [float(v) for v in a.bbox.split(",")] if a.bbox else None
    key, name, box = areas.resolve(None if bbox else a.area, bbox)
    scan_id = st.start_scan(key, name, box, "cli")

    def say(step, detail=None):
        st.update_scan(scan_id, step, detail)
        print(f"  {step}: {detail}", flush=True)
    try:
        res = scan.scan_area(None if bbox else key, bbox, min_acres=a.min_acres,
                             cache_dir=os.path.join(st.dir, "cache"), progress=say)
        res["counts"]["new_targets"] = st.save_scan(scan_id, res)
        st.finish_scan(scan_id, res)
    except BaseException as exc:
        st.finish_scan(scan_id, error=f"{type(exc).__name__}: {exc}")
        raise
    print(f"scan {scan_id} {name}: {res['counts']}")


def _fmt(v, nd=1):
    return "-" if v is None else (f"{v:.{nd}f}" if isinstance(v, float) else str(v))


def cmd_ranking(a):
    rows = [t for t in _store().targets() if not a.category or t["category"] == a.category]
    rows.sort(key=lambda t: (t["frost_score"] is None, -(t["frost_score"] or 0),
                             -(t["largest_idle_acres"] or 0)))
    print(f"{'PID':12s} {'area':10s} {'cat':8s} {'land':8s} {'acres':>6s} {'idle':>5s} "
          f"{'frost':>5s} {'safe':>5s} {'block':>5s} stage")
    for t in rows[:a.top]:
        print(f"{t['pid']:12s} {t['area'] or '-':10s} {t['category']:8s} "
              f"{t['land_status'] or '-':8s} {_fmt(t['acres']):>6s} "
              f"{_fmt(t['largest_idle_acres']):>5s} {_fmt(t['frost_score'], 0):>5s} "
              f"{_fmt(t['frost_safe_acres']):>5s} {_fmt(t['largest_safe_acres']):>5s} "
              f"{t['stage']}")


def cmd_export(a):
    from .api import EXPORT_COLUMNS, _cell
    stages = [s for s in (a.stage or "").split(",") if s]
    w = csv.writer(sys.stdout)
    w.writerow(EXPORT_COLUMNS)
    for row in _store().export_rows(stages):
        w.writerow([_cell(row.get(k)) for k in EXPORT_COLUMNS])


def cmd_letters(a):
    for path in letters.init_templates(_store().dir) or ["(all templates already there)"]:
        print(path)


def cmd_areas(a):
    for x in areas.public():
        print(f"{x['key']:16s} {x['name']:26s} {x['km2']:4d} km²{'  core' if x['top'] else ''}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m backend.targets")
    sub = ap.add_subparsers(dest="cmd", required=True)
    u = sub.add_parser("user", help="sign-in links")
    u.add_argument("action", choices=("add", "remove", "list"))
    u.add_argument("name", nargs="?")
    u.add_argument("--base", help="the server's public address (default VTA_MAP_BASE_URL)")
    o = sub.add_parser("ours", help="mark our own parcels: hidden, and the frost scale")
    o.add_argument("pids", nargs="+")
    o.add_argument("--label")
    s = sub.add_parser("scan", help="scan an area in this process")
    s.add_argument("area", nargs="?", choices=tuple(areas.AREAS))
    s.add_argument("--bbox", help="west,south,east,north in degrees, instead of an area")
    s.add_argument("--min-acres", type=float, default=scan.MIN_ACRES)
    r = sub.add_parser("ranking", help="targets by frost score")
    r.add_argument("--top", type=int, default=25)
    r.add_argument("--category", choices=CATEGORIES)
    e = sub.add_parser("export", help="CSV for a mail merge (owner names: keep it private)")
    e.add_argument("--stage", help="comma-separated stages")
    lt = sub.add_parser("letters", help="letter templates")
    lt.add_argument("action", choices=("init",))
    sub.add_parser("areas", help="the named scan areas")
    a = ap.parse_args(argv)
    if a.cmd == "user" and a.action in ("add", "remove") and not a.name:
        ap.error("user add/remove needs a name")
    if a.cmd == "scan" and not (a.area or a.bbox):
        ap.error("scan needs an area or --bbox")
    try:
        {"user": cmd_user, "ours": cmd_ours, "scan": cmd_scan, "ranking": cmd_ranking,
         "export": cmd_export, "letters": cmd_letters, "areas": cmd_areas}[a.cmd](a)
    except (StoreError, auth.AuthError, areas.AreaError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
