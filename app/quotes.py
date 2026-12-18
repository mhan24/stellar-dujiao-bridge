"""Resolve the original EUR cost of one Dujiao order line."""

from __future__ import annotations

import logging
import re
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from . import settings

log = logging.getLogger(__name__)


TRIGGER_NAME = "stellar_capture_order_quote"
TRIGGER_MISSING = "Missing Dujiao order quote trigger. Run the quote-init service."


def _has_trigger(db: sqlite3.Connection) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?", (TRIGGER_NAME,)).fetchone())


def verify_source() -> None:
    """Fail startup if the configured checkout volume or trigger is missing."""
    if not settings.DUJIAO_QUOTE_DB_PATH:
        return
    uri = Path(settings.DUJIAO_QUOTE_DB_PATH).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        db.execute("SELECT sku_id, quantity, unit_eur FROM stellar_order_quotes LIMIT 0")
        if not _has_trigger(db):
            raise RuntimeError(TRIGGER_MISSING)


def trigger_installed() -> bool | None:
    """Report the quote trigger for /status; None when no checkout database is used or it is unreadable."""
    if not settings.DUJIAO_QUOTE_DB_PATH:
        return None
    try:
        uri = Path(settings.DUJIAO_QUOTE_DB_PATH).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            return _has_trigger(db)
    except (OSError, sqlite3.Error):
        return None


def unit_price(value: Any) -> str:
    if not isinstance(value, (str, int, float)) or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,2})?", str(value)):
        raise HTTPException(400, "原始单价须为正数，最多两位小数")
    price = Decimal(str(value))
    if price <= 0:
        raise HTTPException(400, "原始单价须为正数")
    return f"{price:.2f}"


def signed_quote(payload: dict[str, Any]) -> str | None:
    if "quoted_unit_price" not in payload and "quote_currency" not in payload:
        return None
    if payload.get("quote_currency") != "EUR":
        raise HTTPException(400, "原始采购报价必须使用 EUR")
    return unit_price(payload.get("quoted_unit_price"))


def checkout_price(order_no: str | None, sku_id: int, quantity: int, signed: str | None) -> str:
    """A configured checkout database is authoritative, even for signed requests."""
    if not settings.DUJIAO_QUOTE_DB_PATH:
        if not signed:
            raise HTTPException(409, "缺少独角下单时的欧元采购报价，已停止采购")
        return signed
    try:
        uri = Path(settings.DUJIAO_QUOTE_DB_PATH).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            # A Dujiao upgrade that rebuilds order_items drops the trigger. Say so
            # instead of reporting every new order as an unmatched quote.
            if not _has_trigger(db):
                log.error(TRIGGER_MISSING)
                raise HTTPException(503, "独角报价触发器缺失，请重新运行 quote-init，已暂停采购")
            rows = db.execute(
                """SELECT q.sku_id, q.quantity, q.unit_eur
                   FROM orders o JOIN stellar_order_quotes q ON q.order_id=o.id
                   JOIN order_items i ON i.id=q.item_id AND i.order_id=o.id
                   WHERE o.order_no=? AND o.deleted_at IS NULL AND i.deleted_at IS NULL
                   AND i.quantity=q.quantity LIMIT 2""",
                (order_no,),
            ).fetchall()
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "原始报价库暂时不可用，已暂停采购") from None
    if len(rows) != 1 or rows[0][:2] != (sku_id, quantity):
        raise HTTPException(409, "找不到唯一匹配的订单、SKU 和数量，已停止采购")
    price = unit_price(rows[0][2])
    if signed is not None and signed != price:
        raise HTTPException(409, "请求报价与独角订单原始报价不一致")
    return price
