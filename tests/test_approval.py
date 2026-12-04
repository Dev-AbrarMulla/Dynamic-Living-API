"""Human review: with HEALER_APPROVAL_BELOW set, a fix below that confidence is held, not served,
until an admin approves it. Approving activates it; rejecting keeps refusing that exact change."""
import os
import subprocess
import sys
import tempfile
import time

import httpx
import pytest

from eval.corpus_eval import _port

TOKEN = "approval-token"
H = {"Authorization": f"Bearer {TOKEN}"}
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def servers():
    up, px = _port(), _port()
    with tempfile.TemporaryDirectory() as wd:
        env = {**os.environ, "HEALER_DB": f"{wd}/h.db", "HEALER_ADMIN_TOKEN": TOKEN, "HEALER_ALLOW_HTTP": "1",
               "HEALER_ALLOW_PRIVATE": "1", "HEALER_ENGINE": "heuristic", "HEALER_PATCH_DIR": f"{wd}/p",
               "UPSTREAM_URL": f"http://127.0.0.1:{up}", "HEALER_APPROVAL_BELOW": "0.92",
               "HEALER_REJECT_TTL": "0", "PYTHONPATH": ROOT}
        log = open(f"{wd}/s.log", "w", encoding="utf-8")
        procs = [subprocess.Popen([sys.executable, "-m", "uvicorn", "upstream.mock_maps:app", "--port", str(up),
                                   "--log-level", "warning"], cwd=ROOT, stdout=log, stderr=log),
                 subprocess.Popen([sys.executable, "-m", "uvicorn", "healer.proxy:app", "--port", str(px),
                                   "--log-level", "warning"], cwd=wd, env=env, stdout=log, stderr=log)]
        for _ in range(100):
            try:
                httpx.get(f"http://127.0.0.1:{px}/health/live", timeout=1)
                httpx.get(f"http://127.0.0.1:{up}/admin/drift", timeout=1)
                break
            except httpx.HTTPError:
                time.sleep(0.1)
        yield f"http://127.0.0.1:{up}", f"http://127.0.0.1:{px}"
        for p in procs:
            p.terminate()


def drift(up, mode):
    httpx.post(f"{up}/admin/drift", json={"mode": mode}).raise_for_status()


def geo(px):
    return httpx.get(f"{px}/proxy/geocode", params={"place_id": "DXB-01"})


def test_review_flow(servers):
    up, px = servers
    drift(up, "none")
    for _ in range(3):
        assert geo(px).status_code == 200
    good = geo(px).json()

    # nesting scores 0.95: above 0.92, served straight away
    drift(up, "nest")
    r = geo(px)
    assert r.status_code == 200 and r.json()["lat"] == good["lat"]

    # metres under the km name scores 0.75: below 0.92, so it is HELD and the client gets a refusal, not data
    drift(up, "silent_unit")
    r = geo(px)
    assert r.status_code == 502 and r.json()["detail"]["reason"] == "pending_approval"
    pid = r.json()["detail"]["proposal"]
    assert geo(px).json()["detail"]["proposal"] == pid          # asked again: same proposal, no duplicate
    pend = httpx.get(f"{px}/admin/proposals?status=pending", headers=H).json()
    assert [p["id"] for p in pend] == [pid]
    assert pend[0]["mappings"][0]["transform"] == "scale" and pend[0]["mappings"][0]["confidence"] == 0.75

    # approve -> the fix is active and served
    a = httpx.post(f"{px}/admin/proposals/{pid}/approve", headers=H)
    assert a.status_code == 200
    r = geo(px)
    assert r.status_code == 200 and r.json()["distance_km"] == pytest.approx(good["distance_km"])
    assert httpx.post(f"{px}/admin/proposals/{pid}/approve", headers=H).status_code == 409   # decided once only
    kinds = [e["kind"] for e in httpx.get(f"{px}/admin/events?limit=50", headers=H).json()]
    assert "held_for_review" in kinds and "approved" in kinds


def test_rejected_fix_stays_refused(servers):
    up, px = servers
    drift(up, "rename")                   # city -> province scores 0.9: below 0.92, held
    r = geo(px)
    assert r.status_code == 502 and r.json()["detail"]["reason"] == "pending_approval"
    pid = r.json()["detail"]["proposal"]
    assert httpx.post(f"{px}/admin/proposals/{pid}/reject", headers=H).status_code == 200
    r = geo(px)
    assert r.status_code == 502 and r.json()["detail"]["reason"] == "rejected_by_reviewer"
    assert httpx.post(f"{px}/admin/proposals/{pid}/approve", headers=H).status_code == 409


def test_review_endpoints_need_the_token_and_valid_ids(servers):
    _, px = servers
    assert httpx.get(f"{px}/admin/proposals").status_code == 401
    assert httpx.post(f"{px}/admin/proposals/1/approve").status_code == 401
    assert httpx.post(f"{px}/admin/proposals/99999/approve", headers=H).status_code == 404
    assert httpx.get(f"{px}/admin/proposals?status=bogus", headers=H).status_code == 400
