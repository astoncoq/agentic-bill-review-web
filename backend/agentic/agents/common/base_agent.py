"""
Base común de los workers de la agencia Bill Review (adaptada de agentic-cpq).

Lo que comparten los agentes:
  - Ciclo de vida MCP (start/stop/_connect) con allow-list de tools por agente (tools.yaml).
    Un servidor marcado `optional: true` (p. ej. el catálogo) puede faltar: sus tools no se ofrecen.
  - Bucle tool_use contra Claude (_loop) con submit_result como salida estructurada.
  - Guardas en código sobre cada tool call del LLM (_guard_tool): bloquear o reescribir argumentos
    (p. ej. un agente nunca envía approval_ref: las aprobaciones las aporta el Orchestrator).
  - call_direct: llamada determinista a una tool MCP fuera del bucle del LLM, para leer la fuente
    de verdad o ejecutar en bloque el plan que el agente ha decidido (trazada como by="code").
  - Clasificación de fallos en WorkerResult FAILED y telemetría por eventos (on_event).

Cada subclase define AGENT_ID, MODEL, SYSTEM_PROMPT, TOOLS_CONFIG, SUBMIT_RESULT_TOOL,
SUPPORTED_ACTIONS y los hooks _precheck, _normalize_submit, _finish, _observe_tool, _guard_tool.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anthropic
import httpx2 as httpx
from anthropic import AsyncAnthropic
from dotenv import load_dotenv
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from contracts.envelope import AgentError, InvocationEnvelope, ToolCallTrace, WorkerResult  # noqa: E402

load_dotenv(ROOT / ".env")

RESULT_PREVIEW_CHARS = 6000
EFFORT = os.getenv("AGENT_EFFORT", "medium")                       # low | medium | high | xhigh | max
# Fallback de servidor ante un rechazo del clasificador de seguridad ("default" = por categoría; "off" = sin él)
REFUSAL_FALLBACK = os.getenv("CLAUDE_REFUSAL_FALLBACK", "default")

Event = dict[str, Any]
OnEvent = Callable[[Event], Awaitable[None] | None]


class ToolBudgetExceeded(Exception):
    pass


class McpUnavailable(Exception):
    pass


def make_client() -> AsyncAnthropic:
    # Proxy corporativo con inspección SSL: http_client propio. ANTHROPIC_SSL_VERIFY=true si no hay proxy.
    verify = os.getenv("ANTHROPIC_SSL_VERIFY", "false").lower() == "true"
  
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient

def make_client():
    verify = os.getenv("ANTHROPIC_SSL_VERIFY", "true").lower() == "true"

    return AsyncAnthropic(
        http_client=DefaultAsyncHttpxClient(
            verify=verify
        ),
        timeout=300.0,
        max_retries=2,
    )


async def create_message(client: AsyncAnthropic, **kwargs: Any) -> Any:
    """messages.create con esfuerzo explícito y, si está activo, el fallback de servidor ante rechazos.
    El SDK instalado no tiene aún el argumento `fallbacks`: se envía en extra_body por el endpoint beta."""
    kwargs.setdefault("output_config", {"effort": EFFORT})
    if REFUSAL_FALLBACK and REFUSAL_FALLBACK != "off":
        return await client.beta.messages.create(
            betas=["server-side-fallback-2026-07-01"], extra_body={"fallbacks": REFUSAL_FALLBACK}, **kwargs)
    return await client.messages.create(**kwargs)


class BaseAgent:
    AGENT_ID: str = ""
    MODEL: str = ""
    SYSTEM_PROMPT: str = ""
    TOOLS_CONFIG: dict[str, Any] = {}
    SUBMIT_RESULT_TOOL: dict[str, Any] = {}
    SUPPORTED_ACTIONS: set[str] = set()

    def __init__(self, on_event: OnEvent | None = None) -> None:
        self.client = make_client()
        self._on_event = on_event
        self._seq = 0
        # Sesión MCP (abrir y cerrar en la MISMA tarea asyncio: requisito de anyio)
        self._stack: AsyncExitStack | None = None
        self._sessions: dict[str, ClientSession] = {}
        self._routes: dict[str, str] = {}
        self._tools: list[dict[str, Any]] = []
        self.missing_servers: dict[str, str] = {}      # servidores opcionales que no respondieron

    async def _emit(self, event: Event) -> None:
        self._seq += 1
        event = {"seq": self._seq, "ts": _now(), "agent": self.AGENT_ID, **event}
        if self._on_event:
            r = self._on_event(event)
            if asyncio.iscoroutine(r):
                await r

    # ── Ciclo de vida MCP ──────────────────────────────────────────────────
    @property
    def started(self) -> bool:
        return self._stack is not None

    def has_server(self, server: str) -> bool:
        return server in self._sessions

    async def start(self) -> None:
        if self._stack:
            return
        stack = AsyncExitStack()
        await stack.__aenter__()
        try:
            await self._connect(stack)
        except BaseException:
            await stack.aclose()
            self._sessions, self._routes, self._tools = {}, {}, []
            raise
        self._stack = stack

    async def stop(self) -> None:
        if self._stack:
            stack, self._stack = self._stack, None
            self._sessions, self._routes, self._tools = {}, {}, []
            await stack.aclose()

    async def _connect(self, stack: AsyncExitStack) -> None:
        self.missing_servers = {}
        for server, cfg in self.TOOLS_CONFIG["servers"].items():
            url = os.getenv(cfg["url_env"], cfg["default_url"])
            t0 = time.perf_counter()
            try:
                # Sub-stack por servidor: si un servidor opcional falla, se cierra solo lo suyo
                sub = AsyncExitStack()
                await sub.__aenter__()
                try:
                    read, write, _ = await sub.enter_async_context(streamable_http_client(url))
                    session = await sub.enter_async_context(ClientSession(read, write))
                    await asyncio.wait_for(session.initialize(), timeout=20)
                    available = {t.name: t for t in (await session.list_tools()).tools}
                except BaseException:
                    await sub.aclose()
                    raise
                stack.push_async_callback(sub.aclose)
            except Exception as exc:
                if not cfg.get("optional"):
                    raise McpUnavailable(f"MCP server '{server}' ({url}): {_root_cause(exc)}") from exc
                self.missing_servers[server] = str(_root_cause(exc))
                await self._emit({"type": "mcp_connect", "layer": "mcp", "server": server, "url": url,
                                  "durationMs": int((time.perf_counter() - t0) * 1000), "allowed": [],
                                  "blocked": [], "error": f"opcional, no disponible: {_root_cause(exc)}"})
                continue
            self._sessions[server] = session
            for name in cfg["tools"]:
                if name not in available:
                    raise McpUnavailable(f"tool '{name}' not exposed by MCP server '{server}' ({url})")
                if name in self._routes:
                    raise ValueError(f"duplicate tool name '{name}' across MCP servers")
                self._routes[name] = server
                t = available[name]
                self._tools.append({"name": t.name, "description": t.description or "",
                                    "input_schema": t.inputSchema})
            await self._emit({"type": "mcp_connect", "layer": "mcp", "server": server, "url": url,
                              "durationMs": int((time.perf_counter() - t0) * 1000),
                              "allowed": cfg["tools"],
                              "blocked": sorted(set(available) - set(cfg["tools"]))})
        self._tools.append(self.SUBMIT_RESULT_TOOL)

    # ── Modo envelope ──────────────────────────────────────────────────────
    async def run(self, envelope: InvocationEnvelope) -> WorkerResult:
        """Invocación aislada: abre las sesiones MCP, ejecuta y las cierra (CLI, evals)."""
        try:
            await self.start()
        except Exception as exc:
            return self._classify_failure(envelope, [], exc)
        try:
            return await self.execute(envelope)
        finally:
            await self.stop()

    async def execute(self, envelope: InvocationEnvelope) -> WorkerResult:
        """Invocación sobre sesiones MCP ya abiertas (Orchestrator). Requiere start() previo."""
        if envelope.agent != self.AGENT_ID or envelope.action not in self.SUPPORTED_ACTIONS:
            return self._failed(envelope, [], "400", "Bad Request",
                                f"Unsupported agent/action '{envelope.agent}/{envelope.action}'")
        traces: list[ToolCallTrace] = []

        async def _job() -> WorkerResult:
            self._begin_turn(envelope)
            early = await self._precheck(envelope, traces)
            if early is not None:                     # precondición en código: sin LLM
                return early
            messages = [{"role": "user", "content": [{"type": "text", "text": "Invocation envelope:\n```json\n"
                         + envelope.model_dump_json(indent=2) + "\n```"}]}]
            sub = await self._loop(envelope, messages, self.SYSTEM_PROMPT, traces)
            return await self._finish(envelope, sub, traces)

        try:
            return await asyncio.wait_for(_job(), timeout=envelope.constraints.timeoutSeconds)
        except Exception as exc:
            return self._classify_failure(envelope, traces, exc)

    # ── Hooks de la subclase ───────────────────────────────────────────────
    def _begin_turn(self, env: InvocationEnvelope) -> None:
        """Se llama al empezar cada invocación (p. ej. para limpiar salidas capturadas)."""

    async def _precheck(self, env: InvocationEnvelope, traces: list[ToolCallTrace]) -> WorkerResult | None:
        """Precondiciones deterministas. Devolver un WorkerResult corta la invocación sin LLM."""
        return None

    def _guard_tool(self, env: InvocationEnvelope, name: str,
                    tool_input: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        """Guarda sobre una tool call del LLM: (input, None) para ejecutar (posiblemente reescrito),
        (None, motivo) para bloquearla."""
        return tool_input, None

    def _normalize_submit(self, sub: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    async def _finish(self, env: InvocationEnvelope, sub: dict[str, Any],
                      traces: list[ToolCallTrace]) -> WorkerResult:
        raise NotImplementedError

    async def _observe_tool(self, name: str, tool_input: dict[str, Any], text: str, is_error: bool) -> None:
        """Recibe la salida de cada tool MCP llamada por el LLM."""

    # ── Bucle tool_use ─────────────────────────────────────────────────────
    async def _loop(self, env: InvocationEnvelope, messages: list[dict[str, Any]],
                    system: str, traces: list[ToolCallTrace]) -> dict[str, Any]:
        nudged = False
        while True:
            await self._emit({"type": "llm_request", "layer": "anthropic", "model": self.MODEL,
                              "messages": len(messages), "tools": len(self._tools)})
            t0 = time.perf_counter()
            response = await create_message(
                self.client,
                model=self.MODEL,
                max_tokens=16000,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                tools=self._tools,
                messages=_with_history_cache(messages),
            )
            u = response.usage
            texts = [b.text.strip() for b in response.content if b.type == "text" and b.text.strip()]
            await self._emit({
                "type": "llm_response", "layer": "anthropic", "model": response.model,
                "durationMs": int((time.perf_counter() - t0) * 1000),
                "stopReason": response.stop_reason,
                "usage": {"input": u.input_tokens, "output": u.output_tokens,
                          "cacheRead": u.cache_read_input_tokens or 0,
                          "cacheWrite": u.cache_creation_input_tokens or 0},
                "text": "\n\n".join(texts),
                "toolUses": [b.name for b in response.content if b.type == "tool_use"],
            })
            if response.stop_reason == "refusal":
                raise RuntimeError("The model declined the request (refusal)")
            # Se reenvía el contenido completo (incluidos los bloques de thinking) sin modificarlo
            messages.append({"role": "assistant", "content": response.content})

            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if not tool_uses:
                if nudged or response.stop_reason == "max_tokens":
                    raise RuntimeError("Agent ended without calling submit_result")
                nudged = True
                messages.append({"role": "user", "content": [
                    {"type": "text", "text": "Termina llamando a submit_result con el resultado."}]})
                continue

            results: list[dict[str, Any]] = []
            submitted = None
            calls = [tu for tu in tool_uses if tu.name != "submit_result"]
            # Las tool calls paralelas de un mismo turno se ejecutan a la vez
            outs = await asyncio.gather(*(self._call_tool(env, tu, traces) for tu in calls))
            by_id = {tu.id: out for tu, out in zip(calls, outs)}
            for tu in tool_uses:
                if tu.name == "submit_result":
                    submitted = self._normalize_submit(dict(tu.input))
                    await self._emit({"type": "submit_result", "layer": "agent",
                                      "status": submitted.get("status"),
                                      "confidence": submitted.get("confidence"), "input": submitted})
                    results.append({"type": "tool_result", "tool_use_id": tu.id, "content": "Resultado recibido."})
                    continue
                content, is_error = by_id[tu.id]
                results.append({"type": "tool_result", "tool_use_id": tu.id,
                                "content": content, "is_error": is_error})
            messages.append({"role": "user", "content": results})   # todos los tool_result en un mensaje
            if submitted is not None:
                return submitted

    async def _call_tool(self, env, tu, traces) -> tuple[str, bool]:
        if tu.name not in self._routes:
            await self._emit({"type": "tool_blocked", "layer": "agent", "tool": tu.name,
                              "reason": "no está en la allow-list del agente"})
            return f"Tool '{tu.name}' is not allowed for this agent.", True
        tool_input, blocked = self._guard_tool(env, tu.name, dict(tu.input))
        if blocked:
            await self._emit({"type": "tool_blocked", "layer": "agent", "tool": tu.name, "reason": blocked,
                              "input": dict(tu.input)})
            return f"Blocked by guardrail: {blocked}", True
        if len(traces) >= env.constraints.maxToolCalls:
            raise ToolBudgetExceeded()
        server = self._routes[tu.name]
        trace_id = f"{env.correlationId[:8]}-{len(traces) + 1:02d}"
        traces.append(ToolCallTrace(tool=f"{server}.{tu.name}", server=server, traceId=trace_id, durationMs=0))
        idx = len(traces) - 1
        await self._emit({"type": "tool_call", "layer": "mcp", "server": server, "tool": tu.name,
                          "traceId": trace_id, "input": tool_input})
        t0 = time.perf_counter()
        res = await self._sessions[server].call_tool(tu.name, tool_input)
        ms = int((time.perf_counter() - t0) * 1000)
        text = "\n".join(c.text for c in res.content if getattr(c, "type", "") == "text")
        is_error = bool(res.isError) or _is_error(text)
        traces[idx] = ToolCallTrace(tool=f"{server}.{tu.name}", server=server, traceId=trace_id,
                                    durationMs=ms, isError=is_error)
        await self._emit({"type": "tool_result", "layer": "mcp", "server": server, "tool": tu.name,
                          "traceId": trace_id, "durationMs": ms, "isError": is_error,
                          "result": text[:RESULT_PREVIEW_CHARS], "truncated": len(text) > RESULT_PREVIEW_CHARS})
        await self._observe_tool(tu.name, tool_input, text, is_error)
        return text, is_error

    async def call_direct(self, tool: str, args: dict[str, Any], purpose: str = "",
                          traces: list[ToolCallTrace] | None = None, quiet: bool = False) -> Any:
        """Llamada determinista a una tool MCP fuera del bucle del LLM. Devuelve el JSON de la respuesta
        (para los MCP de los PBC: el sobre {tool, traceId, durationMs, data | error})."""
        if tool not in self._routes:
            raise McpUnavailable(f"tool '{tool}' not available for {self.AGENT_ID} "
                                 f"(server down or not in allow-list)")
        server = self._routes[tool]
        t0 = time.perf_counter()
        res = await self._sessions[server].call_tool(tool, args)
        ms = int((time.perf_counter() - t0) * 1000)
        text = "\n".join(c.text for c in res.content if getattr(c, "type", "") == "text")
        try:
            data = json.loads(text) if text else {}
        except ValueError:
            data = {"error": {"code": "BAD_RESPONSE", "reason": text[:300]}}
        is_error = bool(res.isError) or _is_error(text)
        if traces is not None:
            traces.append(ToolCallTrace(tool=f"{server}.{tool}", server=server,
                                        traceId=(data.get("traceId") if isinstance(data, dict) else None) or "-",
                                        durationMs=ms, isError=is_error, by="code"))
        if not quiet:
            await self._emit({"type": "direct_call", "layer": "mcp", "server": server, "tool": tool,
                              "purpose": purpose, "input": args, "durationMs": ms, "isError": is_error,
                              "result": text[:RESULT_PREVIEW_CHARS]})
        return data

    # ── Fallos ─────────────────────────────────────────────────────────────
    def _classify_failure(self, env, traces, exc: BaseException) -> WorkerResult:
        # El cliente MCP (anyio) envuelve los errores en ExceptionGroup: se clasifica la raíz
        e = _root_cause(exc)
        if isinstance(e, TimeoutError):
            return self._failed(env, traces, "504", "TIMEOUT", f"Exceeded timeoutSeconds={env.constraints.timeoutSeconds}")
        if isinstance(e, ToolBudgetExceeded):
            return self._failed(env, traces, "429", "TOOL_BUDGET_EXCEEDED", f"Exceeded maxToolCalls={env.constraints.maxToolCalls}")
        if isinstance(e, anthropic.APIConnectionError):
            return self._failed(env, traces, "503", "UNAVAILABLE", f"Claude API unreachable: {e}")
        if isinstance(e, anthropic.APIStatusError):
            return self._failed(env, traces, str(e.status_code), "LLM_ERROR", e.message)
        if isinstance(e, (httpx.HTTPError, OSError, McpUnavailable)):
            # Un PBC no responde: el agente no suple datos con el LLM
            return self._failed(env, traces, "503", "UNAVAILABLE", f"MCP server unavailable: {e}")
        return self._failed(env, traces, "500", "INTERNAL", f"{type(e).__name__}: {e}")

    @staticmethod
    def _failed(env, traces, code, reason, message) -> WorkerResult:
        return WorkerResult(taskId=env.taskId, status="FAILED", rationale=message, toolCalls=traces,
                            error=AgentError(code=code, reason=reason, message=message))


# ── Utilidades ──────────────────────────────────────────────────────────────
def _root_cause(e: BaseException) -> BaseException:
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return e


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _with_history_cache(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copia de los mensajes con un breakpoint de caché en el último bloque (reutiliza el historial
    entre iteraciones del bucle). No modifica el historial."""
    if not messages or messages[-1]["role"] != "user" or not isinstance(messages[-1]["content"], list):
        return messages
    last = messages[-1]
    blocks = list(last["content"])
    if blocks and isinstance(blocks[-1], dict):
        blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
    return messages[:-1] + [{**last, "content": blocks}]


