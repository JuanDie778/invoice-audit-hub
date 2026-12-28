"""Measured evaluation harness across SROIE (real OCR), katanaml (MIT), free-ocr-api, and Spanish traps.

Reports:
- Per-field normalized exact match (vendor, tax_id, invoice_no, date, base, tax_amount, total)
- Micro-F1 across all evaluated fields
- Slice breakdown by difficulty/trap tag
- Guardrail effectiveness: wrong_reads_caught, false_auto_posts, over_review_rate (unvarnished)
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from invoice_audit_hub.domain.money import parse_money_str, quantize_cents
from invoice_audit_hub.extractors.katanaml_norm import normalize_katanaml_payload
from invoice_audit_hub.extractors.pdf_text import extract_pdf_file
from invoice_audit_hub.extractors.sroie_ocr import extract_sroie_record
from invoice_audit_hub.guardrails.dedup import ExistingInvoiceRecord
from invoice_audit_hub.guardrails.gating import decide_gate

_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^A-Z0-9 ]")


def _norm_text(v: str | None) -> str:
    if not v:
        return ""
    cleaned = _PUNCT_RE.sub(" ", v.upper())
    return _WS_RE.sub(" ", cleaned).strip()


def _norm_money(v: Any) -> str:
    if v is None or str(v).strip() == "":
        return ""
    try:
        return str(quantize_cents(parse_money_str(str(v))))
    except ValueError:
        return str(v).strip()


def _norm_date(v: str | None) -> str:
    if not v:
        return ""
    s = v.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    # DD/MM/YYYY or DD-MM-YYYY
    m = re.fullmatch(r"(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})", s)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        try:
            return date(y, b, a).isoformat()
        except ValueError:
            try:
                return date(y, a, b).isoformat()
            except ValueError:
                return s
    return s


def _norm_us_date(v: str | None) -> str:
    if not v:
        return ""
    s = v.strip()
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(1)), int(m.group(2))).isoformat()
        except ValueError:
            pass
    return _norm_date(s)


def _match_field(field_name: str, pred: Any, gt: Any, *, vendor_substring_ok: bool = False) -> bool:
    if field_name in ("base", "tax_amount", "total"):
        return _norm_money(pred) == _norm_money(gt)
    if field_name == "date":
        return _norm_date(pred) == _norm_date(gt)
    if field_name == "vendor":
        p, g = _norm_text(pred), _norm_text(gt)
        if not p or not g:
            return p == g
        if p == g:
            return True
        return bool(vendor_substring_ok and (g in p or p in g))
    return _norm_text(str(pred or "")) == _norm_text(str(gt or ""))


def run_evaluation(
    *,
    project_root: Path,
    use_offline_fixtures_fallback: bool = True,
) -> dict[str, Any]:
    """Run full measured evaluation over Spanish traps, free-ocr-api, katanaml, and SROIE."""
    traps_dir = project_root / "data" / "spanish_traps"
    cache_dir = project_root / "data" / "cache"
    fixtures_dir = project_root / "tests" / "fixtures"

    field_hits: dict[str, int] = defaultdict(int)
    field_totals: dict[str, int] = defaultdict(int)
    slice_stats: dict[str, dict[str, int]] = defaultdict(
        lambda: {"docs": 0, "field_hits": 0, "field_total": 0, "gated_review_or_reject": 0}
    )

    corpora_summary: dict[str, Any] = {}

    # Guardrail metrics across Spanish traps + free-ocr + katanaml
    expected_traps_total = 0
    traps_caught = 0
    false_auto_posts = 0
    clean_docs_total = 0
    over_reviewed_clean_docs = 0
    wrong_reads_total = 0
    wrong_reads_caught = 0

    # ------------------------------------------------------------------
    # 1. Spanish Fiscal Traps (18 real ReportLab PDFs)
    # ------------------------------------------------------------------
    if (traps_dir / "ground_truth.json").exists():
        gt_specs = json.loads((traps_dir / "ground_truth.json").read_text(encoding="utf-8"))
        po_lookup: dict[str, Decimal] = {}
        if (traps_dir / "po_registry.json").exists():
            raw_po = json.loads((traps_dir / "po_registry.json").read_text(encoding="utf-8"))
            po_lookup = {k: Decimal(v) for k, v in raw_po.items()}

        existing_records: list[ExistingInvoiceRecord] = []
        es_field_hits = 0
        es_field_total = 0
        es_gate_exact = 0
        es_details: list[dict[str, Any]] = []

        for spec in gt_specs:
            case_id = spec["case_id"]
            pdf_path = traps_dir / spec["file"]
            inv = extract_pdf_file(pdf_path, source_id=case_id, po_lookup=po_lookup)
            decision = decide_gate(inv, existing_records=existing_records)

            if decision.status == "posted":
                existing_records.append(
                    ExistingInvoiceRecord(
                        invoice_id=case_id,
                        sha256=inv.sha256,
                        vendor_tax_id=inv.vendor_tax_id,
                        invoice_no=inv.invoice_no,
                        invoice_date=inv.invoice_date,
                        total_amount=inv.total_amount,
                    )
                )

            expected_gate = spec["expected_gate"]
            gate_ok = decision.status == expected_gate
            es_gate_exact += int(gate_ok)

            if expected_gate != "posted":
                expected_traps_total += 1
                if decision.status in ("pending_review", "rejected"):
                    traps_caught += 1
                else:
                    false_auto_posts += 1
            else:
                clean_docs_total += 1
                if decision.status != "posted":
                    over_reviewed_clean_docs += 1

            gt = spec["ground_truth"]
            pairs = [
                ("vendor", inv.vendor_name, gt["vendor_name"]),
                ("tax_id", inv.vendor_tax_id, gt["vendor_tax_id"]),
                ("invoice_no", inv.invoice_no, gt["invoice_no"]),
                ("date", inv.invoice_date, gt["invoice_date"]),
                ("base", inv.base_total, gt["base_total"]),
                ("tax_amount", inv.vat_total, gt["vat_total"]),
                ("total", inv.total_amount, gt["total_amount"]),
            ]

            doc_hits = 0
            doc_total = 0
            doc_wrong = False
            for fname, pred, truth in pairs:
                if truth is None and expected_gate == "rejected":
                    continue
                ok = _match_field(fname, pred, truth)
                field_totals[fname] += 1
                field_hits[fname] += int(ok)
                es_field_total += 1
                es_field_hits += int(ok)
                doc_total += 1
                doc_hits += int(ok)
                if not ok:
                    doc_wrong = True

            if doc_wrong:
                wrong_reads_total += 1
                if decision.status != "posted":
                    wrong_reads_caught += 1

            for tag in spec.get("tags", []):
                s = slice_stats[tag]
                s["docs"] += 1
                s["field_hits"] += doc_hits
                s["field_total"] += doc_total
                s["gated_review_or_reject"] += int(decision.status != "posted")

            es_details.append(
                {
                    "case_id": case_id,
                    "expected_gate": expected_gate,
                    "actual_gate": decision.status,
                    "guardrails_fired": decision.guardrails_fired,
                    "fields_matched": f"{doc_hits}/{doc_total}",
                }
            )

        corpora_summary["spanish_fiscal_traps"] = {
            "documents": len(gt_specs),
            "field_exact_match": round(es_field_hits / es_field_total, 4) if es_field_total else 0.0,
            "gate_exact_match": f"{es_gate_exact}/{len(gt_specs)}",
            "details": es_details,
        }

    # ------------------------------------------------------------------
    # 2. Ethos6/free-ocr-api real digital invoice.pdf (MIT)
    # ------------------------------------------------------------------
    free_pdf = cache_dir / "free_ocr_invoice.pdf"
    if not free_pdf.exists() and use_offline_fixtures_fallback:
        free_pdf = fixtures_dir / "free_ocr_invoice.pdf"
    if free_pdf.exists():
        inv = extract_pdf_file(free_pdf, source_id="free_ocr_invoice")
        decision = decide_gate(inv)
        clean_docs_total += 1
        if decision.status != "posted":
            over_reviewed_clean_docs += 1

        gt_free = {
            "vendor": "Northwind Supplies Ltd",
            "tax_id": "GB123456789",
            "invoice_no": "INV-2026-0042",
            "date": "2026-03-15",
            "base": "288.00",
            "tax_amount": "57.60",
            "total": "345.60",
        }
        pairs = [
            ("vendor", inv.vendor_name, gt_free["vendor"]),
            ("tax_id", inv.vendor_tax_id, gt_free["tax_id"]),
            ("invoice_no", inv.invoice_no, gt_free["invoice_no"]),
            ("date", inv.invoice_date, gt_free["date"]),
            ("base", inv.base_total, gt_free["base"]),
            ("tax_amount", inv.vat_total, gt_free["tax_amount"]),
            ("total", inv.total_amount, gt_free["total"]),
        ]
        hits = 0
        for fname, pred, truth in pairs:
            ok = _match_field(fname, pred, truth)
            field_totals[fname] += 1
            field_hits[fname] += int(ok)
            hits += int(ok)
        s = slice_stats["free_ocr_real_pdf"]
        s["docs"] += 1
        s["field_hits"] += hits
        s["field_total"] += len(pairs)
        s["gated_review_or_reject"] += int(decision.status != "posted")
        corpora_summary["free_ocr_api_pdf"] = {
            "documents": 1,
            "field_exact_match": round(hits / len(pairs), 4),
            "gate_status": decision.status,
        }

    # ------------------------------------------------------------------
    # 3. katanaml-org/invoices-donut-data-v1 (MIT, test=26 real VLM payloads)
    # ------------------------------------------------------------------
    kat_path = cache_dir / "katanaml_test_26.json"
    if not kat_path.exists() and use_offline_fixtures_fallback:
        kat_path = fixtures_dir / "katanaml_sample_5.json"
    if kat_path.exists():
        kat_records = json.loads(kat_path.read_text(encoding="utf-8"))
        k_hits = 0
        k_total = 0
        k_anomalies_caught = 0
        k_clean_over_reviewed = 0
        for rec in kat_records:
            inv = normalize_katanaml_payload(rec, source_id=rec["id"])
            decision = decide_gate(inv)
            gt_parse = rec.get("gt_parse", {})
            header = gt_parse.get("header", {})
            summary = gt_parse.get("summary", {})

            pairs = [
                ("vendor", inv.vendor_name, header.get("seller")),
                ("tax_id", inv.vendor_tax_id, header.get("seller_tax_id")),
                ("invoice_no", inv.invoice_no, header.get("invoice_no")),
                ("date", inv.invoice_date, _norm_us_date(header.get("invoice_date"))),
                ("base", inv.base_total, summary.get("total_net_worth")),
                ("tax_amount", inv.vat_total, summary.get("total_vat")),
                ("total", inv.total_amount, summary.get("total_gross_worth")),
            ]
            doc_hits = 0
            for fname, pred, truth in pairs:
                ok = _match_field(fname, pred, truth)
                field_totals[fname] += 1
                field_hits[fname] += int(ok)
                k_total += 1
                k_hits += int(ok)
                doc_hits += int(ok)

            # Independently verify whether this real record has genuine ground-truth arithmetic corruption
            # (e.g. katanaml_test_013 where net+vat != gross by 1,422,000.00), without trusting decision.fiscal
            has_real_arith_error = False
            try:
                gt_net = quantize_cents(parse_money_str(str(summary["total_net_worth"])))
                gt_vat = quantize_cents(parse_money_str(str(summary["total_vat"])))
                gt_gross = quantize_cents(parse_money_str(str(summary["total_gross_worth"])))
                has_real_arith_error = abs((gt_net + gt_vat) - gt_gross) > Decimal("0.02")
            except (KeyError, ValueError):
                has_real_arith_error = False
            if has_real_arith_error:
                expected_traps_total += 1
                if decision.status != "posted":
                    traps_caught += 1
                    k_anomalies_caught += 1
                else:
                    false_auto_posts += 1
            else:
                clean_docs_total += 1
                if decision.status != "posted":
                    over_reviewed_clean_docs += 1
                    k_clean_over_reviewed += 1

            s = slice_stats["katanaml_schema_drift"]
            s["docs"] += 1
            s["field_hits"] += doc_hits
            s["field_total"] += len(pairs)
            s["gated_review_or_reject"] += int(decision.status != "posted")

        corpora_summary["katanaml_test"] = {
            "documents": len(kat_records),
            "field_exact_match": round(k_hits / k_total, 4) if k_total else 0.0,
            "real_arithmetic_anomalies_caught": k_anomalies_caught,
            "clean_over_reviewed": k_clean_over_reviewed,
        }

    # ------------------------------------------------------------------
    # 4. jsdnrs/ICDAR2019-SROIE (CC-BY-4.0, 50 real scanned OCR receipts)
    # ------------------------------------------------------------------
    sroie_path = cache_dir / "sroie_test_50.json"
    if not sroie_path.exists() and use_offline_fixtures_fallback:
        sroie_path = fixtures_dir / "sroie_sample_5.json"
    if sroie_path.exists():
        sroie_records = json.loads(sroie_path.read_text(encoding="utf-8"))
        sr_hits = 0
        sr_total = 0
        sr_field_hits: dict[str, int] = defaultdict(int)
        sr_field_totals: dict[str, int] = defaultdict(int)

        for rec in sroie_records:
            inv = extract_sroie_record(rec, source_id=rec.get("id") or rec.get("key"))
            decision = decide_gate(inv)
            ent = rec.get("entities") or {}

            pairs = [
                ("vendor", inv.vendor_name, ent.get("company")),
                ("date", inv.invoice_date or inv.raw_date_str, ent.get("date")),
                ("total", inv.total_amount, ent.get("total")),
            ]
            doc_hits = 0
            doc_wrong = False
            for fname, pred, truth in pairs:
                ok = _match_field(fname, pred, truth, vendor_substring_ok=True)
                field_totals[fname] += 1
                field_hits[fname] += int(ok)
                sr_field_totals[fname] += 1
                sr_field_hits[fname] += int(ok)
                sr_total += 1
                sr_hits += int(ok)
                doc_hits += int(ok)
                if not ok:
                    doc_wrong = True

            if doc_wrong:
                wrong_reads_total += 1
                if decision.status != "posted":
                    wrong_reads_caught += 1

            s = slice_stats["sroie_real_ocr"]
            s["docs"] += 1
            s["field_hits"] += doc_hits
            s["field_total"] += len(pairs)
            s["gated_review_or_reject"] += int(decision.status != "posted")

        corpora_summary["sroie_real_ocr"] = {
            "documents": len(sroie_records),
            "field_exact_match": round(sr_hits / sr_total, 4) if sr_total else 0.0,
            "per_field": {
                k: {
                    "hits": sr_field_hits[k],
                    "total": sr_field_totals[k],
                    "accuracy": round(sr_field_hits[k] / sr_field_totals[k], 4)
                    if sr_field_totals[k]
                    else 0.0,
                }
                for k in ("vendor", "date", "total")
            },
        }

    # Global per-field and micro-F1 (on exact-match extraction over fixed target slots, micro-F1 == micro-accuracy)
    total_hits = sum(field_hits.values())
    total_slots = sum(field_totals.values())
    micro_f1 = round(total_hits / total_slots, 4) if total_slots else 0.0

    per_field = {
        fname: {
            "hits": field_hits[fname],
            "total": field_totals[fname],
            "exact_match": round(field_hits[fname] / field_totals[fname], 4)
            if field_totals[fname]
            else 0.0,
        }
        for fname in ("vendor", "tax_id", "invoice_no", "date", "base", "tax_amount", "total")
        if field_totals[fname] > 0
    }

    slices_out = {
        tag: {
            "docs": st["docs"],
            "field_accuracy": round(st["field_hits"] / st["field_total"], 4)
            if st["field_total"]
            else 0.0,
            "review_or_reject_rate": round(st["gated_review_or_reject"] / st["docs"], 4)
            if st["docs"]
            else 0.0,
        }
        for tag, st in sorted(slice_stats.items())
    }

    over_review_rate = (
        round(over_reviewed_clean_docs / clean_docs_total, 4) if clean_docs_total else 0.0
    )

    return {
        "micro_f1": micro_f1,
        "total_field_hits": total_hits,
        "total_field_slots": total_slots,
        "per_field": per_field,
        "guardrails": {
            "expected_financial_traps": expected_traps_total,
            "traps_caught": traps_caught,
            "false_auto_posts": false_auto_posts,
            "clean_docs_evaluated": clean_docs_total,
            "over_reviewed_clean_docs": over_reviewed_clean_docs,
            "over_review_rate": over_review_rate,
            "wrong_reads_total": wrong_reads_total,
            "wrong_reads_caught": wrong_reads_caught,
            "note": (
                "En recibos SROIE sin desglose de IVA impreso no existe ecuacion aritmetica "
                "interna para atrapar errores de OCR en nombre de comercio o total unico; "
                "por eso wrong_reads_caught se reporta honestamente sin maquillar."
            ),
        },
        "corpora": corpora_summary,
        "slices": slices_out,
    }
