"""Section 2a - Mock upstream API (stands in for Google Maps). Drift is switchable at runtime.

Drift modes (POST /admin/drift {"mode": ...}):
  none       {"city","lat","lng","distance_km"}              - the original v1 shape
  rename     city -> province                                 - slide 4 scenario
  nest       lat/lng moved under "location"
  type       distance_km becomes a string "12.40"
  unit       distance_km -> distance_m (metres, x1000)
  combo      rename + nest + unit together
  remove     city deleted entirely (unhealable - must fail safely)
  ambiguous  city -> two plausible fields ("province", "locality")  (must stop, not guess)
  decoy      city -> "town", plus a misleading new "city_code"
  silent_unit distance_km keeps its name but is now in metres (passes a pure shape check!)
  relabel    distance_km -> route_length_km, sent as text "12.93": the rule engine cannot link the names,
             so in hybrid mode this is the change the language model has to work out
  custom     rename ONE field to a name typed on the demo page, optionally sent as text:
             {"mode": "custom", "field": "distance_km", "name": "route_length_km", "as_text": true}
  live       serve upstream/live_response.json exactly as written: edit it on the demo page ("Edit JSON") or
             in an editor and save. Broken JSON keeps the last valid version and reports the error.
  auth       401 - a credential problem, NOT drift (must not be "healed")

Real API replays (GET /replay/{case}/{run}): real version changes from APIs.guru (dataset/labelled.jsonl),
served "before" or "after" the change, for the demo page's "Real API changes" tab. Same construction as the
real-world evaluation (eval/realworld.py): real field names, placeholder values.
  outage     503 - a server problem, NOT drift
"""
import json
import os
import pathlib
import re

from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

app = FastAPI(title="Mock Maps upstream")
# Demo-only fake provider: let a local demo page call it (and flip drift modes) from the browser.
app.add_middleware(CORSMiddleware, allow_origins=os.getenv("MOCK_CORS_ORIGINS", "*").split(","),
                   allow_methods=["GET", "POST"], allow_headers=["Content-Type"])
STATE = {"mode": "none", "custom": None, "replay": {}}

# ---------------------------------------------------------------- live mode: the response is a file you edit
LIVE_FILE = pathlib.Path(__file__).with_name("live_response.json")
LIVE_MAX = 20_000
_live = {"valid": None, "error": None, "mtime": None}


def live_default() -> str:
    """A realistic, fuller response for the Edit JSON tab. The four fields the app reads keep exactly the values
    of the normal response, so switching to this tab is not itself a change; the rest are things a real maps
    API sends and the app ignores (and distractors for the audience's edits)."""
    v1 = render("DXB-01", "none")
    doc = {"place_id": v1["place_id"], "name": "Dubai Mall",
           "formatted_address": "Downtown Dubai, UAE",
           "city": v1["city"], "country": "United Arab Emirates", "country_code": "AE",
           "lat": v1["lat"], "lng": v1["lng"], "distance_km": v1["distance_km"], "eta_minutes": 18,
           "open_now": True, "rating": 4.7}
    return json.dumps(doc, indent=2) + "\n"


def _write_live(text: str) -> None:
    tmp = LIVE_FILE.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(LIVE_FILE)                          # atomic: an editor or a request never sees half a file


def _parse(text: str) -> tuple[dict | None, str | None]:
    if len(text) > LIVE_MAX:
        return None, f"too long (over {LIVE_MAX} characters)"
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as e:
        return None, f"JSON error on line {e.lineno}: {e.msg}"
    if not isinstance(obj, dict):
        return None, "the response must be a JSON object { ... }"
    return obj, None


def live_state() -> dict:
    """Re-read the file when it changed on disk; keep serving the last valid version if it is broken."""
    if not LIVE_FILE.exists():
        _write_live(live_default())
    mtime = LIVE_FILE.stat().st_mtime_ns
    if mtime != _live["mtime"]:
        text = LIVE_FILE.read_text(encoding="utf-8")
        obj, err = _parse(text)
        _live.update(mtime=mtime, error=err, text=text)
        if obj is not None:
            _live["valid"] = obj
        elif _live["valid"] is None:
            _live["valid"] = json.loads(live_default())
    return _live

