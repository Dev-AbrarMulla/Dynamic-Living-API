"""The honest-reporting helpers: small test sets need error bars, and public APIs may be memorised.

  wilson_ci(k, n)          95% interval for "k correct out of n". With n = 40 and 90% correct the interval
                           is roughly 77%-96%: that is what "small test set" means in numbers.
  summarise(results)       accuracy with intervals, overall and per source / change kind
  contamination_check(..)  compares public cases against team-written / perturbed ones

`results` is a list of {"id", "source", "kind", "correct": bool}.
"""
from __future__ import annotations

import collections
import math


def wilson_ci(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, centre - half), min(1.0, centre + half))


def _row(label, rs):
    k, n = sum(r["correct"] for r in rs), len(rs)
    lo, hi = wilson_ci(k, n)
    return {"group": label, "correct": k, "n": n, "accuracy": round(k / n, 3) if n else None,
            "ci95": (round(lo, 3), round(hi, 3))}


def summarise(results: list[dict]) -> list[dict]:
    """Add "provider" (the part of the API name before ':') so one vendor cannot hide behind the average."""
    results = [dict(r, provider=r.get("provider") or str(r.get("api", "?")).split(":")[0]) for r in results]
    rows = [_row("ALL", results)]
    for field in ("source", "kind", "provider"):
        by = collections.defaultdict(list)
        for r in results:
            by[r.get(field, "?")].append(r)
        rows += [_row(f"{field}={k}", v) for k, v in sorted(by.items())]
    return rows


def contamination_check(results: list[dict], min_n: int = 15) -> dict:
    """If the model scores much higher on public cases than on cases it cannot have seen, suspect memorisation.
    'Much higher' = the public interval lies entirely above the other interval. A diagnostic, not proof."""
    pub = [r for r in results if r["source"] == "real_public"]
    unseen = [r for r in results if r["source"] in ("team_written", "perturbed")]
    if len(pub) < min_n or len(unseen) < min_n:
        return {"verdict": "not enough cases to tell", "public_n": len(pub), "unseen_n": len(unseen)}
    a, b = _row("public", pub), _row("unseen", unseen)
    flag = a["ci95"][0] > b["ci95"][1]
    return {"verdict": "possible memorisation: public cases score clearly higher" if flag
            else "no clear gap between public and unseen cases",
            "public": a, "unseen": b}


def table(rows: list[dict]) -> str:
    out = [f"{'group':<26}{'correct':>8}{'n':>5}{'accuracy':>10}   95% interval"]
    for r in rows:
        acc = f"{r['accuracy']:.0%}" if r["accuracy"] is not None else "-"
        out.append(f"{r['group']:<26}{r['correct']:>8}{r['n']:>5}{acc:>10}   {r['ci95'][0]:.0%} - {r['ci95'][1]:.0%}")
    return "\n".join(out)
