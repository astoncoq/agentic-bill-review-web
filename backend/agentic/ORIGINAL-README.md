# Agentic Bill Review (B2C)

Capa agéntica del caso de uso *«¿Hay algo raro en el ciclo antes de liberarlo?»*: un único chat con un **Orchestrator** que encamina cada petición a dos workers.

| Agente | Escribe en | Lee (P5) | Acciones |
|---|---|---|---|
| **Bill Reviewer** | PBC Bill Review (:8021) | Customer Bill (:8020), Catálogo (:8001) | review_cycle, explain_group, trace_root_cause, propose_hold, recheck_bills, find_issued_impact, propose_rule |
| **Bill Corrector** | Customer Bill (:8020) | Bill Review (:8021), Catálogo (:8001) | apply_holds, recalculate_bills, propose_credits, apply_credits, release_cycle, explain_correction |

```
Navegador ──WS /ws/chat── ui/server.py (:8022) ──► Orchestrator (router claude-haiku-5-5, puertas en código)
                                                     ├─► Bill Reviewer  (claude-opus-5-5) ──MCP──► :8021 · :8020 R · :8001 R
                                                     └─► Bill Corrector (claude-opus-5-5) ──MCP──► :8020 · :8021 R · :8001 R
```

## Principios

- **P1. La lógica determinista vive en los PBC.** Detección, agrupación, recálculo e importes de abono salen de los PBC. El LLM nunca escribe un importe.
- **P3. Los agentes solo usan MCP.** La allow-list de cada agente está en `agents/*/tools.yaml` y los evals la comprueban (C1).
- **P4. Hub-and-spoke.** Solo el Orchestrator escribe en el contexto del caso. Cada worker devuelve un `contextDelta` limitado a los campos que declara.
- **P5. Solo lectura fuera del PBC propio.** El código limita al LLM así:
  - El Corrector solo llama a `recalculate_bill` y `apply_adjustment` con `dry_run`. Después, su código ejecuta el plan en bloque con claves de idempotencia.
  - El Corrector nunca llama a `release_bill`.
  - El Reviewer nunca aporta `approval_ref` ni libera facturas.

## Puertas humanas (segregación de funciones)

| Puerta | Decide | Qué ocurre |
|---|---|---|
| G1 retención | Analista / Resp. operaciones de facturación | Registra una decisión HOLD (con `approval_ref`). El PBC Customer Bill retiene las facturas por evento. |
| G2 causa corregida en origen | Gestor/a de catálogo | Corrige el `validFor.endDateTime` del POP del descuento (simulado desde el chat). El Orchestrator lo verifica contra el periodo facturado. **Sin G2 no se recalcula.** |
| G3 liberación | Resp. operaciones de facturación | Registra RELEASE de los grupos y de la partición. El Corrector libera con esa decisión. |
| Abonos por mandato | NONE ≤10 € analista · L1 ≤50 € resp. operaciones · L2 controller financiero | `creditNextBill`, o `creditNote` si la cuenta está cerrada. |
| RULE | Resp. revenue assurance | Activa la regla propuesta. El caso pasa a LEARNED. |

## Arranque

1. Copia `.env.example` a `.env` y rellena `ANTHROPIC_API_KEY`.
2. Ejecuta `pip install -r requirements.txt`.
3. Ejecuta `start-all.bat`. Arranca los MCP :8020, :8021 y :8001, luego el chat en :8022 y la consola de facturación en :8030, y abre `http://127.0.0.1:8022` y `http://127.0.0.1:8030`.
4. Para pararlo todo, ejecuta `stop-all.bat`. Si agentic-cpq también está en marcha, usa `stop-all.bat 8030 8022 8021 8020` para que :8001 siga arrancado.

La **consola de facturación** (:8030) vive en el PBC TMFC031 (`console/index.html`) y solo lee su API TMF678. Muestra los ciclos, las facturas, las retenciones, los recálculos y los abonos, y se refresca sola. Su única acción es **Ejecutar bill run**. Las decisiones con puerta (G1/G2/G3) y los abonos se toman en el chat. En la demo, pon el chat y la consola lado a lado: lo que deciden los agentes se ve cambiar en la consola.

## Guion de la demo BR1 (ciclo 2026-12-D01)

1. *«¿Hay algo raro en el ciclo 2026-12-D01 antes de liberarlo?»* El Reviewer informa de 2 grupos: 63 facturas sin el descuento de fidelidad y 3 duplicados.
2. *«¿Cuál es la causa raíz de cada grupo?»* El grupo del descuento lleva a CATALOG: el POP del descuento termina el 2026-10-31. Aparece una tarjeta G2.
3. *«Retén las facturas de los grupos con anomalías.»* Aprueba la tarjeta G1 como **analista**.
4. *«Recalcula las facturas retenidas.»* El código lo bloquea porque falta G2.
5. Cambia el rol a **gestor/a de catálogo** y pulsa **corregir** en la tarjeta G2. La fecha de fin pasa a 2027-10-31.
6. *«Recalcula las facturas retenidas.»* Se ejecuta el recálculo en bloque y después el re-check. El caso pasa a RECHECKED.
7. *«¿Hay facturas ya emitidas con el mismo error?»* Encuentra las de 2026-11-D15. Después pide: *«Propón los abonos.»* Apruébalos con el rol cuyo mandato los cubre.
8. *«Libera el ciclo.»* Aprueba la tarjeta G3 como **resp. operaciones**. Se liberan las 63 facturas y los 3 duplicados siguen retenidos.
9. *«Añade este patrón a las reglas de revisión.»* Apruébalo como **resp. revenue assurance**. El caso pasa a LEARNED.

La pestaña **Invocaciones** muestra cada llamada al LLM y cada tool call, con su capa y quién la hizo (`llm` o `code`). La pestaña **Caso** muestra el flujo, las puertas, los grupos, las correcciones, los abonos y la auditoría.

## Reset de la demo

1. Ejecuta [scripts/reset_demo.sql](scripts/reset_demo.sql) en el SQL editor de Supabase. El script:
   - revierte el POP;
   - quita los abonos, retenciones y recálculos de la revisión;
   - devuelve las facturas a `new` y el ciclo a `runCompleted`;
   - vacía `bill_review`, conservando las reglas R-001…R-006.
2. Vuelve a lanzar `POST /billRun` de 2026-12-D01: pulsa **Ejecutar bill run** en la consola (:8030) o ejecuta `python scripts/reset_demo.py`.

## Evals

```bash
python evals/run_evals.py          # contrato + negativos (N1–N6), sin escribir en los PBC
python evals/run_evals.py --e2e    # además, BR1 de punta a punta (requiere el reset)
```

Los resultados se guardan en `evals/results/<timestamp>.json`.

## CLI (un solo worker, sin Orchestrator)

```bash
python run.py examples/review-cycle.json
python run.py examples/recalc-before-g2.json   # negativo: NEEDS_INPUT con 0 tool calls
```
