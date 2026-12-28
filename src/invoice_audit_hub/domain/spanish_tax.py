"""Spanish fiscal engine (pure Decimal): NIF/NIE/CIF, OCR repair, VAT, Recargo, IRPF, R1-R5."""

from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal

from invoice_audit_hub.domain.models import (
    ExtractedInvoice,
    FiscalAuditResult,
    TaxIdValidation,
)
from invoice_audit_hub.domain.money import ZERO, pct_of, quantize_cents, to_decimal

_NIF_LETTERS = "TRWAGMYFPDXBNJZSQVHLCKE"
_NIE_PREFIX = {"X": "0", "Y": "1", "Z": "2"}
_CIF_ENTITY_LETTERS = frozenset("ABCDEFGHJNPQRSUVW")
_CIF_DIGIT_ONLY = frozenset("ABEH")
_CIF_LETTER_ONLY = frozenset("NPQRSW")
_CIF_CONTROL_LETTERS = "JABCDEFGHI"

_OCR_CONFUSION_PAIRS: dict[str, tuple[str, ...]] = {
    "O": ("0",),
    "0": ("O",),
    "S": ("5",),
    "5": ("S",),
    "I": ("1",),
    "1": ("I",),
    "B": ("8",),
    "8": ("B",),
    "Z": ("2",),
    "2": ("Z",),
}

# Legal Spanish VAT rates (including temporary 5% food/energy rate & 0% exempt/intra-EU)
LEGAL_ES_VAT_RATES: frozenset[Decimal] = frozenset(
    {Decimal("21"), Decimal("10"), Decimal("5"), Decimal("4"), Decimal("0")}
)

# Legal Recargo de Equivalencia mapping per Spanish VAT rate (AEAT validation 1160-1164)
# Note: 21% accepts 5.2% standard and 1.75% tobacco; 5% temporary accepts 0.62%.
LEGAL_ES_SURCHARGE_BY_VAT: dict[Decimal, frozenset[Decimal]] = {
    Decimal("21"): frozenset({Decimal("0"), Decimal("5.2"), Decimal("1.75")}),
    Decimal("10"): frozenset({Decimal("0"), Decimal("1.4")}),
    Decimal("5"): frozenset({Decimal("0"), Decimal("0.62")}),
    Decimal("4"): frozenset({Decimal("0"), Decimal("0.5")}),
    Decimal("0"): frozenset({Decimal("0")}),
}

_RECTIFICATIVA_TYPES = frozenset({"R1", "R2", "R3", "R4", "R5"})
_CLEAN_TAX_ID_RE = re.compile(r"[^A-Z0-9]")


def normalize_tax_id(raw: str) -> str:
    """Uppercase and strip hyphens, spaces, dots, and optional 'ES' EU VAT prefix."""
    cleaned = _CLEAN_TAX_ID_RE.sub("", raw.upper().strip())
    if cleaned.startswith("ES") and len(cleaned) == 11:
        cleaned = cleaned[2:]
    return cleaned


def _check_nif(code: str) -> bool:
    if len(code) != 9 or not code[:8].isdigit() or not code[8].isalpha():
        return False
    expected = _NIF_LETTERS[int(code[:8]) % 23]
    return code[8] == expected


def _check_nie(code: str) -> bool:
    if len(code) != 9 or code[0] not in _NIE_PREFIX:
        return False
    if not code[1:8].isdigit() or not code[8].isalpha():
        return False
    numeric = int(_NIE_PREFIX[code[0]] + code[1:8])
    return code[8] == _NIF_LETTERS[numeric % 23]


