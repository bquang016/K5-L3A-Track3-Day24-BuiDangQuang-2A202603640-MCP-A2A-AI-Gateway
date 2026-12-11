"""Multi-agent complaint investigation workflow for Day 24 (Track 3, L3A).

Architecture:
- Coordinator: triages customer complaint via LLMGateway (with deterministic rule fallback),
  dispatches specialist agents, assembles the draft output.
- Specialist agents (each restricted to its own MCP tools):
  - order-agent: get_order, get_order_items
  - payment-agent: get_payments
  - shipment-agent: get_shipment
  - refund-agent: get_refunds
  - policy-agent: get_policy
- Verifier: no MCP tools; validates cross-field, financial, entity, and evidence invariants
  before finalizing and emits ``verification_completed``.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .llm_gateway import LLMGateway, build_llm_gateway_from_env, json_object_validator
from .resilience import ResilientGateway
from .trace import TraceWriter

_LLM_GATEWAY: LLMGateway | None = None

_PAYMENT_KEYWORDS = (
    "twice",
    "double charge",
    "charged more",
    "more than one charge",
    "several payments",
    "does not match",
    "payment",
    "overcharge",
)
_DELIVERY_KEYWORDS = (
    "late",
    "promised date",
    "never received",
    "arrived",
    "shipping",
    "package",
    "delivery",
)
_REFUND_KEYWORDS = ("refund", "canceled", "cancelled", "unavailable", "out of stock")


def _get_llm_gateway() -> LLMGateway:
    global _LLM_GATEWAY
    if _LLM_GATEWAY is None:
        _LLM_GATEWAY = build_llm_gateway_from_env()
    return _LLM_GATEWAY


def _classify_complaint_rules(message: str) -> str:
    text = message.lower()
    if any(kw in text for kw in _PAYMENT_KEYWORDS):
        return "payment"
    if any(kw in text for kw in _DELIVERY_KEYWORDS):
        return "delivery"
    if any(kw in text for kw in _REFUND_KEYWORDS):
        return "refund_or_status"
    return "general"


def _parse_date(ts: str) -> date:
    return date.fromisoformat(ts.strip()[:10])


def _parse_datetime(ts: str) -> datetime:
    cleaned = ts.strip().replace(" ", "T")
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1]
    return datetime.fromisoformat(cleaned)


def _unique_preserve(values: list[str]) -> list[str]:
    return list(dict.fromkeys(v for v in values if v))


class _CaseContext:
    """Per-case trace and evidence tracker; ensures every cited ref is traced."""

    def __init__(self, case_id: str, gateway: ResilientGateway, trace: TraceWriter) -> None:
        self.case_id = case_id
        self.gateway = gateway
        self.trace = trace
        self.consumed_refs: list[str] = []

    def assign(self, target: str, decision_code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="task_assigned",
            actor="coordinator",
            target=target,
            decision_code=decision_code,
        )

    def handoff(self, actor: str, decision_code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="handoff",
            actor=actor,
            target="coordinator",
            decision_code=decision_code,
        )

    async def call_tool(self, actor: str, tool_name: str, **args: str) -> dict[str, Any]:
        evidence = await self.gateway.call(tool_name, case_id=self.case_id, **args)
        ref = evidence["evidence_ref"]
        self.consumed_refs.append(ref)
        self.trace.emit(
            case_id=self.case_id,
            event_type="tool_result_consumed",
            actor=actor,
            tool_name=tool_name,
            evidence_refs=[ref],
        )
        return evidence

    def policy_decided(self, decision_code: str, evidence_ref: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="policy_decided",
            actor="policy-agent",
            decision_code=decision_code,
            evidence_refs=[evidence_ref],
        )


def _find_duplicate_captures(payments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return extra captured payments sharing (authorization_id, payment_value)."""
    captured = [p for p in payments if p.get("status") == "captured"]
    groups: dict[tuple[str, float], list[dict[str, Any]]] = defaultdict(list)
    for p in captured:
        auth_id = str(p.get("authorization_id") or "")
        amount = round(float(p.get("payment_value", 0.0)), 2)
        if auth_id:
            groups[(auth_id, amount)].append(p)
    duplicates: list[dict[str, Any]] = []
    for group in groups.values():
        if len(group) > 1:
            ordered = sorted(group, key=lambda x: int(x.get("payment_sequential", 0)))
            duplicates.extend(ordered[1:])
    return duplicates


