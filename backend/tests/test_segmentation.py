"""
Verification suite for Feature 1: Adaptive Percentile RFM+B Segmentation (Option A).
Tests both pure-pandas classifier (`utils.classifier`) and full async pipeline
(`services.insights_service.recalculate_all_insights`) including shop isolation.
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from schemas import CustomerCategory  # noqa: E402
from services.insights_service import recalculate_all_insights  # noqa: E402
from utils.classifier import classify_customers_rfm, compute_dynamic_rfm_b  # noqa: E402


# ─────────────────────────────────────────────────────────────────────────────
# Minimal in-memory AsyncIO MongoDB stub for testing recalculate_all_insights
# ─────────────────────────────────────────────────────────────────────────────

class _FakeCursor:
    def __init__(self, docs):
        self._docs = docs

    def __aiter__(self):
        self._idx = 0
        return self

    async def __anext__(self):
        if self._idx >= len(self._docs):
            raise StopAsyncIteration
        val = self._docs[self._idx]
        self._idx += 1
        return val


class _FakeCollection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    @staticmethod
    def _matches(doc, filt):
        for k, v in filt.items():
            if isinstance(v, dict) and "$nin" in v:
                if doc.get(k) in v["$nin"]:
                    return False
            elif doc.get(k) != v:
                return False
        return True

    def find(self, filt=None, projection=None):
        filt = filt or {}
        matched = [dict(d) for d in self.docs if self._matches(d, filt)]
        return _FakeCursor(matched)

    async def find_one(self, filt=None, projection=None):
        filt = filt or {}
        for d in self.docs:
            if self._matches(d, filt):
                return dict(d)
        return None

    async def delete_many(self, filt):
        before = len(self.docs)
        self.docs = [d for d in self.docs if not self._matches(d, filt)]
        return type("Res", (), {"deleted_count": before - len(self.docs)})()

    async def update_many(self, filt, update):
        modified = 0
        sets = update.get("$set", {})
        for d in self.docs:
            if self._matches(d, filt):
                d.update(sets)
                modified += 1
        return type("Res", (), {"modified_count": modified})()

    async def bulk_write(self, ops, ordered=False):
        for op in ops:
            filt = op._filter
            sets = op._doc.get("$set", {})
            found = False
            for d in self.docs:
                if self._matches(d, filt):
                    d.update(sets)
                    found = True
                    break
            if not found and op._upsert:
                new_doc = dict(filt)
                new_doc.update(sets)
                self.docs.append(new_doc)
        return type("Res", (), {"upserted_count": len(ops)})()


class _FakeDB:
    def __init__(self, shops=None, products=None, transactions=None, customer_insights=None):
        self.shops = _FakeCollection(shops)
        self.products = _FakeCollection(products)
        self.transactions = _FakeCollection(transactions)
        self.customer_insights = _FakeCollection(customer_insights)


# ─────────────────────────────────────────────────────────────────────────────
# Unit Tests — Pure Engine
# ─────────────────────────────────────────────────────────────────────────────

class TestDynamicSegmentationEngine(unittest.TestCase):

    def test_high_value_boutique_shopper_not_trapped_in_boring(self):
        """High-spend recent non-bulk shoppers (formerly 21-state Boring trap) must not be Boring."""
        rows = [
            # 10 baseline low-spend customers
            *[{"customer_id": f"LOW_{i}", "recency_days": 5 + i * 5, "frequency": 2, "monetary": 100 + i * 20, "bulkiness": 2.0}
              for i in range(10)],
            # High-spend, recent, single-item boutique buyer (old R=5, F=1, M=5 -> Total=11 -> Boring!)
            {"customer_id": "BOUTIQUE_SINGLE", "recency_days": 1, "frequency": 1, "monetary": 50000.0, "bulkiness": 1.0},
            # High-spend, mid-frequency buyer (old R=4, F=3, M=4 -> Total=11, f<m -> Boring!)
            {"customer_id": "HIGH_MID_FREQ", "recency_days": 3, "frequency": 3, "monetary": 25000.0, "bulkiness": 1.5},
        ]
        df = pd.DataFrame(rows)
        scored, _ = compute_dynamic_rfm_b(df)
        seg_map = dict(zip(scored["customer_id"], scored["segment"]))

        self.assertNotEqual(seg_map["BOUTIQUE_SINGLE"], CustomerCategory.BORING.value)
        self.assertIn(seg_map["HIGH_MID_FREQ"], {CustomerCategory.VIP.value, CustomerCategory.LOYAL_FREQUENT.value})

    def test_healthy_store_paradox_zero_false_at_risk(self):
        """When all customers bought in last 5 days and store gap is 10d, 0 should be flagged At-Risk."""
        df = pd.DataFrame([
            {"customer_id": f"C{i}", "recency_days": i % 6, "frequency": 4 + (i % 5), "monetary": 500 + i * 100, "bulkiness": 2 + (i % 3)}
            for i in range(20)
        ])
        scored, diag = compute_dynamic_rfm_b(df, g_store=10.0)
        at_risk_count = int((scored["segment"] == CustomerCategory.AT_RISK.value).sum())
        self.assertEqual(at_risk_count, 0)
        self.assertGreaterEqual(diag["base_churn_threshold_days"], 20.0)

    def test_zero_variance_and_single_customer_never_crash(self):
        """N=1 and all-identical rows must not crash and must not crown a 1-visit customer VIP."""
        # N = 1
        one_df = pd.DataFrame([{"customer_id": "ONLY", "recency_days": 0, "frequency": 1, "monetary": 50.0, "bulkiness": 1.0}])
        res1, _ = compute_dynamic_rfm_b(one_df)
        self.assertEqual(res1.iloc[0]["segment"], CustomerCategory.BORING.value)

        # N = 8 identical tied rows (0 days recency, freq 1)
        tied_df = pd.DataFrame([
            {"customer_id": f"T{i}", "recency_days": 0, "frequency": 1, "monetary": 100.0, "bulkiness": 2.0}
            for i in range(8)
        ])
        res_tied, _ = compute_dynamic_rfm_b(tied_df)
        self.assertTrue((res_tied["r_score"] == 3).all())
        self.assertEqual(int((res_tied["segment"] == CustomerCategory.AT_RISK.value).sum()), 0)

    def test_whale_outlier_does_not_corrupt_bulk_threshold(self):
        """Adding an extreme 5000-unit whale must not knock normal top-quartile bulk buyers out."""
        base = [
            {"customer_id": f"N{i}", "recency_days": 4, "frequency": 2, "monetary": 400 + i * 20, "bulkiness": 2.0}
            for i in range(15)
        ] + [
            {"customer_id": f"BULK_{i}", "recency_days": 5, "frequency": 2, "monetary": 1200, "bulkiness": 12.0 + i}
            for i in range(5)
        ]
        res_clean, _ = compute_dynamic_rfm_b(pd.DataFrame(base))
        clean_bulks = {r["customer_id"] for _, r in res_clean.iterrows() if r["segment"] == CustomerCategory.POTENTIAL_BULK.value}
        self.assertTrue({"BULK_0", "BULK_1", "BULK_2"}.issubset(clean_bulks))

        # Inject extreme 5000-unit whale (would blow up mean from ~4.5 to ~242!)
        with_whale = base + [{"customer_id": "WHALE", "recency_days": 4, "frequency": 2, "monetary": 99999, "bulkiness": 5000.0}]
        res_whale, _ = compute_dynamic_rfm_b(pd.DataFrame(with_whale))
        whale_bulks = {r["customer_id"] for _, r in res_whale.iterrows() if r["segment"] == CustomerCategory.POTENTIAL_BULK.value}
        self.assertTrue({"BULK_0", "BULK_1", "BULK_2"}.issubset(whale_bulks))

    def test_workspace_csvs_accuracy(self):
        """Verify Option A on real workspace datasets (transactions.csv and test_csv)."""
        test_csv_path = REPO_ROOT / "test_csv"
        if test_csv_path.exists():
            df = pd.read_csv(test_csv_path)
            mapping = {
                "name": "Full_Name",
                "phone": "Mobile_No",
                "purchase_count": "Purchase Count",
                "total_spent": "Total Spent",
                "last_transaction_date": "Txn_Date",
                "total_quantity": "Total Items Quantity",
            }
            res, counts, info = classify_customers_rfm(df, column_mapping=mapping)
            self.assertEqual(sum(counts.values()), 1000)
            self.assertIn("Adaptive Percentile", info["method"])
            # Zero high-spend recent shoppers trapped in Boring
            trapped = res[(res["segment"] == "boring") & (res["r_score"] >= 4) & (res["m_score"] >= 4)]
            self.assertEqual(len(trapped), 0)


def _run_coro(coro):
    """Run an async coroutine without creating an OS event-loop socketpair."""
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


# ─────────────────────────────────────────────────────────────────────────────
# Integration Tests — Async Insights Pipeline + Multi-Row Basket + Shop Isolation
# ─────────────────────────────────────────────────────────────────────────────

class TestInsightsServiceIntegration(unittest.TestCase):

    def test_multi_row_visit_bulkiness_and_previous_segment_velocity(self):
        """Verify bulkiness = total_qty / unique_visit_days and previous_segment tracking."""
        base_dt = datetime(2026, 6, 20, 10, 0, 0)
        txs = [
            # Multi-row single visit: 6 rows on same day, qty 2 each -> 12 items in 1 visit (bulkiness = 12, NOT 2!)
            *[
                {
                    "shop_id": "shop_1",
                    "customer_id": "C_BASKET",
                    "product_id": f"P{i}",
                    "category": "Groceries",
                    "purchase_date": base_dt,
                    "purchase_qty": 2,
                    "total_amount": 50.0,
                }
                for i in range(6)
            ],
            # Regular frequent customers
            *[
                {
                    "shop_id": "shop_1",
                    "customer_id": "C_VIP",
                    "product_id": "P0",
                    "category": "Groceries",
                    "purchase_date": base_dt - timedelta(days=d * 3),
                    "purchase_qty": 2,
                    "total_amount": 500.0,
                }
                for d in range(8)
            ],
            # Previously VIP, now 60 days cold -> must transition to At-Risk with segment_changed=True
            {
                "shop_id": "shop_1",
                "customer_id": "C_LAPSED",
                "product_id": "P0",
                "category": "Groceries",
                "purchase_date": base_dt - timedelta(days=60),
                "purchase_qty": 1,
                "total_amount": 200.0,
            },
            # Low baseline shopper
            {
                "shop_id": "shop_1",
                "customer_id": "C_LOW",
                "product_id": "P1",
                "category": "Groceries",
                "purchase_date": base_dt - timedelta(days=5),
                "purchase_qty": 1,
                "total_amount": 20.0,
            },
        ]
        prods = [
            {"shop_id": "shop_1", "product_id": f"P{i}", "product_name": f"Item {i}", "category": "Groceries", "price_per_unit": 25.0}
            for i in range(6)
        ]
        old_insights = [
            {"shop_id": "shop_1", "customer_id": "C_LAPSED", "segment": "vip"},
            {"shop_id": "shop_1", "customer_id": "C_ABSENT", "segment": "vip"},
        ]
        db = _FakeDB(
            shops=[{"id": "shop_1", "upload_cycle": "monthly"}],
            products=prods,
            transactions=txs,
            customer_insights=old_insights,
        )

        count = _run_coro(recalculate_all_insights(db, "shop_1"))
        self.assertEqual(count, 4)

        by_id = {d["customer_id"]: d for d in db.customer_insights.docs}
        self.assertEqual(by_id["C_BASKET"]["bulkiness"], 12.0)
        self.assertEqual(by_id["C_BASKET"]["frequency"], 1)
        self.assertEqual(by_id["C_LAPSED"]["previous_segment"], "vip")
        self.assertEqual(by_id["C_LAPSED"]["segment"], CustomerCategory.AT_RISK.value)
        self.assertTrue(by_id["C_LAPSED"]["segment_changed"])
        self.assertEqual(by_id["C_ABSENT"]["segment"], CustomerCategory.DORMANT.value)

    def test_single_shop_isolation(self):
        """Same customer_id in Shop A and Shop B must be segmented independently with zero leakage."""
        base_dt = datetime(2026, 6, 20, 10, 0, 0)
        txs = [
            # Shop A: C_SHARED is a top VIP (10 recent high-spend visits) vs low shoppers
            *[
                {"shop_id": "shop_A", "customer_id": "C_SHARED", "product_id": "PA1", "category": "CatA",
                 "purchase_date": base_dt - timedelta(days=d), "purchase_qty": 2, "total_amount": 1000.0}
                for d in range(10)
            ],
            {"shop_id": "shop_A", "customer_id": "A_LOW1", "product_id": "PA1", "category": "CatA",
             "purchase_date": base_dt - timedelta(days=20), "purchase_qty": 1, "total_amount": 10.0},
            {"shop_id": "shop_A", "customer_id": "A_LOW2", "product_id": "PA1", "category": "CatA",
             "purchase_date": base_dt - timedelta(days=25), "purchase_qty": 1, "total_amount": 15.0},

            # Shop B: C_SHARED visited once 90 days ago for 20; B_VIP is active VIP
            {"shop_id": "shop_B", "customer_id": "C_SHARED", "product_id": "PB1", "category": "CatB",
             "purchase_date": base_dt - timedelta(days=90), "purchase_qty": 1, "total_amount": 20.0},
            *[
                {"shop_id": "shop_B", "customer_id": "B_VIP", "product_id": "PB1", "category": "CatB",
                 "purchase_date": base_dt - timedelta(days=d), "purchase_qty": 5, "total_amount": 800.0}
                for d in range(8)
            ],
            {"shop_id": "shop_B", "customer_id": "B_MID", "product_id": "PB1", "category": "CatB",
             "purchase_date": base_dt - timedelta(days=2), "purchase_qty": 2, "total_amount": 200.0},
        ]
        prods = [
            {"shop_id": "shop_A", "product_id": "PA1", "product_name": "Prod A", "category": "CatA", "price_per_unit": 50.0},
            {"shop_id": "shop_B", "product_id": "PB1", "product_name": "Prod B", "category": "CatB", "price_per_unit": 50.0},
        ]
        db = _FakeDB(
            shops=[{"id": "shop_A", "upload_cycle": "monthly"}, {"id": "shop_B", "upload_cycle": "monthly"}],
            products=prods,
            transactions=txs,
        )

        _run_coro(recalculate_all_insights(db, "shop_A"))
        _run_coro(recalculate_all_insights(db, "shop_B"))

        ins_a = {d["customer_id"]: d for d in db.customer_insights.docs if d["shop_id"] == "shop_A"}
        ins_b = {d["customer_id"]: d for d in db.customer_insights.docs if d["shop_id"] == "shop_B"}

        self.assertEqual(ins_a["C_SHARED"]["segment"], CustomerCategory.VIP.value)
        self.assertEqual(ins_b["C_SHARED"]["segment"], CustomerCategory.BORING.value)
        self.assertEqual(ins_a["C_SHARED"]["monetary"], 10000.0)
        self.assertEqual(ins_b["C_SHARED"]["monetary"], 20.0)

    def test_workspace_transactions_csv_end_to_end(self):
        """Run full insights pipeline on workspace transactions.csv + product_master.csv."""
        tx_path = REPO_ROOT / "transactions.csv"
        prod_path = REPO_ROOT / "product_master.csv"
        if not (tx_path.exists() and prod_path.exists()):
            self.skipTest("Workspace CSVs not present")

        tx_df = pd.read_csv(tx_path)
        prod_df = pd.read_csv(prod_path)
        prod_cat = dict(zip(prod_df["product_id"], prod_df["category"]))

        tx_docs = [
            {
                "shop_id": "demo_shop",
                "customer_id": str(r["customer_id"]),
                "product_id": str(r["product_id"]),
                "category": prod_cat.get(r["product_id"], "Unknown"),
                "purchase_date": pd.to_datetime(r["purchase_date"]),
                "purchase_qty": int(r["quantity"]),
                "total_amount": float(r["amount"]),
            }
            for _, r in tx_df.iterrows()
        ]
        prod_docs = [
            {
                "shop_id": "demo_shop",
                "product_id": str(r["product_id"]),
                "product_name": str(r["product_name"]),
                "category": str(r["category"]),
                "price_per_unit": float(r["price"]),
            }
            for _, r in prod_df.iterrows()
        ]
        db = _FakeDB(
            shops=[{"id": "demo_shop", "upload_cycle": "monthly"}],
            products=prod_docs,
            transactions=tx_docs,
        )
        count = _run_coro(recalculate_all_insights(db, "demo_shop"))
        self.assertEqual(count, 10)
        by_id = {d["customer_id"]: d["segment"] for d in db.customer_insights.docs}
        self.assertEqual(by_id["CUST0001"], "vip")
        self.assertEqual(by_id["CUST0002"], "vip")
        self.assertEqual(by_id["CUST0003"], "loyal_frequent")
        self.assertEqual(by_id["CUST0004"], "loyal_frequent")
        self.assertEqual(by_id["CUST0005"], "potential_bulk")
        self.assertEqual(by_id["CUST0006"], "potential_bulk")
        self.assertEqual(by_id["CUST0007"], "at_risk")
        self.assertEqual(by_id["CUST0008"], "at_risk")
        self.assertEqual(by_id["CUST0009"], "boring")
        self.assertEqual(by_id["CUST0010"], "boring")


if __name__ == "__main__":
    unittest.main()
