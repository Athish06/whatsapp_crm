"""
Product service for processing product CSV uploads.
Per schema spec:
  - price_per_unit (renamed from price)
  - is_premium (bool)
  - is_bulk (bool)
  - product_type kept for backward compat with level2_profiler
"""
import io
import logging
from datetime import datetime, timezone
from typing import Dict, Any, Optional, List

import pandas as pd
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import UpdateOne

logger = logging.getLogger(__name__)


class ProductService:
    """Service for product inventory operations."""

    def __init__(self, db: AsyncIOMotorDatabase):
        self.db = db

    @staticmethod
    def get_required_columns() -> List[Dict[str, str]]:
        """Return the required columns for product CSV."""
        return [
            {"key": "product_id", "label": "Product ID", "description": "Unique product identifier — links to Transaction file"},
            {"key": "product_name", "label": "Product Name", "description": "Used for {{favorite_premium_product}} and {{favorite_bulk_product}} placeholders"},
            {"key": "category", "label": "Category", "description": "Critical for Category Affinity Scoring (e.g., Grocery, Cosmetics)"},
            {"key": "price", "label": "Price / Unit Price", "description": "Critical for Standard Deviation math to find Premium outliers (stored as price_per_unit)"},
            {"key": "unit", "label": "Unit", "description": "To identify Bulk items (scans for kg, pack, bundle, etc.)"},
        ]

    async def process_products(
        self,
        file_content: bytes,
        filename: str,
        user_id: str,
        shop_id: str,
        column_mapping: Dict[str, str],
    ) -> Dict[str, Any]:
        """
        Parse product CSV, apply column mapping, classify product types,
        and upsert into MongoDB.

        Product type classification (per spec):
        - Premium: price_per_unit > mean + 1 std deviation (per category)
        - Bulk:    unit contains bulk keywords (kg, pack, bundle, box, carton…)
        - Daily:   everything else

        Stores:
            product_id, shop_id, user_id, product_name, category,
            price_per_unit, unit, is_premium (bool), is_bulk (bool),
            product_type (str, for backward compat), uploaded_at

        Returns:
            Dict with product_count, categories_found, category_breakdown, product_types
        """
        # Parse file
        filename_lower = filename.lower()
        if filename_lower.endswith(".csv"):
            df = pd.read_csv(io.BytesIO(file_content))
        elif filename_lower.endswith((".xlsx", ".xls")):
            df = pd.read_excel(io.BytesIO(file_content))
        else:
            raise ValueError("Unsupported file format. Use CSV or Excel.")

        # Apply column mapping
        reverse_map = {v: k for k, v in column_mapping.items() if v and v != "none"}
        df = df.rename(columns=reverse_map)

        # Validate required columns
        required = ["product_id", "product_name", "category", "price", "unit"]
        missing = [col for col in required if col not in df.columns]
        if missing:
            raise ValueError(f"Missing required columns after mapping: {', '.join(missing)}")

        # Clean data
        df["product_id"] = df["product_id"].astype(str).str.strip()
        df["product_name"] = df["product_name"].astype(str).str.strip()
        df["category"] = df["category"].astype(str).str.strip()
        df["price"] = pd.to_numeric(df["price"], errors="coerce").fillna(0)
        df["unit"] = df["unit"].astype(str).str.strip().str.lower()

        # Drop rows with empty product_id
        df = df[df["product_id"].str.len() > 0]

        # ── Unified Premium & Bulk Tagging (Q80 quantile + hybrid bulk rules) ──
        from utils.level2_profiler import tag_premium_products, tag_bulk_products
        df = tag_premium_products(df)
        df = tag_bulk_products(df)

        def _derive_ptype(row):
            if row["is_premium"]:
                return "premium"
            if row["is_bulk"]:
                return "bulk"
            return "daily"

        df["product_type"] = df.apply(_derive_ptype, axis=1)
        df = df.drop(columns=["is_luxury"], errors="ignore")

        # Products are upserted by (shop_id, product_id) — existing catalog is preserved.
        # Re-uploading a smaller file only updates/adds those rows, never deletes others.

        # Prepare documents
        products = []
        uploaded_at = datetime.now(timezone.utc).isoformat()
        for _, row in df.iterrows():
            doc = {
                "shop_id": shop_id,
                "user_id": user_id,
                "product_id": row["product_id"],
                "product_name": row["product_name"],
                "category": row["category"],
                "price_per_unit": float(row["price"]),   # renamed per spec
                "unit": row["unit"],
                "is_premium": bool(row["is_premium"]),    # explicit boolean
                "is_bulk": bool(row["is_bulk"]),          # explicit boolean
                "product_type": row["product_type"],      # kept for level2_profiler compat
                "uploaded_at": uploaded_at,
            }
            products.append(doc)

        if products:
            from pymongo import UpdateOne
            # Upsert by (shop_id, product_id) — products accumulate
            ops = [
                UpdateOne(
                    {"shop_id": doc["shop_id"], "product_id": doc["product_id"]},
                    {"$set": doc},
                    upsert=True
                )
                for doc in products
            ]
            await self.db.products.bulk_write(ops, ordered=False)
            logger.info(f"Upserted {len(products)} products for shop {shop_id}")

        # Calculate category breakdown
        category_breakdown = df["category"].value_counts().to_dict()
        product_type_breakdown = df["product_type"].value_counts().to_dict()
        premium_threshold_global = float(df["price"].mean() + df["price"].std()) if len(df) > 1 else float(df["price"].mean())

        return {
            "product_count": len(products),
            "categories_found": len(category_breakdown),
            "category_breakdown": category_breakdown,
            "product_types": product_type_breakdown,
            "premium_threshold": round(premium_threshold_global, 2),
        }

    async def get_products(self, shop_id: str, category: Optional[str] = None, search: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetch products for a shop, optionally filtered by category and search term."""
        query = {"shop_id": shop_id}
        if category:
            query["category"] = category
        if search:
            query["product_name"] = {"$regex": search, "$options": "i"}
            
        cursor = self.db.products.find(query, {"_id": 0}).sort("product_name", 1)
        products = [doc async for doc in cursor]
        return products
        
    async def update_product(self, shop_id: str, product_id: str, updates: Dict[str, Any]) -> bool:
        """Update specific fields of a product."""
        # Only allow updating specific fields to prevent malicious overwrites
        allowed_updates = {}
        if "is_premium" in updates:
            allowed_updates["is_premium"] = bool(updates["is_premium"])
        if "is_bulk" in updates:
            allowed_updates["is_bulk"] = bool(updates["is_bulk"])
            
        if not allowed_updates:
            return False
            
        # Get current state to derive product_type accurately
        current_prod = await self.db.products.find_one({"shop_id": shop_id, "product_id": product_id})
        if not current_prod:
            return False
            
        final_is_premium = allowed_updates.get("is_premium", current_prod.get("is_premium", False))
        final_is_bulk = allowed_updates.get("is_bulk", current_prod.get("is_bulk", False))
        
        if final_is_premium:
            allowed_updates["product_type"] = "premium"
        elif final_is_bulk:
            allowed_updates["product_type"] = "bulk"
        else:
            allowed_updates["product_type"] = "daily"
            
        result = await self.db.products.update_one(
            {"shop_id": shop_id, "product_id": product_id},
            {"$set": allowed_updates}
        )
        return result.modified_count > 0
