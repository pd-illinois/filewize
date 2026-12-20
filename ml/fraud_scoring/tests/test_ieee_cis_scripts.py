import csv
import os
import zipfile
from pathlib import Path

import pytest
from ml.fraud_scoring.scripts.download_ieee_cis import acquire_training_files
from ml.fraud_scoring.scripts.ieee_cis_common import (
    output_columns,
    validate_training_files,
)
from ml.fraud_scoring.scripts.prepare_ieee_cis import build_select_sql


def _write_csv(path: Path, header: tuple[str, ...], rows: tuple[tuple, ...] = ()):
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(header)
        writer.writerows(rows)


def _training_files(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    _write_csv(
        directory / "train_transaction.csv",
        ("TransactionID", "TransactionDT", "TransactionAmt", "isFraud", "DeviceType"),
        ((1, 10, 25.0, 0, "mobile"),),
    )
    _write_csv(
        directory / "train_identity.csv",
        ("TransactionID", "DeviceType", "DeviceInfo"),
        ((1, "mobile", "Synthetic Device"),),
    )


def test_training_file_validation_checks_both_files_and_target(tmp_path):
    _training_files(tmp_path)
    headers = validate_training_files(tmp_path)
    assert "isFraud" in headers["train_transaction.csv"]
    (tmp_path / "train_identity.csv").unlink()
    with pytest.raises(FileNotFoundError, match="train_identity.csv"):
        validate_training_files(tmp_path)


def test_partial_or_malformed_existing_download_is_not_overwritten(tmp_path):
    _training_files(tmp_path)
    transaction = tmp_path / "train_transaction.csv"
    before = transaction.read_bytes()
    (tmp_path / "train_identity.csv").unlink()
    with pytest.raises(FileNotFoundError):
        acquire_training_files(
            tmp_path,
            download=False,
            competition_rules_accepted=False,
            api_factory=lambda: pytest.fail("Kaggle must not be called without explicit download"),
        )
    assert transaction.read_bytes() == before


def test_existing_complete_dataset_skips_kaggle_api(tmp_path):
    _training_files(tmp_path)
    result = acquire_training_files(
        tmp_path,
        download=False,
        competition_rules_accepted=False,
        api_factory=lambda: pytest.fail("Existing files must not be downloaded again"),
    )
    assert set(result) == {"train_transaction.csv", "train_identity.csv"}


def test_download_requires_explicit_download_and_terms_acceptance(tmp_path):
    def factory():
        pytest.fail("Kaggle API must not be constructed")

    data_dir = tmp_path / "ieee-cis"
    with pytest.raises(FileNotFoundError, match="--download"):
        acquire_training_files(
            data_dir,
            download=False,
            competition_rules_accepted=True,
            api_factory=factory,
        )
    with pytest.raises(ValueError, match="competition rules"):
        acquire_training_files(
            data_dir,
            download=True,
            competition_rules_accepted=False,
            api_factory=factory,
        )
    assert not data_dir.exists()


def test_explicit_download_extracts_only_required_training_members(tmp_path):
    class FakeKaggleApi:
        def authenticate(self):
            self.authenticated = True

        def competition_download_files(self, competition, *, path, quiet):
            assert competition == "ieee-fraud-detection"
            assert quiet is True
            archive_path = Path(path) / f"{competition}.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr(
                    "train_transaction.csv",
                    "TransactionID,TransactionDT,TransactionAmt,isFraud\n1,10,25,0\n",
                )
                archive.writestr(
                    "train_identity.csv",
                    "TransactionID,DeviceType,DeviceInfo\n1,mobile,Synthetic Device\n",
                )
                archive.writestr("test_transaction.csv", "TransactionID\n2\n")
            return archive_path

    result = acquire_training_files(
        tmp_path / "ieee-cis",
        download=True,
        competition_rules_accepted=True,
        api_factory=FakeKaggleApi,
    )
    assert set(result) == {"train_transaction.csv", "train_identity.csv"}
    assert not (tmp_path / "ieee-cis" / "test_transaction.csv").exists()


def test_kaggle_archive_paths_cannot_substitute_for_required_members(tmp_path):
    class MalformedKaggleApi:
        def authenticate(self):
            pass

        def competition_download_files(self, competition, *, path, quiet):
            archive_path = Path(path) / f"{competition}.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr(
                    "../train_transaction.csv",
                    "TransactionID,TransactionDT,TransactionAmt,isFraud\n1,10,25,0\n",
                )
                archive.writestr(
                    "train_identity.csv",
                    "TransactionID,DeviceType,DeviceInfo\n1,mobile,Synthetic Device\n",
                )
            return archive_path

    with pytest.raises(ValueError, match="missing required training files"):
        acquire_training_files(
            tmp_path / "ieee-cis",
            download=True,
            competition_rules_accepted=True,
            api_factory=MalformedKaggleApi,
        )
    assert not (tmp_path / "ieee-cis" / "train_transaction.csv").exists()


def test_preparation_keeps_target_and_device_features_but_excludes_identifiers():
    transaction = (
        "TransactionID",
        "TransactionDT",
        "TransactionAmt",
        "isFraud",
        "card1",
        "addr1",
    )
    identity = ("TransactionID", "DeviceType", "DeviceInfo")
    selected, identity_selected, predictors = output_columns(transaction, identity)
    query, query_predictors, query_excluded = build_select_sql(transaction, identity)
    assert "TransactionID" not in selected
    assert "isFraud" in selected
    assert identity_selected == ("DeviceType", "DeviceInfo")
    assert "DeviceInfo" in query
    assert "LEFT JOIN" in query
    assert "TransactionID" not in query_predictors
    assert "isFraud" not in predictors
    assert query_excluded == ("TransactionID", "addr1", "card1")
    assert predictors == query_predictors


