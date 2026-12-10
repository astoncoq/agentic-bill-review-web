"""
Bill Reviewer Agent — worker de la agencia Bill Review (Bill-Reviewer-Agent-Spec.md §5).

Acciones: review_cycle · explain_group · trace_root_cause · propose_hold · recheck_bills ·
find_issued_impact · propose_rule.

Arquitectura:
  Bill Reviewer ──MCP──► pbc-bill-review   (Review API, propio, :8021)
                ──MCP──► customer-bill     (TMF678, solo list_bills / get_bill_items, :8020)
                ──MCP──► catalog           (TMF620, solo lectura, opcional, :8001)

Guardrails en código (no solo en el prompt):
  - Grupos, causas raíz, decisiones y estado del caso se leen del PBC al cerrar el turno
    (open_review_case con review_case_id): el LLM solo aporta la explicación.
  - set_review_decision: el LLM no puede enviar approval_ref / approver / override ni registrar
    un RELEASE real; el caso y la correlación se fijan desde el envelope.
  - open_review_case usa siempre el maturityProfile del envelope.
  - Un HOLD que la política no permite aplicar queda como pendiente de G1 (NEEDS_APPROVAL).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import yaml

from agents.common.base_agent import (BaseAgent, OnEvent, clamp_confidence, clean_text, data_of, error_of, ms)
from agents.common.mappers import map_case, map_rule
from contracts.envelope import InvocationEnvelope, ToolCallTrace, WorkerResult

HERE = Path(__file__).resolve().parent
AGENT_ID = "bill-reviewer"
MODEL = os.getenv("BILL_REVIEWER_MODEL", "claude-opus-5-5")
SYSTEM_PROMPT = (HERE / "prompt.md").read_text(encoding="utf-8")
TOOLS_CONFIG = yaml.safe_load((HERE / "tools.yaml").read_text(encoding="utf-8"))
SUPPORTED_ACTIONS = {"review_cycle", "explain_group", "trace_root_cause", "propose_hold", "recheck_bills",
                     "find_issued_impact", "propose_rule"}
NEEDS_CASE = SUPPORTED_ACTIONS - {"review_cycle"}

SUBMIT_RESULT_TOOL = {
    "name": "submit_result",
    "description": (
        "Entrega el resultado del turno. Llámala una sola vez, al terminar. Los grupos, causas, decisiones "
        "y cifras se leen del PBC de revisión: aquí solo va tu explicación."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["COMPLETED", "NEEDS_INPUT", "FAILED"]},
            "reply": {"type": "string", "description": "3–8 líneas de markdown para el analista; solo cifras copiadas de las tools"},
            "explanation": {"type": "string", "description": "Explicación de negocio por grupo (markdown)"},
            "holdRationales": {"type": "array", "items": {
                "type": "object", "properties": {"groupId": {"type": "string"}, "rationale": {"type": "string"}},
                "required": ["groupId", "rationale"], "additionalProperties": False}},
            "confidence": {"type": "number"},
            "openQuestions": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["status", "reply", "explanation", "confidence", "openQuestions"],
        "additionalProperties": False,
    },
}


class BillReviewerAgent(BaseAgent):
    AGENT_ID = AGENT_ID
    MODEL = MODEL
    SYSTEM_PROMPT = SYSTEM_PROMPT
    TOOLS_CONFIG = TOOLS_CONFIG
    SUBMIT_RESULT_TOOL = SUBMIT_RESULT_TOOL
    SUPPORTED_ACTIONS = SUPPORTED_ACTIONS

    def __init__(self, on_event: OnEvent | None = None) -> None:
        super().__init__(on_event)
        self.last_reply = ""
        self._begin_turn(None)  # type: ignore[arg-type]

    # ── Captura de salidas del PBC ─────────────────────────────────────────
    def _begin_turn(self, env: InvocationEnvelope | None) -> None:
        self.last_reply = ""
        self._case_id: str | None = None
        self._detections: dict[str, list[dict[str, Any]]] = {"current": [], "issued": []}
        self._detection_errors: list[dict[str, Any]] = []
        self._comparisons: list[dict[str, Any]] = []
        self._dryruns: dict[str, dict[str, Any]] = {}
        self._decision_errors: list[dict[str, Any]] = []
        self._rules: list[dict[str, Any]] = []
        self._sample: dict[str, Any] | None = None
        self._cycle_status: dict[str, Any] | None = None
        self._pbc_down = False

    async def _observe_tool(self, name, tool_input, text, is_error) -> None:
        try:
            env = json.loads(text)
        except ValueError:
            return
        err, data = error_of(env), data_of(env)
        if err and err.get("code") in ("PBC_UNAVAILABLE", "CUSTOMER_BILL_UNAVAILABLE", "MCP_ERROR"):
            self._pbc_down = True
        if name == "get_cycle_status" and data:
            self._cycle_status = data
        elif name == "list_bill_anomalies":
            scope = tool_input.get("scope", "current")
            if data:
                self._detections.setdefault(scope, []).append(data)
            elif err:
                self._detection_errors.append({"scope": scope, **err})
        elif name == "open_review_case" and data and data.get("id"):
            self._case_id = data["id"]
        elif name == "compare_with_baseline" and data:
            self._comparisons.append({"input": tool_input, "data": data})
        elif name == "set_review_decision":
            key = tool_input.get("anomaly_group_id") or "PARTITION"
            if data and tool_input.get("dry_run"):
                self._dryruns[key] = data
            elif err:
                self._decision_errors.append({"groupId": key, "input": tool_input, **err})
        elif name == "propose_review_rule" and data:
            self._rules.append(data)
        elif name == "sample_bills" and data:
            self._sample = data

    # ── Guardas sobre las tool calls del LLM ───────────────────────────────
    def _guard_tool(self, env, name, tool_input):
        if name == "set_review_decision":
            if tool_input.get("approval_ref") or tool_input.get("approver") or tool_input.get("override"):
                return None, ("las aprobaciones (G1/G3) y los override los aporta el Orchestrator tras la puerta "
                              "humana; repite la llamada sin approval_ref, approver ni override")
            if str(tool_input.get("decision", "")).upper() == "RELEASE" and not tool_input.get("dry_run"):
                return None, "el Bill Reviewer no libera facturas: solo propone RELEASE (dry_run=true); G3 es una persona"
            if env.reviewCaseId:
                tool_input["review_case_id"] = env.reviewCaseId
            tool_input["correlation_id"] = env.correlationId
        elif name == "open_review_case":
            if tool_input.get("review_run_id") and not tool_input.get("review_case_id"):
                tool_input["maturity_profile"] = env.constraints.maturityProfile
                if env.parameters.get("owner"):
                    tool_input["owner"] = env.parameters["owner"]
        elif name == "list_bill_anomalies" and env.action == "find_issued_impact" \
                and tool_input.get("scope") == "issued":
            # El impacto de una causa de catálogo cruza particiones (el error BR1 está en D15 y el ciclo
            # revisado es D01): sin bill_cycle_id y con el filtro del puntero de la causa raíz, en código.
            tool_input.pop("bill_cycle_id", None)
            ptrs = [((g.get("rootCause") or {}).get("pointer") or {}) for g in env.contextSlice.get("anomalyGroups") or []]
            pop = next((p.get("id") for p in ptrs if p.get("entity") == "ProductOfferingPrice" and p.get("id")), None)
            if pop:
                for k in ("anomaly_type", "group_key"):
                    tool_input.pop(k, None)
                tool_input["product_offering_price_id"] = pop
        elif name == "propose_review_rule" and env.reviewCaseId:
            tool_input["review_case_id"] = env.reviewCaseId
        return tool_input, None

    # ── Precondiciones ─────────────────────────────────────────────────────
    async def _precheck(self, env: InvocationEnvelope, traces: list[ToolCallTrace]) -> WorkerResult | None:
        if env.action in NEEDS_CASE and not env.reviewCaseId:
            return WorkerResult(taskId=env.taskId, status="NEEDS_INPUT", rationale="No hay caso de revisión abierto.",
                                openQuestions=["Revisa primero el ciclo (review_cycle) para abrir el caso."])
        if env.action == "find_issued_impact":
            groups = env.contextSlice.get("anomalyGroups") or []
            if not any(g.get("rootCause") for g in groups):
                return WorkerResult(taskId=env.taskId, status="NEEDS_INPUT",
                                    rationale="Sin causa raíz confirmada no se puede buscar el mismo patrón en lo emitido.",
                                    openQuestions=["Confirma antes la causa raíz del grupo (trace_root_cause)."])
        if env.action == "recheck_bills":
            gid = env.parameters.get("groupId")
            g = next((x for x in env.contextSlice.get("anomalyGroups") or [] if x.get("groupId") == gid), None)
            if not g or g.get("status") not in ("HELD", "RECHECK_PASSED", "RECHECK_FAILED"):
                return WorkerResult(taskId=env.taskId, status="NEEDS_INPUT",
                                    rationale="Solo se re-comprueba un grupo retenido y recalculado.",
                                    openQuestions=[f"El grupo {gid} no está retenido."])
        return None

    # ── Resultado (§5 E) ───────────────────────────────────────────────────
    async def _finish(self, env, sub, traces) -> WorkerResult:
        self.last_reply = sub["reply"]
        if sub["status"] == "FAILED" or (self._pbc_down and not self._case_id and not env.reviewCaseId):
            return self._failed(env, traces, "503" if self._pbc_down else "500",
                                "UNAVAILABLE" if self._pbc_down else "AGENT_FAILED",
                                sub["explanation"] or sub["reply"] or "Bill Reviewer failed")

        # Fuente de verdad: el caso tal como lo tiene el PBC tras el turno
        case_id = env.reviewCaseId or self._case_id
        view: dict[str, Any] = {}
        if case_id:
            c = data_of(await self.call_direct("open_review_case", {"review_case_id": case_id},
                                               "lectura del caso (fuente de verdad)", traces))
            if c:
                view = map_case(c)
        groups = view.get("anomalyGroups", [])
        by_id = {g["groupId"]: g for g in groups}
        delta: dict[str, Any] = dict(view)
        result: dict[str, Any] = {"explanation": sub["explanation"], "anomalyGroups": groups}
        questions = list(sub["openQuestions"])
        status = sub["status"]

        if env.action == "review_cycle":
            det = (self._detections.get("current") or [None])[-1]
            if det:
                delta["cycleSummary"] = det.get("cycleSummary")
                result["cycleSummary"] = det.get("cycleSummary")
            if self._sample:
                delta["sample"] = {"size": self._sample.get("size"), "population": self._sample.get("population"),
                                   "bills": self._sample.get("bills", [])[:50]}
            if not case_id:
                incomplete = any(e.get("code") == "BILL_RUN_INCOMPLETE" for e in self._detection_errors)
                status = "NEEDS_INPUT"
                questions.append("El bill run del ciclo no está completo." if incomplete
                                 else "No se ha podido abrir el caso de revisión.")

        if env.action in ("explain_group", "trace_root_cause"):
            target = env.parameters.get("groupId") or (groups[0]["groupId"] if groups else None)
            g = by_id.get(target)
            if g:
                if g.get("rootCause"):
                    result["rootCause"] = {"groupId": target, **g["rootCause"]}
                elif env.action == "trace_root_cause":
                    # Hipótesis no confirmada por el motor → UNKNOWN con los punteros candidatos (§5 K)
                    refs = (g.get("evidence") or {}).get("catalogRefs") or []
                    result["rootCause"] = {"groupId": target, "domain": "UNKNOWN",
                                           "description": "Causa no confirmada por el motor de revisión",
                                           "candidates": refs}
                    questions.append("La causa no se ha confirmado en el motor: revisa los punteros candidatos.")
            result["rootCauses"] = [{"groupId": x["groupId"], **x["rootCause"]} for x in groups if x.get("rootCause")]

        if env.action == "propose_hold":
            rationale = {h["groupId"]: h["rationale"] for h in sub.get("holdRationales") or []}
            pending, proposed = [], []
            for gid, dr in self._dryruns.items():
                g = by_id.get(gid)
                if not g:
                    continue
                pc = dr.get("policyCheck") or {}
                proposed.append({"groupId": gid, "decision": "HOLD", "policyCheck": pc,
                                 "gateRequired": dr.get("gateRequired"), "status": g.get("status")})
                if dr.get("gateRequired") == "G1" and g.get("status") in ("OPEN", "MONITOR"):
                    pending.append({"groupId": gid, "pattern": g.get("pattern"), "billCount": g.get("billCount"),
                                    "amountAtRisk": g.get("amountAtRisk"), "confidence": g.get("confidence"),
                                    "reasons": pc.get("reasons") or [], "rationale": rationale.get(gid, "")})
            result["proposedDecisions"] = proposed
            delta["pendingHolds"] = pending
            if pending:
                status = "NEEDS_APPROVAL"

        if env.action == "recheck_bills":
            gid = env.parameters.get("groupId")
            cmp = next((c["data"] for c in reversed(self._comparisons)
                        if c["input"].get("anomaly_group_id") == gid and not c["input"].get("hypothesis_type")), None)
            g = by_id.get(gid) or {}
            passed = g.get("status") == "RECHECK_PASSED"
            rc = {"groupId": gid, "status": "PASS" if passed else "FAIL",
                  "passed": (cmp or {}).get("passed"), "failed": (cmp or {}).get("failed"),
                  "failing": [{"billNo": x.get("billNo"), "residual": x.get("residual")}
                              for x in (cmp or {}).get("checks", []) if x.get("status") == "FAIL"][:20]}
            delta["recheck"] = rc
            result["recheck"] = rc
            result["proposedDecisions"] = [{"groupId": gid, "decision": "RELEASE" if passed else "HOLD",
                                            "gateRequired": "G3" if passed else None}]
            if not cmp:
                questions.append("No se ha ejecutado la re-comprobación en el motor.")

        if env.action == "find_issued_impact":
            ptr_ids = {((x.get("rootCause") or {}).get("pointer") or {}).get("id") for x in groups}
            issued = (self._detections.get("issued") or [None])[-1]
            bill_ids: list[str] = []
            amount, cycles = 0.0, []
            if issued:
                for ig in issued.get("groups") or []:
                    refs = {r.get("productOfferingPriceId") for r in (ig.get("evidence") or {}).get("catalogRefs") or []}
                    if ptr_ids & refs or not (ptr_ids - {None}):
                        bill_ids += [b for b in ig.get("billIds") or [] if b not in bill_ids]
                        amount += float((ms(ig.get("amountAtRisk")) or {}).get("value", 0))
                cycles = [r.get("billCycle", {}).get("name") if isinstance(r.get("billCycle"), dict) else r.get("billCycle")
                          for r in issued.get("reviewRuns") or [] if (r.get("anomaliesFound") or 0) > 0]
            impact = {"issuedBillIds": bill_ids, "billCount": len(bill_ids), "cycles": cycles,
                      "amountAtRisk": {"value": round(amount, 2), "unit": "EUR"},
                      "billsReviewed": ((issued or {}).get("cycleSummary") or {}).get("billsReviewed")}
            delta["previousCycleImpact"] = impact
            result["previousCycleImpact"] = impact
            if not issued:
                questions.append("No se ha consultado el impacto en facturas emitidas.")

        if env.action == "propose_rule":
            rules = [map_rule(r) for r in self._rules]
            delta["ruleProposals"] = rules
            result["ruleProposals"] = rules
            if rules:
                status = "NEEDS_APPROVAL"          # la regla la aprueba una persona

        if self._decision_errors:
            result["decisionErrors"] = self._decision_errors
        return WorkerResult(taskId=env.taskId, status=status, result=result, contextDelta=delta,
                            rationale=sub["explanation"], confidence=sub["confidence"], toolCalls=traces,
                            openQuestions=questions)

    def _normalize_submit(self, sub: dict[str, Any]) -> dict[str, Any]:
        status = sub.get("status")
        return {
            "status": status if status in ("COMPLETED", "NEEDS_INPUT", "FAILED") else "NEEDS_INPUT",
            "reply": clean_text(sub.get("reply")),
            "explanation": clean_text(sub.get("explanation")),
            "holdRationales": [{"groupId": str(h.get("groupId")), "rationale": clean_text(h.get("rationale"))}
                               for h in sub.get("holdRationales") or [] if isinstance(h, dict)],
            "confidence": clamp_confidence(sub.get("confidence", 0.0)),
            "openQuestions": [clean_text(q) for q in sub.get("openQuestions") or [] if str(q).strip()],
        }
