"""Case format shared by every part of the dataset pipeline.

A case is one API change plus the answer a trustworthy system must give.

  id            stable id
  source        real_public | team_written | perturbed        (contamination tracking)
  group         what must stay together in a split (the API); stops leakage between dev and test
  side          response (request-side cases can be added later with the same fields)
  api, versions provenance for real cases
  change        {"kind": rename|move|type_change, "old": dotted path, "new": dotted path,
                 "name_similarity": float, "endpoints_affected": int, "sample_endpoint": str}
  before/after  example payloads (values are generated; only structure is real for real_public cases)
  contract      {dotted path: type} the app depends on
  proxy_supported  False when a path crosses a list ("items[].id"); today's proxy cannot traverse lists
  label         {"status": pending|agreed|disputed|excluded,
                 "same_field": yes|no|unsure|null,
                 "expected_outcome": recover|safe_stop|null,   # yes -> recover, no -> safe_stop
                 "reviewers": {"A": ..., "B": ...}}
"""
from __future__ import annotations

import json
import pathlib
from typing import Iterable

SOURCES = {"real_public", "team_written", "perturbed"}
KINDS = {"rename", "move", "type_change"}
STATUSES = {"pending", "agreed", "disputed", "excluded"}
OUTCOMES = {None, "recover", "safe_stop"}


def validate(case: dict) -> list[str]:
    """Return a list of problems (empty = valid)."""
    p = []
    for k in ("id", "source", "group", "side", "change", "before", "after", "contract", "label"):
        if k not in case:
            p.append(f"missing {k}")
    if p:
        return p
    if case["source"] not in SOURCES:
        p.append(f"bad source {case['source']}")
    ch = case["change"]
    if ch.get("kind") not in KINDS:
        p.append(f"bad change kind {ch.get('kind')}")
    if not ch.get("old") or not ch.get("new"):
        p.append("change needs old and new")
    lb = case["label"]
    if lb.get("status") not in STATUSES:
        p.append(f"bad label status {lb.get('status')}")
    if lb.get("expected_outcome") not in OUTCOMES:
        p.append("bad expected_outcome")
    if lb.get("status") == "agreed" and lb.get("expected_outcome") is None:
        p.append("agreed case needs an expected_outcome")
    if not isinstance(case["before"], dict) or not isinstance(case["after"], dict):
        p.append("before/after must be objects")
    return p


def read(path: str | pathlib.Path) -> list[dict]:
    out = []
    for line in pathlib.Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def write(path: str | pathlib.Path, cases: Iterable[dict]) -> int:
    n = 0
    with open(path, "w", encoding="utf-8") as f:
        for c in cases:
            f.write(json.dumps(c, sort_keys=True) + "\n")
            n += 1
    return n


def new_label() -> dict:
    return {"status": "pending", "same_field": None, "expected_outcome": None, "reviewers": {}}
