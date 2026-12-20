"""Verify that a local IDNet ZIP contains exactly the images listed in the local manifest."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import zipfile
from pathlib import Path


def verify_archive(archive: Path, manifest_path: Path) -> dict[str, int]:
    with manifest_path.open(newline="", encoding="utf-8") as source:
        expected = {
            row["relative_path"]: (int(row["size_bytes"]), row["sha256"])
            for row in csv.DictReader(source)
        }
    matching = mismatching = unlisted = 0
    seen: set[str] = set()
    with zipfile.ZipFile(archive) as bundle:
        for info in bundle.infolist():
            if info.is_dir() or not info.filename.lower().endswith(".png"):
                continue
            relative = info.filename.split("/", 1)[-1]
            seen.add(relative)
            if relative not in expected:
                unlisted += 1
                continue
            digest = hashlib.sha256()
            with bundle.open(info) as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            if (info.file_size, digest.hexdigest()) == expected[relative]:
                matching += 1
            else:
                mismatching += 1
    return {
        "archive_png_matching_manifest": matching,
        "archive_png_mismatching": mismatching,
        "archive_png_not_in_manifest": unlisted,
        "manifest_entries_not_in_archive": len(set(expected) - seen),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=Path("data/pa.zip"))
    parser.add_argument("--manifest", type=Path, default=Path("data/verification/manifest.csv"))
    args = parser.parse_args()
    print(json.dumps(verify_archive(args.archive, args.manifest), indent=2))


if __name__ == "__main__":
    main()
