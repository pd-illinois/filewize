"""Submit a synthetic taxpayer claim through the live portal API, as the signed-in taxpayer.

Mirrors the portal's own flow (upload W-2, PA-40, driver's license -> Document
Intelligence review -> confirm -> file) so the claim takes the same path a person
would. Sign-in is the portal SPA's authorization-code + PKCE flow on the registered
http://localhost:5173 redirect, so the taxpayer authenticates in the browser (MFA
works) and no password or token is stored.

Synthetic documents only.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise SubmitError(f"set {name} (see `azd env get-values` after provisioning)")
    return value


# Deployment-specific values come from the environment; resolved lazily so --help works.
TENANT_ID = os.environ.get("AZURE_TENANT_ID", "")
PORTAL_CLIENT_ID = os.environ.get("FILEWIZE_PORTAL_CLIENT_ID", "")
API_SCOPE = os.environ.get("FILEWIZE_API_SCOPE", "")
BASE_URL = os.environ.get("FILEWIZE_PORTAL_URL", "")
REDIRECT_PORT = 5173
REDIRECT_URI = f"http://localhost:{REDIRECT_PORT}/auth/callback.html"
CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}
SCENARIOS = (
    "unavailable",
    "clean_eligible",
    "high_risk",
    "missing_document",
    "proofing_failed",
    "provider_outage",
    "conflicting_evidence",
    "challenge_failed",
    "challenge_expired",
    "challenge_unavailable",
)


class SubmitError(Exception):
    pass


def content_type_for(path: Path) -> str:
    try:
        return CONTENT_TYPES[path.suffix.lower()]
    except KeyError:
        raise SubmitError(f"{path.name}: use a PDF, PNG or JPEG file") from None


def to_cents(dollars: str) -> int:
    whole, _, fraction = dollars.partition(".")
    if not (whole.isdigit() and fraction.isdigit() or whole.isdigit() and not fraction):
        raise SubmitError(f"invalid dollar amount: {dollars!r}")
    return int(whole) * 100 + int(fraction.ljust(2, "0")[:2])


def build_filing(
    key: uuid.UUID,
    review: dict,
    document_ids: list[str],
    overrides: dict,
    scenario: str,
) -> dict:
    """Combine the extracted information with explicit overrides, failing closed on gaps."""
    info = {**review["information"], **{k: v for k, v in overrides.items() if v is not None}}
    required = ("full_name", "address", "total_income_cents", "state_refund_cents", "tax_year")
    missing = [name for name in required if info.get(name) in (None, "")]
    if missing:
        raise SubmitError(
            "documents did not yield: " + ", ".join(missing) + "; pass the matching --name/"
            "--address/--income/--refund/--year option"
        )
    confirmed = {name: info[name] for name in required}
    if info.get("date_of_birth"):
        confirmed["date_of_birth"] = info["date_of_birth"]
    return {
        "schema_version": "1",
        "synthetic": True,
        "synthetic_reference": f"SYN-{str(key).upper()}",
        "tax_year": confirmed["tax_year"],
        "requested_refund_cents": confirmed["state_refund_cents"],
        "documents": document_ids,
        "simulation_scenario": scenario,
        "review_id": review["review_id"],
        "information_confirmed": True,
        "confirmed_information": confirmed,
    }


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _http(request: urllib.request.Request, timeout: int) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def sign_in(login_hint: str | None) -> str:
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(16)
    result: dict[str, str] = {}
    received = threading.Event()

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/auth/callback.html":
                self.send_response(404)
                self.end_headers()
                return
            result.update({k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Signed in. You can close this tab and return to the terminal.")
            received.set()

        def log_message(self, *_args):
            return

    try:
        server = HTTPServer(("127.0.0.1", REDIRECT_PORT), Callback)
    except OSError as error:
        raise SubmitError(
            f"port {REDIRECT_PORT} is in use (stop the portal dev server first)"
        ) from error
    threading.Thread(target=server.serve_forever, daemon=True).start()
    query = {
        "client_id": PORTAL_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "response_mode": "query",
        "scope": API_SCOPE,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    if login_hint:
        query["login_hint"] = login_hint
    url = (
        f"https://login.microsoftonline.com/{TENANT_ID}/oauth2/v2.0/authorize?"
        + urllib.parse.urlencode(query)
    )
    print("Opening the browser to sign in. If it does not open, visit:\n" + url + "\n")
    webbrowser.open(url)
    try:
        if not received.wait(300):
            raise SubmitError("sign-in timed out")
    finally:
        server.shutdown()
    if result.get("state") != state or "code" not in result:
        raise SubmitError(f"sign-in failed: {result.get('error', 'invalid_response')}")
    body = urllib.parse.urlencode(
        {
            "client_id": PORTAL_CLIENT_ID,
            "grant_type": "authorization_code",
            "code": result["code"],
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
            "scope": API_SCOPE,
        }
    ).encode()
    # Entra requires an Origin header for SPA-registered redirect URIs.
    request = urllib.request.Request(
        f"https://login.microsoftonline.com/{TENANT_ID}/oauth2/v2.0/token",
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": f"http://localhost:{REDIRECT_PORT}",
        },
    )
    status, payload = _http(request, 30)
    token = json.loads(payload)
    if status != 200 or "access_token" not in token:
        raise SubmitError(f"token request failed: {token.get('error', status)}")
    return token["access_token"]


def token_identity(token: str) -> str:
    segment = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
    who = f"{claims.get('name', '?')} <{claims.get('preferred_username', '?')}>"
    return f"{who} oid={claims.get('oid')}"


class Api:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.token = token

    def call(
        self,
        method: str,
        path: str,
        *,
        key: uuid.UUID | None = None,
        body: bytes | None = None,
        content_type: str = "application/json",
        timeout: int = 120,
    ) -> dict:
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": content_type}
        if key:
            headers["Idempotency-Key"] = str(key)
        request = urllib.request.Request(
            self.base_url + path, data=body, headers=headers, method=method
        )
        status, payload = _http(request, timeout)
        try:
            data = json.loads(payload) if payload else {}
        except ValueError:
            data = {}
        if status >= 400:
            code = data.get("error", {}).get("code", "unknown") if isinstance(data, dict) else "?"
            raise SubmitError(f"{method} {path} -> HTTP {status} ({code})")
        return data


def run(args: argparse.Namespace) -> int:
    files = {"w2": args.w2, "pa40": args.pa40, "driver_license": args.license}
    for kind, path in files.items():
        if not path.is_file():
            raise SubmitError(f"{kind}: file not found: {path}")
        content_type_for(path)
    if not args.confirm_synthetic:
        raise SubmitError("pass --confirm-synthetic to confirm these are sample documents")

    for name in ("AZURE_TENANT_ID", "FILEWIZE_PORTAL_CLIENT_ID", "FILEWIZE_API_SCOPE"):
        _required(name)
    if not args.base_url:
        raise SubmitError("pass --base-url or set FILEWIZE_PORTAL_URL")
    token = sign_in(args.login_hint)
    print("Signed in as:", token_identity(token))
    api = Api(args.base_url, token)

    ids = []
    for kind, path in files.items():
        receipt = api.call(
            "POST",
            f"/api/v1/documents/{kind}",
            key=uuid.uuid4(),
            body=path.read_bytes(),
            content_type=content_type_for(path),
        )
        ids.append(receipt["document_id"])
        print(f"Uploaded {kind}: {receipt['document_id']}")

    print("Reading documents with Document Intelligence (can take a few minutes)...")
    review = api.call(
        "POST",
        "/api/v1/document-reviews",
        key=uuid.uuid4(),
        body=json.dumps({"documents": ids}).encode(),
        timeout=600,
    )
    print("Extracted:", json.dumps(review["information"]))
    for warning in review.get("warnings", []):
        print("Warning:", warning)

    overrides = {
        "full_name": args.name,
        "address": args.address,
        "total_income_cents": to_cents(args.income) if args.income else None,
        "state_refund_cents": to_cents(args.refund) if args.refund else None,
        "tax_year": args.year,
        "date_of_birth": args.dob,
    }
    key = uuid.uuid4()
    filing = build_filing(key, review, ids, overrides, args.scenario)
    case = api.call("POST", "/api/v1/cases", key=key, body=json.dumps(filing).encode())
    print(
        f"Filed: {case.get('claim_reference')} "
        f"case_id={case.get('case_id')} state={case.get('state')}"
    )
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--w2", type=Path, required=True)
    p.add_argument("--pa40", type=Path, required=True)
    p.add_argument("--license", type=Path, required=True, help="driver's license image or PDF")
    p.add_argument("--confirm-synthetic", action="store_true")
    p.add_argument("--login-hint", help="taxpayer UPN to pre-fill at sign-in")
    p.add_argument("--base-url", default=BASE_URL)
    p.add_argument("--scenario", choices=SCENARIOS, default="unavailable")
    p.add_argument("--name", help="override extracted full name")
    p.add_argument("--address", help="override extracted address")
    p.add_argument("--income", help="override total income in dollars, e.g. 52000.00")
    p.add_argument("--refund", help="override state refund in dollars, e.g. 640.00")
    p.add_argument("--year", type=int, help="override tax year")
    p.add_argument("--dob", help="synthetic date of birth (YYYY-MM-DD) to compare with the license")
    return p


def main(argv: list[str] | None = None) -> int:
    try:
        return run(parser().parse_args(argv))
    except SubmitError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
