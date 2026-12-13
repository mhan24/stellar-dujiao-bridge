"""Wallet balance cache shared by catalogue sync and order purchasing."""

from __future__ import annotations

import asyncio
import logging
import time
from decimal import Decimal, InvalidOperation
from typing import Any

from . import settings
from .stellar_client import StellarError, stellar
from .util import iso

log = logging.getLogger("stellar-dujiao-bridge")


wallet_lock = asyncio.Lock()
wallet_cache: dict[str, Any] = {
    "available_balance": None,
    "currency": "",
    "checked_at": 0.0,
    "checked_at_iso": None,
    "error": None,
}


def cached_snapshot() -> dict[str, Any]:
    """Copy of the last wallet snapshot, for read-only reporting."""
    return dict(wallet_cache)


async def wallet_snapshot(force: bool = False) -> dict[str, Any]:
    now_monotonic = time.monotonic()
    if (
        not force
        and wallet_cache["checked_at"]
        and now_monotonic - float(wallet_cache["checked_at"]) < settings.WALLET_CACHE_SECONDS
    ):
        return dict(wallet_cache)
    async with wallet_lock:
        now_monotonic = time.monotonic()
        if (
            not force
            and wallet_cache["checked_at"]
            and now_monotonic - float(wallet_cache["checked_at"]) < settings.WALLET_CACHE_SECONDS
        ):
            return dict(wallet_cache)
        try:
            response = await stellar.wallet()
            data = response.get("data") or {}
            if not isinstance(data, dict):
                raise ValueError("Invalid Stellar wallet response")
            raw_balance = data.get("available_balance", data.get("balance"))
            cents = data.get("available_balance_cents")
            if cents is not None and type(cents) is not int:
                raise ValueError("Invalid Stellar wallet cents")
            if raw_balance is not None:
                balance = Decimal(str(raw_balance))
            elif cents is not None:
                balance = Decimal(cents) / 100
            else:
                raise ValueError("Missing Stellar wallet balance")
            if not balance.is_finite() or (cents is not None and balance * 100 != cents):
                raise ValueError("Inconsistent Stellar wallet balance")
            currency = str(data.get("currency") or response.get("currency") or "").upper()
            checked_at = iso()
            wallet_cache.update(
                {
                    "available_balance": balance,
                    "currency": currency,
                    "checked_at": time.monotonic(),
                    "checked_at_iso": checked_at,
                    "error": None,
                }
            )
        except (StellarError, InvalidOperation, TypeError, ValueError) as exc:
            log.warning("Stellar wallet balance unavailable: %s", exc)
            wallet_cache.update(
                {
                    "available_balance": None,
                    "currency": "",
                    "checked_at": time.monotonic(),
                    "checked_at_iso": iso(),
                    "error": str(exc),
                }
            )
        return dict(wallet_cache)
