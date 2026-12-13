"""Minimal Stellar Wholesale API client."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from . import settings

log = logging.getLogger("stellar-dujiao-bridge")


class StellarError(Exception):
    def __init__(self, status_code: int, message: str, body: Any = None, retry_after: int | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.body = body
        self.retry_after = retry_after


async def read_plan_pages(
    fetch_page: Callable[[int], Awaitable[dict[str, Any]]],
    *,
    requested_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Only a complete, consistent snapshot can establish that a plan disappeared."""
    plans: dict[str, dict[str, Any]] = {}
    last_page = None
    total = None
    page = 1
    while True:
        response = await fetch_page(page)
        batch, meta = response.get("data"), response.get("meta")
        if not isinstance(batch, list) or not isinstance(meta, dict):
            raise ValueError("Missing catalogue data or pagination meta")
        current_last = meta.get("last_page")
        limit = len(requested_ids) if requested_ids else settings.CATALOGUE_MAX_PAGES
        if (
            type(current_last) is not int
            or not page <= current_last <= limit
            or (last_page is not None and last_page != current_last)
            or meta.get("current_page", page) != page
            or (not batch and current_last > 1)
            or len(batch) > 100
        ):
            raise ValueError("Incomplete catalogue pagination")
        last_page = current_last
        if "total" in meta:
            if type(meta["total"]) is not int or (total is not None and total != meta["total"]):
                raise ValueError("Invalid catalogue total")
            total = meta["total"]
        links = response.get("links") or {}
        if not isinstance(links, dict) or ("next" in links and bool(links["next"]) != (page < last_page)):
            raise ValueError("Inconsistent catalogue next page")
        for plan in batch:
            if not isinstance(plan, dict) or type(plan.get("available")) is not bool:
                raise ValueError("Incomplete catalogue plan")
            if plan["available"] and (
                not plan.get("destination")
                or not isinstance(plan.get("coverage"), dict)
                or not isinstance(plan["coverage"].get("codes"), list)
                or not isinstance(plan.get("data"), dict)
                or not isinstance(plan.get("price"), dict)
                or not plan["price"].get("currency")
                or plan["price"].get("amount") is None
            ):
                raise ValueError("Incomplete active catalogue plan")
            plan_id = plan.get("id")
            if not isinstance(plan_id, str) or not plan_id or plan_id in plans:
                raise ValueError("Missing or duplicate catalogue plan ID")
            if requested_ids is not None and plan_id not in requested_ids:
                raise ValueError("Catalogue batch returned an unexpected plan")
            plans[plan_id] = plan
        if page == last_page:
            if total is not None and len(plans) != total:
                raise ValueError("Incomplete catalogue total")
            return list(plans.values())
        page += 1


class StellarClient:
    def __init__(self) -> None:
        self.client = httpx.AsyncClient(
            base_url=settings.STELLAR_BASE_URL,
            timeout=settings.HTTP_TIMEOUT_SECONDS,
            headers={"Authorization": f"Bearer {settings.STELLAR_API_KEY}", "Accept": "application/json"},
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Any = None,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        response = None
        for attempt in range(4):
            try:
                response = await self.client.request(
                    method, path.lstrip("/"), params=params, json=payload, headers=headers
                )
            except httpx.HTTPError as exc:
                if method.upper() == "GET" and attempt == 0:
                    log.warning("Stellar read failed (%s); retrying once", type(exc).__name__)
                    await asyncio.sleep(1)
                    continue
                raise StellarError(503, f"Stellar request failed: {exc}") from exc
            if response.status_code != 429 or attempt == 3:
                break
            retry_after = response.headers.get("retry-after")
            try:
                delay = float(retry_after) if retry_after else 60.0
            except ValueError:
                delay = 60.0
            delay = min(max(delay, 1.0), 300.0)
            log.warning("Stellar rate limit reached; retrying in %.1fs", delay)
            await asyncio.sleep(delay)
        assert response is not None
        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = None
        if response.status_code >= 400:
            log.warning(
                "Stellar response: method=%s status=%s request_id=%s",
                method,
                response.status_code,
                response.headers.get("X-Request-ID", "unknown"),
            )
        if response.status_code < 200 or response.status_code >= 300:
            error = body.get("error") if isinstance(body, dict) else None
            message = error.get("message") if isinstance(error, dict) else None
            retry = response.headers.get("Retry-After", "").strip()
            retry_seconds = int(retry) if retry.isdecimal() and len(retry) <= 8 else None
            raise StellarError(response.status_code, message or "Stellar request failed", body, retry_seconds)
        if not isinstance(body, dict):
            raise StellarError(503, "Invalid Stellar response")
        return body

    async def wallet(self) -> dict[str, Any]:
        return await self.request("GET", "/wallet")

    async def list_plans(self, page: int = 1, per_page: int = 100) -> dict[str, Any]:
        return await self.request(
            "GET",
            "/plans",
            # Multi-region plans may not have a single primary country code.
            params={"page": page, "per_page": per_page, "destination": "China"},
        )

    async def get_plan(self, plan_id: str) -> dict[str, Any]:
        return await self.request("GET", f"/plans/{plan_id}")

    async def get_esim(self, sim_id: str) -> dict[str, Any]:
        return await self.request("GET", f"/esims/{sim_id}")

    async def plans_by_ids(self, plan_ids: list[str]) -> list[dict[str, Any]]:
        if not 1 <= len(plan_ids) <= 100 or len(set(plan_ids)) != len(plan_ids):
            raise ValueError("A catalogue batch must contain 1–100 distinct IDs")
        for plan_id in plan_ids:
            uuid.UUID(plan_id)

        async def fetch_page(page: int) -> dict[str, Any]:
            params = [("ids[]", plan_id) for plan_id in plan_ids] + [("per_page", "100")]
            if page > 1:
                params.append(("page", str(page)))
            return await self.request("GET", "/plans", params=params)

        return await read_plan_pages(fetch_page, requested_ids=set(plan_ids))

    async def create_order(self, plan_id: str, quantity: int, days: int | None, idempotency_key: str) -> dict[str, Any]:
        item: dict[str, Any] = {"plan_id": plan_id, "quantity": quantity}
        if days is not None:
            item["days"] = days
        return await self.request(
            "POST",
            "/orders",
            payload={"plans": [item]},
            idempotency_key=idempotency_key,
        )

    async def get_order(self, order_id: str) -> dict[str, Any]:
        return await self.request("GET", f"/orders/{order_id}")

    async def cancel_esim(self, sim_id: str) -> dict[str, Any]:
        return await self.request("POST", f"/esims/{sim_id}/cancel")


stellar = StellarClient()
