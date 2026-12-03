"""Dataset pipeline: case format, change detection, labelling and agreement, the labelling tool."""
import csv
import json

import pytest

from dataset import labels
from dataset.build_candidates import build_payload, changes_between, contract_for
from dataset.cases import new_label, read, validate, write


def mk(i, group, kind="rename", old="city", new="province", status="agreed", outcome="recover"):
    lb = new_label()
    lb.update(status=status, expected_outcome=outcome if status == "agreed" else None, same_field="yes")
    return {"id": f"c{i}", "source": "real_public", "group": group, "side": "response", "api": group,
            "versions": ["1", "2"], "change": {"kind": kind, "old": old, "new": new},
            "before": {"city": "Dubai", "x": {"a": 1}}, "after": {"province": "Dubai", "x": {"a": 2}},
            "contract": {"city": "str"}, "proxy_supported": True, "label": lb}


# ---------------------------------------------------------------- change detection
def test_detects_rename_move_and_type_change():
    a = {"city": "string", "n": "integer", "id": "string", "meta": "object", "meta.zone": "string"}
    b = {"province": "string", "n": "string", "wrap": "object", "wrap.id": "string", "meta": "object"}
    got = {(k, o, n) for k, o, n, _, _, _ in changes_between(a, b)}
    assert ("rename", "city", "province") in got
    assert ("move", "id", "wrap.id") in got
    assert ("type_change", "n", "n") in got


def test_unrelated_types_are_not_paired_as_renames():
    a = {"price": "number"}
    b = {"label": "string"}
    assert list(changes_between(a, b)) == []


def test_payload_builder_nests_paths_and_lists():
    p = build_payload({"a": "object", "a.b": "string", "items[]": "array", "items[].id": "integer"}, "s")
    assert isinstance(p["a"]["b"], str) and isinstance(p["items"][0]["id"], int)
    assert build_payload({"a": "string"}, "s") == build_payload({"a": "string"}, "s")   # deterministic


def test_contract_uses_changed_field_and_siblings():
    c = contract_for({"user.name": "string", "user.age": "integer", "other": "string"}, "user.name")
    assert c == {"user.name": "str", "user.age": "int"}


# ---------------------------------------------------------------- case format
def test_validator_catches_bad_cases():
    ok = mk(1, "g")
    assert validate(ok) == []
    bad = json.loads(json.dumps(ok))
    bad["source"] = "made_up"
    bad["label"]["expected_outcome"] = None
    assert len(validate(bad)) == 2


# ---------------------------------------------------------------- labelling
def test_kappa_perfect_chance_and_partial():
    assert labels.cohens_kappa([("yes", "yes"), ("no", "no")]) == 1.0
    assert labels.cohens_kappa([("yes", "no"), ("no", "yes")]) == -1.0
    k = labels.cohens_kappa([("yes", "yes")] * 6 + [("no", "no")] * 2 + [("yes", "no")] * 2)
    assert 0.4 < k < 0.7


