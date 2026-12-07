"""Two bugs found in the Edit JSON demo (7 Dec), kept fixed:
1. Value-only changes keep the response's shape, so a decision keyed on the shape alone was replayed for a
   DIFFERENT change (swap lat/lng after "distance 50" showed the distance refusal, a held proposal stood in for
   the next change).
2. A city sent as a number (123) was "repaired" by turning it into the text "123" and served.
"""
from healer import llm, reasoner
from healer.contract import change_key, fingerprint

C = {"city": "str", "lat": "float", "lng": "float", "distance_km": "float"}
GOOD = {"city": "Dubai", "lat": 25.2048, "lng": 55.2708, "distance_km": 12.93}


def test_value_changes_with_the_same_shape_get_different_keys():
    swapped = {**GOOD, "lat": 55.2708, "lng": 25.2048}
    far = {**GOOD, "distance_km": 50.0}
    assert fingerprint(swapped) == fingerprint(far)                       # same shape...
    k1 = change_key(swapped, [{"field": "lat", "kind": "unstable"}, {"field": "lng", "kind": "unstable"}])
    k2 = change_key(far, [{"field": "distance_km", "kind": "unstable"}])
    k3 = change_key(far, [{"field": "distance_km", "kind": "magnitude", "factor": 0.001}])
    assert len({k1, k2, k3}) == 3                                         # ...but three different changes


def test_the_same_change_keeps_its_key():
    errs = [{"field": "distance_km", "kind": "magnitude", "factor": 0.001}]
    a = change_key({**GOOD, "distance_km": 12930.0}, errs)
    b = change_key({**GOOD, "distance_km": 12930.0}, list(reversed(errs)))
    assert a == b


def test_rules_never_turn_a_number_into_a_city():
    out = reasoner.heuristic_mapping(C, [{"field": "city", "kind": "type", "expected": "str", "got": "int"}],
                                     {**GOOD, "city": 123}, GOOD)
    assert out[0]["confidence"] < 0.6                                     # refused, not served as "123"


def test_rules_still_turn_numeric_text_back_into_text():
    c = {"zip": "str"}
    out = reasoner.heuristic_mapping(c, [{"field": "zip", "kind": "type", "expected": "str", "got": "int"}],
                                     {"zip": 12345}, {"zip": "12345"})
    assert out[0]["transform"] == "to_str" and out[0]["confidence"] >= 0.9


def test_model_cannot_turn_a_number_into_a_city(monkeypatch):
    monkeypatch.setenv("HEALER_RULES_FIRST", "0")
    monkeypatch.setenv("HEALER_CROSSCHECK", "off")
    answer = {"mappings": [{"target": "city", "source": "city", "transform": "to_str", "factor": 1,
                            "confidence": 0.95, "rationale": "type changed"}]}
    monkeypatch.setattr(llm, "complete_json", lambda *a, **k: answer)
    out = reasoner.llm_mapping(C, [{"field": "city", "kind": "type", "expected": "str", "got": "int"}],
                               {**GOOD, "city": 123}, GOOD, k=3, eng="openai")
    assert out[0]["confidence"] == 0.0
    assert any(c["rule"] == "text stays text" and not c["ok"] for c in out[0]["checks"])


def test_edited_json_is_one_place_and_the_truth_endpoint_is_unchanged(tmp_path, monkeypatch):
    """The Edit JSON response is Dubai Mall's: other places stay normal (no false 'change' for SHJ-07), and the
    page compares what an app got with /admin/truth to flag silently wrong data."""
    from fastapi.testclient import TestClient
    from upstream import mock_maps
    monkeypatch.setattr(mock_maps, "LIVE_FILE", tmp_path / "live.json")
    monkeypatch.setattr(mock_maps, "_live", {"valid": None, "error": None, "mtime": None})
    c = TestClient(mock_maps.app)
    c.post("/admin/live/reset")
    edited = {**mock_maps.render("DXB-01", "none"), "lat": 55.2708, "lng": 25.2048}
    import json
    assert c.post("/admin/live", json={"text": json.dumps(edited)}).status_code == 200
    assert c.get("/geocode", params={"place_id": "DXB-01"}).json()["lat"] == 55.2708          # the edit
    assert c.get("/geocode", params={"place_id": "SHJ-07"}).json() == mock_maps.render("SHJ-07", "none")
    assert c.get("/admin/truth", params={"place_id": "DXB-01"}).json() == mock_maps.render("DXB-01", "none")
    c.post("/admin/drift", json={"mode": "none"})
