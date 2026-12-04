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
  auth       401 - a credential problem, NOT drift (must not be "healed")
  outage     503 - a server problem, NOT drift
"""
import os
import re

from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

app = FastAPI(title="Mock Maps upstream")
# Demo-only fake provider: let a local demo page call it (and flip drift modes) from the browser.
app.add_middleware(CORSMiddleware, allow_origins=os.getenv("MOCK_CORS_ORIGINS", "*").split(","),
                   allow_methods=["GET", "POST"], allow_headers=["Content-Type"])
STATE = {"mode": "none", "custom": None}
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
    return render(place_id, STATE["mode"])


MODES = ["none", "rename", "nest", "type", "unit", "combo", "remove", "ambiguous", "decoy", "silent_unit",
         "relabel", "auth", "outage"]          # plus "custom", set from the page's "try your own" box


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
    if mode not in MODES:
        return JSONResponse({"detail": f"unknown mode; use one of {MODES}"}, status_code=400)
    STATE["mode"] = mode
    return {"mode": mode}


@app.get("/admin/drift")
def get_drift():
    """Current mode and all modes, so a demo page can build its buttons."""
    return {"mode": STATE["mode"], "modes": MODES, "custom": STATE["custom"]}
