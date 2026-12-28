"""Fail-closed X-API-Key and raw-body HMAC-SHA256 webhook verification."""

from __future__ import annotations

import hashlib
import hmac

from invoice_audit_hub.config import AppConfig
from invoice_audit_hub.errors import (
    err_invalid_api_key,
    err_invalid_hmac,
    err_security_misconfigured,
)


def compute_hmac_signature(raw_body: bytes, secret: str) -> str:
    """Compute hex HMAC-SHA256 over exact raw HTTP body bytes (never re-serialized JSON)."""
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_hmac_signature(raw_body: bytes, signature_header: str | None, secret: str) -> bool:
    """Timing-safe verification of X-IAH-Signature over exact raw request bytes."""
    if not signature_header or not secret:
        return False
    expected = compute_hmac_signature(raw_body, secret)
    provided = signature_header.strip()
    if not provided.startswith("sha256="):
        provided = f"sha256={provided}"
    return hmac.compare_digest(expected, provided)


def enforce_api_key(config: AppConfig, provided_key: str | None) -> None:
    """Enforce fail-closed API key authentication (HTTP 503 if unconfigured in production)."""
    if config.is_production and not config.api_key:
        raise err_security_misconfigured()
    if not config.api_key:
        # In dev/test without configured key, allow local execution explicitly
        return
    if not provided_key or not hmac.compare_digest(provided_key.strip(), config.api_key):
        raise err_invalid_api_key()


def enforce_webhook_hmac(
    config: AppConfig,
    raw_body: bytes,
    signature_header: str | None,
    *,
    disable_hmac_for_selftest: bool = False,
) -> None:
    """Enforce fail-closed HMAC-SHA256 verification on exact raw body bytes."""
    if disable_hmac_for_selftest:
        return
    if config.is_production and not config.hmac_secret:
        raise err_security_misconfigured()
    secret = config.hmac_secret
    if not secret:
        # Even in dev, require a non-empty secret for webhook intake unless explicitly configured
        raise err_security_misconfigured()
    if not verify_hmac_signature(raw_body, signature_header, secret):
        raise err_invalid_hmac()
