"""Model layer: one call, several providers, strict JSON.

    complete_json(prompt, schema, temperature) -> dict

Providers (HEALER_ENGINE):
  gemini     Google AI Studio REST API. Free tier. Key: GEMINI_API_KEY
  openai     any OpenAI-compatible server: OpenAI, Groq, OpenRouter, Ollama, LM Studio.
             HEALER_OPENAI_BASE (default https://api.openai.com/v1; Ollama: http://localhost:11434/v1)
             HEALER_OPENAI_KEY (may be empty for local servers)
  anthropic  Claude API (paid). Key: ANTHROPIC_API_KEY
  heuristic  no model: the old rule engine (baseline only)
  llm        legacy alias: the first provider that has a key, in the order gemini, anthropic, openai

HEALER_MODEL overrides the model name. Model names and free-tier limits change: list what your key can
use with   python -m healer.llm --list

Whatever comes back is checked against the JSON schema HERE, in code. One retry is made with the
validation error; after that the call raises and the caller fails closed.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import Any

import httpx

DEFAULT_MODELS = {"gemini": "gemini-3.5-flash-lite", "anthropic": "claude-haiku-5-5"}   # openai-compatible: set HEALER_MODEL
TIMEOUT = float(os.getenv("HEALER_LLM_TIMEOUT", "30"))
_client: httpx.Client | None = None          # tests replace this with a MockTransport client


class LLMError(RuntimeError):
    pass


RETRY_STATUSES = {429, 500, 502, 503, 504}
_last_call = [0.0]


def _post(url: str, **kw) -> httpx.Response:
    """POST with pacing and backoff. Free tiers rate-limit (429): wait and retry instead of counting a
    rate limit as a wrong answer. HEALER_LLM_MIN_INTERVAL spaces calls (e.g. 4 for a 15-per-minute tier)."""
    gap = float(os.getenv("HEALER_LLM_MIN_INTERVAL", "0"))
    tries = int(os.getenv("HEALER_LLM_RETRIES", "4"))
    r = None
    for attempt in range(tries + 1):
        wait = gap - (time.monotonic() - _last_call[0])
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.monotonic()
        r = http().post(url, **kw)
        if r.status_code not in RETRY_STATUSES or attempt == tries:
            return r
        try:
            delay = float(r.headers.get("retry-after", ""))
        except ValueError:
            delay = 2.0 * 2 ** attempt
        time.sleep(min(delay, 30.0))
    return r


def http() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(timeout=TIMEOUT)
    return _client


# ----------------------------------------------------------------------------- engine choice
def engine() -> str:
    e = os.getenv("HEALER_ENGINE", "").strip().lower()
    if e in ("", "llm", "auto"):
        if os.getenv("GEMINI_API_KEY"):
            return "gemini"
        if os.getenv("ANTHROPIC_API_KEY"):
            return "anthropic"
        if os.getenv("HEALER_OPENAI_BASE") or os.getenv("HEALER_OPENAI_KEY"):
            return "openai"
        return "heuristic"
    if e not in ("gemini", "openai", "anthropic", "heuristic"):
        raise LLMError(f"unknown HEALER_ENGINE {e!r}")
    return e


def model_name(eng: str) -> str:
    m = os.getenv("HEALER_MODEL") or DEFAULT_MODELS.get(eng)
    if not m:
        raise LLMError(f"set HEALER_MODEL for engine {eng!r} (e.g. llama3.1 for Ollama)")
    return m


def samples() -> int:
    return max(1, int(os.getenv("HEALER_SAMPLES", "3")))


# ----------------------------------------------------------------------------- schema check
def check(obj: Any, schema: dict, path: str = "$") -> list[str]:
    """Small JSON-schema subset: type, properties, required, additionalProperties, items, enum."""
    errs: list[str] = []
    t = schema.get("type")
    types = t if isinstance(t, list) else [t] if t else []
    py = {"object": dict, "array": list, "string": str, "number": (int, float), "integer": int,
          "boolean": bool, "null": type(None)}
    if types and not any(isinstance(obj, py[x]) and not (x in ("number", "integer") and isinstance(obj, bool))
                         for x in types):
        return [f"{path}: expected {'/'.join(types)}, got {type(obj).__name__}"]
    if "enum" in schema and obj not in schema["enum"]:
        errs.append(f"{path}: {obj!r} not in {schema['enum']}")
    if isinstance(obj, dict):
        props = schema.get("properties", {})
        for r in schema.get("required", []):
            if r not in obj:
                errs.append(f"{path}: missing '{r}'")
        if schema.get("additionalProperties") is False:
            errs += [f"{path}: unexpected '{k}'" for k in obj if k not in props]
        for k, v in obj.items():
            if k in props:
                errs += check(v, props[k], f"{path}.{k}")
    if isinstance(obj, list) and "items" in schema:
        for i, v in enumerate(obj):
            errs += check(v, schema["items"], f"{path}[{i}]")
    return errs


def parse_json(text: str) -> Any:
    s = (text or "").strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", s, re.S)
        if not m:
            raise LLMError("model did not return JSON")
        return json.loads(m.group(0))


# ----------------------------------------------------------------------------- providers
def _gemini(prompt: str, temperature: float, model: str) -> str:
    key = os.getenv("GEMINI_API_KEY") or ""
    if not key:
        raise LLMError("GEMINI_API_KEY is not set")
    base = os.getenv("HEALER_GEMINI_BASE", "https://generativelanguage.googleapis.com/v1beta")
    r = _post(f"{base}/models/{model}:generateContent", headers={"x-goog-api-key": key},
                    json={"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                          "generationConfig": {"temperature": temperature, "responseMimeType": "application/json"}})
    if r.status_code != 200:
        raise LLMError(f"gemini HTTP {r.status_code}: {r.text[:200]}")
    try:
        return "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
    except (KeyError, IndexError, ValueError) as e:
        raise LLMError(f"gemini: unexpected response shape ({e})")


def _openai(prompt: str, temperature: float, model: str) -> str:
    base = os.getenv("HEALER_OPENAI_BASE", "https://api.openai.com/v1").rstrip("/")
    key = os.getenv("HEALER_OPENAI_KEY", "")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    r = _post(f"{base}/chat/completions", headers=headers,
                    json={"model": model, "temperature": temperature,
                          "response_format": {"type": "json_object"},
                          "messages": [{"role": "user", "content": prompt}]})
    if r.status_code != 200:
        raise LLMError(f"openai-compatible HTTP {r.status_code}: {r.text[:200]}")
    try:
        return r.json()["choices"][0]["message"]["content"]
    except (KeyError, IndexError, ValueError) as e:
        raise LLMError(f"openai-compatible: unexpected response shape ({e})")


def _anthropic(prompt: str, temperature: float, model: str, schema: dict) -> str:
    import anthropic  # paid; only imported when chosen

    resp = anthropic.Anthropic().messages.create(
        model=model, max_tokens=4000, temperature=temperature,
        output_config={"format": {"type": "json_schema", "schema": schema}},
        messages=[{"role": "user", "content": prompt}])
    if resp.stop_reason == "refusal":
        raise LLMError("model refused")
    return next(b.text for b in resp.content if b.type == "text")


def raw_call(eng: str, prompt: str, temperature: float, schema: dict) -> str:
    model = model_name(eng)
    if eng == "gemini":
        return _gemini(prompt, temperature, model)
    if eng == "openai":
        return _openai(prompt, temperature, model)
    if eng == "anthropic":
        return _anthropic(prompt, temperature, model, schema)
    raise LLMError(f"engine {eng!r} has no model")


def complete_json(prompt: str, schema: dict, temperature: float = 0.0, eng: str | None = None,
                  retries: int = 1) -> dict:
    """Call the model, parse JSON, validate against `schema`. Retries once with the error, then raises."""
    eng = eng or engine()
    full = prompt + "\n\nReturn ONLY one JSON object matching this JSON schema:\n" + json.dumps(schema)
    last = ""
    for attempt in range(retries + 1):
        text = raw_call(eng, full if not last else f"{full}\n\nYour previous answer was invalid: {last}. Fix it.",
                        temperature, schema)
        try:
            obj = parse_json(text)
        except (LLMError, json.JSONDecodeError) as e:
            last = str(e)
            continue
        errs = check(obj, schema)
        if not errs:
            return obj
        last = "; ".join(errs[:5])
        if attempt < retries:
            time.sleep(0.2)
    raise LLMError(f"invalid model output after {retries + 1} tries: {last}")


def list_models() -> list[str]:
    eng = engine()
    if eng == "gemini":
        base = os.getenv("HEALER_GEMINI_BASE", "https://generativelanguage.googleapis.com/v1beta")
        r = http().get(f"{base}/models", headers={"x-goog-api-key": os.getenv("GEMINI_API_KEY", "")})
        r.raise_for_status()
        return [m["name"].split("/", 1)[-1] for m in r.json().get("models", [])
                if "generateContent" in m.get("supportedGenerationMethods", [])]
    if eng == "openai":
        base = os.getenv("HEALER_OPENAI_BASE", "https://api.openai.com/v1").rstrip("/")
        key = os.getenv("HEALER_OPENAI_KEY", "")
        r = http().get(f"{base}/models", headers={"Authorization": f"Bearer {key}"} if key else {})
        r.raise_for_status()
        return [m["id"] for m in r.json().get("data", [])]
    return [DEFAULT_MODELS.get(eng, "(no model)")]


if __name__ == "__main__":
    if "--list" in sys.argv:
        print(f"engine={engine()}")
        print("\n".join(list_models()))
