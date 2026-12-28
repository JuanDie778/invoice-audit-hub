"""Tests for commutative ERP state algebra, MockERP fault injection, raw-body HMAC, and idempotent FastAPI."""

from __future__ import annotations

import itertools
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from invoice_audit_hub.api.app import create_app
from invoice_audit_hub.api.security import compute_hmac_signature
from invoice_audit_hub.config import AppConfig
from invoice_audit_hub.erp.mock_erp import MockERPClient
from invoice_audit_hub.erp.states import (
    InvoiceState,
    can_retry_erp_post,
    merge_status,
    requires_reconciliation,
)
from invoice_audit_hub.storage.sqlite_ledger import SQLiteLedger


def test_state_lattice_is_strictly_commutative_associative_and_idempotent() -> None:
    states = list(InvoiceState)
    # Idempotence
    for a in states:
        assert merge_status(a, a) == a
    # Commutativity (all 49 pairs)
    for a, b in itertools.product(states, repeat=2):
        assert merge_status(a, b) == merge_status(b, a)
    # Associativity (all 343 triples)
    for a, b, c in itertools.product(states, repeat=3):
        assert merge_status(merge_status(a, b), c) == merge_status(a, merge_status(b, c))
    # Safety: ERP_POSTED can never be downgraded by any late state
    for s in states:
        assert merge_status(InvoiceState.ERP_POSTED, s) == InvoiceState.ERP_POSTED
    # Safety: ERP_UNKNOWN dominates ERP_FAILED so retries hitting timeout never allow blind re-post
    assert merge_status(InvoiceState.ERP_FAILED, InvoiceState.ERP_UNKNOWN) == InvoiceState.ERP_UNKNOWN
    assert can_retry_erp_post(InvoiceState.ERP_UNKNOWN) is False
    assert requires_reconciliation(InvoiceState.ERP_UNKNOWN) is True
    assert can_retry_erp_post(InvoiceState.ERP_FAILED) is True


def _sample_clean_payload(invoice_no: str = "F-2026-1001") -> dict[str, object]:
    return {
        "source_id": invoice_no,
        "vendor_name": "Suministros Norte S.L.",
        "vendor_tax_id": "B12345674",
        "invoice_no": invoice_no,
        "invoice_date": "2026-03-15",
        "tax_lines": [{"base_amount": "500.00", "vat_rate": "21", "vat_amount": "105.00"}],
        "base_total": "500.00",
        "vat_total": "105.00",
        "total_amount": "605.00",
    }


