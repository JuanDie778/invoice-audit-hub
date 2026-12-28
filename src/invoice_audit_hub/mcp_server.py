"""Optional read/audit-only MCP server (Phase 6).

Exposes 3 strictly read-only inspection tools via FastMCP:
1. audit_invoice_pdf: dry-run extraction + Spanish fiscal audit + GATE_RULES (zero DB/ERP writes).
2. inspect_review_queue: read pending_review invoices from a SQLite ledger.
3. get_systematic_error_triage: run HITL field-level triage over recorded human corrections.

BY DESIGN: No MCP tool can approve invoices, mutate ledger states, or post entries to an ERP.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

try:
    # mcp >= 2.0 renamed FastMCP -> MCPServer
    from mcp.server.mcpserver import MCPServer as _MCPServerClass
except ImportError:
    # mcp 1.x compatibility
    from mcp.server.fastmcp import FastMCP as _MCPServerClass  # type: ignore[no-redef]

from invoice_audit_hub.domain.money import parse_money_str
from invoice_audit_hub.extractors.pdf_text import extract_pdf_file
from invoice_audit_hub.guardrails.gating import decide_gate
from invoice_audit_hub.hitl.triage import analyze_human_corrections
from invoice_audit_hub.storage.sqlite_ledger import SQLiteLedger

mcp = _MCPServerClass("invoice-audit-hub-readonly")


def list_registered_tool_names() -> set[str]:
    """Return registered MCP tool names across both mcp 1.x (FastMCP) and mcp 2.x (MCPServer)."""
    tools = asyncio.run(mcp.list_tools())
    return {t.name for t in tools}


@mcp.tool()
def audit_invoice_pdf(pdf_path: str, po_expected_total: str | None = None) -> dict[str, Any]:
    """Audit a local invoice PDF deterministically (read-only dry-run; never posts to ERP)."""
    path = Path(pdf_path)
    if not path.exists() or not path.is_file():
        return {"error": f"Archivo no encontrado: {pdf_path}"}

    inv = extract_pdf_file(path, source_id=path.stem)
    if po_expected_total:
        inv = inv.model_copy(update={"po_expected_total": parse_money_str(po_expected_total)})

    decision = decide_gate(inv)
    return {
        "read_only": True,
        "source_id": inv.source_id,
        "vendor_name": inv.vendor_name,
        "vendor_tax_id": inv.vendor_tax_id,
        "invoice_no": inv.invoice_no,
        "invoice_date": inv.invoice_date,
        "currency": inv.currency,
        "base_total": str(inv.base_total) if inv.base_total is not None else None,
        "vat_total": str(inv.vat_total) if inv.vat_total is not None else None,
        "surcharge_total": str(inv.surcharge_total),
        "irpf_amount": str(inv.irpf_amount),
        "total_amount": str(inv.total_amount) if inv.total_amount is not None else None,
        "gate_status": decision.status,
        "guardrails_fired": decision.guardrails_fired,
        "reasons": decision.reasons,
        "forensic_flags": inv.forensics.flags,
        "error_code": decision.error_code,
        "hint": decision.hint,
    }


@mcp.tool()
def inspect_review_queue(db_path: str = "outputs/ledger.sqlite") -> dict[str, Any]:
    """Read invoices currently held in pending_review from the SQLite ledger (read-only)."""
    path = Path(db_path)
    if not path.exists():
        return {"count": 0, "items": [], "note": f"Ledger SQLite no encontrado en {db_path}"}

    ledger = SQLiteLedger(path)
    try:
        rows = ledger.list_invoices(gate_status="pending_review")
        items = [
            {
                "invoice_id": r["invoice_id"],
                "source_id": r["source_id"],
                "vendor_name": r["vendor_name"],
                "vendor_tax_id": r["vendor_tax_id"],
                "invoice_no": r["invoice_no"],
                "total_amount": r["total_amount"],
                "guardrails_fired": json.loads(r["guardrails_json"]),
                "reasons": json.loads(r["reasons_json"]),
            }
            for r in rows
        ]
        return {"read_only": True, "count": len(items), "items": items}
    finally:
        ledger.close()


@mcp.tool()
def get_systematic_error_triage(
    db_path: str = "outputs/ledger.sqlite",
    threshold: float = 0.60,
    min_reviews: int = 5,
) -> dict[str, Any]:
    """Analyze recorded human corrections per field to detect systematic errors (read-only)."""
    path = Path(db_path)
    if not path.exists():
        return {"fields": [], "note": f"Ledger SQLite no encontrado en {db_path}"}

    ledger = SQLiteLedger(path)
    try:
        corrections = ledger.get_human_corrections()
        triage = analyze_human_corrections(
            corrections,
            systematic_threshold=float(Decimal(str(threshold))),
            min_reviews=min_reviews,
        )
        return {
            "read_only": True,
            "total_observations": len(corrections),
            "fields": [t.to_dict() for t in triage],
        }
    finally:
        ledger.close()


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
