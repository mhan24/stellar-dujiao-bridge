"""Dujiao product/SKU rendering and fulfillment payload shaping."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from html import escape
from typing import Any

from . import catalogue, settings, store
from .util import db_connect, iso, json_load

# The bridge exposes one Dujiao category; every product belongs to it.
ESIM_CATEGORY_ID = 1


def stock_status_for_quantity(quantity: int) -> str:
    if quantity <= 0:
        return "out_of_stock"
    if quantity <= 5:
        return "low_stock"
    return "in_stock"


def plan_terms(raw: dict[str, Any], language: str = "zh-CN") -> str:
    fair_use = raw.get("fair_use") or {}
    daily_gb = fair_use.get("high_speed_data_gb_per_day")
    speed = fair_use.get("reduced_speed_mbps")
    vpn_days = (raw.get("vpn") or {}).get("validity_days")
    terms = []
    if daily_gb is not None:
        terms.append(f"{daily_gb}GB high-speed/day" if language == "en-US" else f"每日高速 {daily_gb}GB")
    if speed is not None:
        prefix = {"zh-CN": "超量后最高", "zh-TW": "超量後最高", "en-US": "then up to"}[language]
        terms.append(f"{prefix} {speed} Mbps")
    if vpn_days is not None:
        terms.append(f"VPN {vpn_days} days" if language == "en-US" else f"VPN {vpn_days}天")
    return " · ".join(terms)


def coverage_label(raw: dict[str, Any], language: str = "zh-CN") -> str:
    codes = catalogue.coverage_codes(raw)
    if codes not in catalogue.ALLOWED_COVERAGES:
        return str(raw.get("destination") or "")
    names = {
        "zh-CN": {"CN": "中国大陆", "HK": "香港", "MO": "澳门"},
        "zh-TW": {"CN": "中國大陸", "HK": "香港", "MO": "澳門"},
        "en-US": {"CN": "Mainland China", "HK": "Hong Kong", "MO": "Macao"},
    }
    return " + ".join(names[language][code] for code in codes)


def product_description(raw: dict[str, Any]) -> str:
    duration = raw.get("duration") or {}
    speed = raw.get("speed") or ""
    bits = [
        f"覆盖地区：{coverage_label(raw)}",
        f"流量：{display_data_label(raw)}",
        f"有效期：{catalogue.plan_duration_days(raw) or ''} 天",
        f"IP 出口：{catalogue.plan_route_label(raw)}",
        plan_terms(raw),
    ]
    if speed:
        bits.append(f"网络：{speed}")
    if duration.get("configurable"):
        bits.append("按默认时长销售")
    return "；".join(bit for bit in bits if bit)


def display_data_label(raw: dict[str, Any], language: str = "zh-CN") -> str:
    data = raw.get("data") or {}
    label = str(data.get("label") or "").strip()
    if label:
        label = re.sub(r"\s+", "", label)
        label = re.sub(r"(?i)gb$", "GB", label)
        return label
    megabytes = data.get("megabytes")
    if megabytes:
        try:
            gigabytes = Decimal(str(megabytes)) / Decimal("1024")
        except (InvalidOperation, ValueError):
            return str(megabytes)
        if not gigabytes.is_finite() or gigabytes <= 0:
            return str(megabytes)
        if gigabytes == gigabytes.to_integral_value():
            return f"{int(gigabytes)}GB"
        # ``normalize()`` alone renders large values in scientific notation.
        return f"{gigabytes.normalize():f}GB"
    if raw.get("fair_use"):
        return {"zh-CN": "无限流量", "zh-TW": "無限流量", "en-US": "Unlimited"}[language]
    return {"zh-CN": "流量", "zh-TW": "流量", "en-US": "Data"}[language]


def product_from_plan(plan: dict[str, Any], stock_quantity: int | None = None) -> dict[str, Any]:
    raw = json_load(plan["raw_json"], {})
    duration_days = catalogue.plan_duration_days(raw)
    data_label = display_data_label(raw)
    title = {
        "zh-CN": f"{coverage_label(raw)} eSIM {data_label}",
        "en": plan["name"],
    }
    description = product_description(raw)
    spec_values = {
        "zh-CN": f"{coverage_label(raw)} {data_label} {duration_days}天（{catalogue.plan_route_label(raw)}出口）",
        "zh-TW": f"{coverage_label(raw, 'zh-TW')} {display_data_label(raw, 'zh-TW')} {duration_days}天（{catalogue.plan_route_label(raw, 'zh-TW')}出口）",
        "en-US": f"{coverage_label(raw, 'en-US')} {display_data_label(raw, 'en-US')} {duration_days} days ({catalogue.plan_route_label(raw, 'en-US')} IP)",
    }
    for language, label in spec_values.items():
        if terms := plan_terms(raw, language):
            spec_values[language] = f"{label} · {terms}"
    # Dujiao renders product content as localized rich-text strings.  Keeping
    # structured objects here makes the public product detail page call
    # `.replace()` on an object and fail with `t.replace is not a function`.
    html_description = escape(description)
    content = {
        "zh-CN": (f"<p>{html_description}</p><p>按每 GB 单价优选，请选择对应流量和有效期。</p>"),
        "zh-TW": (f"<p>{html_description}</p><p>按每 GB 單價精選，請選擇對應流量和有效期。</p>"),
        "en-US": (
            f"<p>{html_description}</p>"
            "<p>SKUs are selected by lowest price per GB. Select the data and validity you need.</p>"
        ),
    }
    if stock_quantity is None:
        stock_quantity = -1 if plan["available"] else 0
    stock_quantity = max(int(stock_quantity), 0) if stock_quantity >= 0 else -1
    sku = {
        "id": plan["id"],
        "sku_code": plan["sku_code"],
        "spec_values": spec_values,
        "price_amount": catalogue.product_price(raw),
        "original_price": catalogue.product_price(raw),
        "member_price": catalogue.product_price(raw),
        "stock_status": "unlimited" if stock_quantity < 0 else stock_status_for_quantity(stock_quantity),
        "stock_quantity": stock_quantity,
        "is_active": bool(plan["available"]) and stock_quantity != 0,
    }
    return {
        "id": plan["id"],
        "slug": f"stellar-esim-{plan['id']}",
        "title": title,
        "description": {"zh-CN": description, "en": description},
        "content": content,
        "seo_meta": {},
        "images": [],
        "tags": ["esim", plan["destination"]],
        "price_amount": catalogue.product_price(raw),
        "original_price": catalogue.product_price(raw),
        "member_price": catalogue.product_price(raw),
        "currency": plan["currency"],
        "fulfillment_type": "auto",
        "manual_form_schema": None,
        "is_active": sku["is_active"],
        "category_id": ESIM_CATEGORY_ID,
        "skus": [sku],
        "created_at": plan["updated_at"],
        "updated_at": plan["updated_at"],
    }


def available_plan_rows() -> list[dict[str, Any]]:
    with db_connect() as db:
        rows = [dict(row) for row in db.execute("SELECT * FROM plans WHERE available = 1 OR published = 1").fetchall()]
    # Previously published SKUs still need a deactivation record downstream.
    rows.sort(key=lambda plan: (not plan["available"], catalogue.plan_rank_key(json_load(plan["raw_json"], {}))))
    return rows


def product_bundle(
    plans: list[dict[str, Any]],
    wallet: dict[str, Any] | None = None,
    reserved_cost: Decimal | None = None,
    catalogue_fresh: bool | None = None,
) -> dict[str, Any]:
    if not plans:
        raise ValueError("at least one plan is required")
    stale = False
    if wallet is not None:
        reserved_cost = reserved_cost if reserved_cost is not None else Decimal("0")
        fresh = catalogue.catalogue_is_fresh() if catalogue_fresh is None else catalogue_fresh
        stale = not fresh
        stock_quantities = {
            int(plan["id"]): catalogue.wallet_capacity_for_plan(plan, wallet, reserved_cost, fresh) for plan in plans
        }
    else:
        stock_quantities = {int(plan["id"]): -1 if plan["available"] else 0 for plan in plans}
    skus = [product_from_plan(plan, stock_quantities[int(plan["id"])])["skus"][0] for plan in plans]
    active = [sku for sku in skus if sku["is_active"]]
    # Dujiao restores SKU stock but never automatically re-lists the parent.
    # An expired snapshot pauses sales without retiring the last selection.
    keep_listed = stale and any(plan["available"] for plan in plans)
    active_sku_count = len(active)
    prices = [Decimal(str(sku["price_amount"])) for sku in active or skus]
    updated_at = max(str(plan["updated_at"] or "") for plan in plans)
    return {
        "id": settings.PRODUCT_BUNDLE_ID,
        "slug": "stellar-china-mainland-esim-best-value",
        "title": {
            "zh-CN": "中国大陆 eSIM 优选套餐",
            "en": "China Mainland eSIM - Best Value",
        },
        "description": {
            "zh-CN": "所有套餐均覆盖中国大陆，部分套餐同时覆盖香港或香港及澳门。请按 SKU 标注选择覆盖地区、流量和有效期。",
            "en": "All plans cover mainland China. Some also cover Hong Kong or both Hong Kong and Macao. Check each SKU for coverage, data and validity.",
        },
        "content": {
            "zh-CN": f"<p>{active_sku_count} 个 SKU，均使用非香港 IP 出口，按每 GB 单价优选。请查看各档覆盖地区、流量和有效期。</p>",
            "zh-TW": f"<p>{active_sku_count} 個 SKU，均使用非香港 IP 出口，按每 GB 單價精選。請查看各檔覆蓋地區、流量和有效期。</p>",
            "en-US": f"<p>{active_sku_count} SKUs with IP addresses outside Hong Kong, selected by lowest price per GB. Check coverage, data and validity.</p>",
        },
        "seo_meta": {},
        "images": [],
        "tags": ["esim", "China", "mainland"],
        "price_amount": f"{min(prices):.2f}",
        "original_price": f"{min(prices):.2f}",
        "member_price": f"{min(prices):.2f}",
        "currency": plans[0]["currency"],
        "fulfillment_type": "auto",
        "manual_form_schema": None,
        "is_active": bool(active) or keep_listed,
        "category_id": ESIM_CATEGORY_ID,
        "skus": skus,
        "created_at": min(str(plan["updated_at"] or "") for plan in plans),
        "updated_at": updated_at,
    }


# Internal bookkeeping states that must never reach the downstream protocol.
PROTOCOL_STATUS_ALIASES = {"creating": "fulfilling", "": "fulfilling"}


def protocol_status(status: str | None) -> str:
    """Collapse internal order states into the Dujiao upstream status set."""
    return PROTOCOL_STATUS_ALIASES.get(status or "", status or "fulfilling")


def status_for_dujiao(stellar_status: str) -> str:
    return {
        "processing": "fulfilling",
        "vpn_processing": "fulfilling",
        "fulfilled": "delivered",
        "failed": "failed",
        "manual_review": "manual_review",
        "refunded": "canceled",
    }.get(stellar_status, "fulfilling")


def valid_esim_list(esims: list[dict[str, Any]], expected: int) -> bool:
    if not isinstance(esims, list) or len(esims) != expected or any(not isinstance(item, dict) for item in esims):
        return False
    ids = [str(item.get("sim_id") or "") for item in esims]
    return len(set(ids)) == expected and all(re.fullmatch(r"[0-9]{16}", sim_id) for sim_id in ids)


def fulfillment_from_stellar(order_data: dict[str, Any], expected_quantity: int | None = None) -> dict[str, Any] | None:
    esims = order_data.get("esims") or []
    if not esims:
        return None
    expected = expected_quantity or int(order_data.get("quantity") or len(esims))
    if not valid_esim_list(esims, expected):
        return None
    delivery_items: list[dict[str, Any]] = []
    payload_lines: list[str] = []
    for esim in esims:
        if esim.get("status") != "fulfilled":
            return None
        installation = esim.get("installation") or {}
        customer_link = esim.get("customer_link") or installation.get("qr_code_url")
        if customer_link:
            payload_lines.append(str(customer_link))
        elif installation.get("activation_code"):
            payload_lines.append(str(installation["activation_code"]))
        else:
            return None
        delivery_items.append(
            {
                "sim_id": str(esim["sim_id"]),
                "duration_days": esim.get("duration_days"),
                "customer_link": customer_link,
                "qr_code_url": installation.get("qr_code_url"),
                "activation_code": installation.get("activation_code"),
                "apn": installation.get("apn"),
                "vpn": esim.get("vpn"),
            }
        )
    return {
        "type": "auto",
        "status": "delivered",
        "payload": "\n".join(payload_lines),
        "delivery_data": {"esims": delivery_items},
        "delivered_at": order_data.get("updated_at") or iso(),
    }


def order_response(order: dict[str, Any], include_items: bool = True) -> dict[str, Any]:
    response: dict[str, Any] = {
        "ok": True,
        "order_id": order["id"],
        "order_no": order["order_no"],
        "status": protocol_status(order["status"]),
        "amount": order["amount"],
        "refunded_amount": order.get("refunded_amount") or "0.00",
        "currency": order["currency"],
    }
    plan = store.get_plan(order["plan_id"]) if include_items else None
    if plan:
        plan_product = product_from_plan(plan)
        response["items"] = [
            {
                "product_id": plan_product["id"],
                "sku_id": plan_product["skus"][0]["id"],
                "title": plan_product["title"],
                "quantity": order["quantity"],
                # Report the quoted purchase price, not the current catalogue price.
                "unit_price": order.get("unit_cost") or plan_product["price_amount"],
                "total_price": order["amount"],
                "fulfillment_type": "auto",
            }
        ]
    fulfillment = json_load(order.get("fulfillment_json"), None)
    if fulfillment:
        response["fulfillment"] = fulfillment
    return response
