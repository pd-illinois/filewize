"""Acquire only IEEE-CIS training files using the user's Kaggle credentials."""

import argparse
import json
import shutil
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from ml.fraud_scoring.scripts.ieee_cis_common import (
    COMPETITION,
    REQUIRED_TRAIN_FILES,
    basic_statistics,
    default_raw_dir,
    validate_csv_header,
    validate_training_files,
)


def _kaggle_api():
    try:
        from kaggle.api.kaggle_api_extended import KaggleApi
    except ImportError as error:
        raise RuntimeError(
            "The Kaggle API client is missing; install the ieee-cis project extra."
        ) from error
    return KaggleApi()


def _archive_path(download_dir: Path, returned_path) -> Path:
    if isinstance(returned_path, (str, Path)):
        candidate = Path(returned_path)
        if candidate.is_file() and candidate.resolve().parent == download_dir.resolve():
            return candidate
    archives = tuple(download_dir.glob("*.zip"))
    if len(archives) != 1:
        raise ValueError("Kaggle did not produce exactly one competition archive")
    return archives[0]


def _extract_training_files(archive_path: Path, staging_dir: Path) -> None:
    with zipfile.ZipFile(archive_path) as archive:
        members = {}
        for info in archive.infolist():
            if info.filename in REQUIRED_TRAIN_FILES:
                if info.filename in members or info.is_dir() or info.flag_bits & 1:
                    raise ValueError("Invalid or duplicate IEEE-CIS training archive member")
                members[info.filename] = info
        missing = REQUIRED_TRAIN_FILES.keys() - members.keys()
        if missing:
            raise ValueError(
                f"Kaggle archive is missing required training files: {', '.join(sorted(missing))}"
            )
        for filename, required in REQUIRED_TRAIN_FILES.items():
            with archive.open(members[filename]) as source:
                target = staging_dir / filename
                with target.open("xb") as destination:
                    shutil.copyfileobj(source, destination, length=1024 * 1024)
            validate_csv_header(staging_dir / filename, required)


def acquire_training_files(
    data_dir: Path,
    *,
    download: bool,
    competition_rules_accepted: bool,
    api_factory=None,
) -> dict[str, Path]:
    existing = {}
    missing = []
    for filename, required in REQUIRED_TRAIN_FILES.items():
        path = data_dir / filename
        if path.exists():
            validate_csv_header(path, required)
            existing[filename] = path
        else:
            missing.append(filename)

    if not missing:
        validate_training_files(data_dir)
        return existing
    if not download:
        raise FileNotFoundError(
            f"Required files are missing: {', '.join(missing)}. "
            "After accepting the Kaggle competition rules, rerun with "
            "--download --accept-competition-rules."
        )
    if not competition_rules_accepted:
        raise ValueError(
            "Accept the competition rules on Kaggle first, then pass "
            "--accept-competition-rules to confirm."
        )

    api = (api_factory or _kaggle_api)()
    api.authenticate()
    data_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ieee-cis-") as temporary:
        temporary_dir = Path(temporary)
        returned_path = api.competition_download_files(
            COMPETITION, path=str(temporary_dir), quiet=True
        )
        archive_path = _archive_path(temporary_dir, returned_path)
        staging_dir = temporary_dir / "training"
        staging_dir.mkdir()
        _extract_training_files(archive_path, staging_dir)
        for filename in missing:
            target = data_dir / filename
            with (staging_dir / filename).open("rb") as source, target.open("xb") as destination:
                shutil.copyfileobj(source, destination, length=1024 * 1024)

    validate_training_files(data_dir)
    return {filename: data_dir / filename for filename in REQUIRED_TRAIN_FILES}


def main(argv=None, *, api_factory=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=default_raw_dir())
    parser.add_argument(
        "--download",
        action="store_true",
        help="download missing training files (requires explicit rules confirmation)",
    )
    parser.add_argument(
        "--accept-competition-rules",
        action="store_true",
        help="confirm you already accepted the IEEE-CIS competition rules on Kaggle",
    )
    args = parser.parse_args(argv)
    try:
        files = acquire_training_files(
            args.data_dir,
            download=args.download,
            competition_rules_accepted=args.accept_competition_rules,
            api_factory=api_factory,
        )
        print(
            json.dumps(
                {
                    "files": {
                        filename: {"bytes": path.stat().st_size}
                        for filename, path in files.items()
                    },
                    "statistics": basic_statistics(args.data_dir),
                },
                indent=2,
                sort_keys=True,
            )
        )
    except (FileNotFoundError, OSError, RuntimeError, ValueError, zipfile.BadZipFile) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
