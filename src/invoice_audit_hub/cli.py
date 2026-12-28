"""CLI entrypoint for invoice-audit-hub (run, eval, compare-naive, selftest, triage, serve)."""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import uvicorn

from invoice_audit_hub.api.app import create_app
from invoice_audit_hub.bench.compare import run_naive_vs_verified
from invoice_audit_hub.bench.selftest import run_selftest
from invoice_audit_hub.config import AppConfig
from invoice_audit_hub.erp.mock_erp import MockERPClient
from invoice_audit_hub.eval.harness import run_evaluation
from invoice_audit_hub.extractors.router import ingest_source
from invoice_audit_hub.guardrails.gating import decide_gate
from invoice_audit_hub.hitl.triage import analyze_human_corrections
from invoice_audit_hub.reporting.exporter import export_audit_excel, format_compare_markdown
from invoice_audit_hub.storage.sqlite_ledger import SQLiteLedger


def _find_project_root() -> Path:
    cwd = Path.cwd()
    if (cwd / "pyproject.toml").exists() and (cwd / "src" / "invoice_audit_hub").exists():
        return cwd
    # Fallback relative to installed/src file location
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "pyproject.toml").exists():
        return candidate
    return cwd


def _load_po_registry(input_dir: Path) -> dict[str, Decimal]:
    po_file = input_dir / "po_registry.json"
    if not po_file.exists():
        return {}
    raw = json.loads(po_file.read_text(encoding="utf-8"))
    return {str(k): Decimal(str(v)) for k, v in raw.items()}


def _collect_run_items(input_path: Path) -> list[tuple[str, Path | dict[str, Any]]]:
    """Collect PDF/JSON files (expanding JSON list datasets cleanly) from a file or directory."""
    if input_path.is_dir():
        candidates = sorted(
            [p for p in input_path.iterdir() if p.is_file() and p.suffix.lower() in (".pdf", ".json")]
        )
        # Skip benchmark metadata files when scanning a traps directory
        candidates = [
            p for p in candidates if p.name not in ("ground_truth.json", "po_registry.json", "manifest.json")
        ]
    else:
        candidates = [input_path]

    items: list[tuple[str, Path | dict[str, Any]]] = []
    for fpath in candidates:
        if fpath.suffix.lower() == ".json":
            raw = json.loads(fpath.read_text(encoding="utf-8"), parse_float=Decimal)
            if isinstance(raw, list):
                for idx, rec in enumerate(raw):
                    if isinstance(rec, dict):
                        sid = str(rec.get("id") or rec.get("key") or rec.get("source_id") or f"{fpath.stem}_{idx:03d}")
                        items.append((sid, rec))
            elif isinstance(raw, dict):
                items.append((fpath.stem, raw))
        else:
            items.append((fpath.stem, fpath))
    return items


