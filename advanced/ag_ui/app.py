"""Bonus 2: AG-UI SSE backend wrapping `solve_case` without modifying it.

Streams live MCP tool calls (`TOOL_CALL_*`), agent handoffs (`STEP_*`), trace timeline
(`STATE_SNAPSHOT` / `STATE_DELTA`), and follow-up Q&A (`TEXT_MESSAGE_*`) over SSE.
Demo traces are written to `traces/agui-trace.jsonl` so submission traces stay untouched.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import ag_ui.core as agc
from ag_ui.encoder import EventEncoder
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, StreamingResponse
from starlette.routing import Route

from student_agent.cases import CASE_ID_PATTERN, load_case_set
from student_agent.config import Settings
from student_agent.contracts import Contracts
from student_agent.llm_gateway import LLMGateway, build_llm_gateway_from_env
from student_agent.mcp_gateway import connect_gateway
from student_agent.resilience import ResilientGateway, ToolOutcome
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

SolverFn = Callable[[dict[str, Any], Any, Any], Awaitable[dict[str, Any]]]
GatewayFactory = Callable[[], Any]
_CASE_IN_TEXT = re.compile(r"\b(L3[AB]_[A-Z0-9_-]{3,40})\b")


class ObservingGateway:
    """Wrapper around ResilientGateway that emits AG-UI TOOL_CALL_* events."""

    def __init__(self, inner: Any, queue: asyncio.Queue[agc.BaseEvent | None]) -> None:
        self._inner = inner
        self._queue = queue

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        tc_id = f"tc_{uuid.uuid4().hex[:12]}"
        self._queue.put_nowait(
            agc.ToolCallStartEvent(tool_call_id=tc_id, tool_call_name=tool_name)
        )
        self._queue.put_nowait(
            agc.ToolCallArgsEvent(
                tool_call_id=tc_id,
                delta=json.dumps({"case_id": case_id, **arguments}, ensure_ascii=False),
            )
        )
        self._queue.put_nowait(agc.ToolCallEndEvent(tool_call_id=tc_id))
        evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
        summary = {
            "evidence_ref": evidence.get("evidence_ref"),
            "domain": evidence.get("domain"),
            "found": evidence.get("data", {}).get("found", True)
            if isinstance(evidence.get("data"), dict)
            else True,
        }
        self._queue.put_nowait(
            agc.ToolCallResultEvent(
                message_id=f"msg_{uuid.uuid4().hex[:12]}",
                tool_call_id=tc_id,
                content=json.dumps(summary, ensure_ascii=False),
                role="tool",
            )
        )
        return evidence

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        return await self._inner.try_call(tool_name, case_id=case_id, **arguments)

    def forget_case(self, case_id: str) -> None:
        if hasattr(self._inner, "forget_case"):
            self._inner.forget_case(case_id)


class ObservingTrace:
    """Wrapper around TraceWriter that mirrors events into STEP_* and STATE_DELTA."""

    def __init__(self, inner: TraceWriter, queue: asyncio.Queue[agc.BaseEvent | None]) -> None:
        self._inner = inner
        self._queue = queue
        self._active_steps: set[str] = set()

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        ev_type = event["event_type"]
        actor = event["actor"]
        target = event.get("target")

        if ev_type == "task_assigned" and target:
            self._active_steps.add(target)
            self._queue.put_nowait(agc.StepStartedEvent(step_name=target))
        elif ev_type == "handoff" and actor in self._active_steps:
            self._active_steps.discard(actor)
            self._queue.put_nowait(agc.StepFinishedEvent(step_name=actor))

        timeline_item = {
            "event_type": ev_type,
            "actor": actor,
            "target": target,
            "decision_code": event.get("decision_code"),
            "tool_name": event.get("tool_name"),
            "evidence_refs": event.get("evidence_refs", []),
            "occurred_at": event["occurred_at"],
        }
        self._queue.put_nowait(
            agc.StateDeltaEvent(
                delta=[{"op": "add", "path": "/timeline/-", "value": timeline_item}]
            )
        )
        return event


def _answer_followup_rules(question: str, output: dict[str, Any]) -> str:
    q = question.lower()
    cid = output["case_id"]
    a = output["assessment"]
    fin = output["financial_resolution"]
    parties = output["root_cause_analysis"]["responsible_parties"]
    refs = output["evidence_refs"]
    conflicts = output["data_conflicts"]

    if any(k in q for k in ("hoàn", "tiền", "refund", "brl", "bao nhiêu", "amount")):
        lines = fin.get("refund_lines") or []
        detail = ", ".join(f"{x['reason_code']}={x['amount_brl']} BRL ({x['entity_id']})" for x in lines)
        return (
            f"Case {cid}: số tiền hoàn đề xuất là {fin['recommended_refund_brl']} BRL"
            + (f" ({detail})." if detail else " (không phát sinh hoàn tiền).")
        )
    if any(k in q for k in ("ai", "trách nhiệm", "responsible", "party", "bên nào", "who")):
        p_str = ", ".join(
            f"{p['party_type']}" + (f" ({p['party_id']})" if p.get("party_id") else "")
            for p in parties
        )
        return f"Case {cid}: bên chịu trách nhiệm là {p_str or 'unknown'}."
    if any(k in q for k in ("bằng chứng", "evidence", "ref")):
        return f"Case {cid}: trích dẫn {len(refs)} evidence_ref: {', '.join(refs)}."
    if any(k in q for k in ("xung đột", "conflict")):
        if not conflicts:
            return f"Case {cid}: không có xung đột nguồn dữ liệu."
        return f"Case {cid}: có {len(conflicts)} xung đột nguồn: {json.dumps(conflicts, ensure_ascii=False)}."
    return (
        f"Case {cid}: primary_issue={a['primary_issue']}, case_status={a['case_status']}, "
        f"confidence={a['confidence']}, recommended_refund_brl={fin['recommended_refund_brl']} BRL, "
        f"actions={', '.join(output['resolution_actions'])}."
    )


async def _answer_followup(question: str, output: dict[str, Any], llm: LLMGateway) -> str:
    compact = json.dumps(output, ensure_ascii=False)
    res = await llm.complete(
        system=(
            "Answer the user's question strictly from the provided case output JSON. "
            "Do not invent facts or evidence refs. Be concise."
        ),
        prompt=f"Output:\n{compact}\n\nQuestion: {question}",
        fallback=lambda: _answer_followup_rules(question, output),
    )
    return str(res.text)


def _extract_case_id(payload: dict[str, Any]) -> str | None:
    fwd = payload.get("forwardedProps") or {}
    if isinstance(fwd, dict) and isinstance(fwd.get("case_id"), str):
        cand = fwd["case_id"].strip()
        if CASE_ID_PATTERN.fullmatch(cand):
            return cand
    messages = payload.get("messages") or []
    if messages:
        last = messages[-1]
        content = str(last.get("content") or "")
        match = _CASE_IN_TEXT.search(content)
        if match:
            return match.group(1)
    return None


def _last_user_message(payload: dict[str, Any]) -> str:
    for msg in reversed(payload.get("messages") or []):
        if msg.get("role") == "user":
            return str(msg.get("content") or "").strip()
    return ""


def _emit_text_events(text: str) -> list[agc.BaseEvent]:
    msg_id = f"msg_{uuid.uuid4().hex[:12]}"
    return [
        agc.TextMessageStartEvent(message_id=msg_id, role="assistant"),
        agc.TextMessageContentEvent(message_id=msg_id, delta=text),
        agc.TextMessageEndEvent(message_id=msg_id),
    ]


def build_agui_app(
    root: Path,
    *,
    solver: SolverFn = solve_case,
    gateway_factory: GatewayFactory | None = None,
    llm_gateway: LLMGateway | None = None,
) -> Starlette:
    root = root.resolve()
    contracts = Contracts(root / "contracts" / "schemas")
    trace_path = root / "traces" / "agui-trace.jsonl"
    html_path = Path(__file__).with_name("index.html")
    thread_outputs: dict[str, dict[str, Any]] = {}
    llm = llm_gateway or build_llm_gateway_from_env()
    encoder = EventEncoder()

    async def index(_request: Request) -> HTMLResponse:
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    async def run_agent(request: Request) -> StreamingResponse:
        payload = await request.json()
        thread_id = str(payload.get("threadId") or f"thread_{uuid.uuid4().hex[:8]}")
        run_id = str(payload.get("runId") or f"run_{uuid.uuid4().hex[:8]}")

        async def event_stream() -> AsyncIterator[str]:
            yield encoder.encode(agc.RunStartedEvent(thread_id=thread_id, run_id=run_id))
            try:
                requested_case_id = _extract_case_id(payload)
                user_text = _last_user_message(payload)

                # Follow-up chat on an already-investigated case in this thread
                if not requested_case_id and thread_id in thread_outputs:
                    answer = await _answer_followup(user_text, thread_outputs[thread_id], llm)
                    for ev in _emit_text_events(answer):
                        yield encoder.encode(ev)
                    yield encoder.encode(agc.RunFinishedEvent(thread_id=thread_id, run_id=run_id))
                    return

                if not requested_case_id:
                    raise ValueError("Please provide a valid case_id (e.g. L3A_MOCK_021).")

                case_set = load_case_set(root)
                if requested_case_id not in case_set.cases:
                    raise ValueError(f"Unknown case_id: {requested_case_id}")
                case = case_set.cases[requested_case_id]

                yield encoder.encode(
                    agc.StateSnapshotEvent(
                        snapshot={
                            "status": "running",
                            "case_id": requested_case_id,
                            "timeline": [],
                            "output": None,
                        }
                    )
                )

                queue: asyncio.Queue[agc.BaseEvent | None] = asyncio.Queue()
                trace_writer = TraceWriter(trace_path, contracts)
                obs_trace = ObservingTrace(trace_writer, queue)

                async def worker() -> dict[str, Any]:
                    try:
                        obs_trace.emit(
                            case_id=requested_case_id,
                            event_type="case_received",
                            actor="coordinator",
                        )
                        if gateway_factory is not None:
                            raw_gw = gateway_factory()
                            gw = (
                                raw_gw
                                if isinstance(raw_gw, ResilientGateway)
                                else ResilientGateway(raw_gw)
                            )
                            obs_gw = ObservingGateway(gw, queue)
                            output = await solver(case, obs_gw, obs_trace)
                        else:
                            settings = Settings.load(root)
                            async with connect_gateway(
                                settings.mcp_endpoint, settings.team_api_key, contracts
                            ) as raw:
                                gw = ResilientGateway(raw)
                                obs_gw = ObservingGateway(gw, queue)
                                output = await solver(case, obs_gw, obs_trace)
                        obs_trace.emit(
                            case_id=requested_case_id,
                            event_type="case_finalized",
                            actor="coordinator",
                        )
                        return output
                    finally:
                        queue.put_nowait(None)

                task = asyncio.create_task(worker())
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    yield encoder.encode(item)

                output = await task
                thread_outputs[thread_id] = output

                yield encoder.encode(
                    agc.StateDeltaEvent(
                        delta=[
                            {"op": "replace", "path": "/output", "value": output},
                            {"op": "replace", "path": "/status", "value": "done"},
                        ]
                    )
                )
                summary = _answer_followup_rules("summary", output)
                for ev in _emit_text_events(summary):
                    yield encoder.encode(ev)
                yield encoder.encode(agc.RunFinishedEvent(thread_id=thread_id, run_id=run_id))
            except Exception as exc:
                yield encoder.encode(
                    agc.RunErrorEvent(
                        message=f"{type(exc).__name__}: {exc}",
                        code=type(exc).__name__,
                    )
                )

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    return Starlette(
        routes=[
            Route("/", index, methods=["GET"]),
            Route("/api/agent", run_agent, methods=["POST"]),
        ]
    )


if __name__ == "__main__":
    import argparse
    import uvicorn

    ap = argparse.ArgumentParser(description="Run the Day 24 AG-UI demo web app")
    ap.add_argument("--root", default=".")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8012)
    args = ap.parse_args()
    app = build_agui_app(Path(args.root))
    uvicorn.run(app, host=args.host, port=args.port)
