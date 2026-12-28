"""Unit tests for strict Decimal money primitives and Spanish fiscal engine."""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_audit_hub.domain.models import ExtractedInvoice, LineItem, TaxLine
from invoice_audit_hub.domain.money import parse_money_str, pct_of, quantize_cents, to_decimal
from invoice_audit_hub.domain.spanish_tax import audit_spanish_fiscal, validate_spanish_tax_id


def test_to_decimal_rejects_raw_float_and_bool() -> None:
    with pytest.raises(TypeError, match="float"):
        to_decimal(1000.0)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        to_decimal(True)  # type: ignore[arg-type]
    assert to_decimal("1.234,56 €") == Decimal("1234.56")
    assert to_decimal("(50,00)") == Decimal("-50.00")
    assert to_decimal("$ 889,20") == Decimal("889.20")
    assert to_decimal(42) == Decimal("42")


def test_quantize_cents_round_half_up() -> None:
    assert quantize_cents("1.005") == Decimal("1.01")
    assert quantize_cents("2.345") == Decimal("2.35")
    assert pct_of("827.27", "21") == Decimal("173.73")


def test_parse_money_str_edge_cases() -> None:
    assert parse_money_str("1,234.56") == Decimal("1234.56")
    assert parse_money_str("1.234,56") == Decimal("1234.56")
    assert parse_money_str("1000,500") == Decimal("1000.500")
    assert parse_money_str("1,200") == Decimal("1200")
    assert parse_money_str("-121,00 EUR") == Decimal("-121.00")
    with pytest.raises(ValueError):
        parse_money_str("")
    with pytest.raises(ValueError):
        parse_money_str("NaN")


def test_spanish_tax_id_nif_nie_cif_and_ocr_repair() -> None:
    assert validate_spanish_tax_id("12345678Z").is_valid
    assert validate_spanish_tax_id("ES-B12345674").is_valid
    assert validate_spanish_tax_id("A28015568").is_valid
    assert validate_spanish_tax_id("B10345650").is_valid
    # Valid NIE: X0000000T (0 % 23 == 0 -> T)
    assert validate_spanish_tax_id("X0000000T").is_valid
    assert validate_spanish_tax_id("X0000000T").kind == "NIE"

    # OCR confusion O -> 0 must return is_valid=False + was_repaired=True + repaired_value
    repaired_o = validate_spanish_tax_id("B1034565O")
    assert not repaired_o.is_valid
    assert repaired_o.was_repaired
    assert repaired_o.repaired_value == "B10345650"

    # OCR confusion S -> 5
    repaired_s = validate_spanish_tax_id("A2801S568")
    assert not repaired_s.is_valid
    assert repaired_s.was_repaired
    assert repaired_s.repaired_value == "A28015568"

    # Completely invalid tax ID
    bad = validate_spanish_tax_id("ZZ9999999")
    assert not bad.is_valid
    assert not bad.was_repaired


def test_exact_decimal_po_boundary_vs_float_bug() -> None:
    # Prove the real IEEE-754 float bug (FinFlow #28) exists in Python floats:
    assert 1000.0 * 1.001 < 1001.0

    inv = ExtractedInvoice(
        source_id="po-boundary",
        jurisdiction="ES",
        vendor_tax_id="B12345674",
        invoice_no="F-11",
        po_number="PO-11",
        po_expected_total=Decimal("1000.00"),
        tax_lines=[TaxLine(base_amount="827.27", vat_rate="21", vat_amount="173.73")],
        base_total="827.27",
        vat_total="173.73",
        total_amount="1001.00",
    )
    res = audit_spanish_fiscal(inv, po_tolerance_pct=Decimal("0.001"))
    assert res.po_check_ok is True
    assert res.arithmetic_ok is True

    # Exceeding by 0.50 EUR must fail PO check
    inv_over = inv.model_copy(
        update={
            "tax_lines": [TaxLine(base_amount="827.69", vat_rate="21", vat_amount="173.81")],
            "base_total": Decimal("827.69"),
            "vat_total": Decimal("173.81"),
            "total_amount": Decimal("1001.50"),
        }
    )
    res_over = audit_spanish_fiscal(inv_over, po_tolerance_pct=Decimal("0.001"))
    assert res_over.po_check_ok is False


