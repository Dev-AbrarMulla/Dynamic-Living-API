"""Section 4 - Runtime repair: apply mappings in memory, validate, version, and roll back."""
from __future__ import annotations

import copy
import json
import sqlite3
import threading
import time
from typing import Any

from .security import redact
from .contract import get_path, semantic_violations, set_path, violations


def _convert(value: Any, transform: str, factor: float) -> Any:
    if transform == "identity":
        return value
    if value is None:
        raise ValueError("null value")
    if transform == "to_float":
        return float(value)
    if transform == "to_int":
        return int(float(value))
    if transform == "to_str":
        return str(value)
    if transform == "to_bool":
        if str(value).lower() not in ("true", "false"):
            raise ValueError("not a boolean")
        return str(value).lower() == "true"
    if transform == "scale":
        return round(float(value) * factor, 6)
    raise ValueError(f"transform not allowed: {transform}")


def apply(payload: dict, mappings: list[dict]) -> dict:
    out = copy.deepcopy(payload)
    for m in mappings:
        if not m.get("source"):
            raise KeyError(f"no source for {m['target']}")
        set_path(out, m["target"], _convert(get_path(payload, m["source"]), m["transform"], m.get("factor", 1)))
    return out


class Registry:
    """Versioned adapters per upstream endpoint, persisted in SQLite, with an event log."""

    def __init__(self, path: str = "healer.db", min_confidence: float = 0.6):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        self.min_confidence = min_confidence
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS adapters(id INTEGER PRIMARY KEY, endpoint TEXT, mappings TEXT,
                engine TEXT, active INTEGER, created REAL, failures INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, endpoint TEXT, kind TEXT, detail TEXT);
            CREATE TABLE IF NOT EXISTS samples(endpoint TEXT PRIMARY KEY, payload TEXT);
            CREATE TABLE IF NOT EXISTS endpoints(key TEXT PRIMARY KEY, config TEXT);""")

    # -- events / samples -------------------------------------------------
    def log(self, endpoint: str, kind: str, detail: Any) -> None:
        with self.lock:
            self.db.execute("INSERT INTO events(ts,endpoint,kind,detail) VALUES(?,?,?,?)",
                            (time.time(), endpoint, kind, json.dumps(redact(detail), default=str)))
            self.db.commit()

    def events(self, limit: int = 100) -> list[dict]:
        rows = self.db.execute("SELECT ts,endpoint,kind,detail FROM events ORDER BY id DESC LIMIT ?", (limit,))
        return [{"ts": r[0], "endpoint": r[1], "kind": r[2], "detail": json.loads(r[3])} for r in rows]

    def last_good(self, endpoint: str) -> dict | None:
        r = self.db.execute("SELECT payload FROM samples WHERE endpoint=?", (endpoint,)).fetchone()
        return json.loads(r[0]) if r else None

    def history(self, endpoint: str) -> list[dict]:
        r = self.db.execute("SELECT payload FROM samples WHERE endpoint=?", (endpoint + "#hist",)).fetchone()
        return json.loads(r[0]) if r else []

    def remember_good(self, endpoint: str, payload: dict, keep: int = 50) -> None:
        hist = (self.history(endpoint) + [payload])[-keep:]
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO samples VALUES(?,?)", (endpoint, json.dumps(payload)))
            self.db.execute("INSERT OR REPLACE INTO samples VALUES(?,?)", (endpoint + "#hist", json.dumps(hist)))
            self.db.commit()

    # -- endpoint registry --------------------------------------------------
    def save_endpoint(self, key: str, config: dict) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO endpoints VALUES(?,?)", (key, json.dumps(config)))
            self.db.commit()

    def endpoint(self, key: str) -> dict | None:
        r = self.db.execute("SELECT config FROM endpoints WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else None

    def endpoints(self) -> dict:
        return {k: json.loads(c) for k, c in self.db.execute("SELECT key, config FROM endpoints")}

    # -- request shapes that worked (evidence that a later 400/422 is drift, not bad input) ----------
    def request_ok(self, endpoint: str, shape: str) -> bool:
        r = self.db.execute("SELECT payload FROM samples WHERE endpoint=?", (endpoint + "#reqok",)).fetchone()
        return bool(r) and shape in json.loads(r[0])

    def remember_request_ok(self, endpoint: str, shape: str) -> None:
        r = self.db.execute("SELECT payload FROM samples WHERE endpoint=?", (endpoint + "#reqok",)).fetchone()
        shapes = json.loads(r[0]) if r else []
        if shape not in shapes:
            with self.lock:
                self.db.execute("INSERT OR REPLACE INTO samples VALUES(?,?)",
                                (endpoint + "#reqok", json.dumps((shapes + [shape])[-50:])))
                self.db.commit()

    # -- adapters ---------------------------------------------------------
    def active(self, endpoint: str) -> dict | None:
        r = self.db.execute("SELECT id,mappings,engine FROM adapters WHERE endpoint=? AND active=1 "
                            "ORDER BY id DESC LIMIT 1", (endpoint,)).fetchone()
        return {"id": r[0], "mappings": json.loads(r[1]), "engine": r[2]} if r else None

    def activate(self, endpoint: str, mappings: list[dict], engine: str) -> int:
        with self.lock:
            self.db.execute("UPDATE adapters SET active=0 WHERE endpoint=?", (endpoint,))
            cur = self.db.execute("INSERT INTO adapters(endpoint,mappings,engine,active,created) VALUES(?,?,?,1,?)",
                                  (endpoint, json.dumps(mappings), engine, time.time()))
            self.db.commit()
            return cur.lastrowid

    def rollback(self, endpoint: str) -> int | None:
        """Deactivate the current adapter and re-activate the previous one (if any)."""
        with self.lock:
            rows = self.db.execute("SELECT id FROM adapters WHERE endpoint=? ORDER BY id DESC LIMIT 2",
                                   (endpoint,)).fetchall()
            self.db.execute("UPDATE adapters SET active=0 WHERE endpoint=?", (endpoint,))
            prev = rows[1][0] if len(rows) > 1 else None
            if prev:
                self.db.execute("UPDATE adapters SET active=1 WHERE id=?", (prev,))
            self.db.commit()
        self.log(endpoint, "rollback", {"to": prev})
        return prev

    def list(self) -> list[dict]:
        rows = self.db.execute("SELECT id,endpoint,mappings,engine,active,created FROM adapters ORDER BY id DESC")
        return [{"id": r[0], "endpoint": r[1], "mappings": json.loads(r[2]), "engine": r[3],
                 "active": bool(r[4]), "created": r[5]} for r in rows]

    def try_adapter(self, payload: dict, mappings: list[dict], contract: dict,
                    history: list[dict] | dict | None = None) -> tuple[dict | None, list]:
        """Independent validation: whatever proposed the mapping (rules, LLM, cache), the healed payload
        must satisfy the contract's shape AND stay semantically plausible vs the last known-good response."""
        try:
            healed = apply(payload, mappings)
        except (KeyError, ValueError, TypeError) as e:
            return None, [{"kind": "apply_error", "error": str(e)}]
        return healed, violations(healed, contract) + semantic_violations(healed, contract, history)
