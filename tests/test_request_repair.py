from healer import request_repair as rr

BODY = {"customer_id": "C-77", "product_id": "P-1", "quantity": 3}


def errs(*pairs):
    return [{"field": f, "kind": k, "msg": ""} for f, k in pairs]


def test_parses_fastapi_and_generic_errors():
    fa = {"detail": [{"type": "missing", "loc": ["body", "client_id"], "msg": "Field required"},
                     {"type": "extra_forbidden", "loc": ["body", "customer_id"], "msg": "x"}]}
    assert rr.field_errors(fa) == [{"field": "client_id", "kind": "missing", "msg": "Field required"},
                                   {"field": "customer_id", "kind": "extra", "msg": "x"}]
    assert rr.field_errors({"errors": [{"field": "qty", "code": "required"}]})[0]["kind"] == "missing"
    assert rr.field_errors({"message": "missing required field 'client_id'"})[0]["field"] == "client_id"


def test_synonym_rename_is_planned_and_applied():
    e = errs(("client_id", "missing"), ("customer_id", "extra"))
    p = rr.plan(BODY, e)
    assert not rr.validate(p, BODY, e, None)
    assert rr.apply(BODY, p["mappings"]) == {"client_id": "C-77", "product_id": "P-1", "quantity": 3}


def test_new_required_field_is_never_invented():
    e = errs(("channel", "missing"))
    p = rr.plan(BODY, e)
    assert p["unresolved"] == ["channel"] and rr.validate(p, BODY, e, None)


def test_entity_mismatch_rejected_even_if_llm_proposes_it():
    e = errs(("supplier_id", "missing"), ("customer_id", "extra"))
    evil = {"mappings": [{"target": "supplier_id", "source": "customer_id", "transform": "identity",
                          "confidence": 0.99, "evidence": "trust me"}], "unresolved": [], "engine": "llm"}
    assert any("different things" in r for r in rr.validate(evil, BODY, e, None))


def test_documentation_must_say_rename_not_just_mention():
    spec = {"payer_ref": {"type": "string", "required": True, "doc": "copy the customer_id field here"}}
    p = rr.plan(BODY, errs(("payer_ref", "missing"), ("customer_id", "extra")), spec)
    assert p["unresolved"] == ["payer_ref"]
    spec["payer_ref"]["doc"] = "Payer reference (formerly customer_id)."
    p = rr.plan(BODY, errs(("payer_ref", "missing"), ("customer_id", "extra")), spec)
    assert p["mappings"][0]["source"] == "customer_id" and p["mappings"][0]["evidence"] == "documentation"


def test_lossy_type_change_refused():
    body = {"amount": 120.5}
    e = [{"field": "amount", "kind": "type", "msg": "Input should be a valid integer"}]
    assert rr.plan(body, e)["unresolved"] == ["amount"]


def test_verify_catches_changed_values():
    assert rr.verify({"client_id": "C-77"}, {"id": "1", "client_id": "C-77"}) == []
    assert rr.verify({"client_id": "C-77"}, {"client_id": "C-77"}, {"client_id": "X"})


def test_openapi_parsing_with_refs_and_nesting():
    doc = {"paths": {"/o": {"post": {"requestBody": {"content": {"application/json": {"schema": {
        "$ref": "#/components/schemas/O"}}}}}}},
           "components": {"schemas": {"O": {"type": "object", "required": ["customer"], "properties": {
               "customer": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}},
               "note": {"type": "string", "description": "free text"}}}}}}
    f = rr.openapi_fields(doc, "/o", "POST")
    assert f["customer.id"]["required"] is True and f["note"]["required"] is False
