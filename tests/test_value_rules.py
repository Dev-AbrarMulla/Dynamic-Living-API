"""Value rules: hard bounds and "same request, same value" (catches swapped lat/lng, km -> miles)."""
import tempfile

import httpx
import pytest

from eval.corpus_eval import TOKEN, Runner, load, start
from healer.adapter import Registry
from healer.contract import DEFAULT_CONTRACT as C, DEFAULT_VALUE_RULES as R, check_value_rules, rule_violations
from healer.reasoner import heuristic_mapping

DUBAI = {"city": "Dubai", "lat": 25.2048, "lng": 55.2708, "distance_km": 12.4}


def kinds(payload, previous=None):
    return {(e["field"], e["kind"]) for e in rule_violations(payload, R, previous)}


def test_normal_response_passes():
    assert rule_violations(DUBAI, R, {"lat": 25.2048, "lng": 55.2708, "distance_km": 12.4}) == []


def test_bounds():
    assert kinds({**DUBAI, "lat": 120.0}) == {("lat", "range")}
    assert kinds({**DUBAI, "lng": -181}) == {("lng", "range")}
    assert kinds({**DUBAI, "distance_km": -3}) == {("distance_km", "range")}
    assert kinds({**DUBAI, "distance_km": 22_632_500}) == {("distance_km", "range")}   # metres under a km name


def test_swapped_lat_lng_is_caught_by_the_same_request_rule():
    swapped = {**DUBAI, "lat": 55.2708, "lng": 25.2048}      # both values are legal coordinates
    assert kinds(swapped) == set()                            # bounds alone cannot see it...
    assert kinds(swapped, {"lat": 25.2048, "lng": 55.2708}) == {("lat", "unstable"), ("lng", "unstable")}


def test_miles_under_a_km_name_is_caught():
    assert kinds({**DUBAI, "distance_km": 7.707}, {"distance_km": 12.4}) == {("distance_km", "unstable")}


def test_small_natural_variation_is_allowed():
    assert kinds({**DUBAI, "distance_km": 13.9, "lat": 25.2100}, {"distance_km": 12.4, "lat": 25.2048}) == set()


def test_no_memory_for_this_request_means_only_bounds_apply():
    assert kinds({**DUBAI, "lat": 55.0}, None) == set()
    assert kinds({**DUBAI, "lat": 55.0}, {}) == set()


def test_missing_or_non_numeric_field_is_left_to_the_contract_check():
    assert rule_violations({"city": "Dubai"}, R, {"lat": 25.0}) == []
    assert rule_violations({**DUBAI, "lat": "25.2"}, R, {"lat": 25.0}) == []
    assert rule_violations({**DUBAI, "lat": True}, R, {"lat": 25.0}) == []


def test_no_rules_no_checks():
    assert rule_violations({**DUBAI, "lat": 500}, None) == []
    assert rule_violations({**DUBAI, "lat": 500}, {}) == []


def test_admin_rules_are_validated():
    assert check_value_rules({"lat": {"min": -90, "max": 90}}, C) == {"lat": {"min": -90, "max": 90}}
    for bad in ({"city": {"min": 0}},                       # not numeric
                {"nope": {"min": 0}},                       # not in the contract
                {"lat": {"min": 5, "max": 1}},              # min above max
                {"lat": {"stable": -1}},
                {"lat": {"max": "90"}},
                {"lat": {"colour": 1}},
                {"lat": {}},
                {"lat": 5},
                [1]):
        with pytest.raises(ValueError):
            check_value_rules(bad, C)


@pytest.mark.parametrize("kind", ["range", "unstable"])
def test_no_engine_proposes_a_fix_for_a_rule_violation(kind):
    bad = {**DUBAI, "lat": 55.2708}
    err = {"field": "lat", "kind": kind, "value": 55.2708}
    m = heuristic_mapping(C, [err], bad, DUBAI)
    assert m[0]["source"] is None and m[0]["confidence"] == 0.0


def test_registry_remembers_values_per_request(tmp_path):
    reg = Registry(str(tmp_path / "t.db"))
    assert reg.request_values("GET /g", "a") is None
    reg.remember_request_values("GET /g", "a", {"lat": 1.0})
    reg.remember_request_values("GET /g", "b", {"lat": 2.0})
    assert reg.request_values("GET /g", "a") == {"lat": 1.0}
    assert reg.request_values("GET /g", "b") == {"lat": 2.0}
    reg.remember_request_values("GET /g", "a", {"lat": 1.5})
    assert reg.request_values("GET /g", "a") == {"lat": 1.5}
    for i in range(10):
        reg.remember_request_values("GET /g", f"r{i}", {"lat": float(i)}, keep=3)
    assert reg.request_values("GET /g", "a") is None            # oldest requests are forgotten first
    assert reg.request_values("GET /g", "r9") == {"lat": 9.0}


def test_try_adapter_rejects_a_fix_that_breaks_the_rules(tmp_path):
    reg = Registry(str(tmp_path / "t.db"))
    payload = {"city": "Dubai", "lat": 55.2708, "lng": 25.2048, "distance_km": 12.4}
    maps = [{"target": t, "source": t, "transform": "identity", "factor": 1, "confidence": 1.0} for t in C]
    healed, errs = reg.try_adapter(payload, maps, C, None, R, {"lat": 25.2048, "lng": 55.2708})
    assert healed is not None and {e["kind"] for e in errs} == {"unstable"}


# ------------------------------------------------------------------ real HTTP
@pytest.fixture(scope="module")
def servers():
    cases = [c for c in load("all") if c["id"] in ("a-r02-lat_lng_values_swapped", "a-r17-silent_miles_under_km_name")]
    with tempfile.TemporaryDirectory() as wd:
        procs, up, px = start(cases, "heuristic", wd)
        yield Runner(up, px), px, {c["id"]: c for c in cases}
        for p in procs:
            p.terminate()


@pytest.mark.parametrize("cid", ["a-r02-lat_lng_values_swapped", "a-r17-silent_miles_under_km_name"])
def test_silent_changes_are_refused_over_http(servers, cid):
    run, px, cases = servers
    row = run.response_case(cases[cid])
    assert row["outcome"] == "safe_stop", row


def test_register_endpoint_rejects_bad_rules(servers):
    _, px, _ = servers
    H = {"Authorization": f"Bearer {TOKEN}"}
    bad = httpx.post(f"{px}/admin/endpoints", headers=H, json={
        "method": "GET", "path": "/x", "response_contract": {"a": "str"}, "value_rules": {"a": {"min": 0}}})
    assert bad.status_code == 400
    ok = httpx.post(f"{px}/admin/endpoints", headers=H, json={
        "method": "GET", "path": "/x", "response_contract": {"a": "float"}, "value_rules": {"a": {"min": 0}}})
    assert ok.status_code == 200
    assert httpx.get(f"{px}/admin/endpoints", headers=H).json()["GET /x"]["value_rules"] == {"a": {"min": 0}}
