"""Guarded hosted-portal smoke test. Default mode performs read-only checks."""

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zlib
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlparse
from urllib.request import urlopen
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / ".local" / "portal-submission"


def _setting(name, example):
    """Deployment-specific values come from the environment (see `azd env get-values`)."""
    return os.environ.get(name, example).rstrip("/")


PORTAL = _setting("FILEWIZE_PORTAL_URL", "https://portal.example.invalid")
WORKBENCH = _setting("FILEWIZE_EXAMINER_URL", "https://examiner.example.invalid")
GROUP = _setting("AZURE_RESOURCE_GROUP", "rg-filewize-example")
SUBSCRIPTION = _setting("AZURE_SUBSCRIPTION_ID", "00000000-0000-0000-0000-000000000000")
TENANT = _setting("AZURE_TENANT_ID", "00000000-0000-0000-0000-000000000000")
# Synthetic test personas: the taxpayer claimant, the assigned examiner and the admin operator.
JOHN = _setting("FILEWIZE_TEST_TAXPAYER_OBJECT_ID", "00000000-0000-0000-0000-000000000001")
SHERLOCK = _setting("FILEWIZE_EXAMINER_ID", "00000000-0000-0000-0000-000000000002")
JOHN_UPN = _setting("FILEWIZE_TEST_TAXPAYER_UPN", "taxpayer@example.invalid")
ADMIN = _setting("FILEWIZE_ADMIN_UPN", "admin@example.invalid")
DISPATCHER = _setting("FILEWIZE_DISPATCHER_APP_NAME", "filewize-dispatcher")
PORTAL_APP = _setting("FILEWIZE_PORTAL_APP_NAME", "filewize-portal")
PROJECT = _setting("AZURE_AI_PROJECT_ENDPOINT", "https://foundry.example.invalid/api/projects/filewize")
LOG_WORKSPACE = _setting("FILEWIZE_LOG_WORKSPACE_NAME", "filewize-logs")
POSTGRES_SERVER = _setting("FILEWIZE_POSTGRES_NAME", "filewize-pg")
HELP_APP = _setting("FILEWIZE_HELP_APP_NAME", "filewize-help")
EXAMINER_ASSISTANT_APP = _setting("FILEWIZE_EXAMINER_ASSISTANT_APP_NAME", "filewize-exam-asst")
PORTAL_CLIENT_ID = _setting("FILEWIZE_PORTAL_CLIENT_ID", "00000000-0000-0000-0000-000000000003")
ROLES = ("FraudScoring", "Verification", "TaxpayerHelp", "ExaminerAssistant")
CODE = r"[a-zA-Z0-9_.:-]{1,100}"
LOG_PATTERN = re.compile(
    rf"authority_exchange_connected role=({CODE})"
    rf"|authority_request_not_accepted code=({CODE})"
    rf"|agent_receipt role=({CODE}) outcome=({CODE})"
)
PREFLIGHT_AZ_TIMEOUT_SECONDS = 30
PREFLIGHT_AZ_MAX_RETRIES = 1
SAFE_AZ_ERROR_CLASSES = (
    "AuthorizationFailed",
    "AuthenticationFailed",
    "InvalidAuthenticationToken",
    "ResourceNotFound",
    "ResourceGroupNotFound",
    "SubscriptionNotFound",
    "TooManyRequests",
    "RequestDisallowedByPolicy",
    "BadRequest",
    "Forbidden",
    "Unauthorized",
    "InternalServerError",
    "ServiceUnavailable",
    "GatewayTimeout",
    "BadGateway",
    "Conflict",
    "NotFound",
)


class CheckFailed(RuntimeError):
    pass


def submission_failure_details(error, started):
    call_site = "submission"
    trace = error.__traceback__
    while trace is not None:
        if Path(trace.tb_frame.f_code.co_filename).resolve() == Path(__file__).resolve():
            call_site = f"{trace.tb_frame.f_code.co_name}:{trace.tb_lineno}"
        trace = trace.tb_next
    return {
        "call_site": call_site,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


def utc():
    return datetime.now(UTC).isoformat()


class Evidence:
    def __init__(self):
        OUTPUT.mkdir(parents=True, exist_ok=True)
        self.path = OUTPUT / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}.jsonl"

    def write(self, step, status, **fields):
        record = {"at": utc(), "step": step, "status": status, **fields}
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, default=str) + "\n")
        print(f"{step}: {status}")
        return status == "passed"


def azure_command():
    executable = shutil.which("az")
    if not executable:
        raise CheckFailed("azure_cli_missing")
    # Avoid cmd.exe reinterpreting nested quotes and Graph query delimiters.
    cli_python = Path(executable).parent.parent / "python.exe"
    if sys.platform == "win32" and executable.lower().endswith(".cmd") and cli_python.is_file():
        return [str(cli_python), "-IBm", "azure.cli"]
    return [executable]


def decode_cli_json(output):
    try:
        return json.loads(output)
    except ValueError:
        try:
            return [json.loads(line) for line in output.splitlines() if line.strip()]
        except ValueError:
            raise CheckFailed("azure_response_invalid") from None


def sanitized_stderr_class(stderr):
    if not stderr:
        return "none"
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else str(stderr)
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    for error_class in SAFE_AZ_ERROR_CLASSES:
        if re.search(rf"\b{re.escape(error_class)}\b", first_line, re.IGNORECASE):
            return error_class
    if re.search(r"\b(?:timed out|timeout)\b", first_line, re.IGNORECASE):
        return "Timeout"
    if re.search(r"\b(?:connection|network)\b", first_line, re.IGNORECASE):
        return "ConnectionError"
    if re.search(r"\b(?:authentication|credentials|login)\b", first_line, re.IGNORECASE):
        return "AuthenticationError"
    return "AzureCliError"


