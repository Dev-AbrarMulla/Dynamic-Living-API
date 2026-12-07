"""Section 1 - Consumer contract: the shape the client app expects, plus validation and flattening."""
import hashlib
import json
from typing import Any

# What the client (Careem) depends on. Dotted path -> python type name.
DEFAULT_CONTRACT: dict[str, str] = {
    "city": "str",
    "lat": "float",
    "lng": "float",
    "distance_km": "float",
}

_TYPES = {"str": str, "float": (int, float), "int": int, "bool": bool}


def flatten(obj: Any, prefix: str = "") -> dict[str, Any]:
    """{"a": {"b": 1}} -> {"a.b": 1}. Lists are kept as leaves."""
    out: dict[str, Any] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                out.update(flatten(v, p))
            else:
                out[p] = v
    return out


def get_path(obj: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(obj, dict) or part not in obj:
            raise KeyError(path)
        obj = obj[part]
    return obj


def set_path(obj: dict, path: str, value: Any) -> None:
    parts = path.split(".")
    for part in parts[:-1]:
        obj = obj.setdefault(part, {})
    obj[parts[-1]] = value


def violations(payload: Any, contract: dict[str, str]) -> list[dict]:
    """Return a list of contract violations (empty list == payload is valid)."""
    errs = []
    for path, tname in contract.items():
        try:
            v = get_path(payload, path)
        except KeyError:
            errs.append({"field": path, "kind": "missing"})
            continue
        t = _TYPES[tname]
        if isinstance(v, bool) and tname != "bool" or not isinstance(v, t):
            errs.append({"field": path, "kind": "type", "expected": tname, "got": type(v).__name__})
    return errs


def semantic_violations(payload: Any, contract: dict[str, str], history: list[dict] | dict | None,
                        slack: float = 20.0) -> list[dict]:
    """Shape can be right while meaning is wrong (km silently become metres). For each numeric field,
    compare against the range seen in recent known-good responses; a value more than `slack`x outside
    that range is flagged, with the power-of-ten factor that brings it back into range."""
    if isinstance(history, dict):
        history = [history]
    if not history:
        return []
    errs = []
    for path, tname in contract.items():
        if tname not in ("float", "int"):
            continue
        olds = []
        for h in history:
            try:
                v = get_path(h, path)
            except KeyError:
                continue
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v:
                olds.append(abs(v))
        try:
            new = get_path(payload, path)
        except KeyError:
            continue
        if not olds or not isinstance(new, (int, float)) or isinstance(new, bool) or not new:
            continue
        signs = {v > 0 for v in olds_signed(history, path)}
        if len(signs) == 1 and (new > 0) not in signs:
            errs.append({"field": path, "kind": "sign", "value": new})
            continue
        lo, hi, a = min(olds), max(olds), abs(new)
        if a > hi * slack or a < lo / slack:
            factor = next((f for f in (0.001, 1000, 0.01, 100) if lo / 2 <= a * f <= hi * 2), None)
            errs.append({"field": path, "kind": "magnitude", "range": [lo, hi], "value": new, "factor": factor})
    return errs


def olds_signed(history: list[dict], path: str) -> list[float]:
    out = []
    for h in history:
        try:
            v = get_path(h, path)
        except KeyError:
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v:
            out.append(v)
    return out


# Per-field value rules (optional, set per endpoint as "value_rules"):
#   min / max : hard bounds the real world cannot exceed (latitude is within +-90, a distance is not negative)
#   stable    : for the SAME request (same query), the value may move by at most this fraction of its last
#               known-good value. Catches changes that keep the name, the type and a plausible magnitude:
#               swapped lat/lng, kilometres silently replaced by miles.
DEFAULT_VALUE_RULES: dict[str, dict[str, float]] = {
    "lat": {"min": -90, "max": 90, "stable": 0.02},
    "lng": {"min": -180, "max": 180, "stable": 0.02},
    "distance_km": {"min": 0, "max": 20100, "stable": 0.25},
}


def check_value_rules(rules: Any, contract: dict[str, str]) -> dict[str, dict[str, float]]:
    """Validate rules supplied by an admin: known numeric contract fields, numeric limits only."""
    if not isinstance(rules, dict):
        raise ValueError("value_rules must be an object")
    clean: dict[str, dict[str, float]] = {}
    for path, r in rules.items():
        if contract.get(path) not in ("float", "int"):
            raise ValueError(f"value_rules: '{path}' is not a numeric field of the contract")
        if not isinstance(r, dict) or not r or set(r) - {"min", "max", "stable"}:
            raise ValueError(f"value_rules['{path}'] may only hold min, max, stable")
        for k, v in r.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
                raise ValueError(f"value_rules['{path}'].{k} must be a number")
        if "stable" in r and r["stable"] < 0:
            raise ValueError(f"value_rules['{path}'].stable must be >= 0")
        if "min" in r and "max" in r and r["min"] > r["max"]:
            raise ValueError(f"value_rules['{path}']: min is above max")
        clean[path] = dict(r)
    return clean


def rule_violations(payload: Any, rules: dict | None, previous: dict | None = None) -> list[dict]:
    """Check numeric fields against their value rules. `previous` holds the last known-good values returned
    for this exact request ({field: value}); it is what the `stable` rule compares against."""
    if not rules:
        return []
    errs = []
    for path, r in rules.items():
        try:
            v = get_path(payload, path)
        except KeyError:
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        if ("min" in r and v < r["min"]) or ("max" in r and v > r["max"]):
            errs.append({"field": path, "kind": "range", "value": v, "min": r.get("min"), "max": r.get("max")})
            continue
        old = (previous or {}).get(path)
        if "stable" in r and isinstance(old, (int, float)) and not isinstance(old, bool):
            if abs(v - old) > r["stable"] * max(abs(old), 1.0):
                errs.append({"field": path, "kind": "unstable", "value": v, "was": old, "allowed_change": r["stable"]})
    return errs


def classify_status(status: int) -> str:
    """Errors that are NOT schema drift must never be 'healed'."""
    if status < 400:
        return "ok"
    return {401: "auth", 403: "auth", 404: "not_found", 429: "rate_limited"}.get(
        status, "server_error" if status >= 500 else "client_error")


def fingerprint(payload: Any) -> str:
    """Hash of a payload's *shape* (paths + types), so evidence shows exactly when the schema changed."""
    shape = sorted((k, type(v).__name__) for k, v in flatten(payload).items()) if isinstance(payload, dict) else []
    return hashlib.sha256(json.dumps(shape).encode()).hexdigest()[:12]


def change_key(payload: Any, errs: list[dict]) -> str:
    """Identity of a CHANGE: the payload's shape plus what is wrong with it (field, kind, factor). A value-only
    change (swapped lat/lng, a latitude of 95, metres under a km name) keeps the shape, so the shape alone would
    give two different changes the same key and replay one decision (or one held proposal) for the other."""
    wrong = sorted((str(e.get("field")), str(e.get("kind")), str(e.get("factor"))) for e in errs)
    return fingerprint(payload) + hashlib.sha256(json.dumps(wrong).encode()).hexdigest()[:8]
