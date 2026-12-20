import re
from typing import Literal
from urllib.parse import urlparse
from uuid import UUID

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from filewize.contracts import AgentRole


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FILEWIZE_",
        env_file=".env",
        extra="ignore",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    database_url: SecretStr | None = None
    database_host: str | None = None
    database_name: str | None = None
    database_user: str | None = None
    database_identity_client_id: UUID | None = None
    database_sslrootcert: str = "/etc/ssl/certs/ca-certificates.crt"
    tenant_id: UUID | None = None
    api_client_id: UUID | None = None
    examiner_id: UUID | None = None
    directory_identity_client_id: UUID | None = None
    examiner_roster_max_age_seconds: int = Field(default=86400, ge=60, le=604800)
    examiner_notification_queue: str | None = None
    notification_sender: str | None = None
    # Demo mailbox that receives return-challenge codes. Needs notification_sender as well.
    challenge_delivery_recipient: str | None = None
    examiner_notification_dl: str | None = None
    workbench_origin: str | None = None
    agent_claim_notifications_enabled: bool = False
    fraud_agent_notification_email: str | None = None
    verification_agent_notification_email: str | None = None
    agent_workloads: dict[AgentRole, UUID] = Field(default_factory=dict)
    agent_operations_owner: UUID | None = None
    agent_route_mode: Literal["hosted_instance"] | None = None
    foundry_project_endpoint: str | None = None
    agent_names: dict[AgentRole, str] = Field(default_factory=dict)
    help_agent_name: str | None = None
    portal_origin: str = "http://localhost:5173"
    journey_dashboard_enabled: bool = False
    journey_personas: dict[UUID, str] = Field(default_factory=dict)
    servicebus_namespace: str | None = None
    command_queue: str | None = None
    result_queue: str | None = None
    blob_account_url: str | None = None
    quarantine_container: str | None = None
    document_intelligence_endpoint: str | None = None
    exchange_account_url: str | None = None
    protected_container_prefix: str = ""
    table_account_url: str | None = None
    table_prefix: str = ""
    examiner_queue: str | None = None
    workforce_client_id: UUID | None = None
    workforce_spa_client_id: UUID | None = None
    supervisor_project_id: UUID | None = None
    supervisor_reassignment_enabled: bool = False
    simulation_enabled: bool = False
    verification_mock_proofing_enabled: bool = False
    simulation_policy_version: str = "synthetic-v1"
    auto_release_low_risk_enabled: bool = False
    # When on, hybrid.authorize also requires a current eligible_for_release_review result
    # from the Phase 8 evaluator and fails closed otherwise. Off until real flows write results.
    release_eligibility_gate_enabled: bool = False
    auto_release_max_score: float = Field(default=0.2, ge=0, le=0.2)
    # Demo-only, default off, and only effective while simulation is on. The live-face check
    # then stands in for the return challenge and a liveness+match result stands in for IAL2.
    # Neither is identity proof.
    demo_assurance_enabled: bool = False
    # Demo-only, default off: an unavailable duplicate check is waived and the waiver is
    # recorded visibly on the evaluation, the policy decision and the receipt. A detected
    # duplicate is never waived.
    demo_duplicate_waiver_enabled: bool = False
    # Demo-only, default off, effective only while simulation is on: a read-but-under-0.8
    # extraction confidence is accepted, visibly labelled, for an uploaded document whose
    # SHA-256 is in the comma-separated allowlist. Never relaxes mismatch, expiry or missing fields.
    demo_specimen_waiver_enabled: bool = False
    demo_specimen_sha256: str = ""
    # When on, the case workflow never authors simulated assessments: it waits for the
    # Verification agent's committed ones. Off keeps the legacy self-contained workflow.
    workflow_require_agent_assessments: bool = False
    # When on, Verification dispatch waits until the taxpayer's camera step is final, so the
    # agent never reads the release facts before the return-specific result exists.
    verification_requires_camera: bool = False
    # When on (and simulation is on), a filing may carry a face check completed beforehand. A
    # missing, failed or inconclusive check still files the claim, attached as a review result,
    # so the release policy sends it to an examiner. Off ignores any draft and changes nothing.
    verification_requires_face_before_filing: bool = False
    fraud_scoring_endpoint_url: str | None = None
    fraud_scoring_model_version: str = "fraud-scoring-synthetic-automl-v1"
    fraud_scoring_feature_schema_version: str = "tax-fraud-features-v1"
    fraud_scoring_threshold: float = Field(default=0.3103967607021332, ge=0, le=1)
    fraud_scoring_confidence_band: float = Field(default=0.05, ge=0, le=0.5)
    fraud_scoring_timeout_seconds: float = Field(default=30, gt=0, le=120)
    document_tampering_endpoint_url: str | None = None
    document_tampering_timeout_seconds: float = Field(default=20, gt=0, le=60)
    # HMAC key for return-challenge token hashes. Without it the challenge routes answer 503.
    return_challenge_hash_key: SecretStr | None = None
    # Demo-only live-face step. Both settings, plus simulation mode and a blob account, are
    # needed; otherwise the routes answer 503 and the taxpayer uses the assisted route.
    face_endpoint: str | None = None
    # Opt-in, simulation-only provider metadata in the protected face audit.
    face_provider_diagnostics_enabled: bool = False
    # "<container>/<blob path>" of the consenting presenter's reference photo.
    face_demo_reference_blob: str | None = None
    fraud_mcp_audience: str | None = None
    fraud_mcp_caller_object_ids: list[UUID] = Field(default_factory=list)
    verification_mcp_audience: str | None = None
    verification_mcp_caller_object_ids: list[UUID] = Field(default_factory=list)
    command_ttl_seconds: int = Field(default=86400, ge=60, le=604800)

    @model_validator(mode="after")
    def endpoints(self):
        identity_database = (
            self.database_host,
            self.database_name,
            self.database_user,
            self.database_identity_client_id,
        )
        if any(identity_database):
            if self.database_url or not all(identity_database):
                raise ValueError("Configure either a database URL or all managed identity settings")
            if not re.fullmatch(
                r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
                r"\.postgres\.database\.azure\.com",
                self.database_host or "",
            ):
                raise ValueError("A commercial Azure PostgreSQL server hostname is required")
            if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", self.database_name or ""):
                raise ValueError("A valid PostgreSQL database name is required")
            if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", self.database_user or ""):
                raise ValueError("A valid managed identity database user is required")
            if not self.database_sslrootcert.startswith("/"):
                raise ValueError("An absolute PostgreSQL CA bundle path is required")
        if self.table_prefix and not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,40}", self.table_prefix):
            raise ValueError("The table prefix must contain only letters and numbers")
        if self.protected_container_prefix and (
            len(self.protected_container_prefix) > 43
            or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*-", self.protected_container_prefix)
        ):
            raise ValueError("The protected container prefix must be a lowercase Azure prefix")
        for field in (
            "notification_sender",
            "challenge_delivery_recipient",
            "examiner_notification_dl",
            "fraud_agent_notification_email",
            "verification_agent_notification_email",
        ):
            value = getattr(self, field)
            if value and not re.fullmatch(
                r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", value
            ):
                raise ValueError("A plain notification mailbox address is required")
        if bool(self.fraud_agent_notification_email) != bool(
            self.verification_agent_notification_email
        ):
            raise ValueError("Both Fraud and Verification notification mailboxes are required")
        if (
            self.fraud_agent_notification_email
            and self.verification_agent_notification_email
            and self.fraud_agent_notification_email.casefold()
            == self.verification_agent_notification_email.casefold()
        ):
            raise ValueError("Fraud and Verification notification mailboxes must be distinct")
        if self.agent_claim_notifications_enabled and not (
            self.fraud_agent_notification_email and self.verification_agent_notification_email
        ):
            raise ValueError("Agent claim notifications require both agent mailboxes")
        if self.workbench_origin:
            parsed = urlparse(self.workbench_origin)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("A trusted HTTPS workbench origin is required")
            self.workbench_origin = self.workbench_origin.rstrip("/")
        if len(set(self.agent_workloads.values())) != len(self.agent_workloads):
            raise ValueError("Each agent role requires a distinct workload identity")
        if self.foundry_project_endpoint:
            parsed = urlparse(self.foundry_project_endpoint)
            if (
                parsed.scheme != "https"
                or not (parsed.hostname or "").endswith(".services.ai.azure.com")
                or parsed.username
                or parsed.password
                or not re.fullmatch(r"/api/projects/[A-Za-z0-9_-]{1,64}", parsed.path)
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("A trusted Foundry project endpoint is required")
            self.foundry_project_endpoint = self.foundry_project_endpoint.rstrip("/")
        for label in self.journey_personas.values():
            if not re.fullmatch(r"[A-Za-z][A-Za-z '()-]{0,63}", label):
                raise ValueError("A simple journey persona label is required")
        for agent_name in (*self.agent_names.values(), *filter(None, [self.help_agent_name])):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", agent_name):
                raise ValueError("A valid Foundry agent name is required")
        for field in ("blob_account_url", "exchange_account_url", "table_account_url"):
            endpoint = getattr(self, field)
            if endpoint:
                setattr(self, field, endpoint.rstrip("/"))
        if self.fraud_scoring_endpoint_url:
            endpoint = self.fraud_scoring_endpoint_url
            parsed = urlparse(endpoint)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or not parsed.hostname.endswith(".inference.ml.azure.com")
                or parsed.username
                or parsed.password
                or parsed.path != "/score"
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("A trusted Azure ML managed endpoint scoring URL is required")
        if self.document_tampering_endpoint_url:
            parsed = urlparse(self.document_tampering_endpoint_url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or not parsed.hostname.endswith(".inference.ml.azure.com")
                or parsed.username
                or parsed.password
                or parsed.path != "/score"
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("A trusted Azure ML managed endpoint scoring URL is required")
        if self.return_challenge_hash_key is not None and (
            len(self.return_challenge_hash_key.get_secret_value()) < 32
        ):
            raise ValueError("The return challenge hash key must be at least 32 characters")
        if self.face_endpoint:
            self.face_endpoint = self.face_endpoint.rstrip("/")
            parsed = urlparse(self.face_endpoint)
            if (
                parsed.scheme != "https"
                or not (parsed.hostname or "").endswith(".cognitiveservices.azure.com")
                or parsed.username
                or parsed.password
                or parsed.path
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("An HTTPS Azure Face endpoint is required")
        if self.face_demo_reference_blob and not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])?/[A-Za-z0-9][A-Za-z0-9._/-]{0,200}",
            self.face_demo_reference_blob,
        ):
            raise ValueError("A <container>/<blob> demo reference photo path is required")
        listed = (digest.strip().lower() for digest in self.demo_specimen_sha256.split(","))
        self.demo_specimen_sha256 = ",".join(digest for digest in listed if digest)
        if self.demo_specimen_sha256 and not all(
            re.fullmatch(r"[0-9a-f]{64}", digest) for digest in self.demo_specimen_sha256.split(",")
        ):
            raise ValueError("The demo specimen allowlist needs comma-separated SHA-256 digests")
        if self.fraud_scoring_feature_schema_version != "tax-fraud-features-v1":
            raise ValueError("The configured fraud feature schema version is unsupported")
        if not re.fullmatch(r"[a-zA-Z0-9._-]{1,80}", self.fraud_scoring_model_version):
            raise ValueError("A valid fraud model version is required")
        if self.servicebus_namespace and not self.servicebus_namespace.endswith(
            ".servicebus.windows.net"
        ):
            raise ValueError("A commercial Azure Service Bus fully qualified namespace is required")
        for endpoint in (self.blob_account_url, self.exchange_account_url):
            if endpoint and (
                not endpoint.startswith("https://")
                or not endpoint.endswith(".blob.core.windows.net")
            ):
                raise ValueError("An HTTPS commercial Azure Blob account URL is required")
        if self.document_intelligence_endpoint:
            self.document_intelligence_endpoint = self.document_intelligence_endpoint.rstrip("/")
            if not self.document_intelligence_endpoint.startswith(
                "https://"
            ) or not self.document_intelligence_endpoint.endswith(".cognitiveservices.azure.com"):
                raise ValueError("An HTTPS Azure Document Intelligence endpoint is required")
        if self.table_account_url and (
            not self.table_account_url.startswith("https://")
            or not self.table_account_url.endswith(".table.core.windows.net")
        ):
            raise ValueError("An HTTPS commercial Azure Table account URL is required")
        return self

    @property
    def database_configured(self) -> bool:
        return bool(self.database_url or self.database_host)

    def table_name(self, base: str) -> str:
        return f"{self.table_prefix}{base}"

    @property
    def agent_notification_recipients(self) -> tuple[str, ...]:
        if not self.agent_claim_notifications_enabled:
            return ()
        return (
            self.fraud_agent_notification_email or "",
            self.verification_agent_notification_email or "",
        )

    @property
    def specimen_waiver_digests(self) -> frozenset[str]:
        """Empty unless simulating with the waiver switch on; callers need no other check."""
        if not (self.simulation_enabled and self.demo_specimen_waiver_enabled):
            return frozenset()
        return frozenset(d for d in self.demo_specimen_sha256.split(",") if d)

    @property
    def messaging_configured(self) -> bool:
        return bool(self.servicebus_namespace and self.command_queue and self.result_queue)

    @property
    def identity_configured(self) -> bool:
        return bool(self.tenant_id and self.api_client_id)