def run_az_cli(
    args, *, timeout=120, evidence=None, read_name=None, max_retries=0, json_output=True
):
    if (evidence is None) != (read_name is None):
        raise ValueError("Azure read diagnostics require both an evidence log and read name")
    if not 0 <= max_retries <= 1:
        raise ValueError("Azure read retries are limited to one")
    if max_retries and evidence is None:
        raise ValueError("Azure read retries are only enabled for preflight diagnostics")
    try:
        command = azure_command()
    except CheckFailed as error:
        if evidence:
            evidence.write(
                "preflight_az_read",
                "observed",
                read=read_name,
                attempt=1,
                exit_code=None,
                stderr_class="AzureCliMissing" if str(error) == "azure_cli_missing" else "AzureCliError",
                outcome="failed",
            )
        raise
    command = [*command, *args, "--only-show-errors"]
    if json_output:
        command.extend(["-o", "json"])
    for attempt in range(1, max_retries + 2):
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            outcome = "retrying" if attempt <= max_retries else "failed"
            if evidence:
                evidence.write(
                    "preflight_az_read",
                    "observed",
                    read=read_name,
                    attempt=attempt,
                    exit_code=None,
                    stderr_class="TimeoutExpired",
                    outcome=outcome,
                )
            if attempt <= max_retries:
                continue
            if evidence:
                raise CheckFailed("azure_read_failed") from None
            raise
        except OSError as error:
            if evidence:
                evidence.write(
                    "preflight_az_read",
                    "observed",
                    read=read_name,
                    attempt=attempt,
                    exit_code=None,
                    stderr_class=type(error).__name__,
                    outcome="failed",
                )
            raise
        if result.returncode:
            outcome = "retrying" if attempt <= max_retries else "failed"
            if evidence:
                evidence.write(
                    "preflight_az_read",
                    "observed",
                    read=read_name,
                    attempt=attempt,
                    exit_code=result.returncode,
                    stderr_class=sanitized_stderr_class(result.stderr),
                    outcome=outcome,
                )
            if attempt <= max_retries:
                continue
            raise CheckFailed("azure_read_failed")
        if evidence:
            evidence.write(
                "preflight_az_read",
                "observed",
                read=read_name,
                attempt=attempt,
                exit_code=result.returncode,
                stderr_class=sanitized_stderr_class(result.stderr),
                outcome="passed",
            )
        return result
    raise CheckFailed("azure_read_failed")


def az(*args):
    result = run_az_cli(args)
    return decode_cli_json(result.stdout)


def preflight_az(log, read_name, *args):
    result = run_az_cli(
        args,
        timeout=PREFLIGHT_AZ_TIMEOUT_SECONDS,
        evidence=log,
        read_name=read_name,
        max_retries=PREFLIGHT_AZ_MAX_RETRIES,
    )
    return decode_cli_json(result.stdout)


def graph(path, *, log=None, read_name=None):
    args = ("rest", "--method", "GET", "--url", "https://graph.microsoft.com/v1.0/" + path)
    return preflight_az(log, read_name, *args) if log else az(*args)


def app(name, *, log=None, read_name=None):
    args = ("containerapp", "show", "-g", GROUP, "-n", name, "--subscription", SUBSCRIPTION)
    return preflight_az(log, read_name, *args) if log else az(*args)


def selected_environment(resource):
    allow = {
        "FILEWIZE_DATABASE_HOST",
        "FILEWIZE_DATABASE_NAME",
        "FILEWIZE_AGENT_WORKLOADS",
        "FILEWIZE_AGENT_ROUTE_MODE",
        "FILEWIZE_EXAMINER_ROSTER_MAX_AGE_SECONDS",
        "FILEWIZE_SIMULATION_ENABLED",
    }
    return {
        item["name"]: item.get("value")
        for container in resource["properties"]["template"]["containers"]
        for item in container.get("env", [])
        if item["name"] in allow
    }


def dispatcher_logs(revision, log=None):
    args = (
        "containerapp",
        "logs",
        "show",
        "-g",
        GROUP,
        "-n",
        DISPATCHER,
        "--subscription",
        SUBSCRIPTION,
        "--revision",
        revision,
        "--type",
        "console",
        "--tail",
        "300",
        "--format",
        "json",
    )
    result = (
        preflight_az(log, "dispatcher.containerapp_logs_show", *args)
        if log
        else az(*args)
    )
    rows = result if isinstance(result, list) else [result]
    return [
        {"at": row.get("TimeStamp"), "line": match.group(0)}
        for row in rows
        if isinstance(row, dict)
        for match in LOG_PATTERN.finditer(str(row.get("Log", "")))
    ]


def authority_connections(revision, tail, log=None):
    observed = [row for row in tail if row["line"].startswith("authority_exchange_connected ")]
    if {row["line"] for row in observed} >= {
        "authority_exchange_connected role=FraudScoring",
        "authority_exchange_connected role=Verification",
    }:
        return observed
    workspace_args = (
        "monitor",
        "log-analytics",
        "workspace",
        "show",
        "-g",
        GROUP,
        "-n",
        LOG_WORKSPACE,
        "--subscription",
        SUBSCRIPTION,
    )
    workspace = (
        preflight_az(log, "dispatcher.log_analytics_workspace_show", *workspace_args)
        if log
        else az(*workspace_args)
    )
    if not re.fullmatch(r"[a-z0-9-]+", revision):
        raise CheckFailed("dispatcher_revision_name_invalid")
    query = (
        "ContainerAppConsoleLogs_CL | where TimeGenerated > ago(24h) "
        f"| where ContainerAppName_s == '{DISPATCHER}' and RevisionName_s == '{revision}' "
        "| where Log_s has 'authority_exchange_connected' "
        "| project TimeGenerated, Log_s | take 100"
    )
    query_args = (
        "rest",
        "--method",
        "GET",
        "--resource",
        "https://api.loganalytics.io",
        "--url",
        "https://api.loganalytics.azure.com/v1/workspaces/"
        + workspace["customerId"]
        + "/query?query="
        + quote(query, safe=""),
    )
    result = (
        preflight_az(log, "dispatcher.log_analytics_query", *query_args)
        if log
        else az(*query_args)
    )
    for table in result.get("tables", []):
        columns = [column["name"] for column in table["columns"]]
        for values in table["rows"]:
            row = dict(zip(columns, values, strict=True))
            for match in LOG_PATTERN.finditer(row.get("Log_s", "")):
                if match.group(0).startswith("authority_exchange_connected "):
                    observed.append({"at": row.get("TimeGenerated"), "line": match.group(0)})
    return observed


