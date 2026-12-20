"""Initialize a new, empty Azure PostgreSQL database for the hosted stack."""

import argparse
import re
from uuid import UUID

from psycopg import sql

from filewize.config import Settings
from filewize.db import Database, migrations
from filewize.errors import CaseError

ROLES = {
    "portal": "filewize_cloud_portal",
    "exchange": "filewize_cloud_exchange",
    "publisher": "filewize_cloud_publisher",
    "roster": "filewize_cloud_roster",
    "supervisor": "filewize_cloud_supervisor",
}
DISPATCHER_ROLE = "filewize_cloud_dispatcher"
EXAMINER_JOURNEY_ROLE = "filewize_cloud_examiner_journey"
TAXPAYER_HELP_ROLE = "filewize_cloud_taxpayer_help"
RELEASE_EVIDENCE_TABLES = ("verification_results", "release_eligibility_audit")
RELEASE_EVIDENCE_ROLES = (ROLES["portal"], ROLES["exchange"], DISPATCHER_ROLE)
# Only the portal (the taxpayer's authenticated caller) handles challenge tokens and hashes,
# biometric consent and face-liveness transactions. Audit and consent rows are append-only.
RETURN_CHALLENGE_PRIVILEGES = {
    "return_challenges": "SELECT,INSERT,UPDATE",
    "return_challenge_audit": "SELECT,INSERT",
    "face_proofing_transactions": "SELECT,INSERT,UPDATE",
    "face_proofing_audit": "SELECT,INSERT",
    "biometric_consents": "SELECT,INSERT",
    "face_proofing_drafts": "SELECT,INSERT,UPDATE",
    "face_proofing_draft_attempts": "SELECT,INSERT,UPDATE",
    "representative_authorizations": "SELECT,INSERT,UPDATE",
    "representative_audit": "SELECT,INSERT",
    "pa40_signatures": "SELECT,INSERT",
}
REPRESENTATIVE_TABLE = "case_representatives"
FACE_STATUS_TABLE = "face_proofing_transactions"
FACE_STATUS_COLUMNS = ("case_id", "status", "reasons")
INQUIRY_STATUS_TABLE = "taxpayer_inquiries"
INQUIRY_STATUS_COLUMNS = ("case_id", "status")
# The Help consumer never needs case inputs, controls, idempotency keys, fraud signals or agent
# reports; its status answers come from this projection only.
TAXPAYER_HELP_COLUMNS = {
    "cases": (
        "case_id",
        "taxpayer_id",
        "examiner_id",
        "claim_reference",
        "filing",
        "state",
        "action_reason",
        "record_version",
        "created_at",
        "updated_at",
    ),
    "outbox": ("case_id", "kind", "published_at", "expires_at"),
    "supervisor_assignments": ("case_id",),
    # Type and time only: never the file hash, size, content type or taxpayer idempotency key.
    "uploaded_documents": ("case_id", "document_type", "uploaded_at"),
    "examiner_roster": ("examiner_id", "eligible", "verified_at"),
}
TAXPAYER_HELP_WRITES = {
    "case_events": "INSERT",
    "help_requests": "SELECT,INSERT",
    "help_replies": "SELECT,INSERT,UPDATE",
    "taxpayer_inquiries": "SELECT,INSERT",
}
# Only the columns the journey projection reads; no document, filing or report data.
EXAMINER_JOURNEY_COLUMNS = {
    "cases": (
        "case_id",
        "claim_reference",
        "taxpayer_id",
        "examiner_id",
        "state",
        "record_version",
        "created_at",
    ),
    "examiner_submission_outbox": ("case_id", "created_at", "published_at"),
    # Delivery timing only: never the payload or last_error.
    "outbox": ("case_id", "kind", "published_at"),
    # Timing and counts only: never the taxpayer, content hash or document type.
    "uploaded_documents": ("case_id", "uploaded_at"),
    # Which evidence kinds exist and when: never the payload.
    "verification_results": ("case_id", "kind", "recorded_at"),
    # Eligibility evaluation timing and outcome: never reason codes or actor.
    "release_eligibility_audit": ("case_id", "occurred_at", "action", "outcome"),
    "operations": ("case_id", "status", "confirmed_at"),
    "agent_delivery_work": (
        "case_id",
        "role",
        "status",
        "reason",
        "queued_at",
        "published_at",
        "accepted_at",
        "started_at",
        "completed_at",
    ),
    "case_events": ("case_id", "event_id", "occurred_at", "code", "actor_kind", "execution"),
    # Help inquiries list: never the taxpayer, the originating request or any free text.
    "taxpayer_inquiries": ("inquiry_id", "case_id", "category", "status", "created_at"),
    # Evidence package read plus decision binding: the package content is already sanitized.
    "examiner_packages": (
        "package_id",
        "case_id",
        "package_version",
        "record_version",
        "status",
        "recommendation",
        "assembled_by",
        "assembled_at",
        "content",
    ),
    # Case summary download: the stored Word document and its name, nothing else.
    "examiner_case_summaries": ("case_id", "filename", "document", "generated_at"),
}
EXAMINER_JOURNEY_WRITES = {
    "examiner_package_decisions": "SELECT,INSERT",
    "examiner_decision_audit": "SELECT,INSERT",
}
EXAMINER_ASSISTANT_ROLE = "filewize_cloud_examiner_assistant"
# Package assembly re-reads the committed Fraud/Verification ledger and stored results through
# the same code as release eligibility, so those tables are readable in full. Everything the
# role can write is its own package, request/reply and audit rows; it never writes a case
# decision, hold, document, roster or agent-ledger row.
EXAMINER_ASSISTANT_READS = (
    "agent_chains",
    "agent_completions",
    "agent_handoffs",
    "agent_reports",
    "agent_tasks",
    "cases",
    "examiner_decision_audit",
    "examiner_package_decisions",
    "examiner_roster",
    "inbox",
    "supervisor_escalations",
    "taxpayer_inquiries",
    "verification_results",
)
EXAMINER_ASSISTANT_WRITES = {
    **dict.fromkeys(EXAMINER_ASSISTANT_READS, "SELECT"),
    "case_events": "INSERT",
    "examiner_assistant_replies": "SELECT,INSERT,UPDATE",
    "examiner_assistant_requests": "SELECT,INSERT",
    "examiner_case_summaries": "SELECT,INSERT",
    "examiner_package_audit": "SELECT,INSERT",
    "examiner_packages": "SELECT,INSERT",
}
# The case summary lists submitted document types and times only; never hashes or sizes.
# Release facts read only the representative route, never the preparer's details;
# grant_representatives applies the same column grant, so either run order leaves the
# same privileges.
EXAMINER_ASSISTANT_COLUMNS = {
    "uploaded_documents": ("document_id", "case_id", "document_type", "uploaded_at"),
    "case_representatives": ("case_id", "route"),
}
# FOR UPDATE needs an UPDATE privilege on one column; this one is bookkeeping only.
EXAMINER_ASSISTANT_UPDATE_COLUMNS = {"cases": ("updated_at",)}
PROTECTED_TABLES = {
    "schema_migrations",
    "examiner_roster",
    "supervisor_project",
    "supervisor_assignments",
}
SUPERVISOR_READ_TABLES = {
    "agent_reports",
    "case_events",
    "cases",
    "outbox",
    "supervisor_assignments",
    "supervisor_commands",
    "supervisor_escalations",
    "supervisor_history",
    "supervisor_project",
    "uploaded_documents",
}


