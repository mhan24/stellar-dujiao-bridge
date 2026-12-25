import asyncio
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import api, catalogue, presentation, settings, stellar_client, util


class CatalogueLifecycleTests(unittest.TestCase):
    @staticmethod
    def mainland_plan(id, gb, days, price, route="SG"):
        return {
            "id": id,
            "sku": id,
            "name": "China",
            "destination": "China",
            "available": True,
            "coverage": {"codes": ["CN"], "breakout_ip_country_code": route},
            "validity_days": days,
            "data": {"megabytes": gb * 1024},
            "price": {"amount": str(price), "currency": "EUR"},
        }

    def test_top_thirty_by_price_per_gb_without_route_or_size_quotas(self):
        make = self.mainland_plan
        # 30 similarly sized SG plans beat every former quota candidate.
        winners = [make(f"sku-{i}", 10, 10 + i, Decimal(i) / 100) for i in range(1, 31)]
        others = [
            make("small-short-hk", 1, 1, ".04", "HK"),
            make("large-long", 50, 60, "2.00"),
            make("over-budget", 500, 30, "3.00"),
            dict(
                make("regional", 500, 30, "0.01"),
                coverage={"codes": ["CN", "HK", "TW"], "breakout_ip_country_code": "SG"},
            ),
            dict(
                make("hk", 500, 30, "0.01"),
                destination="Hong Kong",
                coverage={"codes": ["HK"], "breakout_ip_country_code": "SG"},
            ),
            dict(make("inactive", 500, 30, "0.01"), available=False),
        ]
        winners[0]["destination"] = "China mainland"
        pool = others + list(reversed(winners))
        with patch.object(settings, "TOP_PLAN_LIMIT", 30):
            for plans in (pool, list(reversed(pool))):
                self.assertEqual(catalogue.best_mainland_plan_ids(plans, Decimal("2")), {p["id"] for p in winners})

    def test_bundle_ranks_active_skus_by_unit_price_and_preserves_retired_skus(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(settings, "DB_PATH", str(Path(directory) / "bridge.db")),
            patch.object(settings, "TOP_PLAN_LIMIT", 30),
        ):
            util.init_db()
            cheap = self.mainland_plan("cheap-total", 1, 1, "0.50")
            bulk = self.mainland_plan("best-per-gb", 100, 10, "9.00")
            catalogue.upsert_plans([cheap])
            others = [self.mainland_plan(f"plan-{i}", 10, i - 99, Decimal(i) / 100) for i in range(100, 130)]
            catalogue.upsert_plans([cheap, *reversed(others), bulk])
            rows = presentation.available_plan_rows()
            bundle = presentation.product_bundle(
                rows, {"available_balance": Decimal("10"), "currency": "EUR"}, catalogue_fresh=True
            )
            active = [sku["sku_code"] for sku in bundle["skus"] if sku["is_active"]]
            self.assertEqual(active, ["best-per-gb"] + [f"plan-{i}" for i in range(100, 129)])
            self.assertEqual(bundle["price_amount"], "1.00")
            self.assertEqual(bundle["skus"][-1]["sku_code"], "cheap-total")
            self.assertEqual(bundle["skus"][-1]["stock_quantity"], 0)

    def test_unit_price_precedes_total_price_and_validity(self):
        make = self.mainland_plan
        cheap = make("cheap", 1, 10, "1.00")
        longer = make("longer", 1, 29, "1.02")
        with patch.object(settings, "TOP_PLAN_LIMIT", 1):
            self.assertEqual(catalogue.best_mainland_plan_ids([cheap, longer]), {"cheap"})
            costly = make("costly", 1, 29, "1.06")
            self.assertEqual(catalogue.best_mainland_plan_ids([cheap, costly]), {"cheap"})
            bulk = make("bulk", 10, 10, "2.00")
            self.assertEqual(catalogue.best_mainland_plan_ids([cheap, bulk]), {"bulk"})
            small = make("small", 3, 10, ".60")
            self.assertEqual(catalogue.best_mainland_plan_ids([small, bulk]), {"small"})
            equal_price_longer = make("equal-price-longer", 3, 20, ".60")
            self.assertEqual(catalogue.best_mainland_plan_ids([small, equal_price_longer]), {"equal-price-longer"})

    def test_equal_specs_and_repeated_sku_codes_do_not_consume_slots(self):
        cheap = self.mainland_plan("a", 10, 7, "1.00")
        duplicate = dict(self.mainland_plan("b", 10, 8, "1.01"), sku="a")
        other = self.mainland_plan("c", 10, 7, "1.02")
        distinct = self.mainland_plan("d", 10, 10, "1.03")
        with patch.object(settings, "TOP_PLAN_LIMIT", 2):
            self.assertEqual(catalogue.best_mainland_plan_ids([duplicate, distinct, other, cheap]), {"a", "d"})

    def test_explicit_exit_ip_takes_precedence_over_name_marker(self):
        p = self.mainland_plan("p", 1, 7, ".51", "SG")
        self.assertEqual(catalogue.plan_route_label(p), "新加坡")
        p["name"] = "China nonhkip"
        p["coverage"]["breakout_ip_country_code"] = "HK"
        self.assertEqual(catalogue.plan_route_label(p), "香港")
        self.assertEqual(catalogue.best_mainland_plan_ids([p]), set())

    def test_hk_exits_cannot_win_a_shared_sku_or_fill_unused_slots(self):
        hk = self.mainland_plan("hk", 100, 30, "0.01", " hk ")
        other = dict(self.mainland_plan("jp", 1, 7, "2.00", "JP"), sku=hk["sku"])
        for balance in (Decimal("0"), Decimal("1"), Decimal("10")):
            with self.subTest(balance=balance):
                expected = {"jp"} if balance >= 2 else set()
                self.assertEqual(catalogue.best_mainland_plan_ids([hk, other], balance), expected)
                self.assertEqual(catalogue.best_mainland_plan_ids([hk], balance), set())

    def test_missing_exit_requires_nonhkip_marker(self):
        raw = dict(self.mainland_plan("legacy", 10, 30, "1.00"), coverage={"codes": ["CN"]})
        self.assertEqual(catalogue.best_mainland_plan_ids([raw]), set())
        for field in ("name", "sku", "slug"):
            with self.subTest(field=field):
                marked = {**raw, field: "China-NONHKIP"}
                self.assertEqual(catalogue.best_mainland_plan_ids([marked]), {"legacy"})

    def test_one_gb_floor_applies_at_exact_budget(self):
        base = self.mainland_plan("1GB", 1, 7, "0.56")
        tiny = [dict(base, id=str(mb), sku=str(mb), data={"megabytes": mb}) for mb in (100, 500, 1023)]
        self.assertEqual(catalogue.best_mainland_plan_ids(tiny, Decimal(10)), set())
        self.assertEqual(catalogue.best_mainland_plan_ids([base, *tiny], Decimal("0.56")), {"1GB"})

    def test_unaffordable_larger_plan_cannot_displace_affordable_plan(self):
        small = self.mainland_plan("small", 1, 7, "1.00")
        large = self.mainland_plan("large", 2, 7, "1.10")
        for other in (large, dict(large, sku=small["sku"])):
            self.assertEqual(catalogue.best_mainland_plan_ids([small, other], Decimal("1.09")), {"small"})
            self.assertEqual(catalogue.best_mainland_plan_ids([small, other], Decimal("1.10")), {"large"})

    def test_double_data_price_threshold_includes_ten_percent_across_billing_starts(self):
        small = dict(self.mainland_plan("small", 1, 7, "1.00"), activation={"billing_starts": "First Installation"})
        large = dict(
            self.mainland_plan("large", 2, 7, "1.10"), activation={"billing_starts": "First Network Connection"}
        )
        for plans in ([small, large], [large, small]):
            self.assertEqual(catalogue.best_mainland_plan_ids(plans), {"large"})
        self.assertEqual(catalogue.best_mainland_plan_ids([small, dict(large, speed="5G")]), {"large"})
        self.assertNotEqual(catalogue.comparable_profile(small), catalogue.comparable_profile(large))
        for other in (
            dict(large, price={"amount": "1.11", "currency": "EUR"}),
            dict(large, data={"megabytes": 2047}),
            dict(large, coverage={"codes": ["CN", "HK"], "breakout_ip_country_code": "SG"}),
            dict(large, coverage={"codes": ["CN"], "breakout_ip_country_code": "JP"}),
            dict(large, validity_days=1),
        ):
            with self.subTest(other=other):
                self.assertEqual(catalogue.best_mainland_plan_ids([small, other]), {"small", "large"})

    def test_same_price_smaller_allowance_cannot_survive_by_billing_start(self):
        small = dict(self.mainland_plan("small", 3, 7, "2.00"), activation={"billing_starts": "First Installation"})
        large = dict(
            self.mainland_plan("large", 4, 7, "2.00"), activation={"billing_starts": "First Network Connection"}
        )
        self.assertEqual(catalogue.best_mainland_plan_ids([small, large]), {"large"})

    def test_dominance_accounts_for_service_and_included_vpn_duration(self):
        best = dict(self.mainland_plan("long", 20, 30, "5.10"), vpn={"validity_days": 37})
        plans = [
            best,
            dict(best, id="alias", sku="alt", destination="China mainland"),
            dict(self.mainland_plan("short", 20, 20, "5.10"), vpn={"validity_days": 27}),
            dict(self.mainland_plan("small", 10, 20, "5.22"), vpn={"validity_days": 27}),
            dict(self.mainland_plan("extra-vpn", 10, 20, "5.22"), vpn={"validity_days": 60}),
            self.mainland_plan("longer", 10, 45, "5.10"),
            self.mainland_plan("cheaper", 10, 20, "4.12"),
            self.mainland_plan("other-route", 10, 20, "6.00", "JP"),
            dict(self.mainland_plan("other-network", 10, 20, "6.00"), speed="5G"),
        ]
        with patch.object(settings, "TOP_PLAN_LIMIT", 0):
            expected = {"alias", "extra-vpn", "longer", "cheaper", "other-route", "other-network"}
            self.assertEqual(catalogue.best_mainland_plan_ids(plans), expected)
            self.assertEqual(catalogue.best_mainland_plan_ids(list(reversed(plans))), expected)

    def test_unused_slots_stay_empty_and_recovery_preserves_sku_ids(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(settings, "DB_PATH", str(Path(directory) / "bridge.db")),
            patch.object(settings, "TOP_PLAN_LIMIT", 30),
        ):
            util.init_db()
            affordable = [self.mainland_plan(str(i), 1, i, Decimal(i) / 10) for i in range(1, 28)]
            costly = [self.mainland_plan(f"bulk-{i}", 100, 30 + i, 11 + i) for i in range(5)]
            plans = affordable + costly + [dict(costly[0], id="duplicate", sku="dup")]
            catalogue.upsert_plans(plans, Decimal("10.33"))
            wallet = {"available_balance": Decimal("10.33"), "currency": "EUR"}
            skus = presentation.product_bundle(presentation.available_plan_rows(), wallet, catalogue_fresh=True)["skus"]
            self.assertEqual(len(skus), 27)
            self.assertTrue(all(s["is_active"] and s["stock_quantity"] > 0 for s in skus))
            self.assertEqual(catalogue.upsert_plans(plans, Decimal(0)), 0)
            rows = presentation.available_plan_rows()
            self.assertEqual(len(rows), 27)
            self.assertTrue(all(not row["available"] and row["upstream_active"] for row in rows))
            self.assertEqual(catalogue.upsert_plans(plans, Decimal("10.33")), 27)
            self.assertEqual([r["id"] for r in presentation.available_plan_rows()], [s["id"] for s in skus])

    def test_unpriced_or_unmetered_plans_are_excluded(self):
        valid = self.mainland_plan("valid", 10, 30, "1.00")
        plans = [
            valid,
            dict(valid, id="other-currency", sku="usd", price={"currency": "USD", "amount": ".01"}),
            self.mainland_plan("zero-data", 0, 30, ".01"),
            self.mainland_plan("free", 1, 30, "0"),
            self.mainland_plan("nan", 1, 30, "NaN"),
        ]
        self.assertEqual(catalogue.best_mainland_plan_ids(plans), {"valid"})

    def test_coverage_requires_exactly_one_of_three_combinations(self):
        for codes in (["CN"], ["hk", " CN "], ["MO", "HK", "cn"], ["CN", "CN", "HK"]):
            with self.subTest(codes=codes):
                self.assertTrue(catalogue.is_mainland_china_plan({"coverage": {"codes": codes}}))
        for codes in (
            [],
            None,
            ["HK"],
            ["MO"],
            ["HK", "MO"],
            ["CN", "MO"],
            ["CN", "HK", "MO", "TW"],
            ["CN", "JP"],
            ["CN", None],
            ["CN", ""],
        ):
            with self.subTest(codes=codes):
                self.assertFalse(
                    catalogue.is_mainland_china_plan({"destination": "China", "coverage": {"codes": codes}})
                )

    def test_regional_skus_share_one_ranking_and_display_actual_coverage(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(settings, "DB_PATH", str(Path(directory) / "bridge.db")),
            patch.object(settings, "TOP_PLAN_LIMIT", 3),
        ):
            util.init_db()
            plans = [
                self.mainland_plan("cn", 10, 7, "1.50", "JP"),
                dict(
                    self.mainland_plan("hk", 20, 7, "2.00"),
                    destination="China (mainland & HK) eSIM Unlimited -",
                    coverage={"codes": ["HK", "CN"], "breakout_ip_country_code": "SG"},
                ),
                dict(
                    self.mainland_plan("mo", 30, 7, "1.50"),
                    destination="China (mainland HK Macao)",
                    coverage={"codes": ["MO", "CN", "HK"], "breakout_ip_country_code": "SG"},
                ),
                self.mainland_plan("fourth", 1, 7, "0.20"),
            ]
            catalogue.upsert_plans(plans)
            skus = presentation.product_bundle(presentation.available_plan_rows())["skus"]
            self.assertEqual([s["sku_code"] for s in skus], ["mo", "hk", "cn"])
            labels = [s["spec_values"]["zh-CN"] for s in skus]
            self.assertTrue(labels[0].startswith("中国大陆 + 香港 + 澳门 30GB"))
            self.assertTrue(labels[1].startswith("中国大陆 + 香港 20GB"))
            self.assertIn("新加坡出口", labels[1])
            self.assertTrue(labels[2].startswith("中国大陆 10GB"))
            self.assertIn("非香港出口", labels[2])

    def test_mainland_38gb_plan_participates_in_selection(self):
        mainland = dict(
            self.mainland_plan("mainland-38gb", 38, 20, "10.04"),
            name="China mainland 38GB 20Days",
            destination="China mainland",
        )
        china = self.mainland_plan("china-20gb", 20, 20, "5.81")
        with patch.object(settings, "TOP_PLAN_LIMIT", 1):
            self.assertEqual(catalogue.best_mainland_plan_ids([china, mainland], Decimal("20")), {"mainland-38gb"})
            self.assertEqual(catalogue.best_mainland_plan_ids([china, mainland], Decimal("10")), {"china-20gb"})

    def test_route_label(self):
        self.assertEqual(catalogue.plan_route_label({"name": "China 50GB 30Days (nonhkip)"}), "新加坡")
        self.assertEqual(catalogue.plan_route_label({"name": "China 50GB 30Days"}), "香港")
        self.assertEqual(catalogue.plan_route_label({"sku": "CN-NONHKIP"}, "en-US"), "Singapore")

    def test_unit_price_is_not_rounded_before_cutoff(self):
        better = self.mainland_plan("better", 100, 30, "19.99")
        worse = self.mainland_plan("worse", 10, 30, "2.00")
        with patch.object(settings, "TOP_PLAN_LIMIT", 1):
            self.assertEqual(catalogue.best_mainland_plan_ids([worse, better]), {"better"})

    def test_destination_filter_includes_multi_region_plans_on_every_page(self):
        async def run():
            client = stellar_client.StellarClient()
            with patch.object(client, "request", AsyncMock(return_value={})) as request:
                await client.list_plans(page=2, per_page=100)
                self.assertEqual(
                    request.call_args.kwargs["params"],
                    {"page": 2, "per_page": 100, "destination": "China"},
                )

        asyncio.run(run())

    def test_lowest_five_without_price_ceiling(self):
        plans = [
            {
                "id": str(i),
                "available": True,
                "destination": "China",
                "coverage": {"codes": ["CN"], "breakout_ip_country_code": "SG"},
                "data": {"megabytes": 1024},
                "validity_days": i,
                "price": {"amount": str(i), "currency": "EUR"},
            }
            for i in range(1, 8)
        ]
        plans += [
            dict(plans[0], id="regional", coverage={"codes": ["CN", "HK", "TW"], "breakout_ip_country_code": "SG"}),
            dict(plans[0], id="disabled", available=False),
            dict(plans[0], id="expensive_duplicate", price={"amount": "9", "currency": "EUR"}),
        ]
        with patch.object(settings, "TOP_PLAN_LIMIT", 5):
            self.assertEqual(catalogue.best_mainland_plan_ids(plans), {"1", "2", "3", "4", "5"})

    def test_published_sku_survives_price_increase_and_removal(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(settings, "DB_PATH", str(Path(directory) / "bridge.db")),
        ):
            util.init_db()
            raw = {
                "id": "cn-plan",
                "sku": "CN-30",
                "available": True,
                "destination": "China",
                "coverage": {"codes": ["CN"], "breakout_ip_country_code": "SG"},
                "data": {"megabytes": 30720, "label": "30GB"},
                "duration": {"default_days": 20},
                "validity_days": 20,
                "price": {"amount": "5.37", "currency": "EUR"},
            }
            catalogue.upsert_plans([raw])
            original_id = presentation.available_plan_rows()[0]["id"]
            with util.db_connect() as db:
                db.execute("INSERT INTO bridge_state VALUES ('catalogue_synced_at',?)", (util.iso(),))
            wallet = {"available_balance": Decimal("40"), "currency": "EUR"}
            self.assertEqual(
                catalogue.wallet_capacity_for_plan(presentation.available_plan_rows()[0], wallet, Decimal(0)), 7
            )
            raw["price"]["amount"] = "7.19"
            raw["available"] = False
            catalogue.upsert_plans([raw])
            rows = presentation.available_plan_rows()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["id"], original_id)
            self.assertEqual(rows[0]["available"], 0)
            self.assertEqual(catalogue.wallet_capacity_for_plan(rows[0], wallet, Decimal(0)), 0)
            bundle = presentation.product_bundle(rows, wallet)
            self.assertFalse(bundle["is_active"])
            self.assertFalse(bundle["skus"][0]["is_active"])
            self.assertEqual(bundle["skus"][0]["price_amount"], "7.19")
            self.assertEqual(bundle["skus"][0]["stock_quantity"], 0)

            async def responses():
                with patch.object(catalogue, "product_wallet_snapshot", AsyncMock(return_value=wallet)):
                    public = await api.products(include_inactive=False)
                    sync = await api.products(include_inactive=True)
                    detail = await api.product(settings.PRODUCT_BUNDLE_ID)
                self.assertEqual(public["items"], [])
                self.assertTrue(sync["includes_inactive"])
                self.assertEqual(sync["total"], 1)
                self.assertEqual(detail["product"], sync["items"][0])

            asyncio.run(responses())
            catalogue.upsert_plans([])
            self.assertEqual(len(presentation.available_plan_rows()), 1)
            # When eligibility returns, preserve the original downstream mapping.
            raw["price"]["amount"] = "5.37"
            raw["available"] = True
            catalogue.upsert_plans([raw])
            row = presentation.available_plan_rows()[0]
            self.assertEqual(row["id"], original_id)
            self.assertEqual(row["available"], 1)
            catalogue.upsert_plans([])
            self.assertEqual(presentation.available_plan_rows()[0]["available"], 0)
            catalogue.upsert_plans([raw])
            with util.db_connect() as db:
                db.execute("DELETE FROM bridge_state")
            self.assertEqual(catalogue.wallet_capacity_for_plan(row, wallet, Decimal(0)), 0)


if __name__ == "__main__":
    unittest.main()