def ledger_metadata(case_id=None, *, log=None):
    """Run fixed SELECTs in the deployed portal, never download the database."""
    identifier = str(UUID(case_id)) if case_id else None
    code = """
import json
from filewize.config import Settings
from filewize.db import Database
s = Settings()
with Database(s).transaction() as c:
    c.execute("SET TRANSACTION READ ONLY")
    roster = c.execute(
        "SELECT examiner_id,eligible,verified_at FROM examiner_roster WHERE examiner_id=%s",
        ("SHERLOCK",)).fetchone()
    result = {"database_host": s.database_host, "database_name": s.database_name,
              "roster": roster, "roster_max_age_seconds": s.examiner_roster_max_age_seconds}
    if CASE_ID:
        result["case"] = c.execute(
            "SELECT case_id,taxpayer_id,examiner_id,state,record_version "
            "FROM cases WHERE case_id=%s", (CASE_ID,)).fetchone()
        result["work"] = c.execute(
            "SELECT role,status,reason,executor_id,initiating_actor_id,examiner_id,"
            "queued_at,accepted_at,started_at,completed_at,published_at "
            "FROM agent_delivery_work WHERE case_id=%s", (CASE_ID,)).fetchall()
        result["execution"] = c.execute(
            "SELECT occurred_at,execution->>'agent_role' AS role,"
            "execution->>'workload_id' AS workload_id,execution->>'action' AS action,"
            "execution->>'outcome' AS outcome,execution->>'invocation_hash' AS invocation_hash "
            "FROM case_events WHERE case_id=%s AND actor_kind='agent_workload' "
            "AND execution IS NOT NULL ORDER BY occurred_at LIMIT 100", (CASE_ID,)).fetchall()
print("PORTAL_TEST_METADATA=" + json.dumps(result, default=str))
""".replace("SHERLOCK", SHERLOCK).replace("CASE_ID", repr(identifier))
    encoded = base64.b64encode(zlib.compress(code.encode())).decode()
    command = (
        "python -c \"exec(__import__('zlib').decompress("
        f"__import__('base64').b64decode('{encoded}')))\""
    )
    args = (
        "containerapp",
        "exec",
        "-g",
        GROUP,
        "-n",
        PORTAL_APP,
        "--subscription",
        SUBSCRIPTION,
        "--command",
        command,
    )
    result = run_az_cli(
        args,
        timeout=60 if log else 90,
        evidence=log,
        read_name="examiner_roster.containerapp_exec" if log else None,
        max_retries=PREFLIGHT_AZ_MAX_RETRIES if log else 0,
        json_output=False,
    )
    marker = "PORTAL_TEST_METADATA="
    for line in result.stdout.splitlines():
        if marker in line:
            return json.loads(line.split(marker, 1)[1])
    raise CheckFailed("authorized_ledger_metadata_unavailable")


def pinned_v37(endpoint):
    rules = (
        endpoint.get("agent_endpoint", {})
        .get("version_selector", {})
        .get("version_selection_rules", [])
    )
    return len(rules) == 1 and rules[0] == {
        "type": "FixedRatio",
        "agent_version": "37",
        "traffic_percentage": 100,
    }


