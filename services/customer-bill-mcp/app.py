from __future__ import annotations

import contextlib
from fastapi import FastAPI
from server import mcp

# FastMCP's session manager must be started by the host ASGI lifespan.
_mcp_app = mcp.streamable_http_app()

@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    async with mcp.session_manager.run():
        yield

app = FastAPI(lifespan=lifespan)

@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "service": mcp.name}

app.mount("/", _mcp_app)
