import pytest

from healer.adapter import Registry, apply
from healer.contract import DEFAULT_CONTRACT as C, violations
from healer.reasoner import heuristic_mapping
from upstream.mock_maps import render

GOOD = render("DXB-01", "none")


@pytest.mark.parametrize("mode", ["rename", "nest", "type", "unit", "combo"])
def test_heuristic_heals_each_drift(mode):
    bad = render("DXB-01", mode)
    errs = violations(bad, C)
    assert errs
    m = heuristic_mapping(C, errs, bad, GOOD)
    healed = apply(bad, m)
    assert violations(healed, C) == []
    for k in C:
        assert healed[k] == pytest.approx(GOOD[k]) if k != "city" else healed[k] == GOOD[k]
    assert all(x["confidence"] >= 0.6 for x in m)


def test_removed_field_is_low_confidence():
    bad = render("DXB-01", "remove")
    m = heuristic_mapping(C, violations(bad, C), bad, GOOD)
    assert min(x["confidence"] for x in m) < 0.6


def test_registry_rollback_keeps_stepping_back(tmp_path):
    r = Registry(str(tmp_path / "s.db"))
    ids = [r.activate("/g", [{"target": str(i)}], "h") for i in range(3)]
    assert r.rollback("/g") == ids[1] and r.active("/g")["id"] == ids[1]
    assert r.rollback("/g") == ids[0] and r.active("/g")["id"] == ids[0]
    assert r.rollback("/g") is None and r.active("/g") is None
    assert r.rollback("/g") is None                       # nothing in use: nothing to roll back


def test_registry_rollback(tmp_path):
    r = Registry(str(tmp_path / "t.db"))
    a = r.activate("/g", [{"target": "city"}], "h")
    b = r.activate("/g", [{"target": "x"}], "h")
    assert r.active("/g")["id"] == b
    assert r.rollback("/g") == a and r.active("/g")["id"] == a


def test_ambiguous_rename_stops():
    bad = render("DXB-01", "ambiguous")
    m = heuristic_mapping(C, violations(bad, C), bad, render("AUH-03", "none"))
    assert m[0]["confidence"] < 0.6 and "ambiguous" in m[0]["rationale"]


def test_decoy_picks_real_field():
    bad = render("DXB-01", "decoy")
    m = heuristic_mapping(C, violations(bad, C), bad, render("AUH-03", "none"))
    assert m[0]["source"] == "town" and m[0]["confidence"] >= 0.6


def test_silent_unit_change_detected_and_healed():
    from healer.contract import semantic_violations
    bad = render("DXB-01", "silent_unit")
    assert violations(bad, C) == []                      # shape check alone misses it
    errs = semantic_violations(bad, C, GOOD)
    assert errs and errs[0]["kind"] == "magnitude"
    healed = apply(bad, heuristic_mapping(C, errs, bad, GOOD))
    assert healed["distance_km"] == pytest.approx(GOOD["distance_km"])


def test_status_classification():
    from healer.contract import classify_status
    assert [classify_status(s) for s in (401, 429, 503, 404)] == ["auth", "rate_limited", "server_error", "not_found"]