def test_feature_names_must_not_collide_across_joined_sources():
    transaction = ("TransactionID", "TransactionDT", "TransactionAmt", "isFraud", "DeviceInfo")
    identity = ("TransactionID", "DeviceInfo")
    with pytest.raises(ValueError, match="duplicate feature names"):
        output_columns(transaction, identity)


def test_postgres_preparation_preserves_unmatched_transactions_and_target(tmp_path):
    database_url = os.environ.get("FILEWIZE_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Run with `npm run test:postgres` to provide a disposable PostgreSQL database.")
    pa = pytest.importorskip("pyarrow")
    from ml.fraud_scoring.scripts.prepare_ieee_cis import prepare

    raw = tmp_path / "raw"
    raw.mkdir()
    _write_csv(
        raw / "train_transaction.csv",
        ("TransactionID", "TransactionDT", "TransactionAmt", "isFraud", "card1"),
        ((1, 10, 25.0, 0, 99), (2, 20, 50.0, 1, 100)),
    )
    _write_csv(
        raw / "train_identity.csv",
        ("TransactionID", "DeviceType", "DeviceInfo"),
        ((1, "mobile", "Synthetic Device"),),
    )
    output = tmp_path / "processed" / "benchmark.parquet"

    result = prepare(raw, output, database_url=database_url)

    assert result["rows"] == 2
    assert result["transactions_without_identity"] == 1
    import pyarrow.parquet as pq

    table = pq.read_table(output)
    rows = sorted(
        zip(
            table["isFraud"].to_pylist(),
            table["has_identity_record"].to_pylist(),
            strict=True,
        )
    )
    columns = set(table.column_names)
    assert table.schema.field("TransactionAmt").type == pa.float64()
    assert table.schema.field("TransactionDT").type == pa.float64()
    assert rows == [(0, True), (1, False)]
    assert "TransactionID" not in columns
    assert "card1" not in columns


def test_postgres_preparation_query_preserves_rows_and_numeric_fields(tmp_path):
    database_url = os.environ.get("FILEWIZE_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Run with `npm run test:postgres` to provide a disposable PostgreSQL database.")
    from ml.fraud_scoring.scripts.ieee_cis_common import (
        connect_postgres,
        infer_numeric_columns,
        load_training_tables,
        output_columns,
    )
    from ml.fraud_scoring.scripts.prepare_ieee_cis import build_select_sql

    raw = tmp_path / "raw"
    raw.mkdir()
    _write_csv(
        raw / "train_transaction.csv",
        ("TransactionID", "TransactionDT", "TransactionAmt", "isFraud", "card1"),
        ((1, 10, 25.0, 0, 99), (2, 20, 50.0, 1, 100)),
    )
    _write_csv(
        raw / "train_identity.csv",
        ("TransactionID", "DeviceType", "DeviceInfo"),
        ((1, "mobile", "Synthetic Device"),),
    )
    headers = validate_training_files(raw)
    transaction_columns = headers["train_transaction.csv"]
    identity_columns = headers["train_identity.csv"]
    transaction_output, identity_output, _ = output_columns(
        transaction_columns, identity_columns
    )
    connection = connect_postgres(database_url)
    try:
        load_training_tables(connection, raw, headers)
        numeric_columns = infer_numeric_columns(
            connection,
            "transactions",
            tuple(name for name in transaction_output if name != "isFraud"),
        ) | infer_numeric_columns(connection, "identity", identity_output)
        query, _, _ = build_select_sql(
            transaction_columns, identity_columns, numeric_columns
        )
        with connection.cursor() as cursor:
            cursor.execute(query + ' ORDER BY "isFraud"')
            rows = cursor.fetchall()
    finally:
        connection.close()

    assert len(rows) == 2
    assert rows[0][transaction_output.index("TransactionAmt")] == 25.0
    assert rows[1][transaction_output.index("TransactionAmt")] == 50.0
    assert rows[0][transaction_output.index("isFraud")] == 0
    assert rows[0][-1] is True
    assert rows[1][-1] is False


def test_postgres_inspection_reports_missingness_devices_and_target(tmp_path):
    database_url = os.environ.get("FILEWIZE_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Run with `npm run test:postgres` to provide a disposable PostgreSQL database.")
    from ml.fraud_scoring.scripts.inspect_ieee_cis import build_report

    raw = tmp_path / "raw"
    raw.mkdir()
    _write_csv(
        raw / "train_transaction.csv",
        ("TransactionID", "TransactionDT", "TransactionAmt", "isFraud", "card1"),
        ((1, 10, 25.0, 0, 99), (2, 20, 50.0, 1, "")),
    )
    _write_csv(
        raw / "train_identity.csv",
        ("TransactionID", "DeviceType", "DeviceInfo"),
        ((1, "mobile", "Synthetic Device"),),
    )

    report = build_report(raw, database_url=database_url)

    assert report["dimensions"]["transactions"]["rows"] == 2
    assert report["fraud_class_counts"] == {"0": 1, "1": 1}
    assert report["identity_join"]["transactions_without_identity"] == 1
    assert report["device_type_top_values"] == [{"value": "mobile", "count": 1}]
    assert report["missing_values"]["transactions"]["card1"]["count"] == 1
    assert report["transaction_amount"]["median"] == 37.5
