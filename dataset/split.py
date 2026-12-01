"""Item 2: a held-out test split nobody tunes against.

  python -m dataset.split make  dataset/labelled.jsonl dataset/ [--test-fraction 0.33]
  python -m dataset.split check dataset/

Rules that make the test set trustworthy
  1. Split by GROUP (the API), never by case. Two cases from the same API never land on opposite sides,
     so the system cannot "learn" an API's habits in dev and then be tested on the same habits.
  2. Deterministic: the same inputs always give the same split (groups are ordered by a salted hash).
  3. Locked: split_manifest.json stores a fingerprint of the test case ids. `check` fails if the test set
     changes silently. Changing it on purpose means a new manifest and a note in the report.
  4. Only agreed cases are scored. Pending / disputed / excluded cases stay out of both splits.
  5. Use dev freely while tuning prompts and config. Run test ONCE per reported number (--final flag).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sys

from .cases import read, write
from .perturb import perturb

SALT = "living-api-v1"


def _h(s: str) -> str:
    return hashlib.sha256(f"{SALT}:{s}".encode()).hexdigest()


def assign(cases: list[dict], test_fraction: float = 0.33) -> dict[str, str]:
    """group -> 'dev' | 'test'. Greedy over groups in hash order until the test share is reached."""
    size: dict[str, int] = {}
    for c in cases:
        size[c["group"]] = size.get(c["group"], 0) + 1
    total, target = sum(size.values()), test_fraction * sum(size.values())
    out, in_test = {}, 0
    for g in sorted(size, key=_h):
        if in_test < target and in_test + size[g] <= target * 1.5:
            out[g] = "test"
            in_test += size[g]
        else:
            out[g] = "dev"
    if total and "test" not in out.values():          # tiny datasets: make sure a test side exists
        out[sorted(size, key=_h)[0]] = "test"
    return out


def fingerprint(ids) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()


def make(labelled_path, outdir, test_fraction=0.33):
    outdir = pathlib.Path(outdir)
    cases = [c for c in read(labelled_path) if c["label"]["status"] == "agreed"]
    if not cases:
        raise SystemExit("no agreed cases yet: finish labelling first (python -m dataset.labels merge ...)")
    groups = assign(cases, test_fraction)       # decided on the originals, so twins never change the split
    # every agreed PUBLIC case gets an unrecognisable twin (same answer); a score gap between a case and its
    # twin is the memorisation signal (see stats.contamination_check)
    cases = cases + [perturb(c) for c in cases if c["source"] == "real_public"]
    dev = [c for c in cases if groups[c["group"]] == "dev"]
    test = [c for c in cases if groups[c["group"]] == "test"]
    write(outdir / "dev.jsonl", dev)
    write(outdir / "test.jsonl", test)
    manifest = {"salt": SALT, "test_fraction": test_fraction, "groups": groups,
                "n_dev": len(dev), "n_test": len(test),
                "test_fingerprint": fingerprint(c["id"] for c in test),
                "note": "test.jsonl is locked. Do not tune prompts or config against it."}
    (outdir / "split_manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True), encoding="utf-8")
    return manifest


def check(outdir) -> list[str]:
    """Problems with the split (empty list = healthy)."""
    outdir = pathlib.Path(outdir)
    m = json.loads((outdir / "split_manifest.json").read_text(encoding="utf-8"))
    dev, test = read(outdir / "dev.jsonl"), read(outdir / "test.jsonl")
    problems = []
    if fingerprint(c["id"] for c in test) != m["test_fingerprint"]:
        problems.append("test set changed since the manifest was written")
    shared_groups = {c["group"] for c in dev} & {c["group"] for c in test}
    if shared_groups:
        problems.append(f"groups on both sides: {sorted(shared_groups)}")
    if {c["id"] for c in dev} & {c["id"] for c in test}:
        problems.append("a case is in both dev and test")
    for c in dev + test:
        if c["label"]["status"] != "agreed":
            problems.append(f"unlabelled case in a split: {c['id']}")
            break
    return problems


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["make", "check"])
    ap.add_argument("a")
    ap.add_argument("b", nargs="?")
    ap.add_argument("--test-fraction", type=float, default=0.33)
    x = ap.parse_args()
    if x.cmd == "make":
        print(json.dumps(make(x.a, x.b, x.test_fraction), indent=1)[:1500])
    else:
        p = check(x.a)
        print("OK" if not p else "\n".join(p))
        sys.exit(1 if p else 0)
