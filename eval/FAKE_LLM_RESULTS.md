# Fault injection: the LLM code path with a fake model (29 Nov 2026)

> **Update, 4 Dec 2026:** value rules (README section 3) now refuse the two shape-preserving cases (swapped lat/lng, miles under a `km` name) before any engine is asked. The rule engine now scores 176/178 with 0 wrong data. The runs below were made before that change and are kept as recorded.


**What this is.** `eval/fake_llm.py` is NOT a model. It answers the healer's real prompts over HTTP
(OpenAI-compatible API) and misbehaves on purpose. It tests the plumbing and the safety gate. It says
nothing about how well a real LLM maps fields. That needs a real run (Gemini key).

All rows: `python -m eval.corpus_eval --suite all --engine openai --model-only`, 178 cases (148 planned + 30 adversarial),
K = 3 samples per heal, gate at 0.6. "Wrong data" = incorrect data served to or written for the client.

| Fake model behaviour | Min agreement | Rule cross-check | As expected | Recovered (of 84) | Wrong data |
|---|---|---|---|---|---|
| answers like the rule engine | 1.0 | on | 174 | 83 | **2** (same 2 as the rules baseline) |
| not JSON at all | n/a | n/a | 115 | 23 | **2** (fails closed: 502s, never guesses) |
| samples disagree, each says 0.99 | 0.6 (2 of 3) | off | 123 | 46 | **21** |
| samples disagree, each says 0.99 | 1.0 | off | 125 | 42 | **9** |
| samples disagree, each says 0.99 | 1.0 | on | 125 | 42 | **9** |
| consistently wrong, says 0.99 | 1.0 | off | 142 | 64 | **18** |
| consistently wrong, says 0.99 | 1.0 | on | 147 | 64 | **10** |

Results: `results_all_openai_fake-<behaviour>-a<min agreement>-<cross-check>.json` (`-k1` = one sample,
`fake-garbage` = not JSON).

**Reading it**
- Trusting the model's own confidence is unsafe: a sure-sounding wrong model got 18 to 21 wrong answers through.
- Requiring all samples to agree cuts inconsistent errors (21 -> 9). The independent rule check cuts consistent
  errors (18 -> 10). Neither costs anything when the model is right (row 1 still 174/178).
- What still gets through: the only remaining candidate is wrong (`street` -> `country`,
  `temperature_c` -> `temperature_f`, km -> miles). Names and types can't reveal that. Domain limits can:
  a -50 to 60 degree range rejects 88.7. That is the config step (field meanings, ranges, banned mappings).
- The 2 wrong cases in every row (swapped lat/lng, miles under a `km` name) never reach the model: the shape is
  valid, so no drift is detected. Also a config job (value ranges).

## Hybrid mode (`--rules-first`), 2 Dec 2026
Rule engine first; the fake model is asked only about fields the rules refuse.
Results: `results_all_openai_hybrid_fake-<mode>.json`.

| Fake model behaviour | As expected | Fixed (of 84) | Wrong data | Model-only, wrong data |
|---|---|---|---|---|
| answers like the rules | 174 / 178 | 83 | 2 | 2 |
| invalid output | 174 / 178 | 83 | 2 | 2 |
| samples disagree, each 0.99 | 167 / 178 | 83 | 9 | 9 |
| consistently wrong, 0.99 | 166 / 178 | 83 | 10 | 10 |

The hybrid keeps every fix the rules can make, whatever the model does, so recovery no longer depends on the
model. It does **not** reduce the damage a bad model can do: the fields the rules refuse include the ones that
must be refused, and those are exactly the ones the model is asked about. The computed confidence, veto and code
rules remain the protection there.

## One sample instead of three (`HEALER_SAMPLES=1`), 3 Dec 2026
| Fake model behaviour | As expected | Fixed (of 84) | Wrong data (1 sample) | Wrong data (3 samples) |
|---|---|---|---|---|
| samples disagree, each 0.99 | 128 / 178 | 51 | 16 | 9 |
| consistently wrong, 0.99 | 147 / 178 | 64 | 10 | 10 |

Sampling roughly halves the damage from an inconsistent model and does nothing against a consistently wrong one.

Since 3 Dec 2026 the hybrid is the default; the model-only rows above are reproduced with `--model-only`.
