"""Contract tests validating the exportable n8n workflow JSON structure and safety invariants."""

from __future__ import annotations

import json
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT_DIR / "n8n" / "invoice_intake_erp.json"


def test_n8n_workflow_json_contract() -> None:
    wf = json.loads(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert wf["settings"]["executionOrder"] == "v1"
    assert wf["settings"]["saveDataSuccessExecution"] == "none"

    nodes = wf["nodes"]
    nodes_by_name = {n["name"]: n for n in nodes}
    nodes_by_type = {}
    for n in nodes:
        nodes_by_type.setdefault(n["type"], []).append(n)

    # 1. Webhook Trigger responds 200 OK immediately onReceived (prevents retry storms)
    webhooks = nodes_by_type.get("n8n-nodes-base.webhook", [])
    assert len(webhooks) == 1
    wh_params = webhooks[0]["parameters"]
    assert wh_params["responseMode"] == "onReceived"
    assert wh_params["responseCode"] == 200

    # 2. Code node builds deterministic idempotency key (NO $execution.id / $now / Date.now) + raw HMAC
    code_nodes = nodes_by_type.get("n8n-nodes-base.code", [])
    assert len(code_nodes) == 1
    js = code_nodes[0]["parameters"]["jsCode"]
    assert "iah:invoice:" in js
    assert "iah:pdf:" in js
    assert "createHash('sha256')" in js
    assert "createHmac('sha256'" in js
    assert "JSON.stringify" in js
    # Must NOT derive idempotency key from ephemeral execution metadata
    for line in js.splitlines():
        if line.strip().startswith("//"):
            continue
        assert "$execution.id" not in line
        assert "$now" not in line
        assert "Date.now" not in line

    # 3. HTTP Request sends raw JSON body + X-IAH-Signature + X-Idempotency-Key
    http_nodes = nodes_by_type.get("n8n-nodes-base.httpRequest", [])
    assert len(http_nodes) == 1
    http_params = http_nodes[0]["parameters"]
    assert "/v1/webhooks/n8n/intake" in http_params["url"]
    assert http_params["contentType"] == "raw"
    header_names = {h["name"] for h in http_params["headerParameters"]["parameters"]}
    assert {"X-IAH-Signature", "X-Idempotency-Key"}.issubset(header_names)

    # 4. Switch routes all 5 core ERP/audit states (including ERP_FAILED for 403/422)
    switch_nodes = nodes_by_type.get("n8n-nodes-base.switch", [])
    assert len(switch_nodes) == 1
    rule_keys = {r["outputKey"] for r in switch_nodes[0]["parameters"]["rules"]["values"]}
    assert {"ERP_POSTED", "PENDING_REVIEW", "ERP_UNKNOWN", "REJECTED", "ERP_FAILED"} == rule_keys

    # 5. Connections are valid DAG edges pointing to existing nodes
    for src_name, conn in wf["connections"].items():
        assert src_name in nodes_by_name
        for outputs in conn.get("main", []):
            for edge in outputs:
                assert edge["node"] in nodes_by_name

    # 6. RGPD retention sticky note present
    notes = nodes_by_type.get("n8n-nodes-base.stickyNote", [])
    assert len(notes) >= 1
    note_text = "\n".join(n["parameters"]["content"] for n in notes)
    assert "EXECUTIONS_DATA_RETENTION" in note_text
    assert "EXECUTIONS_DATA_MAX_AGE" in note_text
