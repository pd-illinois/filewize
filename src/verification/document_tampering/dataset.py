"""Split-file reader that enforces the held-out test split discipline."""

from __future__ import annotations

import csv
import hashlib
import random
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .schema import CLASS_NAMES

REQUIRED_COLUMNS = ("relative_path", "class", "family_id_sha256", "split")


@dataclass(frozen=True)
class SplitRow:
    relative_path: str
    class_name: str
    family_id: str
    split: str

    @property
    def label(self) -> int:
        return CLASS_NAMES.index(self.class_name)


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def read_split(
    split_csv: str | Path,
    splits: tuple[str, ...],
    *,
    limit_per_class: int | None = None,
    seed: int = 0,
    allow_test: bool = False,
) -> list[SplitRow]:
    """Read rows for the named splits. 'test' must be requested explicitly (evaluation only)."""
    if "test" in splits and not allow_test:
        raise PermissionError("the test split may only be read by the evaluation script")
    rows: list[SplitRow] = []
    with open(split_csv, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        missing = [c for c in REQUIRED_COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"split file is missing columns: {missing}")
        for record in reader:
            if record["split"] not in splits:
                continue
            if record["class"] not in CLASS_NAMES:
                raise ValueError(f"unknown class in split file: {record['class']}")
            rows.append(
                SplitRow(
                    record["relative_path"],
                    record["class"],
                    record["family_id_sha256"],
                    record["split"],
                )
            )
    if limit_per_class is not None:
        rng = random.Random(seed)
        grouped: dict[tuple[str, str], list[SplitRow]] = defaultdict(list)
        for row in rows:
            grouped[(row.split, row.class_name)].append(row)
        rows = []
        for key in sorted(grouped):
            group = sorted(grouped[key], key=lambda r: r.relative_path)
            rng.shuffle(group)
            rows.extend(group[:limit_per_class])
    return rows


def assert_family_disjoint(rows: list[SplitRow]) -> None:
    """A face family must never appear in more than one split."""
    seen: dict[str, str] = {}
    for row in rows:
        if seen.setdefault(row.family_id, row.split) != row.split:
            raise ValueError("a face family appears in more than one split")
