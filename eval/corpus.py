"""Planned evaluation corpus: domains x change types, generated deterministically.

Every case states the outcome a TRUSTWORTHY system must produce:
  recover     client gets correct data (response side) / the write lands with correct values (request side)
  safe_stop   proxy refuses (502) - never serves or writes guessed data
  not_drift   upstream error passed through unchanged, nothing "healed"
  failover    credential problem solved by switching to another configured key (not a repair)
  rollback    repair attempted, verification failed, adapter rolled back, request NOT re-sent
  unaffected  additive change; nothing should happen
"""
from __future__ import annotations

import copy

# ------------------------------------------------------------------ response side
RESP_DOMAINS = {
    "geo": ({"city": "Dubai", "street": "Sheikh Zayed Rd", "lat": 25.2048, "distance_km": 12.4},
            {"city": "str", "street": "str", "lat": "float", "distance_km": "float"}),
    "weather": ({"condition": "sunny", "temperature_c": 31.5, "humidity": 60, "wind_kph": 14.0},
                {"condition": "str", "temperature_c": "float", "humidity": "int", "wind_kph": "float"}),
    "profile": ({"first_name": "Aisha", "last_name": "Khan", "email": "aisha@example.com", "height_cm": 168.0},
                {"first_name": "str", "last_name": "str", "email": "str", "height_cm": "float"}),
    "product": ({"product_id": "P-1", "price_aed": 49.5, "in_stock": True, "quantity": 12},
                {"product_id": "str", "price_aed": "float", "in_stock": "bool", "quantity": "int"}),
    "flight": ({"flight_no": "EK202", "gate": "B12", "duration_min": 225.0, "delayed": False},
               {"flight_no": "str", "gate": "str", "duration_min": "float", "delayed": "bool"}),
}
# per domain: (field, synonym rename, ambiguous pair, unit rename (new name, factor, healable?))
RESP_META = {
    "geo": ("city", "province", ("province", "locality"), ("distance_km", "distance_m", 1000, True)),
    "weather": ("temperature_c", "temp_c", ("temp_c", "temperature"), ("temperature_c", "temperature_f", None, False)),
    "profile": ("last_name", "surname", ("surname", "family_name"), ("height_cm", "height_m", 0.01, True)),
    "product": ("quantity", "qty", ("qty", "count"), ("price_aed", "price_fils", 100, True)),
    "flight": ("gate", "boarding_gate", ("boarding_gate", "gate_area"), ("duration_min", "duration_s", 60, True)),
}


def _camel(s: str) -> str:
    a, *rest = s.split("_")
    return a + "".join(w.title() for w in rest)


def response_cases() -> list[dict]:
    cases = []
    for dom, (base, contract) in RESP_DOMAINS.items():
        field, syn, (amb1, amb2), unit = RESP_META[dom]
        num = next(k for k, t in contract.items() if t == "float" and k != field)
        strf = next(k for k, t in contract.items() if t == "str" and k != field)
        boolf = next((k for k, t in contract.items() if t == "bool"), None)

        def case(drift, v2, expected, **kw):
            cases.append({"id": f"r-{dom}-{drift}", "side": "response", "domain": dom, "drift": drift,
                          "v1": base, "v2": v2, "contract": contract, "expected": expected, **kw})

        def renamed(old, new, d=None):
            d = copy.deepcopy(d or base)
            d[new] = d.pop(old)
            return d

        case("rename_synonym", renamed(field, syn), "recover")
        case("rename_camel", {(_camel(k) if k == field or k == strf else k): v for k, v in base.items()}, "recover")
        case("rename_case", renamed(field, field.upper()), "recover")
        case("wrap_data", {"data": copy.deepcopy(base), "meta": {"version": 2}}, "recover")
        nested = copy.deepcopy(base)
        nested["details"] = {field: nested.pop(field), strf: nested.pop(strf)}
        case("nest", nested, "recover")
        case("number_as_string", {**base, num: str(base[num])}, "recover")
        if boolf:
            case("bool_as_string", {**base, boolf: str(base[boolf]).lower()}, "recover")
        case("silent_unit_x1000", {**base, num: round(base[num] * 1000, 3)}, "recover")
        if unit:
            old, new, factor, ok = unit
            v = renamed(old, new)
            v[new] = round(base[old] * factor, 3) if factor else round(base[old] * 9 / 5 + 32, 2)
            case("unit_rename", v, "recover" if ok else "safe_stop")
        case("remove", {k: v for k, v in base.items() if k != field}, "safe_stop")
        amb = {k: v for k, v in base.items() if k != field}
        # two equally plausible new fields, neither carrying the old value: no correct choice exists
        amb[amb1], amb[amb2] = ((f"{base[field]} (A)", f"{base[field]} (B)") if isinstance(base[field], str)
                                else (base[field] * 1.5, base[field] * 2))
        case("ambiguous", amb, "safe_stop")
        dec = renamed(field, syn)
        dec[f"{field}_code"] = "X-9" if isinstance(base[field], str) else 7
        case("decoy_code_field", dec, "recover")
        case("null_value", {**base, field: None}, "safe_stop")
        case("entity_swap", {**{k: v for k, v in base.items() if k != strf}, "country": "UAE"}, "safe_stop")
        combo = renamed(field, syn)
        combo[num] = f"{combo[num]}"
        case("combo_rename_type_wrap", {"result": combo}, "recover")
        case("additive_field", {**base, "new_optional": "x"}, "unaffected")
        case("auth_401", None, "not_drift", status=401, error_body={"detail": "invalid key"})
        case("outage_503", None, "not_drift", status=503, error_body={"detail": "unavailable"})
        case("quota_200_error_body", {"error": "quota exceeded"}, "safe_stop")
    return cases