def _verify_and_finalize(
    output: dict[str, Any], consumed_refs: list[str], trace: TraceWriter
) -> dict[str, Any]:
    """Verifier agent: checks invariants without calling MCP; downgrades on violation."""
    cid = output["case_id"]
    issues: list[str] = []

    consumed_set = set(consumed_refs)
    cited = output["evidence_refs"]
    if not cited or any(ref not in consumed_set for ref in cited):
        issues.append("UNTRACED_EVIDENCE_REF")

    fin = output["financial_resolution"]
    rec_refund = round(float(fin["recommended_refund_brl"]), 2)
    lines_total = round(sum(float(line["amount_brl"]) for line in fin["refund_lines"]), 2)
    if abs(rec_refund - lines_total) > 0.01:
        issues.append("REFUND_TOTAL_MISMATCH")

    assessment = output["assessment"]
    status = assessment["case_status"]
    primary = assessment["primary_issue"]
    conf = float(assessment["confidence"])

    if not (0.0 <= conf <= 1.0):
        issues.append("CONFIDENCE_OUT_OF_RANGE")
    if status == "no_action" and (rec_refund > 0 or fin["refund_lines"]):
        issues.append("NO_ACTION_WITH_REFUND")
    if status == "action_required" and not output["resolution_actions"]:
        issues.append("ACTION_REQUIRED_WITHOUT_ACTIONS")
    if primary == "insufficient_evidence" and (conf > 0.35 or rec_refund > 0):
        issues.append("INSUFFICIENT_EVIDENCE_INVARIANT")
    if primary == "late_delivery_seller":
        seller_ids = set(output["affected_entities"]["seller_ids"])
        resp_sellers = {
            p["party_id"]
            for p in output["root_cause_analysis"]["responsible_parties"]
            if p["party_type"] == "seller" and p["party_id"]
        }
        if seller_ids and not resp_sellers.issubset(seller_ids):
            issues.append("SELLER_RESPONSIBILITY_MISMATCH")

    if issues:
        # Downgrade rather than fabricating a clean-looking result
        output["assessment"]["case_status"] = "needs_investigation"
        output["assessment"]["confidence"] = 0.25
        output["financial_resolution"]["recommended_refund_brl"] = 0.0
        output["financial_resolution"]["refund_lines"] = []
        output["resolution_actions"] = ["ESCALATE_TO_MANUAL_REVIEW"]
        valid_refs = _unique_preserve([r for r in cited if r in consumed_set])
        output["evidence_refs"] = valid_refs
        code = f"DOWNGRADED_{issues[0]}"[:80]
        trace.emit(
            case_id=cid,
            event_type="verification_completed",
            actor="verifier",
            decision_code=code,
            evidence_refs=valid_refs[:20],
            attributes={"downgraded": True, "issue_count": len(issues)},
        )
        return output

    trace.emit(
        case_id=cid,
        event_type="verification_completed",
        actor="verifier",
        decision_code="PASS",
        evidence_refs=cited[:20],
        attributes={"primary_issue": primary, "case_status": status},
    )
    return output


def _build_output(
    *,
    case_id: str,
    primary_issue: str,
    case_status: str,
    confidence: float,
    order_ids: list[str] | None = None,
    item_ids: list[str] | None = None,
    seller_ids: list[str] | None = None,
    payment_references: list[str] | None = None,
    shipment_ids: list[str] | None = None,
    cause_code: str,
    responsible_parties: list[dict[str, str | None]],
    evidence_refs: list[str],
    data_conflicts: list[dict[str, Any]] | None = None,
    recommended_refund_brl: float = 0.0,
    refund_lines: list[dict[str, Any]] | None = None,
    resolution_actions: list[str],
) -> dict[str, Any]:
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {
            "primary_issue": primary_issue,
            "case_status": case_status,
            "confidence": round(confidence, 2),
        },
        "affected_entities": {
            "order_ids": _unique_preserve(order_ids or []),
            "item_ids": _unique_preserve(item_ids or []),
            "seller_ids": _unique_preserve(seller_ids or []),
            "payment_references": _unique_preserve(payment_references or []),
            "shipment_ids": _unique_preserve(shipment_ids or []),
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": cause_code, "rank": 1}],
            "responsible_parties": responsible_parties,
        },
        "evidence_refs": _unique_preserve(evidence_refs)[:30],
        "data_conflicts": data_conflicts or [],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": round(recommended_refund_brl, 2),
            "refund_lines": refund_lines or [],
        },
        "resolution_actions": _unique_preserve(resolution_actions),
    }


