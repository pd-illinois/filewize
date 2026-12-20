import base64
import json
import logging
from uuid import uuid4

import pytest
from filewize.config import Settings
from filewize.tampering_scoring import (
    AzureMLTamperingScorer,
    TamperingScoringUnavailable,
    tampering_evidence_text,
)

URL = "https://fw-doc-tamper-synthetic.northcentralus.inference.ml.azure.com/score"
IMAGE = b"\x89PNG synthetic image bytes"


class Credential:
    def __init__(self):
        self.scopes = []

    def get_token(self, scope):
        self.scopes.append(scope)
        return type("Token", (), {"token": "secret-test-token"})()


class Response:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, limit=-1):
        return self.body if limit < 0 else self.body[:limit]


def scorer(opener, **kwargs):
    return AzureMLTamperingScorer(URL, credential=Credential(), opener=opener, **kwargs)


def reply(**changes):
    body = {
        "classification": "MANIPULATED",
        "model_version": "idnet-pa-cnn-20261211-5d626c13",
        "class_scores": {"MANIPULATED": 0.9},
        "scope_note": "advisory",
    }
    body.update(changes)
    return Response(json.dumps(body).encode())


def test_assess_uses_aad_sends_one_image_and_keeps_only_classification_and_version():
    seen = {}
    credential = Credential()

    def opener(request, timeout):
        seen["request"], seen["timeout"] = request, timeout
        return reply()

    document_id = uuid4()
    finding = AzureMLTamperingScorer(URL, credential=credential, opener=opener).assess(
        document_id, IMAGE
    )

    assert credential.scopes == ["https://ml.azure.com/.default"]
    assert seen["request"].get_header("Authorization") == "Bearer secret-test-token"
    assert json.loads(seen["request"].data) == {"image_b64": base64.b64encode(IMAGE).decode()}
    assert seen["timeout"] == 20
    assert finding.document_id == document_id
    assert finding.classification == "MANIPULATED"
    assert finding.model_version == "idnet-pa-cnn-20261211-5d626c13"
    assert "0.9" not in tampering_evidence_text(finding)
    assert "Not proof of authenticity or identity" in tampering_evidence_text(finding)


@pytest.mark.parametrize(
    "failure",
    [OSError("down"), TimeoutError("slow"), ValueError("bad")],
)
def test_transport_failures_fail_closed_without_logging_content_or_token(failure, caplog):
    def opener(_request, timeout):
        raise failure

    with caplog.at_level(logging.DEBUG), pytest.raises(TamperingScoringUnavailable):
        scorer(opener).assess(uuid4(), IMAGE)
    assert "secret-test-token" not in caplog.text
    assert base64.b64encode(IMAGE).decode() not in caplog.text


@pytest.mark.parametrize(
    "response",
    [
        Response(b"not json"),
        Response(b"[]"),
        Response(b"x" * 20000),
        reply(classification="GENUINE"),
        reply(classification=None),
        reply(model_version="bad version!"),
        reply(model_version=7),
    ],
)
def test_unusable_responses_fail_closed(response):
    with pytest.raises(TamperingScoringUnavailable):
        scorer(lambda _request, timeout: response).assess(uuid4(), IMAGE)


@pytest.mark.parametrize("content", [b"", b"x" * (8 * 1024 * 1024 + 1)])
def test_empty_or_oversized_input_is_rejected_before_any_call(content):
    def opener(_request, timeout):
        raise AssertionError("must not call the endpoint")

    with pytest.raises(TamperingScoringUnavailable):
        scorer(opener).assess(uuid4(), content)


@pytest.mark.parametrize(
    "url",
    [
        "http://x.northcentralus.inference.ml.azure.com/score",
        "https://evil.example.com/score",
        "https://x.northcentralus.inference.ml.azure.com/other",
        "https://x.northcentralus.inference.ml.azure.com/score?a=1",
        "https://user:pw@x.northcentralus.inference.ml.azure.com/score",
    ],
)
def test_untrusted_endpoint_urls_are_rejected(url):
    with pytest.raises(ValueError, match="trusted Azure ML"):
        AzureMLTamperingScorer(url)
    with pytest.raises(ValueError, match="trusted Azure ML"):
        Settings(_env_file=None, document_tampering_endpoint_url=url)


def test_return_challenge_hash_key_is_optional_but_must_be_strong():
    assert Settings(_env_file=None).return_challenge_hash_key is None
    with pytest.raises(ValueError, match="at least 32"):
        Settings(_env_file=None, return_challenge_hash_key="short")
    key = Settings(_env_file=None, return_challenge_hash_key="k" * 32).return_challenge_hash_key
    assert "k" * 32 not in repr(key)


def test_face_settings_accept_only_trusted_endpoints_and_blob_paths():
    ok = Settings(
        _env_file=None,
        face_endpoint="https://filewize-faceinst.cognitiveservices.azure.com/",
        face_demo_reference_blob="demo-face-references/reference/pd-demo.png",
    )
    assert ok.face_endpoint == "https://filewize-faceinst.cognitiveservices.azure.com"
    for endpoint in (
        "http://x.cognitiveservices.azure.com",
        "https://evil.example.com",
        "https://u:p@x.cognitiveservices.azure.com",
        "https://x.cognitiveservices.azure.com/face/v1.2",
    ):
        with pytest.raises(ValueError, match="Face endpoint"):
            Settings(_env_file=None, face_endpoint=endpoint)
    with pytest.raises(ValueError, match="demo reference"):
        Settings(_env_file=None, face_demo_reference_blob="../escape.png")


def test_return_challenge_service_hash_key_must_be_strong():
    from filewize.return_challenge import ReturnChallengeService

    with pytest.raises(ValueError, match="32 bytes"):
        ReturnChallengeService(hash_key=b"short")


def test_settings_accept_the_trusted_endpoint_and_default_to_none():
    assert Settings(_env_file=None).document_tampering_endpoint_url is None
    assert (
        Settings(
            _env_file=None, document_tampering_endpoint_url=URL
        ).document_tampering_endpoint_url
        == URL
    )
