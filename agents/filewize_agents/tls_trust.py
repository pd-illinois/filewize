"""TLS trust source for hosted outbound clients.

The hosted runtime's egress proxy re-signs TLS with its own CA. That CA is in the system trust
store but not in the certifi bundle several SDKs use by default. Verification always stays on;
only the trust source changes. FILEWIZE_TLS_CA_SOURCE=certifi reverts to the SDK defaults.
"""

import os
import ssl

from .bindings import AgentFailure

CA_SOURCES = ("system", "certifi")
DEFAULT_CA_SOURCE = "system"


def ca_source_from_env() -> str:
    source = os.environ.get("FILEWIZE_TLS_CA_SOURCE", "").strip().lower() or DEFAULT_CA_SOURCE
    if source not in CA_SOURCES:
        raise AgentFailure("invalid_tls_ca_source_configuration")
    return source


def system_trust_context(ca_source: str) -> ssl.SSLContext | None:
    """Verifying context over the system store; None keeps the SDK default. Fails closed."""
    if ca_source == "certifi":
        return None
    context = ssl.create_default_context()
    paths = ssl.get_default_verify_paths()
    if context.cert_store_stats()["x509_ca"] < 1 and not (
        paths.capath and os.path.isdir(paths.capath) and os.listdir(paths.capath)
    ):
        raise AgentFailure("system_ca_bundle_unavailable")
    return context
