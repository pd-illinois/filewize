"""Create a deterministic, family-grouped local development subset."""

from __future__ import annotations

import argparse
import csv
import hashlib
import shutil
from collections import defaultdict
from pathlib import Path

CLASSES = (
    "positive",
    "fraud1_copy_and_move",
    "fraud2_face_morphing",
    "fraud3_face_replacement",
    "fraud4_combined",
)
MANIFEST_FIELDS = (
    "relative_path",
    "class",
    "family_id_sha256",
    "size_bytes",
    "sha256",
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _split_members(split_path: Path, split_name: str) -> set[str]:
    with split_path.open(newline="", encoding="utf-8") as source:
        return {
            row["family_id_sha256"] for row in csv.DictReader(source) if row["split"] == split_name
        }


def prepare_subset(
    root: Path,
    manifest_path: Path,
    output_dir: Path,
    family_count: int,
    split_path: Path | None = None,
    split_name: str = "train",
) -> dict[str, int]:
    root = root.resolve(strict=True)
    manifest_path = manifest_path.resolve(strict=True)
    output_dir = output_dir.resolve()
    if family_count < 1:
        raise ValueError("family_count must be positive")
    if output_dir.exists():
        raise FileExistsError(f"Refusing to overwrite existing output directory: {output_dir}")
    allowed = _split_members(split_path, split_name) if split_path else None

    families: dict[str, list[dict[str, str]]] = defaultdict(list)
    with manifest_path.open(newline="", encoding="utf-8") as source:
        reader = csv.DictReader(source)
        if not reader.fieldnames or not set(MANIFEST_FIELDS).issubset(reader.fieldnames):
            raise ValueError("Manifest is missing required columns")
        for row in reader:
            if row["class"] not in CLASSES:
                raise ValueError("Manifest contains an unexpected class")
            families[row["family_id_sha256"]].append(row)

    eligible = [
        family_id
        for family_id, rows in families.items()
        if len(rows) == len(CLASSES)
        and {row["class"] for row in rows} == set(CLASSES)
        and (allowed is None or family_id in allowed)
    ]
    if len(eligible) < family_count:
        raise ValueError("Not enough complete five-class families in the manifest")
    selected = sorted(eligible)[:family_count]

    output_rows = []
    seen_sources = set()
    for family_id in selected:
        for row in sorted(families[family_id], key=lambda item: item["class"]):
            relative = Path(row["relative_path"])
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("Manifest contains an unsafe relative path")
            source_path = (root / relative).resolve(strict=True)
            if not source_path.is_relative_to(root):
                raise ValueError("Manifest path escapes the dataset root")
            if relative.as_posix().split("/", 1)[0] != row["class"]:
                raise ValueError("Manifest class does not match the file path")
            if str(source_path) in seen_sources:
                raise ValueError("Manifest contains a duplicate source path")
            seen_sources.add(str(source_path))
            if source_path.stat().st_size != int(row["size_bytes"]):
                raise ValueError(f"Source size no longer matches manifest for class {row['class']}")
            if _sha256_file(source_path) != row["sha256"]:
                raise ValueError(f"Source hash no longer matches manifest for class {row['class']}")

            subset_name = f"{family_id[:16]}_{row['class']}.png"
            destination = output_dir / row["class"] / subset_name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path, destination)
            output_rows.append(
                {
                    "relative_path": destination.relative_to(output_dir).as_posix(),
                    "class": row["class"],
                    "family_id_sha256": family_id,
                    "size_bytes": row["size_bytes"],
                    "sha256": row["sha256"],
                }
            )

    with (output_dir / "manifest.csv").open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=MANIFEST_FIELDS)
        writer.writeheader()
        writer.writerows(sorted(output_rows, key=lambda row: row["relative_path"]))

    return {"families": len(selected), "images": len(output_rows)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("ml/id_verification/pa/pennsylvania_dl"))
    parser.add_argument("--manifest", type=Path, default=Path("data/verification/manifest.csv"))
    parser.add_argument("--output", type=Path, default=Path("data/verification/dev_subset"))
    parser.add_argument("--families", type=int, default=20)
    parser.add_argument(
        "--split-file",
        type=Path,
        default=Path("data/verification/split.csv"),
        help="Split assignment; the subset is drawn only from --split-name families.",
    )
    parser.add_argument("--split-name", default="train")
    args = parser.parse_args()
    result = prepare_subset(
        args.root, args.manifest, args.output, args.families, args.split_file, args.split_name
    )
    print(f"Created {result['images']} images across {result['families']} families.")


if __name__ == "__main__":
    main()
