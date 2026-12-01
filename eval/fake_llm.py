"""A FAKE model server (OpenAI-compatible /v1/chat/completions) for testing the LLM code path offline.

It is NOT an LLM. It reads the healer's own prompt, and answers according to FAKE_LLM_MODE:
  rules         answer with the rule engine's mapping (so results should match the heuristic run)
  garbage       return text that is not JSON (tests: retry, then refuse)
  disagree      each sample names a DIFFERENT source with confidence 0.99 (tests: agreement gate)
  overconfident every sample gives the same WRONG mapping (reversed sources) with confidence 0.99
                (tests: what independent validation still catches when the model is consistent and wrong)

  uvicorn eval.fake_llm:app --port 9100
  HEALER_ENGINE=openai HEALER_OPENAI_BASE=http://127.0.0.1:9100/v1 HEALER_MODEL=fake ...
"""
from __future__ import annotations

import itertools
import json
import os

from fastapi import FastAPI, Request

from healer import reasoner, request_repair
from healer.contract import flatten, set_path

app = FastAPI(title="fake LLM (not a model)")
_calls = itertools.count()
STATS = {"calls": 0}


def _between(text: str, start: str, end: str) -> str:
    i = text.index(start) + len(start)
    return text[i:text.index(end, i)]


def _response_answer(prompt: str, mode: str, n: int) -> dict:
    contract = json.loads(_between(prompt, "(dotted path -> type):\n", "\n\nLast known-good"))
    last_good = json.loads(_between(prompt, "Last known-good upstream response:\n<data>", "</data>"))
    payload = json.loads(_between(prompt, "(violates the contract):\n<data>", "</data>"))
    broken = json.loads(_between(prompt, "Violations: ", "\n\nFor EACH"))
    rules = reasoner.heuristic_mapping(contract, broken, payload, last_good)
    rules = [{k: m[k] for k in ("target", "source", "transform", "factor", "confidence", "rationale")} for m in rules]
    if mode == "rules":
        return {"mappings": rules}
    leaves = [p for p in flatten(payload) if p not in contract] or list(flatten(payload))
    if mode == "disagree":
        return {"mappings": [{**m, "source": leaves[(n + i) % len(leaves)], "confidence": 0.99}
                             for i, m in enumerate(rules)]}
    if mode == "overconfident":
        srcs = [m["source"] for m in rules][::-1]
        return {"mappings": [{**m, "source": s, "confidence": 0.99} for m, s in zip(rules, srcs)]}
    raise ValueError(mode)


def _request_answer(prompt: str) -> dict:
    sent = json.loads(_between(prompt, "(name: type): <data>", "</data>"))
    errors = json.loads(_between(prompt, "Validation errors from the API: <data>", "</data>"))
    spec = json.loads(_between(prompt, "documentation): <data>", "</data>"))
    dummy = {"str": "x", "int": 1, "float": 1.0, "bool": True}
    body = {}
    for k, t in sent.items():
        set_path(body, k, dummy.get(t, "x"))
    p = request_repair.plan(body, errors, spec)
    keep = ("target", "source", "transform", "confidence", "evidence")
    return {"mappings": [{k: m.get(k, "") for k in keep} for m in p["mappings"]], "unresolved": p["unresolved"]}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    prompt = body["messages"][-1]["content"]
    n = next(_calls)
    STATS["calls"] = n + 1
    mode = os.getenv("FAKE_LLM_MODE", "rules")
    if mode == "garbage":
        content = "Sure! Here is my best guess: city maps to province, probably."
    elif "An upstream API changed what it accepts" in prompt:
        content = json.dumps(_request_answer(prompt))
    else:
        content = json.dumps(_response_answer(prompt, mode, n))
    return {"id": f"fake-{n}", "object": "chat.completion", "model": body.get("model", "fake"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}


@app.get("/v1/models")
def models():
    return {"data": [{"id": "fake-rules"}]}


@app.get("/stats")
def stats():
    return STATS