def expected_tables():
    tables = {"schema_migrations"}
    for _, source, _ in migrations():
        tables.update(re.findall(r"(?im)^\s*CREATE\s+TABLE\s+([a-z_][a-z0-9_]*)\s*\(", source))
    return tables


def expected_functions():
    functions = set()
    for _, source, _ in migrations():
        functions.update(
            re.findall(r"(?im)^\s*CREATE\s+FUNCTION\s+([a-z_][a-z0-9_]*)\s*\(", source)
        )
    return functions


def sequences(connection):
    return connection.execute(
        "SELECT seq.relname AS name, owner.relname AS table_name FROM pg_catalog.pg_class seq "
        "JOIN pg_catalog.pg_namespace n ON n.oid=seq.relnamespace "
        "LEFT JOIN pg_catalog.pg_depend d ON d.objid=seq.oid AND d.deptype IN ('a','i') "
        "LEFT JOIN pg_catalog.pg_class owner ON owner.oid=d.refobjid AND owner.relnamespace=n.oid "
        "WHERE n.nspname='public' AND seq.relkind='S'"
    ).fetchall()


def check_empty_database(database):
    with database.transaction() as connection:
        unexpected_schema = connection.execute(
            "SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname NOT IN "
            "('public','information_schema') AND left(nspname,3) <> 'pg_' LIMIT 1"
        ).fetchone()
        if unexpected_schema:
            raise CaseError("cloud_bootstrap_unexpected_schema", 503)
        rows = connection.execute(
            "SELECT c.relname AS name FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f')"
        ).fetchall()
        actual = {row["name"] for row in rows}
        if any(row["table_name"] not in actual for row in sequences(connection)):
            raise CaseError("cloud_bootstrap_unexpected_sequence", 503)
        functions = connection.execute(
            "SELECT p.proname AS name FROM pg_catalog.pg_proc p "
            "JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public'"
        ).fetchall()
        actual_functions = [row["name"] for row in functions]
        if not actual:
            if actual_functions:
                raise CaseError("cloud_bootstrap_unexpected_schema", 503)
            return
        tables = expected_tables()
        if (
            actual != tables
            or set(actual_functions) != expected_functions()
            or len(actual_functions) != len(expected_functions())
            or database.migration_status(connection) != "ready"
        ):
            raise CaseError("cloud_bootstrap_unexpected_schema", 503)
        configuration_tables = {
            "schema_migrations",
            "examiner_assignment_cursor",
            "examiner_roster",
            "supervisor_project",
        }
        for table in sorted(tables - configuration_tables):
            occupied = connection.execute(
                sql.SQL("SELECT EXISTS (SELECT 1 FROM public.{} LIMIT 1) AS occupied").format(
                    sql.Identifier(table)
                )
            ).fetchone()["occupied"]
            if occupied:
                raise CaseError("cloud_bootstrap_database_not_empty", 503)


