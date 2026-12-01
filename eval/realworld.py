"""Turn the labelled APIs.guru changes (dataset/labelled.jsonl) into runnable response-side cases.

Each case simulates fetching the SAME record before and after the provider's change:
  v1     the old response (real field names from version A of the spec, placeholder values)
  v2     the new response (real field names from version B). Contract fields that did not change keep
         their v1 values. The CHANGED field gets a different value (numbers within about 10%, text and
         booleans drawn fresh), so the engine cannot match old and new by value; it has to reason from
         names and structure. (Booleans can still coincide by chance.)
  truth  what a correct client should see after the change:
           labelled "yes" -> the contract field equals the value now found at the NEW path
           labelled "no"  -> nothing is correct except refusing, so that field gets a marker no value matches
  expected  recover (yes) or safe_stop (no). "unsure" rows are left out.

Only the labelled change is tested: if version B also dropped another contract field, that field is put
back at its old path (counted in `isolated`). Integer->string type changes get a numeric string, so a
correct cast is possible.
"""
from __future__ import annotations

import copy
import json
import pathlib
import random

from healer.contract import get_path, set_path

ROOT = pathlib.Path(__file__).resolve().parent.parent
LABELLED = ROOT / "dataset" / "labelled.jsonl"
ABSENT = "__no_correct_value__"


def _has(obj, path):
    try:
        get_path(obj, path)
        return True
    except (KeyError, IndexError, TypeError):
        return False


def to_case(r: dict) -> dict | None:
    lab = r["label"]
    if lab.get("status") != "agreed" or lab.get("expected_outcome") not in ("recover", "safe_stop"):
        return None
    ch, contract = r["change"], r["contract"]
    old, new = ch["old"], ch["new"]
    v1, v2 = copy.deepcopy(r["before"]), copy.deepcopy(r["after"])
    rng = random.Random(r["id"])
    isolated = []

    for f in contract:                                # unchanged contract fields: same record, same value
        if f == old:
            continue
        if not _has(v2, f):
            isolated.append(f)                        # B also dropped it: put it back, test one change only
        set_path(v2, f, get_path(v1, f))

    ov = get_path(v1, old)                            # the changed field: a nearby but different value
    if isinstance(ov, bool):
        nv = get_path(v2, new) if _has(v2, new) else rng.random() < 0.5
    elif isinstance(ov, (int, float)):
        nv = ov + max(1, round(abs(ov) * rng.uniform(0.02, 0.1))) * rng.choice([-1, 1])
        nv = round(nv, 2) if isinstance(ov, float) else int(nv)
        nv = max(nv, 0) if ov >= 0 else nv
    else:
        nv = get_path(v2, new) if _has(v2, new) else f"value-{rng.randint(100, 999)}"
    if ch["kind"] == "type_change":                   # e.g. integer -> string: a castable string
        nv = str(nv)
    set_path(v2, new, nv)
    if ch["kind"] != "type_change" and _has(v2, old):
        return None                                   # old path still present: not a clean before/after pair

    truth = {}
    for f in contract:
        if f == old:
            if lab["expected_outcome"] == "safe_stop":
                truth[f] = ABSENT
            else:
                val = get_path(v2, new)
                truth[f] = int(val) if contract[f] == "int" and isinstance(val, str) else val
        else:
            truth[f] = get_path(v2, f)

    return {"id": r["id"], "side": "response", "domain": "realworld", "drift": ch["kind"],
            "v1": v1, "v2": v2, "contract": contract, "truth": truth, "expected": lab["expected_outcome"],
            "api": r["api"], "versions": r["versions"], "change": {"old": old, "new": new},
            "isolated": isolated}


def load(path: pathlib.Path = LABELLED) -> list[dict]:
    if not path.exists():
        return []
    rows = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    return [c for c in (to_case(r) for r in rows) if c]


if __name__ == "__main__":
    import collections
    cs = load()
    print(len(cs), "runnable real-world cases;",
          dict(collections.Counter(c["expected"] for c in cs)),
          "| other fields put back:", sum(bool(c["isolated"]) for c in cs))
