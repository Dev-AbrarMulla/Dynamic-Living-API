"""Build candidate cases from REAL API version history (APIs.guru OpenAPI directory).

  python -m dataset.build_candidates --out dataset/candidates.jsonl [--max-apis 80] [--pairs-per-api 3]

For each API with several versions it compares consecutive versions' 200/201 response schemas and keeps
three kinds of change: rename, move (same name, new place, e.g. a wrapper removed) and type_change.
Repeats of the same change across endpoints collapse into ONE case (endpoints_affected counts them),
so the case count reflects distinct changes, not copies.

What is real and what is generated:
  real       which API, which versions, which field paths and types changed
  generated  the example payload values (nobody published real data with these specs)
Nothing here is labelled yet: a human decides whether each pair is really the same data.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures as cf
import difflib
import hashlib
import json
import pathlib
import random
import urllib.request

from .cases import new_label, write

LIST_URL = "https://api.apis.guru/v2/list.json"
UA = "living-api-dataset-builder/0.1 (student research project)"
CACHE = pathlib.Path(__file__).parent / ".cache"


# ----------------------------------------------------------------------------- fetching
def fetch(url: str, retries: int = 2):
    CACHE.mkdir(exist_ok=True)
    f = CACHE / (hashlib.sha1(url.encode()).hexdigest() + ".json")
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    for _ in range(retries + 1):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=60) as r:
                data = r.read()
            f.write_bytes(data)
            return json.loads(data)
        except Exception:  # noqa: BLE001 - a failed spec is skipped, never fatal
            continue
    return None


# ----------------------------------------------------------------------------- schema walking
def resolve(doc, node, seen=()):
    while isinstance(node, dict) and "$ref" in node:
        ref = node["$ref"]
        if ref in seen or not ref.startswith("#/"):
            return {}
        seen += (ref,)
        cur = doc
        for part in ref[2:].split("/"):
            cur = cur.get(part.replace("~1", "/").replace("~0", "~"), {}) if isinstance(cur, dict) else {}
        node = cur
    return node


def props(doc, schema, prefix="", depth=0):
    """{dotted path: json type}. Arrays add '[]'. Depth-limited to stay finite on recursive schemas."""
    out = {}
    schema = resolve(doc, schema)
    if not isinstance(schema, dict) or depth > 4:
        return out
    if schema.get("type") == "array":
        return props(doc, schema.get("items", {}), prefix + "[]", depth + 1)
    for part in schema.get("allOf", []):
        out.update(props(doc, part, prefix, depth + 1))
    for k, v in (schema.get("properties") or {}).items():
        v2 = resolve(doc, v)
        p = f"{prefix}.{k}" if prefix else k
        t = v2.get("type") if isinstance(v2, dict) else None
        out[p] = t or ("object" if isinstance(v2, dict) and "properties" in v2 else None)
        if t in ("object", "array") or (isinstance(v2, dict) and "properties" in v2):
            out.update(props(doc, v, p, depth + 1))
    return out


def response_shapes(doc):
    res = {}
    for path, item in (doc.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        for m in ("get", "post", "put", "patch", "delete"):
            op = item.get(m)
            if not isinstance(op, dict):
                continue
            for code in ("200", "201"):
                r = (op.get("responses") or {}).get(code)
                if not r:
                    continue
                r = resolve(doc, r)
                sch = r.get("schema") or ((r.get("content") or {}).get("application/json") or {}).get("schema")
                if sch:
                    res[(path, m.upper())] = props(doc, sch)
                    break
    return res


# ----------------------------------------------------------------------------- change detection
def leaf(p: str) -> str:
    return p.split(".")[-1].replace("[]", "")


def parent(p: str) -> str:
    return p.rsplit(".", 1)[0] if "." in p else ""


def sim(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, leaf(a).lower(), leaf(b).lower()).ratio()


def changes_between(pa: dict, pb: dict):
    """Yield (kind, old, new, similarity, type, evidence) for one operation's two response shapes.

    evidence: "same_name" (a move), "similar_name" (names look alike), "only_candidate" (a field vanished and
    exactly one same-typed field appeared in the same place; the names may share nothing, e.g. city -> province).
    Whether a pair is REALLY the same data is decided by humans (dataset/labels.py), not here.
    """
    rem, add = sorted(set(pa) - set(pb)), sorted(set(pb) - set(pa))
    top = [r for r in rem if not any(r.startswith(x + ".") for x in rem if x != r)]
    scalar = lambda t: t not in (None, "object", "array")
    used_r, used_a = set(), set()
    # 1. moves: same name, different place (a wrapper added or removed)
    for r in top:
        if not scalar(pa[r]):
            continue
        mv = [x for x in add if x not in used_a and pb[x] == pa[r] and leaf(x) == leaf(r) and parent(x) != parent(r)]
        if mv:
            used_r.add(r)
            used_a.add(mv[0])
            yield "move", r, mv[0], 1.0, pa[r], "same_name"
    # 2. renames within the same place and type
    groups_r, groups_a = collections.defaultdict(list), collections.defaultdict(list)
    for r in top:
        if r not in used_r and scalar(pa[r]):
            groups_r[(parent(r), pa[r])].append(r)
    for x in add:
        if x not in used_a and scalar(pb[x]):
            groups_a[(parent(x), pb[x])].append(x)
    for key, rs in groups_r.items():
        xs = list(groups_a.get(key, []))
        for r in rs:
            best = max(xs, key=lambda c: sim(r, c), default=None)
            if best is not None and 0.55 <= sim(r, best) < 1.0:
                xs.remove(best)
                yield "rename", r, best, round(sim(r, best), 2), pa[r], "similar_name"
            elif len(rs) == 1 and len(xs) == 1:
                yield "rename", r, xs[0], round(sim(r, xs[0]), 2), pa[r], "only_candidate"
                xs = []
    # 3. same path, different type
    for p in sorted(set(pa) & set(pb)):
        a, b = pa[p], pb[p]
        if a and b and a != b and scalar(a) and scalar(b):
            yield "type_change", p, p, 1.0, f"{a}->{b}", "same_path"


# ----------------------------------------------------------------------------- example payloads
def _value(path: str, t: str | None, rng: random.Random):
    name = leaf(path).lower()
    if t in ("integer", "number"):
        return rng.randint(1, 500) if t == "integer" else round(rng.uniform(1, 500), 2)
    if t == "boolean":
        return rng.random() < 0.5
    if "email" in name:
        return f"user{rng.randint(1, 99)}@example.com"
    if "date" in name or name.endswith("at") or "time" in name:
        return f"2026-0{rng.randint(1, 9)}-1{rng.randint(0, 9)}"
    if "url" in name or "uri" in name:
        return f"https://example.com/{rng.randint(1, 99)}"
    if name == "id" or name.endswith("id"):
        return f"id-{rng.randint(1000, 9999)}"
    return f"{name[:12]}-{rng.randint(1, 99)}"


def build_payload(shape: dict, seed: str) -> dict:
    """Nest the dotted paths back into an example object. Lists become one-element lists."""
    rng = random.Random(seed)
    root: dict = {}
    for path in sorted(shape):
        t = shape[path]
        if t in ("object", "array") and any(q.startswith(path + ".") or q.startswith(path + "[].") for q in shape):
            continue
        node = root
        parts = path.split(".")
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            is_list = part.endswith("[]")
            key = part[:-2] if is_list else part
            if last:
                val = _value(path, t, rng)
                if is_list:
                    node[key] = [val]
                else:
                    node[key] = val
            elif is_list:
                lst = node.setdefault(key, [{}])
                node = lst[0] if lst and isinstance(lst[0], dict) else {}
            else:
                nxt = node.setdefault(key, {})
                if not isinstance(nxt, dict):
                    nxt = node[key] = {}
                node = nxt
    return root


def contract_for(before_shape: dict, changed: str, limit: int = 5) -> dict:
    """The fields the app depends on: the changed field plus a few unchanged scalar siblings."""
    tmap = {"string": "str", "integer": "int", "number": "float", "boolean": "bool"}
    c = {}
    t = before_shape.get(changed)
    if t:
        c[changed] = tmap.get(t, "str")
    for p, t in sorted(before_shape.items()):
        if len(c) >= limit:
            break
        if p != changed and t in tmap and parent(p) == parent(changed):
            c[p] = tmap[t]
    return c


# ----------------------------------------------------------------------------- main
def make_case(api, va, vb, kind, old, new, s, ptype, evidence, eps, sample_ep, shape_a, shape_b):
    cid = "rw-" + hashlib.sha1(f"{api}|{va}|{vb}|{kind}|{old}|{new}".encode()).hexdigest()[:10]
    return {
        "id": cid, "source": "real_public", "group": api, "side": "response", "api": api,
        "versions": [va, vb],
        "change": {"kind": kind, "old": old, "new": new, "name_similarity": s, "type": ptype, "evidence": evidence,
                   "endpoints_affected": eps, "sample_endpoint": sample_ep},
        "before": build_payload(shape_a, cid + "a"),
        "after": build_payload(shape_b, cid + "b"),
        "contract": contract_for(shape_a, old),
        "proxy_supported": "[]" not in old and "[]" not in new,
        "label": new_label(),
    }


def process(item):
    api, versions, pairs_per_api = item
    names = sorted(versions)
    found = {}
    for va, vb in list(zip(names, names[1:]))[:pairs_per_api]:
        da, db = fetch(versions[va]["swaggerUrl"]), fetch(versions[vb]["swaggerUrl"])
        if not da or not db:
            continue
        oa, ob = response_shapes(da), response_shapes(db)
        for key in oa.keys() & ob.keys():
            for kind, old, new, s, t, ev in changes_between(oa[key], ob[key]):
                k = (va, vb, kind, old, new)
                if k not in found:
                    found[k] = [0, f"{key[1]} {key[0]}", oa[key], ob[key], s, t, ev]
                found[k][0] += 1
    out = [make_case(api, *k[:2], k[2], k[3], k[4], v[4], v[5], v[6], v[0], v[1], v[2], v[3])
           for k, v in found.items()]
    for c in out:   # lets a reviewer open the two real specs when a row is unclear
        c["spec_urls"] = [versions[c["versions"][0]]["swaggerUrl"], versions[c["versions"][1]]["swaggerUrl"]]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="dataset/candidates.jsonl")
    ap.add_argument("--max-apis", type=int, default=80)
    ap.add_argument("--pairs-per-api", type=int, default=3)
    ap.add_argument("--max-per-api", type=int, default=25, help="cap per API so one API cannot dominate")
    ap.add_argument("--max-per-provider", type=int, default=50,
                    help="cap per provider (azure.com has hundreds of near-identical APIs; uncapped it dominates)")
    ap.add_argument("--skip-providers", default="", help="comma list, e.g. azure.com")
    a = ap.parse_args()
    listing = fetch(LIST_URL)
    if not listing:
        raise SystemExit("could not fetch the APIs.guru list (is api.apis.guru reachable?)")
    skip = {s for s in a.skip_providers.split(",") if s}
    multi = {k: v["versions"] for k, v in listing.items() if len(v["versions"]) > 1 and k.split(":")[0] not in skip}
    # round-robin over providers so Azure's size does not crowd everyone else out
    by_prov = collections.defaultdict(list)
    for k in sorted(multi):
        by_prov[k.split(":")[0]].append(k)
    order = []
    while any(by_prov.values()) and len(order) < a.max_apis:
        for p in sorted(by_prov):
            if by_prov[p] and len(order) < a.max_apis:
                order.append(by_prov[p].pop(0))
    cases = []
    with cf.ThreadPoolExecutor(6) as pool:
        for res in pool.map(process, [(k, multi[k], a.pairs_per_api) for k in order]):
            # cap per API, keeping a mix of kinds
            res.sort(key=lambda c: (c["change"]["kind"], -c["change"]["endpoints_affected"]))
            by_kind = collections.defaultdict(list)
            for c in res:
                by_kind[c["change"]["kind"]].append(c)
            picked = []
            while len(picked) < a.max_per_api and any(by_kind.values()):
                for k in sorted(by_kind):
                    if by_kind[k] and len(picked) < a.max_per_api:
                        picked.append(by_kind[k].pop(0))
            cases += picked
    # cap each provider, spreading the cap across its APIs so one service cannot use it all
    by_p = collections.defaultdict(list)
    for c in cases:
        by_p[c["api"].split(":")[0]].append(c)
    cases = []
    for prov in sorted(by_p):
        per_api = collections.defaultdict(list)
        for c in by_p[prov]:
            per_api[c["api"]].append(c)
        kept = []
        while len(kept) < a.max_per_provider and any(per_api.values()):
            for k in sorted(per_api):
                if per_api[k] and len(kept) < a.max_per_provider:
                    kept.append(per_api[k].pop(0))
        cases += kept
    n = write(a.out, cases)
    kinds = collections.Counter(c["change"]["kind"] for c in cases)
    print(f"{n} distinct candidate changes from {len(order)} APIs "
          f"({len({c['api'] for c in cases})} APIs yielded at least one)")
    print("by kind:", dict(kinds))
    print("rename evidence:", dict(collections.Counter(c["change"]["evidence"] for c in cases if c["change"]["kind"] == "rename")))
    print("proxy-supported (no list in path):", sum(c["proxy_supported"] for c in cases))
    print("by provider:", dict(collections.Counter(c["api"].split(':')[0] for c in cases).most_common(8)))


if __name__ == "__main__":
    main()
