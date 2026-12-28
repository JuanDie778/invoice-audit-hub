"""Matrix tests verifying all 10 GATE_RULES, confidence independence, and exact/fuzzy dedup."""

from __future__ import annotations

from decimal import Decimal

from invoice_audit_hub.domain.models import ExtractedInvoice, ForensicReport, LineItem, TaxLine
from invoice_audit_hub.guardrails.dedup import ExistingInvoiceRecord, check_duplicate
from invoice_audit_hub.guardrails.gating import GATE_RULES, decide_gate


def _clean_invoice(**overrides: object) -> ExtractedInvoice:
    base = {
        "source_id": "clean-01",
        "extractor_used": "structured_json",
        "jurisdiction": "ES",
        "currency": "EUR",
        "sha256": "abc123",
        "vendor_name": "Proveedor Ejemplo S.L.",
        "vendor_tax_id": "B12345674",
        "invoice_no": "F-2026-0001",
        "invoice_date": "2026-03-15",
        "line_items": [LineItem(description="Servicio", net_amount="100.00")],
        "tax_lines": [TaxLine(base_amount="100.00", vat_rate="21", vat_amount="21.00")],
        "base_total": Decimal("100.00"),
        "vat_total": Decimal("21.00"),
        "total_amount": Decimal("121.00"),
    }
    base.update(overrides)
    return ExtractedInvoice.model_validate(base)


def test_gate_rules_registry_has_10_rules() -> None:
    assert len(GATE_RULES) == 10


def test_high_llm_confidence_never_overrides_deterministic_guardrail() -> None:
    # Even if an LLM reports confidence=0.9999, arithmetic mismatch MUST block auto-post!
    inv = _clean_invoice(total_amount=Decimal("125.00"), llm_confidence_ignored=0.9999)
    dec = decide_gate(inv)
    assert dec.status == "pending_review"
    assert "arithmetic_mismatch" in dec.guardrails_fired


def test_all_10_rules_fire_independently() -> None:
    # Clean baseline posts
    assert decide_gate(_clean_invoice()).status == "posted"

    # 1. unreadable_document
    d1 = decide_gate(_clean_invoice(unreadable=True, unreadable_reason="Escaneo vacio"))
    assert d1.status == "rejected" and "unreadable_document" in d1.guardrails_fired

    # 2. duplicate_detected (fuzzy)
    existing = [
        ExistingInvoiceRecord(
            invoice_id="prev-1",
            sha256="different_hash",
            vendor_tax_id="B12345674",
            invoice_no="F-2026-0001",
            invoice_date="2026-03-15",
            total_amount=Decimal("121.00"),
        )
    ]
    d2 = decide_gate(
        _clean_invoice(sha256="new_hash", invoice_no="F-2026-001", invoice_date="2026-03-17"),
        existing_records=existing,
    )
    assert d2.status == "pending_review" and "duplicate_detected" in d2.guardrails_fired
    assert d2.duplicate_kind == "fuzzy"

    # 3. tax_id_invalid_or_repaired
    d3 = decide_gate(_clean_invoice(vendor_tax_id="B1034565O"))
    assert d3.status == "pending_review" and "tax_id_invalid_or_repaired" in d3.guardrails_fired

    # 4. arithmetic_mismatch
    d4 = decide_gate(_clean_invoice(total_amount=Decimal("122.00")))
    assert d4.status == "pending_review" and "arithmetic_mismatch" in d4.guardrails_fired

    # 5. illegal_surcharge_pair
    d5 = decide_gate(
        _clean_invoice(
            tax_lines=[
                TaxLine(
                    base_amount="100.00",
                    vat_rate="10",
                    vat_amount="10.00",
                    surcharge_rate="5.2",
                    surcharge_amount="5.20",
                )
            ],
            vat_total=Decimal("10.00"),
            surcharge_total=Decimal("5.20"),
            total_amount=Decimal("115.20"),
        )
    )
    assert d5.status == "pending_review" and "illegal_surcharge_pair" in d5.guardrails_fired

    # 6. tax_table_vs_lines_inconsistent
    d6 = decide_gate(_clean_invoice(line_items=[LineItem(description="Parcial", net_amount="70.00")]))
    assert d6.status == "pending_review" and "tax_table_vs_lines_inconsistent" in d6.guardrails_fired

    # 7. rectificativa_missing_ref
    d7 = decide_gate(
        _clean_invoice(
            is_rectificativa=True,
            rectificativa_type="R1",
            original_invoice_ref=None,
            line_items=[LineItem(description="Abono", net_amount="-100.00")],
            tax_lines=[TaxLine(base_amount="-100.00", vat_rate="21", vat_amount="-21.00")],
            base_total=Decimal("-100.00"),
            vat_total=Decimal("-21.00"),
            total_amount=Decimal("-121.00"),
        )
    )
    assert d7.status == "pending_review" and "rectificativa_missing_ref" in d7.guardrails_fired

    # 8. po_tolerance_exceeded
    d8 = decide_gate(_clean_invoice(po_number="PO-9", po_expected_total=Decimal("100.00")))
    assert d8.status == "pending_review" and "po_tolerance_exceeded" in d8.guardrails_fired

    # 9. forensic_or_prompt_injection
    d9 = decide_gate(
        _clean_invoice(forensics=ForensicReport(is_pdf=True, suspicious_producer=True, producer="Canva"))
    )
    assert d9.status == "pending_review" and "forensic_or_prompt_injection" in d9.guardrails_fired

    # 10. ambiguous_date_or_inferred_tax
    d10 = decide_gate(_clean_invoice(date_ambiguous=True, raw_date_str="03/07/2026"))
    assert d10.status == "pending_review" and "ambiguous_date_or_inferred_tax" in d10.guardrails_fired


def test_dedup_does_not_false_positive_on_monthly_recurring_invoice() -> None:
    existing = [
        ExistingInvoiceRecord(
            invoice_id="jan-inv",
            sha256="hash-jan",
            vendor_tax_id="B12345674",
            invoice_no="F-2026-0001",
            invoice_date="2026-01-15",
            total_amount=Decimal("121.00"),
        )
    ]
    # Next month's recurring invoice (+30 days, different invoice_no) MUST NOT be flagged as duplicate
    feb = _clean_invoice(sha256="hash-feb", invoice_no="F-2026-0002", invoice_date="2026-02-15")
    assert check_duplicate(feb, existing) is None
