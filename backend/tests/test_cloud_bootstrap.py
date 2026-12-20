from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from conftest import EXAMINER
from filewize.cases import Cases
from filewize.cloud.bootstrap import (
    ROLES,
    bootstrap,
    check_empty_database,
    ensure_principals,
    grant_dispatcher,
    grant_dispatcher_face_status,
    grant_examiner_assistant,
    grant_permissions,
    grant_representatives,
)
from filewize.config import Settings
from filewize.errors import CaseError
from filewize.examiner_notifications import publish_once
from filewize.supervisor import SupervisorLedger
from psycopg import errors, sql
from test_cases import filing
from test_supervisor import action, command


class RoleDatabase:
    def __init__(self, database, role):
        self.database = database
        self.settings = database.settings
        self.role = role

    @contextmanager
    def transaction(self):
        with self.database.transaction() as connection:
            connection.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(self.role)))
            yield connection


@pytest.fixture
def cloud_roles(database):
    suffix = uuid4().hex[:12]
    roles = {purpose: f"test_{purpose}_{suffix}" for purpose in ROLES}
    with database.transaction() as connection:
        for role in roles.values():
            connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        database_name = connection.execute("SELECT current_database() AS name").fetchone()["name"]
        grant_permissions(connection, database_name, roles)
    return {purpose: RoleDatabase(database, role) for purpose, role in roles.items()}


def test_cloud_roles_support_submission_publishing_and_supervision(
    database, principal, cloud_roles
):
    project_id = uuid4()
    database.settings.supervisor_project_id = project_id
    with database.transaction() as connection:
        connection.execute("TRUNCATE supervisor_project CASCADE")
        connection.execute("INSERT INTO supervisor_project(project_id) VALUES (%s)", (project_id,))

    case, created = Cases(cloud_roles["portal"]).submit(principal, filing(), uuid4())
    assert created
    sent = []
    assert publish_once(cloud_roles["publisher"], MagicMock(), sent.append) == "published"
    assert sent[0].case_id == case.case_id

    ledger = SupervisorLedger(cloud_roles["supervisor"])
    assert ledger.snapshots()[0].submission.case.case_id == case.case_id
    result = ledger.apply(command(ledger, case, action(case), EXAMINER))
    assert result == {"status": "recorded", "code": "supervisor_action_recorded"}
    assert len(ledger.snapshots()[0].escalations) == 1


@pytest.mark.parametrize(
    ("purpose", "statement"),
    [
        ("portal", "UPDATE examiner_roster SET eligible=false"),
        ("exchange", "UPDATE schema_migrations SET sha256='bad'"),
        ("publisher", "SELECT * FROM cases"),
        ("roster", "SELECT * FROM cases"),
        ("supervisor", "UPDATE supervisor_assignments SET record_version=1"),
        ("supervisor", "UPDATE cases SET examiner_id=examiner_id"),
    ],
)
def test_cloud_roles_cannot_cross_their_privilege_boundaries(cloud_roles, purpose, statement):
    with pytest.raises(errors.InsufficientPrivilege):
        with cloud_roles[purpose].transaction() as connection:
            connection.execute(statement)


PORTAL_ONLY_TABLES = (
    "return_challenges",
    "return_challenge_audit",
    "face_proofing_transactions",
    "face_proofing_audit",
    "biometric_consents",
    "face_proofing_drafts",
    "face_proofing_draft_attempts",
    "representative_authorizations",
    "representative_audit",
    "pa40_signatures",
)


def test_return_challenge_and_face_state_is_reachable_by_the_portal_only(database, cloud_roles):
    with cloud_roles["portal"].transaction() as connection:
        for table in PORTAL_ONLY_TABLES:
            connection.execute(f"SELECT * FROM {table}")
    for purpose in ("exchange", "publisher", "roster", "supervisor"):
        for table in PORTAL_ONLY_TABLES:
            with pytest.raises(errors.InsufficientPrivilege):
                with cloud_roles[purpose].transaction() as connection:
                    connection.execute(f"SELECT * FROM {table}")
    for statement in (
        "DELETE FROM return_challenges",
        "TRUNCATE return_challenge_audit",
        "UPDATE return_challenge_audit SET actor='x'",
        "DELETE FROM face_proofing_transactions",
        "TRUNCATE face_proofing_audit",
        "UPDATE face_proofing_audit SET actor='x'",
        "UPDATE biometric_consents SET actor='x'",
        "DELETE FROM biometric_consents",
        "DELETE FROM representative_authorizations",
        "UPDATE representative_audit SET actor='x'",
        "TRUNCATE representative_audit",
        "UPDATE pa40_signatures SET method='typed'",
        "DELETE FROM pa40_signatures",
    ):
        with pytest.raises(errors.InsufficientPrivilege):
            with cloud_roles["portal"].transaction() as connection:
                connection.execute(statement)