def ensure_principals(connection, tenant_id, principal_ids):
    if set(principal_ids) != set(ROLES) or len(set(principal_ids.values())) != len(ROLES):
        raise CaseError("cloud_bootstrap_identities_invalid", 503)
    rows = list_principals(connection)
    for purpose, role_name in ROLES.items():
        ensure_principal(connection, tenant_id, role_name, principal_ids[purpose], rows)


def list_principals(connection):
    return connection.execute(
        "SELECT role_name::text, principal_type, object_id, tenant_id, is_mfa, is_admin "
        "FROM pg_catalog.pgaadauth_list_principals(false) "
        "AS p(role_name,principal_type,object_id,tenant_id,is_mfa,is_admin)"
    ).fetchall()


def ensure_principal(connection, tenant_id, role_name, principal_id, rows=None):
    if rows is None:
        rows = list_principals(connection)
    object_id = str(principal_id)
    matches = [
        row for row in rows if row["role_name"] == role_name or row["object_id"] == object_id
    ]
    if matches:
        if len(matches) != 1 or (
            matches[0]["role_name"] != role_name
            or matches[0]["object_id"] != object_id
            or matches[0]["tenant_id"] != str(tenant_id)
            or matches[0]["principal_type"] != "service"
            or matches[0]["is_mfa"] != 0
            or matches[0]["is_admin"] != 0
        ):
            raise CaseError("cloud_bootstrap_identity_conflict", 503)
        return
    existing = connection.execute(
        "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=%s", (role_name,)
    ).fetchone()
    if existing:
        raise CaseError("cloud_bootstrap_identity_conflict", 503)
    connection.execute(
        "SELECT * FROM pg_catalog.pgaadauth_create_principal_with_oid(%s,%s,'service',false,false)",
        (role_name, object_id),
    )


