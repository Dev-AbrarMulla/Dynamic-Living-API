"""Dataset pipeline: case format, change detection, labelling agreement, leakage-free locked split, statistics."""
import csv
import json

import pytest

from dataset import labels, split, stats
from dataset.build_candidates import build_payload, changes_between, contract_for
from dataset.cases import new_label, read, validate, write
from dataset.perturb import perturb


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


# ---------------------------------------------------------------- locked, leak-free split
def test_split_keeps_groups_together_and_is_deterministic(tmp_path):
    cases = [mk(i, f"api{i % 9}") for i in range(90)]
    write(tmp_path / "l.jsonl", cases)
    m1 = split.make(tmp_path / "l.jsonl", tmp_path)
    m2 = split.make(tmp_path / "l.jsonl", tmp_path)
    assert m1 == m2
    dev, test = read(tmp_path / "dev.jsonl"), read(tmp_path / "test.jsonl")
    assert dev and test
    assert sum(c['source'] == 'real_public' for c in dev + test) == 90      # every original, once
    assert sum(c['source'] == 'perturbed' for c in dev + test) == 90         # plus one twin each
    assert {c["group"] for c in dev}.isdisjoint({c["group"] for c in test})
    assert split.check(tmp_path) == []


def test_split_ignores_unlabelled_cases(tmp_path):
    cases = [mk(i, f"api{i % 6}") for i in range(30)] + [mk(99, "apiX", status="pending")]
    write(tmp_path / "l.jsonl", cases)
    split.make(tmp_path / "l.jsonl", tmp_path)
    assert "c99" not in {c["id"] for c in read(tmp_path / "dev.jsonl") + read(tmp_path / "test.jsonl")}


def test_silent_change_to_test_set_is_detected(tmp_path):
    write(tmp_path / "l.jsonl", [mk(i, f"api{i % 6}") for i in range(30)])
    split.make(tmp_path / "l.jsonl", tmp_path)
    test = read(tmp_path / "test.jsonl")
    write(tmp_path / "test.jsonl", test[:-1])          # someone quietly drops a hard case
    assert any("changed" in p for p in split.check(tmp_path))


def test_leak_across_sides_is_detected(tmp_path):
    write(tmp_path / "l.jsonl", [mk(i, f"api{i % 6}") for i in range(30)])
    split.make(tmp_path / "l.jsonl", tmp_path)
    dev, test = read(tmp_path / "dev.jsonl"), read(tmp_path / "test.jsonl")
    write(tmp_path / "dev.jsonl", dev + [test[0]])     # a test case sneaks into dev
    assert split.check(tmp_path)


# ---------------------------------------------------------------- perturbation & stats
def test_perturbation_keeps_the_tested_pair_and_changes_the_rest():
    c = mk(1, "g")
    p = perturb(c)
    assert p["source"] == "perturbed" and p["group"] == c["group"] and p["label"] == c["label"]
    assert "city" in p["before"] and "province" in p["after"]          # the pair under test survives
    assert "x" not in p["before"] and "x" not in p["after"]            # unrelated names are gone
    assert p["before"]["city"] != "Dubai"                              # values are regenerated
    assert perturb(c) == p                                             # deterministic


def test_wilson_interval_matches_known_values():
    lo, hi = stats.wilson_ci(36, 40)
    assert 0.76 < lo < 0.78 and 0.95 < hi < 0.97                       # the "small test set" example in the docs
    assert stats.wilson_ci(0, 0) == (0.0, 1.0)
    lo, hi = stats.wilson_ci(100, 100)
    assert hi == pytest.approx(1.0) and lo > 0.95


def test_contamination_check():
    res = [{"id": i, "source": "real_public", "kind": "rename", "correct": True} for i in range(40)]
    res += [{"id": f"u{i}", "source": "team_written", "kind": "rename", "correct": i < 15} for i in range(40)]
    assert "memorisation" in stats.contamination_check(res)["verdict"]
    same = [dict(r, correct=True) for r in res]
    assert "no clear gap" in stats.contamination_check(same)["verdict"]
    assert "not enough" in stats.contamination_check(res[:5])["verdict"]


def test_semantic_rename_with_no_name_overlap_is_proposed_only_when_unambiguous():
    # city -> province share no letters; the only removed and only added string in the same place
    got = list(changes_between({"city": "string", "n": "integer"}, {"province": "string", "n": "integer"}))
    assert [(k, o, n, ev) for k, o, n, _, _, ev in got] == [("rename", "city", "province", "only_candidate")]
    # two removed + two added of the same type: ambiguous, so nothing is proposed
    assert list(changes_between({"a": "string", "b": "string"}, {"x": "string", "y": "string"})) == []


def test_split_adds_perturbed_twins_on_the_same_side(tmp_path):
    write(tmp_path / "l.jsonl", [mk(i, f"api{i % 6}") for i in range(30)])
    split.make(tmp_path / "l.jsonl", tmp_path)
    for name in ("dev", "test"):
        rows = read(tmp_path / f"{name}.jsonl")
        orig = {c["id"] for c in rows if c["source"] == "real_public"}
        twins = {c["perturbed_from"] for c in rows if c["source"] == "perturbed"}
        assert orig == twins and orig            # every original has its twin, on the same side
    assert split.check(tmp_path) == []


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
