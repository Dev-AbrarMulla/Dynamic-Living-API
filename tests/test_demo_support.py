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
