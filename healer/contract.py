"""Section 1 - Consumer contract: the shape the client app expects, plus validation and flattening."""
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


def classify_status(status: int) -> str:
    """Errors that are NOT schema drift must never be 'healed' (idea adopted from ADAPTIX)."""
    if status < 400:
        return "ok"
    return {401: "auth", 403: "auth", 404: "not_found", 429: "rate_limited"}.get(
        status, "server_error" if status >= 500 else "client_error")
