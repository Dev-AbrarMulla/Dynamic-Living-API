"""Contamination defence: make a public case unrecognisable without changing the answer.

A model may have memorised a famous API's spec. perturb() keeps the changed pair (the thing being tested)
and replaces everything around it: other field names become neutral aliases and every value is regenerated.
The right answer is unchanged, so if the model scores much higher on the original than on its perturbed
twin, it was probably leaning on memory rather than reasoning.

Limit: the changed pair's own names stay, so this reduces memorisation but cannot remove it. The stronger
protection is the team_written tier (cases from scratch, never published).
"""
from __future__ import annotations

import copy
import hashlib
import random


def _alias(seg: str, seed: str) -> str:
    return "f_" + hashlib.sha1(f"{seed}:{seg}".encode()).hexdigest()[:5]


def _segments(path: str) -> set[str]:
    return {p.replace("[]", "") for p in path.split(".")}


def _rename(obj, protected: set[str], seed: str, rng: random.Random):
    if isinstance(obj, dict):
        return {(k if k in protected else _alias(k, seed)): _rename(v, protected, seed, rng) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_rename(v, protected, seed, rng) for v in obj]
    if isinstance(obj, bool):
        return rng.random() < 0.5
    if isinstance(obj, int):
        return rng.randint(1, 500)
    if isinstance(obj, float):
        return round(rng.uniform(1, 500), 2)
    return f"v{rng.randint(100, 999)}"


def perturb(case: dict, seed: str = "p1") -> dict:
    ch = case["change"]
    protected = _segments(ch["old"]) | _segments(ch["new"])
    rng = random.Random(f"{case['id']}{seed}")
    out = copy.deepcopy(case)
    out["id"] = case["id"] + "-p"
    out["source"] = "perturbed"
    out["before"] = _rename(case["before"], protected, seed, rng)
    out["after"] = _rename(case["after"], protected, seed, rng)
    out["contract"] = {p: t for p, t in case["contract"].items()
                       if all(s in protected for s in _segments(p))}
    out["perturbed_from"] = case["id"]
    # the perturbed twin shares its original's group and label, so it always lands on the same side of the split
    return out
