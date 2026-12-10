"""
Bill Corrector Agent — worker de la agencia Bill Review (Bill-Corrector-Agent-Spec.md §5).

Acciones: apply_holds · recalculate_bills · propose_credits · apply_credits · release_cycle ·
explain_correction.

Arquitectura:
  Bill Corrector ──MCP──► customer-bill     (TMFC031, TMF678, escritura en su PBC, :8020)
                 ──MCP──► pbc-bill-review   (solo open_review_case con review_case_id, :8021)
                 ──MCP──► catalog           (TMF620, solo lectura, opcional, :8001)

Reparto LLM / código:
  - El LLM verifica (catálogo, facturas, límites), prueba el plan con dry_run en 1–2 facturas y
    decide el método. Nunca escribe: las guardas bloquean recalculate_bill / apply_adjustment sin
    dry_run y cualquier release_bill.
  - Al recibir submit_result, el código ejecuta el plan sobre todas las facturas (recalcular el
    grupo, dry-run de todos los abonos, aplicar los aprobados, liberar con la decisión de G3), con
    claves de idempotencia derivadas por el MCP (bill + caso), y construye el resultado desde las
    respuestas del PBC (P1: ningún importe sale del LLM).
  - Precondiciones en código: sin G2 no hay recálculo; sin G3 no hay liberación; sin aprobación
    del nivel requerido no se aplica un abono por encima de límites.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import yaml

from agents.common.base_agent import (BaseAgent, OnEvent, clamp_confidence, clean_text, data_of, error_of, ms)
from contracts.envelope import Correction, Credit, InvocationEnvelope, ReleaseResult, ToolCallTrace, WorkerResult

HERE = Path(__file__).resolve().parent
AGENT_ID = "bill-corrector"
MODEL = os.getenv("BILL_CORRECTOR_MODEL", "claude-opus-5-5")
SYSTEM_PROMPT = (HERE / "prompt.md").read_text(encoding="utf-8")
TOOLS_CONFIG = yaml.safe_load((HERE / "tools.yaml").read_text(encoding="utf-8"))
SUPPORTED_ACTIONS = {"apply_holds", "recalculate_bills", "propose_credits", "apply_credits", "release_cycle",
                     "explain_correction"}
CONCURRENCY = int(os.getenv("CORRECTOR_CONCURRENCY", "4"))
LEVELS = ["NONE", "L1", "L2"]

SUBMIT_RESULT_TOOL = {
    "name": "submit_result",
    "description": (
        "Entrega el plan del turno. Llámala una sola vez, al terminar. El código ejecuta el plan sobre todas "
        "las facturas y los importes salen del Customer Bill PBC."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["COMPLETED", "NEEDS_INPUT", "FAILED"]},
            "method": {"type": ["string", "null"], "enum": ["RECALCULATION", "NO_ACTION", None]},
            "reason": {"type": "string", "description": "Texto de auditoría / de la línea de abono"},
            "reply": {"type": "string", "description": "3–6 líneas de markdown para el analista"},
            "rationale": {"type": "string"},
            "confidence": {"type": "number"},
            "openQuestions": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["status", "method", "reason", "reply", "rationale", "confidence", "openQuestions"],
        "additionalProperties": False,
    },
}


def level_rank(level: str | None) -> int:
    return LEVELS.index(level) if level in LEVELS else 0


class BillCorrectorAgent(BaseAgent):
    AGENT_ID = AGENT_ID
    MODEL = MODEL
    SYSTEM_PROMPT = SYSTEM_PROMPT
    TOOLS_CONFIG = TOOLS_CONFIG
    SUBMIT_RESULT_TOOL = SUBMIT_RESULT_TOOL
    SUPPORTED_ACTIONS = SUPPORTED_ACTIONS

    def __init__(self, on_event: OnEvent | None = None) -> None:
        super().__init__(on_event)
        self.last_reply = ""
        self._pbc_down = False

    def _begin_turn(self, env: InvocationEnvelope) -> None:
        self.last_reply = ""
        self._pbc_down = False

    async def _observe_tool(self, name, tool_input, text, is_error) -> None:
        try:
            err = error_of(json.loads(text))
        except ValueError:
            return
        if err and err.get("code") in ("PBC_UNAVAILABLE", "MCP_ERROR") and name != "open_review_case":
            self._pbc_down = True

    # ── Guardas sobre las tool calls del LLM ───────────────────────────────
    def _guard_tool(self, env, name, tool_input):
        if name == "open_review_case":
            if not tool_input.get("review_case_id") or tool_input.get("review_run_id"):
                return None, "solo lectura del caso: usa open_review_case(review_case_id=…)"
        elif name in ("recalculate_bill", "apply_adjustment"):
            if not tool_input.get("dry_run"):
                return None, (f"{name} solo con dry_run=true: la ejecución sobre todas las facturas la hace el "
                              "código tras submit_result")
            if name == "recalculate_bill" and not _g2_passed(env):
                return None, "G2 no superada: no se recalcula hasta que la causa esté corregida en origen"
            if env.reviewCaseId:
                tool_input["review_case_id"] = env.reviewCaseId
        elif name == "release_bill":
            return None, "release_bill lo ejecuta el código con la decisión RELEASE de G3, nunca el LLM"
        elif name == "hold_bill":
            if env.action != "apply_holds":
                return None, "hold_bill solo en apply_holds"
            holds = {d["decisionId"] for d in env.contextSlice.get("decisions") or [] if d.get("decision") == "HOLD"}
            if tool_input.get("decision_ref") not in holds:
                return None, "decision_ref debe ser una decisión HOLD del caso"
            if env.reviewCaseId:
                tool_input["review_case_id"] = env.reviewCaseId
        return tool_input, None

    # ── Precondiciones (sin LLM) ───────────────────────────────────────────
    async def _precheck(self, env: InvocationEnvelope, traces: list[ToolCallTrace]) -> WorkerResult | None:
        def need(msg: str, q: str) -> WorkerResult:
            return WorkerResult(taskId=env.taskId, status="NEEDS_INPUT", rationale=msg, toolCalls=traces,
                                openQuestions=[q])

        if not env.reviewCaseId and env.action != "explain_correction":
            return need("No hay caso de revisión.", "Abre antes el caso con el Bill Reviewer.")
        if env.action == "recalculate_bills":
            if not _g2_passed(env):
                return need("La causa raíz no está corregida en origen (G2 pendiente): no se recalcula.",
                            "El gestor de catálogo debe corregir la causa (G2) antes del recálculo.")
            g = env.contextSlice.get("anomalyGroup") or {}
            if g.get("status") != "HELD":
                return need(f"El grupo no está retenido (estado {g.get('status')}).",
                            "Retén antes las facturas del grupo (G1).")
        if env.action == "propose_credits" and not (env.contextSlice.get("previousCycleImpact") or {}).get("issuedBillIds"):
            return need("No hay facturas emitidas afectadas en el contexto.",
                        "Pide antes al Bill Reviewer el impacto en lo emitido (find_issued_impact).")
        if env.action == "apply_credits" and not env.contextSlice.get("credits"):
            return need("No hay abonos propuestos.", "Propón antes los abonos (propose_credits).")
        if env.action == "release_cycle" and not env.parameters.get("releaseDecisionId"):
            return need("Falta la decisión de liberación de G3.", "El responsable de operaciones debe aprobar G3.")
        return None

    # ── Ejecución determinista del plan y resultado ────────────────────────
    async def _finish(self, env, sub, traces) -> WorkerResult:
        self.last_reply = sub["reply"]
        if sub["status"] == "FAILED":
            return self._failed(env, traces, "503" if self._pbc_down else "500",
                                "UNAVAILABLE" if self._pbc_down else "AGENT_FAILED",
                                sub["rationale"] or "Bill Corrector failed")
        if sub["status"] == "NEEDS_INPUT":
            return WorkerResult(taskId=env.taskId, status="NEEDS_INPUT", rationale=sub["rationale"],
                                confidence=sub["confidence"], toolCalls=traces, openQuestions=sub["openQuestions"])
        handler = {
            "recalculate_bills": self._do_recalculate, "propose_credits": self._do_propose_credits,
            "apply_credits": self._do_apply_credits, "release_cycle": self._do_release,
            "apply_holds": self._do_apply_holds,
        }.get(env.action)
        if handler is None:                       # explain_correction: solo explicación
            return WorkerResult(taskId=env.taskId, status="COMPLETED", rationale=sub["rationale"],
                                result={"explanation": sub["reply"]}, confidence=sub["confidence"],
                                toolCalls=traces, openQuestions=sub["openQuestions"])
        return await handler(env, sub, traces)

    async def _bulk(self, items: list[Any], fn, label: str) -> list[Any]:
        sem = asyncio.Semaphore(CONCURRENCY)
        done = 0

        async def one(x):
            nonlocal done
            async with sem:
                r = await fn(x)
            done += 1
            if done % 10 == 0 or done == len(items):
                await self._emit({"type": "bulk_progress", "layer": "agent", "label": label,
                                  "done": done, "total": len(items)})
            return r

        await self._emit({"type": "bulk_start", "layer": "agent", "label": label, "total": len(items)})
        return await asyncio.gather(*(one(x) for x in items))

    async def _do_recalculate(self, env, sub, traces) -> WorkerResult:
        g = env.contextSlice["anomalyGroup"]
        if sub["method"] == "NO_ACTION":
            return WorkerResult(taskId=env.taskId, status="COMPLETED", rationale=sub["rationale"],
                                result={"corrections": [], "summary": {"recalculated": 0}, "method": "NO_ACTION"},
                                confidence=sub["confidence"], toolCalls=traces, openQuestions=sub["openQuestions"])

        async def recalc(bill_id: str) -> Correction:
            env_ = await self.call_direct("recalculate_bill", {
                "bill_id": bill_id, "reason": sub["reason"] or "Recálculo tras corregir la causa en origen",
                "review_case_id": env.reviewCaseId, "requested_by": self.AGENT_ID,
                "correlation_id": env.correlationId}, "recálculo (plan del agente)", traces, quiet=True)
            d, err = data_of(env_), error_of(env_)
            if err or not d:
                return Correction(billId=bill_id, status="FAILED",
                                  error=f"{(err or {}).get('code')}: {(err or {}).get('reason')}")
            return Correction(billId=bill_id, billNo=(d.get("bill") or {}).get("billNo"),
                              status="REPLAYED" if d.get("replayed") else "DONE",
                              before=ms(d.get("before")), after=ms(d.get("after")), delta=ms(d.get("delta")),
                              calcVersion=d.get("calcVersion"))

        corrections: list[Correction] = await self._bulk(list(g.get("billIds") or []), recalc, "recalculate_bill")
        ok = [c for c in corrections if c.status != "FAILED"]
        failed = [c for c in corrections if c.status == "FAILED"]
        summary = {"recalculated": len(ok), "failed": len(failed),
                   "totalDelta": {"value": round(sum(c.delta.value for c in ok if c.delta), 2), "unit": "EUR"},
                   "groupId": g.get("groupId"), "method": "RECALCULATION"}
        q = list(sub["openQuestions"])
        if failed:
            q.append(f"{len(failed)} facturas no se han podido recalcular: siguen retenidas.")
        dump = [c.model_dump() for c in corrections]
        return WorkerResult(taskId=env.taskId, status="COMPLETED" if ok else "FAILED",
                            result={"corrections": dump, "summary": summary}, rationale=sub["rationale"],
                            contextDelta={"corrections": dump, "correctionSummary": summary},
                            confidence=sub["confidence"], toolCalls=traces, openQuestions=q)

    async def _do_propose_credits(self, env, sub, traces) -> WorkerResult:
        reason = sub["reason"] or "Abono por facturación incorrecta"

        async def propose(bill_id: str) -> Credit:
            args = {"target_bill_id": bill_id, "reason": reason, "method": "creditNextBill", "dry_run": True,
                    "review_case_id": env.reviewCaseId, "correlation_id": env.correlationId}
            r = await self.call_direct("apply_adjustment", args, "propuesta de abono", traces, quiet=True)
            if (error_of(r) or {}).get("code") == "ACCOUNT_CLOSED":           # cuenta cerrada → nota de abono
                r = await self.call_direct("apply_adjustment", {**args, "method": "creditNote"},
                                           "propuesta de abono (nota)", traces, quiet=True)
            d, err = data_of(r), error_of(r)
            if err:
                code = err.get("code")
                return Credit(billId=bill_id, method=args["method"],
                              status="NOTHING_TO_CREDIT" if code == "NOTHING_TO_CREDIT" else "FAILED",
                              note=f"{code}: {err.get('reason')}")
            level = d.get("approvalLevelRequired") or "NONE"
            return Credit(billId=bill_id, billNo=(d.get("targetBill") or {}).get("billNo"), method=d.get("method"),
                          amount=ms(d.get("amount")), approvalLevelRequired=level,
                          withinLimits=bool(d.get("withinLimits")),
                          status="PROPOSED" if level == "NONE" else "PENDING_APPROVAL",
                          note="cuenta cerrada: nota de abono" if d.get("method") == "creditNote" else None)

        ids = list((env.contextSlice.get("previousCycleImpact") or {}).get("issuedBillIds") or [])
        credits: list[Credit] = await self._bulk(ids, propose, "apply_adjustment (dry_run)")
        summary = _credit_summary(credits)
        dump = [c.model_dump() for c in credits]
        needs = summary["byLevel"].get("L1", {}).get("count", 0) + summary["byLevel"].get("L2", {}).get("count", 0)
        mvp = env.constraints.maturityProfile == "MVP"
        status = "NEEDS_APPROVAL" if (needs or mvp) else "COMPLETED"
        return WorkerResult(taskId=env.taskId, status=status, result={"credits": dump, "summary": summary,
                                                                      "reason": reason},
                            contextDelta={"credits": dump, "creditSummary": summary, "creditReason": reason},
                            rationale=sub["rationale"], confidence=sub["confidence"], toolCalls=traces,
                            openQuestions=sub["openQuestions"])

    async def _do_apply_credits(self, env, sub, traces) -> WorkerResult:
        approvals: dict[str, dict[str, Any]] = env.parameters.get("approvals") or {}
        confirmed = bool(env.parameters.get("confirmed"))
        mvp = env.constraints.maturityProfile == "MVP"
        reason = env.contextSlice.get("creditReason") or sub["reason"] or "Abono por facturación incorrecta"
        best = max(approvals.values(), key=lambda a: level_rank(a.get("level")), default=None)

        async def apply(c: dict[str, Any]) -> dict[str, Any]:
            if c.get("status") not in ("PROPOSED", "PENDING_APPROVAL"):
                return c
            level = c.get("approvalLevelRequired") or "NONE"
            args: dict[str, Any] = {"target_bill_id": c["billId"], "reason": reason, "method": c["method"],
                                    "review_case_id": env.reviewCaseId, "correlation_id": env.correlationId}
            if level == "NONE":
                if mvp and not confirmed:
                    return c                                           # MVP: el analista confirma antes
            else:
                if not best or level_rank(best.get("level")) < level_rank(level):
                    return {**c, "status": "PENDING_APPROVAL"}
                args["approval_ref"], args["approval_level"] = best["ref"], best["level"]
            r = await self.call_direct("apply_adjustment", args, "aplicar abono", traces, quiet=True)
            d, err = data_of(r), error_of(r)
            if err:
                return {**c, "status": "FAILED", "note": f"{err.get('code')}: {err.get('reason')}"}
            return {**c, "status": "APPLIED", "adjustmentId": d.get("id"), "amount": ms(d.get("amount")) or c.get("amount")}

        current = list(env.contextSlice.get("credits") or [])
        updated = await self._bulk(current, apply, "apply_adjustment")
        credits = [Credit(**c) for c in updated]
        summary = _credit_summary(credits)
        dump = [c.model_dump() for c in credits]
        pending = [c for c in credits if c.status in ("PROPOSED", "PENDING_APPROVAL")]
        return WorkerResult(taskId=env.taskId, status="NEEDS_APPROVAL" if pending else "COMPLETED",
                            result={"credits": dump, "summary": summary}, rationale=sub["rationale"],
                            contextDelta={"credits": dump, "creditSummary": summary},
                            confidence=sub["confidence"], toolCalls=traces, openQuestions=sub["openQuestions"])

    async def _do_release(self, env, sub, traces) -> WorkerResult:
        cyc = env.contextSlice.get("billCycle") or {}
        r = await self.call_direct("release_bill", {
            "bill_cycle_id": cyc.get("billCycleId") or cyc.get("name"),
            "release_decision_id": env.parameters["releaseDecisionId"], "correlation_id": env.correlationId},
            "liberación tras G3", traces)
        d, err = data_of(r), error_of(r)
        if err or not d:
            return self._failed(env, traces, str((err or {}).get("status", "500")), (err or {}).get("code", "RELEASE_FAILED"),
                                (err or {}).get("reason", "release_bill failed"))
        rel = ReleaseResult(billsReleased=d.get("billsReleased", 0), billsStillHeld=d.get("billsStillHeld", 0),
                            billsNotReleased=(d.get("billsNotReleased") or [])[:50],
                            releaseDecisionId=env.parameters["releaseDecisionId"], billCycle=d.get("billCycle"))
        return WorkerResult(taskId=env.taskId, status="COMPLETED", result={"release": rel.model_dump()},
                            contextDelta={"release": rel.model_dump()}, rationale=sub["rationale"],
                            confidence=sub["confidence"], toolCalls=traces, openQuestions=sub["openQuestions"])

    async def _do_apply_holds(self, env, sub, traces) -> WorkerResult:
        cyc = env.contextSlice.get("billCycle") or {}
        held: set[str] = set()
        offset = 0
        while True:                                                     # facturas retenidas del ciclo
            r = await self.call_direct("list_bills", {"bill_cycle_id": cyc.get("billCycleId") or cyc.get("name"),
                                                      "state": "onHold", "limit": 100, "offset": offset},
                                       "retenciones actuales", traces, quiet=True)
            page = data_of(r) or []
            held |= {b["id"] for b in page}
            offset += len(page)
            if len(page) < 100 or offset >= int((r or {}).get("totalCount", 0)):
                break
        report = []
        for d in env.contextSlice.get("decisions") or []:
            if d.get("decision") != "HOLD":
                continue
            g = next((x for x in env.contextSlice.get("anomalyGroups") or [] if x["groupId"] == d.get("groupId")), {})
            missing = [b for b in g.get("billIds") or [] if b not in held]
            fixed = 0
            for b in missing:
                h = await self.call_direct("hold_bill", {"bill_id": b, "decision_ref": d["decisionId"],
                                                         "reason": g.get("pattern") or "Retención por revisión",
                                                         "review_case_id": env.reviewCaseId,
                                                         "anomaly_group_id": d.get("groupId")},
                                           "retención que faltaba", traces, quiet=True)
                fixed += 0 if error_of(h) else 1
            report.append({"decisionId": d["decisionId"], "groupId": d.get("groupId"),
                           "bills": len(g.get("billIds") or []), "missing": len(missing), "fixed": fixed})
        return WorkerResult(taskId=env.taskId, status="COMPLETED", result={"holds": report},
                            contextDelta={"holds": report}, rationale=sub["rationale"],
                            confidence=sub["confidence"], toolCalls=traces, openQuestions=sub["openQuestions"])

    def _normalize_submit(self, sub: dict[str, Any]) -> dict[str, Any]:
        status = sub.get("status")
        method = sub.get("method")
        return {
            "status": status if status in ("COMPLETED", "NEEDS_INPUT", "FAILED") else "NEEDS_INPUT",
            "method": method if method in ("RECALCULATION", "NO_ACTION") else None,
            "reason": clean_text(sub.get("reason"))[:200],
            "reply": clean_text(sub.get("reply")),
            "rationale": clean_text(sub.get("rationale")),
            "confidence": clamp_confidence(sub.get("confidence", 0.0)),
            "openQuestions": [clean_text(q) for q in sub.get("openQuestions") or [] if str(q).strip()],
        }


def _g2_passed(env: InvocationEnvelope) -> bool:
    return ((env.contextSlice.get("gates") or {}).get("G2") or {}).get("status") == "PASSED"


def _credit_summary(credits: list[Credit]) -> dict[str, Any]:
    by: dict[str, dict[str, Any]] = {}
    for c in credits:
        if c.status in ("NOTHING_TO_CREDIT", "FAILED"):
            continue
        b = by.setdefault(c.approvalLevelRequired, {"count": 0, "amount": 0.0, "applied": 0})
        b["count"] += 1
        b["amount"] = round(b["amount"] + (c.amount.value if c.amount else 0), 2)
        b["applied"] += 1 if c.status == "APPLIED" else 0
    return {
        "byLevel": by,
        "total": {"value": round(sum(c.amount.value for c in credits if c.amount and c.status not in
                                     ("NOTHING_TO_CREDIT", "FAILED")), 2), "unit": "EUR"},
        "creditNotes": sum(1 for c in credits if c.method == "creditNote" and c.status != "FAILED"),
        "applied": sum(1 for c in credits if c.status == "APPLIED"),
        "pendingApproval": sum(1 for c in credits if c.status == "PENDING_APPROVAL"),
        "nothingToCredit": sum(1 for c in credits if c.status == "NOTHING_TO_CREDIT"),
        "failed": sum(1 for c in credits if c.status == "FAILED"),
    }