def preflight(log):
    passed = True
    context = {}

    def check(name, operation):
        nonlocal passed
        try:
            fields = operation()
            log.write(name, "passed", **(fields or {}))
        except (
            CheckFailed,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            subprocess.TimeoutExpired,
        ) as error:
            passed = False
            log.write(
                name,
                "failed",
                code=str(error) if isinstance(error, CheckFailed) else type(error).__name__,
            )

    def operator():
        account = preflight_az(log, "admin.account_show", "account", "show")
        if (
            account.get("tenantId") != TENANT
            or account.get("id") != SUBSCRIPTION
            or account.get("user", {}).get("name", "").lower() != ADMIN
        ):
            raise CheckFailed("admin_operator_context_required")
        return {"operator": ADMIN, "tenant": TENANT, "subscription": SUBSCRIPTION}

    try:
        operator_fields = operator()
    except (CheckFailed, OSError, ValueError, subprocess.TimeoutExpired) as error:
        log.write(
            "admin_operator",
            "failed",
            code=str(error) if isinstance(error, CheckFailed) else type(error).__name__,
        )
        return False, context
    log.write("admin_operator", "passed", **operator_fields)

    def postgres():
        resource = preflight_az(
            log,
            "postgres.flexible_server_show",
            "postgres",
            "flexible-server",
            "show",
            "-g",
            GROUP,
            "-n",
            POSTGRES_SERVER,
            "--subscription",
            SUBSCRIPTION,
        )
        if resource.get("state") != "Ready":
            raise CheckFailed("postgres_not_ready")
        return {"server": resource["name"], "state": resource["state"]}

    check("postgres", postgres)

    def ready():
        with urlopen(PORTAL + "/health/ready", timeout=20) as response:
            data = json.load(response)
        if data.get("database") != "ready":
            raise CheckFailed("portal_database_not_ready")
        return {"origin": PORTAL, "database": data["database"]}

    check("portal_ready", ready)

    def dispatcher():
        resource = app(
            DISPATCHER, log=log, read_name="dispatcher.containerapp_show"
        )
        props = resource["properties"]
        revision = props["latestReadyRevisionName"]
        if revision != props["latestRevisionName"] or props.get("runningStatus") != "Running":
            raise CheckFailed("dispatcher_revision_not_ready")
        revision_data = preflight_az(
            log,
            "dispatcher.revision_show",
            "containerapp",
            "revision",
            "show",
            "-g",
            GROUP,
            "-n",
            DISPATCHER,
            "--revision",
            revision,
            "--subscription",
            SUBSCRIPTION,
        )["properties"]
        if revision_data.get("healthState") != "Healthy":
            raise CheckFailed("dispatcher_revision_unhealthy")
        context["revision"] = revision
        environment = selected_environment(resource)
        if environment.get("FILEWIZE_AGENT_ROUTE_MODE") != "hosted_instance":
            raise CheckFailed("hosted_instance_dispatch_route_not_verified")
        context["expected_workloads"] = json.loads(
            environment.get("FILEWIZE_AGENT_WORKLOADS") or "{}"
        )
        lines = authority_connections(revision, dispatcher_logs(revision, log), log)
        roles = {
            line["line"].split("role=")[1]
            for line in lines
            if line["line"].startswith("authority_exchange_connected role=")
        }
        if not {"FraudScoring", "Verification"} <= roles:
            raise CheckFailed("both_authority_connections_not_observed_in_bounded_logs")
        return {
            "revision": revision,
            "health": "Healthy",
            "log_lines": lines,
            "route": "hosted_instance",
            "synthetic_policy_simulation_enabled": environment.get("FILEWIZE_SIMULATION_ENABLED"),
            "limitation": "a hosted dispatch route is not hosted-agent completion proof",
        }

    check("dispatcher", dispatcher)

    def supporting_identities():
        expected = context.setdefault("expected_workloads", {})
        for name, role in (
            (HELP_APP, "TaxpayerHelp"),
            (EXAMINER_ASSISTANT_APP, "ExaminerAssistant"),
        ):
            resource = app(
                name,
                log=log,
                read_name=f"supporting_identity.{role}.containerapp_show",
            )
            for container in resource["properties"]["template"]["containers"]:
                args = container.get("command", []) + container.get("args", [])
                if "--workload-id" in args:
                    expected[role] = str(UUID(args[args.index("--workload-id") + 1]))
        if not set(ROLES) <= expected.keys():
            raise CheckFailed("four_role_workload_configuration_not_resolved")
        return {"configured_workloads": expected, "meaning": "configuration_not_execution"}

    check("agent_identity_configuration", supporting_identities)

    def fraud_pin():
        endpoint = preflight_az(
            log,
            "fraud_endpoint_get",
            "rest",
            "--method",
            "GET",
            "--resource",
            "https://ai.azure.com",
            "--url",
            PROJECT + "/agents/filewize-fraud-scoring?api-version=v1",
        )
        if not pinned_v37(endpoint):
            raise CheckFailed("fraud_fixed_v37_route_not_verified")
        return {"agent": "filewize-fraud-scoring", "fixed_version": "37"}

    check("fraud_pin", fraud_pin)

    def claimant():
        user = graph(
            f"users/{JOHN}?$select=id,userPrincipalName,accountEnabled",
            log=log,
            read_name="claimant.graph_user",
        )
        if (
            user.get("accountEnabled") is not True
            or user.get("userPrincipalName", "").lower() != JOHN_UPN
        ):
            raise CheckFailed("claimant_not_enabled")
        assignments = graph(
            f"users/{JOHN}/appRoleAssignments?$select=appRoleId,resourceId",
            log=log,
            read_name="claimant.graph_app_role_assignments",
        )
        portal = app(PORTAL_APP, log=log, read_name="claimant.portal_containerapp_show")
        context["ledger_environment"] = selected_environment(portal)
        # Read only the API audience, not secrets or the full environment.
        env = {
            e["name"]: e.get("value")
            for c in portal["properties"]["template"]["containers"]
            for e in c.get("env", [])
            if e["name"] == "FILEWIZE_API_CLIENT_ID"
        }
        audience = env.get("FILEWIZE_API_CLIENT_ID")
        if not audience:
            raise CheckFailed("portal_api_audience_not_resolved")
        client = audience.removeprefix("api://")
        principals = graph(
            f"servicePrincipals?$filter=appId%20eq%20'{client}'",
            log=log,
            read_name="claimant.graph_portal_service_principal",
        )["value"]
        if len(principals) != 1:
            raise CheckFailed("portal_api_principal_not_resolved")
        principal = principals[0]
        role_ids = {
            r["id"]
            for r in principal.get("appRoles", [])
            if r.get("value") == "Taxpayer" and r.get("isEnabled")
        }
        if not any(
            a["resourceId"] == principal["id"] and a["appRoleId"] in role_ids
            for a in assignments["value"]
        ):
            raise CheckFailed("claimant_direct_taxpayer_assignment_not_verified")
        return {"claimant": JOHN, "enabled": True, "role": "Taxpayer", "api_app_id": client}

    check("claimant", claimant)

    def redirect():
        # The portal bundle is public configuration, not an auth token.
        with urlopen(PORTAL, timeout=20) as response:
            html = response.read().decode()
        scripts = re.findall(r'<script[^>]+src="([^"]+)"', html)
        client_id = PORTAL_CLIENT_ID
        found = False
        for script in scripts:
            if not script.startswith("/assets/") or ".." in script:
                continue
            with urlopen(PORTAL + script, timeout=20) as response:
                bundle = response.read().decode()
            found = found or client_id in bundle
        if not found:
            raise CheckFailed("known_portal_client_not_in_deployed_bundle")
        expected = PORTAL + "/auth/callback.html"
        applications = graph(
            f"applications?$filter=appId%20eq%20'{client_id}'",
            log=log,
            read_name="portal_redirect.graph_application",
        )["value"]
        matches = [a for a in applications if expected in a.get("spa", {}).get("redirectUris", [])]
        if len(matches) != 1:
            raise CheckFailed("hosted_portal_redirect_not_verified")
        return {"client_id": client_id, "redirect": expected}

    check("portal_redirect", redirect)

    def roster():
        data = ledger_metadata(log=log)
        row = data.get("roster")
        if not row or not row["eligible"]:
            raise CheckFailed("sherlock_not_on_eligible_roster")
        age = (datetime.now(UTC) - datetime.fromisoformat(row["verified_at"])).total_seconds()
        if not 0 <= age < data["roster_max_age_seconds"]:
            raise CheckFailed("sherlock_roster_stale")
        context["ledger"] = {"host": data["database_host"], "database": data["database_name"]}
        return {**context["ledger"], "examiner": SHERLOCK, "verified_at": row["verified_at"]}

    check("examiner_roster", roster)
    return passed, context


