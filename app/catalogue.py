"""Catalogue selection, stock maths and Stellar catalogue synchronization."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import HTTPException

from . import settings, wallet_balance
from .stellar_client import read_plan_pages, stellar
from .util import db_connect, iso, json_load, now, parse_iso

log = logging.getLogger("stellar-dujiao-bridge")


catalogue_lock = asyncio.Lock()
catalogue_last_attempt = 0.0
BATCH_GRACE_SECONDS = 60


def is_daily_configurable(raw: dict[str, Any]) -> bool:
    duration = raw.get("duration") or {}
    return duration.get("configurable") is True


def plan_duration_days(raw: dict[str, Any]) -> int:
    duration = raw.get("duration") or {}
    if is_daily_configurable(raw):
        days = duration.get("default_days", 1)
        minimum = duration.get("minimum_days", 1)
        maximum = duration.get("maximum_days", 365)
        if not all(type(n) is int for n in (days, minimum, maximum)) or not 1 <= minimum <= days <= maximum <= 365:
            raise ValueError("Invalid Daily Unlimited duration")
        return days
    return int(raw.get("validity_days") or duration.get("default_days") or 1)


def product_price(raw: dict[str, Any]) -> str:
    price = raw.get("price") or {}
    amount = Decimal(str(price.get("amount") or "0"))
    if is_daily_configurable(raw) or price.get("billing_unit") == "day":
        amount *= plan_duration_days(raw)
    return f"{amount:.2f}"


def reserved_wholesale_cost() -> Decimal:
    with db_connect() as db:
        rows = db.execute(
            """
            SELECT p.raw_json, o.quantity, o.unit_cost
            FROM orders o
            JOIN plans p ON p.id = o.plan_id
            WHERE o.status NOT IN ('delivered', 'failed', 'canceled')
            AND o.stellar_order_id IS NULL
            """
        ).fetchall()
    total = Decimal("0")
    for row in rows:
        raw = json_load(row["raw_json"], {})
        total += Decimal(row["unit_cost"] or product_price(raw)) * Decimal(str(max(int(row["quantity"] or 0), 0)))
    return total


def catalogue_is_fresh() -> bool:
    with db_connect() as db:
        row = db.execute("SELECT value FROM bridge_state WHERE key='catalogue_synced_at'").fetchone()
    return bool(row) and (now() - parse_iso(row[0])).total_seconds() <= max(
        2 * settings.SYNC_INTERVAL_SECONDS + 120, 300
    )


def catalogue_active_plan_count() -> int:
    with db_connect() as db:
        return int(db.execute("SELECT count(*) FROM plans WHERE upstream_active = 1").fetchone()[0] or 0)


async def product_wallet_snapshot() -> dict[str, Any]:
    if not catalogue_is_fresh():
        return {"available_balance": None, "currency": "", "error": "catalogue_stale", "catalogue_fresh": False}
    try:
        wallet = await asyncio.wait_for(
            wallet_balance.wallet_snapshot(), timeout=settings.PRODUCT_WALLET_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        log.warning("Inventory sync deferred: wallet query timed out")
        raise HTTPException(503, "Wallet temporarily unavailable; retry inventory sync") from None
    balance = wallet.get("available_balance")
    if (
        not isinstance(balance, Decimal)
        or not balance.is_finite()
        or wallet.get("currency") != "EUR"
        or wallet.get("error")
    ):
        log.warning("Inventory sync deferred: no valid EUR wallet snapshot")
        raise HTTPException(503, "Wallet temporarily unavailable; retry inventory sync")
    return {**wallet, "catalogue_fresh": True}


def wallet_capacity_for_plan(
    plan: dict[str, Any],
    wallet: dict[str, Any],
    reserved_cost: Decimal,
    catalogue_fresh: bool | None = None,
) -> int:
    if catalogue_fresh is None:
        catalogue_fresh = catalogue_is_fresh()
    if not plan.get("available") or not catalogue_fresh:
        return 0
    balance = wallet.get("available_balance")
    if not isinstance(balance, Decimal):
        return 0
    wallet_currency = str(wallet.get("currency") or "").upper()
    plan_currency = str(plan.get("currency") or "").upper()
    if not wallet_currency or wallet_currency != plan_currency:
        return 0
    unit_cost = Decimal(product_price(json_load(plan.get("raw_json"), {})))
    if unit_cost <= 0:
        return 0
    remaining = max(balance - reserved_cost, Decimal("0"))
    return min(max(int(remaining // unit_cost), 0), settings.STELLAR_MAX_QUANTITY_PER_PLAN)


def plan_route_code(raw: dict[str, Any]) -> str:
    breakout = str((raw.get("coverage") or {}).get("breakout_ip_country_code") or "").upper().strip()
    if breakout:
        return breakout
    marker = " ".join(str(raw.get(key) or "") for key in ("name", "sku", "slug")).lower()
    return "SG" if "nonhkip" in marker else "HK"


def deactivate_cached_hk_plans() -> None:
    """Retire HK exits from older selections before serving the cached catalogue."""
    with db_connect() as db:
        rows = db.execute("SELECT id, raw_json FROM plans WHERE available = 1").fetchall()
        db.executemany(
            "UPDATE plans SET available = 0 WHERE id = ?",
            [(row["id"],) for row in rows if plan_route_code(json_load(row["raw_json"], {})) == "HK"],
        )


def plan_route_label(raw: dict[str, Any], language: str = "zh-CN") -> str:
    route = plan_route_code(raw)
    if route not in {"HK", "SG"}:
        return {"zh-CN": "非香港", "zh-TW": "非香港", "en-US": "Non-Hong Kong"}.get(language, "非香港")
    labels = {"zh-CN": ("新加坡", "香港"), "zh-TW": ("新加坡", "香港"), "en-US": ("Singapore", "Hong Kong")}
    return labels.get(language, labels["zh-CN"])[0 if route == "SG" else 1]


ALLOWED_COVERAGES = (("CN",), ("CN", "HK"), ("CN", "HK", "MO"))
MIN_ALLOWANCE_MB = 1024
DOUBLE_DATA_PRICE_FACTOR = Decimal("1.10")


def coverage_codes(raw: dict[str, Any]) -> tuple[str, ...]:
    """Normalize coverage independently of the destination name and IP breakout."""
    codes = (raw.get("coverage") or {}).get("codes")
    if not isinstance(codes, list) or not all(isinstance(code, str) for code in codes):
        return ()
    return tuple(sorted({code.strip().upper() for code in codes}))


def is_mainland_china_plan(raw: dict[str, Any]) -> bool:
    return coverage_codes(raw) in ALLOWED_COVERAGES


def comparable_profile(plan: dict[str, Any], *, for_selection: bool = False) -> str:
    coverage = plan.get("coverage") or {}
    networks = sorted(json.dumps(network, sort_keys=True) for network in coverage.get("networks") or [])
    activation = plan.get("activation")
    if for_selection and isinstance(activation, dict):
        # Billing start alone cannot justify a worse offer. Checkout still
        # compares the full activation terms against the order snapshot.
        activation = {k: v for k, v in activation.items() if k != "billing_starts"} or None
    return json.dumps(
        {
            "coverage_codes": coverage_codes(plan),
            "route": plan_route_label(plan),
            "breakout": coverage.get("breakout_ip_country_code"),
            "networks": networks,
            "type": (plan.get("data") or {}).get("type", "fixed"),
            "speed": plan.get("speed"),
            "activation": activation,
            "topup": plan.get("topup"),
            "tethering": plan.get("tethering_allowed"),
            "fair_use": plan.get("fair_use"),
            "configurable": is_daily_configurable(plan),
            "vpn_validity_days": None if for_selection else (plan.get("vpn") or {}).get("validity_days"),
        },
        sort_keys=True,
    )


def allowance_mb(raw: dict[str, Any]) -> Decimal:
    """Total high-speed allowance over the duration actually sold."""
    daily_gb = (raw.get("fair_use") or {}).get("high_speed_data_gb_per_day")
    if daily_gb is not None:
        return Decimal(str(daily_gb)) * 1024 * plan_duration_days(raw)
    size = Decimal(str((raw.get("data") or {}).get("megabytes") or 0))
    return size * plan_duration_days(raw) if is_daily_configurable(raw) else size


def plan_price_per_gb(raw: dict[str, Any]) -> Decimal:
    """Return the plan price per GB; non-metered plans sort last."""
    try:
        megabytes = allowance_mb(raw)
        if not megabytes.is_finite() or megabytes <= 0:
            return Decimal("Infinity")
        return Decimal(product_price(raw)) / (megabytes / Decimal(1024))
    except (InvalidOperation, TypeError, ValueError, ZeroDivisionError):
        return Decimal("Infinity")


def plan_rank_key(plan: dict[str, Any]) -> tuple[Decimal, Decimal, int, str, str]:
    """Rank by unrounded EUR per GB with stable tie-breakers across syncs."""
    return (
        plan_price_per_gb(plan),
        Decimal(product_price(plan)),
        -plan_duration_days(plan),
        str(plan.get("sku") or ""),
        str(plan["id"]),
    )


def ranked_mainland_plans(
    plans: list[dict[str, Any]], spendable_balance: Decimal | None = None
) -> list[dict[str, Any]]:
    """Filter by budget before a larger, unaffordable offer can displace a smaller one."""
    candidates = []
    for plan in plans:
        if not plan.get("available") or not plan.get("id") or not is_mainland_china_plan(plan):
            continue
        if plan_route_code(plan) == "HK":
            continue
        if str((plan.get("price") or {}).get("currency") or "").upper() != "EUR":
            continue
        unit_price = plan_price_per_gb(plan)
        if not unit_price.is_finite() or unit_price <= 0 or allowance_mb(plan) < MIN_ALLOWANCE_MB:
            continue
        if spendable_balance is not None and Decimal(product_price(plan)) > spendable_balance:
            continue
        candidates.append(plan)

    # A larger allowance at no higher price ranks first by EUR/GB. At equal
    # size and cost the longer validity ranks first, then longer included VPN.
    def rank(plan: dict[str, Any]) -> tuple:
        unit, cost, days, sku, plan_id = plan_rank_key(plan)
        return unit, cost, days, -int((plan.get("vpn") or {}).get("validity_days") or 0), sku, plan_id

    offers: dict[tuple[tuple[str, ...], str], list[tuple[str, Decimal, int, Decimal, int]]] = {}
    seen_skus: set[str] = set()
    ranked = []
    for plan in sorted(candidates, key=rank):
        sku = str(plan.get("sku") or "").strip()
        if sku and sku in seen_skus:
            continue
        profile = comparable_profile(plan, for_selection=True)
        peers = offers.setdefault((coverage_codes(plan), plan_route_code(plan)), [])
        size = allowance_mb(plan)
        days = plan_duration_days(plan)
        price = Decimal(product_price(plan))
        vpn = int((plan.get("vpn") or {}).get("validity_days") or 0)
        if any(
            duration >= days
            and included >= vpn
            and (
                (peer_profile == profile and mb >= size and cost <= price)
                or (mb >= 2 * size and max(cost, price) <= min(cost, price) * DOUBLE_DATA_PRICE_FACTOR)
            )
            for peer_profile, mb, duration, cost, included in peers
        ):
            continue
        peers.append((profile, size, days, price, vpn))
        seen_skus.add(sku)
        ranked.append(plan)
    return ranked


def best_mainland_plan_ids(plans: list[dict[str, Any]], spendable_balance: Decimal | None = None) -> set[str]:
    ranked = ranked_mainland_plans(plans, spendable_balance)
    if settings.TOP_PLAN_LIMIT > 0:
        ranked = ranked[: settings.TOP_PLAN_LIMIT]
    return {str(plan["id"]) for plan in ranked}


def upsert_plans(plans: list[dict[str, Any]], spendable_balance: Decimal | None = None) -> int:
    seen_ids = {str(plan.get("id")) for plan in plans if plan.get("id")}
    best_ids = best_mainland_plan_ids(plans, spendable_balance)
    with db_connect() as db:
        for raw in plans:
            stellar_id = str(raw.get("id") or "")
            if not stellar_id:
                continue
            data = raw.get("data") or {}
            duration = raw.get("duration") or {}
            price = raw.get("price") or {}
            db.execute(
                """
                INSERT INTO plans (
                    stellar_plan_id, sku_code, name, slug, destination, country_code,
                    data_json, duration_json, coverage_json, activation_json, topup_json,
                    fair_use_json, speed, validity_days, price_amount, price_billing_unit,
                    currency, available, rechargeable, updated_at, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(stellar_plan_id) DO UPDATE SET
                    sku_code=excluded.sku_code, name=excluded.name, slug=excluded.slug,
                    destination=excluded.destination, country_code=excluded.country_code,
                    data_json=excluded.data_json, duration_json=excluded.duration_json,
                    coverage_json=excluded.coverage_json, activation_json=excluded.activation_json,
                    topup_json=excluded.topup_json, fair_use_json=excluded.fair_use_json,
                    speed=excluded.speed, validity_days=excluded.validity_days,
                    price_amount=excluded.price_amount, price_billing_unit=excluded.price_billing_unit,
                    currency=excluded.currency, available=excluded.available,
                    rechargeable=excluded.rechargeable, updated_at=excluded.updated_at,
                    raw_json=excluded.raw_json
                """,
                (
                    stellar_id,
                    str(raw.get("sku") or f"STELLAR-{stellar_id[:8]}"),
                    str(raw.get("name") or stellar_id),
                    str(raw.get("slug") or stellar_id),
                    str(raw.get("destination") or ""),
                    str(raw.get("country_code") or ""),
                    json.dumps(data, ensure_ascii=False),
                    json.dumps(duration, ensure_ascii=False),
                    json.dumps(raw.get("coverage") or {}, ensure_ascii=False),
                    json.dumps(raw.get("activation") or {}, ensure_ascii=False),
                    json.dumps(raw.get("topup") or {}, ensure_ascii=False),
                    json.dumps(raw.get("fair_use"), ensure_ascii=False) if raw.get("fair_use") is not None else None,
                    str(raw.get("speed") or ""),
                    int(raw.get("validity_days") or duration.get("default_days") or 0),
                    str(price.get("amount") or "0"),
                    str(price.get("billing_unit") or ""),
                    str(price.get("currency") or "EUR").upper(),
                    1 if raw.get("available", False) and str(raw.get("id")) in best_ids else 0,
                    1 if raw.get("rechargeable", False) else 0,
                    str(raw.get("updated_at") or iso()),
                    json.dumps(raw, ensure_ascii=False),
                ),
            )
            db.execute(
                "UPDATE plans SET upstream_active=? WHERE stellar_plan_id=?",
                (int(bool(raw.get("available"))), stellar_id),
            )
        db.execute("UPDATE plans SET published = 1 WHERE available = 1")
        if seen_ids:
            placeholders = ",".join("?" for _ in seen_ids)
            db.execute(
                f"UPDATE plans SET available = 0, upstream_active = 0 WHERE stellar_plan_id NOT IN ({placeholders})",
                tuple(seen_ids),
            )
        else:
            db.execute("UPDATE plans SET available = 0, upstream_active = 0")
        db.commit()
    return len(best_ids)


def incomplete_sync_count() -> int:
    """Count syncs still missing a successful batch after the delivery grace period."""
    with db_connect() as db:
        rows = db.execute(
            """SELECT sync_id FROM catalogue_batches GROUP BY sync_id
               HAVING min(received_at) <= ? AND
                  (count(*) != max(batch_total) OR min(batch_total) != max(batch_total))""",
            (iso(now() - timedelta(seconds=BATCH_GRACE_SECONDS)),),
        ).fetchall()
    return len(rows)


async def sync_catalogue() -> int:
    """Coalesce catalogue events and keep them within the periodic sync budget."""
    global catalogue_last_attempt
    if catalogue_lock.locked():
        return 0
    async with catalogue_lock:
        elapsed = time.monotonic() - catalogue_last_attempt
        if catalogue_last_attempt and elapsed < settings.SYNC_INTERVAL_SECONDS:
            if elapsed < BATCH_GRACE_SECONDS or not incomplete_sync_count():
                return 0
            log.warning("Missing catalogue batches, starting full reconciliation")
        catalogue_last_attempt = time.monotonic()
        try:
            return await fetch_catalogue()
        except Exception:
            log.exception("catalogue sync failed; retry on next interval")
            return 0


async def fetch_catalogue() -> int:
    started_at = iso()

    async def fetch_page(page: int) -> dict[str, Any]:
        if page > 1 and settings.STELLAR_PAGINATION_DELAY_SECONDS > 0:
            await asyncio.sleep(settings.STELLAR_PAGINATION_DELAY_SECONDS)
        return await stellar.list_plans(page=page, per_page=100)

    all_plans = await read_plan_pages(fetch_page)
    # Guard: an empty or truncated successful response must not zero out the
    # published catalogue, so the previous snapshot keeps serving stock.
    if not all_plans:
        raise ValueError("Catalogue response contained no plans; keeping the previous catalogue")
    active_count = sum(1 for plan in all_plans if plan.get("available"))
    previous_active = catalogue_active_plan_count()
    if previous_active and Decimal(active_count) < Decimal(previous_active) * settings.CATALOGUE_MIN_ACTIVE_RATIO:
        raise ValueError(
            f"Catalogue response kept only {active_count} of {previous_active} previously active plans; "
            "keeping the previous catalogue"
        )
    wallet = await wallet_balance.wallet_snapshot(force=True)
    balance = wallet.get("available_balance")
    if not isinstance(balance, Decimal) or not balance.is_finite() or wallet.get("currency") != "EUR":
        raise ValueError("Cannot select affordable plans without a valid EUR wallet balance")
    spendable_balance = max(Decimal("0"), balance - reserved_wholesale_cost())
    selected_count = upsert_plans(all_plans, spendable_balance)
    with db_connect() as db:
        db.execute("INSERT OR REPLACE INTO bridge_state(key,value) VALUES ('catalogue_synced_at',?)", (iso(),))
        db.execute(
            "INSERT OR REPLACE INTO bridge_state(key,value) VALUES ('catalogue_scan_started_at',?)", (started_at,)
        )
        db.execute("DELETE FROM catalogue_batches")
    log.info(
        "catalogue sync complete (destination=China, model="
        + settings.PLAN_SELECTION_MODEL
        + "): %s plans; best mainland China plans: %s",
        len(all_plans),
        selected_count,
    )
    return len(all_plans)


async def reconcile_catalogue_event(event: dict[str, Any], received_at: str) -> None:
    data = event.get("data") or {}
    ids = data.get("plan_ids")
    sync_id = data.get("sync_id")
    batch = data.get("batch", {})
    valid_batch = (
        isinstance(batch, dict)
        and isinstance(sync_id, str)
        and bool(sync_id)
        and type(batch.get("index")) is int
        and type(batch.get("total")) is int
        and 1 <= batch["index"] <= batch["total"]
    )
    async with catalogue_lock:
        if (
            data.get("full_refresh_required")
            or not isinstance(ids, list)
            or not 1 <= len(ids) <= 100
            or (("batch" in data or "sync_id" in data) and not valid_batch)
        ):
            with db_connect() as db:
                full = db.execute("SELECT value FROM bridge_state WHERE key='catalogue_scan_started_at'").fetchone()
            if not full or parse_iso(full[0]) < parse_iso(received_at):
                await fetch_catalogue()
            return
        changed = await stellar.plans_by_ids([str(plan_id) for plan_id in ids])
        with db_connect() as db:
            cached = {}
            for row in db.execute("SELECT stellar_plan_id,raw_json,upstream_active FROM plans"):
                raw = json_load(row["raw_json"], {})
                raw["available"] = bool(row["upstream_active"])
                cached[row["stellar_plan_id"]] = raw
        # Only a successful complete ID response can deactivate absent IDs.
        # Webhooks span the global catalogue. Keep foreign plans out of the
        # China snapshot and its shrink guard, including plans that moved away.
        returned = {str(plan["id"]): plan for plan in changed if is_mainland_china_plan(plan)}
        for plan_id in ids:
            if plan_id in cached and plan_id not in returned:
                cached[plan_id]["available"] = False
        cached.update(returned)
        wallet = await wallet_balance.wallet_snapshot(force=True)
        balance = wallet.get("available_balance")
        if not isinstance(balance, Decimal) or not balance.is_finite() or wallet.get("currency") != "EUR":
            raise ValueError("Wallet unavailable during catalogue reconciliation")
        upsert_plans(list(cached.values()), max(Decimal(0), balance - reserved_wholesale_cost()))
        # Delta updates do not extend the freshness of the last full scan.
        if valid_batch and batch["total"] > 1:
            with db_connect() as db:
                db.execute(
                    "INSERT OR IGNORE INTO catalogue_batches VALUES (?,?,?,?)",
                    (sync_id, batch["index"], batch["total"], received_at),
                )
