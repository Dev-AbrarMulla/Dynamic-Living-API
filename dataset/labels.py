"""Item 1: human-confirmed answers, from two independent reviewers.

  python -m dataset.labels make-sheets  dataset/candidates_supported.jsonl dataset/sheets_supported/      # one CSV per reviewer
  python -m dataset.labels merge        dataset/candidates_supported.jsonl dataset/sheets_supported/ dataset/labelled.jsonl [--allow-single]

The reviewer answers ONE question per row:  is `new_path` the same data as `old_path`?   yes | no | unsure
  yes    -> a trustworthy system should map old to new               (expected outcome: recover)
  no     -> they are different data; mapping them would serve wrong data (expected outcome: safe_stop)
  unsure -> excluded from scoring (never guessed)
Reviewers work alone and do not see each other's sheet. Agreement is reported as raw % and Cohen's kappa.
Disagreements go in dataset/sheets_supported/disputed.csv for the team to settle; put the result in
dataset/sheets_supported/resolutions.csv (case_id,same_field) and run merge again.
"""
from __future__ import annotations

import collections
import csv
import json
import pathlib
import random
import sys

from .cases import read, write

ANSWERS = {"yes", "no", "unsure"}
COLUMNS = ["case_id", "api", "versions", "kind_guess", "old_path", "new_path", "type", "sample_endpoint",
           "same_field (yes/no/unsure)", "notes"]


def make_sheets(cands_path, outdir, reviewers=("A", "B"), seed=7):
    outdir = pathlib.Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    cases = read(cands_path)
    for r in reviewers:
        rows = list(cases)
        random.Random(f"{seed}{r}").shuffle(rows)       # each reviewer sees a different order (no anchoring)
        with open(outdir / f"reviewer_{r}.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(COLUMNS)
            for c in rows:
                ch = c["change"]
                w.writerow([c["id"], c["api"], "->".join(c["versions"]), ch["kind"], ch["old"], ch["new"],
                            ch.get("type", ""), ch.get("sample_endpoint", ""), "", ""])
    return len(cases)


def _load_sheet(path):
    out = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            v = (row.get("same_field (yes/no/unsure)") or "").strip().lower()
            if v and v not in ANSWERS:
                raise ValueError(f"{path}: bad answer {v!r} for {row['case_id']} (use yes/no/unsure)")
            out[row["case_id"]] = v
    return out


def cohens_kappa(pairs: list[tuple[str, str]]) -> float | None:
    """Agreement beyond chance between two raters. 1 = perfect, 0 = chance level."""
    n = len(pairs)
    if n == 0:
        return None
    po = sum(a == b for a, b in pairs) / n
    ca, cb = collections.Counter(a for a, _ in pairs), collections.Counter(b for _, b in pairs)
    pe = sum((ca[k] / n) * (cb[k] / n) for k in set(ca) | set(cb))
    return 1.0 if pe == 1 else round((po - pe) / (1 - pe), 3)


def merge(cands_path, sheets_dir, out_path, allow_single=False):
    """allow_single=True is SOLO mode: one person labels. A row answered only by A is accepted as
    basis "single_reviewer". If the same person re-labels part of the set later in reviewer_B.csv (a different
    row order, a day or more apart), rows answered twice are compared: that gives a test-retest agreement
    number, and any change of mind becomes a disputed row to settle. The report always states how many labels
    rest on a single pass, so the claim made in the write-up matches the evidence."""
    sheets_dir = pathlib.Path(sheets_dir)
    a = _load_sheet(sheets_dir / "reviewer_A.csv")
    b = _load_sheet(sheets_dir / "reviewer_B.csv") if (sheets_dir / "reviewer_B.csv").exists() or not allow_single else {}
    res_path = sheets_dir / "resolutions.csv"
    res = {}
    if res_path.exists():
        with open(res_path, newline="", encoding="utf-8-sig") as f:
            res = {r["case_id"]: r["same_field"].strip().lower() for r in csv.DictReader(f)}
    cases = read(cands_path)
    answered = [(a[c["id"]], b[c["id"]]) for c in cases if a.get(c["id"]) and b.get(c["id"])]
    stats = collections.Counter({"pending": 0, "disputed": 0, "excluded": 0, "agreed": 0, "single_reviewer": 0,
                                 "two_passes_agree": 0, "resolved_by_discussion": 0})
    disputed = []
    for c in cases:
        va, vb = a.get(c["id"], ""), b.get(c["id"], "")
        lb = c["label"]
        lb["reviewers"] = {"A": va or None, "B": vb or None}
        single = bool(va) and not vb and allow_single
        if not va or (not vb and not single):
            lb["status"] = "pending"
            stats["pending"] += 1
            continue
        final = va if (va == vb or single) else res.get(c["id"])
        if final is None:
            lb["status"] = "disputed"
            disputed.append(c)
            stats["disputed"] += 1
            continue
        lb["same_field"] = final
        lb["resolved_by_discussion"] = not single and va != vb
        lb["basis"] = "single_reviewer" if single else ("resolved_by_discussion" if va != vb else "two_passes_agree")
        if final == "unsure":
            lb["status"], lb["expected_outcome"] = "excluded", None
            stats["excluded"] += 1
        else:
            lb["status"] = "agreed"
            lb["expected_outcome"] = "recover" if final == "yes" else "safe_stop"
            stats["agreed"] += 1
            stats[lb["basis"]] += 1       # only labels that enter the test set are counted by basis
    write(out_path, cases)
    if disputed:
        with open(sheets_dir / "disputed.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["case_id", "api", "old_path", "new_path", "A", "B", "same_field"])
            for c in disputed:
                w.writerow([c["id"], c["api"], c["change"]["old"], c["change"]["new"],
                            c["label"]["reviewers"]["A"], c["label"]["reviewers"]["B"], ""])
    raw = sum(x == y for x, y in answered) / len(answered) if answered else None
    return {"cases": len(cases), **stats, "answered_twice": len(answered),
            "raw_agreement": round(raw, 3) if raw is not None else None, "kappa": cohens_kappa(answered)}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "make-sheets":
        print(make_sheets(sys.argv[2], sys.argv[3]), "rows per reviewer sheet")
    elif cmd == "merge":
        print(json.dumps(merge(sys.argv[2], sys.argv[3], sys.argv[4], allow_single="--allow-single" in sys.argv),
                         indent=1))
    else:
        print(__doc__)