def test_hmac_verifies_exact_raw_bytes_and_rejects_forged_payloads() -> None:
    cfg = AppConfig(env="prod", api_key="prod-key", hmac_secret="super-secret-key")
    ledger = SQLiteLedger(":memory:")
    erp = MockERPClient()
    app = create_app(config=cfg, ledger=ledger, erp=erp)
    client = TestClient(app)

    # Deliberately non-canonical whitespace & key ordering: HMAC MUST validate raw bytes!
    raw_bytes = (
        b'{  "total_amount" : "605.00", "vendor_tax_id": "B12345674", '
        b'"invoice_no": "F-RAW-01", "invoice_date": "2026-03-15", '
        b'"base_total": "500.00", "vat_total": "105.00", '
        b'"tax_lines": [{"base_amount": "500.00", "vat_rate": "21", "vat_amount": "105.00"}] }'
    )
    sig = compute_hmac_signature(raw_bytes, cfg.hmac_secret)

    # Valid raw-body signature succeeds
    ok_resp = client.post(
        "/v1/webhooks/n8n/intake",
        content=raw_bytes,
        headers={"Content-Type": "application/json", "X-IAH-Signature": sig},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["erp_status"] == "ERP_POSTED"
    assert len(erp.entries) == 1

    # Tampered single space in raw body invalidates signature -> HTTP 401 with stable error envelope
    bad_resp = client.post(
        "/v1/webhooks/n8n/intake",
        content=raw_bytes + b" ",
        headers={"Content-Type": "application/json", "X-IAH-Signature": sig},
    )
    assert bad_resp.status_code == 401
    err = bad_resp.json()["error"]
    assert err["code"] == "IAH-AUTH-001"
    assert err["request_id"].startswith("req_")
    assert err["hint"] and err["docs_url"]
    ledger.close()


def test_fail_closed_503_in_production_when_secrets_missing() -> None:
    cfg = AppConfig(env="prod", api_key="", hmac_secret="")
    ledger = SQLiteLedger(":memory:")
    app = create_app(config=cfg, ledger=ledger, erp=MockERPClient())
    client = TestClient(app)

    r_api = client.get("/v1/review-queue")
    assert r_api.status_code == 503
    assert r_api.json()["error"]["code"] == "IAH-CFG-503"

    r_wh = client.post("/v1/webhooks/n8n/intake", content=b"{}")
    assert r_wh.status_code == 503
    assert r_wh.json()["error"]["code"] == "IAH-CFG-503"
    ledger.close()


def test_timeout_after_commit_reconciles_without_duplicate_and_tripled_webhook_is_idempotent() -> None:
    cfg = AppConfig(env="test", api_key="k", hmac_secret="sec")
    ledger = SQLiteLedger(":memory:")
    erp = MockERPClient()
    erp.queue_faults("timeout_after_commit", "ok")
    app = create_app(config=cfg, ledger=ledger, erp=erp)
    client = TestClient(app)

    raw = json.dumps(_sample_clean_payload("F-TIMEOUT-01")).encode("utf-8")
    sig = compute_hmac_signature(raw, cfg.hmac_secret)
    headers = {
        "Content-Type": "application/json",
        "X-IAH-Signature": sig,
        "X-Idempotency-Key": "iah:invoice:B12345674:F-TIMEOUT-01",
    }

    # First delivery triggers timeout_after_commit -> ERP_UNKNOWN (1 booking exists in ERP)
    r1 = client.post("/v1/webhooks/n8n/intake", content=raw, headers=headers)
    assert r1.status_code == 200
    assert r1.json()["erp_status"] == "ERP_UNKNOWN"
    assert len(erp.entries) == 1

    # Duplicate webhook deliveries 2 and 3 MUST replay safely without posting a second ERP booking
    r2 = client.post("/v1/webhooks/n8n/intake", content=raw, headers=headers)
    r3 = client.post("/v1/webhooks/n8n/intake", content=raw, headers=headers)
    assert r2.json()["idempotent_replay"] is True
    assert r3.json()["idempotent_replay"] is True
    assert len(erp.entries) == 1

    # Reconcile discovers existing ERP entry and advances state to ERP_POSTED cleanly
    rec = client.post("/v1/erp/reconcile-unknown", headers={"X-API-Key": "k"})
    assert rec.status_code == 200
    assert rec.json()["reconciled_count"] == 1
    assert rec.json()["results"][0]["erp_status"] == "ERP_POSTED"
    assert len(erp.entries) == 1

    # Late out-of-order callback attempting downgrade to PENDING_REVIEW must be ignored
    inv_id = r1.json()["invoice_id"]
    late = client.post(
        "/v1/erp/state-event",
        json={"invoice_id": inv_id, "observed_status": "PENDING_REVIEW"},
        headers={"X-API-Key": "k"},
    )
    assert late.status_code == 200
    assert late.json()["erp_status"] == "ERP_POSTED"
    ledger.close()


def test_erp_403_and_422_and_human_review_resolution_flow() -> None:
    cfg = AppConfig(env="test", api_key="k", hmac_secret="sec")
    ledger = SQLiteLedger(":memory:")
    erp = MockERPClient()
    app = create_app(config=cfg, ledger=ledger, erp=erp)
    client = TestClient(app)

    # 1. ERP 403 -> ERP_FAILED
    erp.queue_faults("forbidden_403_readonly_key")
    r_403 = client.post(
        "/v1/invoices/audit",
        json={**_sample_clean_payload("F-403"), "post_to_erp": True},
        headers={"X-API-Key": "k"},
    )
    assert r_403.status_code == 200
    assert r_403.json()["erp_status"] == "ERP_FAILED"

    # 2. Invoice with OCR tax ID goes to pending_review -> human approves with field correction -> ERP_POSTED
    bad_nif_payload = _sample_clean_payload("F-OCR-01")
    bad_nif_payload["vendor_tax_id"] = "B1034565O"
    r_rev = client.post(
        "/v1/invoices/audit",
        json={**bad_nif_payload, "post_to_erp": True},
        headers={"X-API-Key": "k"},
    )
    assert r_rev.json()["gated_to"] == "pending_review"
    inv_id = r_rev.json()["invoice_id"]

    queue = client.get("/v1/review-queue", headers={"X-API-Key": "k"}).json()
    assert queue["count"] == 1 and queue["items"][0]["invoice_id"] == inv_id

    resolved = client.post(
        f"/v1/review-queue/{inv_id}/resolve",
        json={
            "decision": "approve",
            "reviewer": "ana_contable",
            "field_reviews": {"vendor_tax_id": ["B1034565O", "B10345650"]},
        },
        headers={"X-API-Key": "k"},
    )
    assert resolved.status_code == 200
    assert resolved.json()["erp_status"] == "ERP_POSTED"
    assert len(ledger.get_human_corrections()) == 1
    assert ledger.get_human_corrections()[0]["was_changed"] == 1
    assert len(erp.entries) == 1
    assert erp.entries[0].vendor_tax_id == "B10345650"

    # 3. Double approve on already ERP_POSTED invoice MUST NOT duplicate ERP booking!
    resolved_again = client.post(
        f"/v1/review-queue/{inv_id}/resolve",
        json={"decision": "approve", "reviewer": "ana_contable"},
        headers={"X-API-Key": "k"},
    )
    assert resolved_again.status_code == 200
    assert resolved_again.json()["erp_status"] == "ERP_POSTED"
    assert len(erp.entries) == 1

    # 4. Rejecting an already ERP_POSTED invoice MUST fail with 409 IAH-STATE-409!
    reject_posted = client.post(
        f"/v1/review-queue/{inv_id}/resolve",
        json={"decision": "reject", "reviewer": "ana_contable"},
        headers={"X-API-Key": "k"},
    )
    assert reject_posted.status_code == 409
    assert reject_posted.json()["error"]["code"] == "IAH-STATE-409"
    assert ledger.get_invoice(inv_id)["erp_status"] == "ERP_POSTED"
    ledger.close()


def test_erp_failed_then_retry_timeout_after_commit_blocks_duplicate_booking() -> None:
    ledger = SQLiteLedger(":memory:")
    erp = MockERPClient()
    erp.queue_faults("forbidden_403_readonly_key", "timeout_after_commit", "ok")
    cfg = AppConfig(env="test", api_key="k", hmac_secret="sec")
    app = create_app(config=cfg, ledger=ledger, erp=erp)
    client = TestClient(app)

    # First post -> 403 -> ERP_FAILED
    r1 = client.post(
        "/v1/invoices/audit",
        json={**_sample_clean_payload("F-RETRY-TO"), "post_to_erp": True},
        headers={"X-API-Key": "k"},
    )
    inv_id = r1.json()["invoice_id"]
    assert r1.json()["erp_status"] == "ERP_FAILED"
    assert len(erp.entries) == 0

    # Retry hits timeout_after_commit (commits entry 1 in ERP) -> MUST enter ERP_UNKNOWN
    after_to = ledger.post_to_erp_safe(inv_id, erp)
    assert after_to["erp_status"] == "ERP_UNKNOWN"
    assert len(erp.entries) == 1

    # Blind retry AND resolve while ERP_UNKNOWN must be blocked!
    ledger.post_to_erp_safe(inv_id, erp)
    assert len(erp.entries) == 1
    res_block = client.post(
        f"/v1/review-queue/{inv_id}/resolve",
        json={"decision": "approve", "reviewer": "ops"},
        headers={"X-API-Key": "k"},
    )
    assert res_block.status_code == 409
    assert res_block.json()["error"]["code"] == "IAH-ERP-409"

    # Reconcile confirms existing entry -> ERP_POSTED with 1 booking
    rec = client.post("/v1/erp/reconcile-unknown", headers={"X-API-Key": "k"})
    assert rec.json()["reconciled_count"] == 1
    assert rec.json()["results"][0]["erp_status"] == "ERP_POSTED"
    assert len(erp.entries) == 1
    ledger.close()


def test_concurrent_webhooks_on_file_sqlite_never_crash_or_duplicate(tmp_path: Path) -> None:
    db_file = tmp_path / "concurrent.sqlite"
    cfg = AppConfig(env="test", api_key="k", hmac_secret="sec-conc")
    ledger = SQLiteLedger(db_file)
    erp = MockERPClient()
    app = create_app(config=cfg, ledger=ledger, erp=erp)
    client = TestClient(app)

    # 12 simultaneous identical signed webhooks -> 12x HTTP 200, exactly 1 ERP booking
    raw = json.dumps(_sample_clean_payload("F-CONC-01")).encode("utf-8")
    sig = compute_hmac_signature(raw, cfg.hmac_secret)
    headers = {
        "Content-Type": "application/json",
        "X-IAH-Signature": sig,
        "X-Idempotency-Key": "iah:invoice:B12345674:F-CONC-01",
    }
    barrier = threading.Barrier(12)

    def _send_same(_i: int) -> tuple[int, dict[str, object]]:
        barrier.wait()
        resp = client.post("/v1/webhooks/n8n/intake", content=raw, headers=headers)
        return resp.status_code, resp.json()

    with ThreadPoolExecutor(max_workers=12) as pool:
        same_results = list(pool.map(_send_same, range(12)))

    assert all(code == 200 for code, _ in same_results)
    assert all(body["erp_status"] == "ERP_POSTED" for _, body in same_results)
    assert sum(1 for _, body in same_results if not body["idempotent_replay"]) == 1
    assert len(erp.entries) == 1

    # 10 simultaneous distinct webhooks (distinct totals from F-CONC-01's 605.00) -> 10x HTTP 200, 10 new ERP bookings
    barrier2 = threading.Barrier(10)

    def _send_distinct(i: int) -> int:
        b = Decimal(100 * (i + 6))
        v = b * Decimal("0.21")
        t = b + v
        payload = {
            "source_id": f"dist-{i}",
            "vendor_name": "Concurrent SL",
            "vendor_tax_id": "B12345674",
            "invoice_no": f"F-DIST-{i:03d}",
            "invoice_date": "2026-03-15",
            "base_total": f"{b:.2f}",
            "vat_total": f"{v:.2f}",
            "total_amount": f"{t:.2f}",
            "tax_lines": [{"base_amount": f"{b:.2f}", "vat_rate": "21", "vat_amount": f"{v:.2f}"}],
        }
        rb = json.dumps(payload).encode("utf-8")
        sg = compute_hmac_signature(rb, cfg.hmac_secret)
        barrier2.wait()
        return client.post(
            "/v1/webhooks/n8n/intake",
            content=rb,
            headers={"Content-Type": "application/json", "X-IAH-Signature": sg},
        ).status_code

    with ThreadPoolExecutor(max_workers=10) as pool:
        distinct_codes = list(pool.map(_send_distinct, range(10)))

    assert all(code == 200 for code in distinct_codes)
    assert len(erp.entries) == 11
    ledger.close()


def test_api_returns_stable_error_envelopes_for_malformed_inputs_and_accepts_json_decimals() -> None:
    cfg = AppConfig(env="test", api_key="k", hmac_secret="sec")
    ledger = SQLiteLedger(":memory:")
    erp = MockERPClient()
    app = create_app(config=cfg, ledger=ledger, erp=erp)
    client = TestClient(app)

    for resp, expected_status in (
        (
            client.post("/v1/invoices/audit", content=b"{bad", headers={"X-API-Key": "k"}),
            400,
        ),
        (
            client.post("/v1/invoices/audit", json={"pdf_base64": "!!!not_b64!!!"}, headers={"X-API-Key": "k"}),
            400,
        ),
        (
            client.post("/v1/invoices/audit", json={"foo": "bar"}, headers={"X-API-Key": "k"}),
            400,
        ),
        (
            client.post(
                "/v1/review-queue/inv_123/resolve",
                json={"decision": "invalid_action"},
                headers={"X-API-Key": "k"},
            ),
            422,
        ),
    ):
        assert resp.status_code == expected_status
        err = resp.json()["error"]
        assert err["code"].startswith("IAH-")
        assert err["request_id"].startswith("req_")
        assert err["hint"] and err["docs_url"]

    # JSON wire numeric literals are parsed via parse_float=Decimal (never IEEE-754 float crash)
    r_num = client.post(
        "/v1/invoices/audit",
        content=b'{"vendor_tax_id":"B12345674","invoice_no":"F-NUM-1","base_total":100.00,"vat_total":21.00,"total_amount":121.00,"tax_lines":[{"base_amount":100.00,"vat_rate":21,"vat_amount":21.00}]}',
        headers={"X-API-Key": "k", "Content-Type": "application/json"},
    )
    assert r_num.status_code == 200
    assert r_num.json()["gated_to"] == "posted"
    ledger.close()
