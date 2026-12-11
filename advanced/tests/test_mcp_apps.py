from __future__ import annotations

import asyncio
import json
from pathlib import Path

from mcp import Client

from advanced.mcp_apps.server import UI_RESOURCE_URI, build_case_review_server


def _seed_workspace(tmp_path: Path) -> None:
    (tmp_path / "outputs").mkdir(parents=True)
    (tmp_path / "traces").mkdir(parents=True)
    output = {
        "schema_version": "day24-l3a-output-v2",
        "case_id": "L3A_MOCK_001",
        "assessment": {
            "primary_issue": "canceled_order_paid",
            "case_status": "action_required",
            "confidence": 0.95,
        },
        "affected_entities": {
            "order_ids": ["ord1"],
            "item_ids": [],
            "seller_ids": [],
            "payment_references": ["pay1"],
            "shipment_ids": [],
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": "CANCELED_ORDER_CAPTURED_PAYMENT", "rank": 1}],
            "responsible_parties": [{"party_type": "platform", "party_id": None}],
        },
        "evidence_refs": [
            "ev_TEST_linked_ref_12345678901234",
            "ev_TEST_unlinked_ref_123456789012",
        ],
        "data_conflicts": [],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": 56.47,
            "refund_lines": [
                {"reason_code": "CANCELED_ORDER_FULL_REFUND", "amount_brl": 56.47, "entity_id": "ord1"}
            ],
        },
        "resolution_actions": ["ISSUE_FULL_REFUND"],
    }
    (tmp_path / "outputs" / "L3A_MOCK_001.json").write_text(
        json.dumps(output), encoding="utf-8"
    )
    trace_events = [
        {
            "schema_version": "day24-trace-event-v1",
            "event_id": "evt_000000000001",
            "case_id": "L3A_MOCK_001",
            "event_type": "tool_result_consumed",
            "occurred_at": "2026-12-10T10:00:00Z",
            "actor": "order-agent",
            "tool_name": "get_order",
            "evidence_refs": ["ev_TEST_linked_ref_12345678901234"],
        }
    ]
    (tmp_path / "traces" / "trace.jsonl").write_text(
        "\n".join(json.dumps(e) for e in trace_events) + "\n", encoding="utf-8"
    )


def test_mcp_apps_case_review_end_to_end(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    server = build_case_review_server(tmp_path)

    async def scenario() -> None:
        async with Client(server) as client:
            tools_result = await client.list_tools()
            tools = {t.name: t for t in tools_result.tools}
            assert "review_case" in tools
            assert "flag_case" in tools
            assert "list_cases" in tools
            assert "list_flagged" in tools

            review_meta = (tools["review_case"].meta or {}).get("ui", {})
            assert review_meta.get("resourceUri") == UI_RESOURCE_URI

            flag_meta = (tools["flag_case"].meta or {}).get("ui", {})
            assert flag_meta.get("visibility") == ["app"]

            res = await client.read_resource(UI_RESOURCE_URI)
            assert res.contents
            content = res.contents[0]
            assert content.mime_type == "text/html;profile=mcp-app"
            assert "ui/initialize" in content.text
            assert "innerHTML" not in content.text

            # review_case detects unlinked evidence ref
            reviewed = await client.call_tool("review_case", {"case_id": "L3A_MOCK_001"})
            assert not reviewed.is_error
            sc = reviewed.structured_content
            assert sc is not None
            assert sc["unlinked_evidence_count"] == 1
            by_ref = {x["evidence_ref"]: x for x in sc["evidence_refs"]}
            assert by_ref["ev_TEST_linked_ref_12345678901234"]["linked"] is True
            assert by_ref["ev_TEST_unlinked_ref_123456789012"]["linked"] is False

            # Path traversal rejected
            bad = await client.call_tool("review_case", {"case_id": "../secrets"})
            assert bad.is_error

            # Idempotent flag_case
            f1 = await client.call_tool(
                "flag_case", {"case_id": "L3A_MOCK_001", "reason_code": "UNLINKED_EVIDENCE"}
            )
            f2 = await client.call_tool(
                "flag_case", {"case_id": "L3A_MOCK_001", "reason_code": "UNLINKED_EVIDENCE"}
            )
            assert not f1.is_error and not f2.is_error
            lines = (tmp_path / "review" / "flags.jsonl").read_text(encoding="utf-8").splitlines()
            assert len(lines) == 1

    asyncio.run(scenario())
