"""SQLite ledger with WAL mode, atomic idempotency keys, append-only audit events, and HITL log."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from invoice_audit_hub.domain.models import ExtractedInvoice, GateDecision
from invoice_audit_hub.domain.money import quantize_cents
from invoice_audit_hub.domain.spanish_tax import normalize_tax_id
from invoice_audit_hub.erp.mock_erp import ERPClientError, ERPTimeoutError, MockERPClient
from invoice_audit_hub.erp.states import (
    InvoiceState,
    can_retry_erp_post,
    merge_status,
    requires_reconciliation,
)
from invoice_audit_hub.errors import err_erp_unknown_blocks_retry, err_posted_state_immutable
from invoice_audit_hub.guardrails.dedup import ExistingInvoiceRecord


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def build_idempotency_key(invoice: ExtractedInvoice) -> str:
    """Build deterministic idempotency key stable across retries (never timestamps/execution IDs)."""
    tax_id = normalize_tax_id(invoice.vendor_tax_id or "") or "UNKNOWN"
    inv_no = (invoice.invoice_no or invoice.source_id).upper().strip()
    if invoice.unreadable and invoice.sha256:
        return f"iah:unreadable:{invoice.sha256[:16]}"
    return f"iah:invoice:{tax_id}:{inv_no}"


class SQLiteLedger:
    """Thread-safe persistent SQLite store for invoices, append-only audit trail, and HITL log."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), timeout=15.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._configure()
        self._init_schema()

    @property
    def lock(self) -> threading.RLock:
        """Reentrant lock protecting multi-step atomic ledger workflows under concurrency."""
        return self._lock

    def _configure(self) -> None:
        with self._lock:
            if str(self.db_path) != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS invoices (
                invoice_id TEXT PRIMARY KEY,
                idempotency_key TEXT NOT NULL UNIQUE,
                source_id TEXT NOT NULL,
                sha256 TEXT NOT NULL DEFAULT '',
                jurisdiction TEXT NOT NULL DEFAULT 'ES',
                currency TEXT NOT NULL DEFAULT 'EUR',
                vendor_name TEXT,
                vendor_tax_id TEXT,
                invoice_no TEXT,
                invoice_date TEXT,
                base_total TEXT,
                vat_total TEXT,
                surcharge_total TEXT,
                irpf_amount TEXT,
                total_amount TEXT,
                gate_status TEXT NOT NULL,
                erp_status TEXT NOT NULL,
                erp_doc_id TEXT,
                guardrails_json TEXT NOT NULL DEFAULT '[]',
                reasons_json TEXT NOT NULL DEFAULT '[]',
                invoice_json TEXT NOT NULL,
                decision_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                from_status TEXT,
                to_status TEXT NOT NULL,
                detail_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                FOREIGN KEY (invoice_id) REFERENCES invoices(invoice_id)
            );

            CREATE TABLE IF NOT EXISTS human_corrections (
                correction_id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id TEXT NOT NULL,
                field_name TEXT NOT NULL,
                extracted_value TEXT,
                corrected_value TEXT,
                was_changed INTEGER NOT NULL,
                reviewer TEXT NOT NULL DEFAULT 'contable',
                created_at TEXT NOT NULL,
                FOREIGN KEY (invoice_id) REFERENCES invoices(invoice_id)
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def list_existing_records(self) -> list[ExistingInvoiceRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT invoice_id, sha256, vendor_tax_id, invoice_no, invoice_date, total_amount
                FROM invoices
                WHERE erp_status != ?
                """,
                (InvoiceState.REJECTED.value,),
            ).fetchall()
        out: list[ExistingInvoiceRecord] = []
        for r in rows:
            tot = quantize_cents(r["total_amount"]) if r["total_amount"] not in (None, "") else None
            out.append(
                ExistingInvoiceRecord(
                    invoice_id=r["invoice_id"],
                    sha256=r["sha256"],
                    vendor_tax_id=r["vendor_tax_id"],
                    invoice_no=r["invoice_no"],
                    invoice_date=r["invoice_date"],
                    total_amount=tot,
                )
            )
        return out

    def get_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM invoices WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        return dict(row) if row else None

    def get_invoice(self, invoice_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM invoices WHERE invoice_id = ?",
                (invoice_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_invoices(self, *, gate_status: str | None = None, erp_status: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if gate_status:
            clauses.append("gate_status = ?")
            params.append(gate_status)
        if erp_status:
            clauses.append("erp_status = ?")
            params.append(erp_status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM invoices {where} ORDER BY created_at ASC, invoice_id ASC",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def append_audit_event(
        self,
        *,
        invoice_id: str,
        event_type: str,
        from_status: str | None,
        to_status: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO audit_events (invoice_id, event_type, from_status, to_status, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    invoice_id,
                    event_type,
                    from_status,
                    to_status,
                    json.dumps(detail or {}, ensure_ascii=False, default=str),
                    _utc_now(),
                ),
            )
            self._conn.commit()

    def get_audit_events(self, invoice_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if invoice_id:
                rows = self._conn.execute(
                    "SELECT * FROM audit_events WHERE invoice_id = ? ORDER BY event_id ASC",
                    (invoice_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM audit_events ORDER BY event_id ASC"
                ).fetchall()
        return [dict(r) for r in rows]

    def record_invoice(
        self,
        invoice: ExtractedInvoice,
        decision: GateDecision,
        *,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Atomically insert an audited invoice using UNIQUE(idempotency_key) ON CONFLICT DO NOTHING.

        Returns ``(record_dict, created_new)``. If the same idempotency_key was already
        processed, returns the existing record untouched (strict idempotency).
        """
        key = idempotency_key or build_idempotency_key(invoice)
        now = _utc_now()
        invoice_id = f"inv_{uuid.uuid4().hex[:12]}"

        if decision.status == "posted":
            initial_erp = InvoiceState.VALIDATED
        elif decision.status == "pending_review":
            initial_erp = InvoiceState.PENDING_REVIEW
        else:
            initial_erp = InvoiceState.REJECTED

        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO invoices (
                    invoice_id, idempotency_key, source_id, sha256, jurisdiction, currency,
                    vendor_name, vendor_tax_id, invoice_no, invoice_date,
                    base_total, vat_total, surcharge_total, irpf_amount, total_amount,
                    gate_status, erp_status, erp_doc_id,
                    guardrails_json, reasons_json, invoice_json, decision_json,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO NOTHING
                """,
                (
                    invoice_id,
                    key,
                    invoice.source_id,
                    invoice.sha256,
                    invoice.jurisdiction,
                    invoice.currency,
                    invoice.vendor_name,
                    invoice.vendor_tax_id,
                    invoice.invoice_no,
                    invoice.invoice_date,
                    str(invoice.base_total) if invoice.base_total is not None else None,
                    str(invoice.vat_total) if invoice.vat_total is not None else None,
                    str(invoice.surcharge_total),
                    str(invoice.irpf_amount),
                    str(invoice.total_amount) if invoice.total_amount is not None else None,
                    decision.status,
                    initial_erp.value,
                    json.dumps(decision.guardrails_fired, ensure_ascii=False),
                    json.dumps(decision.reasons, ensure_ascii=False),
                    invoice.model_dump_json(),
                    decision.model_dump_json(),
                    now,
                    now,
                ),
            )
            self._conn.commit()

            created = cur.rowcount == 1
            rec = self.get_by_idempotency_key(key)
            assert rec is not None
            if created:
                self.append_audit_event(
                    invoice_id=rec["invoice_id"],
                    event_type="gate_evaluated",
                    from_status=InvoiceState.RECEIVED.value,
                    to_status=initial_erp.value,
                    detail={
                        "gate_status": decision.status,
                        "guardrails_fired": decision.guardrails_fired,
                        "idempotency_key": key,
                    },
                )
            else:
                self.append_audit_event(
                    invoice_id=rec["invoice_id"],
                    event_type="idempotent_replay",
                    from_status=rec["erp_status"],
                    to_status=rec["erp_status"],
                    detail={"idempotency_key": key},
                )
            return rec, created

    def transition_erp_status(
        self,
        invoice_id: str,
        observed_status: InvoiceState,
        *,
        event_type: str = "state_transition",
        erp_doc_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Apply monotonic commutative merge_status so out-of-order events never regress ERP_POSTED."""
        with self._lock:
            rec = self.get_invoice(invoice_id)
            if rec is None:
                raise KeyError(f"Invoice not found: {invoice_id}")

            current = InvoiceState(rec["erp_status"])
            merged = merge_status(current, observed_status)
            new_doc_id = erp_doc_id or rec["erp_doc_id"]

            self._conn.execute(
                """
                UPDATE invoices
                SET erp_status = ?, erp_doc_id = ?, updated_at = ?
                WHERE invoice_id = ?
                """,
                (merged.value, new_doc_id, _utc_now(), invoice_id),
            )
            self._conn.commit()

            self.append_audit_event(
                invoice_id=invoice_id,
                event_type=event_type,
                from_status=current.value,
                to_status=merged.value,
                detail={
                    "observed_status": observed_status.value,
                    "erp_doc_id": new_doc_id,
                    **(detail or {}),
                },
            )
            updated = self.get_invoice(invoice_id)
            assert updated is not None
            return updated

    def post_to_erp_safe(
        self,
        invoice_id: str,
        erp: MockERPClient,
        *,
        allow_unknown_retry_bug: bool = False,
    ) -> dict[str, Any]:
        """Post a VALIDATED/ERP_FAILED invoice to the ERP safely (timeout -> ERP_UNKNOWN, never blind retry).

        ``allow_unknown_retry_bug=True`` exists strictly for --selftest mutation verification
        to prove that disabling the unknown!=failed guard causes duplicate ERP bookings.
        """
        with self._lock:
            rec = self.get_invoice(invoice_id)
            if rec is None:
                raise KeyError(f"Invoice not found: {invoice_id}")

            current = InvoiceState(rec["erp_status"])
            if current == InvoiceState.ERP_POSTED:
                return rec

            if requires_reconciliation(current) and not allow_unknown_retry_bug:
                return rec

            if not can_retry_erp_post(current) and not (
                allow_unknown_retry_bug and current == InvoiceState.ERP_UNKNOWN
            ):
                return rec

            total = quantize_cents(rec["total_amount"]) if rec["total_amount"] else Decimal("0.00")
            try:
                booking = erp.post_invoice(
                    external_ref=rec["idempotency_key"],
                    vendor_tax_id=rec["vendor_tax_id"] or "",
                    invoice_no=rec["invoice_no"] or rec["source_id"],
                    total_amount=total,
                    currency=rec["currency"] or "EUR",
                )
                return self.transition_erp_status(
                    invoice_id,
                    InvoiceState.ERP_POSTED,
                    event_type="erp_post_succeeded",
                    erp_doc_id=booking.erp_doc_id,
                    detail={"external_ref": rec["idempotency_key"]},
                )
            except ERPTimeoutError as exc:
                # Critical InvarPay invariant: timeout -> ERP_UNKNOWN (NOT ERP_FAILED!)
                target_state = (
                    InvoiceState.ERP_FAILED if allow_unknown_retry_bug else InvoiceState.ERP_UNKNOWN
                )
                return self.transition_erp_status(
                    invoice_id,
                    target_state,
                    event_type="erp_timeout_unknown",
                    detail={"error": str(exc)},
                )
            except ERPClientError as exc:
                return self.transition_erp_status(
                    invoice_id,
                    InvoiceState.ERP_FAILED,
                    event_type="erp_client_error",
                    detail={"status_code": exc.status_code, "error": exc.message},
                )

    def reconcile_unknown_entries(self, erp: MockERPClient) -> list[dict[str, Any]]:
        """Inspect all ERP_UNKNOWN invoices by querying the ERP before deciding next step."""
        with self._lock:
            unknown_rows = self.list_invoices(erp_status=InvoiceState.ERP_UNKNOWN.value)
            results: list[dict[str, Any]] = []
            for rec in unknown_rows:
                matches = erp.find_by_external_ref(rec["idempotency_key"])
                if matches:
                    booking = matches[0]
                    updated = self.transition_erp_status(
                        rec["invoice_id"],
                        InvoiceState.ERP_POSTED,
                        event_type="erp_reconcile_confirmed",
                        erp_doc_id=booking.erp_doc_id,
                        detail={"erp_matches_found": len(matches)},
                    )
                    results.append(
                        {
                            "invoice_id": rec["invoice_id"],
                            "action": "confirmed_already_posted",
                            "erp_doc_id": booking.erp_doc_id,
                            "erp_status": updated["erp_status"],
                        }
                    )
                else:
                    # Authoritative ERP lookup confirmed 0 bookings exist: explicitly transition
                    # ERP_UNKNOWN -> ERP_FAILED to unlock a safe, controlled retry.
                    self._conn.execute(
                        """
                        UPDATE invoices
                        SET erp_status = ?, updated_at = ?
                        WHERE invoice_id = ? AND erp_status = ?
                        """,
                        (
                            InvoiceState.ERP_FAILED.value,
                            _utc_now(),
                            rec["invoice_id"],
                            InvoiceState.ERP_UNKNOWN.value,
                        ),
                    )
                    self._conn.commit()
                    self.append_audit_event(
                        invoice_id=rec["invoice_id"],
                        event_type="erp_reconcile_not_found",
                        from_status=InvoiceState.ERP_UNKNOWN.value,
                        to_status=InvoiceState.ERP_FAILED.value,
                        detail={"erp_matches_found": 0, "safe_to_retry": True},
                    )
                    updated = self.get_invoice(rec["invoice_id"])
                    assert updated is not None
                    results.append(
                        {
                            "invoice_id": rec["invoice_id"],
                            "action": "confirmed_not_posted_safe_to_retry",
                            "erp_doc_id": None,
                            "erp_status": updated["erp_status"],
                        }
                    )
            return results

    def record_human_review(
        self,
        *,
        invoice_id: str,
        field_reviews: dict[str, tuple[str | None, str | None]],
        decision: str,
        reviewer: str = "contable",
        erp: MockERPClient | None = None,
    ) -> dict[str, Any]:
        """Log field-level human review (changed or confirmed) and resolve a pending_review item.

        Enforces terminal safety invariants:
        - ERP_UNKNOWN cannot be approved/rejected before reconciling against ERP (HTTP 409 IAH-ERP-409).
        - ERP_POSTED can never be downgraded to REJECTED (HTTP 409 IAH-STATE-409) or double-posted.
        """
        with self._lock:
            rec = self.get_invoice(invoice_id)
            if rec is None:
                raise KeyError(f"Invoice not found: {invoice_id}")

            current = InvoiceState(rec["erp_status"])

            # Guard terminal/uncertain states BEFORE recording any destructive state change
            if current == InvoiceState.ERP_UNKNOWN and decision in ("approve", "reject"):
                raise err_erp_unknown_blocks_retry(invoice_id)
            if current == InvoiceState.ERP_POSTED and decision == "reject":
                raise err_posted_state_immutable(invoice_id)

            now = _utc_now()
            for field_name, (extracted_val, final_val) in field_reviews.items():
                ext_s = "" if extracted_val is None else str(extracted_val).strip()
                fin_s = "" if final_val is None else str(final_val).strip()
                changed = 1 if ext_s != fin_s else 0
                self._conn.execute(
                    """
                    INSERT INTO human_corrections (
                        invoice_id, field_name, extracted_value, corrected_value,
                        was_changed, reviewer, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (invoice_id, field_name, ext_s, fin_s, changed, reviewer, now),
                )
            self._conn.commit()

            if decision == "approve":
                if current == InvoiceState.ERP_POSTED:
                    # Idempotent no-op: NEVER downgrade ERP_POSTED or re-post to ERP!
                    self.append_audit_event(
                        invoice_id=invoice_id,
                        event_type="human_approve_idempotent_noop",
                        from_status=current.value,
                        to_status=current.value,
                        detail={"reviewer": reviewer, "erp_doc_id": rec["erp_doc_id"]},
                    )
                    return rec

                corrected_tax_id = rec["vendor_tax_id"]
                if "vendor_tax_id" in field_reviews:
                    cand = field_reviews["vendor_tax_id"][1]
                    if cand is not None and str(cand).strip():
                        corrected_tax_id = str(cand).strip()

                self._conn.execute(
                    """
                    UPDATE invoices
                    SET gate_status = 'posted', erp_status = ?, vendor_tax_id = ?, updated_at = ?
                    WHERE invoice_id = ?
                    """,
                    (InvoiceState.VALIDATED.value, corrected_tax_id, _utc_now(), invoice_id),
                )
                self._conn.commit()
                self.append_audit_event(
                    invoice_id=invoice_id,
                    event_type="human_approved",
                    from_status=current.value,
                    to_status=InvoiceState.VALIDATED.value,
                    detail={"reviewer": reviewer, "fields_reviewed": list(field_reviews.keys())},
                )
                if erp is not None:
                    return self.post_to_erp_safe(invoice_id, erp)
            elif decision == "reject":
                self._conn.execute(
                    """
                    UPDATE invoices SET gate_status = 'rejected', erp_status = ?, updated_at = ?
                    WHERE invoice_id = ?
                    """,
                    (InvoiceState.REJECTED.value, _utc_now(), invoice_id),
                )
                self._conn.commit()
                self.append_audit_event(
                    invoice_id=invoice_id,
                    event_type="human_rejected",
                    from_status=current.value,
                    to_status=InvoiceState.REJECTED.value,
                    detail={"reviewer": reviewer},
                )

            updated = self.get_invoice(invoice_id)
            assert updated is not None
            return updated

    def get_human_corrections(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM human_corrections ORDER BY correction_id ASC"
            ).fetchall()
        return [dict(r) for r in rows]
