"""Stable error envelope contract ({code, message, type, request_id, hint, docs_url})."""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from typing import Any

DEFAULT_DOCS_ANCHOR_BASE = "RUNBOOK.md"
DEFAULT_DOCS_ANCHOR = "codigos-de-error"


class _EnvDefaultStr(str):
    """Sentinel str subclass marking DOCS_ANCHOR_BASE as unmodified from import-time env."""


def normalize_docs_base_url(raw: str | None) -> str:
    """Normalize a docs base URL/path by removing whitespace and any '#...' fragment."""
    if not raw:
        return DEFAULT_DOCS_ANCHOR_BASE
    cleaned = raw.split("#", 1)[0].strip()
    return cleaned or DEFAULT_DOCS_ANCHOR_BASE


def normalize_docs_anchor(raw: str | None) -> str:
    """Normalize a fragment anchor, stripping leading '#' and falling back cleanly."""
    if not raw:
        return DEFAULT_DOCS_ANCHOR
    cleaned = raw.lstrip(" \t\r\n#").split("#", 1)[0].strip()
    return cleaned or DEFAULT_DOCS_ANCHOR


DOCS_ANCHOR_BASE: str = _EnvDefaultStr(normalize_docs_base_url(os.getenv("IAH_DOCS_BASE_URL")))


def get_docs_base_url(base_url: str | None = None) -> str:
    """Resolve documentation base URL from explicit override, DOCS_ANCHOR_BASE, IAH_DOCS_BASE_URL, or RUNBOOK.md."""
    if base_url is not None:
        return normalize_docs_base_url(base_url)
    if not isinstance(DOCS_ANCHOR_BASE, _EnvDefaultStr):
        return normalize_docs_base_url(DOCS_ANCHOR_BASE)
    env_raw = os.getenv("IAH_DOCS_BASE_URL")
    if env_raw is not None:
        return normalize_docs_base_url(env_raw)
    return DEFAULT_DOCS_ANCHOR_BASE


@dataclass(frozen=True)
class ErrorDetail:
    code: str
    message: str
    error_type: str
    hint: str
    http_status: int = 400
    docs_anchor: str = DEFAULT_DOCS_ANCHOR
    request_id: str | None = None

    def to_envelope(
        self,
        request_id: str | None = None,
        docs_base_url: str | None = None,
    ) -> dict[str, Any]:
        rid = request_id or self.request_id or f"req_{uuid.uuid4().hex[:12]}"
        base = get_docs_base_url(docs_base_url)
        anchor = normalize_docs_anchor(self.docs_anchor)
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "type": self.error_type,
                "request_id": rid,
                "hint": self.hint,
                "docs_url": f"{base}#{anchor}",
            }
        }


class AuditHubError(Exception):
    """Domain/API exception that always renders a stable operator-friendly envelope."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        error_type: str = "validation_error",
        hint: str = "Revise el payload de entrada y consulte RUNBOOK.md.",
        http_status: int = 400,
        docs_anchor: str = DEFAULT_DOCS_ANCHOR,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.detail = ErrorDetail(
            code=code,
            message=message,
            error_type=error_type,
            hint=hint,
            http_status=http_status,
            docs_anchor=docs_anchor,
            request_id=request_id,
        )

    def to_envelope(
        self,
        request_id: str | None = None,
        docs_base_url: str | None = None,
    ) -> dict[str, Any]:
        return self.detail.to_envelope(request_id=request_id, docs_base_url=docs_base_url)


# Predefined stable error catalog
def err_unreadable_pdf(filename: str, reason: str = "Sin capa de texto extraible") -> AuditHubError:
    return AuditHubError(
        code="IAH-PARSE-002",
        message=f"Documento ilegible o sin capa de texto ({filename}): {reason}.",
        error_type="document_unreadable",
        hint="Active el paso de OCR espacial o solicite el PDF digital original al proveedor.",
        http_status=422,
        docs_anchor="iah-parse-002",
    )


def err_invalid_hmac() -> AuditHubError:
    return AuditHubError(
        code="IAH-AUTH-001",
        message="Firma HMAC-SHA256 ausente o invalida sobre el cuerpo crudo de la peticion.",
        error_type="authentication_error",
        hint="Firme los bytes exactos sin re-serializar JSON con HMAC-SHA256 y envielos en X-IAH-Signature.",
        http_status=401,
        docs_anchor="iah-auth-001",
    )


def err_invalid_api_key() -> AuditHubError:
    return AuditHubError(
        code="IAH-AUTH-002",
        message="Cabecera X-API-Key ausente o invalida.",
        error_type="authentication_error",
        hint="Configure X-API-Key con la clave activa del entorno.",
        http_status=401,
        docs_anchor="iah-auth-002",
    )


def err_security_misconfigured() -> AuditHubError:
    return AuditHubError(
        code="IAH-CFG-503",
        message="Servicio en modo fail-closed: faltan IAH_API_KEY o IAH_HMAC_SECRET en produccion.",
        error_type="configuration_error",
        hint="Defina IAH_API_KEY e IAH_HMAC_SECRET antes de exponer la API en produccion.",
        http_status=503,
        docs_anchor="iah-cfg-503",
    )


def err_erp_unknown_blocks_retry(invoice_id: str) -> AuditHubError:
    return AuditHubError(
        code="IAH-ERP-409",
        message=f"Factura {invoice_id} en estado ERP_UNKNOWN: reintento ciego prohibido.",
        error_type="idempotency_conflict",
        hint="Ejecute POST /v1/erp/reconcile-unknown para consultar al ERP antes de reenviar.",
        http_status=409,
        docs_anchor="iah-erp-409",
    )


def err_posted_state_immutable(invoice_id: str) -> AuditHubError:
    return AuditHubError(
        code="IAH-STATE-409",
        message=f"Factura {invoice_id} ya contabilizada (ERP_POSTED): no se permite degradar ni rechazar.",
        error_type="state_conflict",
        hint="Emita una factura rectificativa (R1-R5) en lugar de alterar un asiento ya contabilizado.",
        http_status=409,
        docs_anchor="iah-state-409",
    )


def err_invalid_payload(message: str, *, hint: str | None = None, http_status: int = 400) -> AuditHubError:
    return AuditHubError(
        code="IAH-PAYLOAD-001",
        message=message,
        error_type="validation_error",
        hint=hint or "Verifique que el cuerpo JSON y los campos de factura cumplen el esquema esperado.",
        http_status=http_status,
        docs_anchor="iah-payload-001",
    )


def err_not_found(invoice_id: str, *, hint: str | None = None) -> AuditHubError:
    return AuditHubError(
        code="IAH-NOTFOUND-404",
        message=f"Factura no encontrada: {invoice_id}",
        error_type="not_found",
        hint=hint or "Consulte GET /v1/review-queue para obtener los invoice_id pendientes.",
        http_status=404,
        docs_anchor="iah-notfound-404",
    )


def err_llm_not_configured() -> AuditHubError:
    return AuditHubError(
        code="IAH-LLM-001",
        message="Adaptador LLM opcional no configurado (IAH_LLM_BASE_URL vacio).",
        error_type="configuration_error",
        hint="Defina IAH_LLM_BASE_URL (ej. http://localhost:11434/v1) solo si desea activar el fallback LLM.",
        http_status=503,
        docs_anchor="iah-llm-001",
    )
