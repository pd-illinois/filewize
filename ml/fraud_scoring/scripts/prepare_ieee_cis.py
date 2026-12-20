"""Prepare a separate, leakage-reviewed IEEE-CIS benchmark Parquet file."""

import argparse
import json
import os
import uuid
from pathlib import Path

from ml.fraud_scoring.scripts.ieee_cis_common import (
    JOIN_COLUMN,
    TARGET_COLUMN,
    connect_postgres,
    default_raw_dir,
    infer_numeric_columns,
    load_training_tables,
    output_columns,
    quote_identifier,
    validate_training_files,
)


def build_select_sql(
    transaction_columns: tuple[str, ...],
    identity_columns: tuple[str, ...],
    numeric_columns: frozenset[str] = frozenset(),
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    transaction_output, identity_output, predictors = output_columns(
        transaction_columns, identity_columns
    )
    projection = []
    for name in transaction_output:
        field = f"t.{quote_identifier(name)}"
        projection.append(
            f"{field}::SMALLINT AS {quote_identifier(name)}"
            if name == TARGET_COLUMN
            else f"NULLIF({field}, '')::DOUBLE PRECISION AS {quote_identifier(name)}"
            if name in numeric_columns
            else field
        )
    projection.extend(
        f"NULLIF(i.{quote_identifier(name)}, '')::DOUBLE PRECISION "
        f"AS {quote_identifier(name)}"
        if name in numeric_columns
        else f"i.{quote_identifier(name)}"
        for name in identity_output
    )
    projection.append(
        f'(i.{quote_identifier(JOIN_COLUMN)} IS NOT NULL) AS "has_identity_record"'
    )
    excluded = tuple(
        sorted(
            set(transaction_columns)
            & {"TransactionID", "card1", "card2", "card3", "card5", "addr1", "addr2"}
        )
    )
    return (
        "SELECT "
        + ", ".join(projection)
        + ' FROM "transactions" t LEFT JOIN "identity" i '
        + f'ON t.{quote_identifier(JOIN_COLUMN)} = i.{quote_identifier(JOIN_COLUMN)}',
        predictors,
        excluded,
    )


def _validate_source(connection) -> tuple[int, int]:
    transaction_key = quote_identifier(JOIN_COLUMN)
    for table_name in ("transactions", "identity"):
        table = quote_identifier(table_name)
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT COALESCE(SUM(n - 1), 0) FROM ("
                f"SELECT COUNT(*) AS n FROM {table} "
                f"WHERE {transaction_key} IS NOT NULL AND {transaction_key} <> '' "
                f"GROUP BY {transaction_key} HAVING COUNT(*) > 1"
                ") AS duplicates"
            )
            duplicates = cursor.fetchone()[0]
            if duplicates:
                raise ValueError(
                    f"{table_name} contains {duplicates} duplicate TransactionID values; "
                    "refusing a row-multiplying join."
                )
            cursor.execute(
                f"SELECT COUNT(*) FROM {table} "
                f"WHERE {transaction_key} IS NULL OR {transaction_key} = ''"
            )
            null_keys = cursor.fetchone()[0]
            if null_keys:
                raise ValueError(
                    f"{table_name} contains {null_keys} null TransactionID values"
                )

    with connection.cursor() as cursor:
        cursor.execute('SELECT COUNT(*) FROM "transactions"')
        source_rows = cursor.fetchone()[0]
        cursor.execute(
            'SELECT COUNT(*) FROM "transactions" '
            'WHERE "isFraud" IS NULL OR "isFraud" NOT IN (\'0\', \'1\')'
        )
        invalid_labels = cursor.fetchone()[0]
        if invalid_labels:
            raise ValueError(
                f"Transaction training data contains {invalid_labels} invalid isFraud labels"
            )
        cursor.execute(
            'SELECT COUNT(*) FROM "transactions" t LEFT JOIN "identity" i '
            'ON t."TransactionID" = i."TransactionID" WHERE i."TransactionID" IS NULL'
        )
        unmatched_rows = cursor.fetchone()[0]
    return source_rows, unmatched_rows


def prepare(
    data_dir: Path,
    output: Path,
    *,
    overwrite: bool = False,
    database_url: str | None = None,
) -> dict:
    headers = validate_training_files(data_dir)
    transaction_columns = headers["train_transaction.csv"]
    identity_columns = headers["train_identity.csv"]
    _, predictors, excluded = build_select_sql(transaction_columns, identity_columns)
    if output.exists() and not overwrite:
        raise FileExistsError(f"Refusing to overwrite existing output: {output}")

    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as error:
        raise RuntimeError(
            "PyArrow is required to write prepared Parquet; "
            "run `uv sync --project ml/fraud_scoring` first."
        ) from error

    output.parent.mkdir(parents=True, exist_ok=True)
    temporary_output = output.with_name(f".{output.stem}.{uuid.uuid4().hex}.tmp.parquet")
    connection = connect_postgres(database_url)
    try:
        load_training_tables(connection, data_dir, headers)
        source_rows, unmatched_rows = _validate_source(connection)
        transaction_output, identity_output, _ = output_columns(
            transaction_columns, identity_columns
        )
        numeric_columns = infer_numeric_columns(
            connection,
            "transactions",
            tuple(name for name in transaction_output if name != TARGET_COLUMN),
        ) | infer_numeric_columns(connection, "identity", identity_output)
        select_sql, _, _ = build_select_sql(
            transaction_columns, identity_columns, numeric_columns
        )
        output_names = (*transaction_output, *identity_output, "has_identity_record")
        schema = pa.schema(
            [
                pa.field(
                    name,
                    pa.int16()
                    if name == TARGET_COLUMN
                    else pa.bool_()
                    if name == "has_identity_record"
                    else pa.float64()
                    if name in numeric_columns
                    else pa.string(),
                )
                for name in output_names
            ]
        )

        output_rows = 0
        with pq.ParquetWriter(temporary_output, schema, compression="zstd") as writer:
            with connection.cursor(name="ieee_cis_prepared_features") as cursor:
                cursor.execute(select_sql)
                while rows := cursor.fetchmany(8192):
                    arrays = [
                        pa.array((row[index] for row in rows), type=field.type)
                        for index, field in enumerate(schema)
                    ]
                    writer.write_batch(pa.RecordBatch.from_arrays(arrays, schema=schema))
                    output_rows += len(rows)

        metadata = pq.ParquetFile(temporary_output).metadata
        actual_names = pq.read_schema(temporary_output).names
        if (
            output_rows != source_rows
            or metadata.num_rows != source_rows
            or actual_names != list(output_names)
            or TARGET_COLUMN not in actual_names
            or JOIN_COLUMN in actual_names
            or "has_identity_record" not in actual_names
        ):
            raise ValueError("Prepared dataset failed row-count, target, or identifier validation")

        if overwrite:
            os.replace(temporary_output, output)
        else:
            temporary_output.rename(output)
        return {
            "output": str(output),
            "rows": output_rows,
            "predictor_count": len(predictors),
            "target": TARGET_COLUMN,
            "excluded_identifier_columns": list(excluded),
            "transactions_without_identity": unmatched_rows,
            "joined_rows_preserved": output_rows == source_rows,
        }
    finally:
        connection.close()
        temporary_output.unlink(missing_ok=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=default_raw_dir())
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parents[1]
        / "data"
        / "processed"
        / "ieee_cis_features.parquet",
    )
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(prepare(args.data_dir, args.output, overwrite=args.overwrite), indent=2))
    except (FileExistsError, FileNotFoundError, OSError, RuntimeError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
