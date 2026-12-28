"""Clean accounting Excel (.xlsx, 6 sheets) and Markdown table exporter."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from invoice_audit_hub.domain.money import ZERO, quantize_cents
from invoice_audit_hub.hitl.triage import FieldTriageResult

_HEADER_FONT = Font(bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
_MONEY_FMT = "#,##0.00"


def _dec_or_zero(val: Any) -> Decimal:
    if val in (None, ""):
        return ZERO
    return quantize_cents(str(val))


def _style_header(ws: Any, headers: list[str]) -> None:
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
    ws.freeze_panes = "A2"


def _autofit_columns(ws: Any, max_width: int = 58) -> None:
    for col_idx, col in enumerate(ws.columns, start=1):
        longest = 0
        for cell in col:
            val = "" if cell.value is None else str(cell.value)
            longest = max(longest, len(val))
        ws.column_dimensions[get_column_letter(col_idx)].width = min(max(longest + 3, 12), max_width)


def export_audit_excel(
    *,
    invoices: list[dict[str, Any]],
    triage_results: list[FieldTriageResult],
    output_path: Path,
) -> Path:
    """Write a clean 6-sheet accounting workbook (.xlsx) using openpyxl."""
    wb = Workbook()

    posted = [r for r in invoices if r["gate_status"] == "posted"]
    pending = [r for r in invoices if r["gate_status"] == "pending_review"]
    rejected = [r for r in invoices if r["gate_status"] == "rejected"]

    # 1. Resumen
    ws_sum = wb.active
    ws_sum.title = "Resumen"
    _style_header(ws_sum, ["Metrica", "Valor"])

    tot_count = len(invoices)
    sum_posted_base = sum((_dec_or_zero(r["base_total"]) for r in posted), ZERO)
    sum_posted_vat = sum((_dec_or_zero(r["vat_total"]) for r in posted), ZERO)
    sum_posted_sur = sum((_dec_or_zero(r["surcharge_total"]) for r in posted), ZERO)
    sum_posted_irpf = sum((_dec_or_zero(r["irpf_amount"]) for r in posted), ZERO)
    sum_posted_total = sum((_dec_or_zero(r["total_amount"]) for r in posted), ZERO)
    sum_pending_total = sum((_dec_or_zero(r["total_amount"]) for r in pending), ZERO)

    summary_rows = [
        ("Total documentos procesados", tot_count),
        ("Contabilizadas automaticamente (posted)", len(posted)),
        ("Retenidas en cola de revision (pending_review)", len(pending)),
        ("Rechazadas limpias (rejected)", len(rejected)),
        ("Tasa de auto-contabilizacion (%)", round((len(posted) / tot_count * 100), 2) if tot_count else 0.0),
        ("Tasa de revision humana (%)", round((len(pending) / tot_count * 100), 2) if tot_count else 0.0),
        ("Base imponible contabilizada (EUR)", float(sum_posted_base)),
        ("Cuota IVA contabilizada (EUR)", float(sum_posted_vat)),
        ("Recargo de Equivalencia contabilizado (EUR)", float(sum_posted_sur)),
        ("Retencion IRPF contabilizada (EUR)", float(sum_posted_irpf)),
        ("Importe total contabilizado (EUR)", float(sum_posted_total)),
        ("Importe retenido en revision (EUR)", float(sum_pending_total)),
    ]
    for label, val in summary_rows:
        ws_sum.append([label, val])
        if "(EUR)" in label:
            ws_sum.cell(row=ws_sum.max_row, column=2).number_format = _MONEY_FMT
    _autofit_columns(ws_sum)

    # 2. Contabilizadas
    ws_pos = wb.create_sheet("Contabilizadas")
    _style_header(
        ws_pos,
        [
            "Caso / Origen",
            "ID Interno",
            "ERP Doc ID",
            "Estado ERP",
            "Proveedor",
            "NIF/CIF",
            "N. Factura",
            "Fecha",
            "Moneda",
            "Base",
            "IVA",
            "Recargo",
            "IRPF",
            "Total",
        ],
    )
    for r in posted:
        ws_pos.append(
            [
                r["source_id"],
                r["invoice_id"],
                r["erp_doc_id"] or "",
                r["erp_status"],
                r["vendor_name"] or "",
                r["vendor_tax_id"] or "",
                r["invoice_no"] or "",
                r["invoice_date"] or "",
                r["currency"] or "EUR",
                float(_dec_or_zero(r["base_total"])),
                float(_dec_or_zero(r["vat_total"])),
                float(_dec_or_zero(r["surcharge_total"])),
                float(_dec_or_zero(r["irpf_amount"])),
                float(_dec_or_zero(r["total_amount"])),
            ]
        )
        for c_idx in range(10, 15):
            ws_pos.cell(row=ws_pos.max_row, column=c_idx).number_format = _MONEY_FMT
    _autofit_columns(ws_pos)

    # 3. Cola_Revision
    ws_rev = wb.create_sheet("Cola_Revision")
    _style_header(
        ws_rev,
        [
            "Caso / Origen",
            "ID Interno",
            "Proveedor",
            "NIF/CIF",
            "N. Factura",
            "Fecha",
            "Total",
            "Reglas Disparadas",
            "Explicacion para el Contable",
        ],
    )
    for r in pending:
        guards = json.loads(r["guardrails_json"])
        reasons = json.loads(r["reasons_json"])
        ws_rev.append(
            [
                r["source_id"],
                r["invoice_id"],
                r["vendor_name"] or "",
                r["vendor_tax_id"] or "",
                r["invoice_no"] or "",
                r["invoice_date"] or "",
                float(_dec_or_zero(r["total_amount"])),
                ", ".join(guards),
                " | ".join(reasons),
            ]
        )
        ws_rev.cell(row=ws_rev.max_row, column=7).number_format = _MONEY_FMT
    _autofit_columns(ws_rev, max_width=85)

    # 4. Rechazadas
    ws_rej = wb.create_sheet("Rechazadas")
    _style_header(
        ws_rej,
        ["Caso / Origen", "ID Interno", "Codigo Error", "Motivo", "Accion Recomendada (Hint)"],
    )
    for r in rejected:
        dec = json.loads(r["decision_json"])
        reasons = json.loads(r["reasons_json"])
        ws_rej.append(
            [
                r["source_id"],
                r["invoice_id"],
                dec.get("error_code") or "IAH-PARSE-002",
                " | ".join(reasons),
                dec.get("hint") or "Solicitar PDF digital o activar OCR espacial.",
            ]
        )
    _autofit_columns(ws_rej, max_width=80)

    # 5. Desglose_Fiscal_AEAT
    ws_tax = wb.create_sheet("Desglose_Fiscal_AEAT")
    _style_header(
        ws_tax,
        [
            "Caso / Origen",
            "Estado Gate",
            "NIF/CIF",
            "N. Factura",
            "Fecha",
            "Rectificativa",
            "Base Linea",
            "% IVA",
            "Cuota IVA",
            "% Recargo",
            "Cuota Recargo",
            "IRPF Factura",
        ],
    )
    for r in invoices:
        inv_data = json.loads(r["invoice_json"])
        tax_lines = inv_data.get("tax_lines") or []
        rect_flag = (
            f"SI ({inv_data.get('rectificativa_type') or 'R?'})"
            if inv_data.get("is_rectificativa")
            else "NO"
        )
        if not tax_lines and r["gate_status"] != "rejected":
            ws_tax.append(
                [
                    r["source_id"],
                    r["gate_status"],
                    r["vendor_tax_id"] or "",
                    r["invoice_no"] or "",
                    r["invoice_date"] or "",
                    rect_flag,
                    float(_dec_or_zero(r["base_total"])),
                    0.0,
                    float(_dec_or_zero(r["vat_total"])),
                    0.0,
                    float(_dec_or_zero(r["surcharge_total"])),
                    float(_dec_or_zero(r["irpf_amount"])),
                ]
            )
            for c_idx in (7, 9, 11, 12):
                ws_tax.cell(row=ws_tax.max_row, column=c_idx).number_format = _MONEY_FMT
            continue
        for idx, tl in enumerate(tax_lines):
            ws_tax.append(
                [
                    r["source_id"],
                    r["gate_status"],
                    r["vendor_tax_id"] or "",
                    r["invoice_no"] or "",
                    r["invoice_date"] or "",
                    rect_flag,
                    float(_dec_or_zero(tl.get("base_amount"))),
                    float(_dec_or_zero(tl.get("vat_rate"))),
                    float(_dec_or_zero(tl.get("vat_amount"))),
                    float(_dec_or_zero(tl.get("surcharge_rate"))),
                    float(_dec_or_zero(tl.get("surcharge_amount"))),
                    float(_dec_or_zero(r["irpf_amount"])) if idx == 0 else 0.0,
                ]
            )
            for c_idx in (7, 9, 11, 12):
                ws_tax.cell(row=ws_tax.max_row, column=c_idx).number_format = _MONEY_FMT
    _autofit_columns(ws_tax)

    # 6. Triage_HITL
    ws_tri = wb.create_sheet("Triage_HITL")
    _style_header(
        ws_tri,
        [
            "Campo",
            "Revisiones",
            "Correcciones",
            "Tasa Correccion (%)",
            "Clasificacion",
            "Accion Recomendada",
        ],
    )
    if not triage_results:
        ws_tri.append(
            [
                "(sin datos)",
                0,
                0,
                0.0,
                "InsufficientData",
                "Registre correcciones humanas via API o ejecute 'invoice-audit triage --seed-demo'.",
            ]
        )
    else:
        for tr in triage_results:
            ws_tri.append(
                [
                    tr.field_name,
                    tr.total_reviews,
                    tr.corrections,
                    round(tr.correction_rate * 100, 2),
                    tr.classification,
                    tr.recommended_action,
                ]
            )
    _autofit_columns(ws_tri, max_width=80)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(output_path))
    return output_path


def format_compare_markdown(report: dict[str, Any]) -> str:
    """Render the empirical Naive vs Verified table in clean Markdown for console/README."""
    lines = [
        "| ID | Categoria | Escenario real | Script ingenuo | invoice-audit-hub | Riesgo EUR evitado |",
        "| :--- | :--- | :--- | :--- | :--- | ---: |",
    ]
    for s in report["scenarios"]:
        n_mark = "FALLA" if s["naive_failed"] else "OK"
        v_mark = "OK" if s["verified_ok"] else "FALLA"
        lines.append(
            f"| `{s['id']}` | `{s['category']}` | {s['scenario']} | **{n_mark}:** {s['naive_outcome']} "
            f"| **{v_mark}:** {s['verified_outcome']} | {s['eur_impact_prevented']} |"
        )
    summary = report["summary"]
    lines.append("")
    lines.append(
        f"**Resumen:** Script ingenuo fallo en **{summary['naive_failures']}/{summary['total_failure_scenarios']}** "
        f"escenarios · `invoice-audit-hub` aprobo **{summary['verified_passes']}/{summary['total_failure_scenarios']}** "
        f"· Impacto financiero/riesgo prevenido: **{summary['total_eur_impact_prevented']} EUR**."
    )
    return "\n".join(lines)
