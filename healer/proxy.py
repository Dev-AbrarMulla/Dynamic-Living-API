"""Interceptor proxy: sits between the client app and the upstream API.

RESPONSE side (any method)
   valid                -> pass through (and remember as known-good)
   invalid + adapter    -> apply active adapter -> valid? serve healed : rollback + re-heal
   invalid, no adapter  -> reasoner proposes mapping -> confidence gate -> validate -> activate,
                           serve healed, write patch/PR in background
   cannot heal safely   -> 502 with a structured error (fail closed, never serve guessed data)
REQUEST side (POST/PUT/PATCH with JSON body) - see request_repair.py
   400/422 naming fields, on a request shape that worked before (or a changed OpenAPI)
                        -> plan -> validate -> retry once (same Idempotency-Key) -> verify -> keep or roll back
NOT DRIFT: 401/403 (credential; failover to another configured key only), 404, 429 (failover / pass
through), 5xx, business-rule errors and invalid input against an unchanged contract.
HEALER_MODE=shadow      -> detect and propose, but never serve a healed payload or retry a repaired request
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from . import patcher, reasoner, request_repair
from .adapter import Registry
from .contract import (DEFAULT_CONTRACT, DEFAULT_VALUE_RULES, check_value_rules, classify_status, flatten,
                       get_path, rule_violations, semantic_violations, violations)
from .security import (MAX_BODY, STRIP_HEADERS, CredentialVault, EgressError, RateLimiter, check_upstream_base,
                       redact, require_admin, safe_path)

MIN_CONF = float(os.getenv("HEALER_MIN_CONFIDENCE", "0.6"))
MODE = os.getenv("HEALER_MODE", "active")  # active | shadow
# Human review: a fix whose weakest field is below this confidence is HELD (not served, not activated) until an
# admin approves it. 0 (default) = off. Example: HEALER_APPROVAL_BELOW=0.9
APPROVAL_BELOW = float(os.getenv("HEALER_APPROVAL_BELOW", "0"))
REJECT_TTL = float(os.getenv("HEALER_REJECT_TTL", "60"))
_raw_up = os.getenv("HEALER_UPSTREAMS")
UPSTREAMS: dict[str, str] = json.loads(_raw_up) if _raw_up else {"default": os.getenv("UPSTREAM_URL", "http://localhost:9000")}
for _n, _u in UPSTREAMS.items():
    UPSTREAMS[_n] = check_upstream_base(_u)   # refuse to start with an unsafe upstream

app = FastAPI(title="Living API interceptor proxy")

# Browser front ends (the demo UI) run on another port, so the browser needs CORS permission.
# Off unless HEALER_CORS_ORIGINS lists the exact origins, e.g. "http://localhost:5173,http://127.0.0.1:5500".
_cors = [o.strip() for o in os.getenv("HEALER_CORS_ORIGINS", "").split(",") if o.strip()]
if _cors:
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(CORSMiddleware, allow_origins=_cors, allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                       allow_headers=["Authorization", "Content-Type"],
                       expose_headers=["X-Living-API-Healed", "X-Living-API-Category",
                                       "X-Living-API-Request-Repaired"])
reg = Registry(os.getenv("HEALER_DB", "healer.db"), MIN_CONF)
vault = CredentialVault()
heal_limiter = RateLimiter(int(os.getenv("HEALER_MAX_HEALS_PER_MIN", "30")))
heal_lock = threading.Lock()
REJECTED: dict[str, tuple[float, dict]] = {}   # schema fingerprint -> (time, reason): don't re-ask the LLM
_resolved: dict[str, float] = {}               # upstream -> last time its DNS was re-checked
STATS = {"requests": 0, "passed": 0, "healed": 0, "request_repaired": 0, "failed": 0, "not_drift": 0,
         "credential_failover": 0, "blocked": 0, "held_for_review": 0, "heal_ms": []}

_default = reg.endpoint("GET /geocode")
if not _default:
    reg.save_endpoint("GET /geocode", {"upstream": "default", "response_contract": DEFAULT_CONTRACT,
                                       "value_rules": DEFAULT_VALUE_RULES})
elif "value_rules" not in _default and _default.get("response_contract") == DEFAULT_CONTRACT:
    reg.save_endpoint("GET /geocode", {**_default, "value_rules": DEFAULT_VALUE_RULES})   # older database


def fingerprint(payload: Any) -> str:
    """Hash of a payload's *shape* (paths + types), so evidence shows exactly when the schema changed."""
    shape = sorted((k, type(v).__name__) for k, v in flatten(payload).items()) if isinstance(payload, dict) else []
    return hashlib.sha256(json.dumps(shape).encode()).hexdigest()[:12]


