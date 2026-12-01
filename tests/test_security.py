"""Security layer: redaction, SSRF guard, path guard, credential vault, prompts never carry secrets."""
import os

import pytest

from healer import reasoner, request_repair
from healer.security import (CredentialVault, EgressError, check_upstream_base, for_llm, redact, safe_path)

SECRET = "sk-live-ABCDEFGHIJKLMNOPQRSTUVWX"


def test_redacts_sensitive_keys_and_secret_values():
    out = redact({"api_key": "abc", "nested": {"password": "p", "note": f"use {SECRET}"},
                  "auth": "Bearer abcdefghijklmnop", "city": "Dubai"})
    assert out["api_key"] == "[REDACTED]" and out["nested"]["password"] == "[REDACTED]"
    assert SECRET not in str(out) and out["city"] == "Dubai" and out["auth"] == "[REDACTED]"


def test_llm_view_masks_pii_and_truncates():
    v = for_llm({"email": "aisha@example.com", "bio": "x" * 500})
    assert "aisha@example.com" not in str(v) and len(v["bio"]) < 100


def test_response_prompt_never_contains_secrets():
    payload = {"province": "Dubai", "api_key": SECRET, "admin_password": "hunter2", "contact": "a@b.com"}
    p = reasoner.build_prompt({"city": "str"}, [{"field": "city", "kind": "missing"}], payload, {"city": "Dubai"})
    assert SECRET not in p and "hunter2" not in p and "a@b.com" not in p
    assert "untrusted" in p  # injection guard text present


def test_request_prompt_sends_names_and_types_only():
    p = request_repair.build_prompt({"customer_id": "C-77", "card_number": "4111111111111111"},
                                    [{"field": "client_id", "kind": "missing", "msg": ""}], None)
    assert "C-77" not in p and "4111" not in p and "customer_id" in p


@pytest.mark.parametrize("path", ["../admin", "a/../../etc", "//evil.com/x", "@evil.com", "http://evil.com",
                                  "%2e%2e/admin", "a%2fb", "a\\b", "x\x00y", "a" * 600])
def test_path_guard_blocks_traversal_and_host_change(path):
    with pytest.raises(EgressError):
        safe_path(path)


def test_path_guard_allows_normal_paths():
    assert safe_path("orders/42") == "/orders/42"


@pytest.mark.parametrize("url", ["http://169.254.169.254/latest", "https://127.0.0.1", "https://10.0.0.5",
                                 "https://user:pw@example.com", "ftp://example.com", "http://example.com"])
def test_upstream_guard_refuses_unsafe_bases(url, monkeypatch):
    monkeypatch.delenv("HEALER_ALLOW_PRIVATE", raising=False)
    monkeypatch.delenv("HEALER_ALLOW_HTTP", raising=False)
    with pytest.raises(EgressError):
        check_upstream_base(url)


def test_upstream_allow_list(monkeypatch):
    monkeypatch.setenv("HEALER_ALLOWED_HOSTS", "maps.example.com")
    with pytest.raises(EgressError):
        check_upstream_base("https://other.example.org")


def test_vault_failover_rules_and_no_values_exposed(monkeypatch):
    monkeypatch.setenv("K1", "value-one")
    monkeypatch.setenv("K2", "value-two")
    v = CredentialVault({"g": [{"alias": "a", "env": "K1", "header": "X-Api-Key"},
                               {"alias": "b", "env": "K2", "header": "X-Api-Key"}]})
    h, alias = v.headers("g")
    assert alias == "a" and h == {"X-Api-Key": "value-one"}
    assert v.report("g", "a", "credential_expired") is True        # failover allowed
    assert v.headers("g")[1] == "b"                                  # expired key is skipped from now on
    assert v.report("g", "b", "credential_invalid") is False        # invalid key: no failover, never "repaired"
    assert "value-" not in str(v.summary())