def grant_permissions(connection, database_name, roles):
    if set(roles) != set(ROLES) or len(set(roles.values())) != len(ROLES):
        raise CaseError("cloud_bootstrap_identities_invalid", 503)
    tables = expected_tables()
    actual = {
        row["name"]
        for row in connection.execute(
            "SELECT c.relname AS name FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f')"
        ).fetchall()
    }
    if actual != tables:
        raise CaseError("cloud_bootstrap_unexpected_schema", 503)
    database_sequences = sequences(connection)
    if any(row["table_name"] not in tables for row in database_sequences):
        raise CaseError("cloud_bootstrap_unexpected_sequence", 503)

    def statement(template, *names):
        connection.execute(sql.SQL(template).format(*(sql.Identifier(name) for name in names)))

    for role in roles.values():
        statement("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}", role)
        statement("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {}", role)
        statement("GRANT CONNECT ON DATABASE {} TO {}", database_name, role)
        statement("GRANT USAGE ON SCHEMA public TO {}", role)

    for purpose in ("portal", "exchange"):
        role = roles[purpose]
        for table in sorted(tables - RETURN_CHALLENGE_PRIVILEGES.keys() - {REPRESENTATIVE_TABLE}):
            privileges = "SELECT" if table in PROTECTED_TABLES else "SELECT,INSERT,UPDATE,DELETE"
            statement(f"GRANT {privileges} ON TABLE public.{{}} TO {{}}", table, role)
        for sequence in database_sequences:
            statement("GRANT USAGE,SELECT ON SEQUENCE public.{} TO {}", sequence["name"], role)

    grant_return_challenges(connection, roles["portal"], tuple(roles.values()))
    grant_representatives(connection, roles)
    statement(
        "GRANT SELECT,UPDATE ON TABLE public.examiner_submission_outbox TO {}", roles["publisher"]
    )
    statement("GRANT SELECT,INSERT,UPDATE ON TABLE public.examiner_roster TO {}", roles["roster"])
    statement(
        "GRANT SELECT,UPDATE ON TABLE public.examiner_assignment_cursor TO {}", roles["roster"]
    )
    for table in sorted(SUPERVISOR_READ_TABLES):
        statement("GRANT SELECT ON TABLE public.{} TO {}", table, roles["supervisor"])
    for table in ("supervisor_commands", "supervisor_escalations", "supervisor_history"):
        statement("GRANT INSERT ON TABLE public.{} TO {}", table, roles["supervisor"])
    statement("GRANT UPDATE ON TABLE public.supervisor_escalations TO {}", roles["supervisor"])
    statement("GRANT UPDATE (record_version) ON TABLE public.cases TO {}", roles["supervisor"])

    for purpose, role in roles.items():
        row = connection.execute(
            "SELECT rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls "
            "FROM pg_catalog.pg_roles WHERE rolname=%s",
            (role,),
        ).fetchone()
        if row is None or any(row.values()):
            raise CaseError("cloud_bootstrap_role_elevated", 503)
        if connection.execute(
            "SELECT has_schema_privilege(%s,'public','CREATE') AS allowed", (role,)
        ).fetchone()["allowed"]:
            raise CaseError("cloud_bootstrap_role_elevated", 503)
        for table in PROTECTED_TABLES:
            if purpose == "roster" and table == "examiner_roster":
                continue
            for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                allowed = connection.execute(
                    "SELECT has_table_privilege(%s,%s,%s) AS allowed",
                    (role, f"public.{table}", privilege),
                ).fetchone()["allowed"]
                if allowed:
                    raise CaseError("cloud_bootstrap_role_elevated", 503)


def bootstrap(settings, expected_server, principal_ids):
    if (
        not settings.database_host
        or settings.database_url is not None
        or settings.database_host != expected_server
        or settings.database_name != "filewize"
        or settings.tenant_id is None
    ):
        raise CaseError("cloud_bootstrap_target_invalid", 503)
    if set(principal_ids) != set(ROLES) or len(set(principal_ids.values())) != len(ROLES):
        raise CaseError("cloud_bootstrap_identities_invalid", 503)
    database = Database(settings)
    check_empty_database(database)
    postgres = Database(settings.model_copy(update={"database_name": "postgres"}))
    with postgres.transaction() as connection:
        ensure_principals(connection, settings.tenant_id, principal_ids)
    database.migrate()
    check_empty_database(database)
    with database.transaction() as connection:
        grant_permissions(connection, settings.database_name, ROLES)


def add_dispatcher(settings, expected_server, principal_id):
    """Idempotently add the agent-dispatcher role to an already initialized database."""
    if (
        not settings.database_host
        or settings.database_url is not None
        or settings.database_host != expected_server
        or settings.database_name != "filewize"
        or settings.tenant_id is None
    ):
        raise CaseError("cloud_bootstrap_target_invalid", 503)
    database = Database(settings)
    with database.transaction() as connection:
        if database.migration_status(connection) != "ready":
            raise CaseError("cloud_bootstrap_unexpected_schema", 503)
    postgres = Database(settings.model_copy(update={"database_name": "postgres"}))
    with postgres.transaction() as connection:
        ensure_principal(connection, settings.tenant_id, DISPATCHER_ROLE, principal_id)
    with database.transaction() as connection:
        grant_dispatcher(connection, settings.database_name, DISPATCHER_ROLE)


def add_examiner_journey(settings, expected_server, principal_id):
    """Idempotently add the read-only journey role used by the examiner workbench."""
    if (
        not settings.database_host
        or settings.database_url is not None
        or settings.database_host != expected_server
        or settings.database_name != "filewize"
        or settings.tenant_id is None
    ):
        raise CaseError("cloud_bootstrap_target_invalid", 503)
    database = Database(settings)
    with database.transaction() as connection:
        if database.migration_status(connection) != "ready":
            raise CaseError("cloud_bootstrap_unexpected_schema", 503)
    postgres = Database(settings.model_copy(update={"database_name": "postgres"}))
    with postgres.transaction() as connection:
        ensure_principal(connection, settings.tenant_id, EXAMINER_JOURNEY_ROLE, principal_id)
    with database.transaction() as connection:
        grant_examiner_journey(connection, settings.database_name, EXAMINER_JOURNEY_ROLE)