# ============================================================================ response-side healing
def _req_id(r: httpx.Response) -> str:
    """Identity of the exact request (its sorted query string): 'same request' for the stable-value rule."""
    try:
        q = sorted(r.request.url.params.multi_items())
    except RuntimeError:          # a response built without a request (tests)
        return ""
    return hashlib.sha256(json.dumps(q).encode()).hexdigest()[:16]


def _heal(endpoint: str, payload: dict, contract: dict, errs: list, rules: dict | None = None,
          previous: dict | None = None) -> tuple[dict | None, dict]:
    good, hist = reg.last_good(endpoint), reg.history(endpoint)
    with heal_lock:  # one heal at a time per process; re-check in case another request already healed
        act = reg.active(endpoint)
        if act:
            healed, e2 = reg.try_adapter(payload, act["mappings"], contract, hist, rules, previous)
            if healed is not None and not e2:
                return healed, {"adapter": act["id"], "reused": True}
            reg.log(endpoint, "adapter_failed", {"adapter": act["id"], "errors": e2})
            reg.rollback(endpoint)
            prev = reg.active(endpoint)
            if prev:
                healed, e3 = reg.try_adapter(payload, prev["mappings"], contract, hist, rules, previous)
                if healed is not None and not e3:
                    return healed, {"adapter": prev["id"], "rolled_back": True}
        fp = endpoint + fingerprint(payload)
        if fp in REJECTED and time.time() - REJECTED[fp][0] < REJECT_TTL:
            return None, {**REJECTED[fp][1], "cached": True}
        prior = reg.proposal_for(endpoint, fp)   # this exact change already waits for (or was refused by) a human
        if prior and prior["status"] in ("pending", "rejected"):
            reason = "pending_approval" if prior["status"] == "pending" else "rejected_by_reviewer"
            return None, {"reason": reason, "proposal": prior["id"], "mappings": prior["mappings"], "cached": True,
                          "why": "rolled_back" if reg.is_blocked(endpoint, prior["mappings"]) else "low_confidence"}
        if not heal_limiter.allow():
            reg.log(endpoint, "heal_rejected", {"reason": "heal rate limit"})
            return None, {"reason": "heal_rate_limited"}
        t0 = time.perf_counter()
        mappings, engine = reasoner.propose(contract, errs, payload, good)
        ms = (time.perf_counter() - t0) * 1000
        STATS["heal_ms"].append(ms)
        low = [m for m in mappings if m["confidence"] < MIN_CONF or not m.get("source")]
        if low:
            REJECTED[fp] = (time.time(), {"reason": "low_confidence", "mappings": mappings})
            reg.log(endpoint, "heal_rejected", {**REJECTED[fp][1], "engine": engine})
            return None, REJECTED[fp][1]
        healed, e4 = reg.try_adapter(payload, mappings, contract, hist, rules, previous)
        if healed is None or e4:
            REJECTED[fp] = (time.time(), {"reason": "validation", "errors": e4, "mappings": mappings})
            reg.log(endpoint, "heal_rejected", {**REJECTED[fp][1], "engine": engine})
            return None, REJECTED[fp][1]
        if MODE == "shadow":
            reg.log(endpoint, "shadow_proposal", {"engine": engine, "mappings": mappings})
            return None, {"reason": "shadow_mode", "mappings": mappings}
        weakest = min(m["confidence"] for m in mappings) if mappings else 1.0
        rolled_back = reg.is_blocked(endpoint, mappings)
        if rolled_back or (APPROVAL_BELOW > 0 and weakest < APPROVAL_BELOW):
            pid = reg.add_proposal(endpoint, fp, mappings, engine)
            STATS["held_for_review"] += 1
            reg.log(endpoint, "held_for_review", {"proposal": pid, "engine": engine, "weakest_confidence": weakest,
                                                  "needs": APPROVAL_BELOW, "mappings": mappings,
                                                  "why": "rolled_back" if rolled_back else "low_confidence"})
            return None, {"reason": "pending_approval", "proposal": pid, "mappings": mappings,
                          "why": "rolled_back" if rolled_back else "low_confidence"}
        aid = reg.activate(endpoint, mappings, engine)
        reg.log(endpoint, "healed", {"adapter": aid, "engine": engine, "ms": round(ms, 1), "mappings": mappings,
                                     "fingerprint_before": fingerprint(good or {}),
                                     "fingerprint_after": fingerprint(payload)})
        threading.Thread(target=lambda: reg.log(endpoint, "patch",
                                                patcher.write_patch(aid, endpoint, mappings)), daemon=True).start()
        return healed, {"adapter": aid, "engine": engine}


