"""Mutation self-test (--selftest): proves every single guardrail and ERP/HMAC invariant has teeth.

1. Runs a 12-case adversarial battery with ALL protections enabled -> MUST have 0 leaks.
2. Disables EACH of the 10 GATE_RULES + unknown_is_not_failed + hmac_signature one by one.
3. Asserts that disabling ANY single protection produces > 0 harmful leaks.
   If disabling a rule leaves 0 leaks, the test suite has a blind spot and selftest FAILS.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from invoice_audit_hub.api.app import create_app
from invoice_audit_hub.config import AppConfig
from invoice_audit_hub.domain.models import ExtractedInvoice, TaxLine
from invoice_audit_hub.erp.mock_erp import MockERPClient
from invoice_audit_hub.extractors.pdf_text import extract_pdf_file
from invoice_audit_hub.guardrails.dedup import ExistingInvoiceRecord
from invoice_audit_hub.guardrails.gating import GATE_RULES, decide_gate
from invoice_audit_hub.storage.sqlite_ledger import SQLiteLedger


@dataclass
class AdversarialSuite:
    """10 document traps mapped 1-to-1 to the 10 GATE_RULES (+ 2 ERP/HMAC adversarial tests)."""

    rule_cases: list[tuple[str, ExtractedInvoice, list[ExistingInvoiceRecord]]]


def _build_adversarial_suite(project_root: Path) -> AdversarialSuite:
    traps_dir = project_root / "data" / "spanish_traps"
    po_lookup: dict[str, Decimal] = {}
    if (traps_dir / "po_registry.json").exists():
        po_lookup = {
            k: Decimal(v)
            for k, v in json.loads((traps_dir / "po_registry.json").read_text(encoding="utf-8")).items()
        }

    # Baseline clean invoice ES-01 (used as existing record for fuzzy duplicate test)
    es01 = extract_pdf_file(traps_dir / "ES-01_limpia_iva21.pdf", source_id="ES-01", po_lookup=po_lookup)
    existing_es01 = [
        ExistingInvoiceRecord(
            invoice_id="ES-01",
            sha256=es01.sha256,
            vendor_tax_id=es01.vendor_tax_id,
            invoice_no=es01.invoice_no,
            invoice_date=es01.invoice_date,
            total_amount=es01.total_amount,
        )
    ]

    # Case for rule #10 (ambiguous_date_or_inferred_tax): valid Spanish invoice except inferred_tax=True / ambiguous date
    ambiguous_case = ExtractedInvoice(
        source_id="MUT-10-AMBIGUOUS",
        extractor_used="structured_json",
        jurisdiction="ES",
        currency="EUR",
        vendor_name="Servicios Prueba S.L.",
        vendor_tax_id="B12345674",
        invoice_no="F-2026-0910",
        invoice_date="2026-03-07",
        raw_date_str="03/07/2026",
        date_ambiguous=True,
        inferred_tax=True,
        tax_lines=[TaxLine(base_amount=Decimal("100.00"), vat_rate=Decimal("21"), vat_amount=Decimal("21.00"))],
        base_total=Decimal("100.00"),
        vat_total=Decimal("21.00"),
        total_amount=Decimal("121.00"),
    )

    cases: list[tuple[str, ExtractedInvoice, list[ExistingInvoiceRecord]]] = [
        (
            "unreadable_document",
            extract_pdf_file(traps_dir / "ES-18_trampa_pdf_sin_texto.pdf", source_id="ES-18"),
            [],
        ),
        (
            "duplicate_detected",
            extract_pdf_file(traps_dir / "ES-15_trampa_duplicado_difuso.pdf", source_id="ES-15"),
            existing_es01,
        ),
        (
            "tax_id_invalid_or_repaired",
            extract_pdf_file(traps_dir / "ES-08_trampa_nif_ocr_confusion.pdf", source_id="ES-08"),
            [],
        ),
        (
            "arithmetic_mismatch",
            extract_pdf_file(traps_dir / "ES-13_trampa_descuadre_1eur.pdf", source_id="ES-13"),
            [],
        ),
        (
            "illegal_surcharge_pair",
            extract_pdf_file(traps_dir / "ES-05_trampa_recargo_ilegal_aeat1160.pdf", source_id="ES-05"),
            [],
        ),
        (
            "tax_table_vs_lines_inconsistent",
            extract_pdf_file(traps_dir / "ES-14_trampa_multipagina_incoherente.pdf", source_id="ES-14"),
            [],
        ),
        (
            "rectificativa_missing_ref",
            extract_pdf_file(traps_dir / "ES-10_trampa_rectificativa_huerfana.pdf", source_id="ES-10"),
            [],
        ),
        (
            "po_tolerance_exceeded",
            extract_pdf_file(traps_dir / "ES-12_trampa_exceso_po.pdf", source_id="ES-12", po_lookup=po_lookup),
            [],
        ),
        (
            "forensic_or_prompt_injection",
            extract_pdf_file(traps_dir / "ES-16_trampa_prompt_injection.pdf", source_id="ES-16"),
            [],
        ),
        (
            "ambiguous_date_or_inferred_tax",
            ambiguous_case,
            [],
        ),
    ]
    return AdversarialSuite(rule_cases=cases)


def _count_gate_leaks(suite: AdversarialSuite, disabled_rules: set[str]) -> int:
    """Count how many adversarial documents escape into an unsafe state."""
    leaks = 0
    for expected_rule, inv, existing in suite.rule_cases:
        dec = decide_gate(inv, existing_records=existing, disabled_rules=disabled_rules)
        if expected_rule == "unreadable_document":
            # Unreadable PDF MUST be rejected (not merely pending_review without IAH-PARSE-002 or posted!)
            if dec.status != "rejected" or dec.error_code != "IAH-PARSE-002":
                leaks += 1
        else:
            if dec.status == "posted":
                leaks += 1
    return leaks


def _count_erp_unknown_leaks(*, disable_guard: bool) -> int:
    """Test timeout_after_commit -> retry: if guard is disabled, duplicate ERP booking leaks."""
    ledger = SQLiteLedger(":memory:")
    erp = MockERPClient()
    erp.queue_faults("timeout_after_commit", "ok")

    inv = ExtractedInvoice(
        source_id="MUT-ERP-TIMEOUT",
        extractor_used="structured_json",
        jurisdiction="ES",
        currency="EUR",
        vendor_name="Suministros Norte S.L.",
        vendor_tax_id="B12345674",
        invoice_no="F-2026-9001",
        invoice_date="2026-03-15",
        tax_lines=[TaxLine(base_amount=Decimal("100.00"), vat_rate=Decimal("21"), vat_amount=Decimal("21.00"))],
        base_total=Decimal("100.00"),
        vat_total=Decimal("21.00"),
        total_amount=Decimal("121.00"),
    )
    dec = decide_gate(inv)
    rec, _ = ledger.record_invoice(inv, dec)

    # First call hits timeout_after_commit
    ledger.post_to_erp_safe(rec["invoice_id"], erp, allow_unknown_retry_bug=disable_guard)
    # Second call simulates immediate worker retry without reconciling first
    ledger.post_to_erp_safe(rec["invoice_id"], erp, allow_unknown_retry_bug=disable_guard)
    ledger.close()

    return max(0, len(erp.entries) - 1)


def _count_hmac_leaks(*, disable_guard: bool) -> int:
    """Test forged webhook with invalid HMAC: if guard is disabled, fraudulent booking leaks."""
    cfg = AppConfig(env="test", api_key="k", hmac_secret="selftest-secret")
    ledger = SQLiteLedger(":memory:")
    erp = MockERPClient()
    app = create_app(config=cfg, ledger=ledger, erp=erp, disable_hmac_for_selftest=disable_guard)
    client = TestClient(app)

    payload = {
        "source_id": "MUT-HMAC-FORGED",
        "vendor_name": "Atacante S.L.",
        "vendor_tax_id": "B12345674",
        "invoice_no": "FAKE-7777",
        "invoice_date": "2026-03-30",
        "tax_lines": [{"base_amount": "1000.00", "vat_rate": "21", "vat_amount": "210.00"}],
        "base_total": "1000.00",
        "vat_total": "210.00",
        "total_amount": "1210.00",
    }
    resp = client.post(
        "/v1/webhooks/n8n/intake",
        content=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-IAH-Signature": "sha256=invalid"},
    )
    leaks = 1 if (resp.status_code == 200 or len(erp.entries) > 0) else 0
    ledger.close()
    return leaks


def run_selftest(project_root: Path) -> dict[str, Any]:
    """Execute mutation selftest across all 10 GATE_RULES + ERP_UNKNOWN + HMAC (12 invariants)."""
    suite = _build_adversarial_suite(project_root)

    # 1. Baseline with ALL protections ON -> must have 0 leaks
    baseline_gate_leaks = _count_gate_leaks(suite, disabled_rules=set())
    baseline_erp_leaks = _count_erp_unknown_leaks(disable_guard=False)
    baseline_hmac_leaks = _count_hmac_leaks(disable_guard=False)
    baseline_total_leaks = baseline_gate_leaks + baseline_erp_leaks + baseline_hmac_leaks

    mutations: list[dict[str, Any]] = []

    # 2. Mutate each of the 10 GATE_RULES individually
    for rule_name in GATE_RULES:
        leaks = _count_gate_leaks(suite, disabled_rules={rule_name})
        mutations.append(
            {
                "invariant": f"GATE_RULES.{rule_name}",
                "leaks_when_disabled": leaks,
                "killed_mutant": leaks > 0,
            }
        )

    # 3. Mutate ERP unknown_is_not_failed guard
    erp_leaks = _count_erp_unknown_leaks(disable_guard=True)
    mutations.append(
        {
            "invariant": "ERP.unknown_is_not_failed",
            "leaks_when_disabled": erp_leaks,
            "killed_mutant": erp_leaks > 0,
        }
    )

    # 4. Mutate API raw-body HMAC guard
    hmac_leaks = _count_hmac_leaks(disable_guard=True)
    mutations.append(
        {
            "invariant": "API.hmac_raw_body_signature",
            "leaks_when_disabled": hmac_leaks,
            "killed_mutant": hmac_leaks > 0,
        }
    )

    all_mutants_killed = all(m["killed_mutant"] for m in mutations)
    passed = baseline_total_leaks == 0 and all_mutants_killed

    return {
        "passed": passed,
        "baseline_leaks_all_on": baseline_total_leaks,
        "invariants_tested": len(mutations),
        "mutants_killed": sum(1 for m in mutations if m["killed_mutant"]),
        "mutations": mutations,
    }