def parse_token_subject(header):
    """Client-side safety guard only; the portal API still validates the token."""
    try:
        payload = header.removeprefix("Bearer ").split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return (
            isinstance(claims, dict) and claims.get("oid") == JOHN and claims.get("tid") == TENANT
        )
    except (ValueError, IndexError, TypeError):
        return False


class SingleSubmission:
    # Matches the backend's per-draft camera attempt limit (face_proofing.MAX_ATTEMPTS).
    DRAFT_FACE_ATTEMPTS = 3
    DRAFT_SESSION = re.compile(
        r"/api/v1/face-drafts/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/sessions"
    )

    def __init__(self, allow_human_verification=False):
        self.armed = False
        self.sent = False
        self.allow_human_verification = allow_human_verification
        self.case_id = None
        self.human_posts = set()
        self.draft_sessions = {}

    def bind_case(self, case_id):
        if not self.sent or self.case_id is not None:
            raise CheckFailed("verification_case_binding_invalid")
        self.case_id = str(UUID(case_id))

    def human_action(self, path):
        if not self.allow_human_verification:
            return None
        if self.case_id is None:
            # Before filing, only the taxpayer's own face-check draft routes are recognised.
            if self.sent:
                return None
            if path == "/api/v1/face-drafts":
                return "draft_create"
            if self.DRAFT_SESSION.fullmatch(path):
                return "draft_face_start"
            return None
        base = f"/api/v1/cases/{self.case_id}"
        fixed = {
            base + "/face-liveness/consent": "face_consent",
            base + "/face-liveness": "face_start",
            base + "/return-challenges": "challenge_issue",
        }
        if path in fixed:
            return fixed[path]
        if re.fullmatch(
            re.escape(base) + r"/return-challenges/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/verification",
            path,
        ):
            return "challenge_verification"
        return None

    def permit(self, method, path):
        if method in {"GET", "HEAD", "OPTIONS"}:
            return True
        if method == "POST" and path == "/api/v1/cases":
            if not self.armed or self.sent:
                return False
            self.sent = True
            return True
        human_action = self.human_action(path)
        if method == "POST" and human_action == "draft_face_start":
            # A failed camera attempt may be retried by John, up to the backend's limit.
            draft = self.DRAFT_SESSION.fullmatch(path).group(1)
            if self.draft_sessions.get(draft, 0) >= self.DRAFT_FACE_ATTEMPTS:
                return False
            self.draft_sessions[draft] = self.draft_sessions.get(draft, 0) + 1
            return True
        if method == "POST" and human_action is not None:
            if human_action in self.human_posts:
                return False
            self.human_posts.add(human_action)
            return True
        # Never permit agent/mock proofing, release, or representative operations.
        return (
            method == "POST"
            and not self.sent
            and (
                path.startswith("/api/v1/documents/")
                or path == "/api/v1/document-reviews"
                or re.fullmatch(r"/api/v1/document-reviews/[0-9a-f-]+/signature", path) is not None
            )
        )


def filing_face_draft_id(request):
    """The draft id named by the filing request body, or None when absent or malformed."""
    try:
        body = request.post_data_json
        return str(UUID(body["face_draft_id"])) if isinstance(body, dict) else None
    except (ValueError, KeyError, TypeError):
        return None


def identities(metadata, expected):
    execution = metadata.get("execution", [])
    return [
        {
            "role": role,
            "configured_workload": expected.get(role),
            "hired_binding_verified": False,
            "executing_workloads": sorted(
                {
                    e["workload_id"]
                    for e in execution
                    if e.get("role") == role and e.get("workload_id")
                }
            ),
            "hosted_execution_proof": "unverified",
            "limitation": "ledger attribution alone does not establish hosted route or hiring",
        }
        for role in ROLES
    ]


def confirm_final_camera_choice(page, verify, final):
    final.get_by_role("button", name="Back", exact=True).click()
    verify.wait_for(state="visible", timeout=10000)
    camera = verify.get_by_role("checkbox", name="I agree to the live camera check.")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if verify.get_by_text("The live camera check is not available", exact=False).is_visible():
            raise CheckFailed("camera_unavailable_do_not_submit")
        if camera.is_visible() and camera.is_checked():
            break
        page.wait_for_timeout(250)
    else:
        raise CheckFailed("camera_choice_not_observed_do_not_submit")
    verify.get_by_role("button", name="Continue", exact=True).click()
    final.wait_for(state="visible", timeout=10000)
    assert_final_camera_choice(final)


def assert_final_camera_choice(final):
    summary = final.get_by_text("You agreed. It starts right after you file.", exact=True)
    if not summary.is_visible():
        raise CheckFailed("camera_choice_not_observed_do_not_submit")


FACE_DRAFT_PASSED = "Completed before filing."
FACE_DRAFT_NOT_PASSED = "Not completed before filing."
FACE_DRAFT_SECTION = 'section[aria-label="Live camera check"]'


def face_draft_state(final):
    """Read the final summary; the harness only observes, it never starts or accepts a check."""
    if final.get_by_text(FACE_DRAFT_PASSED, exact=True).is_visible():
        return "passed"
    if final.get_by_text(FACE_DRAFT_NOT_PASSED, exact=False).is_visible():
        return "not_passed"
    if final.get_by_text("You agreed. It starts right after you file.", exact=True).is_visible():
        return "legacy"
    return "unknown"


def assert_face_draft_passed(final):
    if face_draft_state(final) != "passed":
        raise CheckFailed("verified_face_draft_not_observed_do_not_submit")


def control_matches_now(control, selector):
    # No auto-wait: React can rename/remove a control between observed wizard stages.
    return control.evaluate_all(
        "(controls, selector) => controls.length === 1 && controls[0].matches(selector)",
        selector,
    )


def record_human_response(response, gate, log, failure):
    parsed = urlparse(response.url)
    action = gate.human_action(parsed.path)
    if (
        parsed.netloc != urlparse(PORTAL).netloc
        or response.request.method != "POST"
        or action is None
    ):
        return
    failed = response.status >= 400
    if failed:
        failure.setdefault("code", "human_verification_http_failure")
        failure.setdefault("action", action)
    log.write(
        "human_verification",
        "failed" if failed else "observed",
        action=action,
        http_status=response.status,
        initiator="taxpayer_ui_not_harness",
    )


