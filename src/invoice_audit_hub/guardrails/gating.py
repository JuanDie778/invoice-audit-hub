"""Explicit deterministic GATE_RULES registry (10 pure rules, independent of LLM confidence)."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from invoice_audit_hub.domain.models import ExtractedInvoice, FiscalAuditResult, GateDecision
from invoice_audit_hub.domain.spanish_tax import audit_spanish_fiscal
from invoice_audit_hub.guardrails.dedup import (
    DuplicateMatch,
    ExistingInvoiceRecord,
    check_duplicate,
)


@dataclass(frozen=True)
class GateContext:
    invoice: ExtractedInvoice
    fiscal: FiscalAuditResult
    duplicate: DuplicateMatch | None


@dataclass(frozen=True)
class RuleTrigger:
    severity: str  # "reject" | "review"
    reason: str
    error_code: str | None = None
    hint: str | None = None


GateRuleFn = Callable[[GateContext], RuleTrigger | None]


def _rule_unreadable_document(ctx: GateContext) -> RuleTrigger | None:
    if ctx.invoice.unreadable:
        return RuleTrigger(
            severity="reject",
            reason=ctx.invoice.unreadable_reason or "Documento ilegible o sin texto extraible.",
            error_code="IAH-PARSE-002",
            hint="Active el paso de OCR espacial o solicite el PDF digital original al proveedor.",
        )
    return None


def _rule_duplicate_detected(ctx: GateContext) -> RuleTrigger | None:
    if ctx.duplicate is not None:
        return RuleTrigger(
            severity="review",
            reason=ctx.duplicate.reason,
        )
    return None


def _rule_tax_id_invalid_or_repaired(ctx: GateContext) -> RuleTrigger | None:
    check = ctx.fiscal.tax_id_check
    if ctx.invoice.jurisdiction != "ES":
        return None
    if check is None or not check.is_valid:
        if check and check.was_repaired:
            return RuleTrigger(
                severity="review",
                reason=(
                    f"NIF/CIF '{check.raw_value}' invalido; reparacion OCR sugerida: "
                    f"'{check.repaired_value}'. Una inferencia nunca se auto-contabiliza."
                ),
            )
        return RuleTrigger(
            severity="review",
            reason=check.reason if check else "NIF/CIF emisor ausente en factura espanola.",
        )
    return None


def _rule_arithmetic_mismatch(ctx: GateContext) -> RuleTrigger | None:
    if not ctx.fiscal.arithmetic_ok:
        return RuleTrigger(
            severity="review",
            reason=(
                f"Descuadre aritmetico detectado (total impreso={ctx.invoice.total_amount}, "
                f"calculado={ctx.fiscal.computed_total}, diferencia={ctx.fiscal.arithmetic_delta:+})."
            ),
        )
    return None


def _rule_illegal_surcharge_pair(ctx: GateContext) -> RuleTrigger | None:
    if ctx.fiscal.illegal_surcharge_pairs:
        return RuleTrigger(
            severity="review",
            reason="; ".join(ctx.fiscal.illegal_surcharge_pairs),
        )
    return None


def _rule_tax_table_vs_lines_inconsistent(ctx: GateContext) -> RuleTrigger | None:
    if not ctx.fiscal.tax_table_vs_lines_ok:
        return RuleTrigger(
            severity="review",
            reason=(
                f"Incoherencia interna entre tabla fiscal y lineas de producto "
                f"(diferencia={ctx.fiscal.tax_table_vs_lines_delta:+} EUR; posible linea o pagina omitida)."
            ),
        )
    return None


def _rule_rectificativa_missing_ref(ctx: GateContext) -> RuleTrigger | None:
    if not ctx.fiscal.rectificativa_ok:
        return RuleTrigger(
            severity="review",
            reason="; ".join(ctx.fiscal.rectificativa_issues),
        )
    return None


def _rule_po_tolerance_exceeded(ctx: GateContext) -> RuleTrigger | None:
    if not ctx.fiscal.po_check_ok:
        return RuleTrigger(
            severity="review",
            reason=(
                f"Importe factura ({ctx.invoice.total_amount}) excede tolerancia contra pedido "
                f"{ctx.invoice.po_number or ''} (PO={ctx.invoice.po_expected_total}, delta={ctx.fiscal.po_delta:+})."
            ),
        )
    return None


def _rule_forensic_or_prompt_injection(ctx: GateContext) -> RuleTrigger | None:
    f = ctx.invoice.forensics
    issues: list[str] = []
    if f.prompt_injection_detected:
        issues.append(
            f"Posible inyeccion de prompt detectada en el documento ({', '.join(f.prompt_injection_matches)})"
        )
    if f.suspicious_producer:
        issues.append(f"Metadato PDF de editor visual sospechoso (Producer='{f.producer}', Creator='{f.creator}')")
    if f.incremental_revisions_detected:
        issues.append(f"PDF con multiples revisiones incrementales (%%EOF={f.eof_count})")
    if f.mod_after_creation:
        issues.append(f"PDF modificado tras su creacion ({f.creation_date} -> {f.mod_date})")

    if issues:
        return RuleTrigger(severity="review", reason="; ".join(issues))
    return None


def _rule_ambiguous_date_or_inferred_tax(ctx: GateContext) -> RuleTrigger | None:
    issues: list[str] = []
    if ctx.invoice.date_ambiguous:
        issues.append(
            f"Fecha ambigua o no estandar ('{ctx.invoice.raw_date_str}'); requiere confirmacion humana."
        )
    if ctx.invoice.inferred_tax:
        issues.append("Tipo o desglose fiscal inferido heuristicamente; prohibido auto-contabilizar.")
    if ctx.invoice.metadata.get("multimodal_truncated") is True:
        rendered = ctx.invoice.metadata.get("multimodal_pages_rendered", "?")
        total = ctx.invoice.metadata.get("multimodal_total_pages", "?")
        issues.append(
            f"PDF multipagina truncado en extraccion multimodal ({rendered}/{total} paginas renderizadas); "
            "prohibido auto-contabilizar sin revisar paginas omitidas."
        )
    if issues:
        return RuleTrigger(severity="review", reason="; ".join(issues))
    return None


# Ordered registry of all 10 deterministic guardrails (inspected and mutated by --selftest)
GATE_RULES: OrderedDict[str, GateRuleFn] = OrderedDict(
    [
        ("unreadable_document", _rule_unreadable_document),
        ("duplicate_detected", _rule_duplicate_detected),
        ("tax_id_invalid_or_repaired", _rule_tax_id_invalid_or_repaired),
        ("arithmetic_mismatch", _rule_arithmetic_mismatch),
        ("illegal_surcharge_pair", _rule_illegal_surcharge_pair),
        ("tax_table_vs_lines_inconsistent", _rule_tax_table_vs_lines_inconsistent),
        ("rectificativa_missing_ref", _rule_rectificativa_missing_ref),
        ("po_tolerance_exceeded", _rule_po_tolerance_exceeded),
        ("forensic_or_prompt_injection", _rule_forensic_or_prompt_injection),
        ("ambiguous_date_or_inferred_tax", _rule_ambiguous_date_or_inferred_tax),
    ]
)


def decide_gate(
    invoice: ExtractedInvoice,
    *,
    existing_records: list[ExistingInvoiceRecord] | None = None,
    aeat_tolerance: Decimal = Decimal("0.02"),
    po_tolerance_pct: Decimal = Decimal("0.001"),
    disabled_rules: set[str] | None = None,
) -> GateDecision:
    """Evaluate all deterministic GATE_RULES and produce posted | pending_review | rejected.

    Note: ``invoice.llm_confidence_ignored`` is intentionally NEVER consulted.
    """
    disabled = disabled_rules or set()
    fiscal = audit_spanish_fiscal(
        invoice,
        aeat_tolerance=aeat_tolerance,
        po_tolerance_pct=po_tolerance_pct,
    )
    duplicate = (
        check_duplicate(invoice, existing_records)
        if (existing_records and not invoice.unreadable)
        else None
    )
    ctx = GateContext(invoice=invoice, fiscal=fiscal, duplicate=duplicate)

    reasons: list[str] = []
    fired: list[str] = []
    has_reject = False
    error_code: str | None = None
    hint: str | None = None

    for rule_name, rule_fn in GATE_RULES.items():
        if rule_name in disabled:
            continue
        trigger = rule_fn(ctx)
        if trigger is None:
            continue
        fired.append(rule_name)
        reasons.append(trigger.reason)
        if trigger.severity == "reject":
            has_reject = True
            error_code = trigger.error_code
            hint = trigger.hint
            # Unreadable documents stop immediately to avoid noise from missing fields
            break

    if has_reject:
        status = "rejected"
    elif fired:
        status = "pending_review"
    else:
        status = "posted"

    read_reconciles = bool(
        not invoice.unreadable
        and not bool(invoice.metadata.get("multimodal_truncated"))
        and fiscal.arithmetic_ok
        and fiscal.tax_table_vs_lines_ok
        and not fiscal.illegal_surcharge_pairs
    )

    return GateDecision(
        status=status,  # type: ignore[arg-type]
        reasons=reasons,
        guardrails_fired=fired,
        read_reconciles=read_reconciles,
        error_code=error_code,
        hint=hint,
        fiscal=fiscal,
        duplicate_of=duplicate.matched_invoice_id if duplicate else None,
        duplicate_kind=duplicate.kind if duplicate else None,
    )