def clean_text(text: Any) -> str:
    """Repara artefactos de escape en texto generado (secuencias \\n literales, comillas sobrantes)."""
    s = str(text or "")
    if "\\n" in s and "\n" not in s:
        s = s.replace("\\n", "\n")
    s = s.replace('\\"', '"').strip()
    if s.endswith('"') and s.count('"') % 2 == 1:
        s = s[:-1].rstrip()
    return s


def clamp_confidence(value: Any) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def _is_error(text: str) -> bool:
    try:
        d = json.loads(text)
    except ValueError:
        return False
    return isinstance(d, dict) and ("errorClass" in d or "error" in d)


def data_of(envelope: Any) -> Any:
    """Contenido `data` del sobre de los MCP de los PBC (None si es un error)."""
    if isinstance(envelope, dict) and "error" not in envelope:
        return envelope.get("data", envelope)
    return None


def error_of(envelope: Any) -> dict[str, Any] | None:
    if isinstance(envelope, dict) and envelope.get("error"):
        err = envelope["error"]
        return err if isinstance(err, dict) else {"code": "ERROR", "reason": str(err)}
    return None


def ms(value: Any) -> dict[str, Any] | None:
    """Money del PBC ({value, unit}) o número → Money."""
    if value is None:
        return None
    if isinstance(value, dict):
        return {"value": float(value.get("value", 0)), "unit": value.get("unit", "EUR")}
    return {"value": float(value), "unit": "EUR"}
