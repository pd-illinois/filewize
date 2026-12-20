"""Build the Teams app package for the examiner workbench.

Usage (values come from `azd env get-values` after `azd provision`):

    python tools/package-teams-app.py --fqdn <examiner-fqdn> \
        --teams-app-id <examiner client app id> --api-app-id <workforce API app id>

The Teams app id is the Entra client application (SPA) id of the examiner workbench.
The same values can be supplied as EXAMINER_FQDN, TEAMS_APP_ID and API_APP_ID.
"""

import argparse
import hashlib
import json
import os
import re
import zipfile
from pathlib import Path

GUID = re.compile(r"^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
HOSTNAME = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(\.[A-Za-z0-9-]{1,63})+$")


def render_manifest(template: str, fqdn: str, teams_app_id: str, api_app_id: str) -> bytes:
    if not HOSTNAME.match(fqdn):
        raise SystemExit("--fqdn must be a bare host name such as examiner.<env>.azurecontainerapps.io")
    for label, value in (("--teams-app-id", teams_app_id), ("--api-app-id", api_app_id)):
        if not GUID.match(value):
            raise SystemExit(f"{label} must be a GUID")
    rendered = (
        template.replace("{{EXAMINER_FQDN}}", fqdn)
        .replace("{{TEAMS_APP_ID}}", teams_app_id)
        .replace("{{API_APP_ID}}", api_app_id)
    )
    json.loads(rendered)
    return rendered.encode("utf-8")


def package(fqdn: str, teams_app_id: str, api_app_id: str, output: Path | None = None) -> Path:
    root = Path(__file__).resolve().parent.parent
    template = root.joinpath("apps", "examiner", "teams", "manifest.json").read_text(encoding="utf-8")
    manifest = render_manifest(template, fqdn, teams_app_id, api_app_id)
    brand = root.joinpath("apps", "portal", "public", "brand")
    output = output or root.joinpath(".local", "filewize-examiner-teams.zip")
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w") as archive:
        for name, content in (
            ("manifest.json", manifest),
            ("color.png", brand.joinpath("app-icon-192.png").read_bytes()),
            ("outline.png", brand.joinpath("teams-outline-32.png").read_bytes()),
        ):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, content)
    print(f"teams_package={output}")
    print(f"teams_package_sha256={hashlib.sha256(output.read_bytes()).hexdigest()}")
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--fqdn", default=os.environ.get("EXAMINER_FQDN", ""))
    parser.add_argument("--teams-app-id", default=os.environ.get("TEAMS_APP_ID", ""))
    parser.add_argument("--api-app-id", default=os.environ.get("API_APP_ID", ""))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    package(args.fqdn, args.teams_app_id, args.api_app_id, args.output)


if __name__ == "__main__":
    main()
