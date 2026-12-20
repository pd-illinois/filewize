from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWKClient
from jwt.exceptions import InvalidTokenError, PyJWKClientConnectionError, PyJWKClientError

from filewize.config import Settings
from filewize.errors import CaseError


@dataclass(frozen=True)
class Principal:
    subject: UUID
    roles: frozenset[str]
    expires_at: datetime | None = None


bearer = HTTPBearer(auto_error=False)


class EntraAuthentication:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.keys = PyJWKClient(
            f"https://login.microsoftonline.com/{settings.tenant_id}/discovery/v2.0/keys",
            timeout=5,
        )

    def __call__(
        self, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
    ) -> Principal:
        if not self.settings.identity_configured:
            raise CaseError("identity_not_configured", 503)
        if not credentials:
            raise CaseError("authentication_required", 401)
        try:
            key = self.keys.get_signing_key_from_jwt(credentials.credentials)
            claims = jwt.decode(
                credentials.credentials,
                key.key,
                algorithms=["RS256"],
                audience=str(self.settings.api_client_id),
                issuer=f"https://login.microsoftonline.com/{self.settings.tenant_id}/v2.0",
                options={"require": ["exp", "iat", "nbf", "oid", "tid", "aud", "iss", "scp"]},
            )
            if claims["tid"] != str(self.settings.tenant_id):
                raise CaseError("invalid_tenant", 401)
            scopes = claims["scp"]
            if not isinstance(scopes, str) or "Cases.Access" not in scopes.split():
                raise CaseError("delegated_scope_required", 403)
            roles = claims.get("roles", [])
            if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
                raise CaseError("invalid_roles", 401)
            return Principal(
                UUID(claims["oid"]),
                frozenset(roles),
                datetime.fromtimestamp(claims["exp"], UTC),
            )
        except PyJWKClientConnectionError as exc:
            raise CaseError("identity_provider_unavailable", 503) from exc
        except (InvalidTokenError, PyJWKClientError, ValueError, TypeError) as exc:
            raise CaseError("invalid_access_token", 401) from exc
