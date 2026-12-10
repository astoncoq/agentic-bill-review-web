"""
Contratos compartidos de la agencia Bill Review (Bill-Reviewer-Agent-Spec.md §3.3,
Bill-Corrector-Agent-Spec.md §3).

- InvocationEnvelope : Orchestrator → Worker (mismo envelope que la agencia CPQ, con reviewCaseId)
- WorkerResult       : Worker → Orchestrator
- Tipos de los resultados: AnomalyGroup, Decision, Correction, Credit, ReleaseResult…

Todas las cifras (importes, recuentos, confianza de un grupo) salen de los PBC deterministas a
través de MCP; los agentes nunca las escriben (P1).
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field

MaturityProfile = Literal["MVP", "INDUSTRIALIZED", "ENTERPRISE"]


# ── Envelope (§3.3) ─────────────────────────────────────────────────────────

class Constraints(BaseModel):
    maturityProfile: MaturityProfile = "INDUSTRIALIZED"
    maxToolCalls: int = 40
    timeoutSeconds: int = 300


class InvocationEnvelope(BaseModel):
    taskId: str = Field(default_factory=lambda: str(uuid.uuid4()))
    reviewCaseId: str | None = None              # None solo en review_cycle (aún no hay caso)
    contextVersion: int = 0
    agent: str
    action: str
    contextSlice: dict[str, Any] = Field(default_factory=dict)
    parameters: dict[str, Any] = Field(default_factory=dict)
    constraints: Constraints = Field(default_factory=Constraints)
    correlationId: str = Field(default_factory=lambda: uuid.uuid4().hex)


class ToolCallTrace(BaseModel):
    tool: str
    server: str
    traceId: str
    durationMs: int
    isError: bool = False
    by: Literal["llm", "code"] = "llm"           # code = ejecución determinista del plan del agente


class AgentError(BaseModel):
    code: str
    reason: str
    message: str


WorkerStatus = Literal["COMPLETED", "NEEDS_INPUT", "NEEDS_APPROVAL", "FAILED"]


class WorkerResult(BaseModel):
    taskId: str
    status: WorkerStatus
    result: dict[str, Any] | None = None
    contextDelta: dict[str, Any] = Field(default_factory=dict)
    rationale: str = ""
    confidence: float = 0.0
    toolCalls: list[ToolCallTrace] = Field(default_factory=list)
    openQuestions: list[str] = Field(default_factory=list)
    error: AgentError | None = None


# ── Tipos del Review Case context (§3.1) ────────────────────────────────────

class Money(BaseModel):
    value: float
    unit: str = "EUR"


class AnomalyGroup(BaseModel):
    groupId: str
    groupKey: str | None = None
    pattern: str | None = None
    anomalyType: str | None = None
    ruleCode: str | None = None
    billIds: list[str] = Field(default_factory=list)
    billCount: int = 0
    amountAtRisk: Money | None = None
    severity: str | None = None
    confidence: float | None = None
    proposedDecision: str | None = None
    status: str | None = None                    # OPEN | HELD | RECHECK_PASSED | RECHECK_FAILED | RELEASED | MONITOR
    evidence: dict[str, Any] | None = None
    rootCause: dict[str, Any] | None = None
    recheck: dict[str, Any] | None = None


class Decision(BaseModel):
    decisionId: str
    groupId: str | None = None
    scope: str | None = None
    decision: str
    decidedBy: str | None = None                 # RULE | HUMAN
    gate: str | None = None
    approvalRef: str | None = None
    timestamp: str | None = None


class Correction(BaseModel):
    billId: str
    billNo: str | None = None
    method: Literal["RECALCULATION", "NO_ACTION"] = "RECALCULATION"
    status: Literal["DONE", "FAILED", "REPLAYED"] = "DONE"
    before: Money | None = None
    after: Money | None = None
    delta: Money | None = None
    calcVersion: int | None = None
    error: str | None = None


class Credit(BaseModel):
    billId: str
    billNo: str | None = None
    method: Literal["creditNextBill", "creditNote"]
    amount: Money | None = None
    approvalLevelRequired: str = "NONE"          # NONE | L1 | L2
    withinLimits: bool = True
    status: Literal["PROPOSED", "APPLIED", "PENDING_APPROVAL", "NOTHING_TO_CREDIT", "FAILED"] = "PROPOSED"
    adjustmentId: str | None = None
    note: str | None = None


class ReleaseResult(BaseModel):
    billsReleased: int = 0
    billsStillHeld: int = 0
    billsNotReleased: list[dict[str, Any]] = Field(default_factory=list)
    releaseDecisionId: str | None = None
    billCycle: dict[str, Any] | None = None
