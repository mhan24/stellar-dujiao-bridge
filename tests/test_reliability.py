import asyncio
import json
import tempfile
import unittest
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException

from app import (
    api,
    catalogue,
    orders,
    presentation,
    queues,
    settings,
    stellar_client,
    store,
    util,
    wallet_balance,
)


class ReliabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.patches = [
            patch.object(settings, "DB_PATH", str(Path(self.tmp.name) / "test.db")),
            patch.object(orders, "order_locks", {}),
            patch.object(orders, "order_create_lock", asyncio.Lock()),
            patch.object(catalogue, "catalogue_lock", asyncio.Lock()),
            patch.object(queues, "outbox_lock", asyncio.Lock()),
            patch.object(queues, "webhook_lock", asyncio.Lock()),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        util.init_db()
        self.raw = {
            "id": "11111111-1111-4111-8111-111111111111",
            "sku": "CN-10",
            "name": "China 10GB 30Days",
            "destination": "China",
            "coverage": {"codes": ["CN"], "breakout_ip_country_code": "SG"},
            "available": True,
            "data": {"megabytes": 10240, "type": "fixed"},
            "validity_days": 30,
            "price": {"amount": "10.00", "currency": "EUR"},
        }
        catalogue.upsert_plans([self.raw])
        self.plan = presentation.available_plan_rows()[0]
        with util.db_connect() as db:
            db.execute("INSERT INTO bridge_state VALUES (?,?)", ("catalogue_synced_at", util.iso()))
        self.wallet = {"available_balance": Decimal("100"), "currency": "EUR"}

    def order(self, quantity=1, stellar_id=None, attempted=False, callback="https://merchant.test/callback"):
        with util.db_connect() as db:
            cursor = db.execute(
                """INSERT INTO orders
                (order_no,plan_id,quantity,idempotency_key,status,currency,created_at,updated_at,
                 unit_cost,quoted_unit_price,plan_snapshot_json,stellar_order_id,purchase_attempted,callback_url)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "test-" + str(quantity) + str(stellar_id),
                    self.plan["id"],
                    quantity,
                    "original-key-" + str(quantity) + str(stellar_id),
                    "fulfilling" if stellar_id else "creating",
                    "EUR",
                    util.iso(),
                    util.iso(),
                    "10.00",
                    None if stellar_id else "10.00",
                    json.dumps(self.raw),
                    stellar_id,
                    int(attempted),
                    callback,
                ),
            )
            return cursor.lastrowid

    async def test_wallet_failure_does_not_publish_false_zero_stock(self):
        with patch.object(
            wallet_balance,
            "wallet_snapshot",
            AsyncMock(return_value={"available_balance": None, "currency": "", "error": "network failure"}),
        ):
            with self.assertRaises(HTTPException) as caught:
                await api.products()
        self.assertEqual(caught.exception.status_code, 503)

    async def test_slow_wallet_defers_sync_then_recovers(self):
        async def slow():
            await asyncio.sleep(1)
            return self.wallet

        with (
            patch.object(settings, "PRODUCT_WALLET_TIMEOUT_SECONDS", 0.01),
            patch.object(wallet_balance, "wallet_snapshot", slow),
            self.assertRaises(HTTPException) as caught,
        ):
            await catalogue.product_wallet_snapshot()
        self.assertEqual(caught.exception.status_code, 503)
        with patch.object(wallet_balance, "wallet_snapshot", AsyncMock(return_value=self.wallet)):
            result = await api.products()
        self.assertGreater(result["items"][0]["skus"][0]["stock_quantity"], 0)

    async def test_confirmed_zero_balance_deactivates_cached_offers(self):
        with patch.object(
            wallet_balance,
            "wallet_snapshot",
            AsyncMock(return_value={"available_balance": Decimal("0"), "currency": "EUR", "error": None}),
        ):
            self.assertEqual((await api.products())["items"], [])
            result = await api.products(include_inactive=True)
        self.assertFalse(result["items"][0]["is_active"])
        self.assertFalse(result["items"][0]["skus"][0]["is_active"])
        self.assertEqual(result["items"][0]["skus"][0]["stock_quantity"], 0)

    async def test_new_reservation_hides_only_the_unaffordable_sku(self):
        other = dict(self.raw, id="other", sku="other", price={"currency": "EUR", "amount": "2.00"}, validity_days=1)
        catalogue.upsert_plans([self.raw, other], Decimal("10"))
        self.order()
        with patch.object(
            wallet_balance,
            "wallet_snapshot",
            AsyncMock(return_value=dict(self.wallet, available_balance=Decimal("12"))),
        ):
            public = (await api.products())["items"][0]
            sync = (await api.products(include_inactive=True))["items"][0]
        self.assertTrue(public["is_active"])
        self.assertEqual([s["sku_code"] for s in public["skus"]], ["other"])
        self.assertEqual({s["sku_code"]: s["is_active"] for s in sync["skus"]}, {"other": True, "CN-10": False})

    async def test_stale_catalogue_pauses_sales_without_delisting_then_recovers(self):
        with util.db_connect() as db:
            db.execute(
                "UPDATE bridge_state SET value=? WHERE key='catalogue_synced_at'",
                (util.iso(util.now() - timedelta(minutes=6)),),
            )
        with (
            patch.object(settings, "SYNC_INTERVAL_SECONDS", 60),
            patch.object(wallet_balance, "wallet_snapshot", AsyncMock()) as wallet,
        ):
            result = await api.products(include_inactive=True)
            detail = await api.product(settings.PRODUCT_BUNDLE_ID)
            public = await api.products()
            self.assertEqual(catalogue.wallet_capacity_for_plan(self.plan, self.wallet, Decimal(0)), 0)
        wallet.assert_not_awaited()
        self.assertEqual(public["items"], [])
        self.assertEqual(public["total"], 0)
        self.assertEqual(result["total"], 1)
        bundle = result["items"][0]
        self.assertEqual(detail["product"], bundle)
        self.assertTrue(bundle["is_active"])
        sku = bundle["skus"][0]
        self.assertFalse(sku["is_active"])
        self.assertEqual(sku["stock_quantity"], 0)
        self.assertEqual(sku["stock_status"], "out_of_stock")

        with (
            patch.object(catalogue, "read_plan_pages", AsyncMock(return_value=[self.raw])),
            patch.object(wallet_balance, "wallet_snapshot", AsyncMock(return_value=self.wallet)),
        ):
            await catalogue.fetch_catalogue()
            recovered = (await api.products(include_inactive=True))["items"][0]
            self.assertEqual((await api.products())["items"], [recovered])
        self.assertTrue(recovered["is_active"])
        self.assertEqual(recovered["id"], bundle["id"])
        self.assertEqual(recovered["skus"][0]["id"], sku["id"])
        self.assertTrue(recovered["skus"][0]["is_active"])
        self.assertGreater(recovered["skus"][0]["stock_quantity"], 0)

    async def test_stale_catalogue_does_not_relist_retired_plans(self):
        catalogue.upsert_plans([])
        with patch.object(catalogue, "catalogue_is_fresh", return_value=False):
            bundle = (await api.products(include_inactive=True))["items"][0]
        self.assertFalse(bundle["is_active"])
        self.assertFalse(bundle["skus"][0]["is_active"])

    async def test_read_retries_transport_failure_but_purchase_does_not(self):
        request = httpx.Request("GET", "https://stellar.test/plans")
        success = httpx.Response(200, json={"data": []}, request=request)
        client = stellar_client.StellarClient()
        try:
            with (
                patch.object(
                    client.client, "request", AsyncMock(side_effect=[httpx.ReadTimeout("slow"), success])
                ) as send,
                patch.object(stellar_client.asyncio, "sleep", AsyncMock()),
            ):
                self.assertEqual(await client.request("GET", "/plans"), {"data": []})
                self.assertEqual(send.await_count, 2)
            with patch.object(client.client, "request", AsyncMock(side_effect=httpx.ReadTimeout("slow"))) as send:
                with self.assertRaises(stellar_client.StellarError):
                    await client.request("POST", "/orders", payload={})
                self.assertEqual(send.await_count, 1)
        finally:
            await client.close()

    async def test_failed_order_is_never_repurchased_even_when_forced(self):
        order_id = self.order()
        queues.update_order(order_id, status="failed")
        with patch.object(stellar_client.stellar, "create_order", AsyncMock()) as create:
            result = await orders.refresh_order(order_id, force=True)
        self.assertEqual(result["status"], "failed")
        create.assert_not_awaited()

    async def test_purchase_rejects_loss_of_macao_even_when_new_coverage_is_eligible(self):
        original = dict(
            self.raw,
            destination="China (mainland HK Macao)",
            coverage={"codes": ["CN", "HK", "MO"], "breakout_ip_country_code": "SG"},
        )
        catalogue.upsert_plans([original])
        plan = store.get_plan(self.plan["id"])
        order_id = orders.create_local_order(plan, 1, "coverage", "", quoted_unit_price="10.00")
        revised = dict(original, coverage={"codes": ["CN", "HK"], "breakout_ip_country_code": "SG"})
        with (
            patch.object(stellar_client.stellar, "get_plan", AsyncMock(return_value={"data": revised})),
            patch.object(stellar_client.stellar, "create_order", AsyncMock()) as create,
        ):
            result = await orders.refresh_order(order_id)
        self.assertEqual(result["status"], "failed")
        create.assert_not_awaited()

    async def test_price_increase_never_purchases(self):
        order_id = self.order()
        raw = dict(self.raw, price={"amount": "11.00", "currency": "EUR"})
        with (
            patch.object(stellar_client.stellar, "get_plan", AsyncMock(return_value={"data": raw})),
            patch.object(stellar_client.stellar, "create_order", AsyncMock()) as create,
        ):
            result = await orders.refresh_order(order_id, force=True)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["purchase_attempted"], 0)
        create.assert_not_awaited()

    async def test_purchase_checks_balance_with_current_price(self):
        order_id = self.order(quantity=2)
        with (
            patch.object(stellar_client.stellar, "get_plan", AsyncMock(return_value={"data": self.raw})),
            patch.object(
                wallet_balance,
                "wallet_snapshot",
                AsyncMock(return_value={"available_balance": Decimal("15"), "currency": "EUR"}),
            ),
            patch.object(stellar_client.stellar, "create_order", AsyncMock()) as create,
        ):
            result = await orders.refresh_order(order_id, force=True)
        self.assertEqual(result["status"], "failed")
        create.assert_not_awaited()

    async def test_transient_409_reuses_frozen_request_without_revalidation(self):
        order_id = self.order()
        conflict = stellar_client.StellarError(409, "Processing", {"error": {"code": "idempotency_in_progress"}})
        with (
            patch.object(stellar_client.stellar, "get_plan", AsyncMock(return_value={"data": self.raw})) as get_plan,
            patch.object(wallet_balance, "wallet_snapshot", AsyncMock(return_value=self.wallet)),
            patch.object(
                stellar_client.stellar,
                "create_order",
                AsyncMock(side_effect=[conflict, {"data": {"id": "upstream", "total": "10.00"}}]),
            ) as create,
            patch.object(
                stellar_client.stellar, "get_order", AsyncMock(return_value={"data": {"status": "processing"}})
            ),
        ):
            first = await orders.refresh_order(order_id, force=True)
            self.assertEqual(first["status"], "creating")
            self.assertTrue(first["purchase_attempted"])
            # A changed catalogue must not alter recovery of the original request.
            second = await orders.refresh_order(order_id, force=True)
        self.assertEqual(second["stellar_order_id"], "upstream")
        self.assertEqual(get_plan.await_count, 1)
        self.assertEqual(create.await_args_list[0], create.await_args_list[1])

    async def test_permanent_idempotency_conflict_is_not_retried(self):
        order_id = self.order(attempted=True)
        conflict = stellar_client.StellarError(409, "Different request", {"error": {"code": "idempotency_conflict"}})
        with patch.object(stellar_client.stellar, "create_order", AsyncMock(side_effect=conflict)) as create:
            result = await orders.refresh_order(order_id, force=True)
            await orders.refresh_order(order_id)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(create.await_count, 1)

    async def test_cancel_unsubmitted_order_does_not_purchase(self):
        order_id = self.order()
        with (
            patch.object(stellar_client.stellar, "create_order", AsyncMock()) as create,
            patch.object(stellar_client.stellar, "get_order", AsyncMock()) as get,
        ):
            response = await api.cancel_upstream_order(order_id)
            await orders.refresh_order(order_id, force=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(store.get_order(order_id)["status"], "canceled")
        create.assert_not_awaited()
        get.assert_not_awaited()

    async def test_cancel_uncertain_purchase_requires_reconciliation_not_new_purchase(self):
        order_id = self.order(attempted=True)
        with patch.object(stellar_client.stellar, "create_order", AsyncMock()) as create:
            response = await api.cancel_upstream_order(order_id)
            await orders.refresh_order(order_id, force=True)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(store.get_order(order_id)["status"], "manual_review")
        create.assert_not_awaited()

    async def test_partial_cancel_saves_refunds_and_skips_confirmed_units(self):
        order_id = self.order(quantity=2, stellar_id="upstream", attempted=True)
        detail = {
            "data": {
                "esims": [
                    {"sim_id": "0123456789012345", "status": "fulfilled"},
                    {"sim_id": "1234567890123456", "status": "fulfilled"},
                ]
            }
        }
        success = {
            "data": {"provider_cancelled": True, "refunded": True, "refund_amount_cents": 1000, "currency": "EUR"}
        }
        with (
            patch.object(stellar_client.stellar, "get_order", AsyncMock(return_value=detail)),
            patch.object(
                stellar_client.stellar,
                "cancel_esim",
                AsyncMock(side_effect=[success, stellar_client.StellarError(503, "Pending"), success]),
            ) as cancel,
        ):
            first = await api.cancel_upstream_order(order_id)
            self.assertEqual(first.status_code, 503)
            self.assertEqual(store.get_order(order_id)["refunded_amount"], "10.00")
            self.assertEqual(first.headers["Retry-After"], "60")
            early = await api.cancel_upstream_order(order_id)
            self.assertEqual(early.status_code, 503)
            queues.update_order(order_id, next_poll_at=util.iso())
            second = await api.cancel_upstream_order(order_id)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(store.get_order(order_id)["refunded_amount"], "20.00")
        self.assertEqual(
            [c.args[0] for c in cancel.await_args_list], ["0123456789012345", "1234567890123456", "1234567890123456"]
        )

    async def test_503_already_refunded_response_is_recorded_once(self):
        order_id = self.order(stellar_id="upstream", attempted=True)
        detail = {"data": {"esims": [{"sim_id": "0123456789012345", "status": "fulfilled"}]}}
        error = stellar_client.StellarError(
            503,
            "VPN pending",
            {"data": {"provider_cancelled": True, "refunded": True, "refund_amount_cents": 1000, "currency": "EUR"}},
        )
        with (
            patch.object(stellar_client.stellar, "get_order", AsyncMock(return_value=detail)),
            patch.object(stellar_client.stellar, "cancel_esim", AsyncMock(side_effect=error)) as cancel,
        ):
            response = await api.cancel_upstream_order(order_id)
            again = await api.cancel_upstream_order(order_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(store.get_order(order_id)["refunded_amount"], "10.00")
        self.assertEqual(cancel.await_count, 1)

    async def test_order_transition_and_callback_survive_restart_and_retry(self):
        order_id = self.order(stellar_id="upstream")
        # The status transition and its notification commit in one transaction.
        queues.update_order(order_id, status="delivered", fulfillment_json=json.dumps({"payload": "delivery"}))
        util.init_db()  # Queue survives startup/migration.
        with util.db_connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM callback_outbox").fetchone()[0], 1)
        # Re-applying the same status must not queue a second notification.
        queues.update_order(order_id, status="delivered", fulfillment_json=json.dumps({"payload": "delivery"}))
        with util.db_connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM callback_outbox").fetchone()[0], 1)
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(503 if len(calls) == 1 else 200)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch.object(queues.httpx, "AsyncClient", return_value=client):
            await queues.process_callback_outbox()
        with util.db_connect() as db:
            row = db.execute("SELECT * FROM callback_outbox").fetchone()
            self.assertIsNone(row["delivered_at"])
            self.assertEqual(row["attempts"], 1)
            db.execute("UPDATE callback_outbox SET next_attempt_at=?", (util.iso(),))
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch.object(queues.httpx, "AsyncClient", return_value=client):
            await queues.process_callback_outbox()
        with util.db_connect() as db:
            self.assertIsNotNone(db.execute("SELECT delivered_at FROM callback_outbox").fetchone()[0])
        self.assertEqual(json.loads(calls[-1].content)["fulfillment"]["payload"], "delivery")

    async def test_vpn_failure_can_deliver_complete_esim_without_waiting_for_vpn(self):
        order_id = self.order(stellar_id="upstream")
        detail = {
            "data": {
                "status": "vpn_failed",
                "quantity": 1,
                "esims": [{"sim_id": "0123456789012345", "status": "fulfilled"}],
            }
        }
        esim = {"data": {"customer_link": "https://delivery.test/esim"}}
        with (
            patch.object(stellar_client.stellar, "get_order", AsyncMock(return_value=detail)),
            patch.object(stellar_client.stellar, "get_esim", AsyncMock(return_value=esim)),
        ):
            result = await orders.refresh_order(order_id, force=True)
        self.assertEqual(result["status"], "delivered")
        self.assertIn("https://delivery.test/esim", result["fulfillment_json"])

    async def test_partial_or_empty_delivery_is_not_marked_delivered(self):
        complete_one = {"quantity": 2, "esims": [{"status": "fulfilled", "customer_link": "https://delivery.test/one"}]}
        self.assertIsNone(presentation.fulfillment_from_stellar(complete_one, 2))
        self.assertIsNone(presentation.fulfillment_from_stellar({"quantity": 1, "esims": [{"status": "fulfilled"}]}, 1))

    async def test_confirmed_purchases_do_not_reserve_wallet_balance_twice(self):
        self.order(quantity=1)
        self.order(quantity=2, stellar_id="already-charged")
        self.assertEqual(catalogue.reserved_wholesale_cost(), Decimal("10.00"))

    async def test_price_change_promotes_number_31_after_paginated_mainland_sync(self):
        plans = [
            dict(
                self.raw,
                id=f"00000000-0000-4000-8000-{i:012d}",
                sku=f"CN-{i}",
                validity_days=i,
                destination="China mainland" if i % 2 else "China",
                price={"amount": f"{i}.00", "currency": "EUR"},
            )
            for i in range(1, 32)
        ]
        plans[30].update(
            destination="China (mainland HK Macao)",
            coverage={"codes": ["CN", "MO", "HK"], "breakout_ip_country_code": "SG"},
        )
        pages = [
            {"data": batch, "meta": {"current_page": i, "last_page": 2, "total": len(plans)}}
            for i, batch in enumerate([plans[10:], plans[:10]], 1)
        ]

        def selected_codes():
            return [row["sku_code"] for row in presentation.available_plan_rows() if row["available"]]

        promoted = dict(plans[-1], price={"amount": "0.50", "currency": "EUR"})
        with (
            patch.object(settings, "TOP_PLAN_LIMIT", 30),
            patch.object(settings, "STELLAR_PAGINATION_DELAY_SECONDS", 0),
            patch.object(wallet_balance, "wallet_snapshot", AsyncMock(return_value=self.wallet)),
            patch.object(stellar_client.stellar, "list_plans", AsyncMock(side_effect=pages)),
            patch.object(stellar_client.stellar, "plans_by_ids", AsyncMock(return_value=[promoted])),
        ):
            await catalogue.fetch_catalogue()
            self.assertEqual(selected_codes(), [f"CN-{i}" for i in range(1, 31)])
            await catalogue.reconcile_catalogue_event({"data": {"plan_ids": [promoted["id"]]}}, util.iso())
            self.assertEqual(selected_codes(), ["CN-31"] + [f"CN-{i}" for i in range(1, 30)])
            bundle = (await api.products(include_inactive=True))["items"][0]
            retired = next(sku for sku in bundle["skus"] if sku["sku_code"] == "CN-30")
            self.assertFalse(retired["is_active"])
            self.assertEqual(retired["stock_quantity"], 0)

    async def test_delta_only_deactivates_requested_missing_ids_and_reranks_cached_plans(self):
        second = dict(
            self.raw,
            id="22222222-2222-4222-8222-222222222222",
            name="China 3GB 1Days",
            sku="CN-3",
            data={"megabytes": 3072, "type": "fixed"},
            validity_days=1,
            price={"amount": "1.00", "currency": "EUR"},
        )
        catalogue.upsert_plans([self.raw, second])
        with (
            patch.object(stellar_client.stellar, "plans_by_ids", AsyncMock(return_value=[])) as fetch,
            patch.object(wallet_balance, "wallet_snapshot", AsyncMock(return_value=self.wallet)),
        ):
            await catalogue.reconcile_catalogue_event({"data": {"plan_ids": [self.raw["id"]]}}, util.iso())
        self.assertEqual(
            {r["stellar_plan_id"] for r in presentation.available_plan_rows() if r["available"]}, {second["id"]}
        )
        self.assertTrue(catalogue.catalogue_is_fresh())
        fetch.assert_awaited_once_with([self.raw["id"]])

    async def test_delta_retires_plan_that_switches_to_hk_exit(self):
        changed = dict(self.raw, coverage={"codes": ["CN"], "breakout_ip_country_code": "HK"})
        with (
            patch.object(stellar_client.stellar, "plans_by_ids", AsyncMock(return_value=[changed])),
            patch.object(wallet_balance, "wallet_snapshot", AsyncMock(return_value=self.wallet)),
        ):
            await catalogue.reconcile_catalogue_event({"data": {"plan_ids": [changed["id"]]}}, util.iso())
            bundle = (await api.products(include_inactive=True))["items"][0]
        self.assertFalse(bundle["is_active"])
        self.assertFalse(bundle["skus"][0]["is_active"])
        self.assertEqual(bundle["skus"][0]["stock_quantity"], 0)
        self.assertEqual(store.get_plan(self.plan["id"])["upstream_active"], 1)

    async def test_cached_hk_exit_is_retired_before_first_sync(self):
        hk = dict(self.raw, id="old", sku="old", coverage={"codes": ["CN"], "breakout_ip_country_code": "HK"})
        catalogue.upsert_plans([self.raw, hk])
        with util.db_connect() as db:
            db.execute("UPDATE plans SET available = 1, published = 1 WHERE stellar_plan_id = 'old'")
        catalogue.deactivate_cached_hk_plans()
        active, retired = presentation.available_plan_rows()
        self.assertEqual((active["sku_code"], active["available"]), ("CN-10", 1))
        self.assertEqual((retired["sku_code"], retired["available"], retired["upstream_active"]), ("old", 0, 1))

    async def test_failed_delta_does_not_remove_products(self):
        with patch.object(
            stellar_client.stellar, "plans_by_ids", AsyncMock(side_effect=stellar_client.StellarError(429, "Limited"))
        ):
            with self.assertRaises(stellar_client.StellarError):
                await catalogue.reconcile_catalogue_event({"data": {"plan_ids": [self.raw["id"]]}}, util.iso())
        self.assertEqual(presentation.available_plan_rows()[0]["available"], 1)

    async def test_full_scan_missing_plan_is_not_resurrected_by_unrelated_delta(self):
        other = dict(self.raw, id="22222222-2222-4222-8222-222222222222", sku="CN-OTHER")
        catalogue.upsert_plans([other])
        with (
            patch.object(stellar_client.stellar, "plans_by_ids", AsyncMock(return_value=[other])),
            patch.object(wallet_balance, "wallet_snapshot", AsyncMock(return_value=self.wallet)),
        ):
            await catalogue.reconcile_catalogue_event({"data": {"plan_ids": [other["id"]]}}, util.iso())
        self.assertEqual(store.get_plan(self.plan["id"])["upstream_active"], 0)
        self.assertEqual(store.get_plan(self.plan["id"])["available"], 0)

    async def test_ids_query_has_no_country_or_destination_filters_and_requires_complete_pages(self):
        client = stellar_client.StellarClient()
        try:
            with patch.object(
                client, "request", AsyncMock(return_value={"data": [], "meta": {"last_page": 1}})
            ) as request:
                self.assertEqual(await client.plans_by_ids([self.raw["id"]]), [])
                params = request.await_args.kwargs["params"]
                self.assertIn(("ids[]", self.raw["id"]), params)
                self.assertNotIn("country_code", dict(params))
                self.assertNotIn("destination", dict(params))
            with patch.object(client, "request", AsyncMock(return_value={"data": []})):
                with self.assertRaises(ValueError):
                    await client.plans_by_ids([self.raw["id"]])
        finally:
            await client.close()

    async def test_webhook_queue_survives_restart_and_duplicate_envelopes(self):
        event = {"id": "event-1", "type": "catalogue.updated", "data": {"plan_ids": [self.raw["id"]]}}

        class Request:
            headers = {"Stellar-Signature": "verified"}

            async def body(self):
                return json.dumps(event).encode()

        with (
            patch.object(settings, "STELLAR_WEBHOOK_SECRET", "test"),
            patch.object(api, "verify_stellar_signature", return_value=True),
        ):
            first = await api.stellar_webhook(Request())
            duplicate = await api.stellar_webhook(Request())
        self.assertFalse(first["duplicate"])
        self.assertTrue(duplicate["duplicate"])
        util.init_db()
        with (
            patch.object(stellar_client.stellar, "plans_by_ids", AsyncMock(return_value=[self.raw])),
            patch.object(wallet_balance, "wallet_snapshot", AsyncMock(return_value=self.wallet)),
        ):
            await queues.process_webhook_events()
        with util.db_connect() as db:
            self.assertIsNotNone(db.execute("SELECT processed_at FROM webhook_events").fetchone()[0])

    async def test_daily_price_allowance_terms_and_purchase_follow_default_days(self):
        daily = dict(
            self.raw,
            data={"type": "daily", "megabytes": None, "label": "Unlimited"},
            duration={"configurable": True, "minimum_days": 1, "default_days": 3, "maximum_days": 365},
            price={"amount": "2.00", "currency": "EUR"},
            fair_use={"high_speed_data_gb_per_day": 2, "reduced_speed_mbps": 0.5},
            vpn={"included": True, "validity_days": 8},
        )
        self.assertEqual(catalogue.product_price(daily), "6.00")
        self.assertEqual(catalogue.plan_price_per_gb(daily), Decimal("1"))
        catalogue.upsert_plans([daily])
        plan = store.get_plan(self.plan["id"])
        sku = presentation.product_bundle([plan], self.wallet)["skus"][0]
        self.assertEqual(sku["stock_quantity"], 16)
        self.assertIn("每日高速 2GB", sku["spec_values"]["zh-CN"])
        self.assertIn("0.5 Mbps", sku["spec_values"]["zh-CN"])
        self.assertIn("VPN 8天", sku["spec_values"]["zh-CN"])
        local_id = orders.create_local_order(plan, 2, "daily", "", quoted_unit_price="6.00")
        with (
            patch.object(stellar_client.stellar, "get_plan", AsyncMock(return_value={"data": daily})),
            patch.object(wallet_balance, "wallet_snapshot", AsyncMock(return_value=self.wallet)),
            patch.object(
                stellar_client.stellar, "create_order", AsyncMock(return_value={"data": {"id": "up", "total": "12.00"}})
            ) as create,
            patch.object(
                stellar_client.stellar, "get_order", AsyncMock(return_value={"data": {"status": "processing"}})
            ),
        ):
            await orders.refresh_order(local_id)
        create.assert_awaited_once_with(daily["id"], 2, 3, "dujiao-daily")
        self.assertEqual(catalogue.product_price(dict(daily, price=dict(daily["price"], billing_unit="day"))), "6.00")
        self.assertEqual(
            catalogue.best_mainland_plan_ids([dict(daily, duration={"configurable": True, "default_days": 366})]), set()
        )

    async def test_changed_fair_use_is_not_purchased(self):
        daily = dict(self.raw, fair_use={"high_speed_data_gb_per_day": 2, "reduced_speed_mbps": None})
        catalogue.upsert_plans([daily])
        local_id = orders.create_local_order(store.get_plan(self.plan["id"]), 1, "terms", "", quoted_unit_price="10.00")
        changed = dict(daily, fair_use={"high_speed_data_gb_per_day": 1, "reduced_speed_mbps": None})
        with (
            patch.object(stellar_client.stellar, "get_plan", AsyncMock(return_value={"data": changed})),
            patch.object(stellar_client.stellar, "create_order", AsyncMock()) as create,
        ):
            result = await orders.refresh_order(local_id)
        self.assertEqual(result["status"], "failed")
        create.assert_not_awaited()

    async def test_wallet_cents_and_inconsistent_snapshot(self):
        with (
            patch.object(wallet_balance, "wallet_cache", {}),
            patch.object(
                stellar_client.stellar,
                "wallet",
                AsyncMock(
                    side_effect=[
                        {"data": {"currency": "EUR", "available_balance_cents": 123}},
                        {"data": {"currency": "EUR", "available_balance_cents": 123, "available_balance": "9.99"}},
                        {"data": {"currency": "EUR"}},
                    ]
                ),
            ),
        ):
            self.assertEqual((await wallet_balance.wallet_snapshot(force=True))["available_balance"], Decimal("1.23"))
            for _ in range(2):
                self.assertIsNone((await wallet_balance.wallet_snapshot(force=True))["available_balance"])

    async def test_catalogue_batches_survive_restart_and_missing_batch_triggers_full_scan(self):
        data = {"sync_id": "sync", "plan_ids": [self.raw["id"]], "batch": {"index": 2, "total": 2}}
        old = util.iso(util.now() - timedelta(seconds=120))
        with (
            patch.object(settings, "SYNC_INTERVAL_SECONDS", 3600),
            patch.object(catalogue, "catalogue_last_attempt", catalogue.time.monotonic() - 120),
            patch.object(stellar_client.stellar, "plans_by_ids", AsyncMock(return_value=[self.raw])),
            patch.object(
                stellar_client.stellar,
                "list_plans",
                AsyncMock(return_value={"data": [self.raw], "meta": {"last_page": 1}}),
            ) as full,
            patch.object(wallet_balance, "wallet_snapshot", AsyncMock(return_value=self.wallet)),
        ):
            for _ in range(2):
                await catalogue.reconcile_catalogue_event({"data": data}, old)
            util.init_db()
            self.assertEqual(catalogue.incomplete_sync_count(), 1)
            await catalogue.sync_catalogue()
            full.assert_awaited_once()
            self.assertEqual(catalogue.incomplete_sync_count(), 0)

    async def test_out_of_order_catalogue_batches_do_not_use_deactivation_hints(self):
        data = {"sync_id": "sync", "plan_ids": [self.raw["id"]], "deactivated_plan_ids": [self.raw["id"]]}
        old = util.iso(util.now() - timedelta(seconds=120))
        with (
            patch.object(stellar_client.stellar, "plans_by_ids", AsyncMock(return_value=[self.raw])),
            patch.object(wallet_balance, "wallet_snapshot", AsyncMock(return_value=self.wallet)),
        ):
            for index in (2, 1):
                await catalogue.reconcile_catalogue_event({"data": dict(data, batch={"index": index, "total": 2})}, old)
        self.assertEqual(catalogue.incomplete_sync_count(), 0)
        self.assertTrue(store.get_plan(self.plan["id"])["available"])

    async def test_incomplete_or_duplicate_catalogue_pages_never_delist_a_plan(self):
        other = dict(self.raw, id="22222222-2222-4222-8222-222222222222")
        event = {"data": {"plan_ids": [self.raw["id"], other["id"]]}}
        for response in (
            {"data": [], "meta": {"last_page": 1, "total": 1}},
            {"data": [], "meta": {"last_page": 1}, "links": {"next": "page-2"}},
            {"data": [other, other], "meta": {"last_page": 1}},
            {"data": [other], "meta": {"last_page": 1, "current_page": 2}},
            {"data": [other], "meta": {}},
        ):
            with (
                patch.object(stellar_client.stellar, "request", AsyncMock(return_value=response)),
                patch.object(wallet_balance, "wallet_snapshot", AsyncMock(return_value=self.wallet)) as wallet,
                self.assertRaises(ValueError),
            ):
                await catalogue.reconcile_catalogue_event(event, util.iso())
            wallet.assert_not_awaited()
            self.assertTrue(store.get_plan(self.plan["id"])["available"])

    async def test_batch_query_follows_all_pages_without_filters(self):
        other = dict(self.raw, id="22222222-2222-4222-8222-222222222222")
        ids = [self.raw["id"], other["id"]]
        pages = [
            {"data": [p], "meta": {"last_page": 2, "total": 2, "current_page": n}}
            for n, p in enumerate([other, self.raw], 1)
        ]
        with patch.object(stellar_client.stellar, "request", AsyncMock(side_effect=pages)) as request:
            result = await stellar_client.stellar.plans_by_ids(ids)
        self.assertEqual(result, [other, self.raw])
        expected = [("ids[]", i) for i in ids] + [("per_page", "100")]
        self.assertEqual(request.await_args_list[0].kwargs["params"], expected)
        self.assertEqual(request.await_args_list[1].kwargs["params"], expected + [("page", "2")])

    async def test_duplicate_or_invalid_sim_ids_block_delivery_and_cancel(self):
        order_id = self.order(quantity=2, stellar_id="up")
        esim = {"sim_id": "0123456789012345", "status": "fulfilled", "customer_link": "https://delivery.test/one"}
        for bad_id in ("0123456789012345", "******123456", "", "12345678901234567"):
            detail = {"data": {"status": "fulfilled", "esims": [esim, dict(esim, sim_id=bad_id)]}}
            self.assertIsNone(presentation.fulfillment_from_stellar(detail["data"], 2))
        with (
            patch.object(stellar_client.stellar, "get_order", AsyncMock(return_value=detail)),
            patch.object(stellar_client.stellar, "cancel_esim", AsyncMock()) as cancel,
        ):
            result = await orders.refresh_order(order_id)
            self.assertEqual(result["status"], "manual_review")
            self.assertEqual((await api.cancel_upstream_order(order_id)).status_code, 503)
            cancel.assert_not_awaited()

    async def test_stellar_refunded_order_records_original_charge(self):
        order_id = self.order(stellar_id="up")
        with patch.object(
            stellar_client.stellar,
            "get_order",
            AsyncMock(return_value={"data": {"order_status": "refunded", "total": "10.00"}}),
        ):
            result = await orders.refresh_order(order_id)
        self.assertEqual(result["status"], "canceled")
        self.assertEqual(result["refunded_amount"], "10.00")
        self.assertIsNone(result["next_poll_at"])

    async def test_cancel_retry_after_and_topup_credits_are_separate(self):
        order_id = self.order(stellar_id="up")
        sim = "0123456789012345"
        detail = {"data": {"esims": [{"sim_id": sim, "status": "fulfilled"}]}}
        partial = {
            "sim_id": sim,
            "currency": "EUR",
            "provider_cancelled": True,
            "refunded": False,
            "refund_amount_cents": 0,
        }
        final = dict(
            partial, refunded=True, refund_amount_cents=51, vpn_adjustment_pending=True, topup_refund_amount_cents=92
        )
        responses = [
            httpx.Response(
                503,
                headers={"Retry-After": "92"},
                json={"data": partial, "error": {"code": "cancellation_temporarily_unavailable"}},
            ),
            httpx.Response(200, json={"data": final}),
        ]
        with (
            patch.object(stellar_client.stellar, "get_order", AsyncMock(return_value=detail)),
            patch.object(stellar_client.stellar.client, "request", AsyncMock(side_effect=responses)) as send,
        ):
            first = await api.cancel_upstream_order(order_id)
            self.assertEqual(first.headers["Retry-After"], "92")
            self.assertEqual(json.loads(first.body)["refunded_amount"], "0.00")
            await orders.refresh_order(order_id, force=True)
            self.assertEqual(send.await_count, 1)
            queues.update_order(order_id, next_poll_at=util.iso())
            detail["data"]["esims"][0]["status"] = "cancelled"
            result = await orders.refresh_order(order_id)
        self.assertEqual(result["status"], "canceled")
        self.assertEqual(result["refunded_amount"], "0.51")
        self.assertTrue(json.loads(result["cancel_results_json"])[sim]["vpn_adjustment_pending"])
        self.assertEqual(send.await_args_list[0], send.await_args_list[1])


if __name__ == "__main__":
    unittest.main()