def add_taxpayer_help(settings, expected_server, principal_id):
    """Idempotently add the narrow role used by the separate TaxPayer Help consumer."""
    if (
        not settings.database_host
        or settings.database_url is not None
        or settings.database_host != expected_server
        or settings.database_name != "filewize"
        or settings.tenant_id is None
    ):
        raise CaseError("cloud_bootstrap_target_invalid", 503)
    database = Database(settings)
    with database.transaction() as connection:
        if database.migration_status(connection) != "ready":
            raise CaseError("cloud_bootstrap_unexpected_schema", 503)
    postgres = Database(settings.model_copy(update={"database_name": "postgres"}))
    with postgres.transaction() as connection:
        ensure_principal(connection, settings.tenant_id, TAXPAYER_HELP_ROLE, principal_id)
    with database.transaction() as connection:
        grant_taxpayer_help(connection, settings.database_name, TAXPAYER_HELP_ROLE)


def add_examiner_assistant(settings, expected_server, principal_id):
    """Idempotently add the narrow role used by the separate Examiner Assistant consumer."""
    if (
        not settings.database_host
        or settings.database_url is not None
        or settings.database_host != expected_server
        or settings.database_name != "filewize"
        or settings.tenant_id is None
    ):
        raise CaseError("cloud_bootstrap_target_invalid", 503)
    database = Database(settings)
    with database.transaction() as connection:
        if database.migration_status(connection) != "ready":
            raise CaseError("cloud_bootstrap_unexpected_schema", 503)
    postgres = Database(settings.model_copy(update={"database_name": "postgres"}))
    with postgres.transaction() as connection:
        ensure_principal(connection, settings.tenant_id, EXAMINER_ASSISTANT_ROLE, principal_id)
    with database.transaction() as connection:
        grant_examiner_assistant(connection, settings.database_name, EXAMINER_ASSISTANT_ROLE)


def add_release_evidence_grants(settings, expected_server):
    """Idempotently grant append-only access to the tables added by migration 021."""
    if (
        not settings.database_host
        or settings.database_url is not None
        or settings.database_host != expected_server
        or settings.database_name != "filewize"
        or settings.tenant_id is None
    ):
        raise CaseError("cloud_bootstrap_target_invalid", 503)
    database = Database(settings)
    with database.transaction() as connection:
        if database.migration_status(connection) != "ready":
            raise CaseError("cloud_bootstrap_unexpected_schema", 503)
        grant_release_evidence(connection)
        grant_return_challenges(connection, ROLES["portal"], (*ROLES.values(), DISPATCHER_ROLE))
        grant_representatives(connection, ROLES)
        grant_dispatcher_face_status(connection, DISPATCHER_ROLE)
        grant_dispatcher_inquiry_status(connection, DISPATCHER_ROLE)


def grant_dispatcher_face_status(connection, role):
    """Let the dispatcher see only whether the camera step is settled for a case.

    Dispatch holds Verification until the camera step is final. The assertion digest and
    session id stay unreadable and the role cannot write. This must run after any REVOKE ON
    TABLE for the role, because a table-level revoke also removes column grants.
    """
    grant_dispatcher_column_reads(connection, role, FACE_STATUS_TABLE, FACE_STATUS_COLUMNS)


def grant_dispatcher_inquiry_status(connection, role):
    """Let release evaluation see only whether a case has an open taxpayer inquiry.

    The inquiry text, taxpayer references and answers stay unreadable and the role cannot write.
    """
    grant_dispatcher_column_reads(connection, role, INQUIRY_STATUS_TABLE, INQUIRY_STATUS_COLUMNS)


def grant_dispatcher_column_reads(connection, role, table_name, columns):
    table = f"public.{table_name}"
    connection.execute(
        sql.SQL("REVOKE ALL ON TABLE public.{} FROM {}").format(
            sql.Identifier(table_name), sql.Identifier(role)
        )
    )
    connection.execute(
        sql.SQL("GRANT SELECT ({}) ON TABLE public.{} TO {}").format(
            sql.SQL(", ").join(sql.Identifier(column) for column in columns),
            sql.Identifier(table_name),
            sql.Identifier(role),
        )
    )
    for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
        if connection.execute(
            "SELECT has_table_privilege(%s,%s,%s) AS allowed", (role, table, privilege)
        ).fetchone()["allowed"]:
            raise CaseError("cloud_bootstrap_role_elevated", 503)
    unexpected = connection.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name=%s "
        "AND ((NOT (column_name = ANY(%s)) "
        "AND has_column_privilege(%s, %s, column_name, 'SELECT')) "
        "OR has_column_privilege(%s, %s, column_name, 'INSERT') "
        "OR has_column_privilege(%s, %s, column_name, 'UPDATE'))",
        (table_name, list(columns), role, table, role, table, role, table),
    ).fetchone()
    if unexpected is not None:
        raise CaseError("cloud_bootstrap_role_elevated", 503)


