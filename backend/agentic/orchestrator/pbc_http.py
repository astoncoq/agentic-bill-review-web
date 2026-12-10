"""
Llamadas HTTP del Orchestrator que, por diseño, NO son tools de ningún agente:

  - PATCH /reviewCase/{id}   movimientos del caso que son del Orchestrator (G2 hecha, recalculado,
                             liberado, aprendido), con bloqueo optimista por versión.
  - PATCH /reviewRule/{id}   aprobación / rechazo de una regla por una persona.
  - TMF620 productOfferingPrice: lectura y la corrección G2 simulada (la haría el gestor de
    catálogo en su portal; el botón del chat la ejecuta en su nombre, con su rol).
"""

from __future__ import annotations

import os
import ssl
from typing import Any

import httpx

REVIEW_API = os.getenv("REVIEW_API_BASE_URL",
                       "https://eonrhdgfaykubbspignh.supabase.co/functions/v1/pbc-bill-review/review-api/v1")
TMF620_API = os.getenv("TMF620_BASE_URL", "https://eonrhdgfaykubbspignh.supabase.co/functions/v1/catalog-api") \
    + "/tmf-api/productCatalogManagement/v4"


class PbcError(Exception):
    def __init__(self, status: int, code: str, reason: str, details: Any = None) -> None:
        super().__init__(f"{status} {code}: {reason}")
        self.status, self.code, self.reason, self.details = status, code, reason, details


def _verify() -> Any:
    # Proxy corporativo: el almacén de certificados del sistema; SSL_VERIFY=false para desactivarlo
    if os.getenv("SSL_VERIFY", "true").lower() in ("0", "false", "no"):
        return False
    return ssl.create_default_context()


async def _call(method: str, url: str, body: dict[str, Any] | None = None) -> Any:
    async with httpx.AsyncClient(verify=_verify(), timeout=120) as c:
        r = await c.request(method, url, json=body)
    data = r.json() if r.content else None
    if r.status_code >= 400:
        err = data if isinstance(data, dict) else {}
        raise PbcError(r.status_code, str(err.get("code", "HTTP_ERROR")), str(err.get("reason", r.text[:300])),
                       err.get("details"))
    return data


async def get_case(case_id: str) -> dict[str, Any]:
    return await _call("GET", f"{REVIEW_API}/reviewCase/{case_id}")


async def patch_case(case_id: str, status: str, version: int) -> dict[str, Any]:
    return await _call("PATCH", f"{REVIEW_API}/reviewCase/{case_id}", {"status": status, "version": version})


async def decide_rule(rule_id: str, status: str, decided_by: str, correlation_id: str | None = None) -> dict[str, Any]:
    return await _call("PATCH", f"{REVIEW_API}/reviewRule/{rule_id}",
                       {"status": status, "decidedBy": decided_by, "correlationId": correlation_id})


async def get_price(pop_id: str) -> dict[str, Any]:
    return await _call("GET", f"{TMF620_API}/productOfferingPrice/{pop_id}")


async def patch_price_end(pop_id: str, end_date_time: str) -> dict[str, Any]:
    return await _call("PATCH", f"{TMF620_API}/productOfferingPrice/{pop_id}",
                       {"validFor": {"endDateTime": end_date_time}})
