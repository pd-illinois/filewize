import json
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime
from shutil import which
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

from azure.core.exceptions import AzureError
from azure.identity import ManagedIdentityCredential

from filewize.errors import CaseError

GRAPH_SCOPE = "https://graph.microsoft.com/.default"
GRAPH_ROOT = "https://graph.microsoft.com/v1.0/"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def graph_get(path):
    executable = which("az")
    if not executable:
        raise CaseError("examiner_directory_cli_unavailable", 503)
    result = subprocess.run(
        [
            executable,
            "rest",
            "--method",
            "get",
            "--url",
            "https://graph.microsoft.com/v1.0/" + path,
            "--only-show-errors",
            "-o",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise CaseError("examiner_directory_unavailable", 503)
    return json.loads(result.stdout)


def managed_graph_get(path, credential):
    if not path or path.startswith(("/", "\\")):
        raise CaseError("examiner_directory_path_invalid", 503)
    try:
        token = credential.get_token(GRAPH_SCOPE)
        url = GRAPH_ROOT + quote(path, safe="/?$&=',()")
        request = Request(url, headers={"Authorization": f"Bearer {token.token}"})
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            if response.status != 200:
                raise CaseError("examiner_directory_unavailable", 503)
            body = response.read(1024 * 1024 + 1)
            if len(body) > 1024 * 1024:
                raise CaseError("examiner_directory_response_too_large", 503)
            result = json.loads(body)
            if not isinstance(result, dict):
                raise CaseError("examiner_directory_response_invalid", 503)
            return result
    except (
        AzureError,
        HTTPError,
        URLError,
        TimeoutError,
        json.JSONDecodeError,
        UnicodeError,
    ) as exc:
        raise CaseError("examiner_directory_unavailable", 503) from exc


@contextmanager
def directory_reader(settings):
    if settings.directory_identity_client_id is None:
        yield graph_get
        return
    with ManagedIdentityCredential(
        client_id=str(settings.directory_identity_client_id)
    ) as credential:
        yield lambda path: managed_graph_get(path, credential)


def eligible_examiners(settings, read=graph_get):
    if not settings.workforce_client_id or not settings.api_client_id:
        raise CaseError("examiner_directory_not_configured", 503)
    memberships = []
    for application in (settings.workforce_client_id, settings.api_client_id):
        response = read(f"servicePrincipals?$filter=appId eq '{application}'&$select=id,appRoles")
        values = response.get("value", [])
        if not values:
            return set()
        if len(values) != 1:
            raise CaseError("examiner_role_application_unavailable", 503)
        principal = values[0]
        role = next(
            (
                role
                for role in principal["appRoles"]
                if role["value"] == "Examiner" and role["isEnabled"]
            ),
            None,
        )
        if role is None:
            return set()
        page = read(
            f"servicePrincipals/{principal['id']}/appRoleAssignedTo"
            "?$select=principalId,principalType,appRoleId"
        )
        members = set()
        while True:
            for assignment in page["value"]:
                if assignment["appRoleId"] != role["id"]:
                    continue
                if assignment["principalType"] == "User":
                    members.add(UUID(assignment["principalId"]))
                elif assignment["principalType"] == "Group":
                    raise CaseError("examiner_group_expansion_requires_approval", 503)
            more = page.get("@odata.nextLink")
            if not more:
                break
            if not more.startswith(GRAPH_ROOT):
                raise CaseError("examiner_directory_page_invalid", 503)
            page = read(more[len(GRAPH_ROOT) :])
        memberships.append(members)
    eligible = memberships[0] & memberships[1]
    enabled = set()
    for identity in eligible:
        user = read(f"users/{identity}?$select=id,accountEnabled")
        if user.get("accountEnabled") is True and user["id"] == str(identity):
            enabled.add(identity)
    return enabled


def sync_roster(database, read=graph_get):
    eligible = eligible_examiners(database.settings, read)
    now = datetime.now(UTC)
    with database.transaction() as connection:
        connection.execute("SELECT position FROM examiner_assignment_cursor FOR UPDATE")
        connection.execute("UPDATE examiner_roster SET eligible=false")
        for identity in eligible:
            connection.execute(
                "INSERT INTO examiner_roster VALUES (%s,%s,true,'entra_role_assignment') "
                "ON CONFLICT(examiner_id) DO UPDATE SET "
                "eligible=true,verified_at=EXCLUDED.verified_at",
                (identity, now),
            )
    if not eligible:
        raise CaseError("examiner_assignment_not_configured", 503)
    return len(eligible)
