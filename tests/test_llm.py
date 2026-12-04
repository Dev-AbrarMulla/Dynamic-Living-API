"""Model layer + code-computed confidence. No network: providers are tested with httpx.MockTransport."""
import json

import httpx
import pytest

from healer import llm, reasoner

C = {"city": "str", "lat": "float", "lng": "float", "distance_km": "float"}
GOOD = {"city": "Dubai", "lat": 25.2, "lng": 55.3, "distance_km": 12.4}
BAD = {"province": "Dubai", "lat": 25.2, "lng": 55.3, "distance_km": 12.4}
ERRS = [{"field": "city", "kind": "missing"}]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ("HEALER_ENGINE", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "HEALER_OPENAI_BASE", "HEALER_OPENAI_KEY",
              "HEALER_MODEL", "HEALER_SAMPLES", "HEALER_FALLBACK", "HEALER_MIN_AGREEMENT", "HEALER_CROSSCHECK",
              "HEALER_RULES_FIRST"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HEALER_RULES_FIRST", "0")   # these tests exercise the model path; hybrid tests opt in
    yield
    llm._client = None


def m(source, conf=0.9, target="city", transform="identity"):
    return {"target": target, "source": source, "transform": transform, "factor": 1, "confidence": conf,
            "rationale": "test"}


def scripted(monkeypatch, answers):
    """Make llm.complete_json return these answers in order (an Exception instance is raised)."""
    it = iter(answers)

    def fake(prompt, schema, temperature=0.0, eng=None, retries=1):
        a = next(it)
        if isinstance(a, Exception):
            raise a
        return a
    monkeypatch.setattr(llm, "complete_json", fake)


# ----------------------------------------------------------------------------- engine + schema
def test_engine_selection(monkeypatch):
    assert llm.engine() == "heuristic"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    assert llm.engine() == "anthropic"
    monkeypatch.setenv("GEMINI_API_KEY", "y")
    assert llm.engine() == "gemini"                 # free tier preferred when both exist
    monkeypatch.setenv("HEALER_ENGINE", "openai")
    assert llm.engine() == "openai"
    monkeypatch.setenv("HEALER_ENGINE", "gpt-maybe")
    with pytest.raises(llm.LLMError):
        llm.engine()


def test_openai_needs_explicit_model():
    with pytest.raises(llm.LLMError):
        llm.model_name("openai")


def test_schema_check():
    s = reasoner.MAPPING_SCHEMA
    assert llm.check({"mappings": [m("province")]}, s) == []
    assert llm.check({"mappings": [{**m("province"), "transform": "eval"}]}, s)          # not whitelisted
    assert llm.check({"mappings": [{**m("province"), "extra": 1}]}, s)                  # additionalProperties
    assert llm.check({"mappings": [{**m("province"), "confidence": True}]}, s)          # bool is not a number
    assert llm.check({"mappings": [m(None)]}, s) == []                                  # null source allowed


# ----------------------------------------------------------------------------- providers
def mock(handler):
    llm._client = httpx.Client(transport=httpx.MockTransport(handler))


def test_gemini_request_shape_and_parse(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k1")
    seen = {}

    def h(req):
        seen.update(url=str(req.url), key=req.headers.get("x-goog-api-key"), body=json.loads(req.content))
        text = json.dumps({"mappings": [m("province")]})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": text}]}}]})
    mock(h)
    out = llm.complete_json("p", reasoner.MAPPING_SCHEMA, eng="gemini")
    assert out["mappings"][0]["source"] == "province"
    assert ":generateContent" in seen["url"] and "key=" not in seen["url"] and seen["key"] == "k1"
    assert seen["body"]["generationConfig"]["responseMimeType"] == "application/json"


def test_openai_compatible_local_server_without_key(monkeypatch):
    monkeypatch.setenv("HEALER_OPENAI_BASE", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEALER_MODEL", "llama3.1")
    seen = {}

    def h(req):
        seen.update(url=str(req.url), auth=req.headers.get("authorization"), body=json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"mappings": []})}}]})
    mock(h)
    assert llm.complete_json("p", reasoner.MAPPING_SCHEMA, eng="openai") == {"mappings": []}
    assert seen["url"] == "http://127.0.0.1:11434/v1/chat/completions" and seen["auth"] is None
    assert seen["body"]["model"] == "llama3.1" and seen["body"]["response_format"] == {"type": "json_object"}


