"""
MCP Server — PBC Bill Review
Adapter between the Bill Reviewer agent (and the Orchestrator) and the Review API Edge Function.

Architecture:
  schema bill_review + TMF678 reads → pbc-bill-review (Review API v1) → THIS MCP SERVER → Agents

Tools (COMPONENT.md §8, names from the Bill Reviewer spec §4):
  get_cycle_status      R    GET   /cycleStatus
  list_bill_anomalies   R/D  POST  /anomalyDetection        (scope current | issued)
  compare_with_baseline D    POST  /baselineComparison      (re-check · root-cause hypothesis)
  explain_anomaly       R    GET   /anomaly/{id}
  open_review_case      W    POST  /reviewCase              (or GET /reviewCase/{id})
  set_review_decision   W/D  POST  /reviewDecision          (HOLD G1 · RELEASE G3, policy-guarded)
  propose_review_rule   W    POST  /reviewRule              (always PROPOSED + back-test)
  sample_bills          D    POST  /sampling

Rules:
  - Tools never raise: TMF630 errors come back as {"error": {...}} so the agent can reason on them.
  - Every response carries traceId and durationMs (invocations panel, P7).
  - set_review_decision needs an idempotency key; if the agent omits it, it is derived from
    case + group/partition + decision, so a retry replays instead of duplicating.
  - What is anomalous, expected amounts and root-cause confirmation come from the PBC engine (P1).
  - No tool approves rules or moves the case status: people do it through the Orchestrator.

Usage:
  python server.py                              # stdio (Claude Code / Claude Desktop)
  python server.py --transport http [--port N]  # streamable HTTP, default port 8021
"""
from __future__ import annotations

import hashlib
import json
import os
import ssl
import sys
import time
import uuid
from typing import Any

import httpx
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

load_dotenv()

REVIEW_API_BASE_URL = os.getenv(
    "REVIEW_API_BASE_URL",
    "https://eonrhdgfaykubbspignh.supabase.co/functions/v1/pbc-bill-review/review-api/v1",
).rstrip("/")
# TLS is verified against the OS trust store (works behind a corporate proxy whose CA is in Windows).
# SSL_VERIFY=false disables verification as a last resort.
SSL_VERIFY: ssl.SSLContext | bool = (
    ssl.create_default_context() if os.getenv("SSL_VERIFY", "true").lower() not in ("0", "false", "no") else False
)
# Detection on a full cycle and decisions delivered to the Customer Bill listener can take a while
TIMEOUT_S = float(os.getenv("REVIEW_API_TIMEOUT_S", "150"))

HYPOTHESES = {"CATALOG_PRICE_VALIDITY": "productOfferingPriceId", "DUPLICATE_PRODUCT": "productOfferingId"}

mcp = FastMCP("pbc-bill-review", stateless_http=True, json_response=True, host="0.0.0.0")


def _log(msg: str) -> None:
    """stderr only: stdout is the MCP stdio channel."""
    print(f"[MCP bill-review] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# HTTP + envelope
# ---------------------------------------------------------------------------

class _Fail(Exception):
    def __init__(self, error: dict):
        super().__init__(error.get("reason", "error"))
        self.error = error


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=REVIEW_API_BASE_URL, timeout=TIMEOUT_S, verify=SSL_VERIFY,
                             headers={"Content-Type": "application/json"})


async def _req(c: httpx.AsyncClient, method: str, path: str, *, params: dict | None = None,
               body: dict | None = None) -> tuple[Any, httpx.Headers]:
    """One Review API call. Raises _Fail with the TMF630 error body on 4xx/5xx or transport failure."""
    try:
        r = await c.request(method, path, params=params, json=body)
    except httpx.HTTPError as e:
        raise _Fail({"code": "PBC_UNAVAILABLE", "status": "502",
                     "reason": f"Bill Review API unreachable: {type(e).__name__}: {e}"}) from e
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


def derive_idempotency_key(tool: str, review_case_id: str, target: str, *extra: str) -> str:
    """Deterministic key: same tool + case + group/partition + decision → same key → the PBC replays."""
    raw = "|".join([tool, review_case_id, target, *extra])
    return f"mcp-{tool}-{hashlib.sha256(raw.encode()).hexdigest()[:24]}"