def grant_representatives(connection, roles):
    table = sql.Identifier("public", REPRESENTATIVE_TABLE)
    portal = roles["portal"]
    readers = {roles["exchange"], DISPATCHER_ROLE, EXAMINER_ASSISTANT_ROLE}
    optional_roles = (
        DISPATCHER_ROLE,
        EXAMINER_JOURNEY_ROLE,
        TAXPAYER_HELP_ROLE,
        EXAMINER_ASSISTANT_ROLE,
    )
    existing_optional = connection.execute(
        "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)", (list(optional_roles),)
    ).fetchall()
    principals = (*roles.values(), *(row["rolname"] for row in existing_optional))
    connection.execute(sql.SQL("REVOKE ALL ON TABLE {} FROM PUBLIC").format(table))
    for role in principals:
        principal = sql.Identifier(role)
        connection.execute(sql.SQL("REVOKE ALL ON TABLE {} FROM {}").format(table, principal))
        if role == portal:
            connection.execute(
                sql.SQL("GRANT SELECT, INSERT, UPDATE ON TABLE {} TO {}").format(table, principal)
            )
        elif role in readers:
            connection.execute(
                sql.SQL("GRANT SELECT (case_id, route) ON TABLE {} TO {}").format(table, principal)
            )
    # A table-level SELECT would let a policy reader see the preparer's details.
    for role in principals:
        denied = ["DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"]
        if role != portal:
            denied.extend(("SELECT", "INSERT", "UPDATE"))
        for privilege in denied:
            if connection.execute(
                "SELECT has_table_privilege(%s, %s, %s) AS allowed",
                (role, f"public.{REPRESENTATIVE_TABLE}", privilege),
            ).fetchone()["allowed"]:
                raise CaseError("cloud_bootstrap_role_elevated", 503)
        if role != portal:
            allowed_columns = ["case_id", "route"] if role in readers else []
            unexpected = connection.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name=%s "
                "AND NOT (column_name = ANY(%s)) "
                "AND has_column_privilege(%s, %s, column_name, 'SELECT')",
                (REPRESENTATIVE_TABLE, allowed_columns, role, f"public.{REPRESENTATIVE_TABLE}"),
            ).fetchone()
            if unexpected is not None:
                raise CaseError("cloud_bootstrap_role_elevated", 503)


def grant_return_challenges(connection, portal_role, roles):
    """Challenge state is reachable by the portal only; no role can delete or truncate it.

    The audit table is append-only. Every other role keeps no access at all, so token hashes
    are unreadable to the agent exchange, dispatcher, publisher, roster and supervisor.
    """

    def statement(template, *names):
        connection.execute(sql.SQL(template).format(*(sql.Identifier(name) for name in names)))

    for table, privileges in RETURN_CHALLENGE_PRIVILEGES.items():
        for role in roles:
            if role != portal_role:
                statement("REVOKE ALL ON TABLE public.{} FROM {}", table, role)
        statement(f"GRANT {privileges} ON TABLE public.{{}} TO {{}}", table, portal_role)
    forbidden = {
        "return_challenges": ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
        "return_challenge_audit": ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
        "face_proofing_transactions": ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
        "face_proofing_audit": ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
        "biometric_consents": ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
        "face_proofing_drafts": ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
        "face_proofing_draft_attempts": ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
        "representative_authorizations": ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
        "representative_audit": ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
        "pa40_signatures": ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    }
    for role in roles:
        for table, denied in forbidden.items():
            checked = denied if role == portal_role else ("SELECT", "INSERT", "UPDATE", *denied)
            for privilege in checked:
                if connection.execute(
                    "SELECT has_table_privilege(%s,%s,%s) AS allowed",
                    (role, f"public.{table}", privilege),
                ).fetchone()["allowed"]:
                    raise CaseError("cloud_bootstrap_role_elevated", 503)


