import csv
import hashlib
import io
import json

import pytest

from ml.components.irs_profile.profile import FIELDS, KEY, profile_file, write_profile


def snapshot(tmp_path, *, change=None):
    rows = []
    for zipcode, count in (("00000", "20"), ("01234", "100"), ("99999", "50")):
        for band in range(1, 7):
            rows.append(["AL", zipcode, str(band), count, "200", "10", "50", "5", "25"])
    if change:
        change(rows)
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(KEY + FIELDS)
    writer.writerows(rows)
    payload = stream.getvalue().encode()
    path = tmp_path / "input.csv"
    path.write_bytes(payload)
    return path, hashlib.sha256(payload).hexdigest()


def test_state_totals_never_double_count_ordinary_or_other_zip_groups(tmp_path):
    path, checksum = snapshot(tmp_path)
    result = profile_file(path, checksum)
    assert result["rows"] == 18
    assert result["state_zip_groups_including_special_codes"] == 3
    assert result["special_zip_row_counts"] == {"00000": 6, "99999": 6}
    assert result["published_returns_summed_over_state_totals"] == "120"
    assert result["money_unit"].startswith("thousands")


def test_mutated_snapshot_rejected_before_outputs(tmp_path):
    path, checksum = snapshot(tmp_path)
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="checksum"):
        write_profile(path, checksum, tmp_path / "output", "environment:1")
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda rows: rows.append(rows[0]), "Duplicate aggregate key"),
        (lambda rows: rows.pop(0), "Incomplete state-total"),
        (lambda rows: rows[0].__setitem__(3, "*"), "Incomplete state-total"),
        (lambda rows: rows[0].__setitem__(3, "NaN"), "Nonfinite"),
        (lambda rows: rows[0].__setitem__(1, "1234"), "Invalid ZIP"),
    ],
)
def test_invalid_or_incomplete_aggregate_inputs_fail_explicitly(tmp_path, change, error):
    path, checksum = snapshot(tmp_path, change=change)
    with pytest.raises(ValueError, match=error):
        profile_file(path, checksum)


def test_explicit_suppression_is_preserved_not_imputed(tmp_path):
    path, checksum = snapshot(tmp_path, change=lambda rows: rows[6].__setitem__(3, "*"))
    result = profile_file(path, checksum)
    assert result["recognized_marker_cells_by_column"] == {"N1": {"*": 1}}
    assert result["selected_nonnumeric_cells"] == {"N1": {"*": 1}}
    assert result["published_returns_summed_over_state_totals"] == "120"


def test_outputs_are_deterministic_checksummed_and_never_overwritten(tmp_path):
    path, checksum = snapshot(tmp_path)
    first, second = tmp_path / "first", tmp_path / "second"
    a = write_profile(path, checksum, first, "environment:1")
    b = write_profile(path, checksum, second, "environment:1")
    assert a == b
    assert (first / "profile.json").read_bytes() == (second / "profile.json").read_bytes()
    assert a["profile_sha256"] == hashlib.sha256((first / "profile.json").read_bytes()).hexdigest()
    assert json.loads((first / "lineage.json").read_text())["input_sha256"] == checksum
    with pytest.raises(FileExistsError):
        write_profile(path, checksum, first, "environment:1")