def test_dispatcher_gets_no_return_challenge_access(database):
    role = f"test_dispatcher_{uuid4().hex[:12]}"
    with database.transaction() as connection:
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        database_name = connection.execute("SELECT current_database() AS name").fetchone()["name"]
        grant_dispatcher(connection, database_name, role)
    with pytest.raises(errors.InsufficientPrivilege):
        with RoleDatabase(database, role).transaction() as connection:
            connection.execute("SELECT * FROM return_challenges")


def test_representative_upgrade_grants_only_portal_writes_and_policy_projection(
    database, principal, cloud_roles
):
    from filewize.representatives import (
        ATTESTATION_VERSION,
        RepresentativeRequest,
        build_taxpayer_representatives,
    )

    roles = {purpose: role.role for purpose, role in cloud_roles.items()}
    with database.transaction() as connection:
        for role in (roles["portal"], roles["exchange"]):
            connection.execute(
                sql.SQL("REVOKE ALL ON TABLE case_representatives FROM {}").format(
                    sql.Identifier(role)
                )
            )
        grant_representatives(connection, roles)
        grant_representatives(connection, roles)

    portal = cloud_roles["portal"]
    case, _ = Cases(portal).submit(principal, filing(), uuid4())
    status = build_taxpayer_representatives(portal).record(
        principal,
        case.case_id,
        RepresentativeRequest(
            preparer_name="Demo Preparer",
            credential_ref="DEMO-01",
            attestation_version=ATTESTATION_VERSION,
            attestation_accepted=True,
        ),
    )
    assert status.route == "attested_only"
    exchange = cloud_roles["exchange"]
    with exchange.transaction() as connection:
        row = connection.execute(
            "SELECT route FROM case_representatives WHERE case_id=%s", (case.case_id,)
        ).fetchone()
        assert row["route"] == "attested_only"

    for role, statement in (
        (exchange, "SELECT preparer_name FROM case_representatives"),
        (exchange, "UPDATE case_representatives SET route='taxpayer_authorized'"),
        (portal, "DELETE FROM case_representatives"),
        (cloud_roles["publisher"], "SELECT route FROM case_representatives"),
    ):
        with pytest.raises(errors.InsufficientPrivilege), role.transaction() as connection:
            connection.execute(statement)


def test_examiner_assistant_reads_representative_route_but_not_preparer_details(
    database, cloud_roles, monkeypatch
):
    role = f"test_examiner_assistant_{uuid4().hex[:12]}"
    monkeypatch.setattr("filewize.cloud.bootstrap.EXAMINER_ASSISTANT_ROLE", role)
    roles = {purpose: db.role for purpose, db in cloud_roles.items()}
    with database.transaction() as connection:
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        name = connection.execute("SELECT current_database() AS name").fetchone()["name"]
        grant_examiner_assistant(connection, name, role)
        grant_representatives(connection, roles)
    restricted = RoleDatabase(database, role)
    with restricted.transaction() as connection:
        connection.execute("SELECT route FROM case_representatives")
    for statement in (
        "SELECT preparer_name FROM case_representatives",
        "SELECT * FROM case_representatives",
        "UPDATE case_representatives SET route=route",
    ):
        with pytest.raises(errors.InsufficientPrivilege), restricted.transaction() as connection:
            connection.execute(statement)


def test_roster_identity_can_refresh_without_case_access(database, cloud_roles):
    with cloud_roles["roster"].transaction() as connection:
        connection.execute("SELECT position FROM examiner_assignment_cursor FOR UPDATE")
        connection.execute("UPDATE examiner_roster SET eligible=false")
        connection.execute(
            "INSERT INTO examiner_roster VALUES (%s,now(),true,'entra_role_assignment')",
            (uuid4(),),
        )
    with database.transaction() as connection:
        assert (
            connection.execute(
                "SELECT count(*) AS n FROM examiner_roster WHERE eligible"
            ).fetchone()["n"]
            == 1
        )


