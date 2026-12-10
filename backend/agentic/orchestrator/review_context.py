"""
Review Case context (Bill-Reviewer-Agent-Spec.md §3.1) — estado compartido en memoria por conversación.

Solo el Orchestrator escribe aquí. Cada worker devuelve un contextDelta y el Orchestrator fusiona
únicamente los campos que ese agente tiene declarados (mínimo contexto, P4). El caso persistido
(estado, versión, grupos, decisiones) vive en el PBC de revisión: se refresca tras cada turno.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# Campos del contexto que cada worker puede escribir
WRITABLE: dict[str, set[str]] = {
    "bill-reviewer": {"reviewCase", "billCycle", "anomalyGroups", "decisions", "cycleSummary", "sample",
                      "pendingHolds", "previousCycleImpact", "ruleProposals", "recheck"},
    "bill-corrector": {"corrections", "correctionSummary", "credits", "creditSummary", "creditReason",
                       "holds", "release"},
}

CASE_FLOW = ["RUN_COMPLETED", "IN_REVIEW", "ANOMALIES_FOUND", "HOLD_PROPOSED", "HELD", "ROOT_CAUSE_IDENTIFIED",
             "CAUSE_FIXED_BY_PERSON", "RECALCULATED", "RECHECKED", "RELEASED", "LEARNED"]
RANK = {s: i for i, s in enumerate(CASE_FLOW)} | {"NO_ANOMALIES": 2}


def status_rank(status: str | None) -> int:
    return RANK.get(status or "", -1)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class AuditEntry:
    gate: str                  # G1 | G2 | G3 | RULE | CREDITS | CASE | ROUTE | INVOCATION
    decision: str
    by: str
    ts: str = field(default_factory=_now)
    detail: dict[str, Any] = field(default_factory=dict)


def _gates() -> dict[str, dict[str, Any]]:
    return {"G1": {"status": "NOT_REQUIRED"}, "G2": {"status": "NOT_REQUIRED"}, "G3": {"status": "NOT_REQUIRED"},
            "RULE": {"status": "NOT_REQUIRED"}, "CREDITS": {"status": "NOT_REQUIRED"}}


@dataclass
class ReviewContext:
    bill_cycle_name: str
    maturity_profile: str = "INDUSTRIALIZED"
    data: dict[str, Any] = field(default_factory=dict)            # campos fusionados de los workers
    gates: dict[str, dict[str, Any]] = field(default_factory=_gates)
    approvals: dict[str, dict[str, Any]] = field(default_factory=dict)   # abonos por mandato: nivel → {ref, level, by}
    requests: list[str] = field(default_factory=list)
    audit: list[AuditEntry] = field(default_factory=list)
    invocations: list[dict[str, Any]] = field(default_factory=list)

    # ── Acceso ─────────────────────────────────────────────────────────────
    @property
    def case(self) -> dict[str, Any]:
        return self.data.get("reviewCase") or {}

    @property
    def case_id(self) -> str | None:
        return self.case.get("id")

    @property
    def status(self) -> str | None:
        return self.case.get("status")

    @property
    def version(self) -> int:
        return int(self.case.get("version") or 0)

    @property
    def groups(self) -> list[dict[str, Any]]:
        return self.data.get("anomalyGroups") or []

    def group(self, gid: str | None) -> dict[str, Any] | None:
        return next((g for g in self.groups if g.get("groupId") == gid), None)

    def bill_cycle(self) -> dict[str, Any]:
        return self.data.get("billCycle") or {"name": self.bill_cycle_name}

    # ── Escritura ──────────────────────────────────────────────────────────
    def merge(self, agent: str, delta: dict[str, Any]) -> list[str]:
        """Fusiona el contextDelta de un worker. Devuelve los campos rechazados (fuera de contrato)."""
        allowed = WRITABLE.get(agent, set())
        rejected = [k for k in delta if k not in allowed]
        for k, v in delta.items():
            if k in allowed and v is not None:
                self.data[k] = v
        return rejected

    def set_case(self, view: dict[str, Any]) -> None:
        """Refresco desde el PBC (map_case): estado, versión, grupos y decisiones."""
        for k in ("reviewCase", "billCycle", "anomalyGroups", "decisions"):
            if view.get(k) is not None:
                self.data[k] = view[k]
        if self.case.get("maturityProfile"):
            self.maturity_profile = self.case["maturityProfile"]
        if self.bill_cycle().get("name"):
            self.bill_cycle_name = self.bill_cycle()["name"]

    def decide(self, gate: str, decision: str, by: str, **detail: Any) -> AuditEntry:
        e = AuditEntry(gate=gate, decision=decision, by=by, detail=detail)
        self.audit.append(e)
        return e

    # ── Vistas ─────────────────────────────────────────────────────────────
    def brief_groups(self, with_bills: int = 0) -> list[dict[str, Any]]:
        """Grupos sin la lista completa de facturas (mínimo contexto para el LLM)."""
        out = []
        for g in self.groups:
            b = {k: v for k, v in g.items() if k != "billIds"}
            if with_bills:
                b["billIds"] = (g.get("billIds") or [])[:with_bills]
            out.append(b)
        return out

    def snapshot(self) -> dict[str, Any]:
        """Estado completo para la pestaña «Caso» de la UI."""
        d = self.data
        return {
            "billCycleName": self.bill_cycle_name, "maturityProfile": self.maturity_profile,
            "reviewCase": self.case, "billCycle": self.bill_cycle(), "flow": CASE_FLOW,
            "anomalyGroups": [{**{k: v for k, v in g.items() if k != "billIds"},
                               "sampleBillIds": (g.get("billIds") or [])[:3]} for g in self.groups],
            "decisions": d.get("decisions") or [], "cycleSummary": d.get("cycleSummary"),
            "sample": {k: v for k, v in (d.get("sample") or {}).items() if k != "bills"} or None,
            "pendingHolds": d.get("pendingHolds") or [],
            "previousCycleImpact": {k: v for k, v in (d.get("previousCycleImpact") or {}).items()
                                    if k != "issuedBillIds"} or None,
            "ruleProposals": d.get("ruleProposals") or [], "recheck": d.get("recheck"),
            "correctionSummary": d.get("correctionSummary"), "corrections": (d.get("corrections") or [])[:100],
            "creditSummary": d.get("creditSummary"), "credits": (d.get("credits") or [])[:100],
            "release": d.get("release"), "holds": d.get("holds"),
            "gates": self.gates, "approvals": self.approvals,
            "audit": [{"gate": a.gate, "decision": a.decision, "by": a.by, "ts": a.ts, "detail": a.detail}
                      for a in self.audit[-80:]],
            "invocations": self.invocations[-40:],
        }