# ============================================================================ upstream I/O
def _upstream_base(name: str) -> str:
    base = UPSTREAMS.get(name)
    if not base:
        raise EgressError(f"unknown upstream {name!r}")
    if time.time() - _resolved.get(name, 0) > 60:  # re-check DNS periodically (rebinding defence)
        check_upstream_base(base)
        _resolved[name] = time.time()
    return base


async def _send(c: httpx.AsyncClient, method: str, url: str, params, headers: dict, body: Any,
                group: str | None, skip: set[str] = frozenset()) -> tuple[httpx.Response, str | None]:
    cred, alias = vault.headers(group, skip)
    r = await c.request(method, url, params=params, headers={**headers, **cred},
                        content=json.dumps(body) if body is not None else None)
    if len(r.content) > MAX_BODY * 8:
        raise EgressError("upstream response too large")
    return r, alias


def _num(payload: dict, path: str) -> Any:
    try:
        return get_path(payload, path)
    except KeyError:
        return None


def _json(r: httpx.Response) -> Any:
    try:
        return r.json()
    except ValueError:
        return None


def _credential_category(r: httpx.Response) -> str:
    text = r.text[:300].lower()
    if r.status_code == 401:
        return "credential_expired" if "expired" in text else "credential_invalid"
    return "rate_limited" if r.status_code == 429 else classify_status(r.status_code)


async def _fetch_openapi(c, base, cfg) -> dict | None:
    if not cfg.get("openapi_path"):
        return None
    try:
        r = await c.get(base + safe_path(cfg["openapi_path"]))
        return r.json() if r.status_code == 200 and len(r.content) < MAX_BODY * 8 else None
    except (httpx.HTTPError, ValueError, EgressError):
        return None


def _out(r: httpx.Response, extra: dict | None = None) -> Response:
    h = {k: v for k, v in r.headers.items() if k.lower() in ("content-type", "retry-after", "location", "etag")}
    return Response(r.content, status_code=r.status_code, headers={**h, **(extra or {})})


