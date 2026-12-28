"""Commutative, associative, and idempotent invoice/ERP state lattice.

Core safety invariants:
1. merge_status(a, b) == merge_status(b, a)                      (commutativity)
2. merge_status(merge_status(a, b), c) == merge_status(a, merge_status(b, c)) (associativity)
3. merge_status(a, a) == a                                        (idempotence)
4. A late or out-of-order webhook event NEVER downgrades ERP_POSTED.
5. ERP_UNKNOWN != ERP_FAILED: blind retries are forbidden while in ERP_UNKNOWN.
"""

from __future__ import annotations

from enum import StrEnum


class InvoiceState(StrEnum):
    RECEIVED = "RECEIVED"
    VALIDATED = "VALIDATED"
    PENDING_REVIEW = "PENDING_REVIEW"
    ERP_UNKNOWN = "ERP_UNKNOWN"
    ERP_FAILED = "ERP_FAILED"
    REJECTED = "REJECTED"
    ERP_POSTED = "ERP_POSTED"


_STATE_RANK: dict[InvoiceState, int] = {
    InvoiceState.RECEIVED: 0,
    InvoiceState.VALIDATED: 1,
    InvoiceState.PENDING_REVIEW: 2,
    # ERP_UNKNOWN MUST dominate ERP_FAILED so a timeout during a retry after failure
    # (or an out-of-order ERP_FAILED callback) can NEVER unlock unsafe blind retries!
    InvoiceState.ERP_FAILED: 3,
    InvoiceState.ERP_UNKNOWN: 4,
    InvoiceState.REJECTED: 5,
    InvoiceState.ERP_POSTED: 6,
}


def merge_status(a: InvoiceState, b: InvoiceState) -> InvoiceState:
    """Join two observed states on the monotonic rank lattice."""
    return a if _STATE_RANK[a] >= _STATE_RANK[b] else b


def can_retry_erp_post(state: InvoiceState) -> bool:
    """Return True only when it is safe to send a POST to the ERP without risking a duplicate.

    Critically returns False for ERP_UNKNOWN (must reconcile by lookup first!) and ERP_POSTED.
    """
    return state in (InvoiceState.VALIDATED, InvoiceState.ERP_FAILED)


def requires_reconciliation(state: InvoiceState) -> bool:
    """Return True when the ERP outcome is uncertain and requires a read/lookup before any action."""
    return state == InvoiceState.ERP_UNKNOWN
