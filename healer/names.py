"""Field-name evidence shared by the response and request repair paths.

Score in [0, 1] that `source` and `target` name the same thing:
  0.97  the schema documentation of the target names the source ("formerly customer_id")
  0.95  same name after normalisation (customerId == customer_id == CUSTOMER-ID) or same leaf (data.city)
  0.90  every entity word matches or is a known synonym (customer_id ~ client_id, city ~ province)
  <=0.3 the names share only generic words (customer_id vs product_id): an entity mismatch
  else  string similarity * 0.8
"""
from __future__ import annotations

import difflib
import re

GENERIC = {"id", "ref", "code", "no", "num", "number", "name", "value", "key", "uid", "the", "of"}
SYNONYMS = [
    {"city", "province", "region", "locality", "town", "municipality", "area"},
    {"lat", "latitude"},
    {"lng", "lon", "long", "longitude"},
    {"customer", "client", "buyer", "purchaser", "account", "user", "member", "guest"},
    {"product", "item", "sku", "article"},
    {"quantity", "qty", "count", "amount", "units"},
    {"distance", "dist"},
    {"temperature", "temp"},
    {"price", "cost", "amount", "fare"},
    {"email", "mail", "email_address"},
    {"phone", "mobile", "tel", "telephone"},
    {"zip", "postcode", "postal", "postal_code"},
    {"start", "begin", "from", "checkin"},
    {"end", "finish", "to", "until", "checkout"},
    {"first", "given"},
    {"last", "family", "surname"},
    {"description", "desc", "summary"},
]
# Words with more than one everyday meaning ("last" name vs "last" updated, "long"itude vs "long" text). They count
# as synonyms only when EVERY word of both names matches (last_name <-> surname), never as one word among several
# (osFamily is not lastUpdateTime).
AMBIGUOUS = {"last", "first", "from", "to", "end", "start", "long", "given", "count", "amount", "units", "area"}
UNITS = {"km", "cm", "m", "meters", "metres", "mi", "miles", "c", "f", "celsius", "fahrenheit", "ms", "s", "sec",
         "seconds", "min", "minutes", "cents", "fils", "aed", "usd", "kg", "g", "lb"}


def words(name: str) -> list[str]:
    leaf = name.split(".")[-1]
    leaf = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", leaf)
    return [w for w in re.split(r"[^a-zA-Z0-9]+", leaf.lower()) if w]


def normalise(name: str) -> str:
    return "_".join(words(name))


def full(path: str) -> str:
    """customer.id == customer_id == customerId (whole path, for nesting/flattening changes)."""
    return "_".join(w for part in path.split(".") for w in words(part))


def _syn(a: str, b: str) -> bool:
    return a == b or any(a in s and b in s for s in SYNONYMS)


def entity_words(name: str) -> list[str]:
    return [w for w in words(name) if w not in GENERIC and w not in UNITS]


def entity_mismatch(source: str, target: str) -> bool:
    se, te = entity_words(source), entity_words(target)
    return bool(se and te) and not any(_syn(a, b) or difflib.SequenceMatcher(None, a, b).ratio() >= 0.8
                                       for a in se for b in te)


ID_WORDS = {"id", "ref", "uid", "key", "code", "no", "num", "number"}
RENAME_PHRASE = r"(?:formerly|previously|renamed\s+from|replaces|was\s+called|old\s+name|x-renamed-from)"


def documented_rename(doc: str, source: str) -> bool:
    """True only when the documentation explicitly says the field replaces `source`
    ("formerly customer_id"). A bare mention is not evidence - it may be injected text."""
    leaf = re.escape(source.split(".")[-1])
    return bool(doc) and re.search(rf"{RENAME_PHRASE}\W{{0,3}}[`'\"]?{leaf}\b", doc, re.I) is not None


def suspicious(name: str) -> bool:
    """Mixed-script / look-alike names (Cyrillic i in 'cіty') are never matched automatically."""
    return any(ord(ch) > 127 for ch in name)


def score(target: str, source: str, target_doc: str = "") -> float:
    if suspicious(source) or suspicious(target):
        return 0.0
    if documented_rename(target_doc, source):
        return 0.97
    if normalise(source) == normalise(target) or full(source) == full(target):
        return 0.95
    if entity_mismatch(source, target):
        return 0.3 * difflib.SequenceMatcher(None, normalise(target), normalise(source)).ratio()
    se, te = entity_words(source), entity_words(target)
    if source.startswith(target + ".") and words(source.split(".")[-1])[0] in GENERIC | {"amount", "val"}:
        return 0.9                                            # distance_km -> distance_km.value
    ws, wt = set(words(source)), set(words(target))
    if set(se) == set(te) and ws & ID_WORDS and wt & ID_WORDS:
        return 0.9                                            # customer_id -> customer_ref: both identifiers
    extra_generic = (ws ^ wt) & GENERIC
    if extra_generic and set(se) == set(te):  # city vs city_code, customer vs customer_name: related but a different value
        return 0.5
    if se and te and all(any(_syn(a, b) for b in se) for a in te) and all(any(_syn(a, b) for b in te) for a in se):
        return 0.9
    if any(_syn(a, b) and a != b and a not in AMBIGUOUS and b not in AMBIGUOUS for a in se for b in te):
        return 0.85
    return difflib.SequenceMatcher(None, normalise(target), normalise(source)).ratio() * 0.8


def unit_words(name: str) -> set[str]:
    return set(words(name)) & UNITS
