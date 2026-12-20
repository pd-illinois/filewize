import base64
import binascii
import json
import re
import struct
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid5

from filewize.auth import Principal
from filewize.contracts import DocumentReview, Pa40Signature, Pa40SignatureRequest
from filewize.db import Database
from filewize.errors import CaseError

DECLARATION_VERSION = "pa40-declaration-v1"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_IMAGE_BYTES = 100_000
MAX_IMAGE_SIDE = 2000


def binding_digest(review: DocumentReview, full_name: str, address: str) -> str:
    """Hash of everything the taxpayer signed: the calculated return, identity and entries shown."""
    draft = review.pa40_draft
    payload = {
        "review_id": str(review.review_id),
        "draft": draft.model_dump(mode="json") if draft else None,
        "ssn_last4": review.ssn_last4,
        "full_name": re.sub(r"\s+", " ", full_name or "").strip().casefold(),
        "address": re.sub(r"\s+", " ", address or "").strip().casefold(),
    }
    return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def decode_signature_image(value: str) -> bytes:
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise CaseError("pa40_signature_invalid", 422) from None
    if len(raw) > MAX_IMAGE_BYTES or not raw.startswith(PNG_MAGIC) or len(raw) < 33:
        raise CaseError("pa40_signature_invalid", 422)
    width, height = struct.unpack(">II", raw[16:24])
    if not (0 < width <= MAX_IMAGE_SIDE and 0 < height <= MAX_IMAGE_SIDE):
        raise CaseError("pa40_signature_invalid", 422)
    return raw


class Pa40Signatures:
    def __init__(self, database: Database):
        self.database = database

    def sign(
        self, principal: Principal, review_id: UUID, request: Pa40SignatureRequest
    ) -> Pa40Signature:
        if "Taxpayer" not in principal.roles:
            raise CaseError("role_not_permitted", 403)
        image = decode_signature_image(request.signature_image) if request.signature_image else None
        now = datetime.now(UTC)
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT result, expires_at FROM document_reviews "
                "WHERE review_id=%s AND taxpayer_id=%s",
                (review_id, principal.subject),
            ).fetchone()
            if not row:
                raise CaseError("document_review_required", 422)
            if row["expires_at"] <= now:
                raise CaseError("document_review_expired", 422)
            review = DocumentReview.model_validate(row["result"])
            if not review.pa40_draft or review.pa40_draft.refund_cents is None:
                raise CaseError("document_review_required", 422)
            digest = binding_digest(review, request.full_name, request.address)
            image_digest = sha256(image).hexdigest() if image else None
            signed_name = request.typed_name or request.full_name
            # The same signature on the same return is an idempotent retry, not a new event.
            signature_id = uuid5(
                review_id, f"{digest}:{request.method}:{image_digest or signed_name.casefold()}"
            )
            connection.execute(
                "INSERT INTO pa40_signatures (signature_id,review_id,taxpayer_id,method,"
                "signed_name,signature_image,image_sha256,binding_digest,declaration_version,"
                "actor,signed_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (signature_id) DO NOTHING",
                (
                    signature_id,
                    review_id,
                    principal.subject,
                    request.method,
                    signed_name,
                    image,
                    image_digest,
                    digest,
                    DECLARATION_VERSION,
                    f"taxpayer:{principal.subject}",
                    now,
                ),
            )
            saved = connection.execute(
                "SELECT signature_id,review_id,method,signed_name,signed_at,declaration_version "
                "FROM pa40_signatures WHERE signature_id=%s",
                (signature_id,),
            ).fetchone()
        return Pa40Signature.model_validate(saved)


def require_signature(connection, review_id: UUID, taxpayer_id, review, full_name, address):
    # Fail closed: a signature must cover exactly the return and entries being filed.
    signed = connection.execute(
        "SELECT 1 FROM pa40_signatures WHERE review_id=%s AND taxpayer_id=%s AND binding_digest=%s",
        (review_id, taxpayer_id, binding_digest(review, full_name, address)),
    ).fetchone()
    if not signed:
        raise CaseError("pa40_signature_required", 422)
