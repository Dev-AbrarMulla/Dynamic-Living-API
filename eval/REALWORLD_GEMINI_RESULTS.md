# First real-model results on real-world API changes (1 Dec 2026)

> **Update, 5 Dec 2026:** two flaws in the rule engine's evidence were fixed after studying this set's misses ("last" as a synonym of "family"; booleans counted as matching values). Rules alone now fix 26 of 37 (was 22); the runs below predate the fix and are kept as recorded.


Suite: `python -m eval.corpus_eval --suite realworld` (labelled APIs.guru changes; first-pass labels: 47 cases,
36 should be fixed and 11 refused; after label review: 45 cases, 37 and 8). Gemini via the free tier, 3 samples per fix, 4 s between calls. Run on Abrar's laptop.

| Run | Engine | Rule cross-check | As expected | Renames fixed (of 36) | Wrong data served |
|---|---|---|---|---|---|
| baseline | rule engine | n/a | 28/47 | 20 | 3 |
| A (`gemini-why`) | Gemini | on | 28/47 | 19 | 2 |
| B (`gemini-nocross`) | Gemini | off | 27/47 | 19 | 4 (1 call hit the free-tier quota) |

Without the proxy the app survives **0 of 36** changes in every run.

## What Gemini does that the rules can't
- Fixes renames that need meaning, not spelling: `refusalReason` → `reason`, `instance_count` → `device_count`,
  `fileSize` → `size` (run A).
- Refuses the encryption **key** vs **certificate** trap on its own (it said 0.30), where the rule engine served
  wrong data.

## Why Gemini's answers were refused (run A, 17 missed renames)
| Cause | Cases | Comment |
|---|---|---|
| not all 3 samples agreed | 8 | the winning answer was usually right (model 0.9 to 1.0) |
| rule check saw two credible sources (cap 0.4) | 6 | the price of that check; see run B |
| rule check vetoed | 2 | **a bug**, fixed below |
| Gemini said the data is gone | 1 | `coreQuota` was split into two fields: refusing is defensible |

So 16 of 17 misses came from our safety layers, not from Gemini mapping wrongly.

## Run B: what the rule cross-check costs and saves
Switching it off fixed 5 renames it had blocked (`taxIdAbsenceReason`, `Enabled`, `overProvision`,
`isAuthenticatedUser`, `ImageCount`). It also served wrong data on 2 more cases, so the cross-check does earn
its keep. Both of those 2 cases were later revised in the label review (below). Sampling randomness also moved
some cases between runs (e.g. `fileSize` fixed in A, refused in B), so single runs of 47 cases are noisy.

## Fix made after these runs: votes compare what a mapping DOES
The 2 vetoes were the rules and Gemini choosing the **same field**, worded differently: "copy" vs "copy and
convert to int" on a value that already was an int. `healer/reasoner.py::_effect_key` now compares effects, so
no-op conversions count as the same answer, both for agreement and for the cross-check. A conversion that
really changes the value still counts as a disagreement (tests in `tests/test_llm.py`). Fake-model fault
injection is unchanged after the fix (174/178 when right; 9 and 10 wrong-data cases when wrong).

A tempting second change (skip the 0.4 cap when the rules' best pick equals Gemini's) was **rejected**: an
existing test shows both methods can pick the same wrong field while the rules' doubt is about that very pick.

## Label review (single reviewer)
Labels were checked against provider documentation and for consistency (the same kind of change gets the same
label). 13 of the 52 answers were revised: 8 to match official migration docs (Azure Batch, Google Drive),
3 to match identical patterns labelled elsewhere in the set, and 2 set to "unsure" because the pairing could
not be verified. Each revised row states its reason in `dataset/sheets_supported/reviewer_A.csv`; the first-pass
answers are in `dataset/reviewer_A_original_answers.csv`. Result: **45 usable cases (37 fix, 8 refuse)**.

## Results on the reviewed labels (45 cases)
| Run | Renames fixed (of 37) | Wrong data served |
|---|---|---|
| rule engine | 22 | 1 (encryption key vs certificate) |
| Gemini, rule check on (A) | 21 | **0** |
| Gemini, rule check off (B) | 22 | **0** |

Gemini rows are rescored from the same model answers recorded in runs A and B (no new calls); the rule engine was
re-run. The tables above this section use the first-pass labels.

## Run C: latest code (2 Dec 2026)
`python -m eval.corpus_eval --suite realworld --engine gemini --tag gemini-fixed`, with the vote fix and the
two code rules from the 178-case run. Results: `results_realworld_gemini_gemini-fixed.json`.

| Run | Renames fixed (of 37) | Wrong data served |
|---|---|---|
| rule engine | 22 | 1 |
| Gemini A | 21 | 0 |
| Gemini B | 22 | 0 |
| **Gemini C** | **23** | **1** |

- 23 fixed is the best so far, and 2 of the 14 misses were free-tier quota errors (429): refused without an
  answer, not judged. Excluding them, 23 of 35.
- **The one wrong answer is the encryption key vs certificate trap** (`encryptionKeyBase64` from
  `encryptionCertBase64`). Gemini refused it in run A (it said 0.30); in run C all 3 samples agreed at 0.80, so
  it passed every check. The rule engine gets it wrong too. We did not add a rule for it: this is the
  development set, and a rule written for one case here would only fit the test.
- Why the other misses were refused: rule check saw two credible sources 6, samples disagreed 5, Gemini said
  the data is gone 1.
- Compared with run A: 4 more cases fixed, 1 fewer (samples disagreed on `targetOSVersion`), and the trap above.

**Finding for the Responsible-AI report:** the same model, prompt and data gave a safe refusal one day and a
confident wrong answer another. Sampling 3 times and requiring agreement catches inconsistency within a run,
not a model that is consistently wrong on a given day. That is why code checks and human review stay in the loop.

## Caveat for the report
The safety layer was adjusted after looking at these 47 cases, so they are no longer an untouched test set.
Report them as a development set; the final numbers should also come from the 178 planned + adversarial cases.

_Since 3 Dec 2026 the hybrid is the default. The Gemini-only runs above are reproduced by adding `--model-only`._
