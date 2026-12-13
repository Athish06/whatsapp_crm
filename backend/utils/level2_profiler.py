"""
Level 2 Behavioral Profiler
============================
Computes 8 per-customer template variables from transaction + product data:

    {{favorite_category}}              - Weighted affinity score (spend 50%, freq 30%, recency 20%)
    {{favorite_premium_product}}       - Highest-spend premium product in favorite_category
    {{favorite_bulk_product}}          - Highest total-quantity bulk product across all purchases
    {{second_favorite_premium_product}}- Second-highest-spend premium product
    {{recently_bought_product}}        - Product from the most recent transaction
    {{complementary_product}}          - Most co-purchased product alongside top premium/bulk product

All logic is pure pandas — no DB access here. The transaction_service passes
pre-loaded DataFrames and calls build_customer_profiles(), which returns a
list of dicts ready for insertion into customer_insights.
"""

import math
import re
import logging
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Any, Optional, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 1. PRODUCT STRATEGY — Premium & Bulk Detection
# ---------------------------------------------------------------------------

BULK_KEYWORDS = re.compile(
    r"\b(?:kg|kgs|ltr|litre|litres|pack|bundle|combo|family|jar|tin|sack|dozen|bulk|pouch|bag|box|crate|carton)\b",
    re.IGNORECASE,
)

BULK_UNIT_KEYWORDS = re.compile(
    r"\b(?:kg|kgs|ltr|litre|litres|dozen|sack)\b", re.IGNORECASE
)

# ---------------------------------------------------------------------------
# Dynamic Top N products per segment (for offer matching engine)
# ---------------------------------------------------------------------------
TOP_N_BY_SEGMENT = {
    "vip":            8,
    "loyal_frequent": 10,
    "at_risk":        5,
    "potential_bulk":  5,
    "boring":         5,
    "dormant":        5,
}
DEFAULT_TOP_N = 5


def tag_premium_products(products_df: pd.DataFrame) -> pd.DataFrame:
    """
    Mark each product as is_premium and is_luxury.

    Premium rule (per category):
        is_premium = price >= category_quantile(0.80) (when category has >=2 distinct prices)
                     OR product_type == "premium"

    Luxury rule (global):
        is_luxury = price in top 5% of entire store
    """
    df = products_df.copy()
    if df.empty:
        df["is_premium"] = False
        df["is_luxury"] = False
        return df

    # Support price_per_unit (spec name), price, and unit_price (legacy names)
    if "price_per_unit" in df.columns:
        df["price"] = pd.to_numeric(df["price_per_unit"], errors="coerce").fillna(0)
    elif "price" in df.columns:
        df["price"] = pd.to_numeric(df["price"], errors="coerce").fillna(0)
    elif "unit_price" in df.columns:
        df["price"] = pd.to_numeric(df["unit_price"], errors="coerce").fillna(0)
    else:
        df["price"] = 0

    cat_q80 = df.groupby("category")["price"].transform(lambda s: s.quantile(0.80))
    cat_nunique = df.groupby("category")["price"].transform("nunique")

    prod_type_prem = (df.get("product_type") == "premium") if "product_type" in df.columns else pd.Series(False, index=df.index)
    heuristic_premium = ((df["price"] >= cat_q80) & (cat_nunique > 1) & (df["price"] > 0)) | prod_type_prem

    # If is_premium already exists (e.g. loaded from MongoDB with manual overrides), respect it!
    if "is_premium" in df.columns:
        df["is_premium"] = df["is_premium"].where(df["is_premium"].notna(), heuristic_premium).astype(bool)
    else:
        df["is_premium"] = heuristic_premium.astype(bool)

    # --- global luxury: top 5% ---
    luxury_cutoff = df["price"].quantile(0.95)
    df["is_luxury"] = (df["price"] >= luxury_cutoff) & (df["price"] > 0)

    return df


