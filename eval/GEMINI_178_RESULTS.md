# Gemini on the 178 planned + adversarial cases (2 Dec 2026)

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
Pending.