def _check_cif(code: str) -> bool:
    if len(code) != 9 or code[0] not in _CIF_ENTITY_LETTERS:
        return False
    if not code[1:8].isdigit():
        return False

    digits = [int(ch) for ch in code[1:8]]
    even_sum = digits[1] + digits[3] + digits[5]
    odd_sum = 0
    for idx in (0, 2, 4, 6):
        doubled = digits[idx] * 2
        odd_sum += (doubled // 10) + (doubled % 10)

    total = even_sum + odd_sum
    control_digit = (10 - (total % 10)) % 10
    control_letter = _CIF_CONTROL_LETTERS[control_digit]
    actual = code[8]

    entity = code[0]
    if entity in _CIF_LETTER_ONLY or code[1:3] == "00":
        return actual == control_letter
    if entity in _CIF_DIGIT_ONLY:
        return actual == str(control_digit)
    return actual in (str(control_digit), control_letter)


def _classify_valid_spanish_id(code: str) -> str | None:
    if _check_nif(code):
        return "NIF"
    if _check_nie(code):
        return "NIE"
    if _check_cif(code):
        return "CIF"
    return None


def validate_spanish_tax_id(raw: str, *, allow_ocr_repair: bool = True) -> TaxIdValidation:
    """Validate Spanish NIF/NIE/CIF and optionally attempt single-char OCR confusion repair.

    If OCR repair finds EXACTLY ONE valid candidate, ``was_repaired=True`` is returned so
    that downstream gating ALWAYS requires human confirmation (inferences never auto-post).
    """
    if not raw or not raw.strip():
        return TaxIdValidation(
            raw_value=raw or "",
            normalized="",
            kind="UNKNOWN",
            is_valid=False,
            reason="Identificador fiscal vacio.",
        )

    norm = normalize_tax_id(raw)
    kind = _classify_valid_spanish_id(norm)
    if kind is not None:
        return TaxIdValidation(
            raw_value=raw,
            normalized=norm,
            kind=kind,  # type: ignore[arg-type]
            is_valid=True,
            reason=f"{kind} espanol valido.",
        )

    if allow_ocr_repair and len(norm) == 9:
        candidates: list[tuple[str, str]] = []
        for idx, ch in enumerate(norm):
            for replacement in _OCR_CONFUSION_PAIRS.get(ch, ()):
                candidate = norm[:idx] + replacement + norm[idx + 1 :]
                cand_kind = _classify_valid_spanish_id(candidate)
                if cand_kind is not None:
                    candidates.append((candidate, cand_kind))

        # Deduplicate while preserving order
        unique_candidates = list(dict.fromkeys(candidates))
        if len(unique_candidates) == 1:
            repaired, cand_kind = unique_candidates[0]
            return TaxIdValidation(
                raw_value=raw,
                normalized=norm,
                kind=cand_kind,  # type: ignore[arg-type]
                is_valid=False,
                repaired_value=repaired,
                was_repaired=True,
                reason=(
                    f"Digito de control invalido en '{norm}'; posible confusion OCR "
                    f"reparable a '{repaired}' ({cand_kind}). Requiere confirmacion humana."
                ),
            )

    return TaxIdValidation(
        raw_value=raw,
        normalized=norm,
        kind="UNKNOWN",
        is_valid=False,
        reason=f"NIF/NIE/CIF espanol invalido: '{norm}'.",
    )


def _normalize_rate(rate: Decimal) -> Decimal:
    """Normalize rate decimal trailing zeros (e.g. Decimal('21.00') -> Decimal('21'))."""
    normalized = rate.normalize()
    if normalized == 0:
        return Decimal("0")
    return normalized


def _fmt_decimal_plain(value: Decimal) -> str:
    """Format Decimal cleanly without scientific notation (e.g. '10', not '1E+1')."""
    normalized = value.normalize()
    if normalized == 0:
        return "0"
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def audit_spanish_fiscal(
    invoice: ExtractedInvoice,
    *,
    aeat_tolerance: Decimal = Decimal("0.02"),
    po_tolerance_pct: Decimal = Decimal("0.001"),
) -> FiscalAuditResult:
    """Execute deterministic fiscal & arithmetic audit using pure Decimal math."""
    aeat_tol = to_decimal(aeat_tolerance)
    po_tol_pct = to_decimal(po_tolerance_pct)
    notes: list[str] = []

    # 1. Tax ID validation (strict Spanish rules when jurisdiction == ES)
    tax_id_check: TaxIdValidation | None = None
    if invoice.jurisdiction == "ES":
        tax_id_check = validate_spanish_tax_id(invoice.vendor_tax_id or "")
        if not tax_id_check.is_valid:
            notes.append(tax_id_check.reason)
    elif invoice.vendor_tax_id:
        tax_id_check = TaxIdValidation(
            raw_value=invoice.vendor_tax_id,
            normalized=invoice.vendor_tax_id.strip().upper(),
            kind="EU_VAT",
            is_valid=True,
            reason="Identificador fiscal internacional aceptado (fuera de jurisdiccion ES).",
        )

    # 2. Tax lines audit: grouped by VAT rate + Recargo de Equivalencia legal matrix
    illegal_surcharge_pairs: list[str] = []
    computed_base = ZERO
    computed_vat = ZERO
    computed_surcharge = ZERO
    component_arithmetic_mismatch = False
    base_by_rate: dict[Decimal, Decimal] = defaultdict(lambda: ZERO)

    if invoice.tax_lines:
        surcharge_by_pair: dict[tuple[Decimal, Decimal], Decimal] = defaultdict(lambda: ZERO)
        printed_vat_sum = ZERO
        printed_surcharge_sum = ZERO

        for tl in invoice.tax_lines:
            vat_r = _normalize_rate(tl.vat_rate)
            sur_r = _normalize_rate(tl.surcharge_rate)

            if invoice.jurisdiction == "ES":
                if vat_r not in LEGAL_ES_VAT_RATES:
                    illegal_surcharge_pairs.append(
                        f"Tipo IVA no estandar ES: {_fmt_decimal_plain(vat_r)}%"
                    )
                else:
                    allowed_sur = LEGAL_ES_SURCHARGE_BY_VAT[vat_r]
                    if sur_r not in allowed_sur:
                        allowed_fmt = sorted((_fmt_decimal_plain(x) for x in allowed_sur), key=Decimal)
                        illegal_surcharge_pairs.append(
                            f"AEAT 1160-1164: IVA {_fmt_decimal_plain(vat_r)}% incompatible con "
                            f"Recargo de Equivalencia {_fmt_decimal_plain(sur_r)}% "
                            f"(permitidos: {allowed_fmt}%)"
                        )

            base_by_rate[vat_r] += tl.base_amount
            if sur_r != Decimal("0"):
                surcharge_by_pair[(vat_r, sur_r)] += tl.base_amount
            printed_vat_sum += tl.vat_amount
            printed_surcharge_sum += tl.surcharge_amount

        computed_base = quantize_cents(sum(base_by_rate.values(), ZERO))
        # Group base per rate BEFORE multiplying and rounding (prevents line-by-line cent drift)
        expected_vat = quantize_cents(
            sum((pct_of(b, r) for r, b in base_by_rate.items()), ZERO)
        )
        expected_surcharge = quantize_cents(
            sum((pct_of(b, sr) for (_, sr), b in surcharge_by_pair.items()), ZERO)
        )

        # Verify printed VAT & surcharge match grouped calculation within AEAT tolerance
        vat_drift = abs(quantize_cents(printed_vat_sum) - expected_vat)
        sur_drift = abs(quantize_cents(printed_surcharge_sum) - expected_surcharge)
        if vat_drift > aeat_tol:
            component_arithmetic_mismatch = True
            notes.append(
                f"Cuota IVA impresa ({quantize_cents(printed_vat_sum)}) difiere de la calculada "
                f"por tipo ({expected_vat}) en {vat_drift} EUR."
            )
        if sur_drift > aeat_tol:
            component_arithmetic_mismatch = True
            notes.append(
                f"Cuota Recargo impresa ({quantize_cents(printed_surcharge_sum)}) difiere de la "
                f"calculada ({expected_surcharge}) en {sur_drift} EUR."
            )
        if abs(quantize_cents(invoice.surcharge_total) - expected_surcharge) > aeat_tol:
            component_arithmetic_mismatch = True
            notes.append(
                f"Total Recargo impreso ({quantize_cents(invoice.surcharge_total)}) no coincide con "
                f"Recargo calculado ({expected_surcharge})."
            )

        computed_vat = expected_vat
        computed_surcharge = expected_surcharge
    else:
        # Fallback when document has summary fields without separate tax_lines
        if invoice.base_total is not None:
            computed_base = quantize_cents(invoice.base_total)
        elif invoice.line_items:
            lines_sum = sum((li.net_amount for li in invoice.line_items), ZERO)
            computed_base = quantize_cents(lines_sum - invoice.discount_total)

        computed_vat = quantize_cents(invoice.vat_total) if invoice.vat_total is not None else ZERO
        computed_surcharge = quantize_cents(invoice.surcharge_total)

    # 3. IRPF withholding (subtracted from payable total; applied over taxable base)
    if invoice.irpf_rate is not None and invoice.irpf_rate != Decimal("0"):
        expected_irpf = quantize_cents(abs(pct_of(computed_base, invoice.irpf_rate)))
        # Keep sign aligned with base (for negative rectificativas, IRPF is also negative)
        if computed_base < ZERO:
            expected_irpf = -expected_irpf
        printed_irpf = quantize_cents(invoice.irpf_amount)
        if abs(abs(printed_irpf) - abs(expected_irpf)) > aeat_tol:
            component_arithmetic_mismatch = True
            notes.append(
                f"Retencion IRPF impresa ({printed_irpf}) difiere del {_fmt_decimal_plain(invoice.irpf_rate)}% "
                f"sobre base ({expected_irpf})."
            )
        computed_irpf = expected_irpf
    else:
        computed_irpf = quantize_cents(invoice.irpf_amount)

    # Normalize IRPF sign: positive irpf_amount means deduction from positive base
    if computed_base >= ZERO:
        computed_total = quantize_cents(
            computed_base + computed_vat + computed_surcharge - abs(computed_irpf)
        )
    else:
        # Credit note / negative rectificativa: base < 0, vat <= 0, surcharge <= 0, irpf offsets magnitude
        computed_total = quantize_cents(
            computed_base + computed_vat + computed_surcharge + abs(computed_irpf)
        )

    # 4. Arithmetic check against printed total_amount (and printed base/vat/surcharge/irpf)
    arithmetic_ok = not component_arithmetic_mismatch
    arithmetic_delta = ZERO

    if invoice.total_amount is None:
        arithmetic_ok = False
        notes.append("Total de factura ausente.")
    else:
        printed_total = quantize_cents(invoice.total_amount)
        # If no tax_lines and no base_total/line_items (e.g. SROIE receipt with total only),
        # do not fabricate a mismatch against zero base.
        has_breakdown = bool(
            invoice.tax_lines or invoice.line_items or invoice.base_total is not None
        )
        if has_breakdown:
            arithmetic_delta = printed_total - computed_total
            if abs(arithmetic_delta) > aeat_tol:
                arithmetic_ok = False
                notes.append(
                    f"Descuadre aritmetico: total impreso {printed_total} vs calculado "
                    f"{computed_total} (diferencia {arithmetic_delta:+})."
                )
            if invoice.base_total is not None and abs(quantize_cents(invoice.base_total) - computed_base) > aeat_tol:
                arithmetic_ok = False
                notes.append(
                    f"Base impresa ({quantize_cents(invoice.base_total)}) no coincide con "
                    f"suma de tabla fiscal ({computed_base})."
                )
            if invoice.vat_total is not None and abs(quantize_cents(invoice.vat_total) - computed_vat) > aeat_tol:
                arithmetic_ok = False
                notes.append(
                    f"IVA impreso ({quantize_cents(invoice.vat_total)}) no coincide con "
                    f"IVA calculado ({computed_vat})."
                )
        else:
            computed_total = printed_total

    # 5. Internal consistency between tax_lines (source of truth) and line_items - discount_total
    tax_table_vs_lines_ok = True
    tax_table_vs_lines_delta = ZERO
    if invoice.tax_lines and invoice.line_items:
        lines_net = quantize_cents(
            sum((li.net_amount for li in invoice.line_items), ZERO) - invoice.discount_total
        )
        tax_table_vs_lines_delta = computed_base - lines_net
        # Check total base agreement within AEAT tolerance (0.02)
        if abs(tax_table_vs_lines_delta) > aeat_tol:
            tax_table_vs_lines_ok = False
            notes.append(
                f"Incoherencia interna tabla fiscal vs lineas de producto: base tabla fiscal "
                f"{computed_base} vs suma lineas tras descuento {lines_net} "
                f"(diferencia {tax_table_vs_lines_delta:+})."
            )
        # Also verify per-VAT-rate base agreement when every line item carries an explicit vat_rate
        # and there is no unallocated footer discount distorting per-rate line subtotals
        elif invoice.discount_total == ZERO and all(li.vat_rate is not None for li in invoice.line_items):
            line_base_by_rate: dict[Decimal, Decimal] = defaultdict(lambda: ZERO)
            for li in invoice.line_items:
                assert li.vat_rate is not None
                line_base_by_rate[_normalize_rate(li.vat_rate)] += li.net_amount
            all_rates = set(base_by_rate.keys()) | set(line_base_by_rate.keys())
            for r in sorted(all_rates):
                diff_r = quantize_cents(base_by_rate.get(r, ZERO) - line_base_by_rate.get(r, ZERO))
                if abs(diff_r) > aeat_tol:
                    tax_table_vs_lines_ok = False
                    if tax_table_vs_lines_delta == ZERO:
                        tax_table_vs_lines_delta = diff_r
                    notes.append(
                        f"Incoherencia por tipo IVA {_fmt_decimal_plain(r)}%: base tabla fiscal "
                        f"{quantize_cents(base_by_rate.get(r, ZERO))} vs lineas "
                        f"{quantize_cents(line_base_by_rate.get(r, ZERO))} (diferencia {diff_r:+})."
                    )

    # 6. Rectificativa (R1-R5) validation
    rectificativa_ok = True
    rectificativa_issues: list[str] = []
    if invoice.is_rectificativa:
        if invoice.rectificativa_type and invoice.rectificativa_type.upper() not in _RECTIFICATIVA_TYPES:
            rectificativa_ok = False
            rectificativa_issues.append(
                f"Tipo de rectificativa invalido: '{invoice.rectificativa_type}' (esperado R1-R5)."
            )
        if not invoice.original_invoice_ref or not invoice.original_invoice_ref.strip():
            rectificativa_ok = False
            rectificativa_issues.append(
                "Factura rectificativa sin referencia a la factura original (requisito RD 1619/2012 y VeriFactu)."
            )
        if invoice.total_amount is not None and invoice.total_amount > ZERO:
            # R1-R4 credit rectifications by differences are normally negative; flag positive if R1-R4 without explicit note
            rectificativa_ok = False
            rectificativa_issues.append(
                f"Factura rectificativa con importe positivo ({invoice.total_amount}): verifique si es por sustitucion o error de signo."
            )

    # 7. Exact Decimal Purchase Order (PO) boundary check (e.g. 0.1% -> 1000.00 * 1.001 == 1001.00 EXACT!)
    po_check_ok = True
    po_delta = ZERO
    if invoice.po_expected_total is not None and invoice.total_amount is not None:
        po_expected = quantize_cents(invoice.po_expected_total)
        actual_total = quantize_cents(invoice.total_amount)
        # Exact Decimal threshold: po_expected * (1 + po_tolerance_pct)
        max_allowed = po_expected * (Decimal("1") + po_tol_pct)
        po_delta = actual_total - po_expected
        if actual_total > max_allowed:
            po_check_ok = False
            notes.append(
                f"Exceso contra pedido (PO {invoice.po_number or 'N/A'}): factura {actual_total} "
                f"supera limite {_fmt_decimal_plain(max_allowed)} "
                f"(+{_fmt_decimal_plain(po_tol_pct * Decimal('100'))}% sobre {po_expected})."
            )

    return FiscalAuditResult(
        tax_id_check=tax_id_check,
        computed_base=computed_base,
        computed_vat=computed_vat,
        computed_surcharge=computed_surcharge,
        computed_irpf=computed_irpf,
        computed_total=computed_total,
        arithmetic_ok=arithmetic_ok,
        arithmetic_delta=arithmetic_delta,
        illegal_surcharge_pairs=illegal_surcharge_pairs,
        tax_table_vs_lines_ok=tax_table_vs_lines_ok,
        tax_table_vs_lines_delta=tax_table_vs_lines_delta,
        rectificativa_ok=rectificativa_ok,
        rectificativa_issues=rectificativa_issues,
        po_check_ok=po_check_ok,
        po_delta=po_delta,
        notes=notes,
    )