def tag_bulk_products(products_df: pd.DataFrame) -> pd.DataFrame:
    """
    Mark each product as is_bulk using a hybrid rule:
        is_bulk = keyword_match OR unit_is_bulk OR quantity_per_unit > 5 OR product_type == "bulk"
    """
    df = products_df.copy()
    if df.empty:
        df["is_bulk"] = False
        return df
    name_col = _find_col(df, ["product_name", "name", "item_name"], "")
    unit_col = _find_col(df, ["unit", "uom", "unit_of_measure"], "")
    qty_col = _find_col(df, ["quantity_per_unit", "qty_per_unit", "units_per_pack"], "")

    name_bulk = df[name_col].astype(str).str.contains(BULK_KEYWORDS) if name_col else pd.Series(False, index=df.index)
    unit_bulk = df[unit_col].astype(str).str.contains(BULK_UNIT_KEYWORDS) if unit_col else pd.Series(False, index=df.index)
    qty_bulk = (pd.to_numeric(df[qty_col], errors="coerce").fillna(0) > 5) if qty_col else pd.Series(False, index=df.index)
    
    prod_type_bulk = (df.get("product_type") == "bulk") if "product_type" in df.columns else pd.Series(False, index=df.index)

    heuristic_bulk = name_bulk | unit_bulk | qty_bulk | prod_type_bulk
    
    if "is_bulk" in df.columns:
        df["is_bulk"] = df["is_bulk"].where(df["is_bulk"].notna(), heuristic_bulk).astype(bool)
    else:
        df["is_bulk"] = heuristic_bulk.astype(bool)
        
    return df



# ---------------------------------------------------------------------------
# 2. BEHAVIORAL MAPPING — Normalized Smooth Category Affinity
# ---------------------------------------------------------------------------

HALF_LIFE_DAYS = 30.0
DECAY_LAMBDA = math.log(2.0) / HALF_LIFE_DAYS


def _recency_weight(days: float) -> float:
    """Smooth exponential half-life decay weight in (0, 1]."""
    return math.exp(-DECAY_LAMBDA * max(0.0, float(days)))


def compute_category_affinity(
    cust_df: pd.DataFrame,
    today: pd.Timestamp,
) -> Dict[str, float]:
    """
    Convex-combination category affinity:
      Affinity(C) = 0.5 * spend_ratio(C) + 0.3 * freq_ratio(C) + 0.2 * recency_share(C)

    All three components are normalized to [0, 1] so sum(Affinity(C)) == 1.0.
    """
    if cust_df.empty:
        return {}

    total_spend = float(cust_df["amount"].sum())
    total_txn = len(cust_df)

    cust_df = cust_df.copy()
    cust_df["days_ago"] = (today - cust_df["purchase_date"]).dt.days.clip(lower=0)
    cust_df["rec_w"] = cust_df["days_ago"].apply(_recency_weight)
    total_rec_w = float(cust_df["rec_w"].sum())

    scores: Dict[str, float] = {}
    for cat, cat_df in cust_df.groupby("category"):
        spend_ratio = float(cat_df["amount"].sum()) / total_spend if total_spend > 0 else 0.0
        freq_ratio = len(cat_df) / total_txn if total_txn > 0 else 0.0
        recency_share = float(cat_df["rec_w"].sum()) / total_rec_w if total_rec_w > 0 else 0.0

        affinity = 0.5 * spend_ratio + 0.3 * freq_ratio + 0.2 * recency_share
        scores[str(cat)] = round(affinity, 4)

    return scores


# ---------------------------------------------------------------------------
# 3. PER-CUSTOMER PRODUCT VARIABLES
# ---------------------------------------------------------------------------

def _best_premium(
    cust_df: pd.DataFrame,
    product_flags: Dict[str, Dict],
    favorite_category: Optional[str],
    exclude_product: Optional[str] = None,
) -> Optional[str]:
    """Return product_name with highest spend where is_premium=True."""
    prem = cust_df[
        cust_df["product_id"].map(lambda p: product_flags.get(p, {}).get("is_premium", False))
    ]
    if favorite_category:
        prem_cat = prem[prem["category"] == favorite_category]
        if not prem_cat.empty:
            prem = prem_cat

    if exclude_product:
        prem = prem[prem["product_id"] != exclude_product]

    if prem.empty:
        return None

    best_pid = prem.groupby("product_id")["amount"].sum().idxmax()
    return product_flags.get(best_pid, {}).get("product_name", best_pid)


