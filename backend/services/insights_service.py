"""
Customer Insights Service
==========================
Computes and caches ALL derived customer intelligence in one place:
  - Level 1: RFM scores + segment classification
  - Level 2: Behavioral profiling (favorite_category, premium/bulk products, etc.)

The customer_insights collection is the SINGLE SOURCE OF TRUTH for all computed
customer data. It can be safely deleted and regenerated from raw transactions.

Per schema spec:
  - Reads 'purchase_qty' and 'total_amount' from transactions (renamed fields)
  - Stores 'recency_days' (renamed from 'recency')
  - Stores 'updated_at' timestamp
  - Does NOT write back to customers collection (customers = identity only)

Usage:
    await recalculate_all_insights(db, shop_id)
"""
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

import numpy as np
import pandas as pd
from motor.motor_asyncio import AsyncIOMotorDatabase

from utils.level2_profiler import build_customer_profiles
from utils.classifier import compute_dynamic_rfm_b
from schemas import CustomerCategory

logger = logging.getLogger(__name__)


async def recalculate_all_insights(
    db: AsyncIOMotorDatabase,
    shop_id: str,
    reference_date: Optional[pd.Timestamp] = None,
) -> int:
    """
    Master insight computation pipeline.

    Steps:
        1. Load all transactions for the shop into RAM.
        2. Load all products for the shop.
        3. Compute foundational metrics per customer_id (R, F, M, qty, purchase_count).
        4. Run Level 1 RFM quintile scoring + waterfall segmentation.
        5. Run Level 2 behavioral profiling (category affinity, premium/bulk picks).
        6. Merge both into a single document per customer and upsert into customer_insights.

    Returns:
        Number of customer insight documents written.
    """
    # ── Step 1: Load transactions ──────────────────────────────────────────
    tx_cursor = db.transactions.find({"shop_id": shop_id}, {"_id": 0})
    tx_rows = [doc async for doc in tx_cursor]

    if not tx_rows:
        logger.warning(f"[Insights] No transactions found for shop {shop_id}")
        # Clear stale insights if transactions were removed
        await db.customer_insights.delete_many({"shop_id": shop_id})
        return 0

    tx_df = pd.DataFrame(tx_rows)
    tx_df["purchase_date"] = pd.to_datetime(tx_df["purchase_date"], errors="coerce")
    tx_df = tx_df.dropna(subset=["purchase_date"])

    # ── Support both old field names (quantity/amount) and new spec names (purchase_qty/total_amount)
    # This ensures the pipeline works regardless of which upload version created the transactions.
    if "purchase_qty" in tx_df.columns:
        tx_df["quantity"] = pd.to_numeric(tx_df["purchase_qty"], errors="coerce").fillna(1).astype(int)
    elif "quantity" in tx_df.columns:
        tx_df["quantity"] = pd.to_numeric(tx_df["quantity"], errors="coerce").fillna(1).astype(int)
    else:
        tx_df["quantity"] = 1

    if "total_amount" in tx_df.columns:
        tx_df["amount"] = pd.to_numeric(tx_df["total_amount"], errors="coerce").fillna(0)
    elif "amount" in tx_df.columns:
        tx_df["amount"] = pd.to_numeric(tx_df["amount"], errors="coerce").fillna(0)
    else:
        tx_df["amount"] = 0

    if tx_df.empty:
        await db.customer_insights.delete_many({"shop_id": shop_id})
        return 0

    # ── Step 2: Load products ──────────────────────────────────────────────
    prod_cursor = db.products.find(
        {"shop_id": shop_id},
        {"_id": 0, "product_id": 1, "product_name": 1, "category": 1,
         "price_per_unit": 1, "price": 1, "unit": 1,
         "is_premium": 1, "is_bulk": 1, "product_type": 1},
    )
    prod_rows = [doc async for doc in prod_cursor]
    products_df = pd.DataFrame(prod_rows) if prod_rows else pd.DataFrame(
        columns=["product_id", "product_name", "category", "price_per_unit", "product_type"]
    )

    # Normalise price column: support both price_per_unit (new) and price (legacy)
    if "price_per_unit" in products_df.columns:
        products_df["price"] = pd.to_numeric(products_df["price_per_unit"], errors="coerce").fillna(0)
    elif "price" not in products_df.columns:
        products_df["price"] = 0

    # ── Step 3: Compute foundational metrics per customer (strictly shop-scoped) ──
    shop_doc = await db.shops.find_one({"id": shop_id}, {"_id": 0, "upload_cycle": 1})
    upload_cycle = (shop_doc or {}).get("upload_cycle", "monthly")

    tx_max = tx_df["purchase_date"].max()
    if pd.isna(tx_max):
        tx_max = pd.Timestamp.now()
    today = reference_date if (reference_date is not None and not pd.isna(reference_date)) else tx_max

    # Track data staleness honestly without distorting historical CSV snapshots
    now_naive = pd.Timestamp.now(tz="UTC").tz_localize(None)
    tx_max_naive = tx_max.tz_localize(None) if getattr(tx_max, "tzinfo", None) is not None else tx_max
    data_staleness_days = max(0, int((now_naive - tx_max_naive).days))
    snapshot_date_iso = tx_max_naive.isoformat()

    agg_df = tx_df.groupby("customer_id").agg(
        recency_date=("purchase_date", "max"),
        frequency=("purchase_date", lambda x: x.dt.date.nunique()),
        monetary=("amount", "sum"),
        purchase_count=("purchase_date", "count"),  # total transaction rows
        total_quantity=("quantity", "sum"),
    ).reset_index()

    agg_df["recency_days"] = (today - agg_df["recency_date"]).dt.days.clip(lower=0)
    agg_df["recency_raw"] = agg_df["recency_days"]

    # Bulkiness = avg items per unique visit day (not per CSV line item)
    agg_df["bulkiness"] = (
        agg_df["total_quantity"] / agg_df["frequency"].clip(lower=1)
    ).fillna(0)

    # Compute Inter-Purchase Time (IPT) gaps from real repeat visit dates
    cust_gaps: Dict[str, float] = {}
    all_gaps: List[int] = []
    for cid, grp in tx_df.groupby("customer_id"):
        dates = sorted(grp["purchase_date"].dt.normalize().unique())
        if len(dates) >= 2:
            diffs = [int((dates[k] - dates[k - 1]).days) for k in range(1, len(dates))]
            pos_diffs = [d for d in diffs if d > 0]
            if pos_diffs:
                all_gaps.extend(pos_diffs)
                cust_gaps[str(cid)] = float(np.median(pos_diffs))
    g_store = float(np.median(all_gaps)) if all_gaps else None

    # Fetch old insights BEFORE segmentation so previous_segment churn velocity works
    old_insights_cursor = db.customer_insights.find(
        {"shop_id": shop_id}, {"customer_id": 1, "segment": 1}
    )
    old_segments = {doc["customer_id"]: doc.get("segment") async for doc in old_insights_cursor}
    agg_df["previous_segment"] = agg_df["customer_id"].astype(str).map(old_segments)

    # ── Step 4: Level 1 — Dynamic Percentile RFM+B Scoring & Segmentation ──
    agg_df, seg_meta = compute_dynamic_rfm_b(
        agg_df,
        cust_gaps=cust_gaps,
        g_store=g_store,
        upload_cycle=upload_cycle,
    )

    # ── Step 5: Level 2 — Behavioral Profiling ────────────────────────────
    # Build segment_map so profiler can compute dynamic top_n per segment
    segment_map = dict(zip(agg_df["customer_id"].astype(str), agg_df["segment"]))
    behavior_docs = build_customer_profiles(
        tx_df=tx_df,
        products_df=products_df,
        shop_id=shop_id,
        today=today,
        segment_map=segment_map,
    )

    # Index behavior by customer_id for fast merge
    behavior_map: Dict[str, Dict] = {}
    for bdoc in behavior_docs:
        behavior_map[bdoc["customer_id"]] = bdoc

    # ── Step 6: Merge & Persist ────────────────────────────────────────────
    now_iso = datetime.now(timezone.utc).isoformat()
    insight_docs: List[Dict[str, Any]] = []

    from pymongo import UpdateOne
    ops = []
    active_ids = []

    for _, row in agg_df.iterrows():
        cust_id = str(row["customer_id"])
        behavior = behavior_map.get(cust_id, {})

        doc = {
            "shop_id": shop_id,
            "customer_id": cust_id,

            # ── Level 1 — RFM ──
            "recency_days": int(row["recency_days"]),    # renamed per spec (was 'recency')
            "frequency": int(row["frequency"]),
            "monetary": float(row["monetary"]),
            "purchase_count": int(row["purchase_count"]),
            "total_quantity": int(row["total_quantity"]),
            "bulkiness": round(float(row["bulkiness"]), 4),

            # ── Level 1 Scores & Dynamic Percentiles ──
            "r_score": int(row["r_score"]),
            "f_score": int(row["f_score"]),
            "m_score": int(row["m_score"]),
            "b_score": int(row["b_score"]),
            "rfm_score": int(row["rfm_score"]),
            "p_r": round(float(row["p_r"]), 4),
            "p_f": round(float(row["p_f"]), 4),
            "p_m": round(float(row["p_m"]), 4),
            "p_b": round(float(row["p_b"]), 4),
            "value_score": round(float(row["value_score"]), 4),
            "churn_threshold_days": float(row["churn_threshold_days"]),
            "is_churning": bool(row["is_churning"]),
            "segment": row["segment"],
            "previous_segment": row["previous_segment"],
            "segment_changed": (row["previous_segment"] != row["segment"]) if row["previous_segment"] else False,

            # ── Level 2 Classifications ──
            "favorite_category": behavior.get("favorite_category"),
            "favorite_premium_product": behavior.get("favorite_premium_product"),
            "favorite_bulk_product": behavior.get("favorite_bulk_product"),
            "second_favorite_premium_product": behavior.get("second_favorite_premium_product"),
            "recently_bought_product": behavior.get("recently_bought_product"),
            "complementary_product": behavior.get("complementary_product"),

            # ── Matching Engine Fields ──
            "favorite_premium_product_id": behavior.get("favorite_premium_product_id"),
            "favorite_bulk_product_id": behavior.get("favorite_bulk_product_id"),
            "complementary_product_id": behavior.get("complementary_product_id"),
            "top_n_product_ids": behavior.get("top_n_product_ids", []),

            # ── Analytics extras ──
            "category_affinity_scores": behavior.get("category_affinity_scores", {}),
            "fav_items": behavior.get("fav_items", []),
            "recent_purchases": behavior.get("recent_purchases", []),
            "top_categories": behavior.get("top_categories", []),
            "total_spent": behavior.get("total_spent", float(row["monetary"])),
            "total_transactions": behavior.get("total_transactions", int(row["purchase_count"])),
            "last_purchase_date": behavior.get("last_purchase_date"),

            # ── Metadata ──
            "snapshot_date": snapshot_date_iso,
            "data_staleness_days": data_staleness_days,
            "segmentation_method": seg_meta.get("method", "Adaptive Percentile RFM+B (Option A)"),
            "last_calculated_at": now_iso,
            "updated_at": now_iso,                        # NEW per spec
        }
        insight_docs.append(doc)
        active_ids.append(cust_id)
        
        ops.append(
            UpdateOne(
                {"shop_id": shop_id, "customer_id": cust_id},
                {"$set": doc},
                upsert=True
            )
        )

    # BUG #1 FIX: Use upsert instead of atomic replace to avoid silent data loss
    if ops:
        await db.customer_insights.bulk_write(ops, ordered=False)
        
    # Mark absent customers as dormant
    if active_ids:
        await db.customer_insights.update_many(
            {"shop_id": shop_id, "customer_id": {"$nin": active_ids}},
            {"$set": {"segment": CustomerCategory.DORMANT.value, "updated_at": now_iso}}
        )

    logger.info(
        f"[Insights] Upserted {len(insight_docs)} active customer insights for shop {shop_id}. Absent customers marked as dormant."
    )

    # NOTE: We do NOT write back to customers collection.
    # Per schema spec: customers = identity only (name, phone, city, etc.)
    # All RFM / segment data lives exclusively in customer_insights.
    # batch_service.py already has an insights_segment_map fallback that reads
    # directly from customer_insights for priority routing.

    return len(insight_docs)


