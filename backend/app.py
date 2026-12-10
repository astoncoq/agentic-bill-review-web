from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
AGENTIC = HERE / "agentic"
sys.path.insert(0, str(AGENTIC))

# Vercel service bindings provide a base URL; the original client expects /mcp.
def bind_mcp(base_env: str, target_env: str) -> None:
    base = os.getenv(base_env, "").rstrip("/")
    if base:
        os.environ[target_env] = base + "/mcp"

bind_mcp("CUSTOMER_BILL_MCP_BASE_URL", "CUSTOMER_BILL_MCP_URL")
bind_mcp("BILL_REVIEW_MCP_BASE_URL", "BILL_REVIEW_MCP_URL")

# Catalog MCP is optional in the original implementation. Fail fast instead of waiting on localhost.
os.environ.setdefault("CATALOG_MCP_URL", "http://127.0.0.1:1/mcp")
os.environ.setdefault("ANTHROPIC_SSL_VERIFY", "true")
os.environ.setdefault("SSL_VERIFY", "true")

from ui.server import app  # noqa: E402

@app.get("/backend-health")
async def backend_health() -> dict:
    return {
        "status": "ok",
        "service": "agentic-bill-review",
        "customerBillMcpConfigured": bool(os.getenv("CUSTOMER_BILL_MCP_URL")),
        "billReviewMcpConfigured": bool(os.getenv("BILL_REVIEW_MCP_URL")),
        "anthropicConfigured": bool(os.getenv("ANTHROPIC_API_KEY")),
    }
