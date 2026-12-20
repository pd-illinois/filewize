import argparse
import json
import logging
import time
from contextlib import ExitStack
from pathlib import Path
from uuid import UUID

import uvicorn
from azure.core.exceptions import AzureError
from azure.identity import AzureCliCredential, ManagedIdentityCredential
from psycopg import OperationalError
from pydantic import TypeAdapter

from filewize.api import create_app
from filewize.azure_adapters import AzureExchange
from filewize.config import Settings
from filewize.contracts import (
    AgentReport,
    AuthorizationRequest,
    CaseCommand,
    CaseSnapshot,
    ExecutionAuthorized,
    ExecutionReceipt,
    HumanDecisionRecorded,
    HumanDecisionRequest,
    PolicyDecision,
    ProgressResult,
    ReconcileRequest,
    ResultAcknowledgment,
    RiskAssessment,
    SimulatedReceipt,
    SnapshotReady,
    SnapshotRequest,
    VerificationAssessment,
)
from filewize.db import Database
from filewize.exchange import consume_once, relay_once
from filewize.hybrid import HybridLedger


def authority_exchange_credential(
    tenant_id: UUID | None, managed_identity_client_id: UUID | None
) -> AzureCliCredential | ManagedIdentityCredential:
    if managed_identity_client_id is not None:
        return ManagedIdentityCredential(client_id=str(managed_identity_client_id))
    if tenant_id is None:
        raise ValueError("A tenant ID is required for local Azure CLI authentication")
    return AzureCliCredential(tenant_id=str(tenant_id))