def test_dispatcher_role_updates_delivery_state_but_not_protected_tables(database):
    role = f"test_dispatcher_{uuid4().hex[:12]}"
    with database.transaction() as connection:
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        database_name = connection.execute("SELECT current_database() AS name").fetchone()["name"]
        grant_dispatcher(connection, database_name, role)
        grant_dispatcher(connection, database_name, role)
    dispatcher = RoleDatabase(database, role)
    with dispatcher.transaction() as connection:
        connection.execute("SELECT * FROM agent_delivery_work")
        connection.execute("UPDATE agent_delivery_work SET attempts=attempts")
    for statement in (
        "UPDATE examiner_roster SET eligible=false",
        "UPDATE schema_migrations SET sha256='bad'",
        "UPDATE supervisor_assignments SET record_version=1",
    ):
        with pytest.raises(errors.InsufficientPrivilege):
            with dispatcher.transaction() as connection:
                connection.execute(statement)


def test_dispatcher_reads_camera_status_only_and_keeps_it_after_regrants(database):
    from filewize.agent_delivery import _camera_settled
    from filewize.cloud.bootstrap import grant_return_challenges

    role = f"test_dispatcher_{uuid4().hex[:12]}"
    portal = f"test_portal_{uuid4().hex[:12]}"
    with database.transaction() as connection:
        for name in (role, portal):
            connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(name)))
        database_name = connection.execute("SELECT current_database() AS name").fetchone()["name"]
        grant_dispatcher(connection, database_name, role)
        # A later table-level revoke for the role must not leave it without the column grant.
        grant_return_challenges(connection, portal, (portal, role))
        grant_dispatcher_face_status(connection, role)
        grant_dispatcher_face_status(connection, role)
    dispatcher = RoleDatabase(database, role)
    with dispatcher.transaction() as connection:
        connection.execute(
            f"SELECT 1 FROM agent_delivery_work w WHERE {_camera_settled('w', True)}"
        )
        connection.execute("SELECT case_id, status, reasons FROM face_proofing_transactions")
    for statement in (
        "SELECT assertion_digest FROM face_proofing_transactions",
        "SELECT face_session_id FROM face_proofing_transactions",
        "SELECT * FROM face_proofing_transactions",
        "UPDATE face_proofing_transactions SET status='verified'",
        "DELETE FROM face_proofing_transactions",
        "INSERT INTO face_proofing_transactions(case_id) VALUES (gen_random_uuid())",
        "SELECT * FROM biometric_consents",
    ):
        with pytest.raises(errors.InsufficientPrivilege):
            with dispatcher.transaction() as connection:
                connection.execute(statement)


def test_dispatcher_reads_open_inquiry_status_only(database):
    from filewize.cloud.bootstrap import grant_dispatcher_inquiry_status

    role = f"test_dispatcher_{uuid4().hex[:12]}"
    with database.transaction() as connection:
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        database_name = connection.execute("SELECT current_database() AS name").fetchone()["name"]
        grant_dispatcher(connection, database_name, role)
        grant_dispatcher_inquiry_status(connection, role)
        grant_dispatcher_inquiry_status(connection, role)
    dispatcher = RoleDatabase(database, role)
    with dispatcher.transaction() as connection:
        connection.execute(
            "SELECT 1 FROM taxpayer_inquiries WHERE case_id=gen_random_uuid() AND status='open'"
        )
    for statement in (
        "SELECT * FROM taxpayer_inquiries",
        "SELECT taxpayer_id FROM taxpayer_inquiries",
        "UPDATE taxpayer_inquiries SET status='closed'",
        "DELETE FROM taxpayer_inquiries",
    ):
        with pytest.raises(errors.InsufficientPrivilege):
            with dispatcher.transaction() as connection:
                connection.execute(statement)


def test_grant_permissions_can_be_repeated_without_broadening_roles(database, cloud_roles):
    roles = {purpose: role.role for purpose, role in cloud_roles.items()}
    with database.transaction() as connection:
        database_name = connection.execute("SELECT current_database() AS name").fetchone()["name"]
        grant_permissions(connection, database_name, roles)
    with pytest.raises(errors.InsufficientPrivilege):
        with cloud_roles["publisher"].transaction() as connection:
            connection.execute("SELECT * FROM cases")


