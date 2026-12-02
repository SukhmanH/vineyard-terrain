"""The tracker database (backend/targets/store.py): what a scan records, what the family
edits, and the rules the database holds by itself."""
import os
import sqlite3
import stat

import pytest
from shapely.geometry import box

from backend.targets import store as st
from backend.targets.store import Store, StoreError

X, Y = 1470000.0, 485000.0      # EPSG:3005, near Oliver


def cand(pid, status, i=0, **lu):
    landuse = {"status": status, "history": {2019: 90.0, 2026: 10.0}, "clear": {2019: 100.0},
               "green_recent": 10.0, "green_peak": 90.0, "idle_acres": 3.0,
               "largest_idle_acres": 3.0, "bright_pct": 0.0}
    landuse.update(lu)
    g = box(X + i * 300, Y, X + i * 300 + 150, Y + 150)
    return {"pid": pid, "geometry": g, "acres": 5.56, "owner_type": "Private",
            "parcel_class": "Subdivision", "municipality": None, "plan": "KAP1",
            "alr_pct": 100.0, "landuse": landuse}


def scan_into(s, cands, area="oliver"):
    sid = s.start_scan(area, area.title(), (-119.6, 49.1, -119.5, 49.2), "test")
    made = s.save_scan(sid, {"area": area, "candidates": cands})
    s.finish_scan(sid, {"counts": {"candidates": len(cands)}})
    return made


@pytest.fixture
def s(tmp_path):
    return Store(str(tmp_path))