def _bad(reason: str) -> _Fail:
    return _Fail({"code": "BAD_REQUEST", "status": "400", "reason": reason})


# ---------------------------------------------------------------------------
# Read / detection tools
# ---------------------------------------------------------------------------

@mcp.tool()
async def get_cycle_status(bill_cycle_id: str) -> str:
    """
    Status of a bill cycle from the review point of view: is the bill run complete, which cycle is
    its baseline, which review cases exist and what the last review run found.

    Args:
        bill_cycle_id: Cycle UUID or code, e.g. "2026-12-D01" (bill month + partition).

    Returns:
        {"data": CycleStatus} with billCycle {id, name, partition, state, billingPeriod},
        billRun (run summary), runComplete (bool), baseline {id, name} (last closed cycle of the
        same partition), reviewCases [{id, status, maturityProfile, version}] and lastReviewRun.
        On failure {"error": {code, reason}}.
    """
    async def go(c):
        data, _ = await _req(c, "GET", "/cycleStatus", params={"billCycle": bill_cycle_id})
        return data, None
    return await _run("get_cycle_status", go)


@mcp.tool()
async def list_bill_anomalies(
    bill_cycle_id: str | None = None,
    scope: str = "current",
    anomaly_type: str | None = None,
    group_key: str | None = None,
    product_offering_price_id: str | None = None,
    lookback_cycles: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> str:
    """
    Run the deterministic review engine and return the anomalies grouped by pattern.
    Each call records a review run (its id is what open_review_case needs).

    Args:
        bill_cycle_id: Cycle UUID or code. Required for scope "current" (the cycle under review,
            its bill run must be complete). For "issued", limits the scan to that cycle's partition.
        scope: "current" — bills of the cycle before issuing, compared with their baseline;
            "issued" — impact on already issued bills: scans the last closed cycles.
        anomaly_type: Filter, e.g. DISCOUNT_MISSING, DUPLICATE_CHARGE, AMOUNT_JUMP, ZERO_BILL,
            TAX_MISMATCH, WRONG_PRORATION, MISSING_RECURRING.
        group_key: Filter on one group, e.g. "DISCOUNT_MISSING|pop:<price id>".
        product_offering_price_id: Filter on the groups of one catalog price.
        lookback_cycles: For "issued": closed cycles per partition to scan (default from settings: 2).
        limit: Anomalies per page (1–200, default 50). Groups are always complete.
        offset: Pagination offset of the anomaly list.

    Returns:
        {"data": {reviewRuns [{id, billCycle, billsReviewed, anomaliesFound}], cycleSummary
        {billsReviewed, billsWithoutBaseline, anomalyGroups, billsAtRisk, amountAtRisk},
        groups [{groupKey, anomalyType, ruleCode, pattern, billIds, billCount, amountAtRisk,
        severity, confidence, proposedDecision, evidence}], anomalies [brief], anomaliesTotal}}.
        Errors: BILL_RUN_INCOMPLETE (cycle not ready), CUSTOMER_BILL_UNAVAILABLE.
    """
    async def go(c):
        if scope not in ("current", "issued"):
            raise _bad("scope must be current or issued")
        if scope == "current" and not bill_cycle_id:
            raise _bad("bill_cycle_id is required for scope current")
        body: dict[str, Any] = {"scope": scope, "limit": min(200, max(1, limit)), "offset": max(0, offset)}
        if bill_cycle_id:
            body["billCycle"] = bill_cycle_id
        flt = {k: v for k, v in {"anomalyType": anomaly_type, "groupKey": group_key,
                                 "productOfferingPriceId": product_offering_price_id}.items() if v}
        if flt:
            body["filter"] = flt
        if lookback_cycles:
            body["lookbackCycles"] = lookback_cycles
        data, _ = await _req(c, "POST", "/anomalyDetection", body=body)
        return data, None
    return await _run("list_bill_anomalies", go)


@mcp.tool()
async def compare_with_baseline(
    bill_ids: list[str] | None = None,
    anomaly_group_id: str | None = None,
    hypothesis_type: str | None = None,
    hypothesis_ref: str | None = None,
    limit: int = 100,
) -> str:
    """
    Compare bills with their baseline (the account's bill of the last closed cycle).

    Three uses:
      - Explain one bill: bill_ids=[id] → expected vs actual and the line-by-line diff.
      - Re-check a held group after the correction: anomaly_group_id, no hypothesis → PASS if every
        bill matches its baseline within tolerance; the group becomes RECHECK_PASSED / RECHECK_FAILED.
      - Confirm a root-cause hypothesis: hypothesis_type + hypothesis_ref → "confirmed" only if the
        hypothesis explains the delta of every bill with no residual; on a group it is recorded as
        the group's root cause.

    Args:
        bill_ids: Bills of one cycle (max 1000). Ignored if anomaly_group_id is given.
        anomaly_group_id: Group of a review case: its bills are used.
        hypothesis_type: CATALOG_PRICE_VALIDITY (a price whose validity period ends inside the bill
            period) or DUPLICATE_PRODUCT (the same new product billed twice).
        hypothesis_ref: productOfferingPrice id for CATALOG_PRICE_VALIDITY;
            productOffering id for DUPLICATE_PRODUCT.
        limit: Max per-bill checks returned (counts are always complete).

    Returns:
        {"data": {billCycle, baselineCycle, tolerance, billsChecked, passed, failed, confirmed,
        rootCause (pointer to the catalog entity and field), persisted ("rootCause" | "recheck" |
        null), checks [{billNo, expected, actual, delta, explained, residual, status}],
        lines (only for a single bill)}}.
        Errors: BILLS_NOT_IN_CYCLE, NO_CYCLE, NOT_FOUND.
    """
    async def go(c):
        if not bill_ids and not anomaly_group_id:
            raise _bad("Give bill_ids or anomaly_group_id")
        if bool(hypothesis_type) != bool(hypothesis_ref):
            raise _bad("hypothesis_type and hypothesis_ref go together")
        body: dict[str, Any] = {"limit": limit}
        if anomaly_group_id:
            body["anomalyGroup"] = {"id": anomaly_group_id}
        else:
            body["bill"] = [{"id": b} for b in bill_ids or []]
        if hypothesis_type:
            if hypothesis_type not in HYPOTHESES:
                raise _bad(f"hypothesis_type must be one of {', '.join(HYPOTHESES)}")
            body["hypothesis"] = {"type": hypothesis_type, HYPOTHESES[hypothesis_type]: hypothesis_ref}
        data, _ = await _req(c, "POST", "/baselineComparison", body=body)
        return data, None
    return await _run("compare_with_baseline", go)


@mcp.tool()
async def explain_anomaly(anomaly_id: str) -> str:
    """
    Full evidence of one anomaly: the rule that found it and its features.

    Args:
        anomaly_id: Anomaly UUID (from list_bill_anomalies).

    Returns:
        {"data": Anomaly} with bill {id, billNo}, ruleCode and rule {name, ruleType, rationale},
        anomalyType, groupKey, expected, actual, delta, amountAtRisk, confidence and features:
        affected lines with catalog lineage (productOffering, productOfferingPrice, catalogVersion,
        monthlyBaseline, presence, expected, actual), baselineBill, alsoMatchedBy.
    """
    async def go(c):
        data, _ = await _req(c, "GET", f"/anomaly/{anomaly_id}")
        return data, None
    return await _run("explain_anomaly", go)


@mcp.tool()
async def sample_bills(bill_cycle_id: str, size: int | None = None, seed: str | None = None) -> str:
    """
    Deterministic stratified sample of the bills WITHOUT anomalies in the last review run, for a
    human spot-check before releasing (stratified by product profile).

    Args:
        bill_cycle_id: Cycle UUID or code.
        size: Sample size. Default from settings: max(20, 5 % of the cycle).
        seed: Seed for reproducibility. Default: the cycle id (same sample every time).

    Returns:
        {"data": {population, excludedAnomalous, size, seed, bills [{id, billNo}],
        strata [{profile, population, sampled}], basedOnReviewRun}}.
    """
    async def go(c):
        body: dict[str, Any] = {"billCycle": bill_cycle_id}
        if size:
            body["size"] = size
        if seed:
            body["seed"] = seed
        data, _ = await _req(c, "POST", "/sampling", body=body)
        return data, None
    return await _run("sample_bills", go)


# ---------------------------------------------------------------------------
# Write tools (guarded by the PBC: hold policy, G1, G3, state machine)
# ---------------------------------------------------------------------------

@mcp.tool()
async def open_review_case(review_run_id: str | None = None, maturity_profile: str = "INDUSTRIALIZED",
                           owner: str | None = None, review_case_id: str | None = None) -> str:
    """
    Open the review case of a cycle from a "current" review run, or read an existing case.
    The engine's groups become the case's anomaly groups (OPEN, or MONITOR when proposed so).
    If the cycle already has an open case, that case is returned with "existing": true.

    Args:
        review_run_id: Review run id returned by list_bill_anomalies (scope current).
        maturity_profile: Hold policy to apply: MVP (every hold needs G1), INDUSTRIALIZED
            (auto-hold if confidence ≥ 0.9, ≤ 25 bills, ≤ 250 €), ENTERPRISE (≥ 0.8, auto-release).
        owner: Person responsible for the case.
        review_case_id: Give it instead of review_run_id to read a case (groups + decisions).

    Returns:
        {"data": ReviewCase} with id, status, version, maturityProfile, summary,
        anomalyGroups [{id, groupKey, billCount, amountAtRisk, confidence, proposedDecision, status,
        rootCause, recheck}] and decisions.
    """
    async def go(c):
        if review_case_id:
            data, _ = await _req(c, "GET", f"/reviewCase/{review_case_id}")
            return data, None
        if not review_run_id:
            raise _bad("Give review_run_id (to open) or review_case_id (to read)")
        if maturity_profile not in ("MVP", "INDUSTRIALIZED", "ENTERPRISE"):
            raise _bad("maturity_profile must be MVP, INDUSTRIALIZED or ENTERPRISE")
        body: dict[str, Any] = {"reviewRun": {"id": review_run_id}, "maturityProfile": maturity_profile}
        if owner:
            body["owner"] = owner
        data, _ = await _req(c, "POST", "/reviewCase", body=body)
        return data, None
    return await _run("open_review_case", go)


@mcp.tool()
async def set_review_decision(
    review_case_id: str,
    decision: str,
    rationale: str,
    anomaly_group_id: str | None = None,
    scope: str | None = None,
    dry_run: bool = False,
    approval_ref: str | None = None,
    approver: str | None = None,
    override: bool = False,
    idempotency_key: str | None = None,
    correlation_id: str | None = None,
) -> str:
    """
    Record a HOLD or RELEASE decision. The PBC checks the hold policy and the gates:
      - HOLD of a group: automatic if within the hold policy; otherwise needs the analyst's
        approval (G1) → error APPROVAL_REQUIRED with details.gate = "G1".
      - RELEASE of a group: only after a passed re-check (RECHECK_PASSED); needs G3 approval
        unless the profile auto-releases.
      - RELEASE of the partition (no group): blocked while any group is still OPEN; needs G3.
    Group decisions are delivered to the Customer Bill PBC (bills go onHold / the release is
    recorded on their holds). Use dry_run first to see whether a gate is needed.

    Args:
        review_case_id: Review case UUID.
        decision: "HOLD" or "RELEASE".
        rationale: Why (shown to the approver and kept in the audit trail).
        anomaly_group_id: Group the decision applies to. Omit for a partition release.
        scope: "PARTITION" for a partition release (default when no group is given).
        dry_run: true → returns policyCheck, wouldBeDecidedBy and gateRequired; changes nothing.
        approval_ref: Approval id from the Orchestrator (G1 / G3), when a gate is required.
        approver: Who approved.
        override: Release a group without a passed re-check (needs approval_ref).
        idempotency_key: Optional; derived from case + group/partition + decision if omitted.
        correlation_id: Correlation id of the orchestration.

    Returns:
        {"data": ReviewDecision} with id, decision, scope, decidedBy (RULE | HUMAN), gate,
        policyCheck {autoApplicable, gate, reasons}, billCount and delivery {delivered, results}
        (per-bill results from the Customer Bill PBC). "replayed": true when the key was used.
        Errors: APPROVAL_REQUIRED, GROUP_NOT_OPEN, RECHECK_NOT_PASSED, OPEN_GROUPS,
        GROUP_ALREADY_RELEASED, IDEMPOTENCY_KEY_REUSED.
    """
    async def go(c):
        d = decision.upper()
        if d not in ("HOLD", "RELEASE"):
            raise _bad("decision must be HOLD or RELEASE")
        if not anomaly_group_id and d == "HOLD":
            raise _bad("A HOLD applies to an anomaly group: give anomaly_group_id")
        body: dict[str, Any] = {"reviewCase": {"id": review_case_id}, "decision": d, "rationale": rationale,
                                "dryRun": dry_run}
        if anomaly_group_id:
            body["anomalyGroup"] = {"id": anomaly_group_id}
        else:
            body["scope"] = (scope or "PARTITION").upper()
        if not dry_run:
            body["idempotencyKey"] = idempotency_key or derive_idempotency_key(
                "set_review_decision", review_case_id, anomaly_group_id or "PARTITION", d,
                "override" if override else "")
        if approval_ref:
            body["approval"] = {"ref": approval_ref, **({"approver": approver} if approver else {})}
        if override:
            body["override"] = True
        if correlation_id:
            body["correlationId"] = correlation_id
        data, _ = await _req(c, "POST", "/reviewDecision", body=body)
        return data, None
    return await _run("set_review_decision", go)


@mcp.tool()
async def propose_review_rule(name: str, rule_type: str, params: dict, rationale: str,
                              review_case_id: str | None = None, lookback_cycles: int | None = None) -> str:
    """
    Propose a new review rule learned from a case. It is back-tested on the last closed cycles and
    stored as PROPOSED: it only becomes ACTIVE when a person approves it (not through this tool).

    Args:
        name: Short name, e.g. "Descuento con eligibility fuera de vigencia".
        rule_type: One of LINE_MISSING_VS_BASELINE, DUPLICATE_NEW_ITEM, AMOUNT_JUMP, ZERO_BILL,
            TAX_MISMATCH, PEER_PRICE_CHECK, DISCOUNT_VALIDITY_GAP.
        params: Rule parameters, e.g. {"productOfferingPriceId": "<id>"} for DISCOUNT_VALIDITY_GAP
            (omit it to watch every discount with eligibility), {"rateTypes": ["discount"]} for
            LINE_MISSING_VS_BASELINE. Use {} for none.
        rationale: Why the rule is needed (the case it comes from).
        review_case_id: Case that originated it.
        lookback_cycles: Closed cycles per partition for the back-test (default 2).

    Returns:
        {"data": ReviewRule} with code (R-0NN), status PROPOSED and backtest {cyclesScanned,
        billsScanned, billsFlagged, cyclesHit, amountFlagged, confirmedByBaseline, falsePositiveRate}.
    """
    async def go(c):
        if not isinstance(params, dict):
            raise _bad("params must be an object")
        body: dict[str, Any] = {"name": name, "ruleType": rule_type, "params": params, "rationale": rationale}
        if review_case_id:
            body["reviewCase"] = {"id": review_case_id}
        if lookback_cycles:
            body["lookbackCycles"] = lookback_cycles
        data, _ = await _req(c, "POST", "/reviewRule", body=body)
        return data, None
    return await _run("propose_review_rule", go)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if "--transport" in sys.argv and "http" in sys.argv:
        import uvicorn
        port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8021
        _log(f"streamable HTTP on 127.0.0.1:{port} → {REVIEW_API_BASE_URL}")
        uvicorn.run(mcp.streamable_http_app(), host="127.0.0.1", port=port, log_level="info")
    else:
        mcp.run(transport="stdio")
