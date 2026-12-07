# Hybrid mode and a second model family (real-world set)

> **Update, 5 Dec 2026:** two flaws in the rule engine's evidence were fixed after studying this set's misses ("last" as a synonym of "family"; booleans counted as matching values). Rules alone now fix 26 of 37 (was 22); the runs below predate the fix and are kept as recorded. The hybrid with Gemini, rerun after the fix, fixes **32 of 37** (`results_realworld_gemini_hybrid_dec5.json`; see `RESULTS_WITH_RANGES.md`).


On the 178 planned and adversarial cases the hybrid with Gemini fixed all 84 repairable changes (175 / 178 as
expected, 2 wrong); see `GEMINI_178_RESULTS.md`.

Hybrid (`--rules-first`): the rule engine answers every field it is confident about; the model is asked only
about the fields the rules refuse. Same 45 real-world cases (37 fixable, 8 must be refused), same prompt and
safety checks, 3 samples per fix; only the model changes.

| Setup | Fixed (of 37) | by rules | by the model | Wrong data | Median first fix | Results file |
|---|---|---|---|---|---|---|
| Rule engine only | 22 | 22 | - | 1 | 1.2 ms | `results_realworld_heuristic.json` |
| Gemini 3.5 Flash-Lite only (run C) | 23 | - | 23 | 1 | 8.9 s | `results_realworld_gemini_gemini-fixed.json` |
| **Hybrid: rules + gpt-oss-120b** (OpenAI, via Groq) | **26** | 22 | 4 | 2 | 1.6 ms | `results_realworld_openai_hybrid_gptoss.json` |
| **Hybrid: rules + Gemini 3.5 Flash-Lite** | **26** | 22 | 4 | 1 | 2.1 ms | `results_realworld_gemini_hybrid_final.json` |

Without the proxy the client survives 0 of 37.

## gpt-oss-120b in hybrid mode (3 Dec 2026)
- **26 of 37 fixed**, the best result on this set: the rules fixed 22 instantly and gpt-oss fixed 4 the rules
  could not. The estimate from earlier runs was also 26.
- **Wrong data, 2:** the encryption key vs certificate case, answered by the rule engine before the model is
  asked (every hybrid run shows it), and `maxTransactions` taken from
  `ruleRestrictions.matchingTransactions.value`, where gpt-oss said 0.60: exactly the acceptance threshold.
- **Refused fixes, 11:** the rule check saw two credible sources 7, gpt-oss itself said 0.40 on 2, the 3
  answers disagreed on 2.
- Most first fixes now take milliseconds because the rules answer them; only the hard cases wait for a model.

## Gemini 3.5 Flash-Lite in hybrid mode (3 Dec 2026)
- **26 of 37 fixed, 1 wrong** (the rule engine's encryption key vs certificate answer, which every hybrid run
  shows). Gemini correctly refused the `maxTransactions` case that gpt-oss got wrong.
- **Both models fixed exactly the same 4 cases** the rules could not (`rw-289a2736aa`, `rw-55c907a5f0`,
  `rw-921363595a`, `rw-c27a1cfcd1`), and both were refused on the same kind of case: in 7 of the remaining
  misses the rule check saw two credible sources. The gains come from the design, not from one model.

## What asking 3 times buys (`HEALER_SAMPLES=1`, Gemini only, `results_realworld_gemini_k1.json`)
| Gemini only | Fixed (of 37) | Wrong data | Median first fix | Model calls per fix |
|---|---|---|---|---|
| 3 samples, all must agree (run C) | 23 | 1 | 8.9 s | 3 |
| 1 sample | 26 | 0 | 6.4 s | 1 |

On real Gemini, one sample did better on this run: 2 fixes run C refused because the 3 answers disagreed now
went through (correctly), 1 run C case had hit the quota, and the encryption key vs certificate case was
refused this time. Unanimity did not catch that wrong answer in run C either: all 3 samples agreed on it.

Sampling earns its cost when a model is inconsistent. With the fake model whose answers disagree:

| Fake model (178 cases) | Wrong data, 1 sample | Wrong data, 3 samples |
|---|---|---|
| answers disagree, each claims 0.99 | 16 | 9 |
| consistently wrong, claims 0.99 | 10 | 10 |

So three samples catch a model that is unsure of itself, at three times the calls and some refused fixes; they
cannot catch a model that is consistently wrong. We keep 3 samples as the default because a wrong answer costs
more than a refusal, and report both.
