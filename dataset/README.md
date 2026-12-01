# Real-world dataset

Field changes between real, published versions of public APIs, mined from the APIs.guru directory and labelled by
hand. Used by `python -m eval.corpus_eval --suite realworld`.

## Pipeline
```bash
python -m dataset.build_candidates --out dataset/candidates.jsonl      # mine changes from APIs.guru (needs network)
python -m dataset.labels make-sheets dataset/candidates_supported.jsonl dataset/sheets_supported/
python -m dataset.make_label_tool                                      # builds the offline labelling page
python -m dataset.labels merge dataset/candidates_supported.jsonl dataset/sheets_supported dataset/labelled.jsonl --allow-single
python -m eval.realworld                                               # how many runnable cases
```

## Files
| File | Contents |
|---|---|
| `candidates.jsonl` | 134 candidate changes from 64 APIs (old path, new path, kind, endpoints, spec links) |
| `candidates_supported.jsonl` | the 52 candidates without list paths, which the proxy can run today |
| `label_tool_supported.html` | offline labelling page for those 52 (open in a browser; exports a CSV) |
| `sheets_supported/reviewer_A.csv` | the labels: same data / different data / unsure, with a reason on revised rows |
| `reviewer_A_original_answers.csv` | first-pass answers, before the documentation and consistency review |
| `labelled.jsonl` | merged cases used by the evaluation |

## Labelling rule
For each candidate: would a developer reading the provider's documentation say the new field carries the same
information as the old one? **yes** → the proxy should fix it; **no** → the proxy must refuse; **unsure** → left
out. Labels were checked against provider migration documentation (Azure Batch, Google Drive v2 to v3) and for
consistency (the same kind of change gets the same label). Labels come from a single reviewer and are recorded as
`single_reviewer`. Current set: **45 cases, 37 fix and 8 refuse.**

## How cases are built
`eval/realworld.py` turns each label into a runnable case that simulates fetching the same record before and after
the change: unchanged fields keep their values, the changed field gets a nearby but different value (so engines
cannot match old and new by value), and each case carries its own answer key. Field names are real; values are
placeholders.

## Optional, stricter checks (built, not used for the current results)
`labels.py` (two reviewers and agreement), `split.py` (locked test split), `perturb.py` (perturbed copies) and
`stats.py` (confidence intervals with `summarise()`).
