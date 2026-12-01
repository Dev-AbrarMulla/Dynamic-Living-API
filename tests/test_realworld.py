"""The labelled real-world cases load into runnable, honest test cases."""
import collections

from eval.realworld import ABSENT, load
from healer.contract import get_path, violations


def test_counts_match_the_labels():
    cs = load()
    assert len(cs) == 45
    assert collections.Counter(c["expected"] for c in cs) == {"recover": 37, "safe_stop": 8}


def test_every_case_breaks_the_contract():
    assert all(violations(c["v2"], c["contract"]) for c in load())


def test_answer_key():
    for c in load():
        old, new = c["change"]["old"], c["change"]["new"]
        for f, want in c["truth"].items():
            if f != old:
                assert want == get_path(c["v1"], f)               # same record: unchanged fields keep values
        if c["expected"] == "safe_stop":
            assert c["truth"][old] == ABSENT                       # nothing is correct except refusing
        else:
            got = get_path(c["v2"], new)
            assert c["truth"][old] == (int(got) if c["contract"][old] == "int" and isinstance(got, str) else got)


def test_changed_numbers_never_keep_their_old_value():
    for c in load():
        old, new = c["change"]["old"], c["change"]["new"]
        ov = get_path(c["v1"], old)
        if isinstance(ov, (int, float)) and not isinstance(ov, bool):
            nv = get_path(c["v2"], new)
            assert float(nv) != float(ov)                           # no value-matching shortcut
