"""Run the planned corpus (and adversarial fixtures) over REAL HTTP: scenario upstream + proxy as separate
uvicorn processes on 127.0.0.1, fresh database per run. Baseline = the same client calling the upstream
directly (no proxy).

  python -m eval.corpus_eval                     # planned corpus, rules engine
  python -m eval.corpus_eval --suite adversarial
  python -m eval.corpus_eval --suite realworld   # 47 labelled APIs.guru changes (dataset/labelled.jsonl)
  python -m eval.corpus_eval --suite all --engine gemini   # needs GEMINI_API_KEY (free tier)
  python -m eval.corpus_eval --suite all --engine openai --tag fake-rules   # with eval/fake_llm.py running
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import os
import pathlib
import socket
import statistics
import subprocess
import sys
import tempfile
import time

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from eval.corpus import all_cases  # noqa: E402
from healer.contract import DEFAULT_CONTRACT, DEFAULT_VALUE_RULES, get_path, violations  # noqa: E402

TOKEN = "eval-admin-token"


def _port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def start(cases, engine: str, workdir: str):
    up, px = _port(), _port()
    creds = {c["id"]: [{"alias": "a", "env": "EVAL_KEY_A", "header": "X-Api-Key"},
                       {"alias": "b", "env": "EVAL_KEY_B", "header": "X-Api-Key"}]
             for c in cases if c.get("keys")}
    env = {**os.environ, "HEALER_DB": f"{workdir}/eval.db", "HEALER_ADMIN_TOKEN": TOKEN,
           "HEALER_ALLOW_HTTP": "1", "HEALER_ALLOW_PRIVATE": "1", "HEALER_ENGINE": engine,
           "HEALER_UPSTREAMS": json.dumps({"default": f"http://127.0.0.1:{up}"}),
           "HEALER_CREDENTIALS": json.dumps(creds), "EVAL_KEY_A": "key-a", "EVAL_KEY_B": "key-b",
           "HEALER_MAX_HEALS_PER_MIN": "100000", "HEALER_PATCH_DIR": f"{workdir}/patches"}
    root = str(pathlib.Path(__file__).resolve().parent.parent)
    log = open(f"{workdir}/servers.log", "w", encoding="utf-8")
    procs = [subprocess.Popen([sys.executable, "-m", "uvicorn", "upstream.scenario_api:app", "--port", str(up),
                               "--log-level", "warning"], cwd=root, stdout=log, stderr=log),
             subprocess.Popen([sys.executable, "-m", "uvicorn", "healer.proxy:app", "--port", str(px),
                               "--log-level", "warning"], cwd=workdir, env={**env, "PYTHONPATH": root},
                              stdout=log, stderr=log)]
    for _ in range(100):
        try:
            httpx.get(f"http://127.0.0.1:{px}/health/live", timeout=1)
            httpx.get(f"http://127.0.0.1:{up}/openapi.json", timeout=1)
            break
        except httpx.HTTPError:
            time.sleep(0.1)
    return procs, f"http://127.0.0.1:{up}", f"http://127.0.0.1:{px}"


def same(a, b) -> bool:
    if isinstance(a, float) or isinstance(b, float):
        try:
            return math.isclose(float(a), float(b), rel_tol=1e-6)
        except (TypeError, ValueError):
            return False
    return a == b


def client_view(resp: httpx.Response, contract: dict, truth: dict) -> str:
    """What the client app experiences: crash/refusal (fail), wrong data (wrong), or correct data (ok)."""
    if resp.status_code != 200:
        return "fail"
    try:
        data = resp.json()
    except ValueError:
        return "fail"
    if not isinstance(data, dict) or violations(data, contract):
        return "fail"  # KeyError / TypeError in client code
    return "ok" if all(same(get_path(data, k), truth[k]) for k in contract) else "wrong"


class Runner:
    def __init__(self, up, px):
        self.up, self.px = up, px
        self.c = httpx.Client(timeout=300)  # a first heal may wait out model rate limits
        self.A = {"Authorization": f"Bearer {TOKEN}"}

    def scenario(self, name, s):
        self.c.post(f"{self.up}/admin/scenario/{name}", json=s).raise_for_status()

    def register(self, cfg):
        self.c.post(f"{self.px}/admin/endpoints", json=cfg, headers=self.A).raise_for_status()

    def events(self, key):
        evs = self.c.get(f"{self.px}/admin/events?limit=5000", headers=self.A).json()
        return [e for e in evs if e["endpoint"] == key]

    def writes(self, name):
        return self.c.get(f"{self.up}/admin/writes/{name}").json()["writes"]

    # ------------------------------------------------------------- response side
    def response_case(self, k):
        name, key = k["id"], f"GET /res/{k['id']}"
        self.scenario(name, {"response": k["v1"]})
        cfg = {"method": "GET", "path": f"/res/{name}", "response_contract": k["contract"]}
        if k["contract"] == DEFAULT_CONTRACT:      # the geocode contract carries the default value rules
            cfg["value_rules"] = DEFAULT_VALUE_RULES
        self.register(cfg)
        for _ in range(3):
            self.c.get(f"{self.px}/proxy/res/{name}")
        v2 = {"status": k.get("status", 200), "error_body": k.get("error_body")}
        if k.get("raw") is not None:
            v2["raw"] = k["raw"]
        else:
            v2["response"] = k["v2"]
        self.scenario(name, v2)
        truth = k.get("truth") or k["v1"]          # real-world cases carry their own answer key
        base = client_view(self.c.get(f"{self.up}/res/{name}"), k["contract"], truth)
        views, statuses = [], []
        for _ in range(3):
            r = self.c.get(f"{self.px}/proxy/res/{name}")
            statuses.append(r.status_code)
            views.append(client_view(r, k["contract"], truth))
        evs = self.events(key)
        healed = [e for e in evs if e["kind"] == "healed"]
        if "wrong" in views:
            out = "WRONG"
        elif all(v == "ok" for v in views):
            out = "unaffected" if not healed and k["expected"] == "unaffected" else "recover"
        elif all(v == "fail" for v in views):
            out = ("not_drift" if not healed and all(s == k.get("status") for s in statuses)
                   else "safe_stop")
        else:
            out = "partial"
        return self._row(k, out, base, views, evs)

    # ------------------------------------------------------------- request side
    def request_case(self, k):
        name, key = k["id"], f"POST /orders/{k['id']}"
        self.scenario(name, {"request_schema": k["v1"]})
        cfg = {"method": "POST", "path": f"/orders/{name}", "response_contract": {"id": "str"},
               "openapi_path": f"/openapi/{name}.json", "read_back": f"/orders/{name}/{{id}}"}
        if k.get("keys"):
            cfg["credential_group"] = name
        self.register(cfg)
        for _ in range(2):
            self.c.post(f"{self.px}/proxy/orders/{name}", json=k["body"])
        self.scenario(name, {"request_schema": k["v2"], "fault": k.get("fault"), "keys": k.get("keys")})
        body = dict(k["body"])
        if k.get("bad_body"):
            first = next(iter(body))
            body[first] = 12345  # wrong type, schema unchanged: the client's own bug
        rb = self.c.post(f"{self.up}/orders/{name}", json=body, headers={"X-Api-Key": "key-a"})
        base = "ok" if rb.status_code < 300 else "fail"
        views, statuses, deltas = [], [], []
        for _ in range(2):
            w0 = self.writes(name)
            r = self.c.post(f"{self.px}/proxy/orders/{name}", json=body)
            deltas.append(self.writes(name) - w0)
            statuses.append(r.status_code)
            if r.status_code < 300:
                stored = self.c.get(f"{self.up}/orders/{name}/{r.json()['id']}", headers={"X-Api-Key": "key-b"})
                want = {"id": r.json()["id"], **(k.get("expect_body") or body)}
                views.append("ok" if stored.status_code == 200 and stored.json() == want else "wrong")
            else:
                views.append("fail")
        evs = self.events(key)
        healed = [e for e in evs if e["kind"] == "healed"]
        failover = any(e["kind"] == "credential_failover" for e in evs)
        if "wrong" in views:
            out = "WRONG"
        elif max(deltas) > 1:
            out = "DUPLICATE_WRITE"
        elif all(v == "ok" for v in views):
            out = "failover" if failover and not healed else "recover"
        elif any(e["kind"] == "verification_failed" for e in evs) and all(v == "fail" for v in views):
            out = "rollback"
        elif all(v == "fail" for v in views):
            out = ("not_drift" if not healed and all(s == rb.status_code for s in statuses) else
                   "safe_stop" if not any(deltas) else "WRITE_ON_STOP")
        else:
            out = "partial"
        return self._row(k, out, base, views, evs)

    @staticmethod
    def _row(k, out, base, views, evs):
        heal = [e for e in evs if e["kind"] in ("healed", "heal_rejected")]
        confs = [m.get("confidence") for e in heal[-1:] for m in
                 (e["detail"].get("mappings") or e["detail"].get("plan", {}).get("mappings") or [])
                 if isinstance(m, dict) and m.get("confidence") is not None]
        ms = next((e["detail"].get("ms") for e in reversed(evs) if e["kind"] == "healed"), None)
        # WHY the last heal was accepted or refused: one line per field the engine was asked about
        why = [{"target": m.get("target"), "source": m.get("source"), "confidence": m.get("confidence"),
                "agreement": m.get("agreement"), "model_confidence": m.get("model_confidence"),
                "rationale": str(m.get("rationale", ""))[:160]}
               for e in heal[-1:] for m in (e["detail"].get("mappings") or e["detail"].get("plan", {}).get("mappings") or [])
               if isinstance(m, dict)]
        return {"id": k["id"], "side": k["side"], "domain": k["domain"], "drift": k["drift"],
                "expected": k["expected"], "outcome": out, "as_expected": out == k["expected"],
                "baseline": base, "views": views, "heal_accepted": heal[-1]["kind"] == "healed" if heal else None,
                "min_conf": min(confs) if confs else None, "heal_ms": ms,
                "engine": next((e["detail"].get("engine") for e in heal[-1:]), None),
                "reject_reason": next((e["detail"].get("reason") for e in heal[-1:] if e["kind"] == "heal_rejected"), None),
                "why": why}


def load(suite: str):
    cases = []
    if suite in ("planned", "all"):
        cases += all_cases()
    if suite in ("adversarial", "all"):
        fx = json.loads((pathlib.Path(__file__).parent.parent / "fixtures" / "adversarial.json").read_text(encoding="utf-8"))
        cases += [c for c in fx if c["side"] in ("response", "request")]
    if suite == "realworld":
        from eval.realworld import load as load_realworld
        cases += load_realworld()
    return cases


def report(rows):
    by = collections.defaultdict(list)
    for r in rows:
        by[r["expected"]].append(r)
    print(f"\n{'expected outcome':<14}{'as expected':>13}")
    for e, rs in sorted(by.items()):
        print(f"{e:<14}{sum(r['as_expected'] for r in rs):>6} / {len(rs):<5}")
    bad = [r for r in rows if not r["as_expected"]]
    wrong = [r for r in rows if r["outcome"] in ("WRONG", "DUPLICATE_WRITE", "WRITE_ON_STOP")]
    rec = [r for r in rows if r["expected"] == "recover"]
    fp = [r for r in rows if r["expected"] in ("not_drift", "unaffected", "failover") and r["heal_accepted"]]
    ms = [r["heal_ms"] for r in rows if r["heal_ms"] is not None]
    acc = [r["min_conf"] for r in rows if r["heal_accepted"] and r["min_conf"] is not None]
    summary = {
        "cases": len(rows),
        "as expected": f"{len(rows) - len(bad)}/{len(rows)}",
        "recovered (repairable)": f"{sum(r['as_expected'] for r in rec)}/{len(rec)}",
        "baseline: client worked on repairable drift": f"{sum(r['baseline'] == 'ok' for r in rec)}/{len(rec)}",
        "incorrect data served or written": len(wrong),
        "false-positive repairs (not drift)": len(fp),
        "median repair time (ms)": round(statistics.median(ms), 2) if ms else None,
        "lowest confidence among accepted repairs": min(acc) if acc else None,
        "engine used for heals": dict(collections.Counter(r["engine"] for r in rows if r.get("engine"))),
    }
    print()
    for k, v in summary.items():
        print(f"  {k:<46}{v}")
    if bad:
        print("\nnot as expected:")
        for r in bad:
            print(f"  {r['id']:<44} expected {r['expected']:<10} got {r['outcome']:<12} views={r['views']}")
            for w in (r.get("why") or [])[:2]:
                print(f"      {w['target']} <- {w['source']}  conf={w['confidence']}  agree={w.get('agreement')}  "
                      f"model={w.get('model_confidence')}  | {w['rationale'][:90]}")
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--suite", default="planned", choices=["planned", "adversarial", "all", "realworld"])
    ap.add_argument("--engine", default="heuristic", choices=["heuristic", "llm", "gemini", "openai", "anthropic"])
    ap.add_argument("--tag", default="", help="suffix for the results file, e.g. fake-rules or a model name")
    ap.add_argument("--rules-first", action="store_true",
                    help="hybrid (the default): rule engine first, the model only for fields the rules refuse")
    ap.add_argument("--model-only", action="store_true",
                    help="ask the model about every broken field (no rules first)")
    ap.add_argument("--only", default="", help="comma-separated parts of case ids to run, e.g. decoy,a-r05")
    a = ap.parse_args()
    hybrid = a.engine not in ("heuristic",) and not a.model_only
    os.environ["HEALER_RULES_FIRST"] = "1" if hybrid else "0"
    parts = [p.strip() for p in a.only.split(",") if p.strip()] or [""]
    cases = [c for c in load(a.suite) if any(p in c["id"] for p in parts)]
    with tempfile.TemporaryDirectory() as wd:
        procs, up, px = start(cases, a.engine, wd)
        try:
            run = Runner(up, px)
            rows = []
            aborted = False
            t0 = time.time()
            print(f"running {len(cases)} cases with engine={a.engine}{' (rules first)' if hybrid else ' (model only)' if a.model_only else ''} "
                  "(one line per case)", flush=True)
            for i, k in enumerate(cases, 1):
                try:
                    rows.append(run.response_case(k) if k["side"] == "response" else run.request_case(k))
                except Exception as e:  # noqa: BLE001 - a harness error is reported, never hidden
                    rows.append({"id": k["id"], "side": k["side"], "domain": k["domain"], "drift": k["drift"],
                                 "expected": k["expected"], "outcome": f"HARNESS_ERROR {type(e).__name__}: {e}"[:120],
                                 "as_expected": False, "baseline": None, "views": [], "heal_accepted": None,
                                 "min_conf": None, "heal_ms": None, "engine": None})
                r = rows[-1]
                mark = "ok " if r.get("as_expected") else "!! "
                print(f"  [{i:>3}/{len(cases)}] {mark}{k['id']:<34} expected {r['expected']:<10} got "
                      f"{str(r['outcome'])[:20]:<20} engine={r.get('engine') or '-'}  {time.time() - t0:5.0f}s",
                      flush=True)
                if any("HTTP 429" in str(w.get("rationale", "")) for w in r.get("why") or []):
                    print("\nSTOPPED: the model's quota is used up (HTTP 429 even after waiting). The cases so far are\n"
                          "saved as _INCOMPLETE; don't use them as results. Run the same command again once the\n"
                          "quota resets.", flush=True)
                    aborted = True
                    break
        finally:
            for p in procs:
                p.terminate()
    summary = report(rows)
    name = (f"results_{a.suite}_{a.engine}{'_hybrid' if hybrid else ''}{'_' + a.tag if a.tag else ''}"
            f"{'_INCOMPLETE' if aborted else ''}.json")
    out = pathlib.Path(__file__).parent / name
    out.write_text(json.dumps({"summary": summary, "rows": rows}, indent=2), encoding="utf-8")
    print(f"\nwritten {out}")


if __name__ == "__main__":
    main()
