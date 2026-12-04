"""Section 4 - Runtime repair: apply mappings in memory, validate, version, and roll back."""
from __future__ import annotations

import copy
import json
import sqlite3
import threading
import time
from typing import Any

from .security import redact
from .contract import get_path, rule_violations, semantic_violations, set_path, violations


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


class _Rows:
    """Results fetched while the lock was held, so nothing touches the connection after it is released."""

    def __init__(self, rows: list, rowcount: int, lastrowid: int | None):
        self.rows, self.rowcount, self.lastrowid = rows, rowcount, lastrowid

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list:
        return list(self.rows)

    def __iter__(self):
        return iter(self.rows)


class _LockedDB:
    """One SQLite connection shared by the server's threads (requests, background patch writer). sqlite3
    connections are not safe for concurrent use, so EVERY call (reads too) runs under one re-entrant lock and
    results are fetched before it is released. Without this, a read racing a write fails or returns garbage."""

    def __init__(self, conn: sqlite3.Connection, lock):
        self.conn, self.lock = conn, lock

    def execute(self, sql: str, params=()) -> _Rows:
        with self.lock:
            cur = self.conn.execute(sql, params)
            return _Rows(cur.fetchall(), cur.rowcount, cur.lastrowid)

    def executescript(self, sql: str):
        with self.lock:
            return self.conn.executescript(sql)

    def commit(self) -> None:
        with self.lock:
            self.conn.commit()


