"""Acquire only rights-qualified IRS PA 2023 XLSX within a shared hard body budget."""

import argparse
import hashlib
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.request import Request, build_opener

from ml.components.public_tax_eda.profile import validate_xlsx
from ml.data_sources.inspect_bounded_sources import SameHostRedirect

CAP = 16 * 1024 * 1024
IRS_URL = "https://www.irs.gov/pub/irs-soi/23zp39pa.xlsx"
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class Budget:
    def __init__(self, remaining=CAP):
        self.remaining, self.transferred = remaining, 0

    def read(self, response, size):
        if not 0 < size <= self.remaining:
            raise ValueError("Combined hard body budget exhausted")
        block = response.read(size)
        self.remaining -= len(block)
        self.transferred += len(block)
        return block


def acquire(url, directory: Path, budget: Budget, *, opener=None):
    if url != IRS_URL:
        raise ValueError("Source is not rights-qualified/admitted for body acquisition")
    if any(directory.glob("raw/*")) or (directory / "acquisition.json").exists():
        raise FileExistsError("An existing acquisition must not be overwritten/refetched")
    opener = opener or build_opener(SameHostRedirect())
    request = Request(
        url,
        headers={
            "Accept-Encoding": "identity",
            "User-Agent": "Filewize-public-tax-EDA/1.0",
        },
    )
    started = time.monotonic()
    with opener.open(request, timeout=30) as response:
        if response.status != 200 or response.geturl() != url:
            raise ValueError("Unexpected status/location; body not admitted")
        if response.headers.get("Content-Encoding", "identity") != "identity":
            raise ValueError("Encoded response; byte accounting not admitted")
        if response.headers.get_content_type() != MIME:
            raise ValueError("Expected XLSX media type")
        length = response.headers.get("Content-Length", "")
        if not length.isascii() or not length.isdecimal() or not 0 < int(length) < budget.remaining:
            raise ValueError("Missing/oversized length; body not requested")
        parts, count = [], 0
        while count < int(length):
            if time.monotonic() - started > 120:
                raise TimeoutError("Acquisition wall-clock limit exceeded")
            block = budget.read(response, min(65536, int(length) - count))
            if not block:
                raise ValueError("Truncated workbook response")
            parts.append(block)
            count += len(block)
        if budget.read(response, 1):
            raise ValueError("Body exceeds declared length")
        payload = b"".join(parts)
        checked = validate_xlsx(payload)
        manifest = {
            "schema_version": "1",
            "source_id": "irs-pa-2023-zip",
            "url": url,
            "retrieved_at": datetime.now(UTC).isoformat(),
            "publisher": "Internal Revenue Service, Statistics of Income",
            "rights_basis": (
                "IRS federal-employee content reuse notice; credit requested; no endorsement"
            ),
            "rights_url": "https://www.irs.gov/about-irs/use-of-content-from-irsgov",
            "admission": "public_federal_aggregate_only",
            "training_or_model_selection": "not_authorized",
            "budget_bytes": CAP,
            "body_bytes_transferred": budget.transferred,
            "response_headers": {
                key: value
                for key, value in response.headers.items()
                if key.lower() in {"content-type", "content-length", "etag", "last-modified"}
            },
            **checked,
        }
    raw = directory / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    path = raw / f"irs-pa-2023-{checked['sha256']}.xlsx"
    with path.open("xb") as target:
        target.write(payload)
    with (directory / "acquisition.json").open("x", encoding="utf-8") as target:
        json.dump(manifest, target, indent=2, sort_keys=True)
        target.write("\n")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == checked["sha256"]
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(acquire(IRS_URL, args.output, Budget()), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
