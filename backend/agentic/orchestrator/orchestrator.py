"""
Orchestrator de la agencia Bill Review (hub-and-spoke, P4): un único chat para el analista.

Los workers (Bill Reviewer, Bill Corrector) no se llaman entre sí: el Orchestrator decide a quién
invocar, construye cada envelope con el mínimo contexto, fusiona su contextDelta en el Review Case
context y gestiona las puertas humanas, siempre en código (sin LLM):

  review_cycle ─► trace_root_cause ─► propose_hold ──G1 (analista)──► HELD
       │                                   │
       │                    G2 (gestor de catálogo corrige la causa) ─► CAUSE_FIXED_BY_PERSON
       │                                   │
       │            recalculate_bills (Corrector) ─► RECALCULATED ─► recheck_bills (Reviewer) ─► RECHECKED
       │                                   │
       │      find_issued_impact ─► propose_credits ──mandato L1/L2──► apply_credits
       │                                   │
       └── ciclo limpio ──────────G3 (responsable de operaciones)──► release_cycle ─► RELEASED
                                           │
                               propose_rule ──aprobación de regla──► LEARNED

Segregación de funciones: el rol activo (selector de la UI) solo decide las puertas de su mandato.
Las escrituras que siguen a una puerta (decisión HOLD/RELEASE con approval_ref, liberación) se
ejecutan tal cual las vio el aprobador, sin reinterpretación del LLM.

Las sesiones MCP se abren y cierran SIEMPRE desde la tarea dueña de la conexión (start/stop):
requisito de anyio. Los turnos (handle_*) pueden correr en otra tarea.
"""

from __future__ import annotations

import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from agents.bill_corrector.agent import BillCorrectorAgent, level_rank
from agents.bill_reviewer.agent import BillReviewerAgent
from agents.common.base_agent import OnEvent, _root_cause, create_message, data_of, error_of
from agents.common.mappers import map_case
from contracts.envelope import Constraints, InvocationEnvelope, WorkerResult
from orchestrator import pbc_http
from orchestrator.review_context import ReviewContext, status_rank

ROUTER_MODEL = os.getenv("ORCHESTRATOR_MODEL", "claude-haiku-5-5")
DEFAULT_CYCLE = os.getenv("REVIEW_CYCLE", "2026-12-D01")
DEFAULT_PROFILE = os.getenv("MATURITY_PROFILE", "INDUSTRIALIZED")
G2_DEFAULT_END = os.getenv("G2_FIX_END_DATE", "2027-10-31T23:59:59+00:00")
CYCLE_RE = re.compile(r"\b(20\d\d-\d\d-D(?:01|15))\b", re.I)

# Roles de la demo y su mandato (gates que deciden y nivel máximo de abono que aprueban)
ROLES: list[dict[str, Any]] = [
    {"id": "ANALYST", "label": "Analista de facturación", "gates": ["G1"], "creditLevel": "NONE"},
    {"id": "CATALOG_MANAGER", "label": "Gestor/a de catálogo", "gates": ["G2"], "creditLevel": None},
    {"id": "BILLING_OPS_LEAD", "label": "Responsable de operaciones de facturación", "gates": ["G1", "G3"],
     "creditLevel": "L1"},
    {"id": "FINANCE_CONTROLLER", "label": "Controller financiero", "gates": [], "creditLevel": "L2"},
    {"id": "RA_LEAD", "label": "Responsable de revenue assurance", "gates": ["RULE"], "creditLevel": None},
]
GATE_OWNER = {"G1": "ANALYST", "G2": "CATALOG_MANAGER", "G3": "BILLING_OPS_LEAD", "RULE": "RA_LEAD"}

ACTIONS: dict[str, tuple[str, str]] = {
    "review_cycle": ("bill-reviewer", "revisar el ciclo tras el bill run (¿algo raro antes de liberar?)"),
    "explain_group": ("bill-reviewer", "explicar un grupo de anomalías y su evidencia"),
    "trace_root_cause": ("bill-reviewer", "buscar y confirmar la causa raíz (catálogo, pedido, rating…)"),
    "propose_hold": ("bill-reviewer", "retener / bloquear facturas de los grupos con anomalías"),
    "recheck_bills": ("bill-reviewer", "re-comprobar facturas ya recalculadas"),
    "find_issued_impact": ("bill-reviewer", "buscar facturas ya emitidas (ciclos anteriores) con el mismo error"),
    "propose_rule": ("bill-reviewer", "añadir el patrón a las reglas de revisión"),
    "recalculate_bills": ("bill-corrector", "recalcular las facturas retenidas con la causa corregida"),
    "propose_credits": ("bill-corrector", "proponer abonos para las facturas emitidas con error"),
    "apply_credits": ("bill-corrector", "aplicar los abonos propuestos/aprobados"),
    "apply_holds": ("bill-corrector", "comprobar que las retenciones han llegado a las facturas"),
    "explain_correction": ("bill-corrector", "explicar una corrección o un abono de una factura"),
    "release": ("orchestrator", "liberar el ciclo / las facturas para emitirlas (puerta G3)"),
    "status": ("orchestrator", "estado y resumen del caso, ayuda"),
}

ROUTE_TOOL = {
    "name": "route",
    "description": "Decide qué acción atiende el mensaje del analista.",
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(ACTIONS)},
            "groupId": {"type": ["string", "null"], "description": "groupId del grupo al que se refiere, si alguno"},
            "reason": {"type": "string"},
        },
        "required": ["action", "groupId", "reason"],
        "additionalProperties": False,
    },
}

ROUTER_PROMPT = ("Eres el router del Orchestrator de una agencia de revisión de facturas (B2C) de un operador "
                 "de telecomunicaciones. Clasifica el último mensaje del analista en UNA acción y llama a la "
                 "tool `route` (siempre, sin texto adicional).\nAcciones:\n"
                 + "\n".join(f"- {k}: {v[1]}" for k, v in ACTIONS.items())
                 + "\nSi el mensaje menciona un grupo (p. ej. «el de la promoción», «los duplicados», «el más "
                   "grande»), indica su groupId de la lista de grupos; si no, null.")

KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("propose_rule", ("regla",)),
    ("apply_credits", ("aplica los abonos", "aplicar abonos", "aplica el abono")),
    ("propose_credits", ("abono", "crédito", "credito", "compens")),
    ("find_issued_impact", ("emitid", "ciclo anterior", "ya enviad")),
    ("recalculate_bills", ("recalcul",)),
    ("recheck_bills", ("re-check", "recheck", "recomprueba", "vuelve a comprobar")),
    ("release", ("libera", "liberar", "emitir")),
    ("propose_hold", ("retén", "reten", "bloque", "hold")),
    ("trace_root_cause", ("causa", "raíz", "raiz", "por qué", "porque")),
    ("explain_group", ("explica", "muéstrame", "muestrame", "grupo", "detalle")),
    ("status", ("estado", "resumen", "ayuda")),
    ("review_cycle", ("revisa", "raro", "anomal", "ciclo")),
]


