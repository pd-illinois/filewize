"""Upload the admitted synthetic IDNet images to the approved protected storage.

Uses Microsoft Entra authentication only (no keys or SAS). Each blob records its
manifest SHA-256 as metadata, uploads are resumable (matching blobs are skipped),
and the run ends with a size and count verification. Prints aggregates only.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from azure.core.exceptions import ResourceNotFoundError
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient, ContentSettings

DEFAULT_ACCOUNT = os.environ.get("ML_STORAGE_NAME", "")
DEFAULT_CONTAINER = "admitted-raw"
DEFAULT_PREFIX = "idnet/zenodo-13855052-pa"


def _upload(container, path: Path, blob_name: str, sha256: str, size: int) -> str:
    blob = container.get_blob_client(blob_name)
    try:
        props = blob.get_blob_properties()
        if props.size == size and (props.metadata or {}).get("sha256") == sha256:
            return "skipped"
    except ResourceNotFoundError:
        pass
    with path.open("rb") as data:
        blob.upload_blob(
            data,
            overwrite=True,
            metadata={"sha256": sha256},
            content_settings=ContentSettings(content_type="image/png"),
            max_concurrency=2,
        )
    return "uploaded"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("ml/id_verification/pa/pennsylvania_dl"))
    parser.add_argument("--manifest", type=Path, default=Path("data/verification/manifest.csv"))
    parser.add_argument("--split", type=Path, default=Path("data/verification/split.csv"))
    parser.add_argument("--account", default=DEFAULT_ACCOUNT, required=not DEFAULT_ACCOUNT,
                        help="ML storage account (defaults to $ML_STORAGE_NAME)")
    parser.add_argument("--container", default=DEFAULT_CONTAINER)
    parser.add_argument("--prefix", default=DEFAULT_PREFIX)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--limit", type=int, default=None, help="Upload only the first N images.")
    args = parser.parse_args()

    root = args.root.resolve(strict=True)
    with args.manifest.open(newline="", encoding="utf-8") as source:
        rows = list(csv.DictReader(source))
    if args.limit:
        rows = rows[: args.limit]

    service = BlobServiceClient(
        f"https://{args.account}.blob.core.windows.net", credential=DefaultAzureCredential()
    )
    container = service.get_container_client(args.container)

    jobs = []
    for row in rows:
        path = (root / row["relative_path"]).resolve(strict=True)
        if root not in path.parents:
            raise ValueError("Manifest path escapes the dataset root")
        jobs.append(
            (
                path,
                f"{args.prefix}/images/{row['relative_path']}",
                row["sha256"],
                int(row["size_bytes"]),
            )
        )

    counts = {"uploaded": 0, "skipped": 0}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(_upload, container, *job) for job in jobs]
        for done, future in enumerate(futures, 1):
            counts[future.result()] += 1
            if done % 1000 == 0:
                print(f"progress={done}/{len(jobs)} {counts}", flush=True)

    for local in (args.manifest, args.split):
        container.get_blob_client(f"{args.prefix}/{local.name}").upload_blob(
            local.read_bytes(), overwrite=True
        )

    listed = {
        b.name: b.size for b in container.list_blobs(name_starts_with=f"{args.prefix}/images/")
    }
    expected = {name: size for _path, name, _sha, size in jobs}
    mismatched = sum(1 for name, size in expected.items() if listed.get(name) != size)
    print(
        json.dumps(
            {
                "images": len(jobs),
                **counts,
                "verified_missing_or_size_mismatch": mismatched,
                "account": args.account,
                "container": args.container,
                "prefix": args.prefix,
            },
            indent=2,
        )
    )
    return 1 if mismatched else 0


if __name__ == "__main__":
    sys.exit(main())