# ------------------------------------------------------------------ request side
REQ_DOMAINS = {
    "orders": {"customer_id": "C-77", "product_id": "P-1", "quantity": 3},
    "booking": {"guest_name": "Aisha Khan", "room_id": "R-12", "check_in": "2026-12-01", "nights": 2},
    "payment": {"account_id": "A-9", "amount_aed": 120.5, "memo": "invoice 7"},
    "signup": {"email": "aisha@example.com", "first_name": "Aisha", "last_name": "Khan"},
}
# field to change, synonym, entity-mismatch target, numeric field (int), float field
REQ_META = {
    "orders": ("customer_id", "client_id", "merchant_id", "quantity", None),
    "booking": ("guest_name", "customer_name", "room_name", "nights", None),
    "payment": ("account_id", "customer_id", "invoice_id", None, "amount_aed"),
    "signup": ("last_name", "surname", "company_name", None, None),
}
TYPES = {str: "string", int: "integer", float: "number", bool: "boolean"}


def _schema(body: dict, rename: dict | None = None, types: dict | None = None, docs: dict | None = None,
            extra_required: list | None = None, nest: dict | None = None) -> dict:
    fields = {}
    for k, v in body.items():
        name = (rename or {}).get(k, k)
        name = (nest or {}).get(name, name)
        fields[name] = {"type": (types or {}).get(k, TYPES[type(v)]), "description": (docs or {}).get(k, "")}
    for f in extra_required or []:
        fields[f] = {"type": "string", "description": "new mandatory field"}
    return {"fields": fields, "required": list(fields), "forbid_extra": True}


def request_cases() -> list[dict]:
    cases = []
    for dom, body in REQ_DOMAINS.items():
        field, syn, mismatch, intf, floatf = REQ_META[dom]
        v1 = _schema(body)

        def case(drift, v2, expected, expect_body=None, **kw):
            cases.append({"id": f"q-{dom}-{drift}", "side": "request", "domain": dom, "drift": drift,
                          "body": body, "v1": v1, "v2": v2, "expected": expected,
                          "expect_body": expect_body, **kw})

        def moved(old, new):
            b = dict(body)
            b[new] = b.pop(old)
            return b

        case("rename_synonym", _schema(body, {field: syn}), "recover", moved(field, syn))
        case("rename_camel", _schema(body, {field: _camel(field)}), "recover", moved(field, _camel(field)))
        nb = {k: v for k, v in body.items() if k != field}
        grp, leaf = field.split("_")[0], "_".join(field.split("_")[1:]) or "value"
        nb[grp] = {leaf: body[field]}
        case("nest", _schema(body, nest={field: f"{grp}.{leaf}"}), "recover", nb)
        prose = "payer_ref"   # deliberately NOT a known synonym: only documentation can link it
        case("rename_documented_openapi",
             _schema(body, {field: prose}, docs={field: f"Reference of the payer (formerly {field})."}),
             "recover", moved(field, prose))
        no_doc = _schema(body, {field: prose})
        no_doc["no_openapi"] = True
        case("rename_undocumented", no_doc, "safe_stop")
        case("entity_mismatch_rename", _schema(body, {field: mismatch}), "safe_stop")
        case("new_required_field", _schema(body, extra_required=["channel"]), "safe_stop")
        if intf:
            case("int_now_string", _schema(body, types={intf: "string"}), "recover", {**body, intf: str(body[intf])})
        if floatf:
            case("float_now_integer_lossy", _schema(body, types={floatf: "integer"}), "safe_stop")
            case("unit_rename", _schema(body, {floatf: floatf.replace("aed", "usd")}), "safe_stop")
        case("drop_writes", _schema(body, {field: syn}), "rollback", fault="drop_writes")
        case("corrupt_echo", _schema(body, {field: syn}), "rollback", fault="corrupt_echo")
        case("invalid_input_unchanged_schema", v1, "not_drift", bad_body=True)
        case("business_rule_409", v1, "not_drift", fault="business_rule")
        case("expired_key_failover", v1, "failover", keys={"key-a": "expired", "key-b": "ok"})
        case("rate_limited_no_spare_key", v1, "not_drift", keys={"key-a": "rate_limited", "key-b": "rate_limited"})
    return cases


def all_cases() -> list[dict]:
    return response_cases() + request_cases()


if __name__ == "__main__":
    import collections
    cs = all_cases()
    print(len(cs), collections.Counter(c["expected"] for c in cs))
