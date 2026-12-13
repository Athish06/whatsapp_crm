"""
Offers Service — Phase 3 (Overhauled & Scored)

Provides full offer lifecycle management, CSV bulk import with strict product
validation, and the 3-Stage Scored Offer Matching Engine (preserving & expanding
all 6 waterfall signals without priority inversion or stale-offer leaks).

3-Stage Engine:
    Stage 1 (Eligibility): Active, within [valid_from, valid_until], combined-mode overlap check
    Stage 2 (Scoring):     SegmentMatch + ProductMatch + CategoryAffinity + CrossSellLift + Upsell + Discount + Urgency
    Stage 3 (Diversity):   Top-K (K=5) with reserved segment/upsell slots and per-category cap
"""
from datetime import datetime, timezone, date
from typing import Dict, Any, List, Optional, Set, Tuple
import uuid
import csv
import io
import math
import re
import logging

logger = logging.getLogger(__name__)

# ── Track A Upsell segment hierarchy (active growth tiers only) ───────────────
# Excludes at_risk/dormant (win-back first) and removes self-loops.
UPSELL_MAP = {
    "boring":         ["loyal_frequent"],
    "loyal_frequent": ["vip"],
    "potential_bulk": ["vip"],
}

def _qualifies_borderline_upsell(segment: str, insight: Dict[str, Any]) -> bool:
    """Track A gate: only borderline upper-portion customers get next-tier segment perks."""
    if segment not in UPSELL_MAP:
        return False
    val = insight.get("value_score")
    if val is None:
        # Backward compat for legacy customer_insights lacking Option A percentiles
        return True
    val_f = float(val)
    p_r = float(insight.get("p_r") or 0.0)
    p_f = float(insight.get("p_f") or 0.0)
    p_m = float(insight.get("p_m") or 0.0)
    if segment == "boring":
        return val_f >= 0.28 or max(p_r, p_m) >= 0.45
    if segment == "loyal_frequent":
        return val_f >= 0.50 or max(p_f, p_m) >= 0.60
    if segment == "potential_bulk":
        return val_f >= 0.40
    return False

# ── Segment alias normalization (CSV/UI display names -> canonical enum keys) ─
_SEGMENT_ALIASES = {
    "vip": "vip",
    "vip_champions": "vip",
    "at_risk": "at_risk",
    "atrisk": "at_risk",
    "potential_bulk": "potential_bulk",
    "potential_(bulk)": "potential_bulk",
    "loyal_frequent": "loyal_frequent",
    "loyal_(frequent)": "loyal_frequent",
    "boring": "boring",
    "occasional": "boring",
    "occasional_(boring)": "boring",
    "dormant": "dormant",
}

# ── Offer list cap per customer message ───────────────────────────────────────
MAX_OFFERS_PER_CUSTOMER = 5

# ── Required CSV columns ─────────────────────────────────────────────────────
REQUIRED_CSV_COLS = {"title", "discount_type", "discount_value"}


def _normalize_segment(seg: str) -> str:
    """Normalize display segment labels (e.g. 'At-Risk', 'Potential Bulk') to enum keys."""
    cleaned = re.sub(r"[\s\-]+", "_", str(seg or "").strip().lower())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return _SEGMENT_ALIASES.get(cleaned, cleaned)


def _normalize_discount_type(dtype: Any) -> str:
    """Normalize discount type aliases ('fixed' -> 'flat', 'percent' -> 'percentage')."""
    raw = str(dtype.value if hasattr(dtype, "value") else (dtype or "percentage")).strip().lower()
    if raw in ("fixed", "flat"):
        return "flat"
    if raw in ("percent", "percentage", "%"):
        return "percentage"
    if raw == "bogo":
        return "bogo"
    return raw


def _parse_offer_date(val: Any) -> Optional[date]:
    """Safely parse a date or ISO datetime string to a calendar date."""
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    try:
        return datetime.fromisoformat(str(val).strip().replace("Z", "+00:00")).date()
    except Exception:
        try:
            return date.fromisoformat(str(val).strip()[:10])
        except Exception:
            return None


