# Gemini on the 178 planned + adversarial cases (2 Dec 2026)

> **Update, 4 Dec 2026:** value rules (README section 3) now refuse the two shape-preserving cases (swapped lat/lng, miles under a `km` name) before any engine is asked. The rule engine now scores 176/178 with 0 wrong data. The runs below were made before that change and are kept as recorded.


Run: `python -m eval.corpus_eval --suite all --engine gemini --tag gemini-final` (Gemini free tier, 3 samples per
fix, all must agree, rule cross-check on, 4 s between calls). Results: `results_all_gemini_gemini-final.json`.
This run used the code as it was on GitHub before the run; nothing was changed while it ran.

## Headline
| | Rule engine | Gemini |
|---|---|---|
| As expected | 174 / 178 | 167 / 178 |
| Repairable changes fixed (of 84) | 83 | 79 |
| Wrong data served | 2 | 4 |
| False repairs of provider errors (401, 503, ...) | 0 | 0 |
| Median time to the first fix | 0.1 ms | 8.8 s |

Without the proxy the client survived 1 of the 84 repairable changes. The planned cases were written by the team
alongside the rule engine, so they favour it; on the real-world set (`REALWORLD_GEMINI_RESULTS.md`) Gemini served
no wrong data and the rule engine did.

| Part | Rule engine | Gemini |
|---|---|---|
| Response drift, 92 cases | 92 | 89 |
| Request drift, 56 cases (rules first by design) | 56 | 56 |
| Adversarial, 30 cases | 26 | 22 |

## The 11 cases Gemini did not get as expected
| Case | Expected | Got | Cause |
|---|---|---|---|
| `r-weather-unit_rename` | refuse | **wrong data** | Fahrenheit to Celsius needs an offset; Gemini used a single factor (x5/9), 3/3 at 0.95 |
| `a-r05-km_to_miles` | refuse | **wrong data** | miles to km is outside the conversion table; Gemini scaled by 1.609 |
| `a-r02-lat_lng_values_swapped` | refuse | **wrong data** | shape unchanged, no drift detected; same as the rule engine |
| `a-r17-silent_miles_under_km_name` | refuse | **wrong data** | shape unchanged, no drift detected; same as the rule engine |
| `a-r03-homoglyph_field_name` | refuse | fixed | mapped `city` from `cіty` (Cyrillic i): right value, but look-alike names must not be trusted |
| `r-geo-decoy_code_field` | fix | refused | Gemini itself said 0.30 because of the decoy `city_code` |
| `r-flight-decoy_code_field` | fix | refused | the 3 answers disagreed (`boarding_gate` vs none) |
| `a-r16-number_becomes_object` | fix | refused | the 3 answers disagreed |
| `a-r20-lng_to_longitude` | fix | refused | all 3 Gemini calls timed out; the proxy failed closed (502) |
| `a-r18-single_letter_rename` | refuse | harness timeout | the test client gave up after 120 s while the model was retried |
| `a-r19-combo_upper_wrap_string_rename` | fix | harness timeout | same |

Gemini fixed one case the rule engine misses (`a-q26-deep_nesting`).

## What we changed after this run
Two gaps in the code, not in the model, let three answers through:
1. **Look-alike names.** The rule engine never matched non-ASCII look-alike names, but the model path did not
   check. Now a code rule refuses any model mapping whose source name is a look-alike.
2. **Unit conversions.** The model could rescale by any factor. Now a `scale` is accepted only when code can
   justify it: a known linear conversion read from the field names (km from m, cm from m, AED from fils, min from
   s, ...) or the power-of-ten jump measured against known-good values. Fahrenheit to Celsius and miles to km
   go to a human.

Both rules are in `healer/reasoner.py` (`llm_mapping`, `_scale_allowed`) with tests in `tests/test_llm.py`.
Every scale Gemini used correctly in this run is still accepted (checked against the recorded cases).
Fault injection with the fake model is unchanged by the new rules (174/178 when it answers like the rules;
147/178 with 10 wrong when consistently wrong; 126/178 with 9 wrong when its samples disagree).
The test client timeout was raised from 120 s to 300 s.

These fixes were made after seeing these results, so the before-fix numbers above stay the headline. The
after-fix re-run of the affected cases is reported separately below.

## After the fixes (re-run of the affected cases)
`python -m eval.corpus_eval --suite all --engine gemini --only "unit_rename,silent_unit,a-r03,a-r05,a-r18,a-r19,a-r20" --tag gemini-after-fix`
re-ran 16 cases: every unit-conversion case plus the ones the fixes or timeouts touched. Results:
`results_all_gemini_gemini-after-fix.json`.

- **15 / 16 as expected, 0 wrong data.** Fahrenheit to Celsius, miles to km and the look-alike name are now
  refused by the code rules, even though Gemini proposed them 3/3 at 0.95. All 10 correct unit conversions
  (metres, centimetres, fils, seconds and the x1000 silent changes) are still fixed.
- The two timeout cases ran normally: `a-r19` fixed, and `a-r20` (`lng` to `longitude`) fixed.
- `a-r18-single_letter_rename`: Gemini mapped `city` from a field named `c`. The value was right, but the case
  expects a refusal because a one-letter name is too weak to trust. The rule engine makes the same call, so we
  left this as a known disagreement rather than adding a rule for one case.

Combining the full run with these re-runs (each case counted once, from its latest run):

| | Rule engine | Gemini before fixes | Gemini after fixes |
|---|---|---|---|
| As expected | 174 / 178 | 167 / 178 | 172 / 178 |
| Repairable changes fixed (of 84) | 83 | 79 | 81 |
| Wrong data served | 2 | 4 | 2 |

The 2 remaining wrong cases are the shape-preserving ones both engines miss (swapped lat/lng, miles under a
`km` name). Still refused: both decoy cases and `a-r16` (the 3 answers disagreed).

## Hybrid mode on the 178 cases (3 Dec 2026)
`python -m eval.corpus_eval --suite all --engine gemini --rules-first --tag final`
(`results_all_gemini_hybrid_final.json`): the rule engine answers first, Gemini only the fields it refuses.

| | Rule engine | Gemini only (after fixes) | **Hybrid: rules + Gemini** |
|---|---|---|---|
| As expected | 174 / 178 | 172 / 178 | **175 / 178** |
| Repairable changes fixed (of 84) | 83 | 81 | **84** |
| Wrong data served | 2 | 2 | 2 |
| Median first fix | 0.1 ms | 8.8 s | 0.2 ms |

- **All 84 repairable changes fixed.** The rules fixed 83 instantly; Gemini fixed the one they could not
  (`a-q26-deep_nesting`). Every must-refuse case the rules passed to Gemini was refused correctly, including
  Fahrenheit, miles to km, the look-alike name, the sign flip and the two-candidate cases.
- The 2 wrong cases are the shape-preserving ones no engine detects (swapped lat/lng, miles under a `km` name).
- `a-r18-single_letter_rename`: the rule engine maps `city` from `c` (right value; the case expects a refusal).

_Since 3 Dec 2026 the hybrid is the default. The Gemini-only runs above are reproduced by adding `--model-only`._