async def migrate_behavior_to_insights(db: AsyncIOMotorDatabase) -> Dict[str, Any]:
    """
    One-time migration: copies all behavioral fields from the legacy
    customer_behavior_map collection into customer_insights.
    After successful migration, drops customer_behavior_map.
    """
    # Check if the old collection exists and has documents
    collections = await db.list_collection_names()
    if "customer_behavior_map" not in collections:
        logger.info("[Migration] customer_behavior_map collection does not exist. Skipping migration.")
        return {"migrated": 0, "status": "skipped_no_collection"}

    count = await db.customer_behavior_map.count_documents({})
    if count == 0:
        logger.info("[Migration] customer_behavior_map is empty. Dropping empty collection.")
        try:
            await db.customer_behavior_map.drop()
            logger.info("[Migration] customer_behavior_map collection dropped.")
        except Exception as e:
            logger.error(f"[Migration] Failed to drop customer_behavior_map: {e}")
        return {"migrated": 0, "status": "dropped_empty"}

    logger.info(f"[Migration] Starting migration of {count} documents from customer_behavior_map to customer_insights...")

    from pymongo import UpdateOne
    ops = []
    migrated_count = 0

    cursor = db.customer_behavior_map.find({})
    async for bdoc in cursor:
        shop_id = bdoc.get("shop_id")
        customer_id = bdoc.get("customer_id")
        if not shop_id or not customer_id:
            continue

        # Prepare update doc with all behavioral fields
        set_fields = {}
        behavioral_keys = [
            "favorite_category", "favorite_premium_product", "favorite_bulk_product",
            "second_favorite_premium_product", "recently_bought_product", "complementary_product",
            "category_affinity_scores", "fav_items", "recent_purchases", "top_categories",
            "total_spent", "total_transactions", "last_purchase_date"
        ]
        for key in behavioral_keys:
            if key in bdoc and bdoc[key] is not None:
                set_fields[key] = bdoc[key]

        if not set_fields:
            continue

        ops.append(
            UpdateOne(
                {"shop_id": shop_id, "customer_id": customer_id},
                {
                    "$set": set_fields,
                    "$setOnInsert": {
                        "segment": bdoc.get("segment", "boring"),
                        "recency_days": 0,
                        "frequency": 1,
                        "monetary": float(bdoc.get("total_spent", 0)),
                        "purchase_count": int(bdoc.get("total_transactions", 1)),
                        "total_quantity": 1,
                        "r_score": 3,
                        "f_score": 3,
                        "m_score": 3,
                        "b_score": 3,
                        "rfm_score": 9,
                        "last_calculated_at": datetime.now(timezone.utc).isoformat(),
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                },
                upsert=True
            )
        )
        migrated_count += 1

    if ops:
        await db.customer_insights.bulk_write(ops, ordered=False)
        logger.info(f"[Migration] Successfully migrated {migrated_count} documents to customer_insights.")

    # Drop the collection
    try:
        await db.customer_behavior_map.drop()
        logger.info("[Migration] Legacy customer_behavior_map collection dropped successfully.")
    except Exception as e:
        logger.error(f"[Migration] Failed to drop customer_behavior_map after migration: {e}")
        return {"migrated": migrated_count, "status": f"migration_done_drop_failed: {e}"}

    return {"migrated": migrated_count, "status": "completed"}
