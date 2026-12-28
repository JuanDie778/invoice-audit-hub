"""Deterministic-first ingestion cascade router.

Order:
1. Digital PDF text + forensics (PyMuPDF) -> $0, deterministic
2. Spatial OCR tokens (SROIE words + bboxes) -> $0, deterministic
3. Structured JSON / noisy VLM payload (katanaml / webhook JSON) -> $0, deterministic
4. Optional LLM fallback ONLY if explicitly requested and configured
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from invoice_audit_hub.config import AppConfig
from invoice_audit_hub.domain.models import ExtractedInvoice
from invoice_audit_hub.extractors.katanaml_norm import normalize_katanaml_payload
from invoice_audit_hub.extractors.llm_optional import (
    extract_pdf_with_optional_llm,
    extract_with_optional_llm,
)
from invoice_audit_hub.extractors.pdf_text import extract_pdf_invoice
from invoice_audit_hub.extractors.sroie_ocr import extract_sroie_record
from invoice_audit_hub.forensics.pdf_inspector import inspect_plain_text


def _ingest_pdf_bytes(
    raw: bytes,
    *,
    source_id: str,
    source_path: str | None = None,
    po_lookup: dict[str, Decimal] | None = None,
    config: AppConfig | None = None,
    allow_llm_fallback: bool = False,
    http_client: httpx.Client | None = None,
) -> ExtractedInvoice:
    inv = extract_pdf_invoice(
        raw,
        source_id=source_id,
        source_path=source_path,
        po_lookup=po_lookup,
    )
    if (
        inv.unreadable
        and inv.forensics.is_pdf
        and inv.forensics.page_count > 0
        and allow_llm_fallback
        and config is not None
        and config.llm_base_url
    ):
        return extract_pdf_with_optional_llm(
            raw,
            source_id=source_id,
            config=config,
            source_path=source_path,
            po_lookup=po_lookup,
            http_client=http_client,
        )
    return inv


def ingest_source(
    source: Path | bytes | dict[str, Any],
    *,
    source_id: str | None = None,
    po_lookup: dict[str, Decimal] | None = None,
    config: AppConfig | None = None,
    allow_llm_fallback: bool = False,
    http_client: httpx.Client | None = None,
) -> ExtractedInvoice:
    """Route an input through the deterministic-first cascade."""
    if isinstance(source, Path):
        sid = source_id or source.stem
        suffix = source.suffix.lower()
        if suffix == ".pdf":
            return _ingest_pdf_bytes(
                source.read_bytes(),
                source_id=sid,
                source_path=str(source),
                po_lookup=po_lookup,
                config=config,
                allow_llm_fallback=allow_llm_fallback,
                http_client=http_client,
            )
        if suffix == ".json":
            payload = json.loads(source.read_text(encoding="utf-8"), parse_float=Decimal)
            return ingest_source(
                payload,
                source_id=sid,
                po_lookup=po_lookup,
                config=config,
                allow_llm_fallback=allow_llm_fallback,
                http_client=http_client,
            )
        # Fallback raw bytes check for PDF magic header
        raw = source.read_bytes()
        if raw.startswith(b"%PDF"):
            return _ingest_pdf_bytes(
                raw,
                source_id=sid,
                source_path=str(source),
                po_lookup=po_lookup,
                config=config,
                allow_llm_fallback=allow_llm_fallback,
                http_client=http_client,
            )
        raise ValueError(f"Unsupported file extension for ingestion: {source.name}")

    if isinstance(source, bytes):
        sid = source_id or "bytes_pdf"
        if source.startswith(b"%PDF"):
            return _ingest_pdf_bytes(
                source,
                source_id=sid,
                po_lookup=po_lookup,
                config=config,
                allow_llm_fallback=allow_llm_fallback,
                http_client=http_client,
            )
        decoded = json.loads(source.decode("utf-8"), parse_float=Decimal)
        return ingest_source(
            decoded,
            source_id=sid,
            po_lookup=po_lookup,
            config=config,
            allow_llm_fallback=allow_llm_fallback,
            http_client=http_client,
        )

    if isinstance(source, dict):
        sid = source_id or str(source.get("source_id") or source.get("key") or "payload")
        # SROIE spatial OCR token record
        if "words" in source and "bboxes" in source:
            return extract_sroie_record(source, source_id=sid)
        # katanaml / VLM payload
        if "gt_parse" in source or "ground_truth" in source or ("header" in source and "summary" in source):
            return normalize_katanaml_payload(source, source_id=sid)
        # Already structured ExtractedInvoice-like dict
        if "invoice_no" in source or "total_amount" in source or "tax_lines" in source:
            data = dict(source)
            data.setdefault("source_id", sid)
            data.setdefault("extractor_used", "structured_json")
            canonical_json = json.dumps(data, sort_keys=True, ensure_ascii=False, default=str)
            if not data.get("sha256"):
                data["sha256"] = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
            if not data.get("forensics"):
                data["forensics"] = inspect_plain_text(canonical_json).model_dump()
            if po_lookup and data.get("po_number") and str(data["po_number"]) in po_lookup:
                data["po_expected_total"] = po_lookup[str(data["po_number"])]
            return ExtractedInvoice.model_validate(data)
        if allow_llm_fallback and "raw_text" in source and config is not None:
            return extract_with_optional_llm(
                str(source["raw_text"]),
                source_id=sid,
                config=config,
                po_lookup=po_lookup,
                http_client=http_client,
            )
        raise ValueError("Unrecognized dictionary payload schema for invoice ingestion.")

    raise TypeError(f"Unsupported source type: {type(source).__name__}")