async def _fetch_policy(ctx: _CaseContext, topic: str, decision_code: str) -> dict[str, Any]:
    ctx.assign("policy-agent", f"FETCH_POLICY_{topic.upper()}")
    ev = await ctx.call_tool("policy-agent", "get_policy", topic=topic)
    ctx.policy_decided(decision_code, ev["evidence_ref"])
    ctx.handoff("policy-agent", f"POLICY_{topic.upper()}_APPLIED")
    return ev


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Investigate one e-commerce complaint using coordinated specialist agents."""
    cid = case["case_id"]
    ctx = _CaseContext(cid, gateway, trace)

    # 0. Coordinator triage (optional LLM via LLMGateway, deterministic keyword fallback)
    ref_orders = case.get("referenced_order_ids") or []
    order_id = ref_orders[0] if ref_orders else None
    llm = _get_llm_gateway()
    triage = await llm.complete(
        system=(
            "Classify the e-commerce complaint into one category: "
            "payment, delivery, refund_or_status, or general. "
            'Reply with one JSON object: {"category": "..."}.'
        ),
        prompt=case.get("customer_message", ""),
        validate=json_object_validator("category"),
        fallback=lambda: {"category": _classify_complaint_rules(case.get("customer_message", ""))},
        idempotency_key=f"triage_{cid}",
    )
    complaint_hint = str(triage.parsed.get("category", "general"))

    if not order_id:
        draft = _build_output(
            case_id=cid,
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.2,
            cause_code="MISSING_ORDER_REFERENCE",
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            evidence_refs=[],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )
        return _verify_and_finalize(draft, ctx.consumed_refs, trace)

    # 1. Order agent: look up order
    ctx.assign("order-agent", "LOOKUP_ORDER")
    order_ev = await ctx.call_tool("order-agent", "get_order", order_id=order_id)
    order_data = order_ev["data"]
    if not order_data.get("found", True):
        ctx.handoff("order-agent", "ORDER_NOT_FOUND")
        draft = _build_output(
            case_id=cid,
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.25,
            cause_code="ORDER_NOT_FOUND_IN_RECORDS",
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            evidence_refs=[order_ev["evidence_ref"]],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )
        return _verify_and_finalize(draft, ctx.consumed_refs, trace)

    order_status = str(order_data.get("order_status", ""))
    customer_id = order_data.get("customer_id")
    ctx.handoff("order-agent", f"ORDER_FOUND_{order_status.upper()}")

    # 2. Branch A: Canceled orders -> check refunds first, then payments if no refund exists
    if order_status == "canceled":
        ctx.assign("refund-agent", "CHECK_REFUNDS")
        refund_ev = await ctx.call_tool("refund-agent", "get_refunds", order_id=order_id)
        refunds = refund_ev["data"].get("refunds") or []

        failed_refunds = [r for r in refunds if r.get("status") == "failed"]
        pending_refunds = [r for r in refunds if r.get("status") == "pending"]

        if failed_refunds:
            ctx.handoff("refund-agent", "REFUND_FAILED_FOUND")
            policy_ev = await _fetch_policy(ctx, "refund_sla", "APPLY_REFUND_SLA_FAILED")
            rf = failed_refunds[0]
            amount = round(float(rf["amount"]), 2)
            pay_refs = [str(rf["payment_reference"])] if rf.get("payment_reference") else []
            draft = _build_output(
                case_id=cid,
                primary_issue="refund_failed",
                case_status="action_required",
                confidence=0.95,
                order_ids=[order_id],
                payment_references=pay_refs,
                cause_code="PAYMENT_PROVIDER_REFUND_FAILURE",
                responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                evidence_refs=[
                    order_ev["evidence_ref"],
                    refund_ev["evidence_ref"],
                    policy_ev["evidence_ref"],
                ],
                recommended_refund_brl=amount,
                refund_lines=[
                    {
                        "reason_code": "REISSUE_FAILED_REFUND",
                        "amount_brl": amount,
                        "entity_id": rf["refund_id"],
                    }
                ],
                resolution_actions=["REISSUE_REFUND", "NOTIFY_CUSTOMER"],
            )
            return _verify_and_finalize(draft, ctx.consumed_refs, trace)

        if pending_refunds:
            ctx.handoff("refund-agent", "REFUND_PENDING_WITHIN_SLA")
            policy_ev = await _fetch_policy(ctx, "refund_sla", "APPLY_REFUND_SLA_PENDING")
            rf = pending_refunds[0]
            pay_refs = [str(rf["payment_reference"])] if rf.get("payment_reference") else []
            draft = _build_output(
                case_id=cid,
                primary_issue="refund_pending",
                case_status="no_action",
                confidence=0.95,
                order_ids=[order_id],
                payment_references=pay_refs,
                cause_code="REFUND_IN_PROGRESS_WITHIN_SLA",
                responsible_parties=[{"party_type": "platform", "party_id": None}],
                evidence_refs=[
                    order_ev["evidence_ref"],
                    refund_ev["evidence_ref"],
                    policy_ev["evidence_ref"],
                ],
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["INFORM_REFUND_EXPECTED_DATE", "CLOSE_NO_ACTION"],
            )
            return _verify_and_finalize(draft, ctx.consumed_refs, trace)

        # No refund exists -> check captured payments
        ctx.handoff("refund-agent", "NO_REFUND_FOUND")
        ctx.assign("payment-agent", "CHECK_CANCELED_ORDER_PAYMENTS")
        pay_ev = await ctx.call_tool("payment-agent", "get_payments", order_id=order_id)
        payments = pay_ev["data"].get("payments") or []
        captured = [p for p in payments if p.get("status") == "captured"]
        captured_total = round(sum(float(p.get("payment_value", 0.0)) for p in captured), 2)
        pay_refs = [str(p["payment_reference"]) for p in captured if p.get("payment_reference")]
        ctx.handoff("payment-agent", "CAPTURED_PAYMENTS_CONFIRMED")

        policy_ev = await _fetch_policy(ctx, "refund", "APPLY_CANCELED_REFUND_POLICY")
        draft = _build_output(
            case_id=cid,
            primary_issue="canceled_order_paid",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            payment_references=pay_refs,
            cause_code="CANCELED_ORDER_CAPTURED_PAYMENT",
            responsible_parties=[{"party_type": "platform", "party_id": None}],
            evidence_refs=[
                order_ev["evidence_ref"],
                refund_ev["evidence_ref"],
                pay_ev["evidence_ref"],
                policy_ev["evidence_ref"],
            ],
            recommended_refund_brl=captured_total,
            refund_lines=[
                {
                    "reason_code": "CANCELED_ORDER_FULL_REFUND",
                    "amount_brl": captured_total,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["ISSUE_FULL_REFUND", "NOTIFY_CUSTOMER"],
        )
        return _verify_and_finalize(draft, ctx.consumed_refs, trace)

    # 3. Branch B: Unavailable orders -> check items (may be empty) + payments + refund policy
    if order_status == "unavailable":
        ctx.assign("order-agent", "LOOKUP_UNAVAILABLE_ITEMS")
        items_ev = await ctx.call_tool("order-agent", "get_order_items", order_id=order_id)
        items = items_ev["data"].get("items") or []
        item_ids = [str(i["item_id"]) for i in items if i.get("item_id")]
        seller_ids = _unique_preserve([str(i["seller_id"]) for i in items if i.get("seller_id")])
        ctx.handoff("order-agent", "ITEMS_CHECKED")

        ctx.assign("payment-agent", "CHECK_UNAVAILABLE_ORDER_PAYMENTS")
        pay_ev = await ctx.call_tool("payment-agent", "get_payments", order_id=order_id)
        payments = pay_ev["data"].get("payments") or []
        captured = [p for p in payments if p.get("status") == "captured"]
        captured_total = round(sum(float(p.get("payment_value", 0.0)) for p in captured), 2)
        pay_refs = [str(p["payment_reference"]) for p in captured if p.get("payment_reference")]
        ctx.handoff("payment-agent", "CAPTURED_PAYMENTS_CONFIRMED")

        policy_ev = await _fetch_policy(ctx, "refund", "APPLY_UNAVAILABLE_REFUND_POLICY")
        draft = _build_output(
            case_id=cid,
            primary_issue="unavailable_order_paid",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=pay_refs,
            cause_code="UNAVAILABLE_ORDER_CAPTURED_PAYMENT",
            responsible_parties=[{"party_type": "platform", "party_id": None}],
            evidence_refs=[
                order_ev["evidence_ref"],
                items_ev["evidence_ref"],
                pay_ev["evidence_ref"],
                policy_ev["evidence_ref"],
            ],
            recommended_refund_brl=captured_total,
            refund_lines=[
                {
                    "reason_code": "UNAVAILABLE_ORDER_FULL_REFUND",
                    "amount_brl": captured_total,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["ISSUE_FULL_REFUND", "NOTIFY_CUSTOMER"],
        )
        return _verify_and_finalize(draft, ctx.consumed_refs, trace)

    # 4. Branch C: Delivered (or active) orders -> payment investigation vs delivery investigation
    if complaint_hint == "payment":
        ctx.assign("payment-agent", "CHECK_PAYMENTS")
        pay_ev = await ctx.call_tool("payment-agent", "get_payments", order_id=order_id)
        payments = pay_ev["data"].get("payments") or []
        captured = [p for p in payments if p.get("status") == "captured"]
        pay_refs = [str(p["payment_reference"]) for p in captured if p.get("payment_reference")]
        duplicates = _find_duplicate_captures(captured)

        if duplicates:
            ctx.handoff("payment-agent", "DUPLICATE_CAPTURE_DETECTED")
            policy_ev = await _fetch_policy(ctx, "payments", "APPLY_DUPLICATE_CAPTURE_POLICY")
            refund_lines = [
                {
                    "reason_code": "DUPLICATE_CAPTURE_REFUND",
                    "amount_brl": round(float(d["payment_value"]), 2),
                    "entity_id": d["payment_reference"],
                }
                for d in duplicates
            ]
            refund_total = round(sum(line["amount_brl"] for line in refund_lines), 2)
            draft = _build_output(
                case_id=cid,
                primary_issue="duplicate_charge",
                case_status="action_required",
                confidence=0.96,
                order_ids=[order_id],
                payment_references=pay_refs,
                cause_code="DUPLICATE_PAYMENT_CAPTURE",
                responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                evidence_refs=[
                    order_ev["evidence_ref"],
                    pay_ev["evidence_ref"],
                    policy_ev["evidence_ref"],
                ],
                recommended_refund_brl=refund_total,
                refund_lines=refund_lines,
                resolution_actions=["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"],
            )
            return _verify_and_finalize(draft, ctx.consumed_refs, trace)

        # Compare captured total against items price + freight
        ctx.handoff("payment-agent", "NO_DUPLICATE_AUTH_NEED_ITEMS")
        ctx.assign("order-agent", "LOOKUP_ORDER_ITEMS_FOR_TOTAL")
        items_ev = await ctx.call_tool("order-agent", "get_order_items", order_id=order_id)
        items = items_ev["data"].get("items") or []
        item_ids = [str(i["item_id"]) for i in items if i.get("item_id")]
        seller_ids = _unique_preserve([str(i["seller_id"]) for i in items if i.get("seller_id")])
        expected_total = round(
            sum(float(i.get("price", 0.0)) + float(i.get("freight_value", 0.0)) for i in items), 2
        )
        captured_total = round(sum(float(p.get("payment_value", 0.0)) for p in captured), 2)
        ctx.handoff("order-agent", "ORDER_TOTAL_COMPUTED")

        policy_ev = await _fetch_policy(ctx, "payments", "APPLY_PAYMENTS_RECONCILIATION_POLICY")
        diff = round(captured_total - expected_total, 2)

        if diff > 0.01:
            draft = _build_output(
                case_id=cid,
                primary_issue="payment_mismatch",
                case_status="action_required",
                confidence=0.95,
                order_ids=[order_id],
                item_ids=item_ids,
                seller_ids=seller_ids,
                payment_references=pay_refs,
                cause_code="PAYMENT_OVERCHARGE_EXCEEDS_ORDER_TOTAL",
                responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                evidence_refs=[
                    order_ev["evidence_ref"],
                    pay_ev["evidence_ref"],
                    items_ev["evidence_ref"],
                    policy_ev["evidence_ref"],
                ],
                recommended_refund_brl=diff,
                refund_lines=[
                    {
                        "reason_code": "PAYMENT_OVERCHARGE_REFUND",
                        "amount_brl": diff,
                        "entity_id": order_id,
                    }
                ],
                resolution_actions=["ISSUE_OVERCHARGE_REFUND", "NOTIFY_CUSTOMER"],
            )
            return _verify_and_finalize(draft, ctx.consumed_refs, trace)

        # Valid split payment (or exact match)
        draft = _build_output(
            case_id=cid,
            primary_issue="valid_split_payment",
            case_status="no_action",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=pay_refs,
            cause_code="VALID_SPLIT_PAYMENT_RECONCILED",
            responsible_parties=[{"party_type": "customer", "party_id": customer_id}],
            evidence_refs=[
                order_ev["evidence_ref"],
                pay_ev["evidence_ref"],
                items_ev["evidence_ref"],
                policy_ev["evidence_ref"],
            ],
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["EXPLAIN_SPLIT_PAYMENT", "CLOSE_NO_ACTION"],
        )
        return _verify_and_finalize(draft, ctx.consumed_refs, trace)

    # 5. Branch D: Delivery / late delivery / unsupported claim
    ctx.assign("shipment-agent", "CHECK_SHIPMENT")
    ship_ev = await ctx.call_tool("shipment-agent", "get_shipment", order_id=order_id)
    ship_data = ship_ev["data"]
    if not ship_data.get("found", True) or not ship_data.get("shipment_id"):
        ctx.handoff("shipment-agent", "SHIPMENT_NOT_FOUND")
        draft = _build_output(
            case_id=cid,
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.25,
            order_ids=[order_id],
            cause_code="SHIPMENT_RECORD_MISSING",
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            evidence_refs=[order_ev["evidence_ref"], ship_ev["evidence_ref"]],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )
        return _verify_and_finalize(draft, ctx.consumed_refs, trace)

    shipment_id = str(ship_data["shipment_id"])
    order_delivered = order_data.get("order_delivered_customer_date")
    ship_delivered = ship_data.get("delivered_at")
    estimated_str = ship_data.get("estimated_delivery_date") or order_data.get(
        "order_estimated_delivery_date"
    )
    ctx.handoff("shipment-agent", "SHIPMENT_FOUND")

    evidence_refs = [order_ev["evidence_ref"], ship_ev["evidence_ref"]]
    data_conflicts: list[dict[str, Any]] = []
    if order_delivered and ship_delivered and order_delivered != ship_delivered:
        ds_policy_ev = await _fetch_policy(ctx, "data_sources", "RESOLVE_DELIVERY_DATE_CONFLICT")
        evidence_refs.append(ds_policy_ev["evidence_ref"])
        data_conflicts.append(
            {
                "field": "delivered_at",
                "sources": ["order", "shipment"],
                "selected_source": "shipment",
                "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE",
            }
        )

    authoritative_delivered = ship_delivered or order_delivered
    late_policy_ev = await _fetch_policy(ctx, "late_delivery", "APPLY_LATE_DELIVERY_POLICY")
    evidence_refs.append(late_policy_ev["evidence_ref"])

    if not authoritative_delivered or not estimated_str:
        draft = _build_output(
            case_id=cid,
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.25,
            order_ids=[order_id],
            shipment_ids=[shipment_id],
            cause_code="MISSING_DELIVERY_TIMESTAMPS",
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            evidence_refs=evidence_refs,
            data_conflicts=data_conflicts,
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )
        return _verify_and_finalize(draft, ctx.consumed_refs, trace)

    # Calendar-day comparison for whether delivery is late
    is_late = _parse_date(authoritative_delivered) > _parse_date(estimated_str)
    if not is_late:
        draft = _build_output(
            case_id=cid,
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=0.92 if data_conflicts else 0.95,
            order_ids=[order_id],
            shipment_ids=[shipment_id],
            cause_code="DELIVERED_ON_OR_BEFORE_ESTIMATE",
            responsible_parties=[{"party_type": "customer", "party_id": customer_id}],
            evidence_refs=evidence_refs,
            data_conflicts=data_conflicts,
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["EXPLAIN_ON_TIME_DELIVERY", "CLOSE_NO_ACTION"],
        )
        return _verify_and_finalize(draft, ctx.consumed_refs, trace)

    # Late delivery: fetch items for shipping_limit_date (date + time) and total freight_value
    ctx.assign("order-agent", "LOOKUP_ITEMS_FOR_SLA_AND_FREIGHT")
    items_ev = await ctx.call_tool("order-agent", "get_order_items", order_id=order_id)
    items = items_ev["data"].get("items") or []
    item_ids = [str(i["item_id"]) for i in items if i.get("item_id")]
    seller_ids = _unique_preserve([str(i["seller_id"]) for i in items if i.get("seller_id")])
    total_freight = round(sum(float(i.get("freight_value", 0.0)) for i in items), 2)
    evidence_refs.append(items_ev["evidence_ref"])
    ctx.handoff("order-agent", "ITEMS_SLA_AND_FREIGHT_COMPUTED")

    handed_str = ship_data.get("handed_to_carrier_at")
    shipping_limits = [str(i["shipping_limit_date"]) for i in items if i.get("shipping_limit_date")]
    latest_limit_dt = max(_parse_datetime(s) for s in shipping_limits) if shipping_limits else None
    handed_dt = _parse_datetime(handed_str) if handed_str else None

    seller_late = (
        handed_dt is not None and latest_limit_dt is not None and handed_dt > latest_limit_dt
    )
    confidence = 0.92 if data_conflicts else 0.95

    if seller_late:
        resp_parties = (
            [{"party_type": "seller", "party_id": sid} for sid in seller_ids]
            if seller_ids
            else [{"party_type": "seller", "party_id": None}]
        )
        draft = _build_output(
            case_id=cid,
            primary_issue="late_delivery_seller",
            case_status="action_required",
            confidence=confidence,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            shipment_ids=[shipment_id],
            cause_code="SELLER_LATE_CARRIER_HANDOFF",
            responsible_parties=resp_parties,
            evidence_refs=evidence_refs,
            data_conflicts=data_conflicts,
            recommended_refund_brl=total_freight,
            refund_lines=[
                {
                    "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                    "amount_brl": total_freight,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=[
                "ISSUE_FREIGHT_REFUND",
                "RECORD_SELLER_SLA_BREACH",
                "NOTIFY_CUSTOMER",
            ],
        )
        return _verify_and_finalize(draft, ctx.consumed_refs, trace)

    carrier_id = ship_data.get("carrier_id")
    draft = _build_output(
        case_id=cid,
        primary_issue="late_delivery_logistics",
        case_status="action_required",
        confidence=confidence,
        order_ids=[order_id],
        item_ids=item_ids,
        seller_ids=seller_ids,
        shipment_ids=[shipment_id],
        cause_code="CARRIER_TRANSIT_DELAY",
        responsible_parties=[{"party_type": "logistics_provider", "party_id": carrier_id}],
        evidence_refs=evidence_refs,
        data_conflicts=data_conflicts,
        recommended_refund_brl=total_freight,
        refund_lines=[
            {
                "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                "amount_brl": total_freight,
                "entity_id": order_id,
            }
        ],
        resolution_actions=["ISSUE_FREIGHT_REFUND", "RECORD_CARRIER_DELAY", "NOTIFY_CUSTOMER"],
    )
    return _verify_and_finalize(draft, ctx.consumed_refs, trace)
