"""Client for the synthetic ID-document tampering endpoint (Azure ML managed online endpoint).

The result is an advisory tampering signal only. It is not document authenticity, identity
proof, or a hold-release input on its own. Raw images are sent to the endpoint and are never
logged; only the minimal classification and model version are returned to callers.
"""

import base64
import json
import logging
import math
import re
from datetime import UTC, datetime
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import UUID

from azure.core.exceptions import AzureError

from filewize.release_eligibility import TamperingFinding

logger = logging.getLogger("filewize.tampering_scoring")

_AML_TOKEN_SCOPE = "https://ml.azure.com/.default"
_MAX_RESPONSE_BYTES = 16384
_MAX_IMAGE_BYTES = 8 * 1024 * 1024
_CLASSIFICATIONS = {"NO_MANIPULATION_DETECTED", "MANIPULATED", "INCONCLUSIVE"}
_MODEL_VERSION = re.compile(r"^[a-zA-Z0-9._-]{1,80}$")


class TamperingScoringUnavailable(Exception):
    """The endpoint is unreachable, timed out, or returned an unusable result."""


def validate_endpoint_url(endpoint_url: str) -> None:
    parsed = urlparse(endpoint_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not parsed.hostname.endswith(".inference.ml.azure.com")
        or parsed.username
        or parsed.password
        or parsed.path != "/score"
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("A trusted Azure ML managed endpoint scoring URL is required.")


class AzureMLTamperingScorer:
    """AAD-authenticated client. Fails closed: any problem raises TamperingScoringUnavailable."""

    def __init__(
        self,
        endpoint_url: str,
        *,
        timeout_seconds: float = 20,
        credential=None,
        opener=urlopen,
    ):
        validate_endpoint_url(endpoint_url)
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("A positive finite scoring timeout is required.")
        self.endpoint_url = endpoint_url
        self.timeout_seconds = timeout_seconds
        self.credential = credential
        self.opener = opener

    def assess(self, document_id: UUID, content: bytes) -> TamperingFinding:
        if not content or len(content) > _MAX_IMAGE_BYTES:
            raise TamperingScoringUnavailable("tampering_input_invalid")
        try:
            credential = self.credential
            if credential is None:
                from azure.identity import DefaultAzureCredential

                credential = self.credential = DefaultAzureCredential(
                    exclude_interactive_browser_credential=True
                )
            token = credential.get_token(_AML_TOKEN_SCOPE).token
            request = Request(
                self.endpoint_url,
                data=json.dumps(
                    {"image_b64": base64.b64encode(content).decode("ascii")},
                    separators=(",", ":"),
                ).encode(),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                method="POST",
            )
            with self.opener(request, timeout=self.timeout_seconds) as response:
                body = response.read(_MAX_RESPONSE_BYTES + 1)
            if len(body) > _MAX_RESPONSE_BYTES:
                raise TamperingScoringUnavailable("tampering_response_invalid")
            return _finding(document_id, json.loads(body))
        except TamperingScoringUnavailable:
            raise
        except (AzureError, OSError, TimeoutError, ValueError):
            logger.warning("tampering_provider_unavailable")
            raise TamperingScoringUnavailable("tampering_provider_unavailable") from None


def tampering_evidence_text(finding: TamperingFinding) -> str:
    """Agent-facing summary: classification and model version only, with the scope stated."""
    return (
        f"Advisory document-tampering assessment: {finding.classification}. "
        f"Model {finding.model_version}. Not proof of authenticity or identity; "
        "examiner review applies to any result other than a clean one."
    )


def _finding(document_id: UUID, result: object) -> TamperingFinding:
    classification = result.get("classification") if isinstance(result, dict) else None
    model_version = result.get("model_version") if isinstance(result, dict) else None
    if (
        classification not in _CLASSIFICATIONS
        or not isinstance(model_version, str)
        or not _MODEL_VERSION.fullmatch(model_version)
    ):
        raise TamperingScoringUnavailable("tampering_response_invalid")
    return TamperingFinding(
        document_id=document_id,
        classification=classification,
        model_version=model_version,
        assessed_at=datetime.now(UTC),
    )
