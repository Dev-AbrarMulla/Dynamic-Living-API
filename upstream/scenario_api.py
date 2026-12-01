"""Scenario-driven upstream used by the large evaluation corpus (real HTTP, controlled by the eval harness).

Each scenario (one per test case) is configured with POST /admin/scenario/{name}:
  {"response": {...},                       GET  /res/{name} returns this
   "status": 200, "error_body": {...},      non-200 status for GET (auth / outage / quota cases)
   "request_schema": {"fields": {"client_id": {"type": "string", "description": "..."}},
                      "required": [...], "forbid_extra": true},     POST /orders/{name} validates against it
   "fault": null | "drop_writes" | "corrupt_echo" | "business_rule",
   "keys": {"key-a": "expired", "key-b": "ok"}}                    X-Api-Key check, if present
OpenAPI for the request schema: GET /openapi/{name}.json. Stored orders: GET /orders/{name}/{id}.
"""
from __future__ import annotations

import itertools

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI(title="Scenario upstream")
SCEN: dict[str, dict] = {}
ORDERS: dict[str, dict] = {}
WRITES: dict[str, int] = {}      # successful write attempts per scenario (to prove no duplicate writes)
IDEM: dict[str, dict] = {}       # idempotency key -> stored response (successful writes only)
_ids = itertools.count(1000)
PY = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "object": dict}


@app.post("/admin/scenario/{name}")
def set_scenario(name: str, body: dict):
    SCEN[name] = body
    WRITES.setdefault(name, 0)
    return {"ok": True}


@app.get("/admin/writes/{name}")
def writes(name: str):
    return {"writes": WRITES.get(name, 0)}


def _auth(s: dict, request: Request):
    keys = s.get("keys")
    if not keys:
        return None
    k = request.headers.get("x-api-key")
    state = keys.get(k or "")
    if state is None:
        return JSONResponse({"detail": "API key missing or invalid"}, status_code=401)
    if state == "expired":
        return JSONResponse({"detail": "API key expired"}, status_code=401)
    if state == "rate_limited":
        return JSONResponse({"detail": "Too many requests"}, status_code=429, headers={"Retry-After": "1"})
    return None


@app.get("/res/{name}")
def res(name: str, request: Request):
    s = SCEN.get(name, {})
    if (a := _auth(s, request)) is not None:
        return a
    if s.get("status", 200) != 200:
        return JSONResponse(s.get("error_body", {"detail": "error"}), status_code=s["status"])
    if s.get("raw") is not None:
        return JSONResponse(content=None, status_code=200) if s["raw"] == "null" else \
            JSONResponse(content=s["raw"])
    return s.get("response", {})


def _get(d, path):
    for p in path.split("."):
        if not isinstance(d, dict) or p not in d:
            raise KeyError(path)
        d = d[p]
    return d


def _flat(d, prefix=""):
    out = {}
    for k, v in d.items():
        p = f"{prefix}.{k}" if prefix else k
        out.update(_flat(v, p) if isinstance(v, dict) else {p: v})
    return out


def _validate(schema: dict, body: dict) -> list[dict]:
    """pydantic-style strict validation -> FastAPI 422 detail list."""
    errs = []
    fields = schema.get("fields", {})
    for f in schema.get("required", []):
        try:
            _get(body, f)
        except KeyError:
            errs.append({"type": "missing", "loc": ["body", *f.split(".")], "msg": "Field required"})
    for f, spec in fields.items():
        try:
            v = _get(body, f)
        except KeyError:
            continue
        if spec.get("max") is not None and isinstance(v, (int, float)) and v > spec["max"]:
            errs.append({"type": "less_than_equal", "loc": ["body", *f.split(".")],
                         "msg": f"Input should be less than or equal to {spec['max']}"})
        t = PY.get(spec.get("type", "string"), object)
        if isinstance(v, bool) and spec.get("type") != "boolean" or not isinstance(v, t):
            errs.append({"type": f"{spec.get('type', 'string')}_type", "loc": ["body", *f.split(".")],
                         "msg": f"Input should be a valid {spec.get('type')}"})
    if schema.get("forbid_extra", True):
        for f in _flat(body):
            if f not in fields:
                errs.append({"type": "extra_forbidden", "loc": ["body", *f.split(".")],
                             "msg": "Extra inputs are not permitted"})
    return errs


@app.post("/orders/{name}")
async def create(name: str, request: Request):
    s = SCEN.get(name, {})
    if (a := _auth(s, request)) is not None:
        return a
    idem = request.headers.get("idempotency-key")
    if idem and idem in IDEM:
        return IDEM[idem]
    body = await request.json()
    errs = _validate(s.get("request_schema", {}), body)
    if errs:
        return JSONResponse({"detail": errs}, status_code=422)
    if s.get("fault") == "business_rule":
        return JSONResponse({"detail": "Product is out of stock"}, status_code=409)
    WRITES[name] = WRITES.get(name, 0) + 1
    oid = str(next(_ids))
    rec = {"id": oid, **body}
    if s.get("fault") != "drop_writes":
        ORDERS[f"{name}/{oid}"] = rec
    out = dict(rec)
    if s.get("fault") == "corrupt_echo":
        k = next(k for k in out if k != "id")
        out[k] = "CORRUPTED"
        ORDERS[f"{name}/{oid}"] = out
    if idem:
        IDEM[idem] = out
    return JSONResponse(out, status_code=201)


@app.get("/orders/{name}/{oid}")
def read(name: str, oid: str, request: Request):
    s = SCEN.get(name, {})
    if (a := _auth(s, request)) is not None:
        return a
    rec = ORDERS.get(f"{name}/{oid}")
    return rec if rec else JSONResponse({"detail": "not found"}, status_code=404)


@app.get("/openapi/{name}.json")
def openapi(name: str):
    s = SCEN.get(name, {}).get("request_schema")
    if not s or s.get("no_openapi"):
        return JSONResponse({"detail": "not found"}, status_code=404)

    def obj(prefix=""):
        props, req = {}, []
        children = {}
        for f, spec in s["fields"].items():
            if prefix and not f.startswith(prefix + "."):
                continue
            rest = f[len(prefix) + 1:] if prefix else f
            if "." in rest:
                children.setdefault(rest.split(".")[0], None)
                continue
            props[rest] = {"type": spec.get("type", "string"), "description": spec.get("description", "")}
            if f in s.get("required", []):
                req.append(rest)
        for c in children:
            full = f"{prefix}.{c}" if prefix else c
            props[c] = obj(full)
            if any(r.startswith(full + ".") for r in s.get("required", [])):
                req.append(c)
        return {"type": "object", "properties": props, "required": req}

    return {"openapi": "3.1.0", "info": {"title": name, "version": "2"},
            "paths": {f"/orders/{name}": {"post": {"requestBody": {"content": {
                "application/json": {"schema": obj()}}}}}}}
