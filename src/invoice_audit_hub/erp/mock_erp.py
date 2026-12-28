"""Holded/Odoo-style Mock ERP simulator with injectable production failure modes.

Supported fault modes:
- 'ok': commits entry and returns ERP document ID.
- 'timeout_after_commit': commits the entry in the ERP ledger, THEN raises ERPTimeoutError
  (the classic distributed systems bug that causes duplicate bookings on blind retry).
- 'timeout_before_commit': raises ERPTimeoutError without creating any entry.
- 'forbidden_403_readonly_key': raises ERPClientError(403) simulating read-only API token.
- 'invalid_tax_code_422': raises ERPClientError(422) simulating invalid AEAT tax code mapping.
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

FaultMode = Literal[
    "ok",
    "timeout_after_commit",
    "timeout_before_commit",
    "forbidden_403_readonly_key",
    "invalid_tax_code_422",
]


class ERPTimeoutError(TimeoutError):
    """Raised when the ERP request times out before a response is received."""


class ERPClientError(RuntimeError):
    """Raised when the ERP responds deterministically with an HTTP 4xx/5xx error."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"ERP HTTP {status_code}: {message}")
        self.status_code = status_code
        self.message = message


@dataclass(frozen=True)
class ERPBooking:
    erp_doc_id: str
    external_ref: str
    vendor_tax_id: str
    invoice_no: str
    total_amount: Decimal
    currency: str
    created_at: str


@dataclass
class MockERPClient:
    """In-memory Holded/Odoo simulator tracking every posted entry (including accidental duplicates)."""

    default_mode: FaultMode = "ok"
    _fault_queue: deque[FaultMode] = field(default_factory=deque)
    entries: list[ERPBooking] = field(default_factory=list)
    call_count: int = 0
    _seq: int = 0
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    def queue_faults(self, *modes: FaultMode) -> None:
        """Queue specific fault modes for upcoming post_invoice calls."""
        with self._lock:
            self._fault_queue.extend(modes)

    def clear_faults(self) -> None:
        with self._lock:
            self._fault_queue.clear()
            self.default_mode = "ok"

    def _next_mode(self) -> FaultMode:
        if self._fault_queue:
            return self._fault_queue.popleft()
        return self.default_mode

    def post_invoice(
        self,
        *,
        external_ref: str,
        vendor_tax_id: str,
        invoice_no: str,
        total_amount: Decimal,
        currency: str = "EUR",
    ) -> ERPBooking:
        """Post a purchase invoice entry to the mock ERP.

        Like many SMB ERPs (e.g. Holded / Odoo XML-RPC without custom unique constraint),
        a blind POST creates a new entry every time it commits — the caller MUST enforce
        idempotency and reconcile ERP_UNKNOWN via find_by_external_ref before retrying.
        """
        with self._lock:
            self.call_count += 1
            mode = self._next_mode()

            if mode == "timeout_before_commit":
                raise ERPTimeoutError("ConnectTimeout: el ERP no recibio la peticion.")

            if mode == "forbidden_403_readonly_key":
                raise ERPClientError(
                    403,
                    "Forbidden: API key de Holded/Odoo sin permisos de escritura en contabilidad.",
                )

            if mode == "invalid_tax_code_422":
                raise ERPClientError(
                    422,
                    "Unprocessable Entity: codigo de impuesto AEAT/Recargo no mapeado en plan contable.",
                )

            # Commit entry in ERP (happens in both 'ok' and 'timeout_after_commit')
            self._seq += 1
            booking = ERPBooking(
                erp_doc_id=f"ERP-{self._seq:06d}",
                external_ref=external_ref,
                vendor_tax_id=vendor_tax_id,
                invoice_no=invoice_no,
                total_amount=total_amount,
                currency=currency,
                created_at=datetime.now(UTC).isoformat(),
            )
            self.entries.append(booking)

            if mode == "timeout_after_commit":
                raise ERPTimeoutError(
                    "ReadTimeout: el asiento SE GRABO en el ERP pero la respuesta se perdio en red."
                )

            return booking

    def find_by_external_ref(self, external_ref: str) -> list[ERPBooking]:
        """Query the ERP by external reference to reconcile ERP_UNKNOWN states safely."""
        with self._lock:
            return [entry for entry in self.entries if entry.external_ref == external_ref]

    def count_entries_for_ref(self, external_ref: str) -> int:
        return len(self.find_by_external_ref(external_ref))
