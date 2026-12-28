"""Field-level HITL correction aggregator (py-idp triage pattern).

Classifies each audited field across human reviews into:
- SystematicError: correction_rate >= 0.60 with n >= min_reviews -> fix parser/prompt/rule.
- HealthyField:    correction_rate <  0.60 with n >= min_reviews -> monitor only.
- InsufficientData: n < min_reviews -> collect more reviews before changing rules.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Literal

TriageStatus = Literal["SystematicError", "HealthyField", "InsufficientData"]

_REMEDIATION_HINTS: dict[str, str] = {
    "vendor_tax_id": "Revisar tabla de sustituciones OCR (O/0, S/5, I/1) y regex de cabecera NIF/CIF.",
    "invoice_no": "Reforzar desambiguacion entre N. Factura, Albaran y N. Pedido en extractors/pdf_text.py.",
    "invoice_date": "Verificar regla dia-primero (DD/MM/YYYY) y aliases de fecha de emision vs vencimiento.",
    "total_amount": "Comprobar exclusion de Subtotal, Importe pendiente y tabla GST Summary.",
    "base_total": "Auditar captura de descuentos a pie de factura (DESCUENTO COMERCIAL) y base agrupada.",
    "vat_total": "Verificar lectura de tabla resumen de IVA en facturas multi-tipo (21%/10%/4%).",
    "irpf_amount": "Comprobar deteccion de signo negativo en retenciones IRPF de autonomos.",
    "surcharge_total": "Validar columnas % RE / Cuota RE en facturas con Recargo de Equivalencia.",
    "po_number": "Ampliar diccionario de aliases de pedido (Pedido, PO, O/C, Ref. Compra).",
}


@dataclass(frozen=True)
class FieldTriageResult:
    field_name: str
    total_reviews: int
    corrections: int
    correction_rate: float
    classification: TriageStatus
    recommended_action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "total_reviews": self.total_reviews,
            "corrections": self.corrections,
            "correction_rate": round(self.correction_rate, 4),
            "classification": self.classification,
            "recommended_action": self.recommended_action,
        }


def analyze_human_corrections(
    correction_rows: list[dict[str, Any]],
    *,
    systematic_threshold: float = 0.60,
    min_reviews: int = 5,
) -> list[FieldTriageResult]:
    """Aggregate human review rows by field and classify systematic vs healthy vs insufficient."""
    stats: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [total, changed]
    for row in correction_rows:
        field = str(row.get("field_name") or "").strip()
        if not field:
            continue
        stats[field][0] += 1
        if int(row.get("was_changed", 0)) == 1:
            stats[field][1] += 1

    results: list[FieldTriageResult] = []
    for field_name in sorted(stats.keys()):
        total, changed = stats[field_name]
        rate = changed / total if total > 0 else 0.0

        if total < min_reviews:
            classification: TriageStatus = "InsufficientData"
            action = (
                f"Acumular al menos {min_reviews} revisiones humanas (actual: {total}) "
                "antes de modificar reglas o prompts."
            )
        elif rate >= systematic_threshold:
            classification = "SystematicError"
            action = _REMEDIATION_HINTS.get(
                field_name,
                f"Ajustar regla/extractor para '{field_name}' y re-ejecutar el Golden Test Set.",
            )
        else:
            classification = "HealthyField"
            action = "Dentro de umbral operativo; mantener monitorizacion rutinaria."

        results.append(
            FieldTriageResult(
                field_name=field_name,
                total_reviews=total,
                corrections=changed,
                correction_rate=rate,
                classification=classification,
                recommended_action=action,
            )
        )

    # Sort SystematicError first, then highest correction rate
    order = {"SystematicError": 0, "HealthyField": 1, "InsufficientData": 2}
    results.sort(key=lambda r: (order[r.classification], -r.correction_rate, r.field_name))
    return results
