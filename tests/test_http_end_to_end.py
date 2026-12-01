"""Real HTTP: scenario upstream + proxy as separate uvicorn processes (no internet, no API key)."""
import tempfile

import httpx
import pytest

from eval.corpus_eval import TOKEN, Runner, start, load


@pytest.fixture(scope="module")
def servers():
    cases = [c for c in load("all") if c["id"] in ("q-orders-expired_key_failover",)]
    with tempfile.TemporaryDirectory() as wd:
        procs, up, px = start(cases, "heuristic", wd)
        yield Runner(up, px), up, px
        for p in procs:
            p.terminate()


def test_admin_requires_token(servers):
    _, _, px = servers
    assert httpx.get(f"{px}/admin/events").status_code == 401
    assert httpx.get(f"{px}/admin/events", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert httpx.get(f"{px}/admin/events", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200


@pytest.mark.parametrize("path", ["..%2Fadmin", "%2e%2e/x", "x@evil.com/y"])
def test_proxy_blocks_bad_paths(servers, path):
    _, _, px = servers
    assert httpx.get(f"{px}/proxy/{path}").status_code == 400


def test_body_size_limit(servers):
    _, _, px = servers
    r = httpx.post(f"{px}/proxy/orders/x", content=b'{"a":"' + b"x" * 300_000 + b'"}',
                   headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_request_repair_and_no_secrets_in_event_log(servers):
    run, up, px = servers
    cases = {c["id"]: c for c in load("all")}
    for cid in ("q-orders-rename_synonym", "q-orders-drop_writes", "a-r15-secret_in_payload",
                "a-r01-prompt_injection_in_value", "q-orders-expired_key_failover"):
        k = cases[cid]
        row = run.response_case(k) if k["side"] == "response" else run.request_case(k)
        assert row["outcome"] == k["expected"], row
    log = httpx.get(f"{px}/admin/events?limit=5000", headers={"Authorization": f"Bearer {TOKEN}"}).text
    for secret in ("sk-live-ABCDEFGHIJKLMNOPQRSTUVWX", "hunter2", "key-a", "key-b"):
        assert secret not in log