def test_two_reviewer_merge_flow(tmp_path):
    cands = [mk(i, f"g{i}") for i in range(4)]
    for c in cands:
        c["label"] = new_label()
    write(tmp_path / "c.jsonl", cands)
    sheets = tmp_path / "s"
    assert labels.make_sheets(tmp_path / "c.jsonl", sheets) == 4
    # reviewers get different orders (no anchoring)
    ids = lambda r: [row["case_id"] for row in csv.DictReader(open(sheets / f"reviewer_{r}.csv", encoding="utf-8"))]
    assert sorted(ids("A")) == sorted(ids("B"))

    def answer(r, mapping):
        rows = list(csv.DictReader(open(sheets / f"reviewer_{r}.csv", encoding="utf-8")))
        with open(sheets / f"reviewer_{r}.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=rows[0].keys())
            w.writeheader()
            for row in rows:
                row["same_field (yes/no/unsure)"] = mapping[row["case_id"]]
                w.writerow(row)
    answer("A", {"c0": "yes", "c1": "no", "c2": "yes", "c3": "unsure"})
    answer("B", {"c0": "yes", "c1": "no", "c2": "no", "c3": "unsure"})
    r = labels.merge(tmp_path / "c.jsonl", sheets, tmp_path / "out.jsonl")
    assert r["agreed"] == 2 and r["disputed"] == 1 and r["excluded"] == 1
    out = {c["id"]: c for c in read(tmp_path / "out.jsonl")}
    assert out["c0"]["label"]["expected_outcome"] == "recover"
    assert out["c1"]["label"]["expected_outcome"] == "safe_stop"      # "no" = system must NOT map them
    assert out["c2"]["label"]["status"] == "disputed"
    # the team settles the dispute
    (sheets / "resolutions.csv").write_text("case_id,same_field\nc2,yes\n", encoding="utf-8")
    r = labels.merge(tmp_path / "c.jsonl", sheets, tmp_path / "out.jsonl")
    assert r["agreed"] == 3 and r["disputed"] == 0


def test_bad_answer_is_rejected(tmp_path):
    p = tmp_path / "s.csv"
    p.write_text("case_id,same_field (yes/no/unsure)\nc1,maybe\n", encoding="utf-8")
    with pytest.raises(ValueError):
        labels._load_sheet(p)


def test_semantic_rename_with_no_name_overlap_is_proposed_only_when_unambiguous():
    # city -> province share no letters; the only removed and only added string in the same place
    got = list(changes_between({"city": "string", "n": "integer"}, {"province": "string", "n": "integer"}))
    assert [(k, o, n, ev) for k, o, n, _, _, ev in got] == [("rename", "city", "province", "only_candidate")]
    # two removed + two added of the same type: ambiguous, so nothing is proposed
    assert list(changes_between({"a": "string", "b": "string"}, {"x": "string", "y": "string"})) == []


def test_label_tool_embeds_both_sheets_and_matches_merge_columns(tmp_path):
    import re
    from dataset.make_label_tool import build
    cands = [mk(i, f"g{i}") for i in range(3)]
    for c in cands:
        c["label"] = new_label()
        c["spec_urls"] = ["https://x/a.json", "https://x/b.json"]
    cands[0]["change"].update(old="a</script><b>", new="b")        # hostile text must not break the page
    write(tmp_path / "c.jsonl", cands)
    labels.make_sheets(tmp_path / "c.jsonl", tmp_path / "s")
    assert build(tmp_path / "c.jsonl", tmp_path / "s", tmp_path / "t.html") == 3
    html = (tmp_path / "t.html").read_text(encoding="utf-8")
    blob = re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S).group(1)
    data = json.loads(blob.replace("<\\/", "</"))
    assert data["columns"] == labels.COLUMNS and len(data["sheets"]["A"]) == len(data["sheets"]["B"]) == 3
    assert "</script><b>" not in blob and set(data["specs"]) == {c["id"] for c in cands}


def _solo_setup(tmp_path, n=6):
    cands = [mk(i, f"g{i}") for i in range(n)]
    for c in cands:
        c["label"] = new_label()
    write(tmp_path / "c.jsonl", cands)
    sheets = tmp_path / "s"
    labels.make_sheets(tmp_path / "c.jsonl", sheets)
    return sheets

def _answer(path, mapping):
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=rows[0].keys())
        w.writeheader()
        for row in rows:
            row["same_field (yes/no/unsure)"] = mapping.get(row["case_id"], "")
            w.writerow(row)


def test_solo_mode_needs_flag_and_labels_the_basis(tmp_path):
    sheets = _solo_setup(tmp_path)
    _answer(sheets / "reviewer_A.csv", {"c0": "yes", "c1": "no", "c2": "unsure", "c3": "yes"})   # c4, c5 unanswered
    # without the flag a single reviewer is NOT enough: two-person rules stay strict
    strict = labels.merge(tmp_path / "c.jsonl", sheets, tmp_path / "o.jsonl")
    assert strict["agreed"] == 0 and strict["pending"] == 6
    (sheets / "reviewer_B.csv").unlink()           # solo: no second sheet at all
    r = labels.merge(tmp_path / "c.jsonl", sheets, tmp_path / "o.jsonl", allow_single=True)
    assert r["agreed"] == 3 and r["excluded"] == 1 and r["pending"] == 2
    assert r["single_reviewer"] == 3 and r["kappa"] is None
    out = {c["id"]: c for c in read(tmp_path / "o.jsonl")}
    assert out["c0"]["label"]["basis"] == "single_reviewer" and out["c1"]["label"]["expected_outcome"] == "safe_stop"


def test_solo_retest_gives_agreement_and_flags_changes_of_mind(tmp_path):
    sheets = _solo_setup(tmp_path)
    first = {"c0": "yes", "c1": "no", "c2": "yes", "c3": "no", "c4": "yes", "c5": "yes"}
    _answer(sheets / "reviewer_A.csv", first)
    again = {"c0": "yes", "c1": "no", "c2": "no"}                  # a partial second pass, one change of mind
    _answer(sheets / "reviewer_B.csv", again)
    r = labels.merge(tmp_path / "c.jsonl", sheets, tmp_path / "o.jsonl", allow_single=True)
    assert r["answered_twice"] == 3 and r["raw_agreement"] == round(2 / 3, 3)
    assert r["disputed"] == 1 and r["single_reviewer"] == 3 and r["two_passes_agree"] == 2
    (sheets / "resolutions.csv").write_text("case_id,same_field\nc2,yes\n", encoding="utf-8")
    r = labels.merge(tmp_path / "c.jsonl", sheets, tmp_path / "o.jsonl", allow_single=True)
    assert r["disputed"] == 0 and r["resolved_by_discussion"] == 1 and r["agreed"] == 6
