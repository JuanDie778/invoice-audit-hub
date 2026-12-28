"""Idempotent FastAPI orchestration service (A4): HMAC webhooks, audit, review queue, ERP reconcile."""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from decimal import Decimal
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from invoice_audit_hub.config import AppConfig
from invoice_audit_hub.domain.money import parse_money_str
from invoice_audit_hub.erp.mock_erp import MockERPClient
from invoice_audit_hub.erp.states import InvoiceState
from invoice_audit_hub.errors import AuditHubError, err_invalid_payload, err_not_found
from invoice_audit_hub.extractors.router import ingest_source
from invoice_audit_hub.guardrails.gating import decide_gate
from invoice_audit_hub.storage.sqlite_ledger import SQLiteLedger, build_idempotency_key


class ResolveReviewRequest(BaseModel):
    decision: str = Field(..., pattern="^(approve|reject)$")
    reviewer: str = "contable"
    field_reviews: dict[str, list[str | None]] = Field(
        default_factory=dict,
        description="Mapa field_name -> [valor_extraido, valor_confirmado_o_corregido]",
    )


class StateEventRequest(BaseModel):
    invoice_id: str
    observed_status: InvoiceState
    erp_doc_id: str | None = None


def create_app(
    *,
    config: AppConfig | None = None,
    ledger: SQLiteLedger | None = None,
    erp: MockERPClient | None = None,
    po_lookup: dict[str, Decimal] | None = None,
    disable_hmac_for_selftest: bool = False,
) -> FastAPI:
    """Create a self-contained FastAPI instance with injectable ledger/ERP for tests and CLI."""
    cfg = config or AppConfig()
    store = ledger or SQLiteLedger(cfg.db_path)
    erp_client = erp or MockERPClient()
    po_map = po_lookup or {}

    app = FastAPI(
        title="invoice-audit-hub API",
        version="0.1.0",
        description="Orquestacion idempotente de auditoria fiscal de facturas (Decimal puro + HMAC + ERP_UNKNOWN).",
    )
    app.state.config = cfg
    app.state.ledger = store
    app.state.erp = erp_client
    app.state.po_lookup = po_map

    @app.exception_handler(AuditHubError)
    async def _handle_audit_error(request: Request, exc: AuditHubError) -> JSONResponse:
        req_id = request.headers.get("X-Request-Id") or f"req_{uuid.uuid4().hex[:12]}"
        return JSONResponse(
            status_code=exc.detail.http_status,
            content=exc.to_envelope(request_id=req_id, docs_base_url=cfg.docs_base_url),
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        req_id = request.headers.get("X-Request-Id") or f"req_{uuid.uuid4().hex[:12]}"
        err = err_invalid_payload(
            f"Error de validacion en el cuerpo de la peticion: {exc.errors()[0].get('msg', str(exc))}",
            hint="Revise los campos obligatorios y valores permitidos en RUNBOOK.md.",
            http_status=422,
        )
        return JSONResponse(
            status_code=422,
            content=err.to_envelope(request_id=req_id, docs_base_url=cfg.docs_base_url),
        )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "env": cfg.env,
            "erp_entries": len(erp_client.entries),
            "invoices_stored": len(store.list_invoices()),
        }

    def _parse_json_object(raw_body: bytes, *, context: str) -> dict[str, Any]:
        try:
            # Parse JSON decimals strictly into Decimal (never via IEEE-754 float)
            parsed = json.loads(raw_body.decode("utf-8"), parse_float=Decimal)
        except Exception as exc:
            raise err_invalid_payload(
                f"JSON invalido en {context}: {exc}",
                hint="Envie un objeto JSON UTF-8 valido.",
                http_status=400,
            ) from exc
        if not isinstance(parsed, dict):
            raise err_invalid_payload(
                f"El cuerpo de {context} debe ser un objeto JSON.",
                hint="Envie un objeto JSON (no una lista ni escalar).",
                http_status=400,
            )
        return parsed

    def _process_invoice_payload(
        payload: dict[str, Any],
        *,
        idempotency_key_header: str | None = None,
        post_to_erp: bool = True,
    ) -> dict[str, Any]:
        # Merge request-scoped PO lookup if supplied
        local_po = dict(po_map)
        if isinstance(payload.get("po_lookup"), dict):
            try:
                for k, v in payload["po_lookup"].items():
                    local_po[str(k)] = parse_money_str(str(v))
            except ValueError as exc:
                raise err_invalid_payload(
                    f"po_lookup invalido: {exc}",
                    hint="Use importes exactos en formato numerico valido dentro de po_lookup.",
                    http_status=400,
                ) from exc

        # Support raw PDF uploaded as base64 inside JSON OR structured/SROIE/katanaml payload
        source_id = str(payload.get("source_id") or payload.get("filename") or "webhook_invoice")
        try:
            if payload.get("pdf_base64"):
                pdf_bytes = base64.b64decode(str(payload["pdf_base64"]), validate=True)
                invoice = ingest_source(pdf_bytes, source_id=source_id, po_lookup=local_po, config=cfg)
            elif isinstance(payload.get("invoice"), dict):
                invoice = ingest_source(
                    payload["invoice"], source_id=source_id, po_lookup=local_po, config=cfg
                )
            else:
                invoice = ingest_source(payload, source_id=source_id, po_lookup=local_po, config=cfg)
        except (binascii.Error, ValueError) as exc:
            raise err_invalid_payload(
                f"Payload de factura no reconocido o mal formado: {exc}",
                hint="Envie pdf_base64 valido, registro SROIE/katanaml o campos de factura (invoice_no, total_amount, tax_lines).",
                http_status=400,
            ) from exc
        except (ValidationError, TypeError) as exc:
            raise err_invalid_payload(
                f"Campos monetarios o de factura invalidos: {exc}",
                hint="Verifique los importes (Decimal exacto como cadena) y el esquema de factura.",
                http_status=422,
            ) from exc

        hdr_key = (idempotency_key_header or "").strip()
        body_key = str(payload.get("idempotency_key") or "").strip()
        idem_key = hdr_key or body_key or build_idempotency_key(invoice)

        # Serialize idempotency check -> dedup/gating -> atomic insert -> ERP post under ledger lock
        # so concurrent identical or fuzzy-duplicate webhooks never race or strand an unposted invoice.
        with store.lock:
            existing_same_key = store.get_by_idempotency_key(idem_key)
            if existing_same_key is not None:
                store.append_audit_event(
                    invoice_id=existing_same_key["invoice_id"],
                    event_type="idempotent_replay",
                    from_status=existing_same_key["erp_status"],
                    to_status=existing_same_key["erp_status"],
                    detail={"idempotency_key": idem_key},
                )
                return {
                    "idempotent_replay": True,
                    "invoice_id": existing_same_key["invoice_id"],
                    "idempotency_key": idem_key,
                    "gated_to": existing_same_key["gate_status"],
                    "erp_status": existing_same_key["erp_status"],
                    "erp_doc_id": existing_same_key["erp_doc_id"],
                    "guardrails_fired": json.loads(existing_same_key["guardrails_json"]),
                    "reasons": json.loads(existing_same_key["reasons_json"]),
                }

            existing_records = store.list_existing_records()
            decision = decide_gate(
                invoice,
                existing_records=existing_records,
                aeat_tolerance=cfg.aeat_rounding_tolerance,
                po_tolerance_pct=cfg.po_tolerance_pct,
            )
            rec, created = store.record_invoice(invoice, decision, idempotency_key=idem_key)

            if created and post_to_erp and decision.status == "posted":
                rec = store.post_to_erp_safe(rec["invoice_id"], erp_client)

            return {
                "idempotent_replay": not created,
                "invoice_id": rec["invoice_id"],
                "idempotency_key": idem_key,
                "gated_to": rec["gate_status"],
                "erp_status": rec["erp_status"],
                "erp_doc_id": rec["erp_doc_id"],
                "guardrails_fired": decision.guardrails_fired,
                "reasons": decision.reasons,
                "error_code": decision.error_code,
                "hint": decision.hint,
            }

    @app.post("/v1/webhooks/n8n/intake")
    async def n8n_webhook_intake(
        request: Request,
        x_iah_signature: str | None = Header(default=None),
        x_idempotency_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        # Verify HMAC-SHA256 strictly on RAW HTTP request bytes (never re-serialized JSON!)
        raw_body = await request.body()
        from invoice_audit_hub.api.security import enforce_webhook_hmac

        enforce_webhook_hmac(
            cfg,
            raw_body,
            x_iah_signature,
            disable_hmac_for_selftest=disable_hmac_for_selftest,
        )

        payload = _parse_json_object(raw_body, context="webhook n8n")

        return _process_invoice_payload(
            payload,
            idempotency_key_header=x_idempotency_key,
            post_to_erp=True,
        )

    @app.post("/v1/invoices/audit")
    async def audit_invoice_endpoint(
        request: Request,
        x_api_key: str | None = Header(default=None),
        x_idempotency_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        from invoice_audit_hub.api.security import enforce_api_key

        enforce_api_key(cfg, x_api_key)
        raw_body = await request.body()
        payload = _parse_json_object(raw_body, context="/v1/invoices/audit")
        post_to_erp = bool(payload.get("post_to_erp", False))
        return _process_invoice_payload(
            payload,
            idempotency_key_header=x_idempotency_key,
            post_to_erp=post_to_erp,
        )

    @app.get("/v1/review-queue")
    async def list_review_queue(x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
        from invoice_audit_hub.api.security import enforce_api_key

        enforce_api_key(cfg, x_api_key)
        pending = store.list_invoices(gate_status="pending_review")
        items = [
            {
                "invoice_id": r["invoice_id"],
                "source_id": r["source_id"],
                "vendor_name": r["vendor_name"],
                "vendor_tax_id": r["vendor_tax_id"],
                "invoice_no": r["invoice_no"],
                "invoice_date": r["invoice_date"],
                "total_amount": r["total_amount"],
                "erp_status": r["erp_status"],
                "guardrails_fired": json.loads(r["guardrails_json"]),
                "reasons": json.loads(r["reasons_json"]),
            }
            for r in pending
        ]
        return {"count": len(items), "items": items}

    @app.post("/v1/review-queue/{invoice_id}/resolve")
    async def resolve_review_item(
        invoice_id: str,
        body: ResolveReviewRequest,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        from invoice_audit_hub.api.security import enforce_api_key

        enforce_api_key(cfg, x_api_key)
        normalized_reviews: dict[str, tuple[str | None, str | None]] = {}
        for k, pair in body.field_reviews.items():
            ext_v = pair[0] if len(pair) > 0 else None
            fin_v = pair[1] if len(pair) > 1 else ext_v
            normalized_reviews[k] = (ext_v, fin_v)

        try:
            updated = store.record_human_review(
                invoice_id=invoice_id,
                field_reviews=normalized_reviews,
                decision=body.decision,
                reviewer=body.reviewer,
                erp=erp_client if body.decision == "approve" else None,
            )
        except KeyError as exc:
            raise err_not_found(invoice_id) from exc

        return {
            "invoice_id": updated["invoice_id"],
            "gate_status": updated["gate_status"],
            "erp_status": updated["erp_status"],
            "erp_doc_id": updated["erp_doc_id"],
        }

    @app.post("/v1/erp/reconcile-unknown")
    async def reconcile_unknown(x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
        from invoice_audit_hub.api.security import enforce_api_key

        enforce_api_key(cfg, x_api_key)
        reconciled = store.reconcile_unknown_entries(erp_client)
        return {"reconciled_count": len(reconciled), "results": reconciled}

    @app.post("/v1/erp/state-event")
    async def apply_state_event(
        body: StateEventRequest,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Accept an asynchronous/out-of-order ERP callback using commutative merge_status."""
        from invoice_audit_hub.api.security import enforce_api_key

        enforce_api_key(cfg, x_api_key)
        try:
            updated = store.transition_erp_status(
                body.invoice_id,
                body.observed_status,
                event_type="external_state_event",
                erp_doc_id=body.erp_doc_id,
            )
        except KeyError as exc:
            raise err_not_found(
                body.invoice_id,
                hint="Verifique el invoice_id antes de aplicar un evento de estado.",
            ) from exc
        return {
            "invoice_id": updated["invoice_id"],
            "erp_status": updated["erp_status"],
            "erp_doc_id": updated["erp_doc_id"],
        }

    return app
