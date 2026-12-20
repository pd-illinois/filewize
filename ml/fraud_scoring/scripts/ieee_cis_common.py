"""Shared access and schema helpers for the isolated IEEE-CIS benchmark."""

import csv
import os
from pathlib import Path

COMPETITION = "ieee-fraud-detection"
REQUIRED_TRAIN_FILES = {
    "train_transaction.csv": frozenset(
        {"TransactionID", "TransactionDT", "TransactionAmt", "isFraud"}
    ),
    "train_identity.csv": frozenset({"TransactionID"}),
}
DIRECT_IDENTIFIER_COLUMNS = frozenset(
    {"card1", "card2", "card3", "card5", "addr1", "addr2"}
)
TARGET_COLUMN = "isFraud"
JOIN_COLUMN = "TransactionID"
NUMERIC_VALUE_PATTERN = (
    r"^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]+)?$"
)


def default_raw_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "data" / "raw" / "ieee-cis"


def validate_csv_header(path: Path, required: frozenset[str]) -> tuple[str, ...]:
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"Dataset file is missing or empty: {path.name}")
    with path.open("r", encoding="utf-8-sig", newline="") as source:
        try:
            header = next(csv.reader(source))
        except StopIteration:
            raise ValueError(f"Dataset file has no header: {path.name}") from None
    if not header or any(not name or "\x00" in name for name in header):
        raise ValueError(f"Dataset file has an empty or invalid header: {path.name}")
    if len(header) != len(set(header)):
        raise ValueError(f"Dataset file has an empty or duplicate header: {path.name}")
    missing = required - set(header)
    if missing:
        raise ValueError(
            f"Dataset file {path.name} is missing required columns: {', '.join(sorted(missing))}"
        )
    return tuple(header)


def validate_training_files(data_dir: Path) -> dict[str, tuple[str, ...]]:
    headers = {}
    missing = []
    for filename, required in REQUIRED_TRAIN_FILES.items():
        path = data_dir / filename
        if not path.is_file():
            missing.append(filename)
            continue
        headers[filename] = validate_csv_header(path, required)
    if missing:
        raise FileNotFoundError(
            f"Required IEEE-CIS training files are missing: {', '.join(missing)}"
        )
    return headers


def output_columns(
    transaction_columns: tuple[str, ...], identity_columns: tuple[str, ...]
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    if JOIN_COLUMN not in transaction_columns or JOIN_COLUMN not in identity_columns:
        raise ValueError("Both IEEE-CIS training files must contain TransactionID")
    if TARGET_COLUMN not in transaction_columns:
        raise ValueError("The transaction training file must contain isFraud")

    transaction_output = tuple(
        column
        for column in transaction_columns
        if column != JOIN_COLUMN and column not in DIRECT_IDENTIFIER_COLUMNS
    )
    identity_output = tuple(column for column in identity_columns if column != JOIN_COLUMN)
    collisions = set(transaction_output) & set(identity_output)
    if collisions:
        raise ValueError(f"Unexpected duplicate feature names: {', '.join(sorted(collisions))}")

    predictors = tuple(
        column
        for column in (*transaction_output, *identity_output, "has_identity_record")
        if column != TARGET_COLUMN
    )
    return transaction_output, identity_output, predictors


def quote_identifier(identifier: str) -> str:
    if not identifier or "\x00" in identifier:
        raise ValueError("Invalid SQL identifier")
    return '"' + identifier.replace('"', '""') + '"'


def connect_postgres(database_url: str | None = None):
    database_url = database_url or os.environ.get("FRAUD_SCORING_DATABASE_URL")
    if not database_url:
        raise RuntimeError(
            "Set FRAUD_SCORING_DATABASE_URL to a dedicated PostgreSQL database; "
            "do not use the Filewize case database."
        )
    try:
        import psycopg
    except ImportError as error:
        raise RuntimeError(
            "Psycopg is required; run `uv sync --project ml/fraud_scoring` first."
        ) from error
    return psycopg.connect(database_url)


def load_training_tables(
    connection, data_dir: Path, headers: dict[str, tuple[str, ...]] | None = None
) -> None:
    headers = headers or validate_training_files(data_dir)
    tables = (
        ("transactions", "train_transaction.csv"),
        ("identity", "train_identity.csv"),
    )
    with connection.cursor() as cursor:
        for table_name, filename in tables:
            columns = headers[filename]
            definitions = ", ".join(f"{quote_identifier(name)} TEXT" for name in columns)
            cursor.execute(
                f"CREATE TEMP TABLE {quote_identifier(table_name)} ({definitions}) "
                "ON COMMIT PRESERVE ROWS"
            )
            copy_sql = (
                f"COPY {quote_identifier(table_name)} "
                f"({', '.join(quote_identifier(name) for name in columns)}) "
                "FROM STDIN WITH (FORMAT CSV, HEADER TRUE, NULL '')"
            )
            with (data_dir / filename).open("rb") as source, cursor.copy(copy_sql) as copy:
                while chunk := source.read(1024 * 1024):
                    copy.write(chunk)


def infer_numeric_columns(connection, table_name: str, columns: tuple[str, ...]) -> frozenset[str]:
    if not columns:
        return frozenset()
    pattern = "'" + NUMERIC_VALUE_PATTERN + "'"
    expressions = ", ".join(
        f"COUNT(*) FILTER (WHERE {quote_identifier(name)} IS NOT NULL "
        f"AND {quote_identifier(name)} <> '' "
        f"AND {quote_identifier(name)} !~ {pattern}) AS {quote_identifier(f'n{index}')}, "
        f"COUNT(*) FILTER (WHERE {quote_identifier(name)} IS NOT NULL "
        f"AND {quote_identifier(name)} <> '') AS {quote_identifier(f'v{index}')}"
        for index, name in enumerate(columns)
    )
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {expressions} FROM {quote_identifier(table_name)}")
        values = cursor.fetchone()
    return frozenset(
        name
        for index, name in enumerate(columns)
        if values[index * 2] == 0 and values[index * 2 + 1] > 0
    )


def basic_statistics(data_dir: Path, database_url: str | None = None) -> dict:
    headers = validate_training_files(data_dir)
    connection = connect_postgres(database_url)
    try:
        load_training_tables(connection, data_dir, headers)
        with connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) FROM "transactions"')
            transaction_rows = cursor.fetchone()[0]
            cursor.execute('SELECT COUNT(*) FROM "identity"')
            identity_rows = cursor.fetchone()[0]
            cursor.execute(
                'SELECT "isFraud", COUNT(*) FROM "transactions" '
                'GROUP BY "isFraud" ORDER BY CAST("isFraud" AS VARCHAR)'
            )
            fraud_counts = cursor.fetchall()
        return {
            "competition": COMPETITION,
            "transaction_dimensions": {
                "rows": transaction_rows,
                "columns": len(headers["train_transaction.csv"]),
            },
            "identity_dimensions": {
                "rows": identity_rows,
                "columns": len(headers["train_identity.csv"]),
            },
            "fraud_class_counts": {label: count for label, count in fraud_counts},
            "data_scope": "training_files_only",
        }
    finally:
        connection.close()
