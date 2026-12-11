"""Bonus 1: MCP Apps server (`case-review`) for human-in-the-loop case review.

Reads ONLY `outputs/` and `traces/trace.jsonl`, never touches the Evidence Gateway or edits
`outputs/`. Operator flags are stored idempotently in `review/flags.jsonl`.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp import types
from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer

from student_agent.cases import CASE_ID_PATTERN

REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
UI_RESOURCE_URI = "ui://case-review/review.html"


def _validate_case_id(case_id: str) -> str:
    if not CASE_ID_PATTERN.fullmatch(case_id):
        raise ValueError(f"invalid case_id: {case_id!r}")
    return case_id


def _validate_reason_code(reason_code: str) -> str:
    if not REASON_CODE_PATTERN.fullmatch(reason_code):
        raise ValueError(f"invalid reason_code: {reason_code!r}")
    return reason_code


def _load_trace_for_case(trace_path: Path, case_id: str) -> list[dict[str, Any]]:
    if not trace_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in trace_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        ev = json.loads(line)
        if ev.get("case_id") == case_id:
            events.append(ev)
    return events


def _read_flags(flags_path: Path) -> list[dict[str, Any]]:
    if not flags_path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in flags_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(json.loads(line))
    return records


def build_case_review_server(root: Path) -> MCPServer:
    root = root.resolve()
    outputs_dir = root / "outputs"
    trace_path = root / "traces" / "trace.jsonl"
    flags_path = root / "review" / "flags.jsonl"
    html_path = Path(__file__).with_name("review.html")

    apps = Apps()
    apps.add_html_resource(
        UI_RESOURCE_URI,
        html_path.read_text(encoding="utf-8"),
        name="case_review_ui",
        title="Case Review UI",
        description="Interactive human-in-the-loop review view for Day 24 case outputs and traces.",
    )

    @apps.tool(resource_uri=UI_RESOURCE_URI)
    def review_case(case_id: str) -> types.CallToolResult:
        """Load one case's output, trace timeline, and evidence-to-trace linkage."""
        cid = _validate_case_id(case_id)
        out_path = outputs_dir / f"{cid}.json"
        if not out_path.is_file():
            raise ValueError(f"case output not found: {cid}")
        output = json.loads(out_path.read_text(encoding="utf-8"))
        trace_events = _load_trace_for_case(trace_path, cid)

        consumed_by: dict[str, list[str]] = {}
        timeline: list[dict[str, Any]] = []
        for ev in trace_events:
            timeline.append(
                {
                    "actor": ev.get("actor"),
                    "event_type": ev.get("event_type"),
                    "decision_code": ev.get("decision_code"),
                    "occurred_at": ev.get("occurred_at"),
                }
            )
            if ev.get("event_type") == "tool_result_consumed":
                actor = str(ev.get("actor") or "")
                for ref in ev.get("evidence_refs") or []:
                    consumed_by.setdefault(ref, [])
                    if actor and actor not in consumed_by[ref]:
                        consumed_by[ref].append(actor)

        evidence_summary = [
            {
                "evidence_ref": ref,
                "consumed_by": consumed_by.get(ref, []),
                "linked": bool(consumed_by.get(ref)),
            }
            for ref in output.get("evidence_refs", [])
        ]
        unlinked_count = sum(not item["linked"] for item in evidence_summary)

        structured = {
            "case_id": cid,
            "assessment": output.get("assessment", {}),
            "financial_resolution": output.get("financial_resolution", {}),
            "responsible_parties": output.get("root_cause_analysis", {}).get(
                "responsible_parties", []
            ),
            "data_conflicts": output.get("data_conflicts", []),
            "timeline": timeline,
            "evidence_refs": evidence_summary,
            "unlinked_evidence_count": unlinked_count,
        }
        assessment = structured["assessment"]
        fin = structured["financial_resolution"]
        summary_text = (
            f"Case {cid}: primary_issue={assessment.get('primary_issue')}, "
            f"status={assessment.get('case_status')}, "
            f"confidence={assessment.get('confidence')}, "
            f"refund={fin.get('recommended_refund_brl')} BRL, "
            f"evidence_refs={len(evidence_summary)} (unlinked={unlinked_count}), "
            f"trace_events={len(timeline)}."
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=summary_text)],
            structured_content=structured,
        )

    @apps.tool(resource_uri=UI_RESOURCE_URI, visibility=["app"])
    def flag_case(case_id: str, reason_code: str) -> dict[str, Any]:
        """Idempotently flag a case for manual follow-up in review/flags.jsonl (UI-only)."""
        cid = _validate_case_id(case_id)
        code = _validate_reason_code(reason_code)
        existing = _read_flags(flags_path)
        for rec in existing:
            if rec.get("case_id") == cid and rec.get("reason_code") == code:
                return {"flagged": True, "created": False, "record": rec}
        record = {
            "case_id": cid,
            "reason_code": code,
            "flagged_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        flags_path.parent.mkdir(parents=True, exist_ok=True)
        with flags_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        return {"flagged": True, "created": True, "record": record}

    server = MCPServer("case-review", extensions=[apps])

    @server.tool()
    def list_cases() -> list[str]:
        """List all available case_ids in outputs/."""
        if not outputs_dir.is_dir():
            return []
        return sorted(p.stem for p in outputs_dir.glob("*.json") if CASE_ID_PATTERN.fullmatch(p.stem))

    @server.tool()
    def list_flagged() -> list[dict[str, Any]]:
        """List all operator-flagged cases from review/flags.jsonl."""
        return _read_flags(flags_path)

    return server


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Run the Day 24 MCP Apps case-review server")
    ap.add_argument("--root", default=".", help="Repository root containing outputs/ and traces/")
    ap.add_argument("--transport", default="stdio", choices=["stdio", "streamable-http"])
    args = ap.parse_args()
    srv = build_case_review_server(Path(args.root))
    srv.run(transport=args.transport)
