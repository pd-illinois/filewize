import csv
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from inspect_idnet_dataset import inspect_dataset
from prepare_idnet_dataset import CLASSES, prepare_subset
from split_idnet_dataset import (
    assign_face_disjoint,
    assign_split,
    build_split,
    face_links,
    validate_assignment,
    validate_face_isolation,
)


def _rows(count: int) -> list[dict[str, str]]:
    return [
        {
            "relative_path": f"{c}/{i}.png",
            "class": c,
            "family_id_sha256": f"fam{i}",
            "sha256": f"{c}{i}",
        }
        for i in range(count)
        for c in CLASSES
    ]


def test_split_keeps_families_together_and_is_deterministic(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.csv"
    rows = _rows(300)
    with manifest.open("w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    first = build_split(manifest, tmp_path / "a.csv")
    second = build_split(manifest, tmp_path / "b.csv")
    assert first == second
    assert first["leakage"] is False
    assert sum(first["families_per_split"].values()) == 300
    assert all(first["families_per_split"][name] > 0 for name in ("train", "validation", "test"))
    assert (tmp_path / "a.csv").read_text() == (tmp_path / "b.csv").read_text()
    with pytest.raises(FileExistsError):
        build_split(manifest, tmp_path / "a.csv")


def test_validation_rejects_leakage_and_bad_ratios() -> None:
    rows = [dict(r, split="train") for r in _rows(2)]
    rows[0]["split"] = "test"  # same family, different split
    with pytest.raises(ValueError, match="family"):
        validate_assignment(rows)
    shared = [
        {
            "relative_path": "a",
            "class": "positive",
            "family_id_sha256": "f1",
            "sha256": "x",
            "split": "train",
        },
        {
            "relative_path": "b",
            "class": "positive",
            "family_id_sha256": "f2",
            "sha256": "x",
            "split": "test",
        },
    ]
    with pytest.raises(ValueError, match="content"):
        validate_assignment(shared)
    with pytest.raises(ValueError):
        assign_split("f", (0.5, 0.5, 0.5), "s")


def test_face_disjoint_holdout_has_no_shared_face_across_splits() -> None:
    families = {f"f{i}" for i in range(60)}
    links: dict[str, set[str]] = {f: set() for f in families}
    for i in range(59):  # a chain links neighbours, so some families must be excluded
        links[f"f{i}"].add(f"f{i + 1}")
        links[f"f{i + 1}"].add(f"f{i}")
    assignment = assign_face_disjoint(links, holdout=5, salt="s")
    counts = Counter(assignment.values())
    assert counts["test"] == 5 and counts["validation"] == 5
    assert counts["excluded"] > 0 and counts["train"] > 0
    assert validate_face_isolation(assignment, links) == 0
    assert assignment == assign_face_disjoint(links, holdout=5, salt="s")
    bad = dict(assignment)
    held = next(f for f, s in bad.items() if s == "test")
    neighbour = next(iter(links[held]))
    bad[neighbour] = "train"
    with pytest.raises(ValueError, match="face"):
        validate_face_isolation(bad, links)
    with pytest.raises(ValueError):
        assign_face_disjoint(links, holdout=30, salt="s")


def test_face_links_use_donor_and_shared_primary_faces(tmp_path: Path) -> None:
    def stem(n: int) -> str:
        return f"generated.photos_{n:07d}"

    annotations = tmp_path
    originals = {f"{stem(n)}.png": {} for n in (1, 2, 3)}
    originals["generated.photos_0000001_x.png"] = {}  # shares family 1's primary face
    (annotations / "WV_original_annotation.json").write_text(json.dumps(originals))
    morph = {f"{stem(3)}.png": {"overlayface": f"photos_v3_{2:07d}"}}
    (annotations / "WV_facemorph_annotation.json").write_text(json.dumps(morph))
    (annotations / "WV_facereplacement_annotation.json").write_text(json.dumps({}))
    ids = {hashlib.sha256(k.removesuffix(".png").encode()).hexdigest() for k in originals}
    links = face_links(annotations, ids)
    h = {n: hashlib.sha256(stem(n).encode()).hexdigest() for n in (1, 2, 3)}
    assert h[2] in links[h[3]] and h[3] in links[h[2]]
    assert not links[h[1]] - {hashlib.sha256(b"generated.photos_0000001_x").hexdigest()}


def test_subset_can_be_restricted_to_a_split(tmp_path: Path) -> None:
    root = tmp_path / "dataset"
    manifest = tmp_path / "manifest.csv"
    split = tmp_path / "split.csv"
    rows, split_rows = [], []
    for fam, name in (("a", "train"), ("b", "test")):
        for class_name in CLASSES:
            path = root / class_name / f"{fam}.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"{fam}{class_name}".encode())
            row = {
                "relative_path": f"{class_name}/{fam}.png",
                "class": class_name,
                "family_id_sha256": fam,
                "size_bytes": str(path.stat().st_size),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
            rows.append(row)
            split_rows.append({"family_id_sha256": fam, "split": name})
    for target, data in ((manifest, rows), (split, split_rows)):
        with target.open("w", newline="", encoding="utf-8") as out:
            writer = csv.DictWriter(out, fieldnames=list(data[0]))
            writer.writeheader()
            writer.writerows(data)
    result = prepare_subset(root, manifest, tmp_path / "out", 1, split, "train")
    assert result == {"families": 1, "images": len(CLASSES)}
    with (tmp_path / "out" / "manifest.csv").open(newline="", encoding="utf-8") as source:
        assert {r["family_id_sha256"] for r in csv.DictReader(source)} == {"a"}
    with pytest.raises(ValueError, match="Not enough"):
        prepare_subset(root, manifest, tmp_path / "out2", 2, split, "train")


def test_inspection_is_aggregate_only_and_subset_preserves_families(tmp_path: Path) -> None:
    root = tmp_path / "dataset"
    family = "synthetic-private-filename"
    for class_name in CLASSES:
        class_dir = root / class_name
        class_dir.mkdir(parents=True)
        (class_dir / f"{family}.png").write_bytes(class_name.encode())

    metadata_dir = root / "meta" / "basic"
    metadata_dir.mkdir(parents=True)
    (metadata_dir / "record.json").write_text(
        json.dumps({"class": "A", "name": "synthetic-identity-value"}),
        encoding="utf-8",
    )

    manifest = tmp_path / "manifest.csv"
    summary = inspect_dataset(root, manifest)
    safe_output = json.dumps(summary)
    assert summary["image_count"] == len(CLASSES)
    assert summary["shared_filename_stem_families"] == 1
    assert "synthetic-identity-value" not in safe_output
    assert family not in safe_output

    subset = tmp_path / "subset"
    result = prepare_subset(root, manifest, subset, family_count=1)
    assert result == {"families": 1, "images": len(CLASSES)}
    with (subset / "manifest.csv").open(newline="", encoding="utf-8") as source:
        rows = list(csv.DictReader(source))
    assert {row["class"] for row in rows} == set(CLASSES)
    assert all(family not in row["relative_path"] for row in rows)