def main():
    parser = argparse.ArgumentParser(prog="filewize")
    parser.add_argument(
        "command",
        choices=[
            "migrate",
            "serve",
            "exchange",
            "schema",
            "agent-consume",
            "authority-exchange",
            "help-exchange",
            "examiner-exchange",
            "agent-dispatch",
            "fraud-mcp",
            "verification-mcp",
            "examiner-backfill",
            "examiner-publish",
            "sync-examiners",
            "supervisor-init",
            "supervisor-sync",
            "auto-release-notify",
            "seed-taxpayer-profiles",
        ],
    )
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--taxpayer-id", type=UUID, action="append", default=[])
    parser.add_argument("--persona")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument(
        "--role", choices=["FraudScoring", "Verification", "ExaminerAssistant", "TaxpayerHelp"]
    )
    parser.add_argument("--workload-id", type=UUID)
    parser.add_argument("--operator-id", type=UUID)
    parser.add_argument("--authority-requests")
    parser.add_argument("--authority-replies")
    parser.add_argument("--managed-identity-client-id", type=UUID)
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # Do not enable HTTP wire logging or SDK content capture.
    logging.getLogger("azure").setLevel(logging.WARNING)
    settings = Settings()
    database = Database(settings)
    if args.command == "migrate":
        database.migrate()
    elif args.command == "supervisor-init":
        from filewize.errors import CaseError
        from filewize.supervisor import SupervisorLedger

        if settings.supervisor_project_id is None:
            raise CaseError("supervisor_scope_not_configured", 503)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO supervisor_project(project_id) VALUES (%s) "
                "ON CONFLICT(singleton) DO NOTHING",
                (settings.supervisor_project_id,),
            )
            SupervisorLedger(database).scope(connection)
        print(json.dumps({"supervisor_scope_initialized": str(settings.supervisor_project_id)}))
    elif args.command == "supervisor-sync":
        from datetime import UTC, datetime, timedelta

        from azure.data.tables import TableServiceClient

        from filewize.cloud.supervisor import SupervisorProjection, synchronize
        from filewize.errors import CaseError
        from filewize.examiner_directory import directory_reader, eligible_examiners
        from filewize.protected_store import protected_store
        from filewize.supervisor import SupervisorLedger

        if settings.supervisor_project_id is None or not settings.table_account_url:
            raise CaseError("supervisor_scope_not_configured", 503)
        with (
            (
                ManagedIdentityCredential(client_id=str(settings.database_identity_client_id))
                if settings.database_identity_client_id
                else AzureCliCredential()
            ) as credential,
            directory_reader(settings) as read_directory,
            TableServiceClient(
                settings.table_account_url, credential=credential, logging_enable=False
            ) as tables,
            protected_store(settings) as store,
        ):
            table = tables.get_table_client(settings.table_name("SupervisorWorkbench"))
            projection = SupervisorProjection(table, store, settings.supervisor_project_id)
            refresh_at, names = datetime.min.replace(tzinfo=UTC), {}
            while True:
                try:
                    now = datetime.now(UTC)
                    if now >= refresh_at:
                        members = eligible_examiners(settings, read_directory)
                        if not members:
                            raise CaseError("examiner_assignment_not_configured", 503)
                        names = {}
                        for identity in sorted(members, key=str):
                            user = read_directory(f"users/{identity}?$select=id,displayName")
                            if user.get("id") != str(identity) or not user.get("displayName"):
                                raise CaseError("examiner_directory_profile_invalid", 503)
                            names[str(identity)] = user["displayName"]
                        refresh_at = now + timedelta(minutes=5)
                        table.upsert_entity(
                            {
                                "PartitionKey": str(settings.supervisor_project_id),
                                "RowKey": "roster",
                                "kind": "roster",
                                "members": json.dumps(
                                    [
                                        {"examiner_id": identity, "name": name}
                                        for identity, name in names.items()
                                    ]
                                ),
                                "expires_at": refresh_at.isoformat(),
                            }
                        )
                    synchronize(SupervisorLedger(database), projection, names)
                    logging.getLogger("filewize").info("supervisor_sync_complete")
                except (AzureError, OperationalError, CaseError) as error:
                    logging.getLogger("filewize").error(
                        "supervisor_sync_failed category=%s", type(error).__name__
                    )
                    if not args.watch:
                        raise
                if not args.watch:
                    break
                time.sleep(10)
    elif args.command == "sync-examiners":
        from filewize.examiner_directory import directory_reader, sync_roster

        with directory_reader(settings) as read_directory:
            count = sync_roster(database, read_directory)
        print(json.dumps({"eligible_examiners": count}))
    elif args.command == "auto-release-notify":
        from datetime import UTC, datetime

        from filewize.auto_release_notices import email_sender, send_next, teams_sender
        from filewize.cloud.claims import GraphMail
        from filewize.protected_store import protected_store

        with (
            (
                ManagedIdentityCredential(client_id=str(settings.database_identity_client_id))
                if settings.database_identity_client_id
                else AzureCliCredential()
            ) as credential,
            protected_store(settings) as store,
        ):
            senders = {
                "teams": teams_sender(),
                "email": email_sender(GraphMail(credential, settings)),
            }
            while True:
                try:
                    handled = send_next(
                        database,
                        store,
                        senders,
                        now=datetime.now(UTC),
                        workbench_origin=settings.workbench_origin,
                    )
                except (AzureError, OperationalError) as error:
                    logging.getLogger("filewize").warning(
                        "auto_release_notify_unavailable type=%s", type(error).__name__
                    )
                    if not args.watch:
                        raise
                    handled = False
                if not args.watch:
                    if not handled:
                        break
                elif not handled:
                    time.sleep(5)
    elif args.command == "seed-taxpayer-profiles":
        from datetime import UTC, datetime

        from filewize.synthetic_signals import PERSONAS, seed_profiles

        if not args.taxpayer_id or (args.persona and args.persona not in PERSONAS):
            parser.error("--taxpayer-id is required and --persona must be a known persona")
        with database.transaction() as connection:
            result = seed_profiles(
                connection, args.taxpayer_id, datetime.now(UTC), args.persona, args.refresh
            )
        print(json.dumps(result))
    elif args.command == "examiner-backfill":
        from datetime import UTC, datetime

        from filewize.examiner_notifications import stage_submission

        with database.transaction() as connection:
            rows = connection.execute(
                "SELECT c.*,o.payload FROM cases c JOIN outbox o ON o.case_id=c.case_id "
                "AND o.kind='case.submitted.v1' WHERE NOT EXISTS "
                "(SELECT 1 FROM examiner_submission_outbox n WHERE n.case_id=c.case_id) "
                "ORDER BY c.created_at LIMIT 100 FOR UPDATE OF c SKIP LOCKED"
            ).fetchall()
            for row in rows:
                stage_submission(
                    connection,
                    row,
                    CaseCommand.model_validate(row["payload"]),
                    datetime.now(UTC),
                    notify=False,
                )
        print(json.dumps({"historical_projections_staged": len(rows), "notifications": False}))
    elif args.command == "examiner-publish":
        from azure.identity import DefaultAzureCredential
        from azure.servicebus import ServiceBusClient, ServiceBusMessage

        from filewize.errors import CaseError
        from filewize.examiner_notifications import publish_once
        from filewize.protected_store import protected_store

        if not settings.examiner_notification_queue or not settings.servicebus_namespace:
            raise CaseError("claim_notifications_not_configured", 503)
        while True:
            try:
                with (
                    DefaultAzureCredential(
                        exclude_interactive_browser_credential=True
                    ) as credential,
                    ServiceBusClient(settings.servicebus_namespace, credential) as client,
                    client.get_queue_sender(settings.examiner_notification_queue) as sender,
                    protected_store(settings) as store,
                ):

                    def send_notification(event):
                        sender.send_messages(
                            ServiceBusMessage(
                                event.model_dump_json(),
                                message_id=str(event.event_id),
                                correlation_id=str(event.case_id),
                                content_type="application/json",
                                subject=event.kind,
                            ),
                            timeout=10,
                        )

                    while True:
                        outcome = publish_once(database, store, send_notification)
                        logging.getLogger("filewize").info("examiner_publish outcome=%s", outcome)
                        if not args.watch:
                            return
                        time.sleep(2)
            except (AzureError, OperationalError):
                logging.getLogger("filewize").warning("examiner_publish_unavailable")
                if not args.watch:
                    raise
                time.sleep(5)
    elif args.command == "serve":
        uvicorn.run(create_app(settings), host="127.0.0.1", port=8000, access_log=False)
    elif args.command == "schema":
        from filewize.examiner_notifications import ClaimNotificationEvent, ExaminerSubmission
        from filewize.supervisor import SupervisorCommand, SupervisorSnapshot

        path = Path("contracts") / "openapi.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(
            json.dumps(create_app(settings).openapi(), indent=2) + "\n", encoding="utf-8"
        )
        message_schema = TypeAdapter(
            CaseCommand
            | ProgressResult
            | AgentReport
            | ResultAcknowledgment
            | SnapshotRequest
            | SnapshotReady
            | AuthorizationRequest
            | ExecutionAuthorized
            | ExecutionReceipt
            | ReconcileRequest
            | HumanDecisionRequest
            | HumanDecisionRecorded
            | ClaimNotificationEvent
        ).json_schema()
        assessment_schema = TypeAdapter(RiskAssessment | VerificationAssessment).json_schema()
        for name, schema in [
            ("messages.schema.json", message_schema),
            ("assessments.schema.json", assessment_schema),
            (
                "supervisor.schema.json",
                TypeAdapter(SupervisorCommand | SupervisorSnapshot).json_schema(),
            ),
            (
                "protected.schema.json",
                TypeAdapter(
                    CaseSnapshot
                    | PolicyDecision
                    | SimulatedReceipt
                    | ExecutionAuthorized
                    | ExaminerSubmission
                ).json_schema(),
            ),
        ]:
            path.with_name(name).write_text(json.dumps(schema, indent=2) + "\n", encoding="utf-8")
    elif args.command == "authority-exchange":
        from filewize_agents.contracts import Role

        from filewize.agent_authority import AgentAuthority
        from filewize.agent_exchange import AuthorityProcessor, RoleQueueTransport
        from filewize.agent_exchange import consume_once as consume_authority
        from filewize.release_facts import build_release_service

        if not all(
            (
                args.role,
                args.workload_id,
                args.operator_id,
                args.authority_requests,
                args.authority_replies,
                settings.tenant_id,
                settings.servicebus_namespace,
            )
        ):
            parser.error(
                "Authority role, workload, operator, queue names, tenant and namespace required"
            )
        role = Role(args.role)
        processor = AuthorityProcessor(
            AgentAuthority(
                database,
                workloads={role: args.workload_id},
                operations_owner=args.operator_id,
                release_service_factory=build_release_service,
            )
        )
        while True:
            try:
                with (
                    authority_exchange_credential(
                        settings.tenant_id, args.managed_identity_client_id
                    ) as credential,
                    RoleQueueTransport(
                        namespace=settings.servicebus_namespace,
                        requests=args.authority_requests,
                        replies=args.authority_replies,
                        credential=credential,
                    ) as transport,
                ):
                    logging.getLogger("filewize").info(
                        "authority_exchange_connected business_acknowledgment=not_inferred"
                    )
                    while True:
                        consume_authority(processor, transport, queue_role=role)
                        if not args.watch:
                            return
                        time.sleep(1)
            except (OperationalError, AzureError):
                logging.getLogger("filewize").error("authority_exchange_pending")
                if not args.watch:
                    raise
                time.sleep(5)
    elif args.command == "help-exchange":
        from filewize.agent_exchange import RoleQueueTransport
        from filewize.help_service import HelpService, consume_help_once

        if not all(
            (
                args.workload_id,
                args.authority_requests,
                args.authority_replies,
                settings.tenant_id,
                settings.servicebus_namespace,
            )
        ):
            parser.error("Help workload, queue names, tenant and namespace required")
        service = HelpService(database)
        while True:
            try:
                with (
                    authority_exchange_credential(
                        settings.tenant_id, args.managed_identity_client_id
                    ) as credential,
                    RoleQueueTransport(
                        namespace=settings.servicebus_namespace,
                        requests=args.authority_requests,
                        replies=args.authority_replies,
                        credential=credential,
                    ) as transport,
                ):
                    logging.getLogger("filewize").info("help_exchange_connected")
                    while True:
                        consume_help_once(service, transport, workload=args.workload_id)
                        if not args.watch:
                            return
                        time.sleep(1)
            except (OperationalError, AzureError):
                logging.getLogger("filewize").error("help_exchange_pending")
                if not args.watch:
                    raise
                time.sleep(5)
    elif args.command == "examiner-exchange":
        from filewize.agent_exchange import RoleQueueTransport
        from filewize.examiner_exchange import ExaminerAssistantService, consume_examiner_once

        if not all(
            (
                args.workload_id,
                args.authority_requests,
                args.authority_replies,
                settings.tenant_id,
                settings.servicebus_namespace,
            )
        ):
            parser.error("Examiner workload, queue names, tenant and namespace required")
        service = ExaminerAssistantService(database)
        while True:
            try:
                with (
                    authority_exchange_credential(
                        settings.tenant_id, args.managed_identity_client_id
                    ) as credential,
                    RoleQueueTransport(
                        namespace=settings.servicebus_namespace,
                        requests=args.authority_requests,
                        replies=args.authority_replies,
                        credential=credential,
                    ) as transport,
                ):
                    logging.getLogger("filewize").info("examiner_exchange_connected")
                    while True:
                        consume_examiner_once(service, transport, workload=args.workload_id)
                        if not args.watch:
                            return
                        time.sleep(1)
            except (OperationalError, AzureError):
                logging.getLogger("filewize").error("examiner_exchange_pending")
                if not args.watch:
                    raise
                time.sleep(5)
    elif args.command == "agent-dispatch":
        from filewize.cloud.agent_dispatcher import Dispatcher

        with (
            ManagedIdentityCredential(client_id=str(settings.database_identity_client_id))
            if settings.database_identity_client_id
            else AzureCliCredential(
                tenant_id=str(settings.tenant_id) if settings.tenant_id else None
            ) as credential
        ):
            if not Dispatcher(settings, database, credential).run():
                raise SystemExit(1)
    elif args.command == "fraud-mcp":
        import uvicorn as mcp_server
        from filewize_agents.contracts import Role

        from filewize.agent_authority import AgentAuthority
        from filewize.fraud_mcp import EntraCallerVerifier, FraudToolService
        from filewize.fraud_mcp import create_app as create_mcp_app

        if not (
            settings.tenant_id
            and settings.agent_operations_owner
            and Role.FRAUD in settings.agent_workloads
            and settings.fraud_mcp_audience
            and settings.fraud_mcp_caller_object_ids
        ):
            parser.error(
                "Fraud MCP requires tenant, operations owner, Fraud workload, audience and callers"
            )
        authority = AgentAuthority(
            database,
            workloads={Role.FRAUD: settings.agent_workloads[Role.FRAUD]},
            operations_owner=settings.agent_operations_owner,
        )
        service = FraudToolService(authority, settings.fraud_mcp_caller_object_ids)
        mcp_server.run(
            create_mcp_app(service, EntraCallerVerifier(settings)),
            host="0.0.0.0",  # container ingress terminates TLS
            port=args.port,
            log_level="warning",
            access_log=False,
        )
    elif args.command == "verification-mcp":
        import uvicorn as mcp_server
        from filewize_agents.contracts import Role

        from filewize.agent_authority import AgentAuthority
        from filewize.verification_mcp import (
            VerificationToolService,
            verification_verifier,
        )
        from filewize.verification_mcp import create_app as create_mcp_app

        if not (
            settings.tenant_id
            and settings.agent_operations_owner
            and Role.VERIFICATION in settings.agent_workloads
            and settings.verification_mcp_audience
            and settings.verification_mcp_caller_object_ids
        ):
            parser.error(
                "Verification MCP requires tenant, operations owner, Verification workload, "
                "audience and callers"
            )
        # Mirrors the dispatcher's build_authority so both transports run identical backend
        # logic. The release evaluator is bound; no release executor is, so release stays with
        # the case workflow.
        from filewize.release_facts import build_release_service

        authority = AgentAuthority(
            database,
            workloads={Role.VERIFICATION: settings.agent_workloads[Role.VERIFICATION]},
            operations_owner=settings.agent_operations_owner,
            release_service_factory=build_release_service,
        )
        service = VerificationToolService(authority, settings.verification_mcp_caller_object_ids)
        mcp_server.run(
            create_mcp_app(service, verification_verifier(settings)),
            host="0.0.0.0",  # container ingress terminates TLS
            port=args.port,
            log_level="warning",
            access_log=False,
        )
    elif args.command == "agent-consume":
        try:
            from filewize.agent_consumers import AgentConsumers
        except ModuleNotFoundError as exc:
            if exc.name != "filewize_agents":
                raise
            logger = logging.getLogger("filewize")
            logger.error("agent_contracts_not_installed")
            raise SystemExit(2) from None
        consumer = AgentConsumers(database)
        while True:
            outcome = consumer.consume()
            logging.getLogger("filewize").info("agent_consumer outcome=%s", outcome)
            if outcome == "idle":
                if not args.watch:
                    break
                time.sleep(2)
    elif args.command == "exchange":
        while True:
            try:
                with ExitStack() as stack:
                    logging.getLogger("filewize").info("exchange_connecting")
                    transport = stack.enter_context(AzureExchange(settings))
                    examiner = (
                        stack.enter_context(AzureExchange(settings, examiner=True))
                        if settings.examiner_queue
                        else None
                    )
                    logging.getLogger("filewize").info(
                        "exchange_connected business_acknowledgment=not_inferred"
                    )
                    while True:
                        HybridLedger(database, None).queue_reconciliation()
                        relay_once(database, transport)
                        consume_once(database, transport)
                        if examiner:
                            consume_once(database, examiner, channel="examiner")
                        if not args.watch:
                            return
                        time.sleep(2)
            except (OperationalError, AzureError):
                logging.getLogger("filewize").error("exchange_pending code=dependency_unavailable")
                if not args.watch:
                    raise
                time.sleep(5)


if __name__ == "__main__":
    main()