def stop_for_human_failure(failure, on_failure=None):
    if failure:
        if on_failure is not None:
            on_failure()
        raise CheckFailed(failure["code"])


def failure_blocks_request(failure, method, url):
    parsed = urlparse(url)
    return bool(failure) and (
        method not in {"GET", "HEAD", "OPTIONS"}
        or (parsed.netloc == urlparse(PORTAL).netloc and parsed.path.startswith("/api/"))
    )


def wait_for_browser_cleanup(page, browser, log):
    from playwright.sync_api import Error as BrowserError

    log.write("human_verification_stop", "observed", code="writes_blocked_browser_open")
    print(
        "Verification stopped. The browser remains open for review; "
        "portal API requests and further writes are blocked. Close the browser when finished.",
        flush=True,
    )
    while browser.is_connected() and not page.is_closed():
        try:
            page.wait_for_timeout(500)
        except BrowserError:
            if browser.is_connected() and not page.is_closed():
                raise
    log.write("human_verification_stop", "observed", code="browser_closed")


def wait_for_taxpayer_review(
    page, log, require_camera=False, require_face_draft=False, failure=None, on_failure=None
):
    deadline = time.monotonic() + 1800
    review = page.get_by_role("form", name="Review PA-40 draft", exact=True)
    verify = page.get_by_role("form", name="Verify your identity", exact=True)
    final = page.get_by_role("form", name="File your claim", exact=True)
    face = page.locator(FACE_DRAFT_SECTION) if require_face_draft else None
    announced = set()
    while True:
        if time.monotonic() >= deadline:
            raise CheckFailed("taxpayer_review_deadline_exceeded")
        stop_for_human_failure(failure, on_failure)
        if final.is_visible():
            if require_face_draft:
                state = face_draft_state(final)
                if state == "passed":
                    return
                if state == "legacy":
                    raise CheckFailed("face_before_filing_not_offered_do_not_submit")
                if "face_incomplete" not in announced:
                    print(
                        "The live camera check is not complete. Go Back and finish it yourself; "
                        "the claim is not filed until it shows Completed."
                    )
                    announced.add("face_incomplete")
            else:
                if require_camera:
                    confirm_final_camera_choice(page, verify, final)
                return
        elif face is not None and face.is_visible():
            announced.discard("face_incomplete")
            if "face" not in announced:
                print(
                    "Complete the live camera check yourself, then select Continue. "
                    "The harness will not start the camera."
                )
                announced.add("face")
        elif review.is_visible():
            signed = review.locator("section.signature-panel.signed")
            if signed.is_visible():
                if "signed" not in announced:
                    log.write(
                        "signature",
                        "observed",
                        evidence="signed indicator in authenticated taxpayer session",
                        limitation=(
                            "signer action is not independently verified; not identity proof"
                        ),
                    )
                    announced.add("signed")
                if not review.locator("input[type=date]").input_value():
                    if "dob" not in announced:
                        print("Enter the existing sample date of birth; do not invent one.")
                        announced.add("dob")
                else:
                    button = review.get_by_role("button", name="Continue", exact=True)
                    if control_matches_now(button, ":enabled") and "review_continued" not in announced:
                        announced.add("review_continued")
                        button.click()
                        continue
                    if "review_continued" in announced and "review_error" not in announced:
                        print("Complete any remaining review fields and continue in the portal.")
                        announced.add("review_error")
            elif "review" not in announced:
                print("Review the sample draft, confirm the declaration, and sign it yourself.")
                announced.add("review")
            if not signed.is_visible():
                announced.discard("review_continued")
                announced.discard("review_error")
        elif verify.is_visible():
            camera = verify.get_by_role("checkbox", name="I agree to the live camera check.")
            unavailable = verify.get_by_text("The live camera check is not available", exact=False)
            button = verify.get_by_role("button", name="Continue", exact=True)
            if require_camera and unavailable.is_visible():
                raise CheckFailed("camera_unavailable_do_not_submit")
            if control_matches_now(button, ":enabled") and (
                unavailable.is_visible()
                or (camera.is_visible() and control_matches_now(camera, ":checked"))
            ):
                button.click()
                continue
            if camera.is_visible() and "camera" not in announced:
                print(
                    "Choose the camera option; if declining, select Continue for assisted "
                    "verification."
                )
                announced.add("camera")
        page.wait_for_timeout(250)


