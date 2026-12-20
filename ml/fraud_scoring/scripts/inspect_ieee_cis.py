"""Inspect IEEE-CIS training data in temporary PostgreSQL tables."""

import argparse
import json
from pathlib import Path

from ml.fraud_scoring.scripts.ieee_cis_common import (
    DIRECT_IDENTIFIER_COLUMNS,
    NUMERIC_VALUE_PATTERN,
    connect_postgres,
    default_raw_dir,
    load_training_tables,
    quote_identifier,
    validate_training_files,
)

CATEGORICAL_HINTS = frozenset(
    {
        "ProductCD",
        "P_emaildomain",
        "R_emaildomain",
        "DeviceType",
        "DeviceInfo",
        "id_30",
        "id_31",
        "id_33",
        "id_34",
        "id_35",
        "id_36",
        *(f"card{number}" for number in range(1, 7)),
        *(f"addr{number}" for number in range(1, 3)),
        *(f"M{number}" for number in range(1, 10)),
    }
)
NUMERIC_COLUMN_PREFIXES = ("C", "D", "V", "dist", "id_")


def _columns(headers: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    return tuple((name, "TEXT") for name in headers)


def _missing_counts(connection, table_name: str, columns: tuple[tuple[str, str], ...]) -> dict:
    expressions = ", ".join(
        f"COUNT(*) FILTER (WHERE {quote_identifier(name)} IS NULL "
        f"OR {quote_identifier(name)} = '') AS {quote_identifier(f'm{index}')}"
        for index, (name, _) in enumerate(columns)
    )
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {expressions} FROM {quote_identifier(table_name)}")
        counts = cursor.fetchone()
        cursor.execute(f"SELECT COUNT(*) FROM {quote_identifier(table_name)}")
        row_count = cursor.fetchone()[0]
    return {
        name: {
            "count": counts[index],
            "fraction": counts[index] / row_count if row_count else 0,
        }
        for index, (name, _) in enumerate(columns)
    }


def _duplicate_count(connection, table_name: str) -> int:
    key = quote_identifier("TransactionID")
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT COALESCE(SUM(n - 1), 0) FROM ("
            f"SELECT COUNT(*) AS n FROM {quote_identifier(table_name)} "
            f"WHERE {key} IS NOT NULL AND {key} <> '' GROUP BY {key} HAVING COUNT(*) > 1"
            ") AS duplicates"
        )
        return cursor.fetchone()[0]


def _categorical_cardinality(connection, table_name: str, columns: tuple) -> dict:
    categorical = tuple(
        name
        for name, _ in columns
        if name != "TransactionID"
        and (
            name in CATEGORICAL_HINTS
            or name.startswith(("id_", "P_emaildomain", "R_emaildomain"))
        )
    )
    if not categorical:
        return {}
    expressions = ", ".join(
        f"COUNT(DISTINCT NULLIF({quote_identifier(name)}, '')) "
        f"AS {quote_identifier(f'c{index}')}"
        for index, name in enumerate(categorical)
    )
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {expressions} FROM {quote_identifier(table_name)}")
        values = cursor.fetchone()
    return {name: values[index] for index, name in enumerate(categorical)}


def _top_values(connection, table_name: str, columns: tuple, column: str, limit: int = 10) -> list:
    if column not in {name for name, _ in columns}:
        return []
    field = quote_identifier(column)
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT {field}, COUNT(*) AS n FROM {quote_identifier(table_name)} "
            f"WHERE {field} IS NOT NULL AND {field} <> '' "
            f"GROUP BY {field} ORDER BY n DESC LIMIT %s",
            (limit,),
        )
        rows = cursor.fetchall()
    return [{"value": value, "count": count} for value, count in rows]


def _fraud_distribution(connection) -> dict:
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT "isFraud", COUNT(*) FROM "transactions" '
            'GROUP BY "isFraud" ORDER BY "isFraud"'
        )
        rows = cursor.fetchall()
    return {label: count for label, count in rows}


def _amount_summary(connection, transaction_columns: tuple) -> dict:
    if "TransactionAmt" not in {name for name, _ in transaction_columns}:
        return {}
    amount = 'NULLIF("TransactionAmt", \'\')::DOUBLE PRECISION'
    with connection.cursor() as cursor:
        cursor.execute(
            f'SELECT COUNT({amount}), MIN({amount}), AVG({amount}), '
            f'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {amount}), MAX({amount}) '
            'FROM "transactions"'
        )
        row = cursor.fetchone()
    return {
        "non_null_count": row[0],
        "minimum": row[1],
        "mean": row[2],
        "median": row[3],
        "maximum": row[4],
    }


