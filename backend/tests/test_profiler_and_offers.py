"""
Verification suite for Feature 2: Level 2 Behavioral Profiler & 3-Stage Scored Offer Engine.
Tests mathematical correctness, co-purchase Lift, offer scoring/diversity/expiry,
CSV import normalization, BatchService hydration, and single-shop isolation.
"""
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.batch_service import BatchService  # noqa: E402
from services.customer_service import CustomerService  # noqa: E402
from services.offers_service import OffersService  # noqa: E402
from services.template_service import TemplateService  # noqa: E402
from utils.classifier import hydrate_template  # noqa: E402
from utils.level2_profiler import (  # noqa: E402
    build_customer_profiles,
    compute_category_affinity,
    tag_premium_products,
)


def _run_coro(coro):
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


class _FakeAsyncCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, key, direction=1):
        self._docs.sort(key=lambda d: str(d.get(key, "")), reverse=(direction == -1))
        return self

    async def to_list(self, length=None):
        return list(self._docs[:length] if length is not None else self._docs)

    def __aiter__(self):
        self._idx = 0
        return self

    async def __anext__(self):
        if self._idx >= len(self._docs):
            raise StopAsyncIteration
        val = self._docs[self._idx]
        self._idx += 1
        return val


class _FakeColl:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    @staticmethod
    def _matches(doc, filt):
        for k, v in filt.items():
            if isinstance(v, dict) and "$in" in v:
                if doc.get(k) not in v["$in"]:
                    return False
            else:
                val = doc.get(k)
                if isinstance(val, list):
                    if v not in val:
                        return False
                elif val != v:
                    return False
        return True

    def find(self, filt=None, projection=None):
        filt = filt or {}
        return _FakeAsyncCursor([dict(d) for d in self.docs if self._matches(d, filt)])

    async def find_one(self, filt=None, projection=None):
        filt = filt or {}
        for d in self.docs:
            if self._matches(d, filt):
                return dict(d)
        return None

    async def insert_one(self, doc):
        self.docs.append(dict(doc))
        return type("Res", (), {"inserted_id": doc.get("id", doc.get("_id"))})()

    async def insert_many(self, docs):
        for d in docs:
            self.docs.append(dict(d))
        return type("Res", (), {"inserted_ids": [d.get("id") for d in docs]})()

    async def find_one_and_update(self, filt, update, return_document=None, projection=None):
        for d in self.docs:
            if self._matches(d, filt):
                if "$set" in update:
                    d.update(update["$set"])
                return dict(d)
        return None

    async def update_one(self, filt, update):
        for d in self.docs:
            if self._matches(d, filt):
                if "$set" in update:
                    d.update(update["$set"])
                return type("Res", (), {"modified_count": 1})()
        return type("Res", (), {"modified_count": 0})()

    async def update_many(self, filt, update):
        cnt = 0
        for d in self.docs:
            if self._matches(d, filt):
                if "$set" in update:
                    d.update(update["$set"])
                cnt += 1
        return type("Res", (), {"modified_count": cnt})()

    def aggregate(self, pipeline):
        return _FakeAsyncCursor([])


class _FakeOfferDB:
    def __init__(self, offers=None, products=None, customer_insights=None, customers=None, templates=None, shops=None):
        self.offers = _FakeColl(offers)
        self.products = _FakeColl(products)
        self.customer_insights = _FakeColl(customer_insights)
        self.customers = _FakeColl(customers)
        self.templates = _FakeColl(templates)
        self.shops = _FakeColl(shops)
        self.campaigns = _FakeColl()
        self.batches = _FakeColl()
        self.messages = _FakeColl()