def submit(args, log, context):
    from playwright.sync_api import sync_playwright

    attempt = OUTPUT / f"attempt-{args.attempt_id}.json"
    with attempt.open("x", encoding="utf-8") as stream:
        json.dump(
            {"at": utc(), "status": "reserved_do_not_resubmit", "evidence": log.path.name}, stream
        )
    log.write("submission_reservation", "passed", attempt_id=args.attempt_id)
    gate = SingleSubmission(args.allow_human_verification)
    token = {}
    human_failure = {}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=False,
            channel=None if args.browser_channel == "chromium" else args.browser_channel,
            # Playwright >=1.60 omits this; headed Windows Edge can exit during Entra sign-in.
            # https://github.com/microsoft/playwright/issues/42379
            args=["--enable-automation"]
            if sys.platform == "win32" and args.browser_channel == "msedge"
            else [],
        )
        browser_context = browser.new_context(
            storage_state=args.storage_state if args.storage_state else None,
            service_workers="block",
        )

        def guard(route):
            request = route.request
            parsed = urlparse(request.url)
            if failure_blocks_request(human_failure, request.method, request.url):
                route.abort()
                return
            if parsed.path.startswith("/api/") and parsed.netloc != urlparse(PORTAL).netloc:
                route.abort()
                return
            if parsed.netloc == urlparse(PORTAL).netloc and parsed.path.startswith("/api/"):
                if request.method not in {"GET", "HEAD", "OPTIONS"}:
                    header = request.headers.get("authorization", "")
                    if not parse_token_subject(header):
                        route.abort()
                        return
                    if request.method == "POST" and parsed.path == "/api/v1/cases":
                        token["authorization"] = header
                        if args.require_face_before_filing and not filing_face_draft_id(request):
                            # Checked before the single-submission gate is consumed.
                            human_failure["code"] = "face_draft_missing_do_not_submit"
                            log.write("human_verification", "failed", code=human_failure["code"])
                            route.abort()
                            return
                if not gate.permit(request.method, parsed.path):
                    action = gate.human_action(parsed.path)
                    if action:
                        human_failure["code"] = "human_verification_repeat_blocked"
                        human_failure["action"] = action
                        log.write(
                            "human_verification",
                            "failed",
                            code=human_failure["code"],
                            action=action,
                            phase="after_filing" if gate.case_id else "before_filing",
                        )
                    route.abort()
                    return
                if (
                    args.allow_human_verification
                    and request.method == "POST"
                    and parsed.path == "/api/v1/cases"
                ):
                    # Bind before the UI can send the taxpayer's held consent for this case.
                    response = route.fetch(max_redirects=0)
                    if response.status == 201:
                        gate.bind_case(response.json()["case_id"])
                    route.fulfill(response=response)
                    return
            route.continue_()

        browser_context.route("**/*", guard)
        browser_context.on(
            "response", lambda response: record_human_response(response, gate, log, human_failure)
        )
        page = browser_context.new_page()
        on_human_failure = lambda: wait_for_browser_cleanup(page, browser, log)
        page.goto(PORTAL)
        print(f"Sign in interactively as {JOHN_UPN}. Never enter credentials in this terminal.")
        if args.sample_w2:
            new_claim = page.get_by_role("button", name="File New Claim", exact=True)
            new_claim.wait_for(timeout=1800000)
            if not page.get_by_text(JOHN_UPN, exact=False).count():
                raise CheckFailed("john_signed_in_identity_not_visible")
            log.write(
                "portal_login",
                "observed",
                initiating_taxpayer=JOHN,
                proof="UI account; backend validates authenticated requests",
            )
            new_claim.click()
            page.locator("#document-w2").set_input_files(args.sample_w2)
            page.locator("#document-driver_license").set_input_files(args.sample_license)
            page.get_by_role("checkbox", name="These are sample documents", exact=False).check()
            log.write("sample_files_selected", "passed", source="operator_supplied_existing_files")
            with page.expect_response(
                lambda response: (
                    urlparse(response.url).path == "/api/v1/document-reviews"
                    and response.request.method == "POST"
                ),
                timeout=240000,
            ) as review_response:
                page.get_by_role("button", name="Read my documents", exact=True).click()
            if not review_response.value.ok:
                raise CheckFailed("sample_document_review_failed")
            log.write("sample_document_review", "passed", meaning="extraction_not_identity_proof")
        print("Use only existing sample data. Personally review and sign the draft.")
        print("After review and identity-choice steps, one claim will be submitted automatically.")
        log.write("taxpayer_review", "started", deadline_seconds=1800)
        wait_for_taxpayer_review(
            page,
            log,
            require_camera=args.allow_human_verification,
            require_face_draft=args.require_face_before_filing,
            failure=human_failure,
            on_failure=on_human_failure,
        )
        stop_for_human_failure(human_failure, on_human_failure)
        claim_form = page.get_by_role("form", name="File your claim", exact=True)
        claim_form.wait_for(timeout=10000)
        if not page.get_by_text(JOHN_UPN, exact=False).count():
            raise CheckFailed("john_signed_in_identity_not_visible")
        log.write("draft_ready", "passed", initiating_taxpayer=JOHN, expected_examiner=SHERLOCK)
        submit_button = claim_form.get_by_role(
            "button", name=re.compile(r"^(?:File claim|Retry the same submission)$")
        )
        retry = submit_button.inner_text(timeout=10000).strip() == "Retry the same submission"
        if args.allow_human_verification and retry:
            raise CheckFailed("retry_not_authorized")
        with page.expect_response(
            lambda response: (
                urlparse(response.url).path == "/api/v1/cases" and response.request.method == "POST"
            ),
            timeout=60000,
        ) as pending:
            stop_for_human_failure(human_failure, on_human_failure)
            if args.require_face_before_filing:
                assert_face_draft_passed(claim_form)
            elif args.allow_human_verification:
                assert_final_camera_choice(claim_form)
            gate.armed = True
            submit_button.click()
        response = pending.value
        if response.status != 201 and not (retry and response.status == 200):
            raise CheckFailed("claim_create_not_confirmed_do_not_resubmit")
        claim = response.json()
        case_id = str(UUID(claim["case_id"]))
        reference = claim["claim_reference"]
        log.write(
            "claim_created",
            "passed",
            case_id=case_id,
            claim_reference=reference,
            newly_created=response.status == 201,
        )
        # The reservation remains consumed even if the response or later polling is lost.
        with attempt.open("w", encoding="utf-8") as stream:
            json.dump(
                {
                    "at": utc(),
                    "status": "created",
                    "case_id": case_id,
                    "claim_reference": reference,
                },
                stream,
            )
        if args.allow_human_verification:
            before = args.require_face_before_filing
            log.write(
                "human_verification_scope",
                "observed",
                case_id=case_id,
                guard_version="new-case-human-verification-v1",
                face_check_timing="before_filing" if before else "after_filing",
                actions=(["draft_create", "draft_face_start"] if before else [])
                + ["face_consent", "face_start", "challenge_issue", "challenge_verification"],
                once_each=True,
                no_harness_consent_camera_signature_or_code_submission=True,
                no_mock_release_or_older_case_writes=True,
            )
            print(
                "JOHN: Your claim is filed once. Do NOT click File claim again. "
                + (
                    "Your live camera check was completed before filing. "
                    if before
                    else "Complete the portal's consent and live camera check yourself. "
                )
                + "Then choose Get my code and enter/submit your return code yourself. "
                "The harness will not consent, use the camera, or submit the code for you.",
                flush=True,
            )
        deadline = time.monotonic() + args.poll_seconds
        previous = None
        while time.monotonic() < deadline:
            stop_for_human_failure(human_failure, on_human_failure)
            result = browser_context.request.get(
                PORTAL + "/api/v1/cases/" + case_id, headers=token, timeout=20000
            )
            if not result.ok:
                raise CheckFailed("portal_status_read_failed")
            status = result.json()
            current = (status["state"], status["delivery"], status["record_version"])
            if current != previous:
                log.write(
                    "portal_status",
                    "observed",
                    case_id=case_id,
                    state=current[0],
                    delivery=current[1],
                    record_version=current[2],
                )
                previous = current
            metadata = ledger_metadata(case_id)
            if metadata.get("case", {}).get("taxpayer_id") != JOHN:
                raise CheckFailed("claim_ledger_subject_mismatch")
            if metadata["case"]["examiner_id"] != SHERLOCK:
                raise CheckFailed("claim_examiner_mismatch")
            log.write(
                "ledger_status",
                "observed",
                case_id=case_id,
                **metadata,
                agent_identities=identities(metadata, context.get("expected_workloads", {})),
            )
            log.write(
                "dispatcher_log_tail",
                "observed",
                lines=dispatcher_logs(context["revision"]),
                correlation="revision-wide tail; not attributable to this claim alone",
            )
            if args.allow_human_verification and current[0] == "HoldReleased":
                log.write(
                    "submission_observation",
                    "observed",
                    code="backend_reports_simulated_hold_release_verify_receipt",
                )
                browser.close()
                return 0
            if current[0] == "DecisionRecorded" or (
                not args.allow_human_verification
                and current[0] in {"HoldReleased", "ExecutionPending"}
            ):
                raise CheckFailed("decision_or_execution_observed_stop_for_human_review")
            if current[0] in {"NeedsExaminerReview", "Held"} or (
                current[0] == "AwaitingTaxpayer" and not args.allow_human_verification
            ):
                log.write(
                    "submission_observation",
                    "incomplete",
                    code="human_follow_up_required_not_full_agent_acceptance",
                )
                browser.close()
                return 2
            page.wait_for_timeout(10000)
        browser.close()
        raise CheckFailed("observation_deadline_exceeded_no_full_agent_acceptance")


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preflight", action="store_true", help="Read-only checks (default)")
    mode.add_argument("--submit", action="store_true")
    parser.add_argument("--confirm-one-sample-claim", action="store_true")
    parser.add_argument("--attempt-id", type=UUID, help="Durable one-shot identifier; never reuse")
    parser.add_argument(
        "--storage-state", help="Existing Playwright state under ignored .local only"
    )
    parser.add_argument("--poll-seconds", type=int, default=300)
    parser.add_argument(
        "--allow-human-verification",
        action="store_true",
        help="Permit John's own one-shot Face/challenge UI actions for the new case only",
    )
    parser.add_argument(
        "--require-face-before-filing",
        action="store_true",
        help="Use with the backend's face-before-filing flag on: file only after John's own "
        "live camera check shows Completed, and only with that draft attached",
    )
    parser.add_argument(
        "--browser-channel",
        choices=("msedge", "chrome", "chromium"),
        default="msedge",
        help="Existing installed browser; default: msedge",
    )
    parser.add_argument("--sample-w2", help="Existing sample W-2 path; used only in --submit")
    parser.add_argument("--sample-license", nargs="+", help="Existing sample license file path(s)")
    parser.add_argument("--self-check", action="store_true", help="Offline focused tests only")
    args = parser.parse_args(argv)
    if args.submit and (not args.confirm_one_sample_claim or args.attempt_id is None):
        parser.error("--submit requires --confirm-one-sample-claim and --attempt-id UUID")
    if args.allow_human_verification and not args.submit:
        parser.error("--allow-human-verification requires --submit")
    if args.require_face_before_filing and not args.allow_human_verification:
        parser.error("--require-face-before-filing requires --allow-human-verification")
    if not 10 <= args.poll_seconds <= 1800:
        parser.error("--poll-seconds must be between 10 and 1800")
    if bool(args.sample_w2) != bool(args.sample_license):
        parser.error("--sample-w2 and --sample-license must be supplied together")
    for path in ([args.sample_w2] + args.sample_license) if args.sample_w2 else []:
        if not Path(path).is_file():
            parser.error("Every supplied sample path must be an existing file")
    if args.storage_state and not Path(args.storage_state).resolve().is_relative_to(
        ROOT / ".local"
    ):
        parser.error("--storage-state must be beneath the ignored repository .local folder")
    return args


