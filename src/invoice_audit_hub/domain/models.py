"""Pydantic v2 domain models for extracted invoices, forensics, fiscal checks, and gate decisions."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from invoice_audit_hub.domain.money import to_decimal


def _coerce_strict_decimal(v: Any) -> Decimal | None:
    if v is None:
        return None
    return to_decimal(v)


class LineItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    description: str
    quantity: Decimal = Decimal("1")
    unit_price: Decimal | None = None
    net_amount: Decimal
    vat_rate: Decimal | None = None
    gross_amount: Decimal | None = None

    @field_validator("quantity", "unit_price", "net_amount", "vat_rate", "gross_amount", mode="before")
    @classmethod
    def _validate_decimal(cls, v: Any) -> Decimal | None:
        return _coerce_strict_decimal(v)


class TaxLine(BaseModel):
    """Summary tax table row as printed on the invoice (source of truth for fiscal audit)."""

    model_config = ConfigDict(extra="ignore")

    base_amount: Decimal
    vat_rate: Decimal
    vat_amount: Decimal
    surcharge_rate: Decimal = Decimal("0")
    surcharge_amount: Decimal = Decimal("0.00")

    @field_validator(
        "base_amount",
        "vat_rate",
        "vat_amount",
        "surcharge_rate",
        "surcharge_amount",
        mode="before",
    )
    @classmethod
    def _validate_decimal(cls, v: Any) -> Decimal | None:
        return _coerce_strict_decimal(v)


class ForensicReport(BaseModel):
    model_config = ConfigDict(extra="ignore")

    is_pdf: bool = False
    page_count: int = 0
    text_char_count: int = 0
    producer: str = ""
    creator: str = ""
    creation_date: str = ""
    mod_date: str = ""
    eof_count: int = 0
    suspicious_producer: bool = False
    incremental_revisions_detected: bool = False
    mod_after_creation: bool = False
    prompt_injection_detected: bool = False
    prompt_injection_matches: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)


class ExtractedInvoice(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source_id: str
    source_path: str | None = None
    extractor_used: str = "unknown"
    jurisdiction: Literal["ES", "INTL"] = "ES"
    currency: str = "EUR"
    sha256: str = ""

    vendor_name: str | None = None
    vendor_tax_id: str | None = None
    client_name: str | None = None
    client_tax_id: str | None = None

    invoice_no: str | None = None
    invoice_date: str | None = None  # ISO YYYY-MM-DD when unambiguously parsed
    raw_date_str: str | None = None
    date_ambiguous: bool = False

    delivery_note_no: str | None = None  # Albaran
    po_number: str | None = None  # Pedido / PO
    po_expected_total: Decimal | None = None

    is_rectificativa: bool = False
    rectificativa_type: str | None = None  # R1..R5
    original_invoice_ref: str | None = None

    line_items: list[LineItem] = Field(default_factory=list)
    tax_lines: list[TaxLine] = Field(default_factory=list)

    discount_total: Decimal = Decimal("0.00")
    base_total: Decimal | None = None
    vat_total: Decimal | None = None
    surcharge_total: Decimal = Decimal("0.00")
    irpf_rate: Decimal | None = None
    irpf_amount: Decimal = Decimal("0.00")
    total_amount: Decimal | None = None

    inferred_tax: bool = False
    unreadable: bool = False
    unreadable_reason: str | None = None
    llm_confidence_ignored: float | None = None

    forensics: ForensicReport = Field(default_factory=ForensicReport)
    raw_text_excerpt: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator(
        "po_expected_total",
        "discount_total",
        "base_total",
        "vat_total",
        "surcharge_total",
        "irpf_rate",
        "irpf_amount",
        "total_amount",
        mode="before",
    )
    @classmethod
    def _validate_decimal(cls, v: Any) -> Decimal | None:
        return _coerce_strict_decimal(v)


class TaxIdValidation(BaseModel):
    raw_value: str
    normalized: str
    kind: Literal["NIF", "NIE", "CIF", "EU_VAT", "UNKNOWN"]
    is_valid: bool
    repaired_value: str | None = None
    was_repaired: bool = False
    reason: str = ""


class FiscalAuditResult(BaseModel):
    tax_id_check: TaxIdValidation | None = None
    computed_base: Decimal = Decimal("0.00")
    computed_vat: Decimal = Decimal("0.00")
    computed_surcharge: Decimal = Decimal("0.00")
    computed_irpf: Decimal = Decimal("0.00")
    computed_total: Decimal = Decimal("0.00")
    arithmetic_ok: bool = True
    arithmetic_delta: Decimal = Decimal("0.00")
    illegal_surcharge_pairs: list[str] = Field(default_factory=list)
    tax_table_vs_lines_ok: bool = True
    tax_table_vs_lines_delta: Decimal = Decimal("0.00")
    rectificativa_ok: bool = True
    rectificativa_issues: list[str] = Field(default_factory=list)
    po_check_ok: bool = True
    po_delta: Decimal = Decimal("0.00")
    notes: list[str] = Field(default_factory=list)


class GateDecision(BaseModel):
    status: Literal["posted", "pending_review", "rejected"]
    reasons: list[str] = Field(default_factory=list)
    guardrails_fired: list[str] = Field(default_factory=list)
    read_reconciles: bool = True
    error_code: str | None = None
    hint: str | None = None
    fiscal: FiscalAuditResult | None = None
    duplicate_of: str | None = None
    duplicate_kind: Literal["exact_sha256", "exact_key", "fuzzy", None] = None