# ─────────────────────────────────────────────────────────────────────────────
# Level 2 Profiler Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestLevel2Profiler(unittest.TestCase):

    def test_category_affinity_is_normalized_convex_combination(self):
        """10 cheap recent candy txns must NOT beat 2 high-spend recent electronics txns."""
        today = pd.Timestamp("2026-06-25")
        rows = [
            *[{"category": "Snacks", "amount": 10.0, "purchase_date": today - pd.Timedelta(days=1)} for _ in range(10)],
            *[{"category": "Electronics", "amount": 5000.0, "purchase_date": today - pd.Timedelta(days=1)} for _ in range(2)],
        ]
        scores = compute_category_affinity(pd.DataFrame(rows), today)
        self.assertAlmostEqual(sum(scores.values()), 1.0, places=3)
        self.assertGreater(scores["Electronics"], scores["Snacks"])
        self.assertEqual(max(scores, key=scores.get), "Electronics")

    def test_same_day_basket_lift_beats_unrelated_store_bestseller(self):
        """Co-purchase must check same-customer baskets, not unrelated store traffic on same date."""
        day1 = pd.Timestamp("2026-06-01")
        day2 = pd.Timestamp("2026-06-02")
        day3 = pd.Timestamp("2026-06-03")
        tx_rows = []
        # 3 customers buy Pasta (P_PASTA) + Olive Oil (P_OIL) together in the same basket
        for idx, d in enumerate([day1, day2, day3]):
            tx_rows.append({"customer_id": f"PASTA_FAN_{idx}", "product_id": "P_PASTA", "category": "Food", "purchase_date": d, "quantity": 1, "amount": 100.0})
            tx_rows.append({"customer_id": f"PASTA_FAN_{idx}", "product_id": "P_OIL", "category": "Food", "purchase_date": d, "quantity": 1, "amount": 200.0})
        # 15 unrelated shoppers buy Milk (P_MILK) on those same calendar days without buying Pasta
        for idx in range(15):
            d = [day1, day2, day3][idx % 3]
            tx_rows.append({"customer_id": f"MILK_ONLY_{idx}", "product_id": "P_MILK", "category": "Dairy", "purchase_date": d, "quantity": 1, "amount": 40.0})

        prods = pd.DataFrame([
            {"product_id": "P_PASTA", "product_name": "Artisan Pasta", "category": "Food", "price_per_unit": 250.0, "unit": "pcs"},
            {"product_id": "P_OIL", "product_name": "Olive Oil", "category": "Food", "price_per_unit": 100.0, "unit": "bottle"},
            {"product_id": "P_MILK", "product_name": "Organic Milk", "category": "Dairy", "price_per_unit": 40.0, "unit": "ltr"},
        ])
        profiles = build_customer_profiles(pd.DataFrame(tx_rows), prods, shop_id="s1", today=day3)
        by_cid = {p["customer_id"]: p for p in profiles}
        # PASTA_FAN_0's anchor is P_PASTA (premium), so complementary product must be Olive Oil (P_OIL), NOT Organic Milk
        self.assertEqual(by_cid["PASTA_FAN_0"]["complementary_product_id"], "P_OIL")
        self.assertEqual(by_cid["PASTA_FAN_0"]["complementary_product"], "Olive Oil")

    def test_cross_visit_lift_fallback_for_single_item_per_date_logs(self):
        """Workspace transactions.csv has 1 row per date; Tier 2 customer Lift must still find pairings."""
        tx_path = REPO_ROOT / "transactions.csv"
        prod_path = REPO_ROOT / "product_master.csv"
        if not (tx_path.exists() and prod_path.exists()):
            self.skipTest("Workspace CSVs not present")
        tx_df = pd.read_csv(tx_path)
        prod_df = pd.read_csv(prod_path)
        prod_df = prod_df.merge(prod_df[["product_id", "category"]], on=["product_id", "category"])
        tx_df["category"] = tx_df["product_id"].map(dict(zip(prod_df["product_id"], prod_df["category"])))
        tx_df["purchase_date"] = pd.to_datetime(tx_df["purchase_date"])
        profiles = build_customer_profiles(tx_df, prod_df, shop_id="demo")
        self.assertEqual(len(profiles), 10)
        for p in profiles:
            self.assertIsNotNone(p["complementary_product_id"])
            self.assertIsNotNone(p["favorite_category"])

    def test_q80_premium_tagging_resistant_to_outlier(self):
        """A single ultra-luxury item must not hide normal top-20% premium products."""
        prods = pd.DataFrame([
            {"product_id": "P1", "product_name": "Item 1", "category": "Elec", "price_per_unit": 10.0},
            {"product_id": "P2", "product_name": "Item 2", "category": "Elec", "price_per_unit": 15.0},
            {"product_id": "P3", "product_name": "Item 3", "category": "Elec", "price_per_unit": 20.0},
            {"product_id": "P4", "product_name": "Item 4", "category": "Elec", "price_per_unit": 100.0},
            {"product_id": "P5", "product_name": "Luxury Outlier", "category": "Elec", "price_per_unit": 10000.0},
        ])
        tagged = tag_premium_products(prods)
        prem_ids = set(tagged[tagged["is_premium"]]["product_id"])
        # q80 of [10, 15, 20, 100, 10000] is 2080? Wait: 5 items -> q80 = 100 + 0.2*(10000-100)?
        # Let's verify: top 20% in 5 items -> at least P5 is premium, and with 6 items [10,12,15,20,100,10000], P4/P5 check:
        self.assertIn("P5", prem_ids)
        prods6 = pd.concat([prods, pd.DataFrame([{"product_id": "P6", "product_name": "Item 6", "category": "Elec", "price_per_unit": 2500.0}])], ignore_index=True)
        tagged6 = tag_premium_products(prods6)
        self.assertEqual(set(tagged6[tagged6["is_premium"]]["product_id"]), {"P5", "P6"})


