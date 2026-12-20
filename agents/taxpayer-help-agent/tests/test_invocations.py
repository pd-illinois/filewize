import json

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from agent import invocations
from agent.guard import SENSITIVE_ID_REPLY

CLAIM = {
    "claim_reference": "FW-2026-E467DCC8",
    "tax_year": 2025,
    "submitted_at": "2026-05-01T12:00:00+00:00",
    "state": "AwaitingTaxpayer",
    "next_step": "Verify your identity with the secure link in your notice.",
    "updated_at": "2026-05-02T12:00:00+00:00",
    "action_required": "taxpayer_verification",
}


@pytest.fixture
def seen(monkeypatch):
    calls = []

    async def fake_answer(_settings, message, status_tools=(), claim_context=None):
        calls.append((message, status_tools, claim_context))
        return "ok: " + message

    monkeypatch.setattr(invocations, "answer", fake_answer)
    return calls


@pytest.fixture
def client():
    app = Starlette(
        routes=[Route("/invocations", invocations.invocation_handler(object()), methods=["POST"])]
    )
    return TestClient(app)


def post(client, body, content_type="application/json"):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return client.post("/invocations", content=data, headers={"content-type": content_type})


def test_claims_are_passed_as_data_with_no_status_tools(client, seen):
    response = post(client, {"message": "What is my status?", "claims": [CLAIM]})
    assert response.status_code == 200
    assert response.json() == {"reply": "ok: What is my status?"}
    assert response.headers["cache-control"] == "no-store"
    _, tools, context = seen[0]
    assert tools == ()
    assert json.loads(context)[0]["claim_reference"] == "FW-2026-E467DCC8"
    assert json.loads(context)[0]["progress"]["status_label"] == "Action needed"


def test_requested_action_and_documents_pass_through_as_data(client, seen):
    claim = {
        **CLAIM,
        "requested_action": {
            "code": "documents_required",
            "summary": "Supporting documents are needed for this filing.",
            "how": "Upload them in the secure taxpayer portal.",
        },
        "documents_received": [{"type": "W-2", "received_at": "2026-05-03T12:00:00+00:00"}],
    }
    assert post(client, {"message": "what do you need?", "claims": [claim]}).status_code == 200
    item = json.loads(seen[0][2])[0]
    assert item["requested_action"]["code"] == "documents_required"
    assert item["documents_received"][0]["type"] == "W-2"


def test_tax_identifier_never_reaches_the_model(client, seen):
    response = post(client, {"message": "my ssn is 123-45-6789", "claims": []})
    assert response.json() == {"reply": SENSITIVE_ID_REPLY}
    assert seen == []


@pytest.mark.parametrize(
    "body",
    [
        {"message": "hi"},
        {"message": "", "claims": []},
        {"message": "   ", "claims": []},
        {"message": "x" * 1001, "claims": []},
        {"message": "hi", "claims": [], "taxpayer_id": "someone-else"},
        {"message": "hi", "claims": [{**CLAIM, "claim_reference": "not-a-reference"}]},
        {"message": "hi", "claims": [{**CLAIM, "case_id": "internal"}]},
        {"message": "hi", "claims": [CLAIM] * 11},
        {"message": "hi", "claims": [{**CLAIM, "action_required": "fraud_suspected"}]},
        {"message": "hi", "claims": [{**CLAIM, "requested_action": {"code": "fraud_review"}}]},
        {"message": "hi", "claims": [{**CLAIM, "documents_received": [{"type": "W-2"}]}]},
    ],
)
def test_invalid_payloads_are_rejected(client, seen, body):
    assert post(client, body).status_code == 422
    assert seen == []


def test_rejects_non_json_and_oversized_bodies(client, seen):
    assert post(client, {"message": "hi", "claims": []}, "text/plain").status_code == 415
    big = b'{"message":"' + b"a" * invocations.MAX_REQUEST_BYTES + b'","claims":[]}'
    assert post(client, big).status_code == 413
    assert seen == []


def test_model_failure_is_a_safe_503_without_a_fabricated_reply(client, monkeypatch):
    async def failing(*_, **__):
        raise RuntimeError("toolbox down: secret detail")

    monkeypatch.setattr(invocations, "answer", failing)
    response = post(client, {"message": "hi", "claims": []})
    assert response.status_code == 503
    assert response.json() == {"error": {"code": "answer_unavailable"}}