# ============================================================================ main route
@app.api_route("/proxy/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy(path: str, request: Request):
    return await _handle("default", path, request)


@app.api_route("/u/{upstream}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_named(upstream: str, path: str, request: Request):
    return await _handle(upstream, path, request)


async def _handle(upstream: str, path: str, request: Request):
    STATS["requests"] += 1
    method = request.method
    try:
        clean = safe_path(path)
        base = _upstream_base(upstream)
    except EgressError as e:
        STATS["blocked"] += 1
        reg.log(path[:100], "blocked", {"reason": str(e)})
        return JSONResponse({"error": "blocked", "detail": str(e)}, status_code=400)
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return JSONResponse({"error": "request body too large"}, status_code=413)
    body = None
    if raw:
        try:
            body = json.loads(raw)
        except ValueError:
            return JSONResponse({"error": "only JSON bodies are supported"}, status_code=415)
    key = f"{method} {clean}"
    cfg = reg.endpoint(key) or {}
    if cfg and cfg.get("upstream", "default") != upstream:
        cfg = {}
    group = cfg.get("credential_group")
    headers = {k: v for k, v in request.headers.items() if k.lower() not in STRIP_HEADERS}
    headers["content-type"] = "application/json"
    if method != "GET":
        headers.setdefault("idempotency-key", hashlib.sha256(raw + str(time.time_ns()).encode()).hexdigest()[:32])
    url = base + clean
    params = dict(request.query_params)

    # request adapter learned earlier
    client_body = body
    req_adapter = reg.active(key + "#req") if isinstance(body, dict) else None
    if req_adapter:
        try:
            body = request_repair.apply(client_body, req_adapter["mappings"])
        except (KeyError, ValueError, TypeError):
            body = client_body
            req_adapter = None

    async with httpx.AsyncClient(timeout=float(os.getenv("HEALER_UPSTREAM_TIMEOUT", "15")),
                                 follow_redirects=False) as c:
        try:
            r, alias = await _send(c, method, url, params, headers, body, group)
            # ---- credentials: never "repaired", failover only to another configured key
            if r.status_code in (401, 429) and alias:
                cat = _credential_category(r)
                reg.log(key, "credential_problem", {"alias": alias, "category": cat})
                ra = r.headers.get("retry-after")
                if vault.report(group, alias, cat, float(ra) if ra and ra.isdigit() else None):
                    r2, alias2 = await _send(c, method, url, params, headers, body, group, {alias})
                    if alias2:
                        STATS["credential_failover"] += 1
                        reg.log(key, "credential_failover", {"from": alias, "to": alias2, "status": r2.status_code})
                        r = r2
            # ---- request-side drift
            if r.status_code in (400, 422) and isinstance(client_body, dict) and cfg:
                result = await _repair_request(c, key, cfg, base, url, params, headers, client_body, r,
                                               bool(req_adapter), group)
                if result is not None:
                    return result
        except EgressError as e:
            STATS["blocked"] += 1
            return JSONResponse({"error": "blocked", "detail": str(e)}, status_code=502)
        except httpx.HTTPError as e:
            STATS["not_drift"] += 1
            reg.log(key, "not_drift", {"category": "network", "error": type(e).__name__})
            return JSONResponse({"error": "upstream_unreachable"}, status_code=504)

    if r.status_code >= 300:
        kind = classify_status(r.status_code)
        STATS["not_drift"] += 1
        reg.log(key, "not_drift", {"status": r.status_code, "category": kind})
        return _out(r, {"X-Living-API-Category": kind})
    if isinstance(client_body, dict):
        reg.remember_request_ok(key, fingerprint(client_body))
    return _check_response(key, cfg, r)


def _check_response(key: str, cfg: dict, r: httpx.Response, extra: dict | None = None):
    contract = cfg.get("response_contract")
    payload = _json(r)
    if not contract or not isinstance(payload, dict):
        STATS["passed"] += 1
        return _out(r, extra)
    rules = cfg.get("value_rules")
    rid = _req_id(r) if rules else ""
    previous = reg.request_values(key, rid) if rules else None
    errs = (violations(payload, contract) or semantic_violations(payload, contract, reg.history(key))
            or rule_violations(payload, rules, previous))
    if not errs:
        STATS["passed"] += 1
        reg.remember_good(key, payload)
        if rules:
            vals = {p: _num(payload, p) for p in rules}
            reg.remember_request_values(key, rid, {p: v for p, v in vals.items()
                                                   if isinstance(v, (int, float)) and not isinstance(v, bool)})
        return _out(r, extra)
    reg.log(key, "drift", {"errors": errs})
    healed, info = _heal(key, payload, contract, errs, rules, previous)
    if info.get("reused") or info.get("rolled_back"):        # a saved fix answered: say so in the log
        reg.log(key, "reused", {"adapter": info["adapter"]})
    elif info.get("cached"):                                  # a decision made earlier for this exact change
        reg.log(key, "refused_again", {k: info[k] for k in ("reason", "proposal") if k in info})
    if healed is None:
        STATS["failed"] += 1
        return JSONResponse({"error": "upstream_schema_drift", "detail": redact(info), "violations": errs},
                            status_code=502)
    STATS["healed"] += 1
    return JSONResponse(healed, status_code=r.status_code,
                        headers={**(extra or {}), "X-Living-API-Healed": str(info.get("adapter"))})


async def _repair_request(c, key, cfg, base, url, params, headers, client_body, r, adapter_was_used, group):
    """Returns a Response if this was handled as request drift, or None to fall through (not drift)."""
    rkey = key + "#req"
    errs = request_repair.field_errors(_json(r))
    if not any(e["kind"] in ("missing", "extra", "type") for e in errs):
        if errs:
            reg.log(key, "not_drift", {"category": "value_rule", "errors": errs})
        return None            # business rule, or a value rule (e.g. quantity <= 2) on a known shape: not drift
    doc = await _fetch_openapi(c, base, cfg)
    spec = request_repair.openapi_fields(doc, key.split(" ", 1)[1], key.split(" ", 1)[0]) if doc else None
    worked_before = reg.request_ok(key, fingerprint(client_body))
    named = {e["field"] for e in errs}
    sent = set(flatten(client_body))
    spec_changed = bool(spec) and bool(((named - sent) & set(spec)) or (sent - set(spec)))
    if not (worked_before or adapter_was_used or spec_changed):
        reg.log(key, "not_drift", {"category": "invalid_input", "errors": errs})
        return None                                        # the client's own invalid input
    if adapter_was_used:
        reg.log(key, "adapter_failed", {"side": "request", "errors": errs})
        reg.rollback(rkey)
    reg.log(key, "request_drift", {"errors": errs, "openapi": bool(spec)})
    fp = rkey + json.dumps(errs, sort_keys=True)
    if fp in REJECTED and time.time() - REJECTED[fp][0] < REJECT_TTL:
        return JSONResponse({"error": "upstream_request_drift", "detail": REJECTED[fp][1]}, status_code=502)
    if not heal_limiter.allow():
        return JSONResponse({"error": "upstream_request_drift", "detail": "heal rate limit"}, status_code=502)
    t0 = time.perf_counter()
    plan = request_repair.propose(client_body, errs, spec)
    reasons = request_repair.validate(plan, client_body, errs, spec)
    ms = (time.perf_counter() - t0) * 1000
    STATS["heal_ms"].append(ms)
    if reasons:
        STATS["failed"] += 1
        REJECTED[fp] = (time.time(), {"reason": "rejected", "why": reasons, "plan": plan})
        reg.log(key, "heal_rejected", {"side": "request", "why": reasons, "plan": plan})
        return JSONResponse({"error": "upstream_request_drift", "detail": redact(REJECTED[fp][1]),
                             "upstream_errors": errs}, status_code=502)
    if MODE == "shadow":
        reg.log(key, "shadow_proposal", {"side": "request", "plan": plan})
        return _out(r, {"X-Living-API-Category": "drift_shadow"})
    fixed = request_repair.apply(client_body, plan["mappings"])
    r2, _ = await _send(c, key.split(" ", 1)[0], url, params, headers, fixed, group)  # same Idempotency-Key
    if r2.status_code >= 300:
        STATS["failed"] += 1
        reg.log(key, "heal_rejected", {"side": "request", "why": f"retry returned {r2.status_code}", "plan": plan})
        return JSONResponse({"error": "upstream_request_drift", "detail": "repaired request was still rejected",
                             "upstream_status": r2.status_code, "upstream_errors":
                                 request_repair.field_errors(_json(r2))}, status_code=502)
    # business verification: echo + optional independent read-back
    read_back = None
    resp = _json(r2)
    if cfg.get("read_back") and isinstance(resp, dict) and resp.get("id") is not None:
        rb_path = cfg["read_back"].replace("{id}", str(resp["id"]))
        try:
            rb = await c.get(base + safe_path(rb_path), headers={k: v for k, v in headers.items()
                                                                    if k != "idempotency-key"})
            read_back = _json(rb) if rb.status_code == 200 else {"__status": rb.status_code}
        except (httpx.HTTPError, EgressError):
            read_back = {"__status": "unreachable"}
    problems = request_repair.verify(fixed, resp, read_back)
    if isinstance(read_back, dict) and "__status" in read_back:
        problems.append(f"read-back failed: {read_back['__status']}")
    if problems:
        STATS["failed"] += 1
        reg.log(key, "verification_failed", {"side": "request", "problems": problems, "plan": plan})
        reg.log(key, "rollback", {"side": "request", "reason": "verification failed; request NOT re-sent"})
        return JSONResponse({"error": "repair_verification_failed", "detail": problems}, status_code=502)
    aid = reg.activate(rkey, plan["mappings"], plan["engine"])
    STATS["request_repaired"] += 1
    reg.log(key, "healed", {"side": "request", "adapter": aid, "engine": plan["engine"], "ms": round(ms, 1),
                            "mappings": plan["mappings"], "verified": "read-back" if read_back else "echo"})
    threading.Thread(target=lambda: reg.log(key, "patch", patcher.write_request_patch(aid, key, plan["mappings"])),
                     daemon=True).start()
    return _check_response(key, cfg, r2, {"X-Living-API-Request-Repaired": str(aid)})


# ============================================================================ admin (token required)
admin = [Depends(require_admin)]


@app.post("/admin/endpoints", dependencies=admin)
def register_endpoint(cfg: dict):
    """{"method": "POST", "path": "/orders", "upstream": "default", "response_contract": {...},
        "openapi_path": "/openapi.json", "read_back": "/orders/{id}", "credential_group": "orders",
        "value_rules": {"price": {"min": 0, "max": 100000, "stable": 0.25}}}"""
    method = str(cfg.get("method", "GET")).upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        raise HTTPException(400, "bad method")
    try:
        path = safe_path(cfg["path"])
        if cfg.get("upstream", "default") not in UPSTREAMS:
            raise EgressError("unknown upstream")
        for k in ("openapi_path", "read_back"):
            if cfg.get(k):
                safe_path(cfg[k].replace("{id}", "x"))
    except (KeyError, EgressError) as e:
        raise HTTPException(400, str(e)) from e
    conf = {k: cfg[k] for k in ("upstream", "response_contract", "openapi_path", "read_back", "credential_group")
            if k in cfg}
    if "value_rules" in cfg:
        try:
            conf["value_rules"] = check_value_rules(cfg["value_rules"], conf.get("response_contract") or {})
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
    reg.save_endpoint(f"{method} {path}", conf)
    return {"registered": f"{method} {path}"}


@app.get("/admin/endpoints", dependencies=admin)
def list_endpoints():
    return reg.endpoints()


@app.get("/admin/credentials", dependencies=admin)
def credentials():
    return vault.summary()


@app.get("/admin/stats", dependencies=admin)
def stats():
    h = STATS["heal_ms"]
    from . import llm
    try:
        eng = llm.engine()
    except Exception:  # noqa: BLE001 - a misconfigured engine is reported, not raised, here
        eng = "unavailable"
    return {**{k: v for k, v in STATS.items() if k != "heal_ms"},
            "heals": len(h), "avg_heal_ms": round(sum(h) / len(h), 1) if h else None,
            "config": {"engine": eng, "min_confidence": MIN_CONF, "approval_below": APPROVAL_BELOW,
                       "rules_first": os.getenv("HEALER_RULES_FIRST", "1").lower() not in ("0", "false", "no", "off"),
                       "samples": llm.samples()}}


@app.get("/admin/events", dependencies=admin)
def events(limit: int = 50):
    return reg.events(min(limit, 5000))


@app.get("/admin/adapters", dependencies=admin)
def adapters():
    return reg.list()


@app.get("/admin/patches/{aid}", dependencies=admin)
def patch_file(aid: int):
    """The generated developer patch for adapter `aid` (the code a pull request would carry)."""
    d = patcher._outdir(None)
    code, md = d / f"adapter_{int(aid)}.py", d / f"adapter_{int(aid)}.md"
    if not code.exists():
        raise HTTPException(404, "no patch for this fix (yet)")
    return {"adapter": aid, "file": code.name, "code": code.read_text(encoding="utf-8"),
            "description": md.read_text(encoding="utf-8") if md.exists() else ""}


@app.get("/admin/proposals", dependencies=admin)
def proposals(status: str | None = None):
    """Fixes held for review. ?status=pending|approved|rejected"""
    if status not in (None, "pending", "approved", "rejected"):
        raise HTTPException(400, "status must be pending, approved or rejected")
    return reg.proposals(status)


def _decide(pid: int, status: str) -> dict:
    prop = reg.get_proposal(pid)
    if not prop:
        raise HTTPException(404, "no such proposal")
    if not reg.decide_proposal(pid, status):
        raise HTTPException(409, f"proposal {pid} was already {prop['status']}")
    return prop


@app.post("/admin/proposals/{pid}/approve", dependencies=admin)
def approve(pid: int):
    """Activate a held fix. It is still re-validated on every response it touches, like any other adapter."""
    prop = _decide(pid, "approved")
    reg.set_blocked(prop["endpoint"], prop["mappings"], False)       # a human has now vouched for it
    aid = reg.activate(prop["endpoint"], prop["mappings"], prop["engine"])
    reg.log(prop["endpoint"], "approved", {"proposal": pid, "adapter": aid, "engine": prop["engine"],
                                           "mappings": prop["mappings"], "approved_by": "admin"})
    threading.Thread(target=lambda: reg.log(prop["endpoint"], "patch",
                                            patcher.write_patch(aid, prop["endpoint"], prop["mappings"])),
                     daemon=True).start()
    return {"approved": pid, "adapter": aid}


@app.post("/admin/proposals/{pid}/reject", dependencies=admin)
def reject(pid: int):
    prop = _decide(pid, "rejected")
    reg.log(prop["endpoint"], "rejected_by_reviewer", {"proposal": pid, "mappings": prop["mappings"]})
    return {"rejected": pid}


@app.post("/admin/rollback", dependencies=admin)
def rollback(endpoint: str):
    """Step back one version. The fix that was in use is not re-created automatically: if the same change
    comes back, the same fix is held until a human approves it (GET /admin/proposals)."""
    cur = reg.active(endpoint)
    if cur:
        reg.set_blocked(endpoint, cur["mappings"], True)
    return {"rolled_back": cur["id"] if cur else None, "active": reg.rollback(endpoint)}


@app.get("/health/live")
def live():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def dashboard():
    # The page itself holds no data; it asks for the admin token and keeps it in sessionStorage only.
    return """<!doctype html><meta charset=utf-8><title>Living API</title>
<style>body{font:14px system-ui;margin:24px;max-width:1000px}pre{background:#f4f4f4;padding:8px;
white-space:pre-wrap}h1{color:#0a8f6a}.k{display:inline-block;margin-right:24px;font-size:18px}</style>
<h1>Living API - healer dashboard</h1><div id=s></div><h3>Events</h3><pre id=e></pre>
<script>let tok=sessionStorage.getItem('t');if(!tok){tok=prompt('Admin token');sessionStorage.setItem('t',tok)}
const H={headers:{Authorization:'Bearer '+tok}};
async function t(){const r=await fetch('/admin/stats',H);if(r.status==401){sessionStorage.removeItem('t');return}
const s=await r.json();
document.getElementById('s').innerHTML=Object.entries(s).map(([k,v])=>`<span class=k>${k}: <b>${v}</b></span>`).join('');
const e=await (await fetch('/admin/events?limit=25',H)).json();
document.getElementById('e').textContent=e.map(x=>new Date(x.ts*1000).toLocaleTimeString()+'  '+x.endpoint+'  '+x.kind+'  '+JSON.stringify(x.detail)).join('\\n');}
t();setInterval(t,1500)</script>"""