def grant_release_evidence(connection):
    """Migrations never grant, so the 021 tables need SELECT and INSERT only.

    Rows are append-only: a changed result is a new row, so no role may update, delete or
    truncate them. Roles never receive more than the bootstrap gives them on other tables.
    """

    def statement(template, *names):
        connection.execute(sql.SQL(template).format(*(sql.Identifier(name) for name in names)))

    for role in RELEASE_EVIDENCE_ROLES:
        for table in RELEASE_EVIDENCE_TABLES:
            statement("GRANT SELECT,INSERT ON TABLE public.{} TO {}", table, role)
    for role in RELEASE_EVIDENCE_ROLES:
        for table in RELEASE_EVIDENCE_TABLES:
            for privilege in ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                if connection.execute(
                    "SELECT has_table_privilege(%s,%s,%s) AS allowed",
                    (role, f"public.{table}", privilege),
                ).fetchone()["allowed"]:
                    raise CaseError("cloud_bootstrap_role_elevated", 503)


def grant_examiner_journey(connection, database_name, role):
    """Column-limited reads, plus insert-only decision bindings and audit; no other writes."""
    grant_limited(
        connection, database_name, role, EXAMINER_JOURNEY_COLUMNS, EXAMINER_JOURNEY_WRITES
    )


def grant_taxpayer_help(connection, database_name, role):
    """Help reads a narrow case projection and writes only its own request/reply/inquiry rows."""
    grant_limited(connection, database_name, role, TAXPAYER_HELP_COLUMNS, TAXPAYER_HELP_WRITES)


def grant_examiner_assistant(connection, database_name, role):
    """Package assembly and exchange state only; no case-decision, hold or ledger writes."""
    grant_limited(
        connection,
        database_name,
        role,
        EXAMINER_ASSISTANT_COLUMNS,
        EXAMINER_ASSISTANT_WRITES,
        EXAMINER_ASSISTANT_UPDATE_COLUMNS,
    )


def grant_limited(
    connection, database_name, role, select_columns, table_privileges, update_columns=None
):
    if {
        row["name"]
        for row in connection.execute(
            "SELECT c.relname AS name FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f')"
        ).fetchall()
    } != expected_tables():
        raise CaseError("cloud_bootstrap_unexpected_schema", 503)

    def statement(template, *names):
        connection.execute(sql.SQL(template).format(*(sql.Identifier(name) for name in names)))

    statement("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}", role)
    statement("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {}", role)
    statement("GRANT CONNECT ON DATABASE {} TO {}", database_name, role)
    statement("GRANT USAGE ON SCHEMA public TO {}", role)
    for table, columns in select_columns.items():
        connection.execute(
            sql.SQL("GRANT SELECT ({}) ON TABLE public.{} TO {}").format(
                sql.SQL(",").join(sql.Identifier(column) for column in columns),
                sql.Identifier(table),
                sql.Identifier(role),
            )
        )
    for table, columns in (update_columns or {}).items():
        connection.execute(
            sql.SQL("GRANT UPDATE ({}) ON TABLE public.{} TO {}").format(
                sql.SQL(",").join(sql.Identifier(column) for column in columns),
                sql.Identifier(table),
                sql.Identifier(role),
            )
        )
    for table, privileges in table_privileges.items():
        connection.execute(
            sql.SQL("GRANT {} ON TABLE public.{} TO {}").format(
                sql.SQL(privileges), sql.Identifier(table), sql.Identifier(role)
            )
        )
    row = connection.execute(
        "SELECT rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls "
        "FROM pg_catalog.pg_roles WHERE rolname=%s",
        (role,),
    ).fetchone()
    if row is None or any(row.values()):
        raise CaseError("cloud_bootstrap_role_elevated", 503)
    if connection.execute(
        "SELECT has_schema_privilege(%s,'public','CREATE') AS allowed", (role,)
    ).fetchone()["allowed"]:
        raise CaseError("cloud_bootstrap_role_elevated", 503)
    for table in sorted(expected_tables()):
        granted = {item.strip() for item in table_privileges.get(table, "").split(",")}
        for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
            if privilege in granted:
                continue
            if connection.execute(
                "SELECT has_table_privilege(%s,%s,%s) AS allowed",
                (role, f"public.{table}", privilege),
            ).fetchone()["allowed"]:
                raise CaseError("cloud_bootstrap_role_elevated", 503)