class Registry:
    """Versioned adapters per upstream endpoint, persisted in SQLite, with an event log."""

    def __init__(self, path: str = "healer.db", min_confidence: float = 0.6):
        self.lock = threading.RLock()          # re-entrant: methods hold it around several db calls
        self.db = _LockedDB(sqlite3.connect(path, check_same_thread=False), self.lock)
        self.min_confidence = min_confidence
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS adapters(id INTEGER PRIMARY KEY, endpoint TEXT, mappings TEXT,
                engine TEXT, active INTEGER, created REAL, failures INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, endpoint TEXT, kind TEXT, detail TEXT);
            CREATE TABLE IF NOT EXISTS samples(endpoint TEXT PRIMARY KEY, payload TEXT);
            CREATE TABLE IF NOT EXISTS endpoints(key TEXT PRIMARY KEY, config TEXT);
            CREATE TABLE IF NOT EXISTS proposals(id INTEGER PRIMARY KEY, endpoint TEXT, fingerprint TEXT,
                mappings TEXT, engine TEXT, status TEXT, created REAL, decided REAL);""")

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

    def request_values(self, endpoint: str, req_id: str) -> dict | None:
        """Last known-good values of the rule-checked fields for one exact request (same query)."""
        r = self.db.execute("SELECT payload FROM samples WHERE endpoint=?", (endpoint + "#last",)).fetchone()
        return json.loads(r[0]).get(req_id) if r else None

    def remember_request_values(self, endpoint: str, req_id: str, values: dict, keep: int = 200) -> None:
        r = self.db.execute("SELECT payload FROM samples WHERE endpoint=?", (endpoint + "#last",)).fetchone()
        data = json.loads(r[0]) if r else {}
        data.pop(req_id, None)
        data[req_id] = values                      # re-insert last, so the oldest request is dropped first
        data = dict(list(data.items())[-keep:])
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO samples VALUES(?,?)", (endpoint + "#last", json.dumps(data)))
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
        """Step back one version: deactivate the adapter in use and re-activate the one created before it.
        Repeated calls keep stepping back; with nothing in use there is nothing to roll back."""
        with self.lock:
            cur = self.db.execute("SELECT id FROM adapters WHERE endpoint=? AND active=1 ORDER BY id DESC LIMIT 1",
                                  (endpoint,)).fetchone()
            prev = None
            if cur:
                r = self.db.execute("SELECT id FROM adapters WHERE endpoint=? AND id<? ORDER BY id DESC LIMIT 1",
                                    (endpoint, cur[0])).fetchone()
                prev = r[0] if r else None
            self.db.execute("UPDATE adapters SET active=0 WHERE endpoint=?", (endpoint,))
            if prev:
                self.db.execute("UPDATE adapters SET active=1 WHERE id=?", (prev,))
            self.db.commit()
        self.log(endpoint, "rollback", {"from": cur[0] if cur else None, "to": prev})
        return prev

    # -- fixes a human rolled back: never re-created automatically, a human must approve them again ----------
    @staticmethod
    def _sig(mappings: list[dict]) -> str:
        return json.dumps(sorted((m.get("target"), m.get("source"), m.get("transform"),
                                  round(float(m.get("factor", 1) or 1), 9)) for m in mappings))

    def blocked(self, endpoint: str) -> list[str]:
        r = self.db.execute("SELECT payload FROM samples WHERE endpoint=?", (endpoint + "#blocked",)).fetchone()
        return json.loads(r[0]) if r else []

    def is_blocked(self, endpoint: str, mappings: list[dict]) -> bool:
        return self._sig(mappings) in self.blocked(endpoint)

    def set_blocked(self, endpoint: str, mappings: list[dict], on: bool) -> None:
        sig, cur = self._sig(mappings), self.blocked(endpoint)
        new = (cur + [sig] if sig not in cur else cur) if on else [x for x in cur if x != sig]
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO samples VALUES(?,?)", (endpoint + "#blocked", json.dumps(new[-200:])))
            self.db.commit()

    # -- proposals held for human review (HEALER_APPROVAL_BELOW) -----------
    def add_proposal(self, endpoint: str, fingerprint: str, mappings: list[dict], engine: str) -> int:
        with self.lock:
            cur = self.db.execute("INSERT INTO proposals(endpoint,fingerprint,mappings,engine,status,created) "
                                  "VALUES(?,?,?,?,'pending',?)",
                                  (endpoint, fingerprint, json.dumps(redact(mappings), default=str), engine, time.time()))
            self.db.commit()
            return cur.lastrowid

    @staticmethod
    def _proposal(r) -> dict:
        return {"id": r[0], "endpoint": r[1], "fingerprint": r[2], "mappings": json.loads(r[3]), "engine": r[4],
                "status": r[5], "created": r[6], "decided": r[7]}

    _PCOLS = "id,endpoint,fingerprint,mappings,engine,status,created,decided"

    def proposal_for(self, endpoint: str, fingerprint: str) -> dict | None:
        r = self.db.execute(f"SELECT {self._PCOLS} FROM proposals WHERE endpoint=? AND fingerprint=? "
                            "ORDER BY id DESC LIMIT 1", (endpoint, fingerprint)).fetchone()
        return self._proposal(r) if r else None

    def get_proposal(self, pid: int) -> dict | None:
        r = self.db.execute(f"SELECT {self._PCOLS} FROM proposals WHERE id=?", (pid,)).fetchone()
        return self._proposal(r) if r else None

    def proposals(self, status: str | None = None) -> list[dict]:
        q = f"SELECT {self._PCOLS} FROM proposals" + (" WHERE status=?" if status else "") + " ORDER BY id DESC LIMIT 200"
        return [self._proposal(r) for r in self.db.execute(q, (status,) if status else ())]

    def decide_proposal(self, pid: int, status: str) -> bool:
        """pending -> approved | rejected. A decided proposal can never be decided again."""
        with self.lock:
            cur = self.db.execute("UPDATE proposals SET status=?, decided=? WHERE id=? AND status='pending'",
                                  (status, time.time(), pid))
            self.db.commit()
            return cur.rowcount == 1

    def list(self) -> list[dict]:
        rows = self.db.execute("SELECT id,endpoint,mappings,engine,active,created FROM adapters ORDER BY id DESC")
        return [{"id": r[0], "endpoint": r[1], "mappings": json.loads(r[2]), "engine": r[3],
                 "active": bool(r[4]), "created": r[5]} for r in rows]

    def try_adapter(self, payload: dict, mappings: list[dict], contract: dict,
                    history: list[dict] | dict | None = None, rules: dict | None = None,
                    previous: dict | None = None) -> tuple[dict | None, list]:
        """Independent validation: whatever proposed the mapping (rules, LLM, cache), the healed payload
        must satisfy the contract's shape, stay semantically plausible vs the last known-good response,
        and obey the endpoint's value rules (bounds, and "same request, same value")."""
        try:
            healed = apply(payload, mappings)
        except (KeyError, ValueError, TypeError) as e:
            return None, [{"kind": "apply_error", "error": str(e)}]
        return healed, (violations(healed, contract) + semantic_violations(healed, contract, history)
                        + rule_violations(healed, rules, previous))