# Real-world cases shown on the demo page, each making one point. "result" is what the hybrid did in the
# recorded evaluation (eval/results_realworld_gemini_hybrid_final.json); live runs can differ.
REPLAYS = [
    ("rw-26d903894a", "rules", "Renamed with a similar name: the rules handle it."),
    ("rw-289a2736aa", "model", "The rules can't link fileSize to size; the model has to."),
    ("rw-921363595a", "model", "instance_count became device_count: a change of wording, same meaning."),
    ("rw-c27a1cfcd1", "model", "refusalReason became reason."),
    ("rw-a865cccf29", "rules", "The field moved to another place in the response."),
    ("rw-a10845b2fe", "refuse", "maxTransactions is gone; score means something else. Correct answer: refuse."),
    ("rw-27ec32631b", "refuse", "rpc_client is gone; description is a different field. Correct answer: refuse."),
    ("rw-0faa4cea7d", "miss", "A key became a certificate. Correct answer: refuse. Our rules got this wrong."),
]
_REPLAY_CACHE: dict | None = None


def _replays() -> dict:
    """Load the cases once, lazily (only the demo page uses them)."""
    global _REPLAY_CACHE
    if _REPLAY_CACHE is None:
        import json
        import pathlib
        from eval.realworld import LABELLED, to_case
        meta = {}
        for line in LABELLED.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            meta[r["id"]] = r
        _REPLAY_CACHE = {}
        for cid, result, story in REPLAYS:
            r = meta.get(cid)
            c = to_case(r) if r else None
            if not c:
                continue
            ch = r["change"]
            _REPLAY_CACHE[cid] = {
                "id": cid, "api": r["api"], "versions": r["versions"], "endpoint": ch.get("sample_endpoint", ""),
                "old": ch["old"], "new": ch["new"], "kind": ch["kind"], "contract": c["contract"],
                "expected": c["expected"], "truth": None if c["expected"] == "safe_stop" else c["truth"][ch["old"]],
                "result": result, "story": story, "v1": c["v1"], "v2": c["v2"]}
    return _REPLAY_CACHE
FIELDS = ("city", "lat", "lng", "distance_km")
NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,39}$")
CITIES = {"DXB-01": ("Dubai", 25.2048, 55.2708), "SHJ-07": ("Sharjah", 25.3463, 55.4209),
          "AUH-03": ("Abu Dhabi", 24.4539, 54.3773)}


def render(place_id: str, mode: str) -> dict:
    city, lat, lng = CITIES.get(place_id, ("Dubai", 25.2, 55.27))
    dist = round(abs(lat - 25.2) * 111 + 12.4, 2)
    base = {"place_id": place_id, "city": city, "lat": lat, "lng": lng, "distance_km": dist}
    if mode in ("rename", "combo"):
        base["province"] = base.pop("city")
    if mode in ("nest", "combo"):
        base["location"] = {"lat": base.pop("lat"), "lng": base.pop("lng")}
    if mode == "type":
        base["distance_km"] = f"{dist:.2f}"
    if mode in ("unit", "combo"):
        base["distance_m"] = round(base.pop("distance_km") * 1000)
    if mode == "remove":
        base.pop("city")
    if mode == "ambiguous":
        c = base.pop("city")
        base["province"], base["locality"] = f"{c} Emirate", c
    if mode == "decoy":
        c = base.pop("city")
        base["town"], base["city_code"] = c, place_id.split("-")[0]
    if mode == "custom" and STATE["custom"]:
        c = STATE["custom"]
        v = base.pop(c["field"])
        base[c["name"]] = (f"{v:.2f}" if isinstance(v, float) else str(v)) if c["as_text"] else v
    if mode == "relabel":
        base["route_length_km"] = f"{base.pop('distance_km'):.2f}"
    if mode == "silent_unit":
        base["distance_km"] = round(dist * 1000, 1)
    return base


