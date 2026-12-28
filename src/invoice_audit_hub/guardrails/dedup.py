"""Exact SHA-256 and fuzzy (NIF + total + date window / normalized invoice no) deduplication."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from invoice_audit_hub.domain.models import ExtractedInvoice
from invoice_audit_hub.domain.money import quantize_cents
from invoice_audit_hub.domain.spanish_tax import normalize_tax_id

_DIGIT_SEG_RE = re.compile(r"\d+")
_ALNUM_ONLY_RE = re.compile(r"[^A-Z0-9]")


@dataclass(frozen=True)
class ExistingInvoiceRecord:
    invoice_id: str
    sha256: str
    vendor_tax_id: str | None
    invoice_no: str | None
    invoice_date: str | None
    total_amount: Decimal | None


@dataclass(frozen=True)
class DuplicateMatch:
    kind: Literal["exact_sha256", "exact_key", "fuzzy"]
    matched_invoice_id: str
    reason: str


def normalize_invoice_no(raw: str | None) -> str:
    """Normalize invoice number by removing separators and leading zeros inside numeric segments.

    Example: 'F-2026-0001' and 'F-2026-001' both normalize to 'F20261'.
    """
    if not raw:
        return ""
    upper = raw.upper().strip()
    collapsed = _DIGIT_SEG_RE.sub(lambda m: str(int(m.group(0))), upper)
    return _ALNUM_ONLY_RE.sub("", collapsed)


def _parse_iso(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def check_duplicate(
    invoice: ExtractedInvoice,
    existing: list[ExistingInvoiceRecord],
    *,
    date_window_days: int = 5,
) -> DuplicateMatch | None:
    """Detect exact byte duplicates (SHA-256), exact key duplicates, and fuzzy duplicates."""
    inv_tax = normalize_tax_id(invoice.vendor_tax_id or "")
    inv_no_raw = (invoice.invoice_no or "").strip().upper()
    inv_no_norm = normalize_invoice_no(invoice.invoice_no)
    inv_date = _parse_iso(invoice.invoice_date)
    inv_tot = quantize_cents(invoice.total_amount) if invoice.total_amount is not None else None

    for rec in existing:
        # 1. Exact binary SHA-256 match
        if invoice.sha256 and rec.sha256 and invoice.sha256 == rec.sha256:
            return DuplicateMatch(
                kind="exact_sha256",
                matched_invoice_id=rec.invoice_id,
                reason=f"Duplicado exacto por SHA-256 de '{rec.invoice_id}'.",
            )

        rec_tax = normalize_tax_id(rec.vendor_tax_id or "")
        rec_no_raw = (rec.invoice_no or "").strip().upper()
        rec_no_norm = normalize_invoice_no(rec.invoice_no)
        rec_date = _parse_iso(rec.invoice_date)
        rec_tot = quantize_cents(rec.total_amount) if rec.total_amount is not None else None

        # 2. Exact (vendor_tax_id, invoice_no) key match
        if inv_tax and rec_tax and inv_tax == rec_tax and inv_no_raw and inv_no_raw == rec_no_raw:
            return DuplicateMatch(
                kind="exact_key",
                matched_invoice_id=rec.invoice_id,
                reason=(
                    f"Duplicado exacto de clave (NIF={inv_tax}, Factura={inv_no_raw}) "
                    f"ya registrada como '{rec.invoice_id}'."
                ),
            )

        # 3. Fuzzy duplicate: same normalized NIF + same total (±0.01) + (date within ±5d OR similar invoice_no)
        if inv_tax and rec_tax and inv_tax == rec_tax and inv_tot is not None and rec_tot is not None:
            same_total = abs(inv_tot - rec_tot) <= Decimal("0.01")
            if not same_total:
                continue

            close_dates = (
                inv_date is not None
                and rec_date is not None
                and abs((inv_date - rec_date).days) <= date_window_days
            )
            similar_no = bool(inv_no_norm and rec_no_norm and inv_no_norm == rec_no_norm)

            if close_dates or similar_no:
                signals: list[str] = []
                if close_dates and inv_date and rec_date:
                    signals.append(f"ventana fecha {abs((inv_date - rec_date).days)}d <= {date_window_days}d")
                if similar_no:
                    signals.append(f"n. factura equivalente ({invoice.invoice_no} ~ {rec.invoice_no})")
                return DuplicateMatch(
                    kind="fuzzy",
                    matched_invoice_id=rec.invoice_id,
                    reason=(
                        f"Posible duplicado difuso de '{rec.invoice_id}' "
                        f"(mismo NIF {inv_tax}, mismo total {inv_tot}, {', '.join(signals)})."
                    ),
                )

    return None
