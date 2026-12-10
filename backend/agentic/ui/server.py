"""
UI de la agencia Bill Review — un único chat con el Orchestrator + pestañas «Invocaciones» y «Caso».

  Navegador ──WS /ws/chat── FastAPI ──► Orchestrator
                                          ├─► Bill Reviewer  ──► MCP bill-review (:8021) · customer-bill (:8020, R) · catálogo (:8001, R)
                                          └─► Bill Corrector ──► MCP customer-bill (:8020) · bill-review (:8021, R) · catálogo (:8001, R)

Un Review Case context por conexión WebSocket (al conectar retoma el caso abierto del ciclo). Los
eventos de los agentes se reenvían al navegador en tiempo real; tras cada turno se envía el caso.

Mensajes del navegador:
  message {content}                          texto del analista (el Orchestrator decide el agente)
  gate_decision {gate, decision, comment, value}   G1 | G2 | G3 | RULE | CREDITS (con el rol activo)
  set_role {role}                            rol activo (segregación de funciones)
  set_profile {profile}                      MVP | INDUSTRIALIZED | ENTERPRISE (antes de abrir el caso)
  reset {billCycle?}                         nueva conversación (vuelve a cargar el caso del ciclo)

Uso (desde la raíz de agentic-bill-review):
  python ui/server.py            → http://127.0.0.1:8022
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agents.common.base_agent import _root_cause  # noqa: E402
from orchestrator.orchestrator import ROUTER_MODEL, Orchestrator, Outcome  # noqa: E402

UI_PORT = int(os.getenv("UI_PORT", "8022"))
INDEX = Path(__file__).resolve().parent / "index.html"

app = FastAPI(title="Agentic Bill Review — Orchestrator chat", version="0.1.0")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(INDEX, media_type="text/html")


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "service": "agentic-bill-review-ui", "routerModel": ROUTER_MODEL}


@app.websocket("/ws/chat")
async def chat_ws(ws: WebSocket) -> None:
    await ws.accept()
    queue: asyncio.Queue[dict | None] = asyncio.Queue()
    orch = Orchestrator(on_event=queue.put_nowait)
    task: asyncio.Task | None = None

    async def flush() -> None:
        while not queue.empty():
            evt = queue.get_nowait()
            if evt is not None:
                await ws.send_json({"type": "event", "data": evt})

    async def send_state() -> None:
        await ws.send_json({"type": "capabilities", **orch.capabilities()})
        await ws.send_json({"type": "case", "case": orch.ctx.snapshot(), "suggestions": orch.next_steps()})

    async def ensure_started() -> bool:
        # start()/stop() siempre en esta tarea: anyio exige cerrar la sesión MCP en la tarea que la abrió
        if orch.reviewer.started and orch.corrector.started:
            return True
        try:
            await orch.start()
            await flush()
            await ws.send_json({"type": "status", "mcp": "up"})
            await send_state()
            return True
        except Exception as exc:
            await orch.stop()
            await flush()
            await ws.send_json({"type": "status", "mcp": "down", "message": f"MCP no disponible: {_root_cause(exc)}"})
            await send_state()
            return False

    async def run_turn(job: Callable[[], Awaitable[Outcome]]) -> None:
        nonlocal task
        outcome: dict = {}

        async def process() -> None:
            try:
                outcome["turn"] = await job()
            except Exception as exc:
                outcome["error"] = f"{type(exc).__name__}: {_root_cause(exc)}"
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(process())
        while (evt := await queue.get()) is not None:
            await ws.send_json({"type": "event", "data": evt})
        await task

        if "error" in outcome:
            await ws.send_json({"type": "error", "message": outcome["error"]})
        else:
            o: Outcome = outcome["turn"]
            await ws.send_json({
                "type": "response", "agent": o.agent, "reply": o.reply, "status": o.status,
                "confidence": o.confidence, "openQuestions": o.openQuestions, "notes": o.notes,
                "gate": o.gate, "suggestions": o.suggestions, "result": o.result,
                "caseStatus": orch.ctx.status,
            })
        await send_state()

    try:
        await ws.send_json({"type": "hello", "routerModel": ROUTER_MODEL,
                            "models": {"bill-reviewer": orch.reviewer.MODEL, "bill-corrector": orch.corrector.MODEL}})
        await ensure_started()

        while True:
            data = await ws.receive_json()
            kind = data.get("type")

            if kind == "set_role":
                await orch.set_role(str(data.get("role", "")))
                await flush()
                await send_state()
                continue
            if kind == "set_profile":
                orch.set_profile(str(data.get("profile", "")))
                await send_state()
                continue
            if kind == "reset":
                orch.reset(str(data.get("billCycle") or "") or None)
                await ws.send_json({"type": "reset_ok"})
                if await ensure_started():
                    await run_turn(lambda: _reload(orch))
                continue
            if kind == "message" and not str(data.get("content", "")).strip():
                continue
            if kind not in ("message", "gate_decision"):
                continue

            if not await ensure_started():
                await ws.send_json({"type": "response", "status": "FAILED", "agent": "orchestrator",
                                    "reply": "No puedo trabajar sin los servidores MCP de los PBC. Arráncalos "
                                             "(:8020 Customer Bill y :8021 Bill Review) y vuelve a intentarlo."})
                continue

            if kind == "message":
                text = str(data["content"]).strip()
                await run_turn(lambda: orch.handle_message(text))
            else:
                g, d = str(data.get("gate", "")), str(data.get("decision", ""))
                c, v = str(data.get("comment", "")), data.get("value")
                await run_turn(lambda: orch.handle_gate(g, d, c, v))
    except WebSocketDisconnect:
        pass
    finally:
        if task and not task.done():          # el usuario cerró la pestaña a mitad de turno
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await orch.stop()


async def _reload(orch: Orchestrator) -> Outcome:
    await orch.load_case()
    o = orch._status_outcome()
    o.suggestions = orch.next_steps()
    return o


if __name__ == "__main__":
    import uvicorn
    print(f"Agentic Bill Review UI -> http://127.0.0.1:{UI_PORT}  (router {ROUTER_MODEL})", file=sys.stderr)
    uvicorn.run(app, host="127.0.0.1", port=UI_PORT, log_level="warning")
