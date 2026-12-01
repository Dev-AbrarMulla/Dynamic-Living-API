# First real-model results on real-world API changes (1 Dec 2026)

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

## Caveat for the report
The safety layer was adjusted after looking at these 47 cases, so they are no longer an untouched test set.
Report them as a development set; the final numbers should also come from the 178 planned + adversarial cases.
