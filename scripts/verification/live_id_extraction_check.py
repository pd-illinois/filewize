"""Aggregate-only live check of the ID extraction service on synthetic IDNet images.

Sends a small number of synthetic dev-subset images to the configured Document
Intelligence endpoint using identity-based access. Prints counts only; extracted
values are never printed or stored.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from filewize.id_extraction import (  # noqa: E402
    ALL_FIELDS,
    DocumentIntelligenceIdAnalyzer,
    ExpectedIdentity,
    extract_id_document,
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--folder",
        default="positive",
        choices=[
            "positive",
            "fraud1_copy_and_move",
            "fraud2_face_morphing",
            "fraud3_face_replacement",
            "fraud4_combined",
        ],
    )
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()

    endpoint = os.environ["FILEWIZE_DOCUMENT_INTELLIGENCE_ENDPOINT"].rstrip("/")
    folder = ROOT / "data" / "verification" / "dev_subset" / args.folder
    images = sorted(folder.glob("*.png"))[: args.limit]
    analyzer = DocumentIntelligenceIdAnalyzer(endpoint)
    # Placeholder expectation: only field presence/confidence is evaluated here.
    expected = ExpectedIdentity(
        first_name="Synthetic", last_name="Placeholder", date_of_birth=date(1990, 1, 1)
    )

    statuses: Counter[str] = Counter()
    doc_types: Counter[str] = Counter()
    recommendations: Counter[str] = Counter()
    present: Counter[str] = Counter()
    low_conf: Counter[str] = Counter()
    for path in images:
        result, _restricted = extract_id_document(
            content=path.read_bytes(),
            content_type="image/png",
            document_id=uuid4(),
            case_id=uuid4(),
            analyzer=analyzer,
            expected=expected,
            case_input_version="live-check",
        )
        statuses[result.status] += 1
        doc_types[result.document_type_detected] += 1
        recommendations[result.review_recommendation] += 1
        for name in ALL_FIELDS:
            field_result = result.fields.get(name)
            if field_result and field_result.present:
                present[name] += 1
            if field_result and field_result.low_confidence:
                low_conf[name] += 1

    print(f"images={len(images)} folder={args.folder}")
    print(f"status={dict(statuses)}")
    print(f"document_type={dict(doc_types)}")
    print(f"recommendation={dict(recommendations)}")
    print(f"field_present={dict(present)}")
    print(f"field_low_confidence={dict(low_conf)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