def _best_bulk(
    cust_df: pd.DataFrame,
    product_flags: Dict[str, Dict],
) -> Optional[str]:
    """Return product_name with highest total quantity where is_bulk=True."""
    bulk = cust_df[
        cust_df["product_id"].map(lambda p: product_flags.get(p, {}).get("is_bulk", False))
    ]
    if bulk.empty:
        return None

    best_pid = bulk.groupby("product_id")["quantity"].sum().idxmax()
    return product_flags.get(best_pid, {}).get("product_name", best_pid)


def _recently_bought(
    cust_df: pd.DataFrame,
    product_flags: Dict[str, Dict],
) -> Optional[str]:
    """Return product name from the most recent transaction row."""
    if cust_df.empty:
        return None
    latest_row = cust_df.sort_values("purchase_date", ascending=False).iloc[0]
    pid = latest_row["product_id"]
    return product_flags.get(pid, {}).get("product_name", pid)


def _build_lift_cooccurrence_index(all_tx_df: pd.DataFrame) -> Tuple[Dict[str, str], Dict[str, str]]:
    """
    Precompute best complementary product_id for every anchor product_id using
    Market Basket Lift = P(A & B) / (P(A) * P(B)).

    Returns:
        (same_day_basket_map, customer_history_map)
    """
    if all_tx_df.empty:
        return {}, {}

    def _compute_lift_map(groups) -> Dict[str, str]:
        baskets = [set(map(str, g)) for g in groups if len(set(g)) >= 1]
        n_baskets = len(baskets)
        if n_baskets == 0:
            return {}

        item_counts: Counter = Counter()
        pair_counts: Dict[str, Counter] = defaultdict(Counter)
        for bset in baskets:
            for a in bset:
                item_counts[a] += 1
            if len(bset) >= 2:
                for a in bset:
                    for b in bset:
                        if a != b:
                            pair_counts[a][b] += 1

        best_map: Dict[str, str] = {}
        for anchor, neighbors in pair_counts.items():
            best_pid = None
            best_score = (-1.0, -1)
            cnt_a = item_counts[anchor]
            for cand, co_cnt in neighbors.items():
                if co_cnt < 2:
                    continue
                cnt_b = item_counts[cand]
                lift = (co_cnt * n_baskets) / float(cnt_a * cnt_b)
                score = (lift, co_cnt)
                if score > best_score:
                    best_score = score
                    best_pid = cand
            if best_pid is not None:
                best_map[anchor] = best_pid
        return best_map

    tx_dates = all_tx_df.copy()
    tx_dates["_basket_date"] = tx_dates["purchase_date"].dt.date
    same_day_groups = tx_dates.groupby(["customer_id", "_basket_date"])["product_id"].apply(list)
    same_day_map = _compute_lift_map(same_day_groups)

    cust_groups = tx_dates.groupby("customer_id")["product_id"].apply(list)
    cust_history_map = _compute_lift_map(cust_groups)
    return same_day_map, cust_history_map