def main(argv=None):
    args = arguments(argv)
    if args.self_check:
        import unittest

        suite = unittest.defaultTestLoader.discover(
            str(Path(__file__).parent), "test_portal_submission.py"
        )
        return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1
    log = Evidence()
    log.write(
        "scope",
        "observed",
        mode="submit" if args.submit else "preflight",
        portal=PORTAL,
        workbench=WORKBENCH,
        synthetic_only=True,
        no_payment=True,
        no_examiner_decision=True,
        human_verification=args.allow_human_verification,
        guard_version="new-case-human-verification-v1" if args.allow_human_verification else "default",
    )
    ok, context = preflight(log)
    if not ok:
        log.write("preflight", "failed", code="live_submission_blocked")
        print(f"Evidence: {log.path}")
        return 1
    log.write("preflight", "passed")
    if args.submit:
        try:
            from playwright.sync_api import Error as BrowserError
        except ImportError:
            log.write("submission", "failed", code="playwright_package_missing_no_claim_submitted")
            print(f"Evidence: {log.path}")
            return 1
        submission_started = time.monotonic()
        try:
            outcome = submit(args, log, context)
            print(f"Evidence: {log.path}")
            return outcome
        except (
            CheckFailed,
            BrowserError,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            subprocess.TimeoutExpired,
        ) as error:
            log.write(
                "submission",
                "failed",
                code=str(error) if isinstance(error, CheckFailed) else type(error).__name__,
                instruction="do_not_retry_submit_inspect_existing_claims",
                **submission_failure_details(error, submission_started),
            )
            print(f"Evidence: {log.path}")
            return 1
    print(f"Evidence: {log.path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
