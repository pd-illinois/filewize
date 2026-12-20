import hashlib
from contextlib import contextmanager
from importlib.resources import files
from typing import Literal

import psycopg
from azure.core.exceptions import AzureError
from azure.identity import ManagedIdentityCredential
from psycopg.rows import dict_row

from filewize.config import Settings
from filewize.errors import CaseError

POSTGRES_TOKEN_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"


def migrations():
    for path in sorted(files("filewize").joinpath("migrations").iterdir()):
        if path.name.endswith(".sql"):
            sql = path.read_text(encoding="utf-8")
            yield path.name, sql, hashlib.sha256(sql.encode()).hexdigest()


class Database:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.credential = (
            ManagedIdentityCredential(client_id=str(settings.database_identity_client_id))
            if settings.database_host
            else None
        )

    @contextmanager
    def transaction(self):
        if not self.settings.database_configured:
            raise CaseError("database_not_configured", 503)
        options = {
            "connect_timeout": 5,
            "row_factory": dict_row,
            "options": "-c statement_timeout=10000 -c lock_timeout=5000",
        }
        if self.settings.database_url is not None:
            connection = psycopg.connect(self.settings.database_url.get_secret_value(), **options)
        else:
            if self.credential is None:
                raise CaseError("database_identity_unavailable", 503)
            try:
                token = self.credential.get_token(POSTGRES_TOKEN_SCOPE).token
            except AzureError as exc:
                raise CaseError("database_identity_unavailable", 503) from exc
            connection = psycopg.connect(
                host=self.settings.database_host,
                dbname=self.settings.database_name,
                user=self.settings.database_user,
                password=token,
                sslmode="verify-full",
                sslrootcert=self.settings.database_sslrootcert,
                **options,
            )
        with connection:
            yield connection

    @staticmethod
    def migration_status(connection) -> Literal["ready", "migration_pending", "migration_mismatch"]:
        expected = {name: digest for name, _, digest in migrations()}
        if not expected:
            return "migration_pending"
        applied = {
            row["name"]: row["sha256"]
            for row in connection.execute("SELECT name, sha256 FROM schema_migrations").fetchall()
        }
        if any(name in applied and applied[name] != digest for name, digest in expected.items()):
            return "migration_mismatch"
        if any(name not in applied for name in expected):
            return "migration_pending"
        return "ready"

    def migrate(self):
        with self.transaction() as connection:
            connection.execute("SELECT pg_advisory_xact_lock(675041719)")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name text PRIMARY KEY, sha256 text NOT NULL)"
            )
            for name, sql, digest in migrations():
                existing = connection.execute(
                    "SELECT sha256 FROM schema_migrations WHERE name = %s", (name,)
                ).fetchone()
                if existing:
                    if existing["sha256"] != digest:
                        raise RuntimeError(f"Applied migration changed: {name}")
                    continue
                connection.execute(sql)
                connection.execute("INSERT INTO schema_migrations VALUES (%s, %s)", (name, digest))
