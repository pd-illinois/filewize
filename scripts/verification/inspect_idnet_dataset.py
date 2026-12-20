"""Inventory the local IDNet shard without emitting identity-field values."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import Counter
from pathlib import Path

CLASSES = (
    "positive",
    "fraud1_copy_and_move",
    "fraud2_face_morphing",
    "fraud3_face_replacement",
    "fraud4_combined",
)
IDENTITY_FIELDS = {
    "address",
    "birthday",
    "license_number",
    "name",
}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _metadata_records(value):
    if not isinstance(value, dict):
        return
    if "class" in value:
        yield value
        return
    for child in value.values():
        if isinstance(child, dict) and "class" in child:
            yield child


def inspect_dataset(root: Path, manifest_path: Path | None = None) -> dict:
    root = root.resolve(strict=True)
    image_paths = []
    class_counts = Counter()
    class_stems: dict[str, set[str]] = {name: set() for name in CLASSES}
    for class_name in CLASSES:
        class_root = root / class_name
        if not class_root.is_dir():
            continue
        for path in class_root.rglob("*"):
            if path.is_file() and path.suffix.lower() == ".png":
                image_paths.append(path)
                class_counts[class_name] += 1
                class_stems[class_name].add(path.stem)

    shared_stems = (
        set.intersection(*(stems for stems in class_stems.values() if stems))
        if all(class_stems[name] for name in CLASSES)
        else set()
    )

    metadata_files = sorted((root / "meta").rglob("*.json"))
    metadata_shapes = Counter()
    metadata_records = 0
    metadata_class_values = Counter()
    metadata_class_field_types = Counter()
    metadata_identity_field_records = 0
    malformed_metadata = 0
    for path in metadata_files:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            malformed_metadata += 1
            continue
        if not isinstance(value, dict):
            metadata_shapes["non_object"] += 1
            continue
        records = list(_metadata_records(value))
        if records:
            metadata_shapes["record_or_index"] += 1
        else:
            metadata_shapes["other_object"] += 1
        for record in records:
            metadata_records += 1
            if IDENTITY_FIELDS.intersection(record):
                metadata_identity_field_records += 1
            label = record.get("class")
            if isinstance(label, str) and label in {"A", "B", "C"}:
                metadata_class_values[label] += 1
            elif isinstance(label, str):
                metadata_class_field_types["other_string"] += 1
            else:
                metadata_class_field_types[type(label).__name__] += 1

    summary = {
        "image_count": len(image_paths),
        "image_bytes": sum(path.stat().st_size for path in image_paths),
        "images_by_class": dict(sorted(class_counts.items())),
        "shared_filename_stem_families": len(shared_stems),
        "metadata_file_count": len(metadata_files),
        "metadata_object_shapes": dict(sorted(metadata_shapes.items())),
        "metadata_record_count": metadata_records,
        "metadata_class_value_counts": dict(sorted(metadata_class_values.items())),
        "metadata_class_field_type_counts": dict(sorted(metadata_class_field_types.items())),
        "metadata_records_with_identity_fields": metadata_identity_field_records,
        "malformed_metadata_count": malformed_metadata,
        "image_sha256_manifest_written": False,
    }

    if manifest_path is not None:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        with manifest_path.open("w", newline="", encoding="utf-8") as output:
            writer = csv.DictWriter(
                output,
                fieldnames=(
                    "relative_path",
                    "class",
                    "family_id_sha256",
                    "size_bytes",
                    "sha256",
                ),
            )
            writer.writeheader()
            for path in sorted(image_paths):
                relative = path.relative_to(root).as_posix()
                class_name = relative.split("/", 1)[0]
                stem = path.stem
                writer.writerow(
                    {
                        "relative_path": relative,
                        "class": class_name,
                        "family_id_sha256": hashlib.sha256(stem.encode("utf-8")).hexdigest(),
                        "size_bytes": path.stat().st_size,
                        "sha256": _sha256_file(path),
                    }
                )
        summary["image_sha256_manifest_written"] = True
        summary["manifest_row_count"] = len(image_paths)

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path("ml/id_verification/pa/pennsylvania_dl"),
        help="Local extracted dataset root.",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        help="Optional CSV output; hashes every image and records relative paths.",
    )
    args = parser.parse_args()
    print(json.dumps(inspect_dataset(args.root, args.manifest), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
