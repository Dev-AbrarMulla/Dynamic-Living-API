"""Build one self-contained labelling page (no server, no install) from the current reviewer sheets.

  python -m dataset.labels make-sheets dataset/candidates_supported.jsonl dataset/sheets_supported/
  python -m dataset.make_label_tool                      # -> dataset/label_tool_supported.html

The page exports exactly the CSV that `python -m dataset.labels merge` reads, so nothing else changes.
Rebuild it whenever the candidates change. Do not rebuild after reviewers started: row sets must match.
"""
from __future__ import annotations

import csv
import json
import pathlib

from .cases import read
from .labels import COLUMNS

HERE = pathlib.Path(__file__).parent


def build(cands=HERE / "candidates_supported.jsonl", sheets=HERE / "sheets_supported",
          out=HERE / "label_tool_supported.html") -> int:
    cases = {c["id"]: c for c in read(cands)}
    data = {"columns": COLUMNS, "n": len(cases), "sheets": {}, "specs": {}}
    for r in ("A", "B"):
        with open(pathlib.Path(sheets) / f"reviewer_{r}.csv", newline="", encoding="utf-8-sig") as f:
            rd = csv.reader(f)
            head = next(rd)
            if head != COLUMNS:
                raise SystemExit(f"reviewer_{r}.csv columns differ from labels.COLUMNS")
            data["sheets"][r] = [row for row in rd]
    for cid, c in cases.items():
        if c.get("spec_urls"):
            data["specs"][cid] = c["spec_urls"]
    blob = json.dumps(data).replace("</", "<\\/")            # keep the JSON safe inside a <script> tag
    html = (HERE / "label_tool_template.html").read_text(encoding="utf-8").replace("__DATA__", blob)
    pathlib.Path(out).write_text(html, encoding="utf-8")
    return len(cases)


if __name__ == "__main__":
    print(build(), "cases embedded ->", HERE / "label_tool_supported.html")
