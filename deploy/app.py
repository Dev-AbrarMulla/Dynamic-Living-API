"""One web service for hosting (Render): the demo page, the fake provider and the Living API proxy on one port.

  /           the demo page (frontend/index.html)
  /provider   the fake maps provider (upstream/mock_maps.py)
  /healer     the Living API proxy (healer/proxy.py); it calls the provider over HTTP on this same port,
              exactly as it would call a real third-party API
  /s/<id>/... the same two, private to one browser tab (the page uses these when hosted)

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

import importlib.util                           # noqa: E402
import re                                        # noqa: E402
import shutil                                    # noqa: E402
import sys                                       # noqa: E402
import threading                                 # noqa: E402
import time                                      # noqa: E402

from fastapi import FastAPI                      # noqa: E402  (settings above must come first)
from fastapi.staticfiles import StaticFiles      # noqa: E402

from healer.proxy import app as healer_app       # noqa: E402
from upstream import mock_maps                   # noqa: E402
from upstream.mock_maps import app as provider_app  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"

# ----------------------------------------------------------------------------- one private demo per browser tab
# The page makes a random id per tab and calls /s/<id>/provider and /s/<id>/healer. Each id gets its own copy of the
# provider (its own change and Edit JSON response) and of the proxy (its own database: fixes, reviews, history), so
# visitors never see each other's demo. The copies are fresh loads of the same modules: no core code changes.
SESSION_DIR = pathlib.Path(os.getenv("DEMO_SESSION_DIR", "/tmp/living-api-sessions"))
MAX_SESSIONS = int(os.getenv("DEMO_MAX_SESSIONS", "25"))     # the free plan has 512 MB; each demo is small
IDLE_SECONDS = int(os.getenv("DEMO_IDLE_SECONDS", "1800"))   # an open page polls every few seconds, so this is
ROUTE = re.compile(r"^/s/([a-z0-9]{8,32})/(provider|healer)(/.*)?$")   # roughly "30 minutes after the tab closed"
_sessions: dict[str, dict] = {}
_lock = threading.Lock()


def _load(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod                      # FastAPI resolves the module's annotations through sys.modules
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return mod


def _drop(sid: str) -> None:
    s = _sessions.pop(sid, None)
    if not s:
        return
    try:
        s["proxy"].reg.db.close()
    except Exception:
        pass
    for name in s["modules"]:
        sys.modules.pop(name, None)
    shutil.rmtree(s["dir"], ignore_errors=True)


def _create(sid: str) -> dict:
    d = SESSION_DIR / sid
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    tag = f"_demo_{sid}"
    provider = _load(f"upstream.{tag}_maps", ROOT / "upstream" / "mock_maps.py")
    provider.LIVE_FILE = d / "live_response.json"            # its own Edit JSON response
    provider._replays = mock_maps._replays                   # the real-API cases are read-only: share one copy
    patcher = _load(f"healer.{tag}_patcher", ROOT / "healer" / "patcher.py")

    def outdir(path=None, _default=d / "patches"):           # its own generated patches
        p = pathlib.Path(path or _default)
        p.mkdir(parents=True, exist_ok=True)
        return p
    patcher._outdir = outdir
    saved = {k: os.environ.get(k) for k in ("HEALER_DB", "UPSTREAM_URL")}
    os.environ["HEALER_DB"] = str(d / "healer.db")            # read once, when the proxy module loads
    os.environ["UPSTREAM_URL"] = f"http://127.0.0.1:{PORT}/s/{sid}/provider"
    try:
        proxy = _load(f"healer.{tag}_proxy", ROOT / "healer" / "proxy.py")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    proxy.patcher = patcher
    return {"provider": provider.app, "healer": proxy.app, "proxy": proxy, "dir": d, "last": time.time(),
            "modules": [f"upstream.{tag}_maps", f"healer.{tag}_patcher", f"healer.{tag}_proxy"]}


def _session(sid: str) -> dict:
    with _lock:
        now = time.time()
        s = _sessions.get(sid)
        if s is None:
            for old in [k for k, v in _sessions.items() if now - v["last"] > IDLE_SECONDS]:
                _drop(old)
            while len(_sessions) >= MAX_SESSIONS:             # full: the least recently used demo goes
                _drop(min(_sessions, key=lambda k: _sessions[k]["last"]))
            s = _sessions[sid] = _create(sid)
        s["last"] = now
        return s


# ----------------------------------------------------------------------------- the app
site = FastAPI(title="Dynamic Living API (hosted demo)", docs_url=None, redoc_url=None)
site.mount("/provider", provider_app)            # one shared demo; also the health check (/healer/health/live)
site.mount("/healer", healer_app)
site.mount("/", StaticFiles(directory=FRONTEND, html=True), name="page")


async def app(scope, receive, send):
    """Send /s/<id>/provider/... and /s/<id>/healer/... to that tab's own demo; everything else to the site."""
    if scope["type"] == "http":
        m = ROUTE.match(scope["path"])
        if m:
            s = _session(m[1])
            rest = m[3] or "/"
            scope = dict(scope, path=rest, raw_path=rest.encode())
            return await s[m[2]](scope, receive, send)
    return await site(scope, receive, send)