def test_the_tracker_files_are_private(s):
    assert stat.S_IMODE(os.stat(s.dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(s.path).st_mode) == 0o600


def test_a_scan_makes_targets_only_of_parcels_worth_a_letter(s):
    made = scan_into(s, [cand("000-000-001", "lapsed", 0), cand("000-000-002", "green", 1),
                         cand("000-000-003", "built", 2), cand("000-000-004", "minor", 3),
                         cand("000-000-005", "dry", 4)])
    assert made == 3
    rows = {t["pid"]: t for t in s.targets()}
    assert set(rows) == {"000-000-001", "000-000-002", "000-000-005"}
    assert rows["000-000-001"]["category"] == "idle"
    assert rows["000-000-002"]["category"] == "vineyard"
    assert rows["000-000-001"]["history"] == {"2019": 90.0, "2026": 10.0}
    assert rows["000-000-001"]["geometry"]["type"] == "Polygon"
    assert 49 < rows["000-000-001"]["lat"] < 50 and -120 < rows["000-000-001"]["lon"] < -119


def test_the_list_never_carries_owner_details(s):
    scan_into(s, [cand("000-000-001", "lapsed")])
    s.update_target("000-000-001", {"owner_name": "Jane", "notes": "met at the co-op"}, "Sukhman")
    row = s.targets()[0]
    for field in st.PERSONAL:
        assert field not in row
    d = s.target("000-000-001")
    assert d["owner_name"] == "Jane" and d["notes"] == "met at the co-op"


def test_a_rescan_never_touches_what_the_family_set(s):
    scan_into(s, [cand("000-000-001", "lapsed"), cand("000-000-002", "green", 1)])
    s.update_target("000-000-001", {"stage": "letter_sent", "owner_name": "Jane"}, "Harjit")
    s.update_target("000-000-002", {"category": "other"}, "Harjit")
    scan_into(s, [cand("000-000-001", "green"), cand("000-000-002", "lapsed", 1)])
    one, two = s.target("000-000-001"), s.target("000-000-002")
    assert (one["stage"], one["owner_name"]) == ("letter_sent", "Jane")
    assert one["category"] == "vineyard" and one["category_source"] == "scan"
    assert two["category"] == "other" and two["category_source"] == "owner"
    assert two["land_status"] == "lapsed"
    assert any(e["kind"] == "category" and e["by"] == "scan" for e in one["events"])


def test_the_history_is_append_only(s):
    scan_into(s, [cand("000-000-001", "lapsed")])
    with s.connect() as c:
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE target_events SET detail = 'x'")
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("DELETE FROM target_events")


def test_do_not_contact_is_permanent_even_in_raw_sql(s):
    scan_into(s, [cand("000-000-001", "lapsed")])
    s.update_target("000-000-001", {"stage": "do_not_contact"}, "Baljit")
    with pytest.raises(StoreError):
        s.update_target("000-000-001", {"stage": "talking"}, "Baljit")
    with s.connect() as c:
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE targets SET stage = 'new'")
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("DELETE FROM targets")
    assert s.update_target("000-000-001", {"notes": "asked us not to write"}, "Baljit")


def test_edits_are_recorded_by_field_name_not_value(s):
    scan_into(s, [cand("000-000-001", "lapsed")])
    changed = s.update_target("000-000-001", {"owner_name": "Jane Example", "stage":
                                              "title_pulled", "label": " "}, "Waris")
    assert sorted(changed) == ["owner_name", "stage"]
    events = s.target("000-000-001")["events"]
    assert events[0]["by"] == "Waris"
    assert all("Jane" not in (e["detail"] or "") for e in events)
    assert s.update_target("000-000-001", {"owner_name": "Jane Example"}, "Waris") == []


@pytest.mark.parametrize("changes", [
    {"stage": "maybe"}, {"category": "farm"}, {"water": "river"},
    {"next_action_date": "15/12/2026"}, {"notes": "x" * 5001}, {"stage": None},
    {"owner_name": 5}, {"job_id": "abc"},
])
def test_bad_edits_are_refused(s, changes):
    scan_into(s, [cand("000-000-001", "lapsed")])
    with pytest.raises(StoreError):
        s.update_target("000-000-001", changes, "Sukhman")


def test_a_letter_moves_a_new_target_to_letter_sent_but_never_a_no_contact_one(s):
    scan_into(s, [cand("000-000-001", "lapsed"), cand("000-000-002", "lapsed", 1)])
    s.log_event("000-000-001", "letter", "first letter", "Harjit")
    assert s.target("000-000-001")["stage"] == "letter_sent"
    s.log_event("000-000-001", "letter", "follow-up", "Harjit")
    assert s.target("000-000-001")["stage"] == "letter_sent"
    s.update_target("000-000-002", {"stage": "do_not_contact"}, "Harjit")
    with pytest.raises(StoreError):
        s.log_event("000-000-002", "letter", None, "Harjit")
    s.log_event("000-000-002", "note", "called us to say no", "Harjit")
    with pytest.raises(StoreError):
        s.log_event("000-000-002", "email", None, "Harjit")


def test_exports_leave_out_do_not_contact_and_our_own(s):
    scan_into(s, [cand("000-000-001", "lapsed"), cand("000-000-002", "lapsed", 1),
                  cand("000-000-003", "green", 2)])
    s.update_target("000-000-002", {"stage": "do_not_contact"}, "x")
    s.update_target("000-000-003", {"stage": "ours"}, "x")
    assert [r["pid"] for r in s.export_rows()] == ["000-000-001"]
    assert s.export_rows(["talking"]) == []
    assert [t["pid"] for t in s.targets()] == ["000-000-001", "000-000-002"]
    assert len(s.targets(include_hidden=True)) == 3


def test_frost_scoring_order(s):
    scan_into(s, [cand("000-000-001", "green", 0, largest_idle_acres=0.1),
                  cand("000-000-002", "dry", 1), cand("000-000-003", "lapsed", 2),
                  cand("000-000-004", "partial", 3), cand("000-000-005", "lapsed", 4,
                                                           largest_idle_acres=9.0)])
    s.update_target("000-000-001", {"stage": "ours"}, "x")
    order = []
    for _ in range(5):
        pid = s.frost_next("v2+z1")
        order.append(pid)
        s.frost_submitted(pid, "a" * 32)
        s.frost_result(pid, "done", {"model_version": "v2+z1", "frost_score": 70.0})
    assert order == ["000-000-001", "000-000-005", "000-000-003", "000-000-004", "000-000-002"]
    assert s.frost_next("v2+z1") is None
    assert s.frost_next("v3+z1") == "000-000-001"          # a new model re-scores, ours first
    s.request_rescore("000-000-002", "Sukhman")
    assert s.frost_next("v2+z1") == "000-000-002"


def test_never_scored_while_parked(s):
    scan_into(s, [cand("000-000-001", "lapsed")])
    s.update_target("000-000-001", {"stage": "not_interested"}, "x")
    assert s.frost_next("v2+z1") is None


def test_trees_over_most_of_a_green_parcel_make_it_an_orchard(s):
    scan_into(s, [cand("000-000-001", "green"), cand("000-000-002", "lapsed", 1)])
    for pid in ("000-000-001", "000-000-002"):
        s.frost_submitted(pid, "b" * 32)
        s.frost_result(pid, "done", {"model_version": "v2+z1", "frost_score": 61.0,
                                     "scorable_acres": 5.0, "canopy_over_3m_acres": 3.0,
                                     "flags": ["canopy_present"]})
    assert s.target("000-000-001")["category"] == "orchard"
    assert s.target("000-000-001")["category_source"] == "canopy"
    assert s.target("000-000-002")["category"] == "idle"
    assert s.target("000-000-001")["flags"] == ["canopy_present"]


def test_ours_are_the_frost_scale(s):
    scan_into(s, [cand("000-000-001", "green"), cand("000-000-002", "green", 1)])
    s.update_target("000-000-001", {"stage": "ours", "label": "Upper Bench"}, "x")
    s.update_target("000-000-002", {"stage": "ours"}, "x")
    for pid, score in (("000-000-001", 77.0), ("000-000-002", 22.0)):
        s.frost_submitted(pid, "c" * 32)
        s.frost_result(pid, "done", {"model_version": "v2+z1", "frost_score": score})
    assert s.ours_scale() == [{"pid": "000-000-001", "name": "Upper Bench", "frost_score": 77.0},
                              {"pid": "000-000-002", "name": "000-000-002", "frost_score": 22.0}]


def test_one_scan_at_a_time_and_a_restart_closes_the_cut_off_one(s):
    sid = s.start_scan("oliver", "Oliver", (0, 0, 1, 1), "x")
    with pytest.raises(StoreError):
        s.start_scan("osoyoos", "Osoyoos", (0, 0, 1, 1), "x")
    s.interrupted_scans()
    assert s.scans()[0]["id"] == sid and s.scans()[0]["status"] == "failed"
    s.start_scan("osoyoos", "Osoyoos", (0, 0, 1, 1), "x")
