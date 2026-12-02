# Hybrid mode and a second model family (real-world set)

Hybrid (`--rules-first`): the rule engine answers every field it is confident about; the model is asked only
about the fields the rules refuse. Same 45 real-world cases (37 fixable, 8 must be refused), same prompt and
safety checks, 3 samples per fix; only the model changes.

| Setup | Fixed (of 37) | by rules | by the model | Wrong data | Median first fix | Results file |
|---|---|---|---|---|---|---|
| Rule engine only | 22 | 22 | - | 1 | 1.2 ms | `results_realworld_heuristic.json` |
| Gemini 3.5 Flash-Lite only (run C) | 23 | - | 23 | 1 | 8.9 s | `results_realworld_gemini_gemini-fixed.json` |
| **Hybrid: rules + gpt-oss-120b** (OpenAI, via Groq) | **26** | 22 | 4 | 2 | 1.6 ms | `results_realworld_openai_hybrid_gptoss.json` |
| Hybrid: rules + Gemini 3.5 Flash-Lite | pending | | | | | `results_realworld_gemini_hybrid_final.json` |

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

## Still to run
- Hybrid with Gemini on this set (`--engine gemini --rules-first --tag final`).
- Gemini with 1 sample instead of 3 (`HEALER_SAMPLES=1`, `--tag k1`): what sampling buys.