@dataclass
class Outcome:
    """Resultado de un turno para la UI."""
    agent: str
    reply: str
    status: str
    confidence: float | None = None
    openQuestions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    result: dict[str, Any] | None = None
    gate: dict[str, Any] | None = None             # tarjeta de puerta humana pendiente
    suggestions: list[str] = field(default_factory=list)


class Orchestrator:
    def __init__(self, on_event: OnEvent | None = None, maturity_profile: str | None = None,
                 bill_cycle: str | None = None) -> None:
        self._on_event = on_event
        self.reviewer = BillReviewerAgent(on_event=on_event)
        self.corrector = BillCorrectorAgent(on_event=on_event)
        self.ctx = ReviewContext(bill_cycle_name=bill_cycle or DEFAULT_CYCLE,
                                 maturity_profile=maturity_profile or DEFAULT_PROFILE)
        self.role = "ANALYST"
        self.cycle_status: dict[str, Any] | None = None

    async def _emit(self, event: dict[str, Any]) -> None:
        await self.reviewer._emit({"layer": "orchestrator", "agent": "orchestrator", **event})

    # ── Ciclo de vida (llamar desde la tarea dueña de las sesiones MCP) ────
    async def start(self) -> None:
        await self.reviewer.start()
        await self.corrector.start()
        await self.load_case()

    async def stop(self) -> None:
        await self.corrector.stop()
        await self.reviewer.stop()

    def capabilities(self) -> dict[str, Any]:
        def st(a):
            return {"state": "up" if a.started else "down", "model": a.MODEL, "missing": a.missing_servers}
        return {"agents": {"bill-reviewer": st(self.reviewer), "bill-corrector": st(self.corrector)},
                "routerModel": ROUTER_MODEL, "role": self.role, "roles": ROLES,
                "maturityProfile": self.ctx.maturity_profile, "billCycle": self.ctx.bill_cycle_name,
                "caseLocked": bool(self.ctx.case_id)}

    async def set_role(self, role_id: str) -> None:
        if any(r["id"] == role_id for r in ROLES):
            self.role = role_id
            await self._emit({"type": "role", "role": role_id, "label": self._role()["label"]})

    def set_profile(self, profile: str) -> bool:
        """El perfil de madurez se fija al abrir el caso; después es el del caso."""
        if self.ctx.case_id or profile not in ("MVP", "INDUSTRIALIZED", "ENTERPRISE"):
            return False
        self.ctx.maturity_profile = profile
        return True

    def reset(self, bill_cycle: str | None = None) -> None:
        self.ctx = ReviewContext(bill_cycle_name=bill_cycle or self.ctx.bill_cycle_name,
                                 maturity_profile=self.ctx.maturity_profile)
        self.cycle_status = None

    def _role(self, role_id: str | None = None) -> dict[str, Any]:
        rid = role_id or self.role
        return next((r for r in ROLES if r["id"] == rid), ROLES[0])

    # ── Caso: carga y refresco desde el PBC ────────────────────────────────
    async def load_case(self) -> None:
        """Retoma el caso abierto (o el último) del ciclo, si existe."""
        st = data_of(await self.reviewer.call_direct("get_cycle_status", {"bill_cycle_id": self.ctx.bill_cycle_name},
                                                     "estado del ciclo al conectar"))
        self.cycle_status = st
        cases = (st or {}).get("reviewCases") or []
        if not cases:
            return
        open_ = [c for c in cases if c.get("status") not in ("RELEASED", "LEARNED")]
        pick = open_[0] if open_ else cases[0]
        await self.sync_case(pick["id"])
        self.ctx.decide("CASE", "RESUMED", "orchestrator", reviewCaseId=pick["id"], status=self.ctx.status)

    async def sync_case(self, case_id: str | None = None) -> None:
        cid = case_id or self.ctx.case_id
        if not cid:
            return
        c = data_of(await self.reviewer.call_direct("open_review_case", {"review_case_id": cid},
                                                    "refresco del caso", quiet=True))
        if not c:
            return
        self.ctx.set_case(map_case(c))
        self._infer_gates()
        await self._emit({"type": "case_sync", "reviewCaseId": cid, "status": self.ctx.status,
                          "version": self.ctx.version})

    def _infer_gates(self) -> None:
        """Estado de las puertas deducible del caso persistido (al retomar o tras cada turno)."""
        gates, status = self.ctx.gates, self.ctx.status
        cat = self._catalog_group()
        if cat and gates["G2"]["status"] in ("NOT_REQUIRED", "PENDING"):
            if status_rank(status) >= status_rank("CAUSE_FIXED_BY_PERSON"):
                gates["G2"] = {"status": "PASSED", "by": "(caso retomado)", "pointer": cat["rootCause"].get("pointer")}
            else:
                gates["G2"] = {"status": "PENDING", "pointer": cat["rootCause"].get("pointer"), "groupId": cat["groupId"]}
        if status in ("RELEASED", "LEARNED") and gates["G3"]["status"] != "APPROVED":
            gates["G3"] = {"status": "APPROVED", "by": "(caso retomado)"}
        if any(d.get("decision") == "HOLD" and d.get("gate") == "G1" for d in self.ctx.data.get("decisions") or []) \
                and gates["G1"]["status"] in ("NOT_REQUIRED", "PENDING") and not self.ctx.data.get("pendingHolds"):
            gates["G1"] = {**gates["G1"], "status": "APPROVED"}

    def _catalog_group(self) -> dict[str, Any] | None:
        return next((g for g in self.ctx.groups if (g.get("rootCause") or {}).get("domain") == "CATALOG"), None)

    async def _patch_case(self, to: str, why: str) -> bool:
        """Movimiento del caso que es del Orchestrator (bloqueo optimista por versión)."""
        await self.sync_case()
        if self.ctx.status == to:
            return True
        t0 = time.perf_counter()
        try:
            c = await pbc_http.patch_case(self.ctx.case_id, to, self.ctx.version)
            ok, msg = True, f"{c.get('status')} v{c.get('version')}"
        except pbc_http.PbcError as e:
            ok, msg = False, f"{e.code}: {e.reason}"
        await self._emit({"type": "http", "method": "PATCH", "path": f"/reviewCase/{self.ctx.case_id}",
                          "body": {"status": to}, "ok": ok, "message": msg,
                          "durationMs": int((time.perf_counter() - t0) * 1000)})
        self.ctx.decide("CASE", f"→ {to}" if ok else f"→ {to} rechazado", "orchestrator", why=why, result=msg)
        await self.sync_case()
        return ok

    # ── Turno de chat ──────────────────────────────────────────────────────
    async def handle_message(self, text: str) -> Outcome:
        self.ctx.requests.append(text)
        m = CYCLE_RE.search(text)
        if m and m.group(1).upper() != self.ctx.bill_cycle_name.upper():
            new = m.group(1)[:8] + m.group(1)[8:].upper()
            self.reset(new)
            self.ctx.requests.append(text)
            await self._emit({"type": "cycle_switch", "billCycle": new})
            await self.load_case()
        action, gid, reason = await self._classify(text)
        return await self.dispatch(action, text, gid, reason)

    async def dispatch(self, action: str, text: str, gid: str | None = None, reason: str = "") -> Outcome:
        agent = ACTIONS.get(action, ("orchestrator", ""))[0]
        notes: list[str] = []
        if action not in ("review_cycle", "status") and not self.ctx.case_id:
            notes.append(f"Aún no hay caso para **{self.ctx.bill_cycle_name}**: reviso primero el ciclo.")
            action, agent, reason = "review_cycle", "bill-reviewer", "sin caso abierto"
        await self._emit({"type": "route", "to": agent, "action": action, "groupId": gid, "reason": reason,
                          "stage": self.ctx.status})
        self.ctx.decide("ROUTE", action, "orchestrator", to=agent, reason=reason)
        if action == "status":
            out = self._status_outcome()
        elif action == "release":
            out = await self._request_release()
        elif agent == "bill-reviewer":
            out = await self._reviewer_turn(action, text, gid)
        else:
            out = await self._corrector_turn(action, text, gid)
        out.notes = notes + out.notes
        if not out.suggestions:
            out.suggestions = self.next_steps()
        return out

    # ── Bill Reviewer ──────────────────────────────────────────────────────
    async def _reviewer_turn(self, action: str, text: str, gid: str | None) -> Outcome:
        params: dict[str, Any] = {}
        slice_: dict[str, Any] = self._base_slice(text)
        if action == "review_cycle":
            params = {"billCycle": self.ctx.bill_cycle_name, "owner": self._role("ANALYST")["label"]}
            if self.ctx.case_id:
                slice_["anomalyGroups"] = self.ctx.brief_groups()
        elif action in ("explain_group", "trace_root_cause"):
            slice_["anomalyGroups"] = self.ctx.brief_groups(with_bills=5)
            params = {"groupId": gid}
        elif action == "propose_hold":
            ids = [gid] if gid else [g["groupId"] for g in self.ctx.groups
                                     if g.get("status") == "OPEN" and g.get("proposedDecision") == "HOLD"]
            if not ids:
                return Outcome(agent="orchestrator", status="NEEDS_INPUT",
                               reply="No hay grupos abiertos con retención propuesta: "
                                     + ", ".join(f"{g.get('pattern')} → {g.get('status')}" for g in self.ctx.groups))
            slice_["anomalyGroups"] = self.ctx.brief_groups()
            params = {"groupIds": ids}
        elif action == "recheck_bills":
            gid = gid or self._recalculated_group()
            slice_["anomalyGroups"] = self.ctx.brief_groups()
            slice_["correctionSummary"] = self.ctx.data.get("correctionSummary")
            params = {"groupId": gid}
        elif action == "find_issued_impact":
            slice_["anomalyGroups"] = self.ctx.brief_groups()
        elif action == "propose_rule":
            slice_["anomalyGroups"] = self.ctx.brief_groups()
            imp = self.ctx.data.get("previousCycleImpact") or {}
            slice_["previousCycleImpact"] = {k: v for k, v in imp.items() if k != "issuedBillIds"}
        result = await self._invoke(self.reviewer, action, slice_, params,
                                    timeout=420 if action in ("review_cycle", "find_issued_impact", "propose_rule") else 300)
        return await self._after_reviewer(action, result, gid)

    async def _after_reviewer(self, action: str, r: WorkerResult, gid: str | None) -> Outcome:
        if r.status == "FAILED":
            return self._failed_outcome("bill-reviewer", r, "No hay detección solo con LLM: el caso pasa a la cola "
                                                            "de revisión manual.")
        await self._merge("bill-reviewer", r)
        gate = None
        gates = self.ctx.gates
        if action == "propose_hold":
            pend = self.ctx.data.get("pendingHolds") or []
            if pend:
                gates["G1"] = {"status": "PENDING", "groups": [p["groupId"] for p in pend]}
                await self._gate_event("G1", "HOLD_PROPOSED", "bill-reviewer", groups=gates["G1"]["groups"])
                gate = self._gate_card("G1")
            auto = [d for d in self.ctx.data.get("decisions") or [] if d.get("decision") == "HOLD"
                    and d.get("decidedBy") == "RULE"]
            for d in auto:
                self.ctx.decide("G1", "AUTO_HOLD (política de hold)", "RULE", groupId=d.get("groupId"),
                                decisionId=d.get("decisionId"))
        # La tarjeta G2 solo acompaña a turnos sobre el grupo con causa en catálogo (o sin grupo concreto)
        g2_group = gates["G2"].get("groupId") or (self._catalog_group() or {}).get("groupId")
        if action in ("trace_root_cause", "explain_group") and gates["G2"]["status"] == "PENDING" \
                and (not gid or gid == g2_group):
            gate = self._gate_card("G2")
            await self._gate_event("G2", "CATALOG_FIX_REQUIRED", "bill-reviewer", pointer=gates["G2"].get("pointer"))
        if action == "recheck_bills":
            rc = self.ctx.data.get("recheck") or {}
            if rc.get("status") == "PASS":
                gate = await self._prepare_release()
        if action == "review_cycle" and self.ctx.status == "NO_ANOMALIES":
            gate = await self._prepare_release()
        if action == "propose_rule":
            rules = [x for x in self.ctx.data.get("ruleProposals") or [] if x.get("status") == "PROPOSED"]
            if rules:
                gates["RULE"] = {"status": "PENDING", "ruleIds": [x["proposalId"] for x in rules]}
                gate = self._gate_card("RULE")
        return Outcome(agent="bill-reviewer", status=r.status, confidence=r.confidence, reply=self.reviewer.last_reply
                       or r.rationale, openQuestions=r.openQuestions, result=r.result, gate=gate)

    # ── Bill Corrector ─────────────────────────────────────────────────────
    async def _corrector_turn(self, action: str, text: str, gid: str | None,
                              params: dict[str, Any] | None = None) -> Outcome:
        params = dict(params or {})
        slice_ = self._base_slice(text)
        slice_["gates"] = self.ctx.gates
        notes: list[str] = []
        if action == "recalculate_bills":
            g = self.ctx.group(gid) or self._catalog_group() or next(
                (x for x in self.ctx.groups if x.get("status") == "HELD"), None)
            if not g:
                return Outcome(agent="orchestrator", status="NEEDS_INPUT", reply="No hay ningún grupo retenido que recalcular.")
            if self.ctx.gates["G2"]["status"] != "PASSED" and (g.get("rootCause") or {}).get("domain") == "CATALOG":
                # Puerta en código: sin G2 no se invoca al Corrector (spec §M: NEEDS_INPUT y nada cambia)
                await self._gate_event("G2", "RECALCULATION_BLOCKED", "orchestrator", groupId=g["groupId"])
                return Outcome(agent="orchestrator", status="NEEDS_INPUT", gate=self._gate_card("G2"),
                               reply="**No recalculo todavía:** la causa raíz está en el catálogo y aún no está "
                                     "corregida en origen (puerta **G2**). Recalcular con el catálogo erróneo "
                                     "reproduciría el error.\n\nEl **gestor de catálogo** debe corregirla; cambia el "
                                     "rol en la cabecera para actuar como tal.")
            slice_["anomalyGroup"] = g
            slice_["rootCause"] = g.get("rootCause")
        elif action == "propose_credits":
            if not (self.ctx.data.get("previousCycleImpact") or {}).get("issuedBillIds"):
                notes.append("Primero busco las facturas ya emitidas con el mismo error (Bill Reviewer).")
                first = await self._reviewer_turn("find_issued_impact", text, None)
                if first.status == "FAILED" or not (self.ctx.data.get("previousCycleImpact") or {}).get("issuedBillIds"):
                    first.notes = notes + first.notes
                    return first
                notes.append(first.reply)
            slice_["previousCycleImpact"] = self.ctx.data["previousCycleImpact"]
        elif action == "apply_credits":
            slice_["credits"] = self.ctx.data.get("credits") or []
            slice_["creditReason"] = self.ctx.data.get("creditReason")
            params.setdefault("approvals", self.ctx.approvals)
            params.setdefault("confirmed", True)          # lo pide el analista en el chat
        elif action == "apply_holds":
            slice_["decisions"] = self.ctx.data.get("decisions") or []
            slice_["anomalyGroups"] = self.ctx.groups
        elif action == "release_cycle":
            slice_["anomalyGroups"] = self.ctx.brief_groups()
        elif action == "explain_correction":
            slice_["corrections"] = (self.ctx.data.get("corrections") or [])[:20]
            slice_["credits"] = (self.ctx.data.get("credits") or [])[:20]
            slice_["correctionSummary"] = self.ctx.data.get("correctionSummary")
            slice_["creditSummary"] = self.ctx.data.get("creditSummary")
        timeout = 600 if action in ("recalculate_bills", "propose_credits", "apply_credits") else 300
        r = await self._invoke(self.corrector, action, slice_, params, timeout=timeout)
        out = await self._after_corrector(action, r, slice_)
        out.notes = notes + out.notes
        return out

    async def _after_corrector(self, action: str, r: WorkerResult, slice_: dict[str, Any]) -> Outcome:
        if r.status == "FAILED":
            return self._failed_outcome("bill-corrector", r, "No se ha liberado ni corregido nada a medias.")
        await self._merge("bill-corrector", r)
        reply = self.corrector.last_reply or r.rationale
        gate, notes = None, []
        if action == "recalculate_bills" and r.status == "COMPLETED":
            s = self.ctx.data.get("correctionSummary") or {}
            notes.append(f"Recalculadas **{s.get('recalculated', 0)}** facturas por el Customer Bill PBC "
                         f"(Δ total {s.get('totalDelta', {}).get('value', 0):.2f} €)"
                         + (f"; **{s['failed']}** con error, siguen retenidas." if s.get("failed") else "."))
            if s.get("recalculated") and self.ctx.status == "CAUSE_FIXED_BY_PERSON":
                await self._patch_case("RECALCULATED", "recalculate_bills completado")
            # Hub-and-spoke: el Orchestrator encadena el re-check del Bill Reviewer
            gid = (slice_.get("anomalyGroup") or {}).get("groupId")
            chk = await self._reviewer_turn("recheck_bills", "Re-comprueba las facturas recalculadas.", gid)
            notes.append("**Re-check (Bill Reviewer):**\n" + chk.reply)
            gate = chk.gate
            if chk.status == "FAILED":
                notes.append("El re-check ha fallado: las facturas siguen retenidas.")
        if action == "propose_credits":
            s = self.ctx.data.get("creditSummary") or {}
            levels = sorted({c["approvalLevelRequired"] for c in self.ctx.data.get("credits") or []
                             if c.get("status") == "PENDING_APPROVAL"}, key=level_rank)
            self.ctx.gates["CREDITS"] = {"status": "PENDING" if levels else "READY", "levels": levels,
                                         "summary": s}
            gate = self._gate_card("CREDITS")
        if action == "apply_credits":
            pend = [c for c in self.ctx.data.get("credits") or [] if c.get("status") in ("PROPOSED", "PENDING_APPROVAL")]
            levels = sorted({c["approvalLevelRequired"] for c in pend}, key=level_rank)
            self.ctx.gates["CREDITS"] = {"status": "PENDING" if pend else "DONE", "levels": levels,
                                         "summary": self.ctx.data.get("creditSummary")}
            if pend:
                gate = self._gate_card("CREDITS")
        return Outcome(agent="bill-corrector", status=r.status, confidence=r.confidence, reply=reply,
                       openQuestions=r.openQuestions, result=r.result, gate=gate, notes=notes)

    # ── Invocación común ───────────────────────────────────────────────────
    def _base_slice(self, text: str) -> dict[str, Any]:
        c = self.ctx.case
        return {"billCycle": self.ctx.bill_cycle(),
                "reviewCase": {k: c.get(k) for k in ("id", "status", "version", "maturityProfile")} if c else None,
                "request": text, "conversation": self.ctx.requests[-6:]}

    async def _invoke(self, agent, action: str, slice_: dict[str, Any], params: dict[str, Any],
                      timeout: int = 300) -> WorkerResult:
        env = InvocationEnvelope(
            reviewCaseId=self.ctx.case_id, contextVersion=self.ctx.version, agent=agent.AGENT_ID, action=action,
            contextSlice=slice_, parameters=params,
            constraints=Constraints(maturityProfile=self.ctx.maturity_profile, maxToolCalls=30, timeoutSeconds=timeout))
        t0 = time.perf_counter()
        await agent._emit({"type": "turn_start", "layer": "agent", "action": action, "taskId": env.taskId,
                           "reviewCaseId": env.reviewCaseId, "contextVersion": env.contextVersion})
        r = await agent.execute(env)
        ms_ = int((time.perf_counter() - t0) * 1000)
        await agent._emit({"type": "turn_end", "layer": "agent", "action": action, "status": r.status,
                           "confidence": r.confidence, "toolCalls": len(r.toolCalls),
                           "codeCalls": sum(1 for t in r.toolCalls if t.by == "code"), "durationMs": ms_,
                           "error": r.error.model_dump() if r.error else None})
        self.ctx.invocations.append({"agent": agent.AGENT_ID, "action": action, "status": r.status,
                                     "toolCalls": len(r.toolCalls), "durationMs": ms_, "taskId": env.taskId})
        self.ctx.decide("INVOCATION", f"{agent.AGENT_ID}.{action} → {r.status}", "orchestrator",
                        toolCalls=[t.traceId for t in r.toolCalls][:40])
        return r

    async def _merge(self, agent: str, r: WorkerResult) -> None:
        rejected = self.ctx.merge(agent, r.contextDelta)
        if rejected:
            await self._emit({"type": "delta_rejected", "from": agent, "fields": rejected})
        await self.sync_case()

    def _failed_outcome(self, agent: str, r: WorkerResult, tail: str) -> Outcome:
        msg = r.error.message if r.error else r.rationale
        return Outcome(agent=agent, status="FAILED", result=r.model_dump(mode="json"),
                       reply=f"No he podido completar la acción: {msg}\n\n{tail}")

    async def _gate_event(self, gate: str, decision: str, by: str, **detail: Any) -> None:
        self.ctx.decide(gate, decision, by, **detail)
        await self._emit({"type": "gate", "gate": gate, "decision": decision, "by": by, "detail": detail,
                          "stage": self.ctx.status})

    def _recalculated_group(self) -> str | None:
        s = self.ctx.data.get("correctionSummary") or {}
        if s.get("groupId"):
            return s["groupId"]
        g = next((x for x in self.ctx.groups if x.get("status") in ("HELD", "RECHECK_FAILED")), None)
        return g["groupId"] if g else None

    # ── Puertas humanas ────────────────────────────────────────────────────
    def _can(self, gate: str) -> bool:
        return gate in self._role()["gates"]

    async def handle_gate(self, gate: str, decision: str, comment: str = "", value: str | None = None) -> Outcome:
        role = self._role()
        if gate != "CREDITS" and not self._can(gate):
            await self._gate_event(gate, "DECISION_BLOCKED", role["label"], required=GATE_OWNER.get(gate))
            return Outcome(agent="orchestrator", status="NEEDS_APPROVAL", gate=self._gate_card(gate),
                           reply=f"Como **{role['label']}** no tienes mandato para decidir **{gate}**: la decide "
                                 f"**{self._role(GATE_OWNER[gate])['label']}**. Cambia el rol en la cabecera.")
        handler = {"G1": self._decide_g1, "G2": self._decide_g2, "G3": self._decide_g3,
                   "RULE": self._decide_rule, "CREDITS": self._decide_credits}.get(gate)
        if not handler:
            return Outcome(agent="orchestrator", status="NEEDS_INPUT", reply=f"Puerta desconocida: {gate}")
        out = await handler(decision, comment.strip(), value, role)
        if not out.suggestions:
            out.suggestions = self.next_steps()
        return out

    async def _decide_g1(self, decision, comment, value, role) -> Outcome:
        pend = self.ctx.data.get("pendingHolds") or []
        if self.ctx.gates["G1"]["status"] != "PENDING" or not pend:
            return Outcome(agent="orchestrator", status="NEEDS_INPUT", reply="No hay ninguna retención pendiente de G1.")
        if decision != "approve":
            self.ctx.gates["G1"] = {"status": "REJECTED", "by": role["label"], "comment": comment}
            self.ctx.data["pendingHolds"] = []
            await self._gate_event("G1", "REJECTED", role["label"], comment=comment)
            return Outcome(agent="orchestrator", status="COMPLETED",
                           reply=f"❌ Retención **rechazada** por {role['label']}. Los grupos quedan abiertos: "
                                 "bloquean la liberación de la partición hasta que se decidan.")
        ref = f"apr-g1-{uuid.uuid4().hex[:8]}"
        lines, held = [], 0
        for p in pend:
            r = await self.reviewer.call_direct("set_review_decision", {
                "review_case_id": self.ctx.case_id, "decision": "HOLD", "anomaly_group_id": p["groupId"],
                "rationale": comment or p.get("rationale") or "Retención aprobada por el analista (G1)",
                "approval_ref": ref, "approver": role["label"], "correlation_id": uuid.uuid4().hex},
                "G1 aprobada: decisión HOLD")
            d, err = data_of(r), error_of(r)
            if err:
                lines.append(f"- {p.get('pattern')}: **error** {err.get('code')} — {err.get('reason')}")
                continue
            res = ((d.get("delivery") or {}).get("results") or {})
            held += int(res.get("held", 0)) + int(res.get("alreadyHeld", 0))
            lines.append(f"- {p.get('pattern')}: **{d.get('billCount')}** facturas → decisión `{d.get('id', '')[:8]}` "
                         f"({', '.join(f'{k} {v}' for k, v in res.items()) or 'sin respuesta del listener'})")
        self.ctx.gates["G1"] = {"status": "APPROVED", "by": role["label"], "ref": ref, "comment": comment}
        self.ctx.data["pendingHolds"] = []
        await self._gate_event("G1", "APPROVED", role["label"], ref=ref, groups=[p["groupId"] for p in pend])
        await self.sync_case()
        return Outcome(agent="orchestrator", status="COMPLETED",
                       reply=f"✅ **Retención aprobada (G1)** por {role['label']} · aprobación `{ref}`\n"
                             + "\n".join(lines)
                             + "\n\nEl Customer Bill PBC ha recibido el `BillReviewDecisionEvent` y retiene las facturas.")

    async def _decide_g2(self, decision, comment, value, role) -> Outcome:
        g2 = self.ctx.gates["G2"]
        ptr = g2.get("pointer") or {}
        if g2["status"] == "PASSED":
            return Outcome(agent="orchestrator", status="COMPLETED", reply="La causa ya está corregida (G2 superada).")
        if g2["status"] != "PENDING" or ptr.get("entity") != "ProductOfferingPrice":
            return Outcome(agent="orchestrator", status="NEEDS_INPUT",
                           reply="No hay ninguna corrección de catálogo pendiente (confirma antes la causa raíz).")
        t0 = time.perf_counter()
        try:
            if decision == "fix":                     # corrección simulada en nombre del gestor de catálogo
                new_end = (value or G2_DEFAULT_END).strip()
                await pbc_http.patch_price_end(ptr["id"], new_end)
                await self._emit({"type": "http", "method": "PATCH", "path": f"TMF620 /productOfferingPrice/{ptr['id']}",
                                  "body": {"validFor": {"endDateTime": new_end}}, "ok": True, "by": role["label"],
                                  "durationMs": int((time.perf_counter() - t0) * 1000)})
            price = await pbc_http.get_price(ptr["id"])
        except pbc_http.PbcError as e:
            return Outcome(agent="orchestrator", status="FAILED", reply=f"No he podido actualizar/leer el catálogo: {e}")
        end = (price.get("validFor") or {}).get("endDateTime")
        period_end = await self._period_end()
        passed = bool(end and period_end and _dt(end) >= _dt(period_end))
        await self._gate_event("G2", "VERIFIED" if passed else "NOT_FIXED", role["label"], pointer=ptr.get("id"),
                               endDateTime=end, periodEnd=period_end)
        if not passed:
            return Outcome(agent="orchestrator", status="NEEDS_INPUT", gate=self._gate_card("G2"),
                           reply=f"La vigencia de **{price.get('name')}** sigue terminando el `{end}`, antes del fin del "
                                 f"periodo facturado (`{period_end}`): **la causa no está corregida**.")
        self.ctx.gates["G2"] = {"status": "PASSED", "by": role["label"], "pointer": ptr, "endDateTime": end,
                                "comment": comment, "simulated": decision == "fix"}
        moved = await self._patch_case("CAUSE_FIXED_BY_PERSON", "G2 verificada en el catálogo")
        return Outcome(agent="orchestrator", status="COMPLETED",
                       reply=f"✅ **Causa corregida en origen (G2)** por {role['label']}.\n"
                             f"- `{price.get('name')}`: `validFor.endDateTime` = **{end}** "
                             f"(cubre el periodo facturado hasta {period_end}).\n"
                             f"- Caso → **{self.ctx.status}**" + ("" if moved else " (no se ha podido mover el caso)")
                             + "\n\nYa se pueden **recalcular** las facturas retenidas.")

    async def _period_end(self) -> str | None:
        st = data_of(await self.reviewer.call_direct("get_cycle_status", {"bill_cycle_id": self.ctx.bill_cycle_name},
                                                     "periodo facturado del ciclo", quiet=True)) or {}
        bp = (st.get("billCycle") or {}).get("billingPeriod") or {}
        return bp.get("endDateTime") or bp.get("end")

    async def _request_release(self) -> Outcome:
        gate = await self._prepare_release()
        if gate is None:
            return Outcome(agent="orchestrator", status="NEEDS_INPUT", reply=self._release_blockers())
        return Outcome(agent="orchestrator", status="NEEDS_APPROVAL", gate=gate,
                       reply="He preparado la **liberación del ciclo** para la puerta **G3**: la decide el "
                             f"**{self._role('BILLING_OPS_LEAD')['label']}** con el paquete de decisión adjunto.")

    async def _prepare_release(self) -> dict[str, Any] | None:
        if self.ctx.status in ("RELEASED", "LEARNED") or self._release_blockers(check_only=True):
            return None
        passed = [g for g in self.ctx.groups if g.get("status") == "RECHECK_PASSED"]
        held = [g for g in self.ctx.groups if g.get("status") in ("HELD", "RECHECK_FAILED")]
        self.ctx.gates["G3"] = {"status": "PENDING", "groupsToRelease": [g["groupId"] for g in passed],
                                "groupsStillHeld": [g["groupId"] for g in held]}
        await self._gate_event("G3", "RELEASE_PROPOSED", "orchestrator", groupsToRelease=len(passed),
                               groupsStillHeld=len(held))
        return self._gate_card("G3")

    def _release_blockers(self, check_only: bool = False) -> str:
        if not self.ctx.case_id:
            return "Primero hay que revisar el ciclo."
        if self.ctx.status in ("RELEASED", "LEARNED"):
            return "" if check_only else f"El ciclo ya está liberado (caso **{self.ctx.status}**)."
        open_ = [g for g in self.ctx.groups if g.get("status") == "OPEN"]
        if open_:
            return ("No se puede liberar: hay grupos **sin decisión** (bloquean la partición):\n"
                    + "\n".join(f"- {g.get('pattern')} ({g.get('billCount')} facturas)" for g in open_)
                    + "\n\nRetén o descarta antes esos grupos.")
        recalc_pending = [g for g in self.ctx.groups if g.get("status") == "HELD"
                          and (g.get("rootCause") or {}).get("domain") == "CATALOG"]
        if recalc_pending:
            return ("No se puede liberar todavía: el grupo con causa en catálogo sigue retenido sin re-check "
                    "superado. Corrige la causa (G2), recalcula y re-comprueba antes.")
        return ""

    async def _decide_g3(self, decision, comment, value, role) -> Outcome:
        g3 = self.ctx.gates["G3"]
        if g3.get("status") != "PENDING":
            return Outcome(agent="orchestrator", status="NEEDS_INPUT", reply="No hay ninguna liberación pendiente de G3.")
        if decision != "approve":
            self.ctx.gates["G3"] = {**g3, "status": "REJECTED", "by": role["label"], "comment": comment}
            await self._gate_event("G3", "REJECTED", role["label"], comment=comment)
            return Outcome(agent="orchestrator", status="COMPLETED",
                           reply=f"❌ Liberación **rechazada** por {role['label']}" + (f": {comment}" if comment else "."))
        ref = f"apr-g3-{uuid.uuid4().hex[:8]}"
        lines = []
        for gid in g3.get("groupsToRelease") or []:
            r = await self.reviewer.call_direct("set_review_decision", {
                "review_case_id": self.ctx.case_id, "decision": "RELEASE", "anomaly_group_id": gid,
                "rationale": comment or "Re-check superado; liberación aprobada (G3)", "approval_ref": ref,
                "approver": role["label"]}, "G3 aprobada: RELEASE del grupo")
            err = error_of(r)
            g = self.ctx.group(gid) or {}
            lines.append(f"- Grupo «{g.get('pattern')}»: " + (f"**error** {err.get('code')}" if err else "RELEASE registrado"))
        r = await self.reviewer.call_direct("set_review_decision", {
            "review_case_id": self.ctx.case_id, "decision": "RELEASE", "scope": "PARTITION",
            "rationale": comment or "Liberación de la partición aprobada (G3)", "approval_ref": ref,
            "approver": role["label"]}, "G3 aprobada: RELEASE de la partición")
        part, err = data_of(r), error_of(r)
        if err:
            await self._gate_event("G3", "PARTITION_RELEASE_REFUSED", role["label"], code=err.get("code"))
            return Outcome(agent="orchestrator", status="NEEDS_INPUT",
                           reply=f"El PBC de revisión no permite liberar la partición: **{err.get('code')}** — "
                                 f"{err.get('reason')}")
        self.ctx.gates["G3"] = {**g3, "status": "APPROVED", "by": role["label"], "ref": ref,
                                "releaseDecisionId": part["id"], "comment": comment}
        await self._gate_event("G3", "APPROVED", role["label"], ref=ref, releaseDecisionId=part["id"])
        await self.sync_case()
        # El Corrector libera con la decisión de G3 (las facturas sin re-check superado siguen retenidas)
        out = await self._corrector_turn("release_cycle", "Libera el ciclo con la decisión de G3.", None,
                                         params={"releaseDecisionId": part["id"]})
        if out.status != "FAILED" and self.ctx.status in ("RECHECKED", "NO_ANOMALIES"):
            await self._patch_case("RELEASED", "liberación del ciclo completada (G3)")
        rel = self.ctx.data.get("release") or {}
        out.notes.insert(0, f"✅ **Liberación aprobada (G3)** por {role['label']} · aprobación `{ref}`\n"
                         + "\n".join(lines)
                         + f"\n- Partición: decisión `{part['id'][:8]}` → **{rel.get('billsReleased', '?')}** facturas "
                           f"liberadas, **{rel.get('billsStillHeld', '?')}** siguen retenidas · caso **{self.ctx.status}**")
        return out

    async def _decide_rule(self, decision, comment, value, role) -> Outcome:
        rules = [x for x in self.ctx.data.get("ruleProposals") or [] if x.get("status") == "PROPOSED"]
        if not rules:
            return Outcome(agent="orchestrator", status="NEEDS_INPUT", reply="No hay ninguna regla propuesta.")
        to = "ACTIVE" if decision == "approve" else "REJECTED"
        lines = []
        for rule in rules:
            try:
                saved = await pbc_http.decide_rule(rule["proposalId"], to, role["label"])
                rule["status"] = saved.get("status", to)
                rule["decidedBy"] = role["label"]
                lines.append(f"- **{rule.get('code')}** {rule.get('name')} → **{rule['status']}**")
                await self._emit({"type": "http", "method": "PATCH", "path": f"/reviewRule/{rule['proposalId']}",
                                  "body": {"status": to}, "ok": True})
            except pbc_http.PbcError as e:
                lines.append(f"- {rule.get('code')}: error {e.code} — {e.reason}")
        self.ctx.gates["RULE"] = {"status": "APPROVED" if to == "ACTIVE" else "REJECTED", "by": role["label"]}
        await self._gate_event("RULE", to, role["label"], rules=[r_["proposalId"] for r_ in rules])
        moved = ""
        if to == "ACTIVE" and self.ctx.status == "RELEASED":
            if await self._patch_case("LEARNED", "regla aprobada"):
                moved = "\n\nEl caso pasa a **LEARNED**: el próximo ciclo ya revisa este patrón."
        return Outcome(agent="orchestrator", status="COMPLETED",
                       reply=f"{'✅' if to == 'ACTIVE' else '❌'} Regla {'aprobada' if to == 'ACTIVE' else 'rechazada'} "
                             f"por {role['label']}:\n" + "\n".join(lines) + moved)

    async def _decide_credits(self, decision, comment, value, role) -> Outcome:
        cg = self.ctx.gates["CREDITS"]
        if cg.get("status") not in ("PENDING", "READY"):
            return Outcome(agent="orchestrator", status="NEEDS_INPUT", reply="No hay abonos pendientes.")
        if decision == "apply":                       # el analista aplica lo que ya está permitido
            return await self._corrector_turn("apply_credits", "Aplica los abonos permitidos.", None,
                                              params={"approvals": self.ctx.approvals, "confirmed": True})
        needed = max(cg.get("levels") or ["NONE"], key=level_rank)
        mine = role.get("creditLevel")
        if mine is None or level_rank(mine) < level_rank(needed):
            await self._gate_event("CREDITS", "DECISION_BLOCKED", role["label"], required=needed, roleLevel=mine)
            who = next(r["label"] for r in ROLES if r.get("creditLevel") == needed)
            return Outcome(agent="orchestrator", status="NEEDS_APPROVAL", gate=self._gate_card("CREDITS"),
                           reply=f"Como **{role['label']}** no tienes mandato para abonos de nivel **{needed}**: "
                                 f"los aprueba **{who}** o un nivel superior.")
        if decision != "approve":
            await self._gate_event("CREDITS", "REJECTED", role["label"], level=needed, comment=comment)
            self.ctx.gates["CREDITS"] = {**cg, "status": "REJECTED", "by": role["label"]}
            return Outcome(agent="orchestrator", status="COMPLETED",
                           reply=f"❌ Abonos por encima de límites **rechazados** por {role['label']}.")
        ref = f"apr-cr-{uuid.uuid4().hex[:8]}"
        self.ctx.approvals[mine] = {"ref": ref, "level": mine, "by": role["label"], "comment": comment}
        await self._gate_event("CREDITS", "APPROVED", role["label"], ref=ref, level=mine)
        out = await self._corrector_turn("apply_credits", "Aplica los abonos aprobados.", None,
                                         params={"approvals": self.ctx.approvals, "confirmed": True})
        out.notes.insert(0, f"✅ **Abonos aprobados por mandato ({mine})** por {role['label']} · aprobación `{ref}`")
        return out

    # ── Tarjetas de decisión (paquete de decisión de cada puerta) ──────────
    def _gate_card(self, gate: str) -> dict[str, Any] | None:
        g = self.ctx.gates.get(gate) or {}
        owner = GATE_OWNER.get(gate)
        card: dict[str, Any] = {"gate": gate, "status": g.get("status"), "approverRole": owner,
                                "approverLabel": self._role(owner)["label"] if owner else None, "lines": [],
                                "actions": []}
        if gate == "G1":
            pend = self.ctx.data.get("pendingHolds") or []
            card["title"] = "G1 · Retención de facturas"
            for p in pend:
                amt = (p.get("amountAtRisk") or {}).get("value", 0)
                card["lines"].append(f"**{p.get('pattern')}** — {p.get('billCount')} facturas · {amt:.2f} € en riesgo · "
                                     f"confianza {p.get('confidence')}")
                card["lines"] += [f"  - política: {x}" for x in p.get("reasons") or []]
                if p.get("rationale"):
                    card["lines"].append(f"  - agente: {p['rationale']}")
            card["actions"] = [{"decision": "approve", "label": "Aprobar retención", "kind": "ok"},
                               {"decision": "reject", "label": "Rechazar", "kind": "ko"}]
        elif gate == "G2":
            ptr = g.get("pointer") or {}
            cat = self._catalog_group() or {}
            card["title"] = "G2 · Corrección de la causa en el catálogo"
            card["lines"] = [f"Causa: {(cat.get('rootCause') or {}).get('description', '')}",
                             f"Entidad: `{ptr.get('entity')}` **{ptr.get('name')}** (`{ptr.get('id')}`)",
                             f"Campo: `{ptr.get('field')}` = **{ptr.get('value')}**",
                             f"Oferta: {(ptr.get('productOffering') or {}).get('name', '')} "
                             f"v{(ptr.get('productOffering') or {}).get('version', '')}",
                             "La corrección la hace una persona en el catálogo. El botón simula su cambio "
                             "(PATCH TMF620) y el Orchestrator lo verifica antes de desbloquear el recálculo."]
            card["input"] = {"name": "value", "label": "Nueva fecha fin", "value": G2_DEFAULT_END}
            card["actions"] = [{"decision": "fix", "label": "Corregir en catálogo (simulado)", "kind": "ok"},
                               {"decision": "confirm", "label": "Ya está corregido: verificar", "kind": ""}]
        elif gate == "G3":
            card["title"] = "G3 · Liberación del ciclo"
            for gid in g.get("groupsToRelease") or []:
                x = self.ctx.group(gid) or {}
                card["lines"].append(f"Liberar grupo **{x.get('pattern')}** ({x.get('billCount')} facturas, re-check "
                                     f"superado)")
            for gid in g.get("groupsStillHeld") or []:
                x = self.ctx.group(gid) or {}
                card["lines"].append(f"Sigue retenido: **{x.get('pattern')}** ({x.get('billCount')} facturas, causa "
                                     f"{(x.get('rootCause') or {}).get('domain', 'sin confirmar')})")
            summ = (self.ctx.case.get("summary") or {})
            card["lines"].append(f"Resto de la partición {self.ctx.bill_cycle_name}: facturas sin anomalías "
                                 f"({summ.get('billsReviewed', '?')} revisadas)")
            card["lines"].append(f"Perfil {self.ctx.maturity_profile}: el release es una decisión de persona (G3).")
            card["actions"] = [{"decision": "approve", "label": "Aprobar liberación", "kind": "ok"},
                               {"decision": "reject", "label": "Rechazar", "kind": "ko"}]
        elif gate == "RULE":
            card["title"] = "Aprobación de regla de revisión"
            for x in self.ctx.data.get("ruleProposals") or []:
                bt = x.get("backtest") or {}
                card["lines"].append(f"**{x.get('code')}** {x.get('name')} · `{x.get('ruleType')}` · {x.get('status')}")
                card["lines"].append(f"  - back-test: {bt.get('billsFlagged', '?')} facturas marcadas en "
                                     f"{bt.get('cyclesScanned', '?')} ciclos · falsos positivos "
                                     f"{bt.get('falsePositiveRate', '?')}")
            card["actions"] = [{"decision": "approve", "label": "Aprobar regla", "kind": "ok"},
                               {"decision": "reject", "label": "Rechazar", "kind": "ko"}]
        elif gate == "CREDITS":
            s = g.get("summary") or self.ctx.data.get("creditSummary") or {}
            card["title"] = "Abonos de facturas emitidas"
            card["approverLabel"] = "según nivel (mandato)"
            for lvl, b in sorted((s.get("byLevel") or {}).items(), key=lambda kv: level_rank(kv[0])):
                who = "sin aprobación" if lvl == "NONE" else next(r["label"] for r in ROLES if r.get("creditLevel") == lvl)
                card["lines"].append(f"Nivel **{lvl}** ({who}): {b['count']} abonos · {b['amount']:.2f} € · "
                                     f"aplicados {b['applied']}")
            if s.get("creditNotes"):
                card["lines"].append(f"{s['creditNotes']} notas de abono (cuentas cerradas)")
            if s.get("nothingToCredit"):
                card["lines"].append(f"{s['nothingToCredit']} facturas sin nada que abonar")
            card["actions"] = [{"decision": "apply", "label": "Aplicar los permitidos", "kind": ""}]
            if g.get("levels"):
                card["actions"].insert(0, {"decision": "approve", "label": f"Aprobar nivel {max(g['levels'], key=level_rank)}",
                                           "kind": "ok"})
        return card

    # ── Respuestas deterministas ───────────────────────────────────────────
    def _status_outcome(self) -> Outcome:
        if not self.ctx.case_id:
            return Outcome(agent="orchestrator", status="COMPLETED",
                           reply=f"No hay caso de revisión para **{self.ctx.bill_cycle_name}** todavía. Pídeme que "
                                 "revise el ciclo para empezar.")
        lines = [f"Caso `{self.ctx.case_id[:8]}` · ciclo **{self.ctx.bill_cycle_name}** · estado **{self.ctx.status}** "
                 f"(v{self.ctx.version}) · perfil {self.ctx.maturity_profile}"]
        for g in self.ctx.groups:
            amt = (g.get("amountAtRisk") or {}).get("value", 0)
            lines.append(f"- {g.get('pattern')}: {g.get('billCount')} facturas · {amt:.2f} € · **{g.get('status')}**"
                         + (f" · causa {g['rootCause'].get('domain')}" if g.get("rootCause") else ""))
        lines.append("Puertas: " + " · ".join(f"{k} {v.get('status')}" for k, v in self.ctx.gates.items()))
        return Outcome(agent="orchestrator", status="COMPLETED", reply="\n".join(lines))

    def next_steps(self) -> list[str]:
        c, gates, d = self.ctx, self.ctx.gates, self.ctx.data
        if not c.case_id:
            return [f"¿Hay algo raro en el ciclo {c.bill_cycle_name} antes de liberarlo?"]
        out: list[str] = []
        if c.status == "NO_ANOMALIES":
            return ["Libera el ciclo"]
        if any(not g.get("rootCause") for g in c.groups) and status_rank(c.status) < status_rank("RECALCULATED"):
            out.append("¿Cuál es la causa raíz de cada grupo?")
        if any(g.get("status") == "OPEN" and g.get("proposedDecision") == "HOLD" for g in c.groups) \
                and gates["G1"]["status"] != "PENDING":
            out.append("Retén las facturas de los grupos con anomalías")
        cat = self._catalog_group()
        if cat and gates["G2"]["status"] == "PASSED" and cat.get("status") == "HELD":
            out.append("Recalcula las facturas retenidas")
        if cat and cat.get("status") in ("RECHECK_PASSED", "RELEASED") and not d.get("previousCycleImpact"):
            out.append("¿Hay facturas ya emitidas con el mismo error?")
        if d.get("previousCycleImpact") and not d.get("credits"):
            out.append("Propón los abonos para las facturas emitidas")
        if c.status == "RECHECKED" and gates["G3"]["status"] not in ("PENDING", "APPROVED"):
            out.append("Libera el ciclo")
        if c.status in ("RELEASED",) and not d.get("ruleProposals"):
            out.append("Añade este patrón a las reglas de revisión")
        return out[:3]

    # ── Routing ────────────────────────────────────────────────────────────
    async def _classify(self, text: str) -> tuple[str, str | None, str]:
        groups = "\n".join(f"- {g['groupId']}: {g.get('pattern')} · {g.get('status')}"
                           + (f" · causa {g['rootCause'].get('domain')}" if g.get("rootCause") else "")
                           for g in self.ctx.groups) or "(sin caso)"
        user = (f"Estado del caso: {self.ctx.status or 'sin caso'}. Puertas: "
                + ", ".join(f"{k}={v.get('status')}" for k, v in self.ctx.gates.items())
                + f"\nGrupos:\n{groups}\n\nMensaje del analista: {text}")
        await self._emit({"type": "llm_request", "layer": "anthropic", "model": ROUTER_MODEL, "messages": 1, "tools": 1})
        t0 = time.perf_counter()
        try:
            r = await create_message(self.reviewer.client, model=ROUTER_MODEL, max_tokens=2000,
                                     system=ROUTER_PROMPT, tools=[ROUTE_TOOL], tool_choice={"type": "auto"},
                                     output_config={"effort": "low"},
                                     messages=[{"role": "user", "content": user}])
            u = r.usage
            out = next((b.input for b in r.content if b.type == "tool_use"), None)
            await self._emit({"type": "llm_response", "layer": "anthropic", "model": r.model,
                              "durationMs": int((time.perf_counter() - t0) * 1000), "stopReason": r.stop_reason,
                              "usage": {"input": u.input_tokens, "output": u.output_tokens,
                                        "cacheRead": u.cache_read_input_tokens or 0,
                                        "cacheWrite": u.cache_creation_input_tokens or 0},
                              "text": f"{(out or {}).get('action')} · {(out or {}).get('reason', '')}",
                              "toolUses": ["route"] if out else []})
            if not out or out.get("action") not in ACTIONS:
                raise ValueError("router did not call route")
            gid = out.get("groupId") if self.ctx.group(out.get("groupId")) else None
            return out["action"], gid, str(out.get("reason", ""))
        except Exception as exc:                 # router caído → heurística por palabras clave
            await self._emit({"type": "llm_response", "layer": "anthropic", "model": ROUTER_MODEL,
                              "durationMs": int((time.perf_counter() - t0) * 1000), "stopReason": "error",
                              "usage": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                              "text": f"router no disponible ({_root_cause(exc)}): heurística", "toolUses": []})
            low = text.lower()
            action = next((a for a, words in KEYWORDS if any(w in low for w in words)), "status")
            if action == "propose_credits" and self.ctx.data.get("credits") and "aplic" in low:
                action = "apply_credits"
            return action, None, "heurística por palabras clave"


def _dt(s: str) -> datetime:
    """ISO fecha u hora → datetime con zona (una fecha sola cuenta hasta el final del día, UTC)."""
    s = s.strip().replace("Z", "+00:00")
    if len(s) == 10:
        s += "T23:59:59+00:00"
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
