"""Typed runtime configuration and RGPD outbound-data warning guard."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

from invoice_audit_hub.errors import get_docs_base_url, normalize_docs_base_url

logger = logging.getLogger("invoice_audit_hub")

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
_WARNED_DESTINATIONS: set[str] = set()


def warn_if_data_leaves_machine(endpoint_url: str) -> bool:
    """Emit a warning once per non-local destination host before sending invoice PII.

    Returns True if a warning was emitted (non-local host, first time seen),
    False if the host is local or was already warned.
    """
    if not endpoint_url:
        return False
    parsed = urlparse(endpoint_url)
    host = (parsed.hostname or "").lower()
    if not host or host in _LOCAL_HOSTS:
        return False
    destination = f"{parsed.scheme or 'https'}://{host}"
    if destination in _WARNED_DESTINATIONS:
        return False
    _WARNED_DESTINATIONS.add(destination)
    logger.warning(
        "RGPD NOTICE: datos de facturas (posible PII: NIF/CIF, nombres, IBAN) "
        "saldran de la maquina local hacia '%s'. Asegure DPA/contrato de encargo "
        "de tratamiento y desactive entrenamiento con datos de cliente.",
        destination,
    )
    return True


def reset_privacy_warnings() -> None:
    """Clear destination warning cache (intended for tests)."""
    _WARNED_DESTINATIONS.clear()


@dataclass(frozen=True)
class AppConfig:
    """Runtime settings with zero mandatory API keys for local execution."""

    env: str = field(default_factory=lambda: os.getenv("IAH_ENV", "dev").strip().lower())
    api_key: str = field(default_factory=lambda: os.getenv("IAH_API_KEY", "").strip())
    hmac_secret: str = field(default_factory=lambda: os.getenv("IAH_HMAC_SECRET", "").strip())
    db_path: Path = field(default_factory=lambda: Path(os.getenv("IAH_DB_PATH", "outputs/ledger.sqlite")))
    aeat_rounding_tolerance: Decimal = field(
        default_factory=lambda: Decimal(os.getenv("IAH_AEAT_ROUNDING_TOLERANCE", "0.02"))
    )
    po_tolerance_pct: Decimal = field(
        default_factory=lambda: Decimal(os.getenv("IAH_PO_TOLERANCE_PCT", "0.001"))
    )
    llm_base_url: str = field(default_factory=lambda: os.getenv("IAH_LLM_BASE_URL", "").strip())
    llm_api_key: str = field(default_factory=lambda: os.getenv("IAH_LLM_API_KEY", "").strip())
    llm_model: str = field(default_factory=lambda: os.getenv("IAH_LLM_MODEL", "qwen2.5vl:7b").strip())
    llm_timeout_seconds: int = field(
        default_factory=lambda: int(os.getenv("IAH_LLM_TIMEOUT_SECONDS", "60"))
    )
    docs_base_url: str = field(default_factory=get_docs_base_url)

    def __post_init__(self) -> None:
        object.__setattr__(self, "docs_base_url", normalize_docs_base_url(self.docs_base_url))

    @property
    def is_production(self) -> bool:
        return self.env == "prod"