def _target_correlations(connection, transaction_columns: tuple) -> dict:
    if "isFraud" not in {name for name, _ in transaction_columns}:
        return {}
    numeric = tuple(
        name
        for name, _ in transaction_columns
        if name not in {"TransactionID", "isFraud"} | DIRECT_IDENTIFIER_COLUMNS
        and name not in CATEGORICAL_HINTS
        and (
            name in {"TransactionAmt", "TransactionDT"}
            or name.startswith(NUMERIC_COLUMN_PREFIXES)
        )
    )
    if not numeric:
        return {}

    pattern = "'" + NUMERIC_VALUE_PATTERN + "'"
    expressions = []
    for index, name in enumerate(numeric):
        field = quote_identifier(name)
        expressions.extend(
            (
                f"COUNT(*) FILTER (WHERE {field} IS NOT NULL AND {field} <> '' "
                f"AND {field} !~ {pattern}) AS {quote_identifier(f'i{index}')}",
                f"CORR(CASE WHEN {field} ~ {pattern} THEN {field}::DOUBLE PRECISION END, "
                f'CASE WHEN "isFraud" IN (\'0\', \'1\') '
                f'THEN "isFraud"::DOUBLE PRECISION END) '
                f"AS {quote_identifier(f'r{index}')}",
            )
        )
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT {", ".join(expressions)} FROM "transactions"')
        values = cursor.fetchone()
    results = [
        (name, values[index * 2 + 1])
        for index, name in enumerate(numeric)
        if values[index * 2] == 0 and values[index * 2 + 1] is not None
    ]
    results.sort(key=lambda item: abs(item[1]), reverse=True)
    return {name: correlation for name, correlation in results[:30]}


def build_report(data_dir: Path, database_url: str | None = None) -> dict:
    headers = validate_training_files(data_dir)
    connection = connect_postgres(database_url)
    try:
        load_training_tables(connection, data_dir, headers)
        transaction_columns = _columns(headers["train_transaction.csv"])
        identity_columns = _columns(headers["train_identity.csv"])
        with connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) FROM "transactions"')
            transaction_rows = cursor.fetchone()[0]
            cursor.execute('SELECT COUNT(*) FROM "identity"')
            identity_rows = cursor.fetchone()[0]
            cursor.execute(
                'SELECT COUNT(*) FROM "transactions" t WHERE EXISTS '
                '(SELECT 1 FROM "identity" i WHERE i."TransactionID" = t."TransactionID")'
            )
            identity_matched = cursor.fetchone()[0]
        return {
            "competition": "ieee-fraud-detection",
            "scope": "training_files_only; isFraud is the target",
            "dimensions": {
                "transactions": {
                    "rows": transaction_rows,
                    "columns": len(transaction_columns),
                },
                "identity": {"rows": identity_rows, "columns": len(identity_columns)},
            },
            "duplicate_transaction_ids": {
                "transactions": _duplicate_count(connection, "transactions"),
                "identity": _duplicate_count(connection, "identity"),
            },
            "identity_join": {
                "matched_transactions": identity_matched,
                "transactions_without_identity": transaction_rows - identity_matched,
            },
            "missing_values": {
                "transactions": _missing_counts(
                    connection, "transactions", transaction_columns
                ),
                "identity": _missing_counts(connection, "identity", identity_columns),
            },
            "fraud_class_counts": _fraud_distribution(connection),
            "transaction_amount": _amount_summary(connection, transaction_columns),
            "device_type_top_values": _top_values(
                connection, "identity", identity_columns, "DeviceType"
            ),
            "device_info_top_values": _top_values(
                connection, "identity", identity_columns, "DeviceInfo"
            ),
            "categorical_cardinality": {
                "transactions": _categorical_cardinality(
                    connection, "transactions", transaction_columns
                ),
                "identity": _categorical_cardinality(
                    connection, "identity", identity_columns
                ),
            },
            "numeric_feature_correlations_with_target": _target_correlations(
                connection, transaction_columns
            ),
            "leakage_review": [
                "TransactionID is a join key only and is excluded from prepared output.",
                "isFraud is retained only as the supervised target, never a predictor.",
                "TransactionDT is relative time, not a calendar timestamp.",
                "Correlation is a screening signal, not proof of leakage or causality.",
                "Use only training files for supervised experiments; competition test files are "
                "not labeled training data.",
            ],
        }
    finally:
        connection.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=default_raw_dir())
    args = parser.parse_args(argv)
    try:
        print(json.dumps(build_report(args.data_dir), indent=2, sort_keys=True))
    except (FileNotFoundError, OSError, RuntimeError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
