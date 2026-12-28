"""Realistic ~85-line 'tutorial-grade' naive invoice automation baseline.

This is NOT a strawman: it works 100% cleanly on well-formed Spanish invoices (ES-01, ES-02)
using PyMuPDF text extraction, standard regexes, float arithmetic, exact invoice_no dedup,
a classic 3x retry loop on ERP TimeoutError, and webhook intake without HMAC verification.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import pymupdf

from invoice_audit_hub.erp.mock_erp import ERPTimeoutError, MockERPClient


@dataclass
class NaivePipeline:
    """Typical quick-start script written in ~85 lines for invoice -> ERP automation."""

    erp: MockERPClient
    seen_invoice_nos: set[str] = field(default_factory=set)
    statuses: dict[str, str] = field(default_factory=dict)

    @staticmethod
    def _parse_float(raw: str) -> float:
        s = raw.strip().replace("EUR", "").replace("€", "").strip()
        if "," in s and "." in s:
            s = s.replace(".", "").replace(",", ".")
        elif "," in s:
            s = s.replace(",", ".")
        return float(s)

    def extract_pdf(self, pdf_path: Path) -> dict[str, Any]:
        doc = pymupdf.open(str(pdf_path))
        text = "\n".join(page.get_text("text") for page in doc)
        doc.close()

        # Honest tutorial regexes: grab first "N. <label>: <code>", first NIF, and last "total ... <amount>"
        m_inv = re.search(r"\bN[º°o\.]\s*[A-Za-z]+\s*[:#]\s*([A-Z0-9\-/]+)", text, re.I)
        m_nif = re.search(r"NIF\s*(?:Emisor)?\s*[:#]?\s*([A-Z0-9]+)", text, re.I)
        m_base = re.search(r"Base\s+Imponible\s*[:#]?\s*([-+]?[\d.,]+)", text, re.I)
        m_vat = re.search(r"Total\s+IVA\s*[:#]?\s*([-+]?[\d.,]+)", text, re.I)
        # Standard naive regex matching "total ... <amount>" (naturally fooled by embedded footer text)
        totals = re.findall(r"total[^\d\-+\n]{0,18}([-+]?\d[\d.,]*)", text, re.I)

        return {
            "invoice_no": m_inv.group(1) if m_inv else pdf_path.stem,
            "vendor_tax_id": m_nif.group(1) if m_nif else "",
            "base": self._parse_float(m_base.group(1)) if m_base else 0.0,
            "vat": self._parse_float(m_vat.group(1)) if m_vat else 0.0,
            "total": self._parse_float(totals[-1]) if totals else 0.0,
            "raw_len": len(text.strip()),
        }

    def process_pdf(
        self,
        pdf_path: Path,
        *,
        po_expected: float | None = None,
    ) -> dict[str, Any]:
        data = self.extract_pdf(pdf_path)
        inv_no = data["invoice_no"]

        # Exact-string-only dedup (misses fuzzy duplicates like F-2026-001 vs F-2026-0001)
        if inv_no in self.seen_invoice_nos:
            return {"status": "duplicate_skipped", "data": data}

        # Classic IEEE-754 float boundary bug (FinFlow #28): 1000.0 * 1.001 == 1000.9999999999999!
        if po_expected is not None and data["total"] > po_expected * 1.001:
            return {"status": "blocked_po_overrun", "data": data}

        # No Spanish NIF checksum, no AEAT 1160 surcharge check, no multipage line-vs-tax check,
        # no rectificativa ref check, no arithmetic gate, no PDF forensics, no empty-PDF rejection!
        self.seen_invoice_nos.add(inv_no)
        booking = self.post_with_naive_retry(
            external_ref=inv_no,
            vendor_tax_id=data["vendor_tax_id"],
            invoice_no=inv_no,
            total=data["total"],
        )
        self.statuses[inv_no] = "ERP_POSTED" if booking else "ERP_FAILED"
        return {"status": self.statuses[inv_no], "data": data, "erp_doc_id": booking.erp_doc_id if booking else None}

    def post_with_naive_retry(
        self,
        *,
        external_ref: str,
        vendor_tax_id: str,
        invoice_no: str,
        total: float,
    ) -> Any:
        """Classic tutorial retry loop: retries blindly on TimeoutError (duplicates on timeout_after_commit!)."""
        for _ in range(3):
            try:
                return self.erp.post_invoice(
                    external_ref=external_ref,
                    vendor_tax_id=vendor_tax_id,
                    invoice_no=invoice_no,
                    total_amount=Decimal(f"{total:.2f}"),
                )
            except ERPTimeoutError:
                continue
        return None

    def handle_webhook_no_hmac(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Accepts webhook payload with zero HMAC validation and no atomic idempotency lock."""
        inv_no = str(payload.get("invoice_no") or "UNKNOWN")
        total = float(payload.get("total_amount", 0.0))
        booking = self.post_with_naive_retry(
            external_ref=inv_no,
            vendor_tax_id=str(payload.get("vendor_tax_id") or ""),
            invoice_no=inv_no,
            total=total,
        )
        self.statuses[inv_no] = "ERP_POSTED"
        return {"accepted": True, "erp_doc_id": booking.erp_doc_id if booking else None}

    def apply_state_event_blindly(self, invoice_no: str, incoming_status: str) -> str:
        """Last-write-wins overwrite: late webhooks corrupt confirmed ERP_POSTED states."""
        self.statuses[invoice_no] = incoming_status
        return incoming_status
