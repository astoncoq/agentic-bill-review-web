"""
MCP Server — TMFC031 Customer Bill PBC
Adapter between the agents (Bill Reviewer, Bill Corrector) and the TMF678 Edge Function.

Architecture:
  SID GB922 (schema customer_bill) → tmfc031-customer-bill (TMF678 v5) → THIS MCP SERVER → Agents

Tools (COMPONENT.md §8, names from the Bill Corrector spec §4):
  get_bill_cycle         R    GET   /billCycle/{id}                      Reviewer, Corrector
  list_bills             R    GET   /customerBill                        Reviewer, Corrector
  get_bill_items         R    GET   /customerBill/{id} + /appliedCustomerBillingRate?bill.id=
  hold_bill              W/D  PATCH /customerBill/{id}  state=onHold     Corrector (fallback to the listener)
  recalculate_bill       W/D  POST  /billRecalculation                   Corrector
  release_bill           W/D  POST  /billRelease                         Corrector
  apply_adjustment       W/D  POST  /billAdjustment                      Corrector
  get_adjustment_limits  R/D  GET   /adjustmentLimit                     Corrector

Rules:
  - Tools never raise: TMF630 errors come back as {"error": {...}} so the agent can reason on them.
  - Every response carries traceId and durationMs (invocations panel, P7).
  - W tools need an idempotency key; when the agent omits it, it is derived from
    tool + bill + review case, so a retried call replays instead of duplicating.
  - Amounts are never computed here: they come from the PBC engine (P1).
  - POST /billRun is not exposed: the bill run is launched by the scheduler / demo script.

Usage:
  python server.py                              # stdio (Claude Code / Claude Desktop)
  python server.py --transport http [--port N]  # streamable HTTP, default port 8020
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import sys
import time
import uuid
from typing import Any

import httpx
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

load_dotenv()

TMF678_BASE_URL = os.getenv(
    "TMF678_BASE_URL",
    "https://eonrhdgfaykubbspignh.supabase.co/functions/v1/tmfc031-customer-bill"
    "/tmf-api/customerBillManagement/v5",
).rstrip("/")
# TLS is verified against the OS trust store (ssl.create_default_context loads the Windows store),
# not certifi: that is what lets it work behind a corporate proxy whose CA is installed in Windows.
# SSL_VERIFY=false disables verification as a last resort.
SSL_VERIFY: ssl.SSLContext | bool = (
    ssl.create_default_context() if os.getenv("SSL_VERIFY", "true").lower() not in ("0", "false", "no") else False
)
TIMEOUT_S = float(os.getenv("TMF678_TIMEOUT_S", "60"))

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

mcp = FastMCP("tmfc031-customer-bill", stateless_http=True, json_response=True, host="0.0.0.0")


def _log(msg: str) -> None:
    """stderr only: stdout is the MCP stdio channel."""
    print(f"[MCP customer-bill] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# HTTP + envelope
# ---------------------------------------------------------------------------

class _Fail(Exception):
    def __init__(self, error: dict):
        super().__init__(error.get("reason", "error"))
        self.error = error


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=TMF678_BASE_URL, timeout=TIMEOUT_S, verify=SSL_VERIFY,
                             headers={"Content-Type": "application/json"})


async def _req(c: httpx.AsyncClient, method: str, path: str, *, params: dict | None = None,
               body: dict | None = None) -> tuple[Any, httpx.Headers]:
    """One TMF678 call. Raises _Fail with the TMF630 error body on 4xx/5xx or transport failure."""
    try:
        r = await c.request(method, path, params=params, json=body)
    except httpx.HTTPError as e:
        raise _Fail({"code": "PBC_UNAVAILABLE", "status": "502",
                     "reason": f"Customer Bill API unreachable: {type(e).__name__}: {e}"}) from e
    data = r.json() if r.content else None
    if r.status_code >= 400:
        err = data if isinstance(data, dict) else {}
        raise _Fail({"code": err.get("code", "HTTP_ERROR"), "status": str(r.status_code),
                     "reason": err.get("reason", r.text[:300]),
                     **({"details": err["details"]} if err.get("details") else {})})
    return data, r.headers


def _out(tool: str, started: float, trace_id: str, *, data: Any = None, error: dict | None = None,
         **extra: Any) -> str:
    env: dict[str, Any] = {"tool": tool, "traceId": trace_id,
                           "durationMs": round((time.perf_counter() - started) * 1000)}
    if error is not None:
        env["error"] = error
    else:
        env["data"] = data
    env.update(extra)
    if error is not None:
        _log(f"{tool} trace={trace_id} error={error.get('code')}")
    return json.dumps(env, ensure_ascii=False, indent=2, default=str)


async def _run(tool: str, fn) -> str:
    """Envelope wrapper: never raises to the agent."""
    trace_id = uuid.uuid4().hex[:16]
    started = time.perf_counter()
    try:
        async with _client() as c:
            data, extra = await fn(c)
        return _out(tool, started, trace_id, data=data, **(extra or {}))
    except _Fail as f:
        return _out(tool, started, trace_id, error=f.error)
    except Exception as e:  # noqa: BLE001 — the agent must get JSON, not a stack trace
        return _out(tool, started, trace_id, error={"code": "MCP_ERROR", "reason": f"{type(e).__name__}: {e}"})


def derive_idempotency_key(tool: str, bill_id: str, review_case_id: str | None, *extra: str) -> str:
    """Deterministic key: same tool + bill + case → same key → the PBC replays instead of repeating."""
    raw = "|".join([tool, bill_id, review_case_id or "-", *extra])
    return f"mcp-{tool}-{hashlib.sha256(raw.encode()).hexdigest()[:24]}"


def _bad(reason: str) -> _Fail:
    return _Fail({"code": "BAD_REQUEST", "status": "400", "reason": reason})


async def _cycle_id(c: httpx.AsyncClient, ref: str) -> str:
    """Accept a cycle UUID or its code (e.g. '2026-12-D01')."""
    if UUID_RE.match(ref):
        return ref
    found, _ = await _req(c, "GET", "/billCycle", params={"name": ref})
    if not found:
        raise _Fail({"code": "NOT_FOUND", "status": "404", "reason": f"BillCycle {ref} not found"})
    return found[0]["id"]


# ---------------------------------------------------------------------------
# Read tools
# ---------------------------------------------------------------------------

@mcp.tool()
async def get_bill_cycle(bill_cycle_id: str) -> str:
    """
    Get a bill cycle with the summary of its last bill run.

    Args:
        bill_cycle_id: UUID of the cycle or its code, e.g. "2026-12-D01" (bill month + partition).

    Returns:
        {"data": BillCycle} with name, partition (D01 | D15), state
        (open | running | runCompleted | inReview | partiallyHeld | released | closed),
        billingPeriod, billingDate, paymentDueDate and runSummary
        {billRunId, status, billsCreated, totalAmount, billsByState}.
        On failure {"error": {code, reason}}.
    """
    async def go(c):
        cid = await _cycle_id(c, bill_cycle_id)
        data, _ = await _req(c, "GET", f"/billCycle/{cid}")
        return data, None
    return await _run("get_bill_cycle", go)


@mcp.tool()
async def list_bills(
    bill_cycle_id: str | None = None,
    billing_account_id: str | None = None,
    state: str | None = None,
    bill_no: str | None = None,
    category: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> str:
    """
    List customer bills (headers only, no lines).

    Args:
        bill_cycle_id: Cycle UUID or code ("2026-11-D15"). Optional.
        billing_account_id: Billing account UUID. Optional.
        state: One state or a comma list: new, onHold, validated, sent, partiallyPaid, settled.
        bill_no: Exact bill number, e.g. "INV-2026-12-D01-0001".
        category: "normal" (bills) or "creditNote".
        limit: 1–100, default 20.
        offset: Pagination offset.

    Returns:
        {"data": [CustomerBill], "totalCount": n, "resultCount": m}. Each bill has id, billNo,
        state, category, billingPeriod, taxIncludedAmount, amountDue, billingAccount, billCycle,
        calcVersion. Use get_bill_items for the lines.
    """
    async def go(c):
        params: dict[str, Any] = {"limit": min(100, max(1, limit)), "offset": max(0, offset)}
        if bill_cycle_id:
            params["billCycle.id"] = await _cycle_id(c, bill_cycle_id)
        if billing_account_id:
            params["billingAccount.id"] = billing_account_id
        if state:
            params["state"] = state
        if bill_no:
            params["billNo"] = bill_no
        if category:
            params["category"] = category
        data, h = await _req(c, "GET", "/customerBill", params=params)
        return data, {"totalCount": int(h.get("X-Total-Count", len(data))),
                      "resultCount": int(h.get("X-Result-Count", len(data)))}
    return await _run("list_bills", go)


@mcp.tool()
async def get_bill_items(bill_id: str, rate_type: str | None = None) -> str:
    """
    Get a bill with all its applied billing rates (the evidence of how it was calculated).

    Args:
        bill_id: CustomerBill UUID.
        rate_type: Optional filter, one or a comma list of
            recurringCharge, oneTimeCharge, discount, credit, adjustment.

    Returns:
        {"data": {"bill": CustomerBill (with taxItem[] and active hold, if any),
                  "rates": [AppliedCustomerBillingRate]}}.
        Each rate has name, type, periodCoverage, prorataFactor, taxIncludedAmount, appliedTax,
        product, and the catalog lineage: productOffering {id, name, version},
        productOfferingPrice {id} and catalogVersion.
    """
    async def go(c):
        bill, _ = await _req(c, "GET", f"/customerBill/{bill_id}")
        params = {"bill.id": bill_id, **({"type": rate_type} if rate_type else {})}
        rates, _ = await _req(c, "GET", "/appliedCustomerBillingRate", params=params)
        return {"bill": bill, "rates": rates}, None
    return await _run("get_bill_items", go)


@mcp.tool()
async def get_adjustment_limits(segment: str | None = None) -> str:
    """
    Get the adjustment limits per bill and the approval level each band needs.

    Args:
        segment: "B2C" or "B2B". Default: both.

    Returns:
        {"data": [AdjustmentLimit]} with segment, level (NONE | L1 | L2),
        maxAmountPerBill (null = no upper bound) and approverRole.
        A credit up to the NONE limit needs no approval; above it, an approval of the lowest
        level whose limit covers the amount.
    """
    async def go(c):
        data, _ = await _req(c, "GET", "/adjustmentLimit", params={"segment": segment} if segment else None)
        return data, None
    return await _run("get_adjustment_limits", go)


# ---------------------------------------------------------------------------
# Write tools (guarded by the PBC: G1, G2, G3 and approval by mandate)
# ---------------------------------------------------------------------------

@mcp.tool()
async def hold_bill(bill_id: str, decision_ref: str, reason: str, review_case_id: str | None = None,
                    anomaly_group_id: str | None = None) -> str:
    """
    Put a bill on hold (G1). Fallback path: holds normally arrive from the Bill Review PBC
    through the BillReviewDecisionEvent listener.

    Args:
        bill_id: CustomerBill UUID. Only bills in state "new" can be held.
        decision_ref: Id of the HOLD review decision that justifies it (required by the PBC).
        reason: Short reason, e.g. "Loyalty discount missing (BR1)".
        review_case_id: Review case UUID, if any.
        anomaly_group_id: Anomaly group, if any.

    Returns:
        {"data": CustomerBill} in state "onHold" with its hold. Holding an already held bill is
        idempotent. Errors: HOLD_DECISION_MISSING, BILL_NOT_HOLDABLE.
    """
    async def go(c):
        decision = {"id": decision_ref, "reason": reason,
                    **({"reviewCase": {"id": review_case_id}} if review_case_id else {}),
                    **({"anomalyGroupId": anomaly_group_id} if anomaly_group_id else {})}
        data, _ = await _req(c, "PATCH", f"/customerBill/{bill_id}",
                             body={"state": "onHold", "reviewDecision": decision})
        return data, None
    return await _run("hold_bill", go)


@mcp.tool()
async def recalculate_bill(bill_id: str, reason: str, dry_run: bool = False,
                           idempotency_key: str | None = None, review_case_id: str | None = None,
                           requested_by: str | None = None, correlation_id: str | None = None) -> str:
    """
    Recalculate a held bill with the current catalog (after the catalog fix G2).
    The PBC engine computes every amount; this tool only asks for it.

    Args:
        bill_id: CustomerBill UUID in state "onHold".
        reason: Why it is recalculated, e.g. "Promotion end date corrected in catalog".
        dry_run: true → returns before/after/delta and the lines without changing anything.
        idempotency_key: Optional. If omitted it is derived from bill + review case, so a
            retry replays the first recalculation instead of repeating it.
        review_case_id: Review case UUID, if any.
        requested_by: Agent or user that asks for it.
        correlation_id: Correlation id of the orchestration.

    Returns:
        {"data": BillRecalculation} with before, after, delta (EUR), calcVersion, catalogSnapshot
        and the updated bill. "replayed": true when the key was already used.
        Errors: BILL_NOT_HELD (only held bills; issued bills get credits), CATALOG_UNAVAILABLE.
    """
    async def go(c):
        body: dict[str, Any] = {"bill": {"id": bill_id}, "dryRun": dry_run, "reason": reason}
        if not dry_run:
            body["idempotencyKey"] = idempotency_key or derive_idempotency_key("recalculate_bill", bill_id, review_case_id)
        if review_case_id:
            body["reviewCase"] = {"id": review_case_id}
        if requested_by:
            body["requestedBy"] = requested_by
        if correlation_id:
            body["correlationId"] = correlation_id
        data, _ = await _req(c, "POST", "/billRecalculation", body=body)
        return data, None
    return await _run("recalculate_bill", go)


@mcp.tool()
async def release_bill(bill_ids: list[str] | None = None, bill_cycle_id: str | None = None,
                       release_decision_id: str | None = None, correlation_id: str | None = None) -> str:
    """
    Release bills for issuing (G3): state onHold/new → validated.

    - A held bill is released only if the Bill Review PBC recorded a RELEASE decision on its hold.
    - A bill never held ("new") is released only with a partition-level RELEASE decision
      (release_decision_id), e.g. the rest of a clean cycle.

    Args:
        bill_ids: Bills to release. If omitted, every new/onHold bill of the cycle is a candidate.
        bill_cycle_id: Cycle UUID or code. Required when bill_ids is omitted; otherwise taken
            from the first bill.
        release_decision_id: Partition-level RELEASE decision id (needed for "new" bills).
        correlation_id: Correlation id of the orchestration.

    Returns:
        {"data": BillRelease} with billCycle {id, name, state}, billsReleased, billsStillHeld and
        billsNotReleased [{billId, code, reason}] — refused bills stay as they are.
    """
    async def go(c):
        if not bill_ids and not bill_cycle_id:
            raise _bad("Give bill_ids or bill_cycle_id")
        if bill_cycle_id:
            cid = await _cycle_id(c, bill_cycle_id)
        else:
            first, _ = await _req(c, "GET", f"/customerBill/{bill_ids[0]}")
            if not first.get("billCycle"):
                raise _bad("The bill has no cycle (credit note?)")
            cid = first["billCycle"]["id"]
        body: dict[str, Any] = {"billCycle": {"id": cid}}
        if bill_ids:
            body["bill"] = [{"id": b} for b in bill_ids]
        if release_decision_id:
            body["releaseDecision"] = {"id": release_decision_id}
        if correlation_id:
            body["correlationId"] = correlation_id
        data, _ = await _req(c, "POST", "/billRelease", body=body)
        return data, None
    return await _run("release_bill", go)


@mcp.tool()
async def apply_adjustment(target_bill_id: str, reason: str, method: str = "creditNextBill",
                           dry_run: bool = False, idempotency_key: str | None = None,
                           approval_ref: str | None = None, approval_level: str | None = None,
                           review_case_id: str | None = None, anomaly_group_id: str | None = None,
                           correlation_id: str | None = None) -> str:
    """
    Credit an issued bill that was over-billed. The PBC computes the amount
    (billed charges − charges with the current catalog − already credited); the agent never does.

    Args:
        target_bill_id: Issued CustomerBill UUID (state sent / partiallyPaid / settled).
        reason: Text of the credit line, e.g. "Abono descuento fidelidad oct-2026".
        method: "creditNextBill" (credit line on the next bill; account must be active) or
            "creditNote" (immediate credit note; use it for closed accounts).
        dry_run: true → proposal only: amount, approvalLevelRequired, withinLimits. Use it first.
        idempotency_key: Optional; derived from bill + review case + method if omitted.
        approval_ref: Approval id, required when the amount needs L1/L2 (from the orchestrator).
        approval_level: Level granted by that approval: NONE | L1 | L2.
        review_case_id: Review case UUID, if any.
        anomaly_group_id: Anomaly group, if any.
        correlation_id: Correlation id of the orchestration.

    Returns:
        {"data": BillAdjustment} with amount, billedCharges, expectedCharges, alreadyCredited,
        approvalLevelRequired, withinLimits, status (proposed | applied) and, for creditNote,
        appliedBill. Errors: NOTHING_TO_CREDIT (catalog not fixed yet or nothing over-billed),
        ACCOUNT_CLOSED (switch to creditNote), APPROVAL_REQUIRED / APPROVAL_LEVEL_INSUFFICIENT
        (details.approvalLevelRequired), BILL_NOT_ISSUED.
    """
    async def go(c):
        if method not in ("creditNextBill", "creditNote"):
            raise _bad("method must be creditNextBill or creditNote")
        body: dict[str, Any] = {"targetBill": {"id": target_bill_id}, "method": method,
                                "dryRun": dry_run, "reason": reason}
        if not dry_run:
            body["idempotencyKey"] = idempotency_key or derive_idempotency_key(
                "apply_adjustment", target_bill_id, review_case_id, method)
        if approval_ref:
            body["approval"] = {"ref": approval_ref, "level": approval_level or "NONE"}
        if review_case_id:
            body["reviewCase"] = {"id": review_case_id}
        if anomaly_group_id:
            body["anomalyGroupId"] = anomaly_group_id
        if correlation_id:
            body["correlationId"] = correlation_id
        data, _ = await _req(c, "POST", "/billAdjustment", body=body)
        return data, None
    return await _run("apply_adjustment", go)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if "--transport" in sys.argv and "http" in sys.argv:
        import uvicorn
        port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8020
        _log(f"streamable HTTP on 127.0.0.1:{port} → {TMF678_BASE_URL}")
        uvicorn.run(mcp.streamable_http_app(), host="127.0.0.1", port=port, log_level="info")
    else:
        mcp.run(transport="stdio")
