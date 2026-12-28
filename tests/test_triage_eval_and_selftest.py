"""End-to-end tests for HITL triage, measured eval, Naive vs Verified benchmark, --selftest, and Excel export."""

from __future__ import annotations

from pathlib import Path

from openpyxl import load_workbook

from invoice_audit_hub.bench.compare import run_naive_vs_verified
from invoice_audit_hub.bench.selftest import run_selftest
from invoice_audit_hub.eval.harness import run_evaluation
from invoice_audit_hub.extractors.router import ingest_source
from invoice_audit_hub.guardrails.gating import decide_gate
from invoice_audit_hub.hitl.triage import analyze_human_corrections
from invoice_audit_hub.reporting.exporter import export_audit_excel
from invoice_audit_hub.storage.sqlite_ledger import SQLiteLedger

ROOT_DIR = Path(__file__).resolve().parents[1]


def test_hitl_triage_classifies_systematic_healthy_and_insufficient() -> None:
    rows = [
        # 4/5 changed -> 80% -> SystematicError
        *[{"field_name": "vendor_tax_id", "was_changed": 1} for _ in range(4)],
        {"field_name": "vendor_tax_id", "was_changed": 0},
        # 1/5 changed -> 20% -> HealthyField
        {"field_name": "total_amount", "was_changed": 1},
        *[{"field_name": "total_amount", "was_changed": 0} for _ in range(4)],
        # 3/3 changed but n < 5 -> InsufficientData
        *[{"field_name": "po_number", "was_changed": 1} for _ in range(3)],
    ]
    res = {r.field_name: r for r in analyze_human_corrections(rows, systematic_threshold=0.60, min_reviews=5)}
    assert res["vendor_tax_id"].classification == "SystematicError"
    assert res["total_amount"].classification == "HealthyField"
    assert res["po_number"].classification == "InsufficientData"


def test_selftest_mutation_kills_all_12_mutants_with_zero_baseline_leaks() -> None:
    report = run_selftest(ROOT_DIR)
    assert report["baseline_leaks_all_on"] == 0
    assert report["invariants_tested"] == 12
    assert report["mutants_killed"] == 12
    assert report["passed"] is True


def test_compare_naive_vs_verified_all_15_scenarios() -> None:
    report = run_naive_vs_verified(ROOT_DIR)
    assert all(c["naive_ok"] and c["verified_ok"] for c in report["clean_sanity_control"])
    summary = report["summary"]
    assert summary["total_failure_scenarios"] == 15
    assert summary["naive_failures"] == 15
    assert summary["verified_passes"] == 15


def test_eval_harness_has_zero_false_auto_posts() -> None:
    report = run_evaluation(project_root=ROOT_DIR, use_offline_fixtures_fallback=True)
    assert report["guardrails"]["false_auto_posts"] == 0
    assert report["micro_f1"] >= 0.90


def test_excel_exporter_writes_6_clean_sheets(tmp_path: Path) -> None:
    ledger = SQLiteLedger(tmp_path / "test.sqlite")
    traps_dir = ROOT_DIR / "data" / "spanish_traps"
    for fname in (
        "ES-01_limpia_iva21.pdf",
        "ES-05_trampa_recargo_ilegal_aeat1160.pdf",
        "ES-18_trampa_pdf_sin_texto.pdf",
    ):
        inv = ingest_source(traps_dir / fname, source_id=fname)
        dec = decide_gate(inv, existing_records=ledger.list_existing_records())
        ledger.record_invoice(inv, dec)

    xlsx_out = tmp_path / "audit.xlsx"
    triage = analyze_human_corrections([{"field_name": "vendor_tax_id", "was_changed": 1}] * 5)
    export_audit_excel(invoices=ledger.list_invoices(), triage_results=triage, output_path=xlsx_out)
    ledger.close()

    wb = load_workbook(xlsx_out)
    assert wb.sheetnames == [
        "Resumen",
        "Contabilizadas",
        "Cola_Revision",
        "Rechazadas",
        "Desglose_Fiscal_AEAT",
        "Triage_HITL",
    ]
    assert wb["Contabilizadas"].max_row == 2
    assert wb["Cola_Revision"].max_row == 2
    assert wb["Rechazadas"].max_row == 2
    assert wb["Triage_HITL"].max_row == 2