def grant_dispatcher(connection, database_name, role):
    """Same data access as the exchange identity; protected tables stay read-only."""
    tables = expected_tables()
    actual = {
        row["name"]
        for row in connection.execute(
            "SELECT c.relname AS name FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f')"
        ).fetchall()
    }
    if actual != tables:
        raise CaseError("cloud_bootstrap_unexpected_schema", 503)
    database_sequences = sequences(connection)
    if any(row["table_name"] not in tables for row in database_sequences):
        raise CaseError("cloud_bootstrap_unexpected_sequence", 503)

    def statement(template, *names):
        connection.execute(sql.SQL(template).format(*(sql.Identifier(name) for name in names)))

    statement("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}", role)
    statement("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {}", role)
    statement("GRANT CONNECT ON DATABASE {} TO {}", database_name, role)
    statement("GRANT USAGE ON SCHEMA public TO {}", role)
    for table in sorted(tables - RETURN_CHALLENGE_PRIVILEGES.keys()):
        privileges = "SELECT" if table in PROTECTED_TABLES else "SELECT,INSERT,UPDATE,DELETE"
        statement(f"GRANT {privileges} ON TABLE public.{{}} TO {{}}", table, role)
    for sequence in database_sequences:
        statement("GRANT USAGE,SELECT ON SEQUENCE public.{} TO {}", sequence["name"], role)
    row = connection.execute(
        "SELECT rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls "
        "FROM pg_catalog.pg_roles WHERE rolname=%s",
        (role,),
    ).fetchone()
    if row is None or any(row.values()):
        raise CaseError("cloud_bootstrap_role_elevated", 503)
    if connection.execute(
        "SELECT has_schema_privilege(%s,'public','CREATE') AS allowed", (role,)
    ).fetchone()["allowed"]:
        raise CaseError("cloud_bootstrap_role_elevated", 503)
    for table in PROTECTED_TABLES:
        for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
            if connection.execute(
                "SELECT has_table_privilege(%s,%s,%s) AS allowed",
                (role, f"public.{table}", privilege),
            ).fetchone()["allowed"]:
                raise CaseError("cloud_bootstrap_role_elevated", 503)
    grant_dispatcher_face_status(connection, role)
    grant_dispatcher_inquiry_status(connection, role)


def main():
    parser = argparse.ArgumentParser(description="Initialize the new Azure-only Filewize database")
    parser.add_argument("--expected-server", required=True)
    parser.add_argument("--dispatcher-principal-id", type=UUID)
    parser.add_argument("--examiner-journey-principal-id", type=UUID)
    parser.add_argument("--taxpayer-help-principal-id", type=UUID)
    parser.add_argument("--examiner-assistant-principal-id", type=UUID)
    for purpose in ROLES:
        parser.add_argument(f"--{purpose}-principal-id", type=UUID)
    parser.add_argument("--grant-release-evidence", action="store_true")
    args = parser.parse_args()
    if args.grant_release_evidence:
        if any(
            getattr(args, name) is not None
            for name in (
                "dispatcher_principal_id",
                "examiner_journey_principal_id",
                "taxpayer_help_principal_id",
                "examiner_assistant_principal_id",
            )
        ) or any(getattr(args, f"{purpose}_principal_id") for purpose in ROLES):
            parser.error("--grant-release-evidence cannot be combined with principal IDs")
        add_release_evidence_grants(Settings(), args.expected_server)
        print("Release evidence tables granted SELECT and INSERT only.")
        return
    addons = [
        args.dispatcher_principal_id,
        args.examiner_journey_principal_id,
        args.taxpayer_help_principal_id,
        args.examiner_assistant_principal_id,
    ]
    if sum(value is not None for value in addons) > 1:
        parser.error("Add each add-on role separately")
    if any(value is not None for value in addons):
        if any(getattr(args, f"{purpose}_principal_id") for purpose in ROLES):
            parser.error("Add-on principal IDs cannot be combined with initial bootstrap")
        if args.dispatcher_principal_id:
            add_dispatcher(Settings(), args.expected_server, args.dispatcher_principal_id)
            print("Dispatcher database role ensured; it remains non-admin.")
        elif args.taxpayer_help_principal_id:
            add_taxpayer_help(Settings(), args.expected_server, args.taxpayer_help_principal_id)
            print("Taxpayer help database role ensured; it is column-limited and non-admin.")
        elif args.examiner_assistant_principal_id:
            add_examiner_assistant(
                Settings(), args.expected_server, args.examiner_assistant_principal_id
            )
            print("Examiner assistant database role ensured; it cannot write decisions or holds.")
        else:
            add_examiner_journey(
                Settings(), args.expected_server, args.examiner_journey_principal_id
            )
            print("Examiner journey database role ensured; it is read-only and non-admin.")
        return
    if not all(getattr(args, f"{purpose}_principal_id") for purpose in ROLES):
        parser.error("All initial application principal IDs are required")
    bootstrap(
        Settings(),
        args.expected_server,
        {purpose: getattr(args, f"{purpose}_principal_id") for purpose in ROLES},
    )
    print("Azure database initialized; application identities remain non-admin.")


if __name__ == "__main__":
    main()
