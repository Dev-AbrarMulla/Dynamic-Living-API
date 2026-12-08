# Living API: self-healing adapters for API schema drift

**Dynamic "Living" API Schema & Adapter Generator.** A proxy that sits between an application and the third-party
APIs it depends on. When a provider silently changes the shape of its data, the proxy detects it, works out how
to translate the new shape back to the old one with a language model, **checks that translation with ordinary
code**, and keeps the application working. The same fix is then written up as a code patch and pull request, so
developers can make it permanent.

GenAI course project, BITS Pilani Dubai Campus.

**Live demo:** https://dynamic-living-api.onrender.com (admin token `dev`; the first visit can take about a minute
while the free server wakes up). Each browser tab gets its own private demo.

**Responsible AI report:** [`docs/RESPONSIBLE_AI_REPORT.pdf`](docs/RESPONSIBLE_AI_REPORT.pdf) (risks, controls, test evidence, open issues).

Team: Abrar Akbar Mulla, Divyansh Gupta, Sherwin Gummadi, Aditya Chandrajith.

---

## Contents
1. [The problem](#1-the-problem)
2. [What Living API does](#2-what-living-api-does)
3. [How a fix is made: the pipeline](#3-how-a-fix-is-made-the-pipeline)
4. [Safety design](#4-safety-design)
5. [Reasoning engines (GenAI)](#5-reasoning-engines-genai)
6. [Repository layout](#6-repository-layout)
7. [Getting started](#7-getting-started)
8. [Configuration](#8-configuration)
9. [Evaluation and results](#9-evaluation-and-results)
10. [Real-world dataset (APIs.guru)](#10-real-world-dataset-apisguru)
11. [Admin API and dashboard](#11-admin-api-and-dashboard)
12. [Security](#12-security)
13. [Tests](#13-tests)
14. [Limitations and next steps](#14-limitations-and-next-steps)

---

## 1. The problem
Applications hard-code the shape of the data they receive. A ride-hailing app asks a maps provider where a place
is and reads `data["city"]` and `data["distance_km"]` to compute a fee. One day the provider renames `city` to
`province`, or moves `lat` inside a `location` object, or starts sending metres instead of kilometres, often
without warning. The app reads a field that no longer exists and crashes, or worse, computes with the wrong unit
and carries on with wrong numbers. This is **schema drift**.

Today teams respond with emergency hotfixes, defensive code (`city or province or region`), or by pinning old API
versions until they are switched off.

## 2. What Living API does
```
 your app  ──►  Living API proxy  ──►  provider API
                     │
         response no longer fits the app's contract?
                     ▼
   Detect ─► Propose (LLM) ─► Score (code) ─► Validate (code) ─► Serve / Refuse ─► Patch
```
- **Phase 1: runtime healing.** The proxy checks every response against the app's *contract* (the fields and types
  it relies on). When a response breaks it, a fix is proposed, checked and applied in memory. The app keeps
  receiving data in the shape it expects. The app only changes its base URL.
- **Phase 2: permanent fix.** Every accepted fix is versioned and rendered as a reviewable code patch, optionally
  opened as a GitHub pull request, so the live fix is a bridge rather than a crutch.
- **Both directions.** The proxy also repairs what the app *sends* when a provider starts rejecting it
  (`customer_id` → `client_id`): one retry with the same idempotency key, then the created record is read back.
- **Fails closed.** When a change can't be fixed safely (a field was deleted, two fields are equally plausible),
  the app gets a clear `502 upstream_schema_drift` error instead of guessed data.

| Provider change | Example | Outcome |
|---|---|---|
| rename | `city` → `province` | healed (source remap) |
| nest | `lat` → `location.lat` | healed (path remap) |
| type | `12.4` → `"12.40"` | healed (`to_float`) |
| unit | `distance_km` → `distance_m` | healed (`scale 0.001`) |
| combo | all of the above at once | healed |
| decoy | `city` → `town`, plus a misleading `city_code` | healed (picks `town`) |
| silent unit | `distance_km` now holds metres, shape unchanged | healed (value-range check) |
| remove | `city` deleted | **refused** (502) |
| ambiguous | `city` → both `province` and `locality` | **refused** (502) |
| auth / outage | 401 / 503 | **not drift**: passed through untouched |

## 3. How a fix is made: the pipeline
1. **Detect** (`healer/contract.py`). Every response is checked for missing fields and wrong types, and numeric
   values are compared with the ranges seen in known-good responses (catches silent unit changes). HTTP errors
   such as 401, 429 and 5xx are classified as *not drift* and never "repaired".
2. **Propose** (`healer/reasoner.py`, `healer/llm.py`). The reasoning engine receives the contract, the last
   known-good response, the new response and the list of violations (secrets and personal data masked). It
   answers with a small **declarative mapping**, never code:
   ```json
   {"target": "city", "source": "province", "transform": "identity", "factor": 1, "confidence": 0.93}
   ```
   Allowed transforms are a fixed list: `identity`, `to_float`, `to_int`, `to_str`, `to_bool`, `scale`.
3. **Score** (code, not the model). The model is asked `K` times (default 3). Confidence is
   `min(agreement, model's own confidence)`: the model can lower its score but never raise it. Votes are compared
   by what a mapping *does* to the actual value, so "copy" and "copy as int" on a value that already is an int
   count as the same answer.
4. **Check** (code). A rules answer that rests only on "same value as before" with an unrelated name (`city` →
   `state`, both "Dubai") is weak evidence: the value can agree by coincidence and a saved fix is reused on every
   later request. It scores 0.70, the hybrid asks the model for a second opinion, and review at 0.80 holds it.
   All samples must agree by default. An independent rule engine can veto a mapping it is
   confident is wrong. Hard rules: a source may feed only one field, sign flips and value-rule breaks go to a
   human, and "the data is gone" means stop.
5. **Validate** (`healer/adapter.py`). The mapping is applied and the result re-checked against the contract,
   the value ranges seen in recent good responses, and the endpoint's **value rules** (below). Anything that
   fails is discarded.
6. **Human review (optional).** With `HEALER_APPROVAL_BELOW=0.8`, a fix whose weakest field scores under 0.8 is
   **held**: nothing is served for that change until an admin approves it (`POST /admin/proposals/{id}/approve`
   or the Approve button on the demo page). A rejected fix stays refused. Off by default.
7. **Serve, save or refuse.** Accepted fixes become adapter version *N* in SQLite and are reused instantly by later
   requests (no model call). A saved fix that later fails is rolled back to the previous version. Unfixable
   changes return 502, and the failed attempt is cached briefly so the model is not called again and again.
8. **Patch** (`healer/patcher.py`). The fix is written as code for developers and, if configured, opened as a pull
   request with the `gh` CLI. Each PR starts from the base branch and holds exactly one adapter. Model text can
   only ever appear as a one-line comment, and the generated file is parsed and refused if it contains anything
   but field assignments and the allowed conversions, so nothing the model writes can become code in a PR.
   To try it: create a repo with a README (`gh repo create careem-backend-demo --private --add-readme`), then
   `.\scripts\start_demo.ps1 -Fresh -PrRepo <you>/careem-backend-demo`; the event log links each PR.

**Shadow mode** (`HEALER_MODE=shadow`) runs detection and proposals without ever serving a fix, for trying the
system safely in front of a real API.

**Value rules.** Some changes keep the field name, the type and a believable magnitude, so the shape check and
the range check both pass: latitude and longitude swapped (55.27 is a legal latitude), or kilometres silently
replaced by miles (12.4 becomes 7.7). Each endpoint can carry `value_rules` per numeric field:

```json
{"lat": {"min": -90, "max": 90, "stable": 0.02}, "distance_km": {"min": 0, "max": 20100, "stable": 0.25}}
```

`min`/`max` are hard limits. `stable` says that **the same request** (same query) may not return a value that
moved by more than that fraction since its last good answer. A break of either rule is never fixed by any
engine: the proxy refuses and a human decides. The demo endpoint `GET /geocode` ships with rules for `lat`,
`lng` and `distance_km`; other endpoints get them through `POST /admin/endpoints`.

## 4. Safety design
The language model proposes; plain code decides.
- **No generated code.** The model can only choose from the whitelisted transforms above, so a bad answer is at
  worst a wrong mapping, which the checks below are built to catch.
- **Confidence is computed, not trusted.** Agreement across samples, capped by the model's own doubt.
- **Independent cross-check.** A rule engine (names, synonyms, units, value evidence) can send any mapping to a
  human; it can never approve one on its own.
- **Refusing is a valid answer.** The prompt allows "the data is gone", and the evaluation rewards refusals on
  cases that must not be healed.
- **No silent fallback.** If the model call fails, the proxy refuses (502) rather than quietly switching engines,
  unless `HEALER_FALLBACK=heuristic` is set. Every heal records which engine produced it.
- **Rate limits are waited out, not counted as refusals.** HTTP 429/5xx from the model are retried with backoff.
- **Reversible.** Every fix is versioned; rollback is one API call and steps back one version per call. A fix a
  person rolled back is never re-created automatically: if the same change returns, the fix waits for approval.
- **Human in the loop where it matters.** Value-rule breaks always go to a human; with `HEALER_APPROVAL_BELOW`
  set, any fix below that confidence waits for an admin's approval before a single response is served.

## 5. Reasoning engines (GenAI)
`healer/llm.py` provides one call, `complete_json(prompt, schema)`, over several providers, and validates every
answer against the JSON schema in code (one retry with the error, then refuse).

| `HEALER_ENGINE` | What it uses | Key |
|---|---|---|
| `gemini` | Google AI Studio REST API (free tier available) | `GEMINI_API_KEY` |
| `openai` | any OpenAI-compatible server: Ollama, LM Studio, Groq, OpenRouter, OpenAI | `HEALER_OPENAI_BASE`, `HEALER_OPENAI_KEY`, `HEALER_MODEL` |
| `anthropic` | Claude API (optional, paid; `pip install anthropic`) | `ANTHROPIC_API_KEY` |
| `heuristic` | no model: the rule engine (baseline) | none |

**Hybrid mode (the default with a model)**: the rule engine answers every field it is confident about, instantly
and without a model call; only the fields it refuses go to the model, which then passes all the usual checks.
A source the rules already used cannot be reused by the model. The engine label shows `rules`, `rules+gemini` or
`gemini`, so every fix records who made it.

Unset (or `llm`) picks the first provider with a key; with no key the rule engine runs. List the models your key
can use with `python -m healer.llm --list`. Example with a local model through Ollama:
```bash
HEALER_ENGINE=openai HEALER_OPENAI_BASE=http://localhost:11434/v1 HEALER_MODEL=llama3.1 ...
```

## 6. Repository layout
| Path | Purpose |
|---|---|
| `healer/proxy.py` | FastAPI interceptor proxy, admin API, dashboard |
| `healer/contract.py` | contract checks, value-range (semantic) checks, error classification |
| `healer/reasoner.py` | prompt, sampling, code-computed confidence, cross-check, rule engine |
| `healer/llm.py` | provider layer: Gemini, OpenAI-compatible, Anthropic; schema validation; retries |
| `healer/adapter.py` | apply mappings, versioned adapter registry (SQLite), rollback, event log |
| `healer/request_repair.py` | repair of requests the provider started rejecting |
| `healer/patcher.py` | code patch and pull request generation |
| `healer/security.py`, `healer/names.py` | upstream allow-list, path guard, credential vault, redaction; name matching |
| `upstream/mock_maps.py` | demo provider: switchable changes, custom renames, the editable live response, real-API replays |
| `upstream/scenario_api.py` | scenario provider used by the evaluation |
| `client/careem.py` | demo client: reads `city`, `lat`, `lng`, `distance_km`, computes a delivery fee |
| `eval/` | evaluation runners, real-world loader, fake model server, result files and write-ups |
| `fixtures/adversarial.json` | 30 adversarial cases |
| `dataset/` | real-world change mining from APIs.guru, labelling tool and labels |
| `docs/RESPONSIBLE_AI_REPORT.pdf` | Responsible AI report |
| `scripts/start_demo.ps1` | Windows one-command start of the demo provider, proxy and demo page |
| `deploy/app.py`, `render.yaml` | hosted demo: page, provider and proxy as one web service (Render) |
| `tests/` | 163 tests (see [Tests](#13-tests)) |

## 7. Getting started
Requires Python 3.10+ and Git. No API key is needed to run the tests or the demo.

**Windows (PowerShell)**
```powershell
git clone https://github.com/Dev-AbrarMulla/Dynamic-Living-API.git
cd Dynamic-Living-API
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install -r requirements.txt
python -m pytest -q                   # 153 passed
.\scripts\start_demo.ps1 -Fresh       # starts provider (:9000), proxy (:8000), demo page (:5500), opens the browser
```
VS Code activates `.venv` by itself in new terminals once it exists. The demo admin token is `dev`.

**Launcher options** (close any old demo windows first; the launcher refuses to start while they run):

| Command | What you get |
|---|---|
| `.\scripts\start_demo.ps1 -Fresh` | rules only: no key, no internet, instant |
| `.\scripts\start_demo.ps1 -Fresh -Engine gemini` | the hybrid: rules first, Gemini for the rest (`GEMINI_API_KEY` in `.env`) |
| add `-ReviewBelow 0.8` | fixes below 0.80 confidence wait for a person (Approve / Reject). 0.80 serves every fix Gemini made in the real-world run (lowest 0.80) and still holds the silent unit change (0.75) and the rules' one wrong answer (0.71) |
| add `-ModelOnly` | Gemini for every change, for comparison |
| add `-PrRepo owner/name` | a GitHub pull request for every fix (needs the `gh` CLI, logged in) |
| add `-NoPage` | servers only, without the demo page |

`-Fresh` forgets saved fixes and patches and resets the edited JSON. The proxy learns "normal" from the first
responses it sees, so start it while the provider is healthy. Without the launcher:
`cd frontend; python -m http.server 5500` serves the page.

**The demo page** (`http://localhost:5500`, opened by the launcher):

- **Panel 1, the provider.** Three tabs:
  - **Changes**: ready-made changes (rename, combo, silent unit change, `relabel` that needs the model, removal,
    expired key; more behind "More changes"). Keys 1–7 pick them; press `?` for all presenter keys.
  - **Edit JSON**: "try to fool it". A realistic provider response (address, country, ETA, rating: fields the
    app ignores, which also act as distractors) and one-click tricks, each starting from the original response:
    city renamed to state (same value), distance 50, miles under the km name, swapped lat/lng, latitude 95, a
    look-alike (Cyrillic) name, two candidates for city, city as a number, and one legitimate rename
    (latitude/longitude) that should be fixed. Or change anything and Send (Ctrl+Enter), or edit
    `upstream/live_response.json` in VS Code and save. The edited response is Dubai Mall's (DXB-01). Broken JSON keeps the last valid version and reports the line; Reset restores the original.
  - **Real APIs**: 8 real version changes from the real-world set (Google Drive v2→v3 `fileSize → size`, NetBox
    `instance_count → device_count`, two that must be refused, and the one our rules get wrong). The proxy learns
    the old version, the API switches to the new one, and the page judges the result against the known answer.
    The list only names the field the app reads, so the change is revealed live; real field names, placeholder
    values; every run is a fresh decision.
- **Panel 2, the app with and without the proxy** (each card shows the fare sum, e.g. `5 + 1.75 × 12.93 km`; a card turns "Silently wrong" when the app got data that breaks the value rules' limits against the place's real values, such as swapped coordinates or metres under the km name, even though nothing crashed), and under it **how the proxy decided** in five steps: what was
  detected, what the rules concluded, what the model answered (its votes, or "not needed"), which code checks
  passed, and the result, with how long the fix took.
- **Panel 3, what the healer did**: one line per change, the fixes waiting for review (Approve / Reject), the
  saved fixes for the API on screen, Roll back, and a link to each pull request when `-PrRepo` is on.
- **Presenter keys:** 1–7 pick the changes, A approves, X rejects, B rolls back.

**macOS / Linux**
```bash
git clone https://github.com/Dev-AbrarMulla/Dynamic-Living-API.git && cd Dynamic-Living-API
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m pytest -q
uvicorn upstream.mock_maps:app --port 9000 &
HEALER_ADMIN_TOKEN=dev HEALER_ALLOW_HTTP=1 HEALER_ALLOW_PRIVATE=1 uvicorn healer.proxy:app --port 8000 &   # local only
```

**Try it** (Windows, in a second terminal with the venv active)
```powershell
python client\careem.py                                    # works
Invoke-RestMethod -Method Post http://localhost:9000/admin/drift -ContentType application/json -Body '{"mode":"rename"}'
python client\careem.py                                    # still works: healed through the proxy
Invoke-RestMethod http://localhost:8000/admin/events -Headers @{Authorization = "Bearer dev"}
```
macOS / Linux:
```bash
python client/careem.py
curl -X POST localhost:9000/admin/drift -H "content-type: application/json" -d '{"mode":"rename"}'
python client/careem.py
curl -H "Authorization: Bearer dev" localhost:8000/admin/events
```
Drift modes: `none rename nest type unit combo remove ambiguous decoy silent_unit relabel auth outage`
(`GET localhost:9000/admin/drift` lists them). `relabel` (`distance_km` renamed `route_length_km` and sent as
text) is the one the rule engine cannot link, so with `-Engine gemini` it is the change the model has to work
out; with the rule engine alone it is refused.

### Hosted demo (Render)
The same demo also runs as one web service, so it can be used from a browser with nothing installed.
[`deploy/app.py`](deploy/app.py) puts the three parts on one port: the demo page at `/`, the demo provider at
`/provider` and the proxy at `/healer`. The proxy still calls the provider over HTTP, exactly as it would call a
real API. The page notices it is not on `localhost` and talks to `/provider` and `/healer` on the same address.

Deploy your own copy: sign in to [Render](https://render.com) with GitHub, choose **New > Blueprint**, pick this
repository ([`render.yaml`](render.yaml) describes the service) and press **Apply**. Optionally paste a
`GEMINI_API_KEY` when asked: with it the service runs the hybrid (rules first, Gemini for the rest); without it,
the rule engine alone. The admin token is `dev`.

Run the hosted version locally:
```bash
uvicorn deploy.app:app --port 10000        # then open http://localhost:10000/?hosted
```
Notes: on Render's free plan the service sleeps after 15 minutes without visitors, so the first visit takes about
a minute. Each browser tab gets its own private demo (its own provider, fixes, reviews and history), so visitors
never affect each other: refreshing keeps your progress and a new tab starts fresh. A demo is removed about 30
minutes after its tab is closed, and at most 25 run at once (the least recently used goes first).

## 8. Configuration
All settings are environment variables; `.env.example` lists them with comments. Copy it to `.env` and fill
in your key once: the proxy and the evaluation read `.env` from the project folder (a value typed in the
terminal still wins). `.env` is git-ignored, so the key never gets committed. The most important:

| Variable | Default | Meaning |
|---|---|---|
| `HEALER_ADMIN_TOKEN` | generated per process | bearer token for `/admin/*` and the dashboard |
| `HEALER_UPSTREAMS`, `HEALER_ALLOWED_HOSTS` | | providers the proxy may call (https, public addresses, allow-list) |
| `HEALER_CREDENTIALS` | | provider keys, held by the proxy and injected per request |
| `HEALER_ENGINE`, `HEALER_MODEL` | auto | reasoning engine and model (see section 5) |
| `HEALER_SAMPLES` | 3 | model answers per fix |
| `HEALER_MIN_AGREEMENT` | 1.0 | share of samples that must agree |
| `HEALER_CROSSCHECK` | `rules` | `rules` lets the rule engine veto; `off` disables it |
| `HEALER_RULES_FIRST` | on | hybrid: the rule engine answers the fields it is confident about, the model only the rest; `0` = model only |
| `HEALER_MIN_CONFIDENCE` | 0.6 | gate for accepting a fix |
| `HEALER_FALLBACK` | `none` | behaviour when the model call fails (`none` = refuse) |
| `HEALER_LLM_MIN_INTERVAL` | 0 | seconds between model calls (e.g. 4 for a 15-per-minute free tier) |
| `HEALER_MODE` | `active` | `shadow` = detect and propose only |
| `HEALER_APPROVAL_BELOW` | 0 (off) | hold fixes below this confidence until an admin approves them (e.g. 0.8) |
| `HEALER_REJECT_TTL` | 60 | seconds an unfixable change is remembered |
| `HEALER_PR_REPO`, `HEALER_PR_WORKDIR` | | enable pull requests via `gh` (`owner/name`, and a local clone of it) |
| `HEALER_PR_BASE` | `main` | branch every PR starts from |
| `HEALER_PATCH_DIR` | `patches` | where patch files are written |
| `HEALER_CORS_ORIGINS` | off | browser origins allowed to call the proxy (for a demo UI) |
| `HEALER_ALLOW_HTTP`, `HEALER_ALLOW_PRIVATE` | off | local development only |

## 9. Evaluation and results
**With confidence ranges:** [`eval/RESULTS_WITH_RANGES.md`](eval/RESULTS_WITH_RANGES.md) (`python -m eval.summarize`)
gives every headline number with a 95% range and a breakdown by kind of change.

**Current results (Dec 5, hybrid = rules first, Gemini for the rest):**

| Set | Fixed | Correctly refused | Wrong data served |
|---|---|---|---|
| 178 planned and adversarial cases | 83 of 84 | 52 of 53 | **0** |
| 45 real API changes (APIs.guru) | **32 of 37** (86%, range 72–94%) | 7 of 8 | 1 |

Without the proxy the client survives 1 of 84 and 0 of 37. On the real changes the rules alone fix 26 (70%, range
54–83%): Gemini adds 6 that need meaning (`instance_count → device_count`, `refusalReason → reason`, `fileSize →
size`, `contentFormat → format`, and two `isAuthenticatedUser → me`). The ranges still overlap slightly, so 37
cases do not prove the gain in general. The one wrong answer is a rules answer (an encryption key read as a
certificate); with review at 0.80 it is held for a person. The real-world set was used during development, so it
is a development set.

**After two evidence fixes (Dec 5).** Studying the 11 real-world misses showed that 7 were blocked by our own
"two similar fields" cap because the rule engine was fooled into seeing a second candidate: "last" was a synonym
of "family" (so `osFamily` looked like `lastUpdateTime`), and true/false fields counted as "same value" although
they match by chance. Ambiguous words now count as synonyms only when every word matches, and booleans, empty
values and 0/1 no longer count as value evidence. The safety cap itself is unchanged. Rules alone now fix
**26 of 37** real-world changes (was 22), still 1 wrong; the 178 cases are unchanged. These flaws were found on
this set, so it is a development-set result. A new Gemini run with the fixes (`results_*_gemini_hybrid_dec5.json`)
took the hybrid from 26 to **32 of 37** real changes and to **0 wrong data** on the 178 cases. The tables below are
the earlier runs, kept as recorded.

```bash
python -m eval.corpus_eval --suite all                      # 178 cases over real HTTP, rule engine
python -m eval.corpus_eval --suite realworld                # labelled real-world API changes
python -m eval.corpus_eval --suite all --engine gemini --tag my-run   # hybrid; add --model-only for Gemini alone
```
For a Gemini run, set the key and pace the calls for the free tier first (PowerShell):
```powershell
$env:GEMINI_API_KEY = "<your key>"      # never commit it; .env is git-ignored
$env:HEALER_LLM_MIN_INTERVAL = "4"      # about 15 calls per minute
```
A full 178-case run makes roughly 300 model calls, so it can use up a free daily quota; rate limits are waited
out, not counted as refusals.

The runner starts a scenario provider and the proxy as separate processes, runs every case through the proxy and
without it, prints one line per case, and writes `eval/results_<suite>_<engine>[_<tag>].json`. Each row records
the outcome, the engine used and *why* a fix was accepted or refused (sample votes, agreement, confidences).

**Suites**
- **Planned (148 cases)**: 5 response domains and 4 request domains, each through a set of change types.
- **Adversarial (30 cases)**: written to break the system (prompt text inside values, 300 noise fields,
  look-alike names, ...).
- **Real-world (45 cases)**: changes between real versions of public APIs, labelled by hand (section 10).

**Results so far**

Rule engine on the 178 planned and adversarial cases: **176 / 178 as expected, 0 wrong data served**; it
recovered 83 of 84 fixable changes, while without the proxy the client survived 1 of 84. The two shape-preserving
cases that used to serve wrong data (swapped lat/lng, miles under a `km` name) are now refused by the value
rules (before value rules: 174 / 178, 2 wrong). These cases were written by the team alongside the rules, so they
favour the rule engine.

LLM code path under fault injection (`eval/fake_llm.py`, a fake model that misbehaves on purpose; details in
`eval/FAKE_LLM_RESULTS.md`):

| Fake model behaviour | Wrong data, trusting the model's confidence | With computed confidence and checks |
|---|---|---|
| behaves like the rules | 2 | 2 |
| returns invalid output | 2 | 2 (refuses) |
| answers disagree, each claims 0.99 | 21 | 9 |
| consistently wrong, claims 0.99 | 18 | 10 |

Real-world set (Gemini free tier, 3 samples per fix; details in `eval/REALWORLD_GEMINI_RESULTS.md`):

| Engine | Changes fixed (of 37) | Wrong data served |
|---|---|---|
| rule engine | 22 | 1 |
| Gemini, run A (cross-check on) | 21 | 0 |
| Gemini, run B (cross-check off) | 22 | 0 |
| Gemini, latest code (cross-check on) | 23 | 1 |

Without the proxy the client survives 0 of 37. Gemini fixes renames that need meaning rather than spelling
(`refusalReason` → `reason`, `instance_count` → `device_count`). On an encryption key vs certificate trap it
refused in runs A and B but served the wrong field in the latest run (3/3 samples at 0.8): the same model can
answer the same question differently on different days, so one clean run is not proof. Most misses come from
the safety checks, not from wrong mappings. This set was used during development, so it is reported as a
development set.

**Hybrid mode and a second model family** (details in `eval/MODEL_COMPARISON.md`):

| Setup (real-world set) | Fixed (of 37) | Wrong data | Median first fix |
|---|---|---|---|
| rule engine only (before the evidence fixes) | 22 | 1 | 1.2 ms |
| rule engine only (current) | 26 | 1 | |
| **rules + Gemini (current, Dec 5)** | **32** | 1 | 13 s (paced eval run) |
| Gemini only | 23 | 1 | 8.9 s |
| rules + Gemini 3.5 Flash-Lite | **26** | 1 | 2.1 ms |
| rules + gpt-oss-120b (OpenAI, via Groq) | **26** | 2 | 1.6 ms |

The rules fix the easy cases instantly; both models then fixed the same 4 cases the rules could not. Asking the
model 3 times instead of once cut wrong data from an inconsistent fake model from 16 to 9 cases, but cannot
catch a model that is consistently wrong.

Gemini on the 178 planned and adversarial cases (details in `eval/GEMINI_178_RESULTS.md`):

| Engine | As expected | Fixed (of 84) | Wrong data served |
|---|---|---|---|
| rule engine, before value rules | 174 / 178 | 83 | 2 |
| **rule engine, with value rules** | **176 / 178** | **83** | **0** |
| Gemini, first run | 167 / 178 | 79 | 4 |
| Gemini, after two code rules (affected cases re-run) | 172 / 178 | 81 | 2 |
| **Hybrid: rules + Gemini** (default) | **175 / 178** | **84** | 2 |

In the first run Gemini converted Fahrenheit to Celsius with a single factor (it needs an offset), converted
miles to km (not in the known table), and trusted a look-alike field name. Two code rules added after that run
now refuse all three; the re-run also cleared three timeouts. The 2 remaining wrong cases were the
shape-preserving limits shared with the rule engine; value rules (added after these runs) now refuse both before
any engine is asked, so they no longer depend on which engine runs. The Gemini rows were not re-run. The median
first fix took 8.8 s with Gemini.

## 10. Real-world dataset (APIs.guru)
`dataset/build_candidates.py` scans the APIs.guru directory for APIs with several published versions, compares
consecutive OpenAPI specifications and proposes field changes (renames, moves, type changes). 134 candidates
from 64 APIs were found; 52 involve no lists and can run through the proxy today. Each was labelled
"same data / different data / unsure" with `dataset/label_tool_supported.html` (a single offline page that exports
a CSV), then reviewed against provider migration documentation and for consistency. Result: 45 usable cases
(37 the proxy should fix, 8 it must refuse). Field names are real; values are placeholders, so this tier tests
reasoning about names and structure. See `dataset/README.md`.

## 11. Admin API and dashboard
All admin endpoints need `Authorization: Bearer <HEALER_ADMIN_TOKEN>`.

| Endpoint | Purpose |
|---|---|
| `GET /` | dashboard |
| `GET /health/live` | liveness |
| `GET /admin/stats` | counters: requests, passed, healed, refused, not drift |
| `GET /admin/events?limit=N` | event log, newest first (`drift`, `healed`, `heal_rejected`, `not_drift`, `rollback`, `patch`, ...) |
| `GET /admin/adapters` | saved fixes per endpoint, with the active version |
| `POST /admin/rollback?endpoint=GET%20/geocode` | step back one version; the rolled-back fix is not re-created automatically (the same fix needs approval again) |
| `GET /admin/proposals?status=pending` | fixes held for human review (`HEALER_APPROVAL_BELOW`) |
| `POST /admin/proposals/{id}/approve`, `.../reject` | approve (activate) or reject a held fix; each can be decided once |
| `GET/POST /admin/endpoints` | contracts and value rules per endpoint |
| `GET /admin/credentials` | configured provider credentials (aliases only, never values) |
| `ANY /proxy/{path}`, `ANY /u/{upstream}/{path}` | the proxied API |

Healed responses carry `X-Living-API-Healed: <adapter id>`; passed-through provider errors carry
`X-Living-API-Category` (e.g. `auth`, `server_error`).

## 12. Security
| Control | Where |
|---|---|
| Upstream allow-list, https only, public IPs only (metadata/loopback/private refused), DNS re-checked every 60 s, no redirects | `security.check_upstream_base`, proxy `_upstream_base` |
| Path guard: a client path can never change host (`..`, `//`, `@`, encoded variants, control chars) | `security.safe_path` |
| Admin API and dashboard need a bearer token (constant-time compare) | `security.require_admin` |
| Provider keys held by the proxy and injected per request; client `Authorization`/`Cookie` never forwarded | `CredentialVault`, `STRIP_HEADERS` |
| Credential failover only to another configured key, only for expired or rate-limited keys | `CredentialVault.report` |
| Secrets redacted from the event log, patches and PR bodies; the model sees redacted, PII-masked, truncated data marked untrusted; request repair sends field names and types only | `security.redact`, `for_llm`, `build_prompt` |
| Look-alike (non-ASCII) field names never matched | `names.suspicious` |
| Model text never becomes code in a patch or PR: one-line comments only, and the generated file is parsed and refused unless it only assigns fields | `patcher._comment`, `patcher.check_generated` |
| Body size limit (413), upstream timeout, heal rate limit, negative cache for unfixable changes | proxy |
| CORS off unless `HEALER_CORS_ORIGINS` lists exact origins | proxy |

## 13. Tests
`python -m pytest -q` runs 163 tests:

| File | Covers |
|---|---|
| `test_healer.py` | detection, mapping, rollback, refusing unsafe fixes, the registry under concurrent threads |
| `test_http_end_to_end.py` | the full proxy over real HTTP |
| `test_request_repair.py` | request-side repair, single retry, read-back |
| `test_security.py` | allow-list, path guard, tokens, redaction |
| `test_llm.py` | provider layer, schema checks, rate limits, computed confidence, cross-check, no silent fallback |
| `test_dataset.py`, `test_realworld.py` | dataset pipeline, labelling tool, real-world case loading |
| `test_value_rules.py` | bounds, same-request stability, swapped lat/lng and miles refused over HTTP |
| `test_patcher.py` | the generated patch really fixes the payload, model text cannot become code, one adapter per PR (against a local git "GitHub" and a fake `gh`) |
| `test_approval.py` | held fixes, approve, reject, decided only once, roll back steps back and is not undone automatically |
| `test_demo_support.py` | CORS opt-in, demo drift modes, custom changes, the Edit JSON mode and real-API replays, the `relabel` change going to the model, the recorded decision trace |
| `test_encoding.py` | every text file read and written as UTF-8 (Windows) |
| `test_hosted_sessions.py` | the hosted demo: each browser tab has its own provider and proxy, the oldest demo goes when full |
| `test_demo_regressions.py` | two bugs found in the demo: a decision is keyed on the change, not just the response's shape (so a value-only change never replays another's decision), and a number never stands in for text such as a city |

A `StarletteDeprecationWarning` about `httpx` may appear in the summary. It comes from the FastAPI/Starlette test
client, not from this project, and does not affect the results.

CI (`.github/workflows/tests.yml`) runs the tests and the 178-case evaluation on every push.

## 14. Limitations and next steps
- **Meaning-preserving shape, wrong meaning.** Value rules catch these only for fields that have rules, and the
  same-request check needs one earlier good answer to the same query; a first-ever request is checked against
  the hard limits only. The proxy also trusts the responses it sees first, so it should start while the
  provider is healthy.
- **JSON only**, single objects: no list paths yet (82 of the 134 real-world candidates need them), no
  authentication-scheme or pagination changes.
- **First-fix latency** of several seconds while the model is consulted; later requests reuse the saved fix.
- **Single instance**: SQLite storage means one proxy process.
- **Evaluation scope**: the planned and adversarial cases were written by the team; real-world values are
  placeholders; the real-world labels come from one reviewer, checked against documentation.
- Next: list-path support, and a comparison with a local open model.
