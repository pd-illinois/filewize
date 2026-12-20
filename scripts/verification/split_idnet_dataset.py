"""Assign IDNet families to train/validation/test and validate there is no leakage.

Every image that shares a filename stem (the original and its manipulated variants)
belongs to one family; a family is never divided across splits. Assignment is a pure
function of a salted hash of the family identifier, so it is reproducible and does not
depend on file order. The split is a development convention, not an approved benchmark.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

SPLITS = ("train", "validation", "test")
EXCLUDED = "excluded"
DEFAULT_RATIOS = (0.70, 0.15, 0.15)
DEFAULT_SALT = "filewize-verification-idnet-v1"
FACE_TOKEN = re.compile(r"\d{7}")
DONOR_FILES = (
    ("WV_facemorph_annotation.json", "overlayface"),
    ("WV_facereplacement_annotation.json", "newface"),
)
REQUIRED_COLUMNS = {"relative_path", "class", "family_id_sha256", "sha256"}
OUTPUT_FIELDS = ("relative_path", "class", "family_id_sha256", "sha256", "split")


def assign_split(family_id: str, ratios: tuple[float, ...], salt: str) -> str:
    if len(ratios) != len(SPLITS) or any(r <= 0 for r in ratios) or abs(sum(ratios) - 1) > 1e-9:
        raise ValueError("ratios must be three positive values summing to 1")
    digest = hashlib.sha256(f"{salt}:{family_id}".encode()).digest()
    point = int.from_bytes(digest[:8], "big") / 2**64
    cumulative = 0.0
    for name, ratio in zip(SPLITS, ratios, strict=True):
        cumulative += ratio
        if point < cumulative:
            return name
    return SPLITS[-1]


def _family_id(stem: str) -> str:
    return hashlib.sha256(stem.encode("utf-8")).hexdigest()


def _primary_face(stem: str) -> str | None:
    match = FACE_TOKEN.search(stem)
    return match.group(0) if match else None


def face_links(annotation_dir: Path, families: set[str]) -> dict[str, set[str]]:
    """Undirected family links created by a shared or donated synthetic face.

    The first seven-digit token of a filename stem is the family's primary face. A
    morph or replacement variant embeds a donor face whose token matches the primary
    face of another family; families sharing a primary face are also linked. Only
    identifiers are used, never metadata values.
    """
    with (annotation_dir / "WV_original_annotation.json").open(encoding="utf-8") as source:
        originals = json.load(source)
    by_face: dict[str, set[str]] = defaultdict(set)
    for key in originals:
        stem = key.removesuffix(".png")
        face = _primary_face(stem)
        if face and _family_id(stem) in families:
            by_face[face].add(_family_id(stem))

    links: dict[str, set[str]] = {family: set() for family in families}
    for members in by_face.values():
        for family in members:
            links[family] |= members - {family}
    for file_name, donor_key in DONOR_FILES:
        with (annotation_dir / file_name).open(encoding="utf-8") as source:
            records = json.load(source)
        for key, record in records.items():
            family = _family_id(key.removesuffix(".png"))
            donor = _primary_face(str(record.get(donor_key, "")))
            if family not in families or donor is None:
                continue
            for other in by_face.get(donor, ()):
                if other != family:
                    links[family].add(other)
                    links[other].add(family)
    return links


def assign_face_disjoint(links: dict[str, set[str]], holdout: int, salt: str) -> dict[str, str]:
    """Pick `holdout` test and validation families, then exclude every family linked to them.

    Train, validation and test then share no family and no synthetic face. Linked
    families are marked `excluded` rather than placed in train.
    """
    if holdout < 1 or 2 * holdout >= len(links):
        raise ValueError("holdout must be positive and leave families for training")
    order = sorted(links, key=lambda f: hashlib.sha256(f"{salt}:holdout:{f}".encode()).hexdigest())
    assignment: dict[str, str] = {}
    blocked: set[str] = set()

    def take(name: str) -> None:
        chosen = 0
        for family in order:
            if chosen == holdout:
                break
            if family in assignment or family in blocked:
                continue
            assignment[family] = name
            blocked.update(links[family])
            chosen += 1
        if chosen < holdout:
            raise ValueError("Not enough unlinked families for the requested holdout")

    take("test")
    take("validation")
    for family in links:
        if family not in assignment:
            assignment[family] = EXCLUDED if family in blocked else "train"
    return assignment


def validate_face_isolation(assignment: dict[str, str], links: dict[str, set[str]]) -> int:
    """Fail if any linked pair of families sits in two different non-excluded splits."""
    crossings = sum(
        1
        for family, neighbours in links.items()
        for other in neighbours
        if EXCLUDED not in (assignment[family], assignment[other])
        and assignment[family] != assignment[other]
    )
    if crossings:
        raise ValueError("Leakage: a synthetic face is shared across splits")
    return crossings


def validate_assignment(rows: list[dict[str, str]]) -> dict[str, object]:
    """Fail on any leakage: a family or a content hash present in more than one split."""
    family_splits: dict[str, set[str]] = defaultdict(set)
    hash_splits: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        family_splits[row["family_id_sha256"]].add(row["split"])
        hash_splits[row["sha256"]].add(row["split"])
    if any(len(s) > 1 for s in family_splits.values()):
        raise ValueError("Leakage: a family appears in more than one split")
    if any(len(s) > 1 for s in hash_splits.values()):
        raise ValueError("Leakage: identical image content appears in more than one split")
    if any(row["split"] not in (*SPLITS, EXCLUDED) for row in rows):
        raise ValueError("Unknown split name")

    per_split = Counter(row["split"] for row in rows)
    per_split_class = Counter((row["split"], row["class"]) for row in rows)
    families_per_split = Counter(next(iter(s)) for s in family_splits.values())
    hash_counts = Counter(row["sha256"] for row in rows)
    return {
        "images": len(rows),
        "families": len(family_splits),
        "images_per_split": {name: per_split[name] for name in (*SPLITS, EXCLUDED)},
        "families_per_split": {name: families_per_split[name] for name in (*SPLITS, EXCLUDED)},
        "images_per_split_class": {
            f"{split}/{cls}": count for (split, cls), count in sorted(per_split_class.items())
        },
        "content_hashes_shared_by_multiple_images": sum(1 for c in hash_counts.values() if c > 1),
        "leakage": False,
    }


def build_split(
    manifest_path: Path,
    output_path: Path,
    ratios: tuple[float, ...] = DEFAULT_RATIOS,
    salt: str = DEFAULT_SALT,
    annotation_dir: Path | None = None,
    holdout: int | None = None,
) -> dict[str, object]:
    if output_path.exists():
        raise FileExistsError(f"Refusing to overwrite {output_path}")
    with manifest_path.open(newline="", encoding="utf-8") as source:
        reader = csv.DictReader(source)
        if not reader.fieldnames or not REQUIRED_COLUMNS.issubset(reader.fieldnames):
            raise ValueError("Manifest is missing required columns")
        rows = [dict(row) for row in reader]
    if holdout is None:
        for row in rows:
            row["split"] = assign_split(row["family_id_sha256"], ratios, salt)
        face_summary: dict[str, object] = {"face_disjoint": False}
    else:
        if annotation_dir is None:
            raise ValueError("annotation_dir is required for a face-disjoint holdout")
        families = {row["family_id_sha256"] for row in rows}
        links = face_links(annotation_dir, families)
        assignment = assign_face_disjoint(links, holdout, salt)
        face_crossings = validate_face_isolation(assignment, links)
        for row in rows:
            row["split"] = assignment[row["family_id_sha256"]]
        face_summary = {
            "face_disjoint": True,
            "holdout_families_each": holdout,
            "face_links": sum(len(v) for v in links.values()) // 2,
            "face_crossings_between_splits": face_crossings,
        }
    summary = validate_assignment(rows)
    summary.update(face_summary)
    summary["ratios"] = list(ratios) if holdout is None else None
    summary["salt"] = salt
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=OUTPUT_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(sorted(rows, key=lambda r: r["relative_path"]))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=Path("data/verification/manifest.csv"))
    parser.add_argument("--output", type=Path, default=Path("data/verification/split.csv"))
    parser.add_argument("--salt", default=DEFAULT_SALT)
    parser.add_argument(
        "--face-disjoint-holdout",
        type=int,
        metavar="N",
        help="Hold out N test and N validation families and exclude all families sharing a face.",
    )
    parser.add_argument(
        "--annotations",
        type=Path,
        default=Path("ml/id_verification/pa/pennsylvania_dl/meta/detailed_with_fraud_info"),
    )
    args = parser.parse_args()
    summary = build_split(
        args.manifest,
        args.output,
        salt=args.salt,
        annotation_dir=args.annotations,
        holdout=args.face_disjoint_holdout,
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