def test_bootstrap_refuses_unrelated_or_nonempty_database(database, principal):
    with database.transaction() as connection:
        tables = [
            row["tablename"]
            for row in connection.execute(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname='public'"
            ).fetchall()
            if row["tablename"]
            not in {
                "schema_migrations",
                "examiner_assignment_cursor",
                "examiner_roster",
                "supervisor_project",
            }
        ]
        connection.execute(
            sql.SQL("TRUNCATE {} CASCADE").format(
                sql.SQL(", ").join(sql.Identifier(table) for table in tables)
            )
        )
    check_empty_database(database)
    with database.transaction() as connection:
        connection.execute("CREATE TABLE public.test_unrelated_cloud_bootstrap(id int)")
    try:
        with pytest.raises(CaseError, match="cloud_bootstrap_unexpected_schema"):
            check_empty_database(database)
    finally:
        with database.transaction() as connection:
            connection.execute("DROP TABLE public.test_unrelated_cloud_bootstrap")
    Cases(database).submit(principal, filing(), uuid4())
    with pytest.raises(CaseError, match="cloud_bootstrap_database_not_empty"):
        check_empty_database(database)


@pytest.mark.parametrize(
    ("create", "cleanup", "error"),
    [
        (
            "CREATE SCHEMA test_cloud_unrelated",
            "DROP SCHEMA test_cloud_unrelated",
            "cloud_bootstrap_unexpected_schema",
        ),
        (
            "CREATE SEQUENCE public.test_cloud_unrelated",
            "DROP SEQUENCE public.test_cloud_unrelated",
            "cloud_bootstrap_unexpected_sequence",
        ),
        (
            "CREATE FUNCTION public.test_cloud_unrelated() RETURNS integer "
            "LANGUAGE sql AS 'SELECT 1'",
            "DROP FUNCTION public.test_cloud_unrelated()",
            "cloud_bootstrap_unexpected_schema",
        ),
    ],
)
def test_bootstrap_rejects_other_database_objects_before_migration(
    database, create, cleanup, error
):
    with database.transaction() as connection:
        connection.execute("TRUNCATE supervisor_commands")
        connection.execute(create)
    try:
        with pytest.raises(CaseError, match=error):
            check_empty_database(database)
    finally:
        with database.transaction() as connection:
            connection.execute(cleanup)


def test_bootstrap_rejects_local_or_inconsistent_targets_before_opening_database(monkeypatch):
    database = MagicMock()
    monkeypatch.setattr("filewize.cloud.bootstrap.Database", database)
    ids = {purpose: uuid4() for purpose in ROLES}
    local = Settings(_env_file=None, database_url="postgresql://localhost/filewize")
    with pytest.raises(CaseError, match="cloud_bootstrap_target_invalid"):
        bootstrap(local, "anything.postgres.database.azure.com", ids)
    managed = Settings(
        _env_file=None,
        database_host="new.postgres.database.azure.com",
        database_name="filewize",
        database_user="admin",
        database_identity_client_id=uuid4(),
        tenant_id=uuid4(),
    )
    with pytest.raises(CaseError, match="cloud_bootstrap_target_invalid"):
        bootstrap(managed, "different.postgres.database.azure.com", ids)
    ids["roster"] = ids["portal"]
    with pytest.raises(CaseError, match="cloud_bootstrap_identities_invalid"):
        bootstrap(managed, managed.database_host, ids)
    database.assert_not_called()


def test_existing_entra_role_must_match_exact_identity_and_tenant():
    ids = {purpose: uuid4() for purpose in ROLES}
    tenant = uuid4()
    connection = MagicMock()
    connection.execute.return_value.fetchall.return_value = [
        {
            "role_name": ROLES["portal"],
            "principal_type": "service",
            "object_id": str(uuid4()),
            "tenant_id": str(tenant),
            "is_mfa": 0,
            "is_admin": 0,
        }
    ]
    with pytest.raises(CaseError, match="cloud_bootstrap_identity_conflict"):
        ensure_principals(connection, tenant, ids)
    assert connection.execute.call_count == 1


def test_new_entra_roles_are_created_by_object_id_as_non_admin():
    ids = {purpose: uuid4() for purpose in ROLES}
    connection = MagicMock()
    connection.execute.side_effect = [
        SimpleNamespace(fetchall=lambda: []),
        *[result for _ in ROLES for result in (SimpleNamespace(fetchone=lambda: None), None)],
    ]
    ensure_principals(connection, uuid4(), ids)
    created = [
        call.args[1]
        for call in connection.execute.call_args_list
        if "pgaadauth_create_principal_with_oid" in call.args[0]
    ]
    assert created == [(ROLES[purpose], str(ids[purpose])) for purpose in ROLES]