# ─────────────────────────────────────────────────────────────────────────────
# Offer Matching & Campaign Hydration Integration Tests
# ─────────────────────────────────────────────────────────────────────────────

class TestOfferMatchingAndHydration(unittest.TestCase):

    def test_csv_import_normalizes_segments_semicolons_and_fixed_discount(self):
        """Workspace offers.csv ('At-Risk', 'Potential Bulk', 'fixed') and semicolon lists must normalize."""
        offers_path = REPO_ROOT / "offers.csv"
        prod_path = REPO_ROOT / "product_master.csv"
        if not (offers_path.exists() and prod_path.exists()):
            self.skipTest("Workspace CSVs not present")

        prod_df = pd.read_csv(prod_path)
        prods = [
            {"shop_id": "shop_1", "product_id": str(r["product_id"]), "product_name": str(r["product_name"]), "category": str(r["category"])}
            for _, r in prod_df.iterrows()
        ]
        db = _FakeOfferDB(products=prods)
        svc = OffersService(db)
        res = _run_coro(svc.bulk_create_from_csv("shop_1", "u1", offers_path.read_text(encoding="utf-8")))
        self.assertEqual(res["created"], 8)

        segs_found = {seg for o in db.offers.docs for seg in o.get("target_segments", [])}
        self.assertEqual(segs_found, {"vip", "potential_bulk", "at_risk", "loyal_frequent"})
        dtypes_found = {o["discount_type"] for o in db.offers.docs}
        self.assertNotIn("fixed", dtypes_found)
        self.assertIn("flat", dtypes_found)

    def test_scored_matching_fixes_priority_inversion_expiry_combined_upsell_and_cross_sell(self):
        today = date(2026, 6, 20)
        prods = [
            {"shop_id": "s1", "product_id": "P_RICE", "product_name": "Basmati Rice", "category": "Groceries"},
            {"shop_id": "s1", "product_id": "P_DAL", "product_name": "Toor Dal", "category": "Groceries"},
            {"shop_id": "s1", "product_id": "P_TEA", "product_name": "Assam Tea", "category": "Beverages"},
            {"shop_id": "s1", "product_id": "P_SUGAR", "product_name": "Brown Sugar", "category": "Beverages"},
            {"shop_id": "s1", "product_id": "P_SOAP", "product_name": "Bath Soap", "category": "Home"},
        ]
        offers = [
            # 3 generic Groceries offers (would previously saturate category & starve Phase 5!)
            *[{
                "id": f"G_GROC_{i}", "shop_id": "s1", "is_active": True,
                "title": f"Grocery Deal {i}", "discount_type": "percentage", "discount_value": 10 + i,
                "offer_mode": "individual", "product_ids": ["P_RICE"], "category": "Groceries", "target_segments": []
            } for i in range(4)],
            # Expired offer — MUST be ignored
            {
                "id": "EXPIRED_OFFER", "shop_id": "s1", "is_active": True,
                "title": "Old Expired Deal", "discount_type": "percentage", "discount_value": 90,
                "offer_mode": "individual", "product_ids": ["P_RICE"], "category": "Groceries",
                "target_segments": ["at_risk"], "valid_until": "2026-06-01",
            },
            # At-Risk win-back offer — MUST win / get reserved slot despite 4 Grocery deals
            {
                "id": "WINBACK_AT_RISK", "shop_id": "s1", "is_active": True,
                "title": "We Miss You 40% Off", "discount_type": "percentage", "discount_value": 40,
                "offer_mode": "individual", "product_ids": [], "category": None,
                "target_segments": ["At-Risk"], "valid_until": "2026-06-22",
            },
            # Combined 4-item bundle where customer only bought 1 item (25% < 50%) -> MUST NOT match
            {
                "id": "COMBO_FAIL", "shop_id": "s1", "is_active": True,
                "title": "Big 4-Item Combo", "discount_type": "percentage", "discount_value": 35,
                "offer_mode": "combined", "product_ids": ["P_RICE", "P_TEA", "P_SUGAR", "P_SOAP"], "target_segments": []
            },
            # Cross-sell offer on complementary_product_id (P_SUGAR)
            {
                "id": "CROSS_SELL_SUGAR", "shop_id": "s1", "is_active": True,
                "title": "Pair with Brown Sugar", "discount_type": "percentage", "discount_value": 15,
                "offer_mode": "individual", "product_ids": ["P_SUGAR"], "category": "Beverages", "target_segments": []
            },
            # 3-item cross-sell bundle (anchor P_RICE + complement P_SUGAR + P_DAL) -> MUST pass!
            {
                "id": "COMBO_CROSS_3", "shop_id": "s1", "is_active": True,
                "title": "Breakfast Starter 3-Pack", "discount_type": "percentage", "discount_value": 18,
                "offer_mode": "combined", "product_ids": ["P_RICE", "P_SUGAR", "P_DAL"], "category": "Groceries", "target_segments": []
            },
            # Upsell offer for loyal_frequent (must NOT go to at_risk or bottom boring)
            {
                "id": "UPSELL_LOYAL", "shop_id": "s1", "is_active": True,
                "title": "Unlock Loyal Perks", "discount_type": "percentage", "discount_value": 20,
                "offer_mode": "individual", "product_ids": [], "target_segments": ["loyal_frequent"]
            },
            # VIP general store-wide offer (for Track A borderline loyal -> vip)
            {
                "id": "VIP_STOREWIDE", "shop_id": "s1", "is_active": True,
                "title": "VIP Club Privilege", "discount_type": "percentage", "discount_value": 25,
                "offer_mode": "individual", "product_ids": [], "target_segments": ["vip"]
            },
        ]
        insights = [
            {
                "shop_id": "s1",
                "customer_id": "C_ATRISK",
                "segment": "at_risk",
                "top_n_product_ids": ["P_RICE"],
                "favorite_category": "Groceries",
                "favorite_premium_product_id": None,
                "favorite_bulk_product_id": "P_RICE",
                "complementary_product_id": "P_SUGAR",
                "category_affinity_scores": {"Groceries": 0.75, "Beverages": 0.25},
            },
            {
                "shop_id": "s1",
                "customer_id": "C_LOW_BORING",
                "segment": "boring",
                "value_score": 0.12,
                "p_r": 0.1,
                "p_m": 0.1,
                "top_n_product_ids": ["P_RICE"],
                "favorite_category": "Groceries",
                "category_affinity_scores": {"Groceries": 1.0},
            },
            {
                "shop_id": "s1",
                "customer_id": "C_BORDERLINE_LOYAL",
                "segment": "loyal_frequent",
                "value_score": 0.58,
                "p_f": 0.70,
                "p_m": 0.55,
                "top_n_product_ids": ["P_RICE"],
                "favorite_category": "Groceries",
                "category_affinity_scores": {"Groceries": 1.0},
            },
        ]

        db = _FakeOfferDB(offers=offers, products=prods, customer_insights=insights)
        svc = OffersService(db)
        matched_map = _run_coro(svc.match_offers_to_customers("s1", "u1", enable_upsell=True, reference_date=today))
        matched = matched_map["C_ATRISK"]
        matched_ids = [m["id"] for m in matched]

        self.assertNotIn("EXPIRED_OFFER", matched_ids)
        self.assertNotIn("COMBO_FAIL", matched_ids)
        self.assertNotIn("UPSELL_LOYAL", matched_ids)  # at_risk must NOT get loyalty hurdles!
        self.assertIn("WINBACK_AT_RISK", matched_ids)
        self.assertIn("COMBO_CROSS_3", matched_ids)
        self.assertIn("CROSS_SELL_SUGAR", matched_ids)
        # Highest-scoring offer should be WINBACK_AT_RISK (segment + expiring_soon + discount)
        self.assertEqual(matched[0]["id"], "WINBACK_AT_RISK")
        # Category diversity cap: at most 2 Groceries offers out of generic Groceries deals
        groc_count = sum(1 for m in matched if (m.get("category") or "").lower() == "groceries")
        self.assertLessEqual(groc_count, 2)

        # Free-rider protection: bottom boring must NOT get loyal_frequent tier upsell
        boring_ids = [m["id"] for m in matched_map["C_LOW_BORING"]]
        self.assertNotIn("UPSELL_LOYAL", boring_ids)
        # Borderline loyal DOES get VIP storewide Track A upsell
        loyal_ids = [m["id"] for m in matched_map["C_BORDERLINE_LOYAL"]]
        self.assertIn("VIP_STOREWIDE", loyal_ids)

    def test_batch_service_hydrates_product_names_upsell_and_shop_isolation(self):
        """create_batch must resolve product names (not PROD001), honor segment_offer_map, and isolate shop_id."""
        prods = [
            {"shop_id": "shop_A", "product_id": "PROD001", "product_name": "Wireless Mouse", "category": "Electronics"},
        ]
        offers = [
            {
                "id": "OFF_1", "shop_id": "shop_A", "is_active": True,
                "title": "Mouse Saver", "discount_type": "flat", "discount_value": 100,
                "offer_mode": "individual", "product_ids": ["PROD001"], "category": "Electronics", "target_segments": ["vip"]
            },
        ]
        customers = [
            {"id": "uuid_A", "shop_id": "shop_A", "user_id": "u1", "customer_id": "CUST01", "name": "Athish", "phone": "+919999999999"},
            {"id": "uuid_B", "shop_id": "shop_B", "user_id": "u1", "customer_id": "CUST02", "name": "Intruder", "phone": "+918888888888"},
        ]
        insights = [
            {
                "shop_id": "shop_A", "customer_id": "CUST01", "segment": "vip",
                "favorite_category": "Electronics", "top_n_product_ids": ["PROD001"],
                "fav_items": [{"product_id": "PROD001", "product_name": "Wireless Mouse", "total_qty": 3}],
                "category_affinity_scores": {"Electronics": 1.0},
            }
        ]
        templates = [
            {
                "id": "TPL_1", "user_id": "u1",
                "content": "Hi {{customer_name}}, get {{offer_discount}} on {{offer_product}}! Fav: {{offer_product_1}}"
            }
        ]
        db = _FakeOfferDB(offers=offers, products=prods, customer_insights=insights, customers=customers, templates=templates)
        bs = BatchService(db)
        _run_coro(bs.create_batch(
            customer_ids=["uuid_A", "uuid_B"],  # Attempt cross-shop pull
            batch_size=10,
            start_time=datetime.now(timezone.utc),
            priority=1,
            user_id="u1",
            template_id="TPL_1",
            campaign_name="Test Camp",
            shop_id="shop_A",
            ai_mode=True,
            enable_upsell=True,
        ))

        self.assertEqual(len(db.messages.docs), 1)  # Intruder from shop_B blocked!
        msg = db.messages.docs[0]
        self.assertIn("Wireless Mouse", msg["message_content"])
        self.assertNotIn("PROD001", msg["message_content"])
        self.assertIn("₹100 OFF", msg["message_content"])

    def test_explicit_segment_offer_override_wins_in_create_batch(self):
        """Explicit segment_offer_map choice in CampaignCreator must override default top match."""
        prods = [{"shop_id": "s1", "product_id": "P1", "product_name": "Coffee Beans", "category": "Bev"}]
        offers = [
            {"id": "OFF_AUTO", "shop_id": "s1", "is_active": True, "title": "Auto Top Offer", "discount_type": "percentage", "discount_value": 50, "offer_mode": "individual", "product_ids": ["P1"], "target_segments": ["vip"]},
            {"id": "OFF_MANUAL", "shop_id": "s1", "is_active": True, "title": "Manual VIP Pick", "discount_type": "percentage", "discount_value": 15, "offer_mode": "individual", "product_ids": ["P1"], "target_segments": ["vip"]},
        ]
        customers = [{"id": "c1", "shop_id": "s1", "user_id": "u1", "customer_id": "CUST1", "name": "Ravi", "phone": "+919000000000"}]
        insights = [{"shop_id": "s1", "customer_id": "CUST1", "segment": "vip", "top_n_product_ids": ["P1"], "favorite_category": "Bev"}]
        templates = [{"id": "T1", "user_id": "u1", "content": "{{offer_title}} ({{offer_discount}})"}]
        db = _FakeOfferDB(offers=offers, products=prods, customer_insights=insights, customers=customers, templates=templates)
        bs = BatchService(db)
        _run_coro(bs.create_batch(
            customer_ids=["c1"], batch_size=10, start_time=datetime.now(timezone.utc), priority=1,
            user_id="u1", template_id="T1", campaign_name="Override Test", shop_id="s1",
            segment_offer_map={"vip": "OFF_MANUAL"},
        ))
        self.assertEqual(db.messages.docs[0]["offer_id"], "OFF_MANUAL")
        self.assertIn("Manual VIP Pick", db.messages.docs[0]["message_content"])

    def test_track_b_vip_upsell_and_domain_fit_guard(self):
        """VIPs must get Track B luxury/premium upsell; out-of-category VIP offer must not starve domain offers."""
        prods = [
            {"shop_id": "s1", "product_id": "P_GROC", "product_name": "Organic Milk", "category": "Groceries", "price_per_unit": 5.0, "is_premium": False},
            {"shop_id": "s1", "product_id": "P_SAFFRON", "product_name": "Artisan Saffron", "category": "Groceries", "price_per_unit": 95.0, "is_premium": True},
            {"shop_id": "s1", "product_id": "P_SERVER", "product_name": "Rack Server", "category": "Electronics", "price_per_unit": 4999.0, "is_premium": True},
        ]
        offers = [
            {"id": "O_SERVER_VIP", "shop_id": "s1", "is_active": True, "title": "Electronics VIP", "discount_type": "percentage", "discount_value": 10, "offer_mode": "individual", "product_ids": ["P_SERVER"], "category": "Electronics", "target_segments": ["vip"]},
            {"id": "O_LUX_UPSELL", "shop_id": "s1", "is_active": True, "title": "Chef Saffron Upgrade", "discount_type": "percentage", "discount_value": 15, "offer_mode": "individual", "product_ids": ["P_SAFFRON"], "category": "Groceries", "target_segments": []},
        ]
        insights = [
            {
                "shop_id": "s1", "customer_id": "C_VIP_GROC", "segment": "vip",
                "value_score": 0.9, "total_spent": 400.0, "total_transactions": 20,
                "top_n_product_ids": ["P_GROC"], "favorite_category": "Groceries",
                "complementary_product_id": "P_SAFFRON",
                "category_affinity_scores": {"Groceries": 1.0},
            }
        ]
        db = _FakeOfferDB(offers=offers, products=prods, customer_insights=insights)
        res = _run_coro(OffersService(db).match_offers_to_customers("s1", "u1", enable_upsell=True))
        top_offer = res["C_VIP_GROC"][0]
        # Grocery VIP should get Chef Saffron Track B upsell at #1 rather than out-of-category Electronics!
        self.assertEqual(top_offer["id"], "O_LUX_UPSELL")
        self.assertIn("vip_upsell", top_offer["match_reasons"])

    def test_hydrate_template_fallbacks_if_blocks_and_no_none_leak(self):
        """hydrate_template must never output literal 'None', must resolve fallbacks & strip empty #if blocks."""
        tpl = (
            "Hi {{customer_name | Friend}}!\n"
            "Bulk pick: {{favorite_bulk_product | value packs}}.\n"
            "{{#if offer_list}}\n🎁 Deals:\n{{offer_list}}\n{{/if}}\n"
            "Missing typo: {{unknown_typo_xyz}}"
        )
        rendered = hydrate_template(tpl, {
            "customer_name": "Athish",
            "favorite_bulk_product": None,  # Explicitly None from MongoDB!
            "offer_list": "",
        })
        self.assertNotIn("None", rendered)
        self.assertIn("Hi Athish!", rendered)
        self.assertIn("Bulk pick: value packs.", rendered)
        self.assertNotIn("Deals:", rendered)
        self.assertIn("{{unknown_typo_xyz}}", rendered)

    def test_fixed_strategy_update_batch_and_in_place_template_update(self):
        """Fixed strategy must skip automated offer leaks; update_batch preserves offers; template update preserves id."""
        prods = [{"shop_id": "s1", "product_id": "P1", "product_name": "Coffee Beans", "category": "Bev"}]
        offers = [
            {"id": "O_AUTO", "user_id": "u1", "shop_id": "s1", "is_active": True, "title": "Automated Discount", "discount_type": "fixed", "discount_value": 50, "offer_mode": "individual", "product_ids": ["P1"], "target_segments": ["VIP"]},
        ]
        customers = [{"id": "c1", "shop_id": "s1", "user_id": "u1", "customer_id": "CUST1", "name": "Ravi", "phone": "+919000000000"}]
        insights = [{"shop_id": "s1", "customer_id": "CUST1", "segment": "vip", "favorite_bulk_product": None, "top_n_product_ids": ["P1"], "favorite_category": "Bev"}]
        db = _FakeOfferDB(offers=offers, products=prods, customer_insights=insights, customers=customers, shops=[{"id": "s1", "shop_name": "Kopi House"}])

        # In-place template create + update preserves template UUID
        tsvc = TemplateService(db)
        tpl = _run_coro(tsvc.create_template("Festive", "Hi {{customer_name}}, spotlight: {{fixed_product}} {{offer_title}}", "u1", segments=["vip", "loyal_frequent"], shop_id="s1"))
        orig_id = tpl["id"]
        updated_tpl = _run_coro(tsvc.update_template(orig_id, "u1", "Festive v2", "Hi {{customer_name}} at {{shop_name}}! Buy {{fixed_product}} ({{offer_discount | Special}}) {{favorite_bulk_product |}}", segments=["vip", "loyal_frequent"]))
        self.assertEqual(updated_tpl["id"], orig_id)

        # update_offer normalizes discount_type='fixed' -> 'flat' and target_segments=['At-Risk'] -> ['at_risk']
        upd_offer = _run_coro(OffersService(db).update_offer("O_AUTO", "u1", {"discount_type": "fixed", "target_segments": ["At-Risk"]}))
        self.assertEqual(upd_offer["discount_type"], "flat")
        self.assertEqual(upd_offer["target_segments"], ["at_risk"])

        # Fixed strategy must NOT inject "Automated Discount"
        bs = BatchService(db)
        res = _run_coro(bs.create_batch(
            customer_ids=["c1"], batch_size=10, start_time=datetime.now(timezone.utc), priority=1,
            user_id="u1", template_id=orig_id, shop_id="s1",
            offer_strategy="fixed", ai_mode=False, fixed_product="Pongal Mega Kit", fixed_discount="20% OFF",
        ))
        msg_doc = db.messages.docs[0]
        self.assertIn("Kopi House", msg_doc["message_content"])
        self.assertIn("Pongal Mega Kit", msg_doc["message_content"])
        self.assertIn("20% OFF", msg_doc["message_content"])
        self.assertNotIn("Automated Discount", msg_doc["message_content"])
        self.assertNotIn("None", msg_doc["message_content"])
        self.assertIsNone(msg_doc["offer_id"])

        # update_batch preserves fixed spotlight & offer context
        tpl2 = _run_coro(tsvc.create_template("T2", "Updated: {{fixed_product}} - {{offer_discount}}", "u1", shop_id="s1"))
        _run_coro(bs.update_batch(res["batches"][0]["id"], "u1", template_id=tpl2["id"]))
        self.assertEqual(db.messages.docs[0]["message_content"], "Updated: Pongal Mega Kit - 20% OFF")

    def test_segment_targeted_offers_do_not_leak_and_preview_exposes_insights(self):
        """Segment-restricted bundles must NOT leak to non-member segments; CustomerService merges full insights."""
        prods = [
            {"shop_id": "s1", "product_id": "P_GROC", "product_name": "Basmati Rice", "category": "Groceries"},
            {"shop_id": "s1", "product_id": "P_ELEC", "product_name": "Mouse", "category": "Electronics"},
        ]
        offers = [
            {
                "id": "VIP_BUNDLE", "shop_id": "s1", "is_active": True, "title": "VIP Ultimate Bundle",
                "discount_type": "percentage", "discount_value": 40, "offer_mode": "combined",
                "product_ids": ["P_GROC", "P_ELEC"], "category": None, "target_segments": ["vip"],
            },
            {
                "id": "GEN_GROC", "shop_id": "s1", "is_active": True, "title": "Everyday Rice Saver",
                "discount_type": "percentage", "discount_value": 10, "offer_mode": "individual",
                "product_ids": ["P_GROC"], "category": "Groceries", "target_segments": [],
            },
            {
                "id": "AT_RISK_WINBACK", "shop_id": "s1", "is_active": True, "title": "We Miss You",
                "discount_type": "percentage", "discount_value": 50, "offer_mode": "individual",
                "product_ids": [], "category": None, "target_segments": ["at_risk"],
            },
        ]
        customers = [
            {"id": "c_at", "shop_id": "s1", "user_id": "u1", "customer_id": "C_AT", "name": "AtRisk Buyer", "phone": "111"},
            {"id": "c_vip", "shop_id": "s1", "user_id": "u1", "customer_id": "C_VIP", "name": "VIP Buyer", "phone": "222"},
        ]
        insights = [
            {
                "shop_id": "s1", "customer_id": "C_AT", "segment": "at_risk",
                "top_n_product_ids": ["P_GROC", "P_ELEC"], "favorite_category": "Groceries",
                "favorite_premium_product": "Artisan Saffron", "favorite_bulk_product": "Basmati Rice",
                "recently_bought_product": "Basmati Rice", "complementary_product": "Mouse",
                "category_affinity_scores": {"Groceries": 0.7, "Electronics": 0.3},
            },
            {
                "shop_id": "s1", "customer_id": "C_VIP", "segment": "vip",
                "top_n_product_ids": ["P_GROC", "P_ELEC"], "favorite_category": "Groceries",
                "favorite_premium_product": "Artisan Saffron", "favorite_bulk_product": "Basmati Rice",
                "recently_bought_product": "Mouse", "complementary_product": "Basmati Rice",
                "category_affinity_scores": {"Groceries": 0.6, "Electronics": 0.4},
            },
        ]
        db = _FakeOfferDB(offers=offers, products=prods, customer_insights=insights, customers=customers)
        svc = OffersService(db)
        m = _run_coro(svc.match_offers_to_customers("s1", "u1", enable_upsell=True))
        # At-Risk gets AT_RISK_WINBACK + GEN_GROC, NEVER VIP_BUNDLE even though products overlap!
        at_ids = [o["id"] for o in m["C_AT"]]
        self.assertIn("AT_RISK_WINBACK", at_ids)
        self.assertIn("GEN_GROC", at_ids)
        self.assertNotIn("VIP_BUNDLE", at_ids)
        # VIP gets VIP_BUNDLE + GEN_GROC, NEVER AT_RISK_WINBACK!
        vip_ids = [o["id"] for o in m["C_VIP"]]
        self.assertIn("VIP_BUNDLE", vip_ids)
        self.assertIn("GEN_GROC", vip_ids)
        self.assertNotIn("AT_RISK_WINBACK", vip_ids)

        # Match preview exposes multi-offer stats + sample customer behavioral picks
        preview = _run_coro(svc.get_match_preview("s1", "u1", enable_upsell=True))
        self.assertEqual(preview["multi_offer_customers"], 2)
        self.assertEqual(preview["avg_offers_per_customer"], 2.0)
        self.assertEqual(len(preview["sample_customers"]), 2)
        self.assertTrue(all(sc.get("favorite_category") == "Groceries" for sc in preview["sample_customers"]))

        # CustomerService.list_customers without shop_id still merges full behavioral fields
        listed = _run_coro(CustomerService(db).list_customers("u1"))
        self.assertEqual(listed["total"], 2)
        self.assertEqual(listed["customers"][0]["favorite_premium_product"], "Artisan Saffron")
        self.assertEqual(listed["customers"][0]["favorite_bulk_product"], "Basmati Rice")


if __name__ == "__main__":
    unittest.main()