@app.get("/geocode")
def geocode(place_id: str = Query("DXB-01")):
    if STATE["mode"] == "auth":
        return JSONResponse({"detail": "API key expired"}, status_code=401)
    if STATE["mode"] == "outage":
        return JSONResponse({"detail": "backend unavailable"}, status_code=503)
    if STATE["mode"] == "live":
        v = live_state()["valid"]
        if place_id == v.get("place_id", "DXB-01"):   # the edited response is one place's; others stay normal
            return v
        return render(place_id, "none")
    return render(place_id, STATE["mode"])


@app.get("/admin/truth")
def truth(place_id: str = Query("DXB-01")):
    """The place's real, unchanged values: the demo page uses them to show when an app is silently given
    wrong data (swapped coordinates, metres or miles under the km name) instead of a green tick."""
    return render(place_id, "none")


@app.get("/admin/live")
def get_live():
    st = live_state()
    return {"text": st["text"], "error": st["error"], "version": str(st["mtime"]), "mode": STATE["mode"]}


@app.post("/admin/live")
def set_live(body: dict):
    """Save the edited response (the page's Send button) and switch the provider to live mode."""
    text = body.get("text")
    if not isinstance(text, str):
        return JSONResponse({"detail": "text must be a string"}, status_code=400)
    _, err = _parse(text)
    if err:
        return JSONResponse({"detail": err}, status_code=400)      # the file is left as it was
    _write_live(text if text.endswith("\n") else text + "\n")
    STATE["mode"] = "live"
    return get_live()


@app.post("/admin/live/reset")
def reset_live():
    _write_live(live_default())
    STATE["mode"] = "live"
    return get_live()


MODES = ["none", "rename", "nest", "type", "unit", "combo", "remove", "ambiguous", "decoy", "silent_unit",
         "relabel", "auth", "outage"]          # plus "custom" (the rename box) and "live" (the Edit JSON tab)


@app.post("/admin/drift")
def set_drift(body: dict):
    mode = body.get("mode", "none")
    if mode == "custom":
        field, name = body.get("field"), str(body.get("name", "")).strip()
        if field not in FIELDS:
            return JSONResponse({"detail": f"field must be one of {list(FIELDS)}"}, status_code=400)
        if not NAME.match(name):
            return JSONResponse({"detail": "name: letters, digits and _ only, up to 40, not starting with a digit"},
                                status_code=400)
        if name == field or name in FIELDS or name == "place_id":
            return JSONResponse({"detail": f"'{name}' is already a field; pick a new name"}, status_code=400)
        STATE["custom"] = {"field": field, "name": name, "as_text": bool(body.get("as_text"))}
        STATE["mode"] = "custom"
        return {"mode": "custom", "custom": STATE["custom"]}
    if mode not in MODES + ["live"]:
        return JSONResponse({"detail": f"unknown mode; use one of {MODES}"}, status_code=400)
    STATE["mode"] = mode
    return {"mode": mode}


@app.get("/admin/replays")
def list_replays():
    return [{k: v for k, v in c.items() if k not in ("v1", "v2")} for c in _replays().values()]


@app.post("/admin/replay")
def set_replay(body: dict):
    cid, stage = body.get("id"), body.get("stage")
    if cid not in _replays() or stage not in ("before", "after"):
        return JSONResponse({"detail": "id must be a listed replay and stage before or after"}, status_code=400)
    STATE["replay"][cid] = stage
    return {"id": cid, "stage": stage}


@app.get("/replay/{cid}/{run}")
def replay(cid: str, run: str):
    """One real API, before or after its version change. `run` only makes each demo run a fresh endpoint."""
    c = _replays().get(cid)
    if not c:
        return JSONResponse({"detail": "unknown replay"}, status_code=404)
    return c["v2"] if STATE["replay"].get(cid) == "after" else c["v1"]


@app.get("/admin/drift")
def get_drift():
    """Current mode and all modes, so a demo page can build its buttons."""
    return {"mode": STATE["mode"], "modes": MODES, "custom": STATE["custom"]}
