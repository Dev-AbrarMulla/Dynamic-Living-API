"""Section 7 - Evaluation: baseline (client calls upstream directly) vs Living API (client calls the proxy).

Reported in the same shape as ADAPTIX's results table so the two projects can be compared directly:
recovered (repairable) / safe stop (unrepairable) / not-drift left alone / incorrect data served /
median recovery, plus confidence vs correctness and rollback behaviour. Needs upstream :9000 + proxy :8000.
"""
import json
import statistics
import sys
import time

import httpx

sys.path.insert(0, ".")
import client.careem as careem  # noqa: E402
from upstream.mock_maps import CITIES, render  # noqa: E402

UP, PX = "http://localhost:9000", "http://localhost:8000"
import os
ADMIN = {"Authorization": "Bearer " + os.getenv("HEALER_ADMIN_TOKEN", "")}
EXPECT = {  # mode -> what a trustworthy system must do
    **dict.fromkeys(["rename", "nest", "type", "unit", "combo", "decoy", "silent_unit"], "recover"),
    **dict.fromkeys(["remove", "ambiguous"], "safe_stop"),
    **dict.fromkeys(["auth", "outage"], "not_drift"),
}


def truth(pid):
    d = render(pid, "none")
    return {"city": d["city"], "fee_aed": round(5.0 + 1.75 * d["distance_km"], 2), "lat": d["lat"], "lng": d["lng"]}


def calls(c, base, n):
    careem.BASE = base
    ok = fail = wrong = 0
    lat = []
    for _ in range(n):
        for pid in CITIES:
            t = time.perf_counter()
            try:
                got = careem.delivery_fee(pid, c)
                ok += 1
                wrong += got != truth(pid)
            except Exception:  # noqa: BLE001 - crash, KeyError, 502 ... all count as a failed request
                fail += 1
            lat.append((time.perf_counter() - t) * 1000)
    return ok, fail, wrong, lat


def run_mode(c, mode, n=3):
    c.post(f"{UP}/admin/drift", json={"mode": "none"})
    calls(c, PX + "/proxy", 1)                                   # warm: proxy sees a known-good v1 response
    c.post(f"{UP}/admin/drift", json={"mode": mode})
    b_ok, b_fail, b_wrong, _ = calls(c, UP, n)        # baseline: no proxy
    n0 = len(c.get(f"{PX}/admin/events?limit=1000", headers=ADMIN).json())
    ok, fail, wrong, lat = calls(c, PX + "/proxy", n)
    evs = c.get(f"{PX}/admin/events?limit=1000", headers=ADMIN).json()
    evs = evs[: len(evs) - n0]
    heal = next((e for e in reversed(evs) if e["kind"] in ("healed", "heal_rejected")), None)
    reused = any(e["kind"] == "drift" for e in evs) and not heal
    outcome = ("recover" if ok and not fail and not wrong else
               "not_drift" if any(e["kind"] == "not_drift" for e in evs) and not heal else
               "safe_stop" if fail and not wrong else "WRONG" if wrong else "partial")
    maps = (heal or {}).get("detail", {}).get("mappings", [])
    return {"mode": mode, "expected": EXPECT[mode], "outcome": outcome, "as_expected": outcome == EXPECT[mode],
            "baseline_fail": b_fail, "baseline_wrong": b_wrong, "ok": ok, "failed": fail, "wrong": wrong,
            "engine": (heal or {}).get("detail", {}).get("engine", "reused" if reused else "-"),
            "min_conf": min((m["confidence"] for m in maps), default=None),
            "heal_ms": (heal or {}).get("detail", {}).get("ms"), "p50_ms": round(statistics.median(lat), 1),
            "rollbacks": sum(e["kind"] == "rollback" for e in evs)}


def main():
    with httpx.Client(timeout=60) as c:
        rows = [run_mode(c, m) for m in EXPECT]
        c.post(f"{UP}/admin/drift", json={"mode": "none"})
    hdr = f"{'mode':<12}{'expected':<10}{'outcome':<10}{'base fail/wrong':>16}{'proxy ok/fail/wrong':>21}  {'engine':<10}{'min_conf':>9}{'heal_ms':>8}{'rollbk':>7}"
    print(hdr + "\n" + "-" * len(hdr))
    for r in rows:
        print(f"{r['mode']:<12}{r['expected']:<10}{r['outcome']:<10}{str(r['baseline_fail'])+'/'+str(r['baseline_wrong']):>16}"
              f"{f'{r['ok']}/{r['failed']}/{r['wrong']}':>21}  {r['engine']:<10}{str(r['min_conf']):>9}"
              f"{str(r['heal_ms']):>8}{r['rollbacks']:>7}")
    rep = [r for r in rows if r["expected"] == "recover"]
    stop = [r for r in rows if r["expected"] == "safe_stop"]
    nd = [r for r in rows if r["expected"] == "not_drift"]
    heals = [r["heal_ms"] for r in rows if r["heal_ms"]]
    acc = [r["min_conf"] for r in rep if r["min_conf"] is not None]
    rej = [r["min_conf"] for r in stop if r["min_conf"] is not None]
    summary = {
        "recovered (repairable)": f"{sum(r['as_expected'] for r in rep)}/{len(rep)}",
        "safe stop (unrepairable)": f"{sum(r['as_expected'] for r in stop)}/{len(stop)}",
        "not-drift left alone": f"{sum(r['as_expected'] for r in nd)}/{len(nd)}",
        "incorrect responses served (proxy)": sum(r["wrong"] for r in rows),
        "incorrect responses served (baseline)": sum(r["baseline_wrong"] for r in rows),
        "failed requests on repairable drift: baseline -> proxy":
            f"{sum(r['baseline_fail'] + r['baseline_wrong'] for r in rep)} -> {sum(r['failed'] + r['wrong'] for r in rep)}",
        "median heal time (ms)": round(statistics.median(heals), 2) if heals else None,
        "confidence, accepted heals (min)": min(acc) if acc else None,
        "confidence, rejected heals (max)": max(rej) if rej else None,
    }
    print()
    for k, v in summary.items():
        print(f"{k:<56}{v}")
    json.dump({"rows": rows, "summary": summary}, open("eval/results.json", "w", encoding="utf-8"), indent=2)


if __name__ == "__main__":
    main()