def _complementary_product(
    cust_df: pd.DataFrame,
    anchor_product_id: Optional[str],
    all_tx_df: pd.DataFrame,
    product_flags: Dict[str, Dict],
    basket_index: Optional[Tuple[Dict[str, str], Dict[str, str]]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Find best complementary (product_id, product_name) for anchor_product_id using
    2-tier customer-scoped Basket Lift (Tier 1: same-day customer basket,
    Tier 2: cross-visit customer co-occurrence when baskets are single-item rows).
    """
    if anchor_product_id is None or all_tx_df.empty:
        return None, None

    anchor_str = str(anchor_product_id)
    same_day_map, cust_history_map = basket_index if basket_index is not None else _build_lift_cooccurrence_index(all_tx_df)

    top_pid = same_day_map.get(anchor_str) or cust_history_map.get(anchor_str)
    if top_pid is None:
        return None, None
    return top_pid, product_flags.get(top_pid, {}).get("product_name", top_pid)


def _fallback_premium_for_category(
    cat: Optional[str],
    all_tx_df: pd.DataFrame,
    product_flags: Dict[str, Dict],
) -> Optional[str]:
    """Return the product_id of the global best-selling premium product in cat (fallback)."""
    if cat is None or all_tx_df.empty:
        return None

    cat_tx = all_tx_df[all_tx_df["category"] == cat]
    prem_tx = cat_tx[cat_tx["product_id"].map(lambda p: product_flags.get(p, {}).get("is_premium", False))]

    if prem_tx.empty:
        return None

    top_pid = prem_tx.groupby("product_id")["amount"].sum().idxmax()
    return top_pid


def _fallback_bulk_global(
    all_tx_df: pd.DataFrame,
    product_flags: Dict[str, Dict],
) -> Optional[str]:
    """Return the global highest-quantity bulk product (fallback)."""
    if all_tx_df.empty:
        return None

    bulk_tx = all_tx_df[all_tx_df["product_id"].map(lambda p: product_flags.get(p, {}).get("is_bulk", False))]
    if bulk_tx.empty:
        return None

    top_pid = bulk_tx.groupby("product_id")["quantity"].sum().idxmax()
    return product_flags.get(top_pid, {}).get("product_name", top_pid)


# ---------------------------------------------------------------------------
# 4. MAIN ENTRY POINT
# ---------------------------------------------------------------------------

def build_customer_profiles(
    tx_df: pd.DataFrame,
    products_df: pd.DataFrame,
    shop_id: str,
    today: Optional[pd.Timestamp] = None,
    segment_map: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """
    Core Level 2 profiler. Returns list of behavior_map docs (one per customer).

    Each doc contains the 8 template variables plus auxiliary fields:
        favorite_category, favorite_premium_product, favorite_bulk_product,
        second_favorite_premium_product, recently_bought_product, complementary_product,
        category_affinity_scores, fav_items, recent_purchases, top_categories,
        total_spent, total_transactions, last_purchase_date.

    Args:
        tx_df:       Transactions DataFrame with columns:
                     customer_id, product_id, purchase_date, quantity, amount, category
        products_df: Products DataFrame with columns:
                     product_id, product_name, category, price (or unit_price)
        shop_id:     Shop identifier for scoping DB docs.
        today:       Reference timestamp (defaults to now).
    """
    if today is None:
        today = pd.Timestamp.now()

    if tx_df.empty:
        logger.warning("No transactions provided to Level 2 profiler.")
        return []

    # ---- Tag products ----
    tagged = tag_premium_products(products_df)
    tagged = tag_bulk_products(tagged)

    # Build fast lookup: product_id → {product_name, is_premium, is_bulk, is_luxury}
    product_flags: Dict[str, Dict] = {}
    name_col = _find_col(tagged, ["product_name", "name", "item_name"], "")
    for _, row in tagged.iterrows():
        pid = str(row["product_id"])
        product_flags[pid] = {
            "product_name": str(row[name_col]) if name_col else pid,
            "is_premium": bool(row.get("is_premium", False)),
            "is_bulk": bool(row.get("is_bulk", False)),
            "is_luxury": bool(row.get("is_luxury", False)),
        }

    # Ensure purchase_date is datetime
    tx_df = tx_df.copy()
    tx_df["purchase_date"] = pd.to_datetime(tx_df["purchase_date"], errors="coerce")
    tx_df = tx_df.dropna(subset=["purchase_date"])

    all_tx_df = tx_df  # reference for co-purchase analysis
    basket_index = _build_lift_cooccurrence_index(all_tx_df)

    docs: List[Dict[str, Any]] = []

    for cust_id, cust_df in tx_df.groupby("customer_id"):
        cust_df = cust_df.copy()

        # ---- Category Affinity ----
        affinity_scores = compute_category_affinity(cust_df, today)

        favorite_category: Optional[str] = None
        if affinity_scores:
            known_cats = {k: v for k, v in affinity_scores.items() if k and k.lower() != "unknown"}
            pool = known_cats if known_cats else affinity_scores
            favorite_category = max(pool, key=lambda k: pool[k])

        # ---- Top categories (for backward compat) ----
        cat_spend = cust_df.groupby("category")["amount"].sum().sort_values(ascending=False)
        top_categories = cat_spend.head(3).index.tolist()

        # ---- Favorite premium products ----
        # Keep personal ID separate from store fallback display name so offer matching
        # never matches offers against products the customer never bought.
        personal_prem_pid: Optional[str] = None
        fav_prem_name: Optional[str] = None

        prem_rows = cust_df[cust_df["product_id"].map(
            lambda p: product_flags.get(p, {}).get("is_premium", False)
        )]
        prem_in_fav = prem_rows[prem_rows["category"] == favorite_category] if favorite_category else pd.DataFrame()
        search_rows = prem_in_fav if not prem_in_fav.empty else prem_rows

        if not search_rows.empty:
            by_spend = search_rows.groupby("product_id")["amount"].sum().sort_values(ascending=False)
            personal_prem_pid = str(by_spend.index[0])
            fav_prem_name = product_flags.get(personal_prem_pid, {}).get("product_name", personal_prem_pid)
        else:
            fallback_prem_pid = _fallback_premium_for_category(favorite_category, all_tx_df, product_flags)
            if fallback_prem_pid:
                fav_prem_name = product_flags.get(fallback_prem_pid, {}).get("product_name", fallback_prem_pid)

        if fav_prem_name is None:
            global_prem_tx = all_tx_df[all_tx_df["product_id"].map(lambda p: product_flags.get(p, {}).get("is_premium", False))]
            if not global_prem_tx.empty:
                gp_pid = str(global_prem_tx.groupby("product_id")["amount"].sum().idxmax())
                fav_prem_name = product_flags.get(gp_pid, {}).get("product_name", gp_pid)

        # ---- Second favorite premium ----
        second_prem_name: Optional[str] = None
        if not search_rows.empty:
            by_spend = search_rows.groupby("product_id")["amount"].sum().sort_values(ascending=False)
            if len(by_spend) >= 2:
                second_pid = str(by_spend.index[1])
                second_prem_name = product_flags.get(second_pid, {}).get("product_name", second_pid)
            elif personal_prem_pid:
                other_prem = prem_rows[prem_rows["product_id"] != personal_prem_pid]
                if not other_prem.empty:
                    s_pid = str(other_prem.groupby("product_id")["amount"].sum().idxmax())
                    second_prem_name = product_flags.get(s_pid, {}).get("product_name", s_pid)

        if second_prem_name is None:
            if favorite_category:
                cat_tx = all_tx_df[all_tx_df["category"] == favorite_category]
                prem_cat_tx = cat_tx[cat_tx["product_id"].map(lambda p: product_flags.get(p, {}).get("is_premium", False))]
                if personal_prem_pid:
                    prem_cat_tx = prem_cat_tx[prem_cat_tx["product_id"] != personal_prem_pid]
                if not prem_cat_tx.empty:
                    top_pid = str(prem_cat_tx.groupby("product_id")["amount"].sum().idxmax())
                    second_prem_name = product_flags.get(top_pid, {}).get("product_name", top_pid)

            if second_prem_name is None:
                global_prem_tx = all_tx_df[all_tx_df["product_id"].map(lambda p: product_flags.get(p, {}).get("is_premium", False))]
                if personal_prem_pid:
                    global_prem_tx = global_prem_tx[global_prem_tx["product_id"] != personal_prem_pid]
                if not global_prem_tx.empty:
                    top_pid = str(global_prem_tx.groupby("product_id")["amount"].sum().idxmax())
                    second_prem_name = product_flags.get(top_pid, {}).get("product_name", top_pid)

        # ---- Favorite bulk product ----
        bulk_name = _best_bulk(cust_df, product_flags)
        bulk_pid: Optional[str] = None
        bulk_rows_for_pid = cust_df[cust_df["product_id"].map(
            lambda p: product_flags.get(p, {}).get("is_bulk", False)
        )]
        if not bulk_rows_for_pid.empty:
            bulk_pid = str(bulk_rows_for_pid.groupby("product_id")["quantity"].sum().idxmax())
        if bulk_name is None:
            bulk_name = _fallback_bulk_global(all_tx_df, product_flags)

        # ---- Top N product IDs for offer matching engine (ordered by quantity, include all personal top items) ----
        cust_segment = segment_map.get(str(cust_id), "boring") if segment_map else "boring"
        n_products = TOP_N_BY_SEGMENT.get(cust_segment, DEFAULT_TOP_N)
        all_product_counts = cust_df.groupby("product_id")["quantity"].sum().sort_values(ascending=False)
        top_n_product_ids = [str(pid) for pid in all_product_counts.index][:n_products]

        # ---- Recently bought ----
        recent_name = _recently_bought(cust_df, product_flags)

        # ---- Complementary product (Basket Lift) ----
        anchor_pid = personal_prem_pid or bulk_pid
        if anchor_pid is None and not cust_df.empty:
            anchor_pid = str(cust_df.groupby("product_id")["quantity"].sum().idxmax())

        comp_pid, complementary_name = _complementary_product(
            cust_df, anchor_pid, all_tx_df, product_flags, basket_index=basket_index
        )
        if complementary_name is None:
            if favorite_category:
                cat_tx = all_tx_df[all_tx_df["category"] == favorite_category]
                if anchor_pid:
                    cat_tx = cat_tx[cat_tx["product_id"] != anchor_pid]
                if not cat_tx.empty:
                    comp_pid = str(cat_tx.groupby("product_id")["quantity"].sum().idxmax())
                    complementary_name = product_flags.get(comp_pid, {}).get("product_name", comp_pid)

            if complementary_name is None and not all_tx_df.empty:
                global_tx = all_tx_df
                if anchor_pid:
                    global_tx = global_tx[global_tx["product_id"] != anchor_pid]
                if not global_tx.empty:
                    comp_pid = str(global_tx.groupby("product_id")["quantity"].sum().idxmax())
                    complementary_name = product_flags.get(comp_pid, {}).get("product_name", comp_pid)

        # ---- Fav items (top 5 by total quantity, backward compat) ----
        fav_items_series = cust_df.groupby("product_id")["quantity"].sum().sort_values(ascending=False).head(5)
        fav_items = [
            {
                "product_id": pid,
                "product_name": product_flags.get(pid, {}).get("product_name", pid),
                "total_qty": int(qty),
            }
            for pid, qty in fav_items_series.items()
        ]

        # ---- Recent purchases (last 10 unique products, backward compat) ----
        sorted_cust = cust_df.sort_values("purchase_date", ascending=False)
        recent_pids = sorted_cust["product_id"].unique()[:10].tolist()
        recent_purchases = [
            {
                "product_id": pid,
                "product_name": product_flags.get(pid, {}).get("product_name", pid),
            }
            for pid in recent_pids
        ]

        # ---- Aggregate stats ----
        total_spent = float(cust_df["amount"].sum())
        total_transactions = len(cust_df)
        last_purchase = sorted_cust["purchase_date"].iloc[0] if len(sorted_cust) > 0 else None

        doc = {
            "shop_id": shop_id,
            "customer_id": str(cust_id),
            # ===== 8 TEMPLATE VARIABLES =====
            "favorite_category": favorite_category,
            "favorite_premium_product": fav_prem_name,
            "favorite_bulk_product": bulk_name,
            "second_favorite_premium_product": second_prem_name,
            "recently_bought_product": recent_name,
            "complementary_product": complementary_name,
            # ===== MATCHING ENGINE FIELDS =====
            "favorite_premium_product_id": personal_prem_pid,
            "favorite_bulk_product_id": bulk_pid,
            "complementary_product_id": comp_pid,
            "top_n_product_ids": top_n_product_ids,
            # ================================
            "category_affinity_scores": affinity_scores,
            # Backward-compat fields
            "fav_items": fav_items,
            "recent_purchases": recent_purchases,
            "top_categories": top_categories,
            "total_spent": total_spent,
            "total_transactions": total_transactions,
            "last_purchase_date": last_purchase,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        docs.append(doc)

    logger.info(f"[Level2] Built profiles for {len(docs)} customers in shop {shop_id}")
    return docs


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

def _find_col(df: pd.DataFrame, candidates: List[str], default: str) -> str:
    """Return the first matching column name from candidates, or default."""
    for col in candidates:
        if col in df.columns:
            return col
    return default
