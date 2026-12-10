# Agentic Bill Review — Vercel full demo

One-deployment packaging of the original Open Telco IT Bill Review demo.

## What is preserved
- Original Orchestrator, Bill Reviewer and Bill Corrector Python code.
- Original MCP tool contracts for Customer Bill and Bill Review.
- Original agent UI (`/agent.html`).
- Original billing console (`/billing.html`).
- Original BR1 storyboard (`/storyboard.html`).
- Remote Supabase PBCs remain the deterministic source of truth.

## Vercel services
- `frontend`: Next.js/TypeScript workspace.
- `agent_backend`: original FastAPI/WebSocket agent runtime.
- `customer_bill_mcp`: original TMF678 MCP adapter.
- `bill_review_mcp`: original Bill Review MCP adapter.

The catalog MCP is intentionally omitted because it is optional in the original demo and the shared catalog repository is not the December BR1 version. The Orchestrator still uses the remote TMF620 API for G2.

## Required Vercel environment variable
`ANTHROPIC_API_KEY`

Recommended:
- `ANTHROPIC_SSL_VERIFY=true`
- `SSL_VERIFY=true`

The original Supabase URLs and model names remain as code defaults and can be overridden with variables from `.env.example`.

## URLs after deploy
- `/` unified workspace
- `/agent.html` original agent chat
- `/billing.html` original billing operations console
- `/storyboard.html` original BR1 demo script
- `/backend-health` agent runtime configuration check

## Important
This package intentionally preserves the original write-capable demo (G1/G2/G3, recalculation, credits, release, bill run from billing console). Do not expose it publicly without access protection. Add Vercel Deployment Protection before client use.