def _cmd_run(args: argparse.Namespace) -> int:
    input_path = Path(args.input)
    if not input_path.exists():
        print(f"Ruta de entrada no encontrada: {input_path}", file=sys.stderr)
        return 1

    items = _collect_run_items(input_path)
    if not items:
        print(f"No se encontraron archivos PDF/JSON procesables en {input_path}", file=sys.stderr)
        return 1

    db_path = Path(args.db)
    xlsx_path = Path(args.xlsx) if args.xlsx else None
    json_path = Path(args.json_out) if args.json_out else None

    if args.reset_db:
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{db_path}{suffix}")
            if target.exists():
                target.unlink()

    ledger = SQLiteLedger(db_path)
    erp = MockERPClient()
    po_lookup = _load_po_registry(input_path) if input_path.is_dir() else {}

    processed: list[dict[str, Any]] = []
    for sid, item in items:
        inv = ingest_source(item, source_id=sid, po_lookup=po_lookup)
        decision = decide_gate(inv, existing_records=ledger.list_existing_records())
        rec, created = ledger.record_invoice(inv, decision)
        if created and decision.status == "posted":
            rec = ledger.post_to_erp_safe(rec["invoice_id"], erp)
        processed.append(
            {
                "source_id": inv.source_id,
                "invoice_id": rec["invoice_id"],
                "gate_status": rec["gate_status"],
                "erp_status": rec["erp_status"],
                "erp_doc_id": rec["erp_doc_id"],
                "total_amount": rec["total_amount"],
                "guardrails_fired": decision.guardrails_fired,
            }
        )

    all_invoices = ledger.list_invoices()
    triage_results = analyze_human_corrections(ledger.get_human_corrections())

    if xlsx_path:
        export_audit_excel(
            invoices=all_invoices,
            triage_results=triage_results,
            output_path=xlsx_path,
        )

    if json_path:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(processed, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    posted_n = sum(1 for x in processed if x["gate_status"] == "posted")
    review_n = sum(1 for x in processed if x["gate_status"] == "pending_review")
    rej_n = sum(1 for x in processed if x["gate_status"] == "rejected")

    print(f"Lote procesado ({len(processed)} documentos) -> SQLite: {db_path}")
    print(f"  posted={posted_n} | pending_review={review_n} | rejected={rej_n} | ERP entries={len(erp.entries)}")
    for item in processed:
        guards = ",".join(item["guardrails_fired"]) or "-"
        print(
            f"  - {item['source_id']:38s} | {item['gate_status']:14s} | "
            f"{item['erp_status']:14s} | total={str(item['total_amount'] or 'N/A'):>8s} | {guards}"
        )
    if xlsx_path:
        print(f"Excel generado (6 hojas): {xlsx_path}")

    ledger.close()
    return 0


def _cmd_eval(args: argparse.Namespace) -> int:
    root = _find_project_root()
    report = run_evaluation(project_root=root)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print(
        f"EVAL COMPLETO | micro-F1={report['micro_f1']:.4f} "
        f"({report['total_field_hits']}/{report['total_field_slots']} campos)"
    )
    print("Por campo:")
    for fname, st in report["per_field"].items():
        print(f"  - {fname:12s}: {st['hits']:3d}/{st['total']:3d} ({st['exact_match']*100:5.1f}%)")
    g = report["guardrails"]
    print(
        f"Guardrails: traps_caught={g['traps_caught']}/{g['expected_financial_traps']} | "
        f"false_auto_posts={g['false_auto_posts']} | "
        f"over_review_rate={g['over_review_rate']*100:.1f}% ({g['over_reviewed_clean_docs']}/{g['clean_docs_evaluated']})"
    )
    if args.out:
        print(f"JSON guardado en: {args.out}")
    return 0 if g["false_auto_posts"] == 0 else 1


def _cmd_compare_naive(args: argparse.Namespace) -> int:
    root = _find_project_root()
    report = run_naive_vs_verified(project_root=root)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print("Control facturas limpias (ES-01, ES-02):")
    for c in report["clean_sanity_control"]:
        print(f"  - {c['file']}: naive_ok={c['naive_ok']} | verified_ok={c['verified_ok']}")
    print()
    print(format_compare_markdown(report))
    if args.out:
        print(f"\nJSON guardado en: {args.out}")
    return 0 if report["summary"]["verified_passes"] == report["summary"]["total_failure_scenarios"] else 1


def _cmd_selftest(args: argparse.Namespace) -> int:
    root = _find_project_root()
    report = run_selftest(project_root=root)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print(
        f"SELFTEST MUTACION | baseline_leaks={report['baseline_leaks_all_on']} | "
        f"mutants_killed={report['mutants_killed']}/{report['invariants_tested']} | "
        f"passed={report['passed']}"
    )
    for m in report["mutations"]:
        tag = "PASS" if m["killed_mutant"] else "FAIL"
        print(f"  [{tag}] {m['invariant']:40s} -> fugas al apagarla: {m['leaks_when_disabled']}")
    return 0 if report["passed"] else 1


def _seed_demo_corrections(ledger: SQLiteLedger) -> int:
    """Seed realistic accountant reviews over existing pending_review invoices for HITL triage demo."""
    invoices = ledger.list_invoices()
    if not invoices:
        return 0
    # Use available invoice IDs (repeating review logs on pending/existing items for realistic field sample)
    target_ids = [r["invoice_id"] for r in invoices[:6]]
    demo_rows: list[tuple[str, dict[str, tuple[str | None, str | None]]]] = [
        # 5/6 corrections on vendor_tax_id (83.3% -> SystematicError!)
        # 1/6 corrections on total_amount (16.7% -> HealthyField)
        # 3 reviews on po_number (<5 -> InsufficientData)
        (
            target_ids[0],
            {
                "vendor_tax_id": ("B1034565O", "B10345650"),
                "total_amount": ("363.00", "363.00"),
                "po_number": ("", "PO-2026-08"),
            },
        ),
        (
            target_ids[1 % len(target_ids)],
            {
                "vendor_tax_id": ("A2801S568", "A28015568"),
                "total_amount": ("243.00", "242.00"),
                "po_number": ("PO-440", "PO-440"),
            },
        ),
        (
            target_ids[2 % len(target_ids)],
            {
                "vendor_tax_id": ("B1234567O", "B12345674"),
                "total_amount": ("484.00", "484.00"),
                "po_number": ("PO-2026-12", "PO-2026-12"),
            },
        ),
        (
            target_ids[3 % len(target_ids)],
            {
                "vendor_tax_id": ("123456782", "12345678Z"),
                "total_amount": ("576.00", "576.00"),
            },
        ),
        (
            target_ids[4 % len(target_ids)],
            {
                "vendor_tax_id": ("B10345650", "B10345650"),
                "total_amount": ("605.00", "605.00"),
            },
        ),
        (
            target_ids[5 % len(target_ids)],
            {
                "vendor_tax_id": ("B8O123456", "B80123456"),
                "total_amount": ("302.50", "302.50"),
            },
        ),
    ]
    count = 0
    for inv_id, fields in demo_rows:
        ledger.record_human_review(
            invoice_id=inv_id,
            field_reviews=fields,
            decision="pending",
            reviewer="contable_demo",
        )
        count += len(fields)
    return count


def _cmd_triage(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    ledger = SQLiteLedger(db_path)

    if args.seed_demo:
        seeded = _seed_demo_corrections(ledger)
        print(f"Sembradas {seeded} observaciones HITL de demostracion en {db_path}.")

    rows = ledger.get_human_corrections()
    results = analyze_human_corrections(
        rows,
        systematic_threshold=args.threshold,
        min_reviews=args.min_reviews,
    )

    if not results:
        print(
            f"Sin correcciones humanas registradas en {db_path}. "
            "Use POST /v1/review-queue/{invoice_id}/resolve o ejecute "
            "'invoice-audit triage --seed-demo'."
        )
        ledger.close()
        return 0

    print(f"TRIAGE HITL ({len(rows)} observaciones en {db_path}):")
    for r in results:
        print(
            f"  - [{r.classification:16s}] {r.field_name:16s} | "
            f"{r.corrections}/{r.total_reviews} ({r.correction_rate*100:5.1f}%) -> {r.recommended_action}"
        )

    if args.xlsx:
        export_audit_excel(
            invoices=ledger.list_invoices(),
            triage_results=results,
            output_path=Path(args.xlsx),
        )
        print(f"Hoja Triage_HITL actualizada en Excel: {args.xlsx}")

    ledger.close()
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg = AppConfig()
    app = create_app(config=cfg)
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="invoice-audit",
        description="Auditoria deterministica de facturas PDF/OCR + motor fiscal Espana + FastAPI idempotente.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Procesar lote de PDFs/JSON a SQLite, Excel (.xlsx) y JSON.")
    p_run.add_argument("--input", required=True, help="Archivo o directorio de facturas PDF.")
    p_run.add_argument("--db", default="outputs/ledger.sqlite", help="Ruta SQLite ledger.")
    p_run.add_argument("--xlsx", default="outputs/auditoria_facturas.xlsx", help="Ruta salida Excel.")
    p_run.add_argument("--json-out", default="", help="Ruta opcional resumen JSON.")
    p_run.add_argument("--reset-db", action="store_true", help="Reiniciar SQLite antes de ejecutar el lote.")
    p_run.set_defaults(func=_cmd_run)

    p_eval = sub.add_parser("eval", help="Ejecutar evaluacion medida (SROIE + katanaml + PDFs Espana + free-ocr).")
    p_eval.add_argument("--out", default="", help="Guardar metricas JSON en esta ruta.")
    p_eval.set_defaults(func=_cmd_eval)

    p_cmp = sub.add_parser("compare-naive", help="Comparar script ingenuo vs sistema verificado (15 escenarios).")
    p_cmp.add_argument("--out", default="", help="Guardar comparativa JSON en esta ruta.")
    p_cmp.set_defaults(func=_cmd_compare_naive)

    p_self = sub.add_parser("selftest", help="Mutacion de invariantes: apaga cada regla y exige fugas > 0.")
    p_self.add_argument("--out", default="", help="Guardar reporte JSON en esta ruta.")
    p_self.set_defaults(func=_cmd_selftest)

    p_tri = sub.add_parser("triage", help="Analizar correcciones humanas por campo (>=60%% -> SystematicError).")
    p_tri.add_argument("--db", default="outputs/ledger.sqlite", help="Ruta SQLite ledger.")
    p_tri.add_argument("--threshold", type=float, default=0.60, help="Umbral de error sistematico.")
    p_tri.add_argument("--min-reviews", type=int, default=5, help="Minimo de revisiones por campo.")
    p_tri.add_argument("--seed-demo", action="store_true", help="Sembrar revisiones demo sobre el ledger.")
    p_tri.add_argument("--xlsx", default="", help="Re-exportar Excel con la hoja Triage_HITL actualizada.")
    p_tri.set_defaults(func=_cmd_triage)

    p_srv = sub.add_parser("serve", help="Iniciar API FastAPI idempotente local.")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8000)
    p_srv.set_defaults(func=_cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    code = args.func(args)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
