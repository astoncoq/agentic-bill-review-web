"""Review API (PBC-Bill-Review) → Review Case context (Bill-Reviewer-Agent-Spec.md §3.1). Puro, sin E/S."""

from __future__ import annotations

from typing import Any

from agents.common.base_agent import ms


def map_group(g: dict[str, Any]) -> dict[str, Any]:
    return {
        "groupId": g.get("id"), "groupKey": g.get("groupKey"), "pattern": g.get("pattern"),
        "anomalyType": g.get("anomalyType"), "ruleCode": g.get("ruleCode"),
        "billIds": list(g.get("billIds") or []), "billCount": g.get("billCount") or 0,
        "amountAtRisk": ms(g.get("amountAtRisk")), "severity": g.get("severity"),
        "confidence": g.get("confidence"), "proposedDecision": g.get("proposedDecision"),
        "status": g.get("status"), "evidence": g.get("evidence"), "rootCause": g.get("rootCause"),
        "recheck": g.get("recheck"),
    }


def map_decision(d: dict[str, Any]) -> dict[str, Any]:
    return {
        "decisionId": d.get("id"), "groupId": (d.get("anomalyGroup") or {}).get("id"), "scope": d.get("scope"),
        "decision": d.get("decision"), "decidedBy": d.get("decidedBy"), "gate": d.get("gate"),
        "approvalRef": (d.get("approval") or {}).get("ref"), "approver": (d.get("approval") or {}).get("approver"),
        "billCount": d.get("billCount"), "delivery": d.get("delivery"), "timestamp": d.get("createdAt"),
    }


def map_case(c: dict[str, Any]) -> dict[str, Any]:
    """Caso del PBC → {reviewCase, billCycle, anomalyGroups, decisions} del contexto."""
    return {
        "reviewCase": {"id": c.get("id"), "status": c.get("status"), "version": c.get("version"),
                       "maturityProfile": c.get("maturityProfile"), "owner": c.get("owner"),
                       "reviewRunId": (c.get("reviewRun") or {}).get("id"), "summary": c.get("summary")},
        "billCycle": {"billCycleId": (c.get("billCycle") or {}).get("id"),
                      "name": (c.get("billCycle") or {}).get("name"),
                      "partition": (c.get("billCycle") or {}).get("partition"),
                      "billRunId": (c.get("billRun") or {}).get("id")},
        "anomalyGroups": [map_group(g) for g in c.get("anomalyGroups") or []],
        "decisions": [map_decision(d) for d in c.get("decisions") or []],
    }


def map_rule(r: dict[str, Any]) -> dict[str, Any]:
    return {"proposalId": r.get("id"), "code": r.get("code"), "name": r.get("name"), "ruleType": r.get("ruleType"),
            "params": r.get("params"), "status": r.get("status"), "rationale": r.get("rationale"),
            "backtest": r.get("backtest"), "decidedBy": r.get("decidedBy")}
