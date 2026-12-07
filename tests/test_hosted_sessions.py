"""The hosted demo (deploy/app.py): every browser tab gets its own private provider and proxy."""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
TOKEN = {"Authorization": "Bearer dev"}


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HEALER_", "GEMINI_", "ANTHROPIC_", "UPSTREAM_"))}
    env.update(PORT=str(port), HEALER_ENGINE="heuristic", HEALER_NO_DOTENV="1", DEMO_MAX_SESSIONS="2",
               DEMO_SESSION_DIR=str(tmp_path_factory.mktemp("sessions")),
               HEALER_DB=str(tmp_path_factory.mktemp("db") / "shared.db"))
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "deploy.app:app", "--port", str(port)], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(f"{base}/healer/health/live").status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        yield base
    finally:
        proc.terminate()
        proc.wait(10)


def test_each_tab_has_its_own_demo(site):
    a, b = f"{site}/s/aaaaaaaa0001", f"{site}/s/bbbbbbbb0002"
    for s in (a, b):                                                   # both learn the original response
        assert httpx.get(f"{s}/healer/proxy/geocode", params={"place_id": "DXB-01"}).json()["city"] == "Dubai"
    httpx.post(f"{a}/provider/admin/drift", json={"mode": "rename"})
    healed = httpx.get(f"{a}/healer/proxy/geocode", params={"place_id": "DXB-01"}, timeout=30)
    assert healed.status_code == 200 and healed.json()["city"] == "Dubai"
    assert len(httpx.get(f"{a}/healer/admin/adapters", headers=TOKEN).json()) == 1
    # the other tab saw none of it
    assert httpx.get(f"{b}/provider/admin/drift").json()["mode"] == "none"
    assert httpx.get(f"{b}/healer/admin/adapters", headers=TOKEN).json() == []
    assert "province" not in httpx.get(f"{b}/healer/proxy/geocode", params={"place_id": "DXB-01"}).json()
    assert httpx.get(f"{site}/provider/admin/drift").json()["mode"] == "none"   # nor the shared demo


def test_oldest_demo_goes_when_full_and_bad_ids_are_refused(site):
    first = f"{site}/s/cccccccc0003"
    httpx.post(f"{first}/provider/admin/drift", json={"mode": "combo"})
    for sid in ("dddddddd0004", "eeeeeeee0005"):                      # limit is 2 in this test
        httpx.get(f"{site}/s/{sid}/provider/admin/drift")
    assert httpx.get(f"{first}/provider/admin/drift").json()["mode"] == "none"   # came back as a fresh demo
    assert httpx.get(f"{site}/s/NOT-AN-ID/provider/admin/drift").status_code == 404