def test_invalid_json_is_retried_once_then_refused(monkeypatch):
    monkeypatch.setenv("HEALER_OPENAI_BASE", "http://x/v1")
    monkeypatch.setenv("HEALER_MODEL", "m")
    replies = iter(["not json at all", json.dumps({"mappings": [m("province")]})])
    mock(lambda req: httpx.Response(200, json={"choices": [{"message": {"content": next(replies)}}]}))
    assert llm.complete_json("p", reasoner.MAPPING_SCHEMA, eng="openai")["mappings"][0]["source"] == "province"
    mock(lambda req: httpx.Response(200, json={"choices": [{"message": {"content": '{"mappings": "nope"}'}}]}))
    with pytest.raises(llm.LLMError):
        llm.complete_json("p", reasoner.MAPPING_SCHEMA, eng="openai")


def test_http_error_is_an_llm_error(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    mock(lambda req: httpx.Response(429, text="quota"))
    with pytest.raises(llm.LLMError, match="429"):
        llm.complete_json("p", reasoner.MAPPING_SCHEMA, eng="gemini")


# ----------------------------------------------------------------------------- confidence by code
def test_unanimous_samples_keep_model_confidence(monkeypatch):
    scripted(monkeypatch, [{"mappings": [m("province", 0.9)]}] * 3)
    out = reasoner.llm_mapping(C, ERRS, BAD, GOOD, k=3, eng="openai")
    assert out[0]["source"] == "province" and out[0]["confidence"] == 0.9 and out[0]["agreement"] == 1.0


def test_model_cannot_raise_confidence_but_can_lower_it(monkeypatch):
    scripted(monkeypatch, [{"mappings": [m("province", 0.3)]}] * 3)
    assert reasoner.llm_mapping(C, ERRS, BAD, GOOD, k=3, eng="openai")[0]["confidence"] == 0.3


def test_two_of_three_is_not_enough_by_default(monkeypatch):
    scripted(monkeypatch, [{"mappings": [m("province", 0.99)]}, {"mappings": [m("province", 0.99)]},
                           {"mappings": [m("lat", 0.99)]}])
    assert reasoner.llm_mapping(C, ERRS, BAD, GOOD, k=3, eng="openai")[0]["confidence"] == 0.0


def test_two_of_three_passes_when_configured(monkeypatch):
    monkeypatch.setenv("HEALER_MIN_AGREEMENT", "0.6")
    scripted(monkeypatch, [{"mappings": [m("province", 0.99)]}, {"mappings": [m("province", 0.99)]},
                           {"mappings": [m("lat", 0.99)]}])
    assert reasoner.llm_mapping(C, ERRS, BAD, GOOD, k=3, eng="openai")[0]["confidence"] == pytest.approx(0.667, abs=1e-3)


def test_failed_samples_count_against_agreement(monkeypatch):
    monkeypatch.setenv("HEALER_MIN_AGREEMENT", "0.6")
    scripted(monkeypatch, [{"mappings": [m("province")]}, llm.LLMError("timeout"), llm.LLMError("timeout")])
    out = reasoner.llm_mapping(C, ERRS, BAD, GOOD, k=3, eng="openai")
    assert out[0]["agreement"] == pytest.approx(1 / 3, abs=1e-3) and out[0]["confidence"] == 0.0


def test_all_samples_failing_raises(monkeypatch):
    scripted(monkeypatch, [llm.LLMError("x")] * 3)
    with pytest.raises(llm.LLMError):
        reasoner.llm_mapping(C, ERRS, BAD, GOOD, k=3, eng="openai")


def test_null_source_means_gone(monkeypatch):
    scripted(monkeypatch, [{"mappings": [m(None, 0.0)]}] * 3)
    assert reasoner.llm_mapping(C, ERRS, BAD, GOOD, k=3, eng="openai")[0]["confidence"] == 0.0


def test_sign_flip_is_never_auto_fixed_even_if_model_is_sure(monkeypatch):
    scripted(monkeypatch, [{"mappings": [m("lat", 0.99, target="lat")]}] * 3)
    out = reasoner.llm_mapping(C, [{"field": "lat", "kind": "sign"}], GOOD, GOOD, k=3, eng="openai")
    assert out[0]["confidence"] == 0.0


def test_one_source_cannot_feed_two_fields(monkeypatch):
    payload = {"province": "Dubai", "location": {"lat": 25.2}, "distance_km": 12.4}
    errs = [{"field": "lat", "kind": "missing"}, {"field": "lng", "kind": "missing"}]
    ans = {"mappings": [m("location.lat", 0.95, target="lat"), m("location.lat", 0.95, target="lng")]}
    monkeypatch.setenv("HEALER_CROSSCHECK", "off")
    scripted(monkeypatch, [ans] * 3)
    out = reasoner.llm_mapping(C, errs, payload, GOOD, k=3, eng="openai")
    assert all(x["confidence"] == 0.0 for x in out)


def test_crosscheck_blocks_confident_disagreement(monkeypatch):
    # rules are sure city -> city_name (value identical to last good); the model insists on 'zq'
    payload = {"city_name": "Dubai", "zq": "Gulf", "lat": 25.2, "lng": 55.3, "distance_km": 12.4}
    scripted(monkeypatch, [{"mappings": [m("zq", 0.99)]}] * 3)
    out = reasoner.llm_mapping(C, ERRS, payload, GOOD, k=3, eng="openai")
    assert out[0]["confidence"] == 0.0 and "rule check" in out[0]["rationale"]


def test_crosscheck_caps_when_rules_see_two_candidates(monkeypatch):
    payload = {"city_name": "Dubai", "region": "Gulf", "lat": 25.2, "lng": 55.3, "distance_km": 12.4}
    scripted(monkeypatch, [{"mappings": [m("region", 0.99)]}] * 3)
    assert reasoner.llm_mapping(C, ERRS, payload, GOOD, k=3, eng="openai")[0]["confidence"] <= 0.4


def test_crosscheck_off_lets_the_model_decide(monkeypatch):
    monkeypatch.setenv("HEALER_CROSSCHECK", "off")
    payload = {"city_name": "Dubai", "region": "Gulf", "lat": 25.2, "lng": 55.3, "distance_km": 12.4}
    scripted(monkeypatch, [{"mappings": [m("region", 0.99)]}] * 3)
    assert reasoner.llm_mapping(C, ERRS, payload, GOOD, k=3, eng="openai")[0]["confidence"] == 0.99


# ----------------------------------------------------------------------------- no silent fallback
def test_no_key_means_rule_engine_and_says_so():
    _, eng = reasoner.propose(C, ERRS, BAD, GOOD)
    assert eng == "heuristic"


def test_model_failure_refuses_by_default(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    scripted(monkeypatch, [llm.LLMError("quota")] * 3)
    out, eng = reasoner.propose(C, ERRS, BAD, GOOD)
    assert eng == "gemini-error" and all(x["confidence"] == 0 and x["source"] is None for x in out)


def test_model_failure_falls_back_only_when_asked(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("HEALER_FALLBACK", "heuristic")
    scripted(monkeypatch, [llm.LLMError("quota")] * 3)
    _, eng = reasoner.propose(C, ERRS, BAD, GOOD)
    assert eng == "heuristic-fallback"


def test_bad_engine_config_refuses():
    import os
    os.environ["HEALER_ENGINE"] = "nonsense"
    try:
        out, eng = reasoner.propose(C, ERRS, BAD, GOOD)
    finally:
        del os.environ["HEALER_ENGINE"]
    assert eng == "config-error" and out[0]["confidence"] == 0.0


def test_rate_limit_is_waited_out_not_counted_as_failure(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    replies = iter([httpx.Response(429, headers={"retry-after": "1"}, text="slow down"),
                    httpx.Response(503, text="busy"),
                    httpx.Response(200, json={"candidates": [{"content": {"parts": [
                        {"text": json.dumps({"mappings": [m("province")]})}]}}]})])
    mock(lambda req: next(replies))
    assert llm.complete_json("p", reasoner.MAPPING_SCHEMA, eng="gemini")["mappings"][0]["source"] == "province"


def test_rate_limit_gives_up_eventually(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("HEALER_LLM_RETRIES", "2")
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    mock(lambda req: httpx.Response(429, text="quota"))
    with pytest.raises(llm.LLMError, match="429"):
        llm.complete_json("p", reasoner.MAPPING_SCHEMA, eng="gemini")



# ----------------------------------------------------------------------------- votes compare EFFECTS (1 Dec fix)

def test_noop_conversion_is_the_same_vote(monkeypatch):
    """'copy' and 'copy as int' on a value that is already an int are one answer, not a split vote."""
    payload, good = {"imageCount": 7}, {"ImageCount": 5}
    errs = [{"field": "ImageCount", "kind": "missing"}]
    monkeypatch.setenv("HEALER_CROSSCHECK", "off")
    scripted(monkeypatch, [{"mappings": [m("imageCount", 1.0, target="ImageCount")]},
                           {"mappings": [m("imageCount", 1.0, target="ImageCount", transform="to_int")]},
                           {"mappings": [m("imageCount", 1.0, target="ImageCount")]}])
    out = reasoner.llm_mapping({"ImageCount": "int"}, errs, payload, good, k=3, eng="openai")[0]
    assert out["agreement"] == 1.0 and out["confidence"] == 1.0
    assert "votes: imageCount x3" in out["rationale"]


def test_a_real_conversion_still_splits_the_vote(monkeypatch):
    payload, good = {"count": 7}, {"total": 5}
    errs = [{"field": "total", "kind": "missing"}]
    monkeypatch.setenv("HEALER_CROSSCHECK", "off")
    scripted(monkeypatch, [{"mappings": [m("count", 1.0, target="total")]},
                           {"mappings": [m("count", 1.0, target="total", transform="to_str")]},     # int -> "7": changes the value
                           {"mappings": [m("count", 1.0, target="total")]}])
    out = reasoner.llm_mapping({"total": "int"}, errs, payload, good, k=3, eng="openai")[0]
    assert out["agreement"] == pytest.approx(2 / 3, abs=1e-3) and out["confidence"] == 0.0


def test_rules_confident_in_the_same_field_do_not_veto(monkeypatch):
    """The 1 Dec bug: rules said 'imageCount, identity', Gemini said 'imageCount, to_int' -> vetoed. Not any more."""
    payload, good = {"imageCount": 7}, {"ImageCount": 5}
    errs = [{"field": "ImageCount", "kind": "missing"}]
    monkeypatch.setattr(reasoner, "heuristic_mapping", lambda *a: [
        {"target": "ImageCount", "source": "imageCount", "transform": "identity", "factor": 1,
         "confidence": 0.95, "rationale": "name match"}])
    scripted(monkeypatch, [{"mappings": [m("imageCount", 1.0, target="ImageCount", transform="to_int")]}] * 3)
    out = reasoner.llm_mapping({"ImageCount": "int"}, errs, payload, good, k=3, eng="openai")[0]
    assert out["confidence"] == 1.0


def test_rules_confident_in_a_different_conversion_still_veto(monkeypatch):
    payload, good = {"distance_m": 12930.0}, {"distance_km": 12.93}
    errs = [{"field": "distance_km", "kind": "missing"}]
    monkeypatch.setattr(reasoner, "heuristic_mapping", lambda *a: [
        {"target": "distance_km", "source": "distance_m", "transform": "scale", "factor": 0.001,
         "confidence": 0.9, "rationale": "unit suffix"}])
    scripted(monkeypatch, [{"mappings": [m("distance_m", 0.99, target="distance_km")]}] * 3)   # forgot the unit
    out = reasoner.llm_mapping({"distance_km": "float"}, errs, payload, good, k=3, eng="openai")[0]
    assert out["confidence"] == 0.0 and "rule check" in out["rationale"]


# ----------------------------------------------------------------------------- code rules added after the 178-case Gemini run (2 Dec)

def scale(source, factor, target, conf=0.95):
    return {"target": target, "source": source, "transform": "scale", "factor": factor, "confidence": conf,
            "rationale": "test"}


def _run_three(monkeypatch, mapping, contract, errs, payload, good):
    monkeypatch.setenv("HEALER_CROSSCHECK", "off")
    scripted(monkeypatch, [{"mappings": [mapping]}] * 3)
    return reasoner.llm_mapping(contract, errs, payload, good, k=3, eng="openai")[0]


def test_lookalike_source_is_refused_even_when_the_model_agrees(monkeypatch):
    """a-r03: Gemini mapped city <- 'cіty' (Cyrillic i) 3/3 at 0.95. Look-alike names never match."""
    out = _run_three(monkeypatch, m("cіty", 0.95), {"city": "str"},
                     [{"field": "city", "kind": "missing"}], {"cіty": "Dubai"}, {"city": "Dubai"})
    assert out["confidence"] == 0.0 and "look-alike" in out["rationale"]


def test_fahrenheit_to_celsius_scale_is_refused(monkeypatch):
    """r-weather-unit_rename: F -> C needs an offset, so no single factor is right."""
    out = _run_three(monkeypatch, scale("temperature_f", 5 / 9, "temperature_c"), {"temperature_c": "float"},
                     [{"field": "temperature_c", "kind": "missing"}], {"temperature_f": 88.7}, {"temperature_c": 31.5})
    assert out["confidence"] == 0.0 and "not a known linear conversion" in out["rationale"]


def test_miles_to_km_scale_is_refused(monkeypatch):
    """a-r05: miles is not in the conversion table, so the proxy refuses instead of trusting the factor."""
    out = _run_three(monkeypatch, scale("distance_mi", 1.609344, "distance_km"), {"distance_km": "float"},
                     [{"field": "distance_km", "kind": "missing"}], {"distance_mi": 7.707}, {"distance_km": 12.4})
    assert out["confidence"] == 0.0


def test_known_conversion_from_the_names_is_allowed(monkeypatch):
    out = _run_three(monkeypatch, scale("distance_m", 0.001, "distance_km"), {"distance_km": "float"},
                     [{"field": "distance_km", "kind": "missing"}], {"distance_m": 12400}, {"distance_km": 12.4})
    assert out["confidence"] == 0.95


def test_wrong_factor_for_a_known_conversion_is_refused(monkeypatch):
    out = _run_three(monkeypatch, scale("distance_m", 0.01, "distance_km"), {"distance_km": "float"},
                     [{"field": "distance_km", "kind": "missing"}], {"distance_m": 12400}, {"distance_km": 12.4})
    assert out["confidence"] == 0.0


def test_observed_silent_unit_change_is_allowed(monkeypatch):
    """Same name, value 1000x the known-good one: the factor the detector measured is accepted."""
    errs = [{"field": "distance_km", "kind": "magnitude", "factor": 0.001, "value": 12400, "range": [10, 15]}]
    out = _run_three(monkeypatch, scale("distance_km", 0.001, "distance_km"), {"distance_km": "float"},
                     errs, {"distance_km": 12400}, {"distance_km": 12.4})
    assert out["confidence"] == 0.95


# ----------------------------------------------------------------------------- hybrid: rules first, model for the rest
def _hybrid(monkeypatch, answers):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("HEALER_RULES_FIRST", "1")
    monkeypatch.setenv("HEALER_CROSSCHECK", "off")
    calls = []

    def fake(prompt, schema, temperature=0.0, eng=None, retries=1):
        calls.append(prompt)
        a = answers[len(calls) - 1]
        if isinstance(a, Exception):
            raise a
        return a
    monkeypatch.setattr(llm, "complete_json", fake)
    return calls


def test_hybrid_uses_no_model_call_when_the_rules_are_confident(monkeypatch):
    calls = _hybrid(monkeypatch, [])
    out, eng = reasoner.propose(C, ERRS, BAD, GOOD)
    assert eng == "rules" and calls == [] and out[0]["source"] == "province"


def test_hybrid_asks_the_model_only_about_fields_the_rules_refuse(monkeypatch):
    payload = {"province": "Dubai", "lat": 25.2, "lng": 55.3, "zz_label": "x"}
    errs = [{"field": "city", "kind": "missing"}, {"field": "distance_km", "kind": "missing"}]
    calls = _hybrid(monkeypatch, [{"mappings": [m("zz_label", 0.9, target="distance_km", transform="to_float")]}] * 3)
    out, eng = reasoner.propose(C, errs, payload, GOOD)
    assert eng == "rules+gemini" and len(calls) == 3
    assert all("city" not in c.split("Violations:")[1].split("\n")[0] for c in calls)
    assert {x["target"]: x["source"] for x in out} == {"city": "province", "distance_km": "zz_label"}


def test_hybrid_model_cannot_reuse_a_source_the_rules_took(monkeypatch):
    payload = {"province": "Dubai", "lat": 25.2, "lng": 55.3}
    errs = [{"field": "city", "kind": "missing"}, {"field": "distance_km", "kind": "missing"}]
    _hybrid(monkeypatch, [{"mappings": [m("province", 0.9, target="distance_km", transform="to_float")]}] * 3)
    out, _ = reasoner.propose(C, errs, payload, GOOD)
    dist = next(x for x in out if x["target"] == "distance_km")
    assert dist["confidence"] == 0.0 and "already used by the rules" in dist["rationale"]


def test_hybrid_model_failure_keeps_rules_answers_and_refuses_the_rest(monkeypatch):
    payload = {"province": "Dubai", "lat": 25.2, "lng": 55.3, "zz_label": "x"}
    errs = [{"field": "city", "kind": "missing"}, {"field": "distance_km", "kind": "missing"}]
    _hybrid(monkeypatch, [llm.LLMError("quota")] * 3)
    out, eng = reasoner.propose(C, errs, payload, GOOD)
    got = {x["target"]: (x["source"], x["confidence"]) for x in out}
    assert eng == "rules+gemini-error" and got["city"][0] == "province" and got["distance_km"] == (None, 0.0)


def test_hybrid_is_the_default_when_a_model_is_used(monkeypatch):
    monkeypatch.delenv("HEALER_RULES_FIRST")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(llm, "complete_json", lambda *a, **k: (_ for _ in ()).throw(AssertionError("model called")))
    out, eng = reasoner.propose(C, ERRS, BAD, GOOD)
    assert eng == "rules" and out[0]["source"] == "province"


# ----------------------------------------------------------------------------- same value, unrelated name
STATE = {"state": "Dubai", "lat": 25.2, "lng": 55.3, "distance_km": 12.4}      # city -> state, same value


def test_same_value_unrelated_name_is_weak_evidence():
    out = reasoner.heuristic_mapping(C, ERRS, STATE, GOOD)
    assert out[0]["source"] == "state" and out[0]["confidence"] == 0.7 and out[0]["evidence"] == "value_only"
    syn = reasoner.heuristic_mapping(C, ERRS, {**STATE, "province": STATE["state"]} | {"state": None}, GOOD)
    assert syn[0]["source"] == "province" and syn[0]["confidence"] >= 0.85 and "evidence" not in syn[0]


def test_hybrid_asks_the_model_for_a_second_opinion(monkeypatch):
    scripted(monkeypatch, [{"mappings": [m(None, 0.0)]}] * 3)          # the model: "state is not the city"
    out, eng = reasoner._rules_first(C, ERRS, STATE, GOOD, "openai")
    assert eng == "openai" and out[0]["source"] is None and out[0]["decided_by"] == "model"
    assert out[0]["rules_view"] == {"source": "state", "confidence": 0.7, "why": "same value, unrelated name"}


def test_hybrid_accepts_when_the_model_agrees(monkeypatch):
    scripted(monkeypatch, [{"mappings": [m("state", 0.8)]}] * 3)
    out, eng = reasoner._rules_first(C, ERRS, STATE, GOOD, "openai")
    assert eng == "openai" and out[0]["source"] == "state" and out[0]["confidence"] == 0.8


# ----------------------------------------------------------------------------- samples run in parallel
def _slow_model(monkeypatch, delay=0.3):
    def fake(prompt, schema, temperature=0.0, eng=None, retries=1):
        import time as _t
        _t.sleep(delay)
        return {"mappings": [m("city_name", 0.9)]}
    monkeypatch.setattr(llm, "complete_json", fake)


def test_samples_are_asked_at_the_same_time(monkeypatch):
    import time as _t
    _slow_model(monkeypatch)
    t0 = _t.perf_counter()
    out = reasoner.llm_mapping(C, ERRS, {"city_name": "Dubai", "lat": 25.2, "lng": 55.3, "distance_km": 12.4},
                               GOOD, k=3, eng="openai")
    assert _t.perf_counter() - t0 < 0.75 and out[0]["agreement"] == 1.0     # 3 x 0.3 s sequentially = 0.9 s


def test_paced_calls_stay_one_after_another(monkeypatch):
    import time as _t
    monkeypatch.setenv("HEALER_LLM_MIN_INTERVAL", "0.01")
    _slow_model(monkeypatch, 0.2)
    t0 = _t.perf_counter()
    reasoner.llm_mapping(C, ERRS, {"city_name": "Dubai", "lat": 25.2, "lng": 55.3, "distance_km": 12.4},
                         GOOD, k=3, eng="openai")
    assert _t.perf_counter() - t0 >= 0.6


# ----------------------------------------------------------------------------- evidence quality
def test_ambiguous_words_are_not_partial_synonyms():
    from healer import names
    assert names.score("osFamily", "stats.lastUpdateTime") < 0.6      # "last" updated is not a family name
    assert names.score("last_name", "surname") >= 0.85                 # but the full match still works


def test_booleans_are_not_value_evidence():
    assert not reasoner.informative(True) and not reasoner.informative(None) and not reasoner.informative(0)
    assert reasoner.informative("Dubai") and reasoner.informative(12.4)
    from healer.contract import violations
    contract = {"isAuthenticatedUser": "bool", "id": "str"}
    good = {"isAuthenticatedUser": True, "id": "u1"}
    bad = {"keepForever": True, "id": "u1"}             # the flag is gone; an unrelated flag happens to be True
    out = reasoner.heuristic_mapping(contract, violations(bad, contract), bad, good)
    assert out[0]["confidence"] < 0.6                   # before the fix: 0.85 on the matching True alone
