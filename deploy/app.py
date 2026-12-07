"""One web service for hosting (Render): the demo page, the fake provider and the Living API proxy on one port.

  /           the demo page (frontend/index.html)
  /provider   the fake maps provider (upstream/mock_maps.py)
  /healer     the Living API proxy (healer/proxy.py); it calls the provider over HTTP on this same port,
              exactly as it would call a real third-party API

Run:  uvicorn deploy.app:app --host 0.0.0.0 --port $PORT
Local development keeps using scripts/start_demo.ps1 (three separate servers); this file is only for hosting.
"""
import os
import pathlib

PORT = os.environ.get("PORT", "10000")
# Settings for the hosted demo; anything set in the host's dashboard wins.
for key, value in {
    "UPSTREAM_URL": f"http://127.0.0.1:{PORT}/provider",   # the provider, reached over real HTTP
    "HEALER_ALLOW_HTTP": "1",                              # plain http and 127.0.0.1 only for that local hop
    "HEALER_ALLOW_PRIVATE": "1",
    "HEALER_ADMIN_TOKEN": "dev",                           # the demo token, as in the README
    "HEALER_APPROVAL_BELOW": "0.8",                        # human review below 0.80
    "HEALER_DB": "/tmp/living-api.db",                     # the host's disk is wiped on restart: a fresh demo
    "HEALER_PATCH_DIR": "/tmp/living-api-patches",
}.items():
    os.environ.setdefault(key, value)

from fastapi import FastAPI                      # noqa: E402  (settings above must come first)
from fastapi.staticfiles import StaticFiles      # noqa: E402

from healer.proxy import app as healer_app       # noqa: E402
from upstream.mock_maps import app as provider_app  # noqa: E402

FRONTEND = pathlib.Path(__file__).resolve().parent.parent / "frontend"

app = FastAPI(title="Dynamic Living API (hosted demo)", docs_url=None, redoc_url=None)
app.mount("/provider", provider_app)
app.mount("/healer", healer_app)
app.mount("/", StaticFiles(directory=FRONTEND, html=True), name="page")