def test_recargo_equivalencia_matrix_and_irpf_and_rectificativa() -> None:
    # Legal Recargo: 21% + 5.2%, 10% + 1.4%, 4% + 0.5%
    inv_ok = ExtractedInvoice(
        source_id="re-ok",
        jurisdiction="ES",
        vendor_tax_id="B10345650",
        tax_lines=[
            TaxLine(base_amount="100.00", vat_rate="21", vat_amount="21.00", surcharge_rate="5.2", surcharge_amount="5.20"),
            TaxLine(base_amount="100.00", vat_rate="10", vat_amount="10.00", surcharge_rate="1.4", surcharge_amount="1.40"),
            TaxLine(base_amount="100.00", vat_rate="4", vat_amount="4.00", surcharge_rate="0.5", surcharge_amount="0.50"),
        ],
        base_total="300.00",
        vat_total="35.00",
        surcharge_total="7.10",
        total_amount="342.10",
    )
    res_ok = audit_spanish_fiscal(inv_ok)
    assert res_ok.arithmetic_ok and not res_ok.illegal_surcharge_pairs

    # Illegal pair (AEAT 1160): IVA 10% with 5.2% surcharge
    inv_bad = ExtractedInvoice(
        source_id="re-bad",
        jurisdiction="ES",
        vendor_tax_id="B10345650",
        tax_lines=[
            TaxLine(base_amount="500.00", vat_rate="10", vat_amount="50.00", surcharge_rate="5.2", surcharge_amount="26.00")
        ],
        base_total="500.00",
        vat_total="50.00",
        surcharge_total="26.00",
        total_amount="576.00",
    )
    res_bad = audit_spanish_fiscal(inv_bad)
    assert len(res_bad.illegal_surcharge_pairs) == 1

    # IRPF -15% over base
    inv_irpf = ExtractedInvoice(
        source_id="irpf-ok",
        jurisdiction="ES",
        vendor_tax_id="12345678Z",
        line_items=[LineItem(description="Consultoria", net_amount="1000.00")],
        tax_lines=[TaxLine(base_amount="1000.00", vat_rate="21", vat_amount="210.00")],
        base_total="1000.00",
        vat_total="210.00",
        irpf_rate="15",
        irpf_amount="150.00",
        total_amount="1060.00",
    )
    res_irpf = audit_spanish_fiscal(inv_irpf)
    assert res_irpf.arithmetic_ok and res_irpf.tax_table_vs_lines_ok

    # Orphan rectificativa R1
    inv_rect = ExtractedInvoice(
        source_id="rect-bad",
        jurisdiction="ES",
        vendor_tax_id="B12345674",
        is_rectificativa=True,
        rectificativa_type="R1",
        original_invoice_ref=None,
        tax_lines=[TaxLine(base_amount="-100.00", vat_rate="21", vat_amount="-21.00")],
        base_total="-100.00",
        vat_total="-21.00",
        total_amount="-121.00",
    )
    res_rect = audit_spanish_fiscal(inv_rect)
    assert not res_rect.rectificativa_ok
    # Plain decimal formatting (never scientific notation like '1E+1%')
    assert "IVA 10%" in res_bad.illegal_surcharge_pairs[0]
    assert "1E+1" not in res_bad.illegal_surcharge_pairs[0]


def test_component_tax_surcharge_irpf_drift_and_per_rate_line_mismatch_fail_audit() -> None:
    # 1. Wrong printed VAT inside tax_lines (vat_total=None) must fail arithmetic_ok
    inv_vat_drift = ExtractedInvoice(
        source_id="vat-drift",
        jurisdiction="ES",
        vendor_tax_id="B12345674",
        tax_lines=[TaxLine(base_amount="100.00", vat_rate="21", vat_amount="50.00")],
        base_total="100.00",
        vat_total=None,
        total_amount="121.00",
    )
    assert audit_spanish_fiscal(inv_vat_drift).arithmetic_ok is False

    # 2. Wrong printed Recargo amount must fail arithmetic_ok
    inv_sur_drift = ExtractedInvoice(
        source_id="sur-drift",
        jurisdiction="ES",
        vendor_tax_id="B12345674",
        tax_lines=[
            TaxLine(
                base_amount="100.00",
                vat_rate="21",
                vat_amount="21.00",
                surcharge_rate="5.2",
                surcharge_amount="99.00",
            )
        ],
        base_total="100.00",
        vat_total="21.00",
        surcharge_total="99.00",
        total_amount="126.20",
    )
    assert audit_spanish_fiscal(inv_sur_drift).arithmetic_ok is False

    # 3. Wrong printed IRPF amount must fail arithmetic_ok
    inv_irpf_drift = ExtractedInvoice(
        source_id="irpf-drift",
        jurisdiction="ES",
        vendor_tax_id="12345678Z",
        tax_lines=[TaxLine(base_amount="100.00", vat_rate="21", vat_amount="21.00")],
        base_total="100.00",
        vat_total="21.00",
        irpf_rate="15",
        irpf_amount="50.00",
        total_amount="106.00",
    )
    assert audit_spanish_fiscal(inv_irpf_drift).arithmetic_ok is False

    # 4. Per-VAT-rate mismatch between line_items and tax_lines (even when total base agrees!)
    inv_rate_mismatch = ExtractedInvoice(
        source_id="rate-mismatch",
        jurisdiction="ES",
        vendor_tax_id="B12345674",
        line_items=[
            LineItem(description="A", net_amount="100.00", vat_rate="21"),
            LineItem(description="B", net_amount="100.00", vat_rate="10"),
        ],
        tax_lines=[TaxLine(base_amount="200.00", vat_rate="10", vat_amount="20.00")],
        base_total="200.00",
        vat_total="20.00",
        total_amount="220.00",
    )
    res_rm = audit_spanish_fiscal(inv_rate_mismatch)
    assert res_rm.tax_table_vs_lines_ok is False