class OffersService:
    """Service for offer lifecycle, CSV import, and 6-phase waterfall matching."""

    def __init__(self, db: Any):
        self.db = db

    # ═══════════════════════════════════════════════════════════════════════════
    # CRUD
    # ═══════════════════════════════════════════════════════════════════════════

    async def create_offer(
        self,
        shop_id: str,
        user_id: str,
        offer_data: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Create a new offer document in the offers collection."""
        now = datetime.now(timezone.utc).isoformat()
        offer_id = str(uuid.uuid4())

        # Normalise date fields to ISO strings
        valid_from = offer_data.get("valid_from")
        valid_until = offer_data.get("valid_until")
        if isinstance(valid_from, date):
            valid_from = valid_from.isoformat()
        if isinstance(valid_until, date):
            valid_until = valid_until.isoformat()

        raw_segs = offer_data.get("target_segments", []) or []
        norm_segs = [_normalize_segment(s) for s in raw_segs if str(s).strip()]

        doc = {
            "id":              offer_id,
            "shop_id":         shop_id,
            "user_id":         user_id,
            "title":           offer_data["title"],
            "description":     offer_data.get("description"),
            "discount_type":   _normalize_discount_type(offer_data["discount_type"]),
            "discount_value":  float(offer_data["discount_value"]),
            "offer_mode":      str(offer_data.get("offer_mode", "individual") or "individual").lower(),
            "product_ids":     offer_data.get("product_ids", []),
            "category":        offer_data.get("category"),
            "target_segments": norm_segs,
            "valid_from":      valid_from,
            "valid_until":     valid_until,
            "is_active":       offer_data.get("is_active", True),
            "created_at":      now,
            "updated_at":      now,
        }
        await self.db.offers.insert_one(doc)
        doc.pop("_id", None)
        logger.info(f"Created offer {offer_id} for shop {shop_id}")
        return doc

    async def list_offers(
        self,
        shop_id: str,
        user_id: str,
        active_only: bool = True,
        segment: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List offers for a shop, optionally filtered to active or specific segment."""
        query: Dict[str, Any] = {"shop_id": shop_id, "user_id": user_id}
        if active_only:
            query["is_active"] = True
        if segment:
            query["target_segments"] = segment  # MongoDB treats as array contains

        offers = await self.db.offers.find(query, {"_id": 0}).sort("created_at", -1).to_list(500)
        return offers

    async def get_offer(self, offer_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a single offer by its id."""
        return await self.db.offers.find_one({"id": offer_id}, {"_id": 0})

    async def update_offer(
        self,
        offer_id: str,
        user_id: str,
        updates: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Patch-update an offer. Normalizes segment/discount/date fields."""
        updates = dict(updates)
        if "target_segments" in updates and updates["target_segments"] is not None:
            updates["target_segments"] = [
                _normalize_segment(s) for s in updates["target_segments"] if str(s).strip()
            ]
        if "discount_type" in updates and updates["discount_type"] is not None:
            updates["discount_type"] = _normalize_discount_type(updates["discount_type"])
        if "offer_mode" in updates and updates["offer_mode"] is not None:
            updates["offer_mode"] = str(updates["offer_mode"] or "individual").lower()
        if "discount_value" in updates and updates["discount_value"] is not None:
            updates["discount_value"] = float(updates["discount_value"])
        # Normalise date fields
        for date_field in ("valid_from", "valid_until"):
            if isinstance(updates.get(date_field), date):
                updates[date_field] = updates[date_field].isoformat()

        updates["updated_at"] = datetime.now(timezone.utc).isoformat()
        result = await self.db.offers.find_one_and_update(
            {"id": offer_id, "user_id": user_id},
            {"$set": updates},
            return_document=True,
            projection={"_id": 0},
        )
        return result

    async def delete_offer(self, offer_id: str, user_id: str) -> bool:
        """Soft-delete: set is_active=False instead of removing the document."""
        result = await self.db.offers.update_one(
            {"id": offer_id, "user_id": user_id},
            {"$set": {"is_active": False, "updated_at": datetime.now(timezone.utc).isoformat()}},
        )
        return result.modified_count > 0

    async def get_offers_for_segment(
        self,
        shop_id: str,
        segment: str,
    ) -> List[Dict[str, Any]]:
        """Return all active offers that include the given segment in target_segments."""
        query = {
            "shop_id":         shop_id,
            "is_active":       True,
            "target_segments": segment,
        }
        return await self.db.offers.find(query, {"_id": 0}).to_list(200)

    # ═══════════════════════════════════════════════════════════════════════════
    # CSV Bulk Upload
    # ═══════════════════════════════════════════════════════════════════════════

    async def bulk_create_from_csv(
        self,
        shop_id: str,
        user_id: str,
        csv_content: str,
    ) -> Dict[str, Any]:
        """
        Parse a CSV string and create offers in bulk.

        Strict validation:
          - All required columns must be present
          - Every product_id in the CSV must exist in the shop's products collection
          - If ANY product_id is invalid, the ENTIRE file is rejected

        Returns:
            {"created": N, "offers": [...]} on success
            Raises ValueError with detailed message on failure
        """
        reader = csv.DictReader(io.StringIO(csv_content))
        if not reader.fieldnames:
            raise ValueError("CSV file is empty or has no headers")

        # Normalise header names (strip whitespace, lowercase)
        headers = {h.strip().lower() for h in reader.fieldnames}

        # Check required columns
        missing = REQUIRED_CSV_COLS - headers
        if missing:
            raise ValueError(
                f"Missing required columns: {', '.join(sorted(missing))}. "
                f"Required: {', '.join(sorted(REQUIRED_CSV_COLS))}"
            )

        # Parse all rows first (don't insert anything yet)
        rows = []
        all_product_ids: Set[str] = set()
        for i, row in enumerate(reader, start=2):  # start=2 because row 1 is headers
            # Normalise keys
            row = {k.strip().lower(): v.strip() if v else "" for k, v in row.items()}

            if not row.get("title"):
                raise ValueError(f"Row {i}: 'title' is required")
            if not row.get("discount_value"):
                raise ValueError(f"Row {i}: 'discount_value' is required")

            # Parse product_ids (supports both comma and semicolon separation)
            raw_pids = row.get("product_ids", "")
            product_ids = [p.strip() for p in re.split(r"[;,]", raw_pids) if p.strip()] if raw_pids else []
            all_product_ids.update(product_ids)

            # Parse target_segments (supports both comma and semicolon; normalizes display names)
            raw_segs = row.get("target_segments", "")
            target_segments = [
                _normalize_segment(s) for s in re.split(r"[;,]", raw_segs) if s.strip()
            ] if raw_segs else []

            rows.append({
                "title": row["title"],
                "description": row.get("description", ""),
                "discount_type": _normalize_discount_type(row.get("discount_type", "percentage")),
                "discount_value": row["discount_value"],
                "offer_mode": (row.get("offer_mode", "individual") or "individual").lower(),
                "product_ids": product_ids,
                "category": row.get("category", "") or None,
                "target_segments": target_segments,
                "valid_from": row.get("valid_from") or None,
                "valid_until": row.get("valid_until") or None,
            })

        if not rows:
            raise ValueError("CSV file contains no data rows")

        # ── Validate ALL product_ids against the shop's products collection ──
        if all_product_ids:
            existing_products = await self.db.products.find(
                {"shop_id": shop_id, "product_id": {"$in": list(all_product_ids)}},
                {"product_id": 1}
            ).to_list(5000)
            existing_pids = {p["product_id"] for p in existing_products}
            invalid_pids = all_product_ids - existing_pids

            if invalid_pids:
                raise ValueError(
                    f"Invalid product IDs not found in database: {', '.join(sorted(invalid_pids))}. "
                    f"Fix these product IDs and re-upload the CSV."
                )

        # ── All valid — bulk insert ──
        created_offers = []
        for row_data in rows:
            offer = await self.create_offer(shop_id, user_id, row_data)
            created_offers.append(offer)

        logger.info(f"CSV bulk import: created {len(created_offers)} offers for shop {shop_id}")
        return {"created": len(created_offers), "offers": created_offers}

    # ═══════════════════════════════════════════════════════════════════════════
    # 3-Stage Scored Offer Matching Engine (Expanded 6-Layer Signals)
    # ═══════════════════════════════════════════════════════════════════════════

    async def match_offers_to_customers(
        self,
        shop_id: str,
        user_id: str,
        enable_upsell: bool = False,
        reference_date: Optional[date] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """
        Run the 3-Stage Scored Offer Matching Engine for all customers in a single shop.

        Stage 1 (Hard Eligibility Gate):
            - Active offers within [valid_from, valid_until]
            - General combined bundles require >=50% product overlap with customer history
        Stage 2 (Multi-Signal Additive Scoring):
            - Segment Direct Match (+3.0)
            - Personal Product Match (+2.0..2.5 for top_n, fav_premium, fav_bulk)
            - Smooth Category Affinity (+1.5 * affinity_score[cat])
            - Basket-Lift Complementary Cross-Sell (+1.2)
            - Upsell Segment Match (+0.8 when enable_upsell=True)
            - Discount Attractiveness (+0.5 * norm_discount) & Expiry Urgency (+0.5 if <=3 days)
        Stage 3 (Slot-Protected Top-K Selection):
            - Reserves up to 2 slots for segment/upsell offers (fixes priority inversion)
            - Caps any single category at 2 offers when diverse candidates exist
        """
        today_date = reference_date or datetime.now(timezone.utc).date()

        # ── Stage 1: Load active & date-valid offers (strictly shop-scoped) ───
        raw_active_offers = await self.db.offers.find(
            {"shop_id": shop_id, "is_active": True},
            {"_id": 0},
        ).to_list(500)

        active_offers: List[Dict[str, Any]] = []
        for offer in raw_active_offers:
            v_from = _parse_offer_date(offer.get("valid_from"))
            v_until = _parse_offer_date(offer.get("valid_until"))
            if v_from is not None and today_date < v_from:
                continue
            if v_until is not None and today_date > v_until:
                continue
            active_offers.append(offer)

        if not active_offers:
            logger.info(f"No valid active offers for shop {shop_id}")
            return {}

        # Precompute flat discount normalization ceiling
        flat_vals = [
            float(o.get("discount_value", 0) or 0)
            for o in active_offers
            if _normalize_discount_type(o.get("discount_type")) == "flat"
        ]
        max_flat = max(flat_vals) if flat_vals else 0.0

        # ── Build product metadata lookup maps (category, price, is_premium) ──
        all_products = await self.db.products.find(
            {"shop_id": shop_id},
            {"_id": 0, "product_id": 1, "category": 1, "product_name": 1, "price_per_unit": 1, "price": 1, "unit_price": 1, "is_premium": 1},
        ).to_list(5000)
        prod_category_map = {p["product_id"]: p.get("category", "") for p in all_products}
        prod_price_map: Dict[str, float] = {}
        prod_prem_set: Set[str] = set()
        for p in all_products:
            pid = str(p["product_id"])
            raw_price = p.get("price_per_unit")
            if raw_price is None:
                raw_price = p.get("price") if p.get("price") is not None else p.get("unit_price")
            try:
                prod_price_map[pid] = float(raw_price or 0.0)
            except (TypeError, ValueError):
                prod_price_map[pid] = 0.0
            if p.get("is_premium"):
                prod_prem_set.add(pid)

        positive_prices = sorted(pr for pr in prod_price_map.values() if pr > 0)
        luxury_cutoff = 0.0
        if len(positive_prices) >= 2:
            lux_idx = min(len(positive_prices) - 1, max(0, math.ceil(0.95 * len(positive_prices)) - 1))
            luxury_cutoff = positive_prices[lux_idx]

        # ── Load customer insights ────────────────────────────────────────────
        insights_cursor = self.db.customer_insights.find(
            {"shop_id": shop_id}, {"_id": 0}
        )
        insights: List[Dict[str, Any]] = await insights_cursor.to_list(50000)

        if not insights:
            logger.info(f"No customer insights for shop {shop_id}")
            return {}

        # Precompute normalized offer metadata once
        prepared_offers = []
        for offer in active_offers:
            norm_segs = {_normalize_segment(s) for s in offer.get("target_segments", []) if str(s).strip()}
            offer_pids = [str(p) for p in offer.get("product_ids", []) if str(p).strip()]
            offer_cats = set()
            explicit_cat = (offer.get("category") or "").strip().lower()
            if explicit_cat:
                offer_cats.add(explicit_cat)
            for pid in offer_pids:
                pcat = (prod_category_map.get(pid, "") or "").strip().lower()
                if pcat:
                    offer_cats.add(pcat)

            primary_cat = explicit_cat or (next(iter(offer_cats)) if offer_cats else "general")
            dtype = _normalize_discount_type(offer.get("discount_type"))
            dval = float(offer.get("discount_value", 0) or 0)
            if dtype == "bogo":
                norm_disc = 1.0
            elif dtype == "percentage":
                norm_disc = min(1.0, max(0.0, dval / 100.0))
            elif dtype == "flat" and max_flat > 0:
                norm_disc = min(1.0, max(0.0, dval / max_flat))
            else:
                norm_disc = 0.0

            v_until = _parse_offer_date(offer.get("valid_until"))
            expiring_soon = v_until is not None and 0 <= (v_until - today_date).days <= 3

            prepared_offers.append({
                "offer": offer,
                "id": offer["id"],
                "norm_segs": norm_segs,
                "pids_set": set(offer_pids),
                "offer_cats": offer_cats,
                "primary_cat": primary_cat,
                "has_scope": bool(offer_pids or explicit_cat),
                "mode": str(offer.get("offer_mode", "individual") or "individual").lower(),
                "norm_disc": norm_disc,
                "expiring_soon": expiring_soon,
            })

        result: Dict[str, List[Dict[str, Any]]] = {}

        for insight in insights:
            customer_id = insight.get("customer_id")
            if not customer_id:
                continue

            customer_segment = _normalize_segment(insight.get("segment") or "boring")
            top_n_list = [str(p) for p in insight.get("top_n_product_ids", [])]
            top_n_rank = {pid: idx for idx, pid in enumerate(top_n_list)}
            top_n_pids = set(top_n_list)
            fav_category = (insight.get("favorite_category") or "").strip().lower()
            prem_pid = insight.get("favorite_premium_product_id")
            bulk_pid = insight.get("favorite_bulk_product_id")
            comp_pid = insight.get("complementary_product_id")

            cust_personal_pids = set(top_n_pids)
            if prem_pid:
                cust_personal_pids.add(str(prem_pid))
            if bulk_pid:
                cust_personal_pids.add(str(bulk_pid))

            raw_aff = insight.get("category_affinity_scores") or {}
            affinity_lower = {str(k).strip().lower(): float(v) for k, v in raw_aff.items()}
            if not affinity_lower and fav_category:
                affinity_lower[fav_category] = 1.0

            upsell_targets = set(UPSELL_MAP.get(customer_segment, [])) if enable_upsell else set()
            qualifies_track_a = enable_upsell and _qualifies_borderline_upsell(customer_segment, insight)
            total_spent = float(insight.get("total_spent") or 0.0)
            total_txns = max(int(insight.get("total_transactions") or 1), 1)
            avg_item_price = total_spent / total_txns if total_spent > 0 else 0.0

            scored_candidates: List[Tuple[float, bool, str, Dict[str, Any]]] = []

            # ── Stage 2: Score every eligible offer for this customer ─────────
            for po in prepared_offers:
                offer_pids = po["pids_set"]
                norm_segs = po["norm_segs"]

                # Combined-bundle overlap gate for general (non-segment) bundles
                if not norm_segs and po["mode"] == "combined" and len(offer_pids) >= 2:
                    owned_hits = len(cust_personal_pids & offer_pids)
                    comp_hit = bool(comp_pid and str(comp_pid) in offer_pids)
                    required_owned = math.ceil(len(offer_pids) * 0.5)
                    cross_sell_3_bundle = (len(offer_pids) <= 3 and owned_hits >= 1 and comp_hit)
                    if owned_hits < required_owned and not cross_sell_3_bundle:
                        continue

                prod_overlap = cust_personal_pids & offer_pids
                cat_aff = max((affinity_lower.get(c, 0.0) for c in po["offer_cats"]), default=0.0) if po["offer_cats"] else 0.0
                domain_fit = (cat_aff > 0.0) or bool(prod_overlap) or bool(comp_pid and str(comp_pid) in offer_pids)
                is_direct_seg = bool(norm_segs and customer_segment in norm_segs)
                is_track_a_upsell = bool(
                    qualifies_track_a
                    and norm_segs
                    and not is_direct_seg
                    and (upsell_targets & norm_segs)
                    and ((not po["has_scope"]) or domain_fit)
                )

                # Hard Segment Gate: offers targeting specific segments NEVER leak to non-member segments
                # unless unlocked legitimately via Track A Upsell.
                if norm_segs and not is_direct_seg and not is_track_a_upsell:
                    continue

                relevance = 0.0
                reasons: List[str] = []
                is_seg_or_upsell = False

                # 1. Segment Direct Match (full +3.8 when store-wide or domain-fit matches so urgent win-back beats shelf noise)
                if is_direct_seg:
                    if (not po["has_scope"]) or domain_fit:
                        relevance += 3.8
                        reasons.append("segment_direct")
                        is_seg_or_upsell = True
                    else:
                        relevance += 0.75
                        reasons.append("segment_cross_category")

                # 2. Personal Product Match (Top-N, Premium, Bulk)
                if prod_overlap:
                    best_rank_bonus = 0.0
                    for pid in prod_overlap:
                        if pid in top_n_rank:
                            rank_frac = 1.0 - (top_n_rank[pid] / max(len(top_n_list), 1))
                            best_rank_bonus = max(best_rank_bonus, 0.5 * rank_frac)
                    if (prem_pid and str(prem_pid) in offer_pids) or (bulk_pid and str(bulk_pid) in offer_pids):
                        best_rank_bonus = max(best_rank_bonus, 0.5)
                    relevance += 2.0 + best_rank_bonus
                    reasons.append("product_match")

                # 3. Continuous Category Affinity Match
                if cat_aff > 0:
                    relevance += 1.5 * cat_aff
                    reasons.append("category_affinity")

                # 4. Complementary Basket-Lift Cross-Sell
                if comp_pid and str(comp_pid) in offer_pids and not prod_overlap:
                    relevance += 1.2
                    reasons.append("cross_sell")

                # 5A. Track A Upsell — Borderline Segment Ascension
                if is_track_a_upsell:
                    relevance += 0.9
                    reasons.append("upsell")
                    is_seg_or_upsell = True

                # 5B. Track B Upsell — Product Trade-Up & VIP Luxury / Cross-Sell
                if enable_upsell and customer_segment not in ("at_risk", "dormant") and offer_pids:
                    unowned_pids = offer_pids - cust_personal_pids
                    if unowned_pids:
                        if customer_segment == "vip":
                            vip_lux_hit = any(
                                (luxury_cutoff > 0 and prod_price_map.get(pid, 0.0) >= luxury_cutoff)
                                or (pid in prod_prem_set and (cat_aff > 0 or (comp_pid and pid == str(comp_pid))))
                                for pid in unowned_pids
                            )
                            if vip_lux_hit:
                                relevance += 1.1
                                reasons.append("vip_upsell")
                                is_seg_or_upsell = True
                        else:
                            trade_up_hit = any(
                                pid in prod_prem_set
                                and (cat_aff > 0 or not prod_category_map.get(pid))
                                and (avg_item_price <= 0 or prod_price_map.get(pid, 0.0) > avg_item_price)
                                for pid in unowned_pids
                            )
                            if trade_up_hit:
                                relevance += 1.0
                                reasons.append("upsell_trade_up")
                                is_seg_or_upsell = True

                # Gate: ignore offers with zero relevance to this customer
                if relevance <= 0.0:
                    continue

                total_score = relevance + 0.5 * po["norm_disc"] + (0.5 if po["expiring_soon"] else 0.0)
                if po["expiring_soon"]:
                    reasons.append("expiring_soon")

                enriched_offer = dict(po["offer"])
                enriched_offer["match_score"] = round(total_score, 4)
                enriched_offer["match_reasons"] = reasons
                scored_candidates.append((total_score, is_seg_or_upsell, po["primary_cat"], enriched_offer))

            # ── Stage 3: Slot-Protected & Diverse Top-K Selection ─────────────
            scored_candidates.sort(key=lambda item: (-item[0], item[3]["id"]))

            selected: List[Dict[str, Any]] = []
            selected_ids: Set[str] = set()
            cat_counts: Dict[str, int] = {}

            # Reserve up to 2 slots for highest-scoring segment/upsell offers
            seg_reserved = 0
            for _, is_seg, pcat, off in scored_candidates:
                if len(selected) >= MAX_OFFERS_PER_CUSTOMER or seg_reserved >= 2:
                    break
                if is_seg and off["id"] not in selected_ids:
                    selected.append(off)
                    selected_ids.add(off["id"])
                    cat_counts[pcat] = cat_counts.get(pcat, 0) + 1
                    seg_reserved += 1

            # Fill remaining slots respecting max 2 offers per primary category
            for _, _, pcat, off in scored_candidates:
                if len(selected) >= MAX_OFFERS_PER_CUSTOMER:
                    break
                if off["id"] in selected_ids:
                    continue
                if cat_counts.get(pcat, 0) >= 2:
                    continue
                selected.append(off)
                selected_ids.add(off["id"])
                cat_counts[pcat] = cat_counts.get(pcat, 0) + 1

            # Re-sort selected top-K by match_score descending so customer_offers[0] is the best offer
            selected.sort(key=lambda o: (-o["match_score"], o["id"]))
            result[customer_id] = selected

        matched_count = sum(1 for v in result.values() if v)
        total_offers_assigned = sum(len(v) for v in result.values())
        logger.info(
            f"Offer matching complete for shop {shop_id}: "
            f"{matched_count}/{len(result)} customers matched, "
            f"{total_offers_assigned} total offer assignments"
        )
        return result

    # ═══════════════════════════════════════════════════════════════════════════
    # Offer List Formatter (for {{offer_list}} template variable)
    # ═══════════════════════════════════════════════════════════════════════════

    @staticmethod
    def format_single_offer_fields(
        best_offer: Optional[Dict[str, Any]],
        prod_name_map: Optional[Dict[str, str]] = None,
        fallback_category: str = "",
        currency_symbol: str = "₹",
    ) -> Tuple[str, str, str]:
        """Resolve (offer_title, offer_discount, offer_product) with human product names.
        Returns ("", "", "") when no offer is matched so optional template blocks & fallbacks work cleanly.
        """
        if not best_offer:
            return ("", "", "")

        offer_title = best_offer.get("title", "") or ""
        d_type_norm = _normalize_discount_type(best_offer.get("discount_type", ""))
        d_val = best_offer.get("discount_value", "")
        if d_type_norm == "percentage":
            offer_discount_str = f"{d_val}% OFF"
        elif d_type_norm == "flat":
            offer_discount_str = f"{currency_symbol}{d_val} OFF"
        elif d_type_norm == "bogo":
            offer_discount_str = "Buy 1 Get 1 Free"
        else:
            offer_discount_str = str(d_val) if d_val else ""

        product_ids = best_offer.get("product_ids", []) or []
        if product_ids:
            if prod_name_map:
                names = [prod_name_map.get(str(pid), str(pid)) for pid in product_ids]
            else:
                names = [str(pid) for pid in product_ids]
            offer_product_str = ", ".join(n for n in names if n) or (
                best_offer.get("category") or fallback_category or "storewide favorites"
            )
        else:
            offer_product_str = best_offer.get("category") or fallback_category or "storewide favorites"

        return offer_title, offer_discount_str, offer_product_str

    @staticmethod
    def format_offer_list(
        offers: List[Dict[str, Any]],
        prod_name_map: Optional[Dict[str, str]] = None,
        currency_symbol: str = "₹",
    ) -> str:
        """
        Format a list of matched offers into a WhatsApp-friendly text block.

        Individual: 🏷️ 20% off Rice 5kg
        Combined:   🏷️ Buy Rice + Oil + Soap combo at 30% off
        """
        if not offers:
            return ""

        lines = []
        for offer in offers:
            discount = offer.get("discount_value", 0)
            d_type = offer.get("discount_type", "percentage")
            mode = offer.get("offer_mode", "individual")
            product_ids = offer.get("product_ids", [])

            # Resolve product names
            if prod_name_map and product_ids:
                product_names = [prod_name_map.get(pid, pid) for pid in product_ids]
            else:
                product_names = product_ids if product_ids else [offer.get("title", "items")]

            # Format discount string
            d_type_norm = _normalize_discount_type(d_type)
            if d_type_norm == "percentage":
                discount_str = f"{discount}% off"
            elif d_type_norm == "flat":
                discount_str = f"{currency_symbol}{discount} off"
            elif d_type_norm == "bogo":
                discount_str = "Buy 1 Get 1 Free on"
            else:
                discount_str = f"{discount} off"

            if mode == "combined" and len(product_names) > 1:
                products_str = " + ".join(product_names[:4])
                if len(product_names) > 4:
                    products_str += f" + {len(product_names) - 4} more"
                lines.append(f"🏷️ Buy {products_str} combo at {discount_str}")
            elif not product_ids:
                badge = "Buy 1 Get 1 Free" if d_type_norm == "bogo" else discount_str
                lines.append(f"🏷️ {offer.get('title', 'Special Offer')} ({badge})")
            else:
                # Individual: one line per product (but cap to avoid bloat)
                for pname in product_names[:3]:
                    lines.append(f"🏷️ {discount_str} {pname}")
                if len(product_names) > 3:
                    lines.append(f"   ...and {len(product_names) - 3} more products")

        return "\n".join(lines)

    # ═══════════════════════════════════════════════════════════════════════════
    # Match Preview (API endpoint helper)
    # ═══════════════════════════════════════════════════════════════════════════

    async def get_match_preview(
        self,
        shop_id: str,
        user_id: str,
        enable_upsell: bool = False,
    ) -> Dict[str, Any]:
        """
        Return a human-readable preview of offer→customer matching results,
        including multi-offer counts and per-segment sample customer breakdowns.
        """
        match_map = await self.match_offers_to_customers(shop_id, user_id, enable_upsell=enable_upsell)

        offer_customer_map: Dict[str, List[str]] = {}
        offer_doc_map: Dict[str, Dict[str, Any]] = {}
        unmatched: List[str] = []
        multi_offer_customers = 0
        single_offer_customers = 0
        total_assignments = 0

        for customer_id, offers in match_map.items():
            cnt = len(offers)
            total_assignments += cnt
            if cnt >= 2:
                multi_offer_customers += 1
            elif cnt == 1:
                single_offer_customers += 1
            if offers:
                for offer in offers:
                    oid = offer["id"]
                    offer_doc_map[oid] = offer
                    offer_customer_map.setdefault(oid, []).append(customer_id)
            else:
                unmatched.append(customer_id)

        # Build sample breakdown (1 customer per segment) with favorite category & products
        sample_customers: List[Dict[str, Any]] = []
        if match_map and hasattr(self.db, "customer_insights"):
            insights = await self.db.customer_insights.find(
                {"shop_id": shop_id}, {"_id": 0}
            ).to_list(50000)
            cust_name_map: Dict[str, str] = {}
            if hasattr(self.db, "customers"):
                async for c in self.db.customers.find({"shop_id": shop_id}, {"_id": 0, "customer_id": 1, "phone": 1, "name": 1}):
                    ck = c.get("customer_id") or c.get("phone", "")
                    if ck:
                        cust_name_map[ck] = c.get("name", ck)

            seen_segments: Set[str] = set()
            for ins in insights:
                seg = _normalize_segment(ins.get("segment") or "boring")
                if seg in seen_segments:
                    continue
                cid = ins.get("customer_id")
                matched_for_cust = match_map.get(cid, [])
                seen_segments.add(seg)
                sample_customers.append({
                    "customer_id": cid,
                    "customer_name": cust_name_map.get(cid, cid),
                    "segment": seg,
                    "favorite_category": ins.get("favorite_category"),
                    "favorite_premium_product": ins.get("favorite_premium_product"),
                    "favorite_bulk_product": ins.get("favorite_bulk_product"),
                    "recently_bought_product": ins.get("recently_bought_product"),
                    "complementary_product": ins.get("complementary_product"),
                    "matched_count": len(matched_for_cust),
                    "matched_offers": [
                        {
                            "id": o.get("id"),
                            "title": o.get("title"),
                            "match_score": o.get("match_score"),
                            "match_reasons": o.get("match_reasons", []),
                        }
                        for o in matched_for_cust
                    ],
                })
                if len(seen_segments) >= 5:
                    break

        summaries = []
        for offer_id, cust_ids in offer_customer_map.items():
            offer_doc = offer_doc_map.get(offer_id, {})
            summaries.append({
                "offer_id":        offer_id,
                "offer_title":     offer_doc.get("title", "Unknown"),
                "discount_type":   offer_doc.get("discount_type"),
                "discount_value":  offer_doc.get("discount_value"),
                "offer_mode":      offer_doc.get("offer_mode", "individual"),
                "target_segments": offer_doc.get("target_segments", []),
                "matched_count":   len(cust_ids),
                "customer_ids":    cust_ids[:20],
            })

        total_c = len(match_map)
        return {
            "total_customers": total_c,
            "matched_customers": total_c - len(unmatched),
            "unmatched_customers": len(unmatched),
            "multi_offer_customers": multi_offer_customers,
            "single_offer_customers": single_offer_customers,
            "avg_offers_per_customer": round(total_assignments / total_c, 2) if total_c > 0 else 0.0,
            "sample_customers": sample_customers,
            "offer_matches": summaries,
        }
