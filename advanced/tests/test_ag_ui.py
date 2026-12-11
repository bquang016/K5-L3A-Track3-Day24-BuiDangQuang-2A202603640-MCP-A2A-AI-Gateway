from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx2

from advanced.ag_ui.app import build_agui_app
from student_agent.workflow import solve_case

REPO_ROOT = Path(__file__).resolve().parents[2]


class _StubGateway:
    async def list_tools(self) -> list[str]:
        return ["get_order", "get_refunds", "get_payments", "get_policy"]

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        del case_id, arguments
        if tool_name == "get_order":
            return {
                "schema_version": "day24-mcp-evidence-v1",
                "evidence_ref": "ev_STUB_order_123456789012345678",
                "result_hash": "sha256:" + "a" * 64,
                "domain": "order",
                "data": {"order_id": "ord_1", "order_status": "canceled", "customer_id": "cust_1"},
            }
        if tool_name == "get_refunds":
            return {
                "schema_version": "day24-mcp-evidence-v1",
                "evidence_ref": "ev_STUB_refunds_1234567890123456",
                "result_hash": "sha256:" + "b" * 64,
                "domain": "refund",
                "data": {"order_id": "ord_1", "found": True, "refunds": []},
            }
        if tool_name == "get_payments":
            return {
                "schema_version": "day24-mcp-evidence-v1",
                "evidence_ref": "ev_STUB_payments_123456789012345",
                "result_hash": "sha256:" + "c" * 64,
                "domain": "payment",
                "data": {
                    "order_id": "ord_1",
                    "found": True,
                    "payments": [
                        {
                            "payment_reference": "pay_1",
                            "authorization_id": "auth_1",
                            "payment_sequential": 1,
                            "payment_value": 56.47,
                            "status": "captured",
                        }
                    ],
                },
            }
        return {
            "schema_version": "day24-mcp-evidence-v1",
            "evidence_ref": "ev_STUB_policy_12345678901234567",
            "result_hash": "sha256:" + "d" * 64,
            "domain": "policy",
            "data": {"topic": "refund"},
        }


def _parse_sse(raw: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for frame in raw.split("\n\n"):
        for line in frame.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
    return events


def _apply_patches(snapshot: dict[str, Any], deltas: list[list[dict[str, Any]]]) -> dict[str, Any]:
    state = json.loads(json.dumps(snapshot))
    for ops in deltas:
        for op in ops:
            if op["op"] == "add" and op["path"] == "/timeline/-":
                state["timeline"].append(op["value"])
            elif op["op"] == "replace" and op["path"] == "/output":
                state["output"] = op["value"]
            elif op["op"] == "replace" and op["path"] == "/status":
                state["status"] = op["value"]
    return state


def test_agui_event_order_state_deltas_and_followup() -> None:
    app = build_agui_app(REPO_ROOT, solver=solve_case, gateway_factory=_StubGateway)

    async def scenario() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/api/agent",
                json={
                    "threadId": "t1",
                    "runId": "r1",
                    "messages": [{"id": "u1", "role": "user", "content": "L3A_MOCK_001"}],
                    "state": {},
                    "tools": [],
                    "context": [],
                    "forwardedProps": {"case_id": "L3A_MOCK_001"},
                },
            )
            assert resp.status_code == 200
            events = _parse_sse(resp.text)
            types = [e["type"] for e in events]
            assert types[0] == "RUN_STARTED"
            assert types[-1] == "RUN_FINISHED"
            assert "RUN_ERROR" not in types

            # Check tool call lifecycle
            tc_seq: dict[str, list[str]] = {}
            for e in events:
                if e["type"].startswith("TOOL_CALL_"):
                    tc_seq.setdefault(e["toolCallId"], []).append(e["type"])
            assert tc_seq
            for seq in tc_seq.values():
                assert seq == [
                    "TOOL_CALL_START",
                    "TOOL_CALL_ARGS",
                    "TOOL_CALL_END",
                    "TOOL_CALL_RESULT",
                ]

            # Check STEP_STARTED / STEP_FINISHED pairing
            open_steps: list[str] = []
            for e in events:
                if e["type"] == "STEP_STARTED":
                    open_steps.append(e["stepName"])
                elif e["type"] == "STEP_FINISHED":
                    assert e["stepName"] in open_steps
                    open_steps.remove(e["stepName"])
            assert not open_steps

            # Check TEXT_MESSAGE lifecycle
            msg_seq: dict[str, list[str]] = {}
            for e in events:
                if e["type"].startswith("TEXT_MESSAGE_"):
                    msg_seq.setdefault(e["messageId"], []).append(e["type"])
            assert msg_seq
            for seq in msg_seq.values():
                assert seq[0] == "TEXT_MESSAGE_START"
                assert seq[-1] == "TEXT_MESSAGE_END"
                assert "TEXT_MESSAGE_CONTENT" in seq[1:-1]

            # Check STATE_SNAPSHOT + STATE_DELTA reconstruction
            snapshots = [e["snapshot"] for e in events if e["type"] == "STATE_SNAPSHOT"]
            deltas = [e["delta"] for e in events if e["type"] == "STATE_DELTA"]
            assert len(snapshots) == 1
            final_state = _apply_patches(snapshots[0], deltas)
            assert final_state["status"] == "done"
            assert final_state["output"]["case_id"] == "L3A_MOCK_001"
            tl_types = {item["event_type"] for item in final_state["timeline"]}
            for required in (
                "case_received",
                "task_assigned",
                "handoff",
                "verification_completed",
                "case_finalized",
            ):
                assert required in tl_types

            # Follow-up chat in same threadId answered from stored output
            resp2 = await client.post(
                "/api/agent",
                json={
                    "threadId": "t1",
                    "runId": "r2",
                    "messages": [{"id": "u2", "role": "user", "content": "Hoàn bao nhiêu?"}],
                    "state": final_state,
                    "tools": [],
                    "context": [],
                    "forwardedProps": {},
                },
            )
            ev2 = _parse_sse(resp2.text)
            assert ev2[0]["type"] == "RUN_STARTED"
            assert ev2[-1]["type"] == "RUN_FINISHED"
            text = "".join(e["delta"] for e in ev2 if e["type"] == "TEXT_MESSAGE_CONTENT")
            assert "56.47" in text

    asyncio.run(scenario())


def test_agui_solver_exception_ends_with_run_error() -> None:
    async def broken_solver(case: dict[str, Any], gateway: Any, trace: Any) -> dict[str, Any]:
        del case, gateway, trace
        raise NotImplementedError("boom")

    app = build_agui_app(REPO_ROOT, solver=broken_solver, gateway_factory=_StubGateway)

    async def scenario() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/api/agent",
                json={
                    "threadId": "t_err",
                    "runId": "r_err",
                    "messages": [{"id": "u1", "role": "user", "content": "L3A_MOCK_001"}],
                    "state": {},
                    "tools": [],
                    "context": [],
                    "forwardedProps": {"case_id": "L3A_MOCK_001"},
                },
            )
            events = _parse_sse(resp.text)
            assert events[0]["type"] == "RUN_STARTED"
            assert events[-1]["type"] == "RUN_ERROR"
            assert "NotImplementedError" in events[-1]["message"]

    asyncio.run(scenario())
