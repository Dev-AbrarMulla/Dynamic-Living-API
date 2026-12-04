"""Support for the browser demo: opt-in CORS on the proxy, drift controls on the mock provider."""
import os
import subprocess
import sys
import textwrap

from fastapi.testclient import TestClient

from upstream import mock_maps

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _preflight(env_origins: str | None, origin: str, tmp_path) -> str:
    """Import the proxy in a fresh process (CORS is read at import time) and run a browser preflight."""
    env = {**os.environ, "HEALER_DB": str(tmp_path / "t.db"), "HEALER_ADMIN_TOKEN": "t", "PYTHONPATH": ROOT,
           "HEALER_ALLOW_HTTP": "1", "HEALER_ALLOW_PRIVATE": "1"}
    env.pop("HEALER_CORS_ORIGINS", None)
    if env_origins is not None:
        env["HEALER_CORS_ORIGINS"] = env_origins
    code = textwrap.dedent(f"""
        from fastapi.testclient import TestClient
        from healer.proxy import app
        r = TestClient(app).options("/admin/stats", headers={{"Origin": "{origin}",
            "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization"}})
        print(r.headers.get("access-control-allow-origin") or "NONE")
    """)
    out = subprocess.run([sys.executable, "-c", code], env=env, cwd=str(tmp_path), capture_output=True,
                         text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip().splitlines()[-1]


def test_proxy_cors_is_off_by_default(tmp_path):
    assert _preflight(None, "http://localhost:5173", tmp_path) == "NONE"


def test_proxy_cors_allows_only_listed_origins(tmp_path):
    assert _preflight("http://localhost:5173", "http://localhost:5173", tmp_path) == "http://localhost:5173"
    assert _preflight("http://localhost:5173", "http://evil.example", tmp_path) == "NONE"


def test_mock_provider_lists_and_validates_drift_modes():
    c = TestClient(mock_maps.app)
    modes = c.get("/admin/drift").json()["modes"]
    assert {"none", "rename", "combo", "remove", "auth"} <= set(modes)
    assert c.post("/admin/drift", json={"mode": "nonsense"}).status_code == 400
    assert c.post("/admin/drift", json={"mode": "rename"}).json() == {"mode": "rename"}
    assert "province" in c.get("/geocode", params={"place_id": "DXB-01"}).json()
    c.post("/admin/drift", json={"mode": "none"})


def test_mock_provider_answers_browser_preflight():
    r = TestClient(mock_maps.app).options("/admin/drift", headers={"Origin": "http://localhost:5173",
                                                                  "Access-Control-Request-Method": "POST"})
    assert r.headers.get("access-control-allow-origin") in ("*", "http://localhost:5173")


def test_relabel_needs_the_model(monkeypatch):
    """The demo's 'relabel' change: the rule engine cannot link route_length_km to distance_km, so in hybrid
    mode it goes to the model; a correct model answer passes every code check and is labelled by engine."""
    from healer import llm, reasoner
    from healer.adapter import Registry
    from healer.contract import DEFAULT_CONTRACT as C, DEFAULT_VALUE_RULES as R, violations

    good, bad = mock_maps.render("DXB-01", "none"), mock_maps.render("DXB-01", "relabel")
    errs = violations(bad, C)
    assert [e["field"] for e in errs] == ["distance_km"]
    assert reasoner.heuristic_mapping(C, errs, bad, good)[0]["confidence"] < 0.6      # rules alone refuse

    answer = {"mappings": [{"target": "distance_km", "source": "route_length_km", "transform": "to_float",
                            "factor": 1, "confidence": 0.9, "rationale": "renamed, now text"}]}
    monkeypatch.setattr(llm, "complete_json", lambda *a, **k: answer)
    monkeypatch.setenv("HEALER_RULES_FIRST", "1")
    maps, engine = reasoner._rules_first(C, errs, bad, good, "gemini")
    assert engine == "gemini" and maps[0]["confidence"] == 0.9
    healed, problems = Registry(":memory:").try_adapter(bad, maps, C, [good], R, {"distance_km": good["distance_km"]})
    assert problems == [] and healed["distance_km"] == good["distance_km"]


def test_custom_change_from_the_demo_page():
    c = TestClient(mock_maps.app)
    r = c.post("/admin/drift", json={"mode": "custom", "field": "distance_km", "name": "trip_len", "as_text": True})
    assert r.status_code == 200 and c.get("/admin/drift").json()["custom"]["name"] == "trip_len"
    body = c.get("/geocode").json()
    assert "distance_km" not in body and isinstance(body["trip_len"], str) and float(body["trip_len"]) > 0
    c.post("/admin/drift", json={"mode": "custom", "field": "city", "name": "emirate", "as_text": False})
    assert c.get("/geocode").json()["emirate"] == "Dubai"
    for bad in ({"field": "city", "name": "lat"}, {"field": "city", "name": "9x"}, {"field": "city", "name": "a b"},
                {"field": "place_id", "name": "x"}, {"field": "city", "name": "x" * 41}, {"field": "city", "name": "city"}):
        assert c.post("/admin/drift", json={"mode": "custom", **bad}).status_code == 400
    c.post("/admin/drift", json={"mode": "none"})


def test_decision_trace_is_recorded(monkeypatch):
    """The demo's step view reads these fields: who decided, what the rules thought, the votes, the checks."""
    from healer import llm, reasoner
    from healer.contract import DEFAULT_CONTRACT as C, violations

    good, bad = mock_maps.render("DXB-01", "none"), mock_maps.render("DXB-01", "combo")
    bad["route_length_km"] = f"{bad.pop('distance_m') / 1000:.2f}"          # rules can fix all but distance
    errs = violations(bad, C)
    answer = {"mappings": [{"target": "distance_km", "source": "route_length_km", "transform": "to_float",
                            "factor": 1, "confidence": 0.8, "rationale": "renamed"}]}
    monkeypatch.setattr(llm, "complete_json", lambda *a, **k: answer)
    maps, engine = reasoner._rules_first(C, errs, bad, good, "gemini")
    by = {m["target"]: m for m in maps}
    assert engine == "rules+gemini"
    assert by["city"]["decided_by"] == "rules"
    d = by["distance_km"]
    assert d["decided_by"] == "model" and d["rules_view"]["source"] == "route_length_km"
    assert d["votes"] == [{"source": "route_length_km", "transform": "to_float", "factor": 1.0, "n": 3}]
    assert [c["rule"] for c in d["checks"]][:2] == ["answers agree", "rules don't object"]
    assert all(c["ok"] for c in d["checks"]) and d["confidence"] == 0.8


def test_real_api_replays():
    """The demo's 'Real API changes' tab: real cases, served before and after, judged against the case's truth."""
    c = TestClient(mock_maps.app)
    cases = c.get("/admin/replays").json()
    assert len(cases) == 8 and {x["result"] for x in cases} == {"rules", "model", "refuse", "miss"}
    drive = next(x for x in cases if x["old"] == "fileSize")
    assert drive["api"] == "googleapis.com:drive" and drive["versions"] == ["v2", "v3"] and "v1" not in drive
    c.post("/admin/replay", json={"id": drive["id"], "stage": "before"})
    assert "fileSize" in c.get(f"/replay/{drive['id']}/run1").json()
    c.post("/admin/replay", json={"id": drive["id"], "stage": "after"})
    after = c.get(f"/replay/{drive['id']}/run1").json()
    assert "fileSize" not in after and after["size"] == drive["truth"]
    assert all(x["truth"] is None for x in cases if x["expected"] == "safe_stop")
    assert c.post("/admin/replay", json={"id": "nope", "stage": "after"}).status_code == 400
    assert c.get("/replay/nope/x").status_code == 404
