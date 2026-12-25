import json
import runpy
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app import api, catalogue, orders, quotes, settings, stellar_client, store, util, wallet_balance

OPS = Path(__file__).parents[1] / "ops/order-quotes"
TRIGGER = (OPS / "install.sql").read_text()
install = runpy.run_path(str(OPS / "install.py"))["install"]


class CheckoutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name)
        self.shop = path / "dujiao.db"
        self.enterContext(patch.object(settings, "DB_PATH", str(path / "bridge.db")))
        self.enterContext(patch.object(settings, "DUJIAO_QUOTE_DB_PATH", str(self.shop)))
        util.init_db()
        self.raw = {
            "id": "a",
            "sku": "CN10",
            "destination": "China",
            "coverage": {"codes": ["CN"], "breakout_ip_country_code": "SG"},
            "data": {"megabytes": 10240},
            "validity_days": 30,
            "available": True,
            "price": {"currency": "EUR", "amount": "8.57"},
        }
        catalogue.upsert_plans([self.raw])
        with util.db_connect() as db:
            db.execute("INSERT INTO bridge_state VALUES ('catalogue_synced_at',?)", (util.iso(),))
        self.db = sqlite3.connect(self.shop)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE orders(id INTEGER PRIMARY KEY,order_no TEXT,deleted_at TEXT);
            CREATE TABLE order_items(id INTEGER PRIMARY KEY,order_id INTEGER,product_id INTEGER,sku_id INTEGER,quantity INTEGER,cost_price NUMERIC,deleted_at TEXT);
            CREATE TABLE sku_mappings(local_sku_id INTEGER,product_mapping_id INTEGER,upstream_sku_id INTEGER,upstream_price NUMERIC,deleted_at TEXT);
            CREATE TABLE product_mappings(id INTEGER,local_product_id INTEGER,connection_id INTEGER,upstream_product_id INTEGER,is_active INTEGER,deleted_at TEXT);
            CREATE TABLE site_connections(id INTEGER,exchange_rate NUMERIC,deleted_at TEXT);
            INSERT INTO site_connections VALUES(5,1.15,NULL);
            INSERT INTO product_mappings VALUES(2,107,5,900000001,1,NULL);
            INSERT INTO sku_mappings VALUES(22,2,1,8.57,NULL);
            INSERT INTO orders VALUES(42,'shop-42',NULL);
        """)
        self.db.executescript(TRIGGER)
        self.db.executescript(TRIGGER)
        self.insert = "INSERT INTO order_items VALUES(123,42,107,22,2,9.86,NULL)"
        self.db.execute(self.insert)
        self.db.commit()
        self.wallet = self.enterContext(
            patch.object(
                wallet_balance,
                "wallet_snapshot",
                AsyncMock(return_value={"currency": "EUR", "available_balance": Decimal(100)}),
            )
        )
        self.enterContext(patch.object(stellar_client.stellar, "get_plan", AsyncMock(return_value={"data": self.raw})))
        self.create = self.enterContext(
            patch.object(
                stellar_client.stellar,
                "create_order",
                AsyncMock(return_value={"data": {"id": "up", "total": "17.14", "currency": "EUR"}}),
            )
        )
        self.read = self.enterContext(
            patch.object(
                stellar_client.stellar, "get_order", AsyncMock(return_value={"data": {"status": "processing"}})
            )
        )

    async def buy(self, **fields):
        payload = {"downstream_order_no": "shop-42", "sku_id": 1, "quantity": 2}
        payload.update(fields)
        request = AsyncMock()
        request.json.return_value = payload
        return await api.create_order(request)

    def test_container_install_backup_and_restart(self):
        self.db.execute("DROP TRIGGER stellar_capture_order_quote")
        with self.assertRaises(RuntimeError):
            quotes.verify_source()
        backup = install(self.shop, self.shop.parent)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        before = sqlite3.connect(backup)
        self.addCleanup(before.close)
        self.assertEqual(before.execute("SELECT count(*) FROM order_items").fetchone()[0], 1)
        self.assertFalse(before.execute("SELECT 1 FROM sqlite_master WHERE type='trigger'").fetchone())
        quotes.verify_source()
        self.assertIsNone(install(self.shop, self.shop.parent))
        self.assertEqual(quotes.checkout_price("shop-42", 1, 2, None), "8.57")

    def test_container_install_schema_failure_rolls_back(self):
        self.db.execute("DROP TRIGGER stellar_capture_order_quote")
        self.db.execute("DROP TABLE site_connections")
        with self.assertRaises(sqlite3.OperationalError):
            install(self.shop, self.shop.parent)
        self.assertFalse(self.db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger'").fetchone())
        missing = self.shop.parent / "missing.db"
        with self.assertRaises(FileNotFoundError):
            install(missing, self.shop.parent)
        self.assertFalse(missing.exists())

    async def test_order_quote_survives_sync_and_exchange_rate_change(self):
        self.db.execute("UPDATE sku_mappings SET upstream_price=9")
        self.db.execute("UPDATE site_connections SET exchange_rate=1.01")
        self.db.commit()
        catalogue.upsert_plans([dict(self.raw, price={"currency": "EUR", "amount": "9.00"})])
        self.assertEqual(quotes.checkout_price("shop-42", 1, 2, None), "8.57")
        with self.assertRaises(HTTPException) as err:
            await self.buy()
        self.assertEqual(err.exception.status_code, 409)
        self.wallet.assert_not_awaited()
        self.create.assert_not_awaited()

    async def test_trigger_rolls_back_and_does_not_record_stale_cost(self):
        self.db.execute("INSERT INTO order_items VALUES(124,42,107,22,2,9.86,NULL)")
        self.assertEqual(self.db.execute("SELECT count(*) FROM stellar_order_quotes").fetchone()[0], 2)
        self.db.rollback()
        self.db.execute("INSERT INTO order_items VALUES(125,42,107,22,2,6.90,NULL)")
        self.assertEqual(self.db.execute("SELECT count(*) FROM stellar_order_quotes").fetchone()[0], 1)

    def test_trigger_rounds_half_cent_up_at_checkout(self):
        self.db.execute("UPDATE sku_mappings SET upstream_price=4.70")
        self.db.execute("INSERT INTO order_items VALUES(124,42,107,22,2,5.41,NULL)")
        self.db.execute("INSERT INTO order_items VALUES(125,42,107,22,2,5.40,NULL)")
        self.assertEqual(
            self.db.execute("SELECT item_id,unit_eur FROM stellar_order_quotes WHERE item_id>123").fetchall(),
            [(124, "4.70")],
        )

    async def test_missing_mismatched_or_unreadable_quote_fails_closed(self):
        for fields in (
            {"quantity": 1},
            {"downstream_order_no": "wrong"},
            {"quoted_unit_price": "20.00", "quote_currency": "EUR"},
        ):
            with self.assertRaises(HTTPException) as err:
                await self.buy(**fields)
            self.assertEqual(err.exception.status_code, 409)
        with (
            patch.object(settings, "DUJIAO_QUOTE_DB_PATH", str(self.shop) + ".missing"),
            self.assertRaises(HTTPException) as err,
        ):
            await self.buy(quoted_unit_price="8.57", quote_currency="EUR")
        self.assertEqual(err.exception.status_code, 503)
        self.create.assert_not_awaited()

    async def test_dropped_trigger_pauses_purchases_and_shows_in_status(self):
        self.assertTrue((await api.status())["orders"]["quote_trigger_installed"])
        self.db.execute("DROP TRIGGER stellar_capture_order_quote")
        self.db.commit()
        self.assertFalse((await api.status())["orders"]["quote_trigger_installed"])
        with self.assertLogs("app.quotes", "ERROR"), self.assertRaises(HTTPException) as err:
            await self.buy()
        self.assertEqual(err.exception.status_code, 503)
        self.assertIn("quote-init", err.exception.detail)
        self.create.assert_not_awaited()

    async def test_signed_quote_required_if_no_database(self):
        with patch.object(settings, "DUJIAO_QUOTE_DB_PATH", ""):
            with self.assertRaises(HTTPException):
                await self.buy()
            for price, currency in (
                ("9.90", "USD"),
                ("0", "EUR"),
                ("NaN", "EUR"),
                ("1.111", "EUR"),
                (True, "EUR"),
                ("8.56", "EUR"),
            ):
                with self.assertRaises(HTTPException):
                    await self.buy(quoted_unit_price=price, quote_currency=currency)
            self.create.assert_not_awaited()
            await self.buy(quoted_unit_price="8.70", quote_currency="EUR")
            with self.assertRaises(HTTPException):
                await self.buy(quoted_unit_price="8.71", quote_currency="EUR")
            saved = store.find_order_by_downstream("shop-42")
            self.assertEqual(saved["quoted_unit_price"], "8.70")
            self.assertEqual(saved["unit_cost"], "8.57")
            self.create.assert_awaited_once()

    async def test_price_falls_before_purchase(self):
        self.raw["price"]["amount"] = "8.50"
        self.create.return_value = {"data": {"id": "up", "total_cents": 1700}}
        result = json.loads((await self.buy()).body)
        self.assertEqual(result["amount"], "17.00")
        self.assertEqual(result["status"], "paid")
        self.assertEqual(store.get_order(result["order_id"])["quoted_unit_price"], "8.57")

    async def test_unaffordable_offer_is_unavailable_after_sync(self):
        catalogue.upsert_plans([self.raw], Decimal("8.56"))
        self.assertFalse(store.get_plan(1)["available"])
        response = await self.buy()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.body)["error_code"], "sku_unavailable")
        self.create.assert_not_awaited()

    async def test_balance_drop_after_sync_blocks_purchase(self):
        self.wallet.return_value["available_balance"] = Decimal("8.56")
        response = await self.buy()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.body)["error_code"], "insufficient_wholesale_balance")
        self.assertIsNone(store.find_order_by_downstream("shop-42"))
        self.create.assert_not_awaited()

    async def test_overcharge_after_precheck_never_repurchases_or_delivers(self):
        self.create.return_value = {"data": {"id": "up", "total_cents": 1715, "currency": "EUR"}}
        result = json.loads((await self.buy()).body)
        self.assertEqual(result["status"], "manual_review")
        util.init_db()
        self.assertEqual(json.loads((await self.buy()).body)["status"], "manual_review")
        saved = await orders.refresh_order(result["order_id"], force=True)
        self.assertEqual(saved["stellar_order_id"], "up")
        self.assertEqual(saved["amount"], "17.15")
        self.assertIsNone(saved["fulfillment_json"])
        self.create.assert_awaited_once()
        self.read.assert_not_awaited()

    async def test_unattempted_legacy_order_cannot_buy_without_quote(self):
        local_id = orders.create_local_order(store.get_plan(1), 1, "legacy", "", quoted_unit_price="8.57")
        with util.db_connect() as db:
            db.execute("UPDATE orders SET quoted_unit_price=NULL WHERE id=?", (local_id,))
        saved = await orders.refresh_order(local_id, force=True)
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["purchase_attempted"], 0)
        self.create.assert_not_awaited()

    async def test_missing_or_inconsistent_charge_requires_review(self):
        for charge in ({}, {"total": "17.14", "total_cents": 1715}, {"currency": "USD", "total": "17.14"}):
            with self.subTest(charge=charge):
                self.create.return_value = {"data": {"id": "up", **charge}}
                result = json.loads((await self.buy()).body)
                self.assertEqual(result["status"], "manual_review")
                self.assertEqual(store.get_order(result["order_id"])["charge_review"], 1)
                with util.db_connect() as db:
                    db.execute("DELETE FROM orders WHERE id=?", (result["order_id"],))
        self.read.assert_not_awaited()

    async def test_polling_detects_charge_change_before_delivery(self):
        self.read.return_value = {
            "data": {
                "status": "fulfilled",
                "total": "18.00",
                "esims": [
                    {
                        "status": "fulfilled",
                        "sim_id": str(1000000000000000 + i),
                        "customer_link": "https://example.test",
                    }
                    for i in range(2)
                ],
            }
        }
        result = json.loads((await self.buy()).body)
        self.assertEqual(result["status"], "manual_review")
        self.assertIsNone(store.get_order(result["order_id"])["fulfillment_json"])
