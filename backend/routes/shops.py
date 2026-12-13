"""
Shop routes for shop management, file upload, and processing.
"""
from fastapi import APIRouter, UploadFile, File, HTTPException, Depends, Query
from typing import Any, Optional
from pydantic import BaseModel
from datetime import datetime
import logging

from config import Database
from middleware.auth import get_current_user
from services.shop_service import ShopService
from services.file_service import file_service
from services.customer_service import CustomerService
from services.product_service import ProductService
from services.transaction_service import TransactionService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/shops", tags=["shops"])


class CreateShopRequest(BaseModel):
    shop_name: str
    upload_cycle: Optional[str] = "monthly"


class ProcessDataRequest(BaseModel):
    column_mapping: dict
    percentile: Optional[int] = 70
    period_tag: Optional[str] = None


# ============ Shop CRUD ============

@router.post("/create")
async def create_shop(
    body: CreateShopRequest,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(Database.get_database),
):
    """Create a new shop."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")
        service = ShopService(db)
        shop = await service.create_shop(user_id, body.shop_name, body.upload_cycle)
        return shop
    except Exception as e:
        if "unique_user_shop_name" in str(e):
            raise HTTPException(status_code=400, detail="A shop with this name already exists")
        logger.error(f"Error creating shop: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/list")
async def list_shops(
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(Database.get_database),
):
    """List all shops with CSV status and live stats."""
    user_id = current_user.get("user_id") or current_user.get("id")
    service = ShopService(db)
    shops = await service.list_shops(user_id)
    return {"shops": shops}

@router.get("/{shop_id}/products")
async def list_shop_products(
    shop_id: str,
    category: Optional[str] = None,
    search: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(Database.get_database),
):
    """List all products for a shop, optionally filtered."""
    try:
        from services.product_service import ProductService
        service = ProductService(db)
        products = await service.get_products(shop_id, category, search)
        return {"products": products}
    except Exception as e:
        logger.error(f"Error listing products: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class ProductUpdateRequest(BaseModel):
    is_premium: Optional[bool] = None
    is_bulk: Optional[bool] = None

@router.patch("/{shop_id}/products/{product_id}")
async def update_shop_product(
    shop_id: str,
    product_id: str,
    body: ProductUpdateRequest,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(Database.get_database),
):
    """Update premium/bulk status of a product."""
    try:
        from services.product_service import ProductService
        service = ProductService(db)
        success = await service.update_product(shop_id, product_id, body.dict(exclude_unset=True))
        if not success:
            raise HTTPException(status_code=400, detail="Update failed or no valid fields provided")
        return {"success": True, "message": "Product updated"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating product: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{shop_id}/recalculate-insights")
async def trigger_recalculate_insights(
    shop_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(Database.get_database),
):
    """Manually trigger recalculation of customer insights after product edits."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")
        shop = await db.shops.find_one({"id": shop_id, "user_id": user_id}, {"_id": 0, "id": 1})
        if not shop:
            raise HTTPException(status_code=404, detail="Shop not found")
        from services.insights_service import recalculate_all_insights
        count = await recalculate_all_insights(db, shop_id)
        return {"success": True, "recalculated_count": count}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error recalculating insights: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{shop_id}")
async def get_shop_detail(
    shop_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(Database.get_database),
):
    """Get full shop detail with CSV status, segmentation data, and behavioral insights."""
    user_id = current_user.get("user_id") or current_user.get("id")
    service = ShopService(db)
    shop = await service.get_shop_detail(shop_id, user_id)
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")
    return shop


@router.delete("/{shop_id}/campaign")
async def delete_campaign_data(
    shop_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(Database.get_database),
):
    """Delete only campaign data (messages, batches, campaigns) for a shop."""
    user_id = current_user.get("user_id") or current_user.get("id")
    service = ShopService(db)
    result = await service.delete_campaign_data(shop_id, user_id)
    return result


@router.delete("/{shop_id}")
async def delete_shop(
    shop_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(Database.get_database),
):
    """Permanently delete a shop and ALL associated data."""
    user_id = current_user.get("user_id") or current_user.get("id")
    service = ShopService(db)
    result = await service.delete_shop(shop_id, user_id)
    return result


# ============ Real Customer Preview ============

class PreviewRequest(BaseModel):
    template_text: str
    segment: Optional[str] = None
    customer_id: Optional[str] = None
    shop_id: Optional[str] = None
    offer_strategy: Optional[str] = None
    ai_mode: bool = True
    fixed_product: Optional[str] = None
    fixed_discount: Optional[str] = None
    offer_id: Optional[str] = None
    enable_upsell: bool = False


@router.post("/{shop_id}/preview-template")
async def preview_template(
    shop_id: str,
    body: PreviewRequest,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(Database.get_database),
):
    """Hydrate a template with real customer + offer data for live preview.

    Uses the exact same BatchService.hydrate_customer_message() engine as live sending.
    """
    import re
    from services.batch_service import BatchService
    from services.offers_service import OffersService

    user_id = current_user.get("user_id") or current_user.get("id")
    shop_doc = await db.shops.find_one({"id": shop_id, "user_id": user_id}, {"_id": 0, "shop_name": 1})
    shop_name = (shop_doc or {}).get("shop_name", "")

    cust_query = {"user_id": user_id, "shop_id": shop_id}

    if body.segment and body.segment not in ("all", ""):
        seg_cursor = db.customer_insights.find(
            {"shop_id": shop_id, "segment": body.segment},
            {"_id": 0, "customer_id": 1}
        ).limit(20)
        seg_customer_ids = [doc["customer_id"] async for doc in seg_cursor]
        if not seg_customer_ids:
            return {
                "hydrated_text": body.template_text,
                "used_customer": None,
                "available_customers": [],
                "warning": f"No customers found for segment '{body.segment}'.",
            }
        cust_query["customer_id"] = {"$in": seg_customer_ids}

    available_cursor = db.customers.find(
        cust_query, {"_id": 0}
    ).limit(10)
    available_customers = [c async for c in available_cursor]

    if not available_customers:
        return {
            "hydrated_text": body.template_text,
            "used_customer": None,
            "available_customers": [],
            "warning": "No customers found for this segment.",
        }

    # Batched insight lookup (eliminates N+1 query loop)
    cust_keys = [c.get("customer_id") or c.get("phone", "") for c in available_customers]
    insights_cursor = db.customer_insights.find(
        {"shop_id": shop_id, "customer_id": {"$in": cust_keys}},
        {"_id": 0}
    )
    insights_by_key = {doc["customer_id"]: doc async for doc in insights_cursor}
    for c in available_customers:
        key = c.get("customer_id") or c.get("phone", "")
        c["segment"] = (insights_by_key.get(key) or {}).get("segment", "boring")

    chosen = None
    chosen_insight: dict = {}

    if body.customer_id:
        chosen = await db.customers.find_one(
            {"$or": [{"id": body.customer_id}, {"customer_id": body.customer_id}],
             "user_id": user_id, "shop_id": shop_id},
            {"_id": 0},
        )
        if chosen:
            ck = chosen.get("customer_id") or chosen.get("phone", "")
            chosen_insight = insights_by_key.get(ck) or await db.customer_insights.find_one(
                {"shop_id": shop_id, "customer_id": ck}, {"_id": 0}
            ) or {}

    if not chosen:
        for ac in available_customers:
            ck = ac.get("customer_id") or ac.get("phone", "")
            ins = insights_by_key.get(ck)
            if ins and ins.get("favorite_category"):
                chosen = ac
                chosen_insight = ins
                break
        if not chosen:
            chosen = available_customers[0]
            ck = chosen.get("customer_id") or chosen.get("phone", "")
            chosen_insight = insights_by_key.get(ck) or {}

    # Resolve strategy & offers identically to BatchService.create_batch()
    resolved_strategy = BatchService._resolve_offer_strategy(
        body.offer_strategy, body.ai_mode, body.fixed_product, body.offer_id
    )
    cust_key = chosen.get("customer_id") or chosen.get("phone", "")
    customer_offers = []
    explicit_offer = None
    prod_name_map = {}

    try:
        prod_docs = await db.products.find(
            {"shop_id": shop_id},
            {"_id": 0, "product_name": 1, "product_id": 1}
        ).to_list(length=5000)
        prod_name_map = {doc["product_id"]: doc.get("product_name", "") for doc in prod_docs}

        if body.offer_id:
            explicit_offer = await db.offers.find_one(
                {"shop_id": shop_id, "id": body.offer_id, "is_active": True}, {"_id": 0}
            )

        if resolved_strategy == "automated":
            offers_svc = OffersService(db)
            offer_match_map = await offers_svc.match_offers_to_customers(
                shop_id, user_id, enable_upsell=body.enable_upsell
            )
            customer_offers = list(offer_match_map.get(cust_key) or [])
    except Exception as _offer_err:
        logger.warning(f"Preview offer matching skipped: {_offer_err}")

    hydrated, hydration_data, _ = BatchService.hydrate_customer_message(
        template_content=body.template_text,
        customer=chosen,
        cust_insight=chosen_insight,
        customer_offers=customer_offers,
        seg_override=explicit_offer if resolved_strategy == "automated" else None,
        prod_name_map=prod_name_map,
        offer_strategy=resolved_strategy,
        fixed_product=body.fixed_product,
        fixed_discount=body.fixed_discount,
        fixed_offer=explicit_offer if resolved_strategy == "fixed" else None,
        shop_name=shop_name,
    )

    # Check for genuinely unrecognized/unresolved variables after hydration
    unresolved = re.findall(r"\{\{([^}]+)\}\}", hydrated)
    empty_fields = [k for k, v in hydration_data.items() if v in (None, "", "None") and f"{{{{{k}" in (body.template_text or "")]

    warnings = []
    if unresolved:
        warnings.append(f"Unrecognized variable(s): {', '.join(unresolved)}")
    if resolved_strategy == "automated" and not customer_offers and re.search(r"\{\{\s*(?:#if\s+)?offer_", body.template_text or ""):
        warnings.append("No active offers matched for this shop/customer — offer tags resolved empty (or used safety fallback).")

    preview_offers = list(customer_offers)
    if explicit_offer:
        preview_offers = [explicit_offer] + [o for o in preview_offers if o.get("id") != explicit_offer.get("id")]

    uses_single_offer_tag = bool(re.search(r"\{\{\s*offer_(?:title|discount|product)\b", body.template_text or ""))
    uses_offer_list = bool(re.search(r"\{\{\s*offer_list\b", body.template_text or ""))
    tip = None
    if resolved_strategy == "automated" and len(preview_offers) > 1 and uses_single_offer_tag and not uses_offer_list:
        tip = (
            f"{len(preview_offers)} offers matched for this customer, but this template only uses single-offer "
            f"tags ({{{{offer_title}}}} / {{{{offer_product}}}}). Add {{{{offer_list}}}} to display all matched offers."
        )

    return {
        "hydrated_text": hydrated,
        "used_customer": {
            "customer_id": cust_key or chosen.get("id"),
            "customer_name": chosen.get("name"),
            "segment": chosen_insight.get("segment", "boring"),
        },
        "customer_insights_summary": {
            "favorite_category": chosen_insight.get("favorite_category"),
            "favorite_premium_product": chosen_insight.get("favorite_premium_product"),
            "favorite_bulk_product": chosen_insight.get("favorite_bulk_product"),
            "recently_bought_product": chosen_insight.get("recently_bought_product"),
            "complementary_product": chosen_insight.get("complementary_product"),
        },
        "matched_offers_count": len(preview_offers),
        "matched_offers": [
            {
                "id": o.get("id"),
                "title": o.get("title"),
                "match_score": o.get("match_score"),
                "match_reasons": o.get("match_reasons", []),
            }
            for o in preview_offers
        ],
        "available_customers": [
            {
                "id": c.get("customer_id") or c.get("id"),
                "name": c.get("name", ""),
                "segment": c.get("segment", "boring"),
            }
            for c in available_customers
        ],
        "replacements_applied": hydration_data,
        "unresolved_variables": unresolved,
        "empty_variables_used": empty_fields,
        "tip": tip,
        "warning": " | ".join(warnings) if warnings else None,
    }


# ============ Resend Failed / Unsent ============

class ResendRequest(BaseModel):
    mode: str = "failed"  # "failed" | "unsent" | "all"


@router.post("/{shop_id}/campaigns/{campaign_id}/resend")
async def resend_campaign_messages(
    shop_id: str,
    campaign_id: str,
    body: ResendRequest,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(Database.get_database),
):
    """Re-queue failed / unsent / all messages for a campaign.

    Max 2 retries per message. After that, messages move to dead_letter status.
    """
    from datetime import timedelta, timezone
    from services.monitoring_service import TERMINAL_FAILED_STATUSES

    user_id = current_user.get("user_id") or current_user.get("id")

    # Get batch IDs for this campaign
    batch_ids = [
        b["id"] async for b in db.batches.find(
            {"campaign_id": campaign_id, "user_id": user_id, "shop_id": shop_id}, {"_id": 0, "id": 1}
        )
    ]
    if not batch_ids:
        raise HTTPException(status_code=404, detail="No batches found for this campaign")

    # Determine which statuses to re-queue
    if body.mode == "failed":
        target_statuses = list(TERMINAL_FAILED_STATUSES)
    elif body.mode == "unsent":
        target_statuses = ["cancelled", "unsent", "paused"]
    else:
        target_statuses = [*TERMINAL_FAILED_STATUSES, "cancelled", "unsent", "paused"]

    messages = await db.messages.find(
        {
            "batch_id": {"$in": batch_ids},
            "status": {"$in": target_statuses},
        },
        {"_id": 0},
    ).to_list(10000)

    if not messages:
        return {
            "message": "No messages eligible for resend.",
            "requeued": 0,
            "skipped_invalid": 0,
        }

    now = datetime.now(timezone.utc)
    requeued = 0
    skipped_invalid = 0
    affected_batches = set()

    for msg in messages:
        if msg.get("failure_reason") == "invalid_number" and body.mode == "failed":
            skipped_invalid += 1
            continue

        scheduled = now + timedelta(seconds=5)
        await db.messages.update_one(
            {"id": msg["id"]},
            {"$set": {
                "status": "pending",
                "attempt_count": 0,
                "retry_count": 0,
                "locked_at": None,
                "failure_reason": None,
                "scheduled_at": scheduled,
                "next_attempt_at": scheduled,
                "error": None,
                "updated_at": now.isoformat(),
            }},
        )
        affected_batches.add(msg["batch_id"])
        requeued += 1

    # Reset affected batches & parent campaign back to active sending
    if requeued > 0:
        await db.batches.update_many(
            {"id": {"$in": list(affected_batches)}},
            {"$set": {"status": "pending", "updated_at": now.isoformat()}},
        )
        await db.campaigns.update_one(
            {"_id": campaign_id, "user_id": user_id},
            {"$set": {"status": "sending", "cooldown_until": None, "updated_at": now}},
        )

    return {
        "message": f"Re-queued {requeued} messages" + (f" (skipped {skipped_invalid} invalid numbers)." if skipped_invalid else "."),
        "requeued": requeued,
        "skipped_invalid": skipped_invalid,
    }


# ============ Unified Upload & Process ============

@router.post("/{shop_id}/upload/{data_type}")
async def upload_shop_file(
    shop_id: str,
    data_type: str,
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(Database.get_database),
):
    """
    Upload a CSV file for a shop.
    data_type must be one of: customers, products, transactions

    Returns file_id + detected columns + suggested mapping.
    """
    valid_types = {"customers": "customer_data", "products": "product_data", "transactions": "transaction_data"}
    if data_type not in valid_types:
        raise HTTPException(status_code=400, detail=f"Invalid data_type. Must be one of: {', '.join(valid_types.keys())}")

    if not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only CSV files are allowed")

    user_id = current_user.get("user_id") or current_user.get("id")

    try:
        # Upload to B2
        result = await file_service.upload_file(
            file=file,
            user_id=user_id,
            db=db,
            shop_id=shop_id,
            data_purpose=valid_types[data_type],
        )

        file_id = result["file_id"]

        # Detect columns
        from bson import ObjectId
        file_doc = await db.files.find_one({"_id": ObjectId(file_id)})
        file_content = await file_service.download_file(file_doc["file_name"])

        # Get columns and suggested mapping
        customer_service = CustomerService(db)
        col_result = await customer_service.detect_file_columns(file_content, file_doc["original_file_name"])

        # Build type-specific suggested mapping
        detected_columns = col_result["columns"]
        suggested_mapping = _suggest_mapping_for_type(data_type, detected_columns)

        # Get required columns info
        if data_type == "customers":
            required_info = _get_customer_required_columns()
        elif data_type == "products":
            required_info = ProductService.get_required_columns()
        else:
            required_info = TransactionService.get_required_columns()

        return {
            "file_id": file_id,
            "file_name": result["file_name"],
            "duplicate": result.get("duplicate", False),
            "detected_columns": detected_columns,
            "suggested_mapping": suggested_mapping,
            "required_columns": required_info,
            "data_type": data_type,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error uploading {data_type} file: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{shop_id}/process/{data_type}/{file_id}")
async def process_shop_file(
    shop_id: str,
    data_type: str,
    file_id: str,
    body: ProcessDataRequest,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(Database.get_database),
):
    """
    Process an uploaded file with the user's column mapping.
    data_type must be one of: customers, products, transactions
    """
    valid_types = {"customers", "products", "transactions"}
    if data_type not in valid_types:
        raise HTTPException(status_code=400, detail=f"Invalid data_type. Must be one of: {', '.join(valid_types)}")

    user_id = current_user.get("user_id") or current_user.get("id")

    try:
        from bson import ObjectId

        # Fetch file
        file_doc = await db.files.find_one({"_id": ObjectId(file_id), "user_id": user_id})
        if not file_doc:
            raise HTTPException(status_code=404, detail="File not found")

        # Download content
        file_content = await file_service.download_file(file_doc["file_name"])

        if data_type == "customers":
            service = CustomerService(db)
            result = await service.upload_customers(
                file_content,
                file_doc["original_file_name"],
                user_id,
                shop_id=shop_id,
                file_url=file_doc.get("file_url"),
                file_id=str(file_doc["_id"]),
                campaign_id=file_doc.get("campaign_id"),
                column_mapping=body.column_mapping,
                percentile=body.percentile,
                period_tag=body.period_tag or file_doc.get("period_tag"),
            )
            return result

        elif data_type == "products":
            service = ProductService(db)
            result = await service.process_products(
                file_content,
                file_doc["original_file_name"],
                user_id,
                shop_id,
                body.column_mapping,
            )
            return result

        elif data_type == "transactions":
            service = TransactionService(db)
            result = await service.process_transactions(
                file_content,
                file_doc["original_file_name"],
                user_id,
                shop_id,
                body.column_mapping,
                period_tag=body.period_tag or file_doc.get("period_tag"),
            )
            return result

    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error processing {data_type}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ============ Helpers ============

def _get_customer_required_columns():
    """Required columns info for customer CSV.
    
    In the 3-layer architecture, customer CSV only needs basic bio data.
    RFM metrics are computed from transactions automatically.
    """
    return [
        {"key": "customer_id", "label": "Customer ID", "description": "Unique customer identifier — links to Transaction file"},
        {"key": "name", "label": "Customer Name", "description": "Full name of the customer"},
        {"key": "phone", "label": "Phone / Mobile No", "description": "Contact number (with country code)"},
    ]


def _suggest_mapping_for_type(data_type: str, columns: list) -> dict:
    """Auto-suggest column mapping based on data type and detected headers."""
    columns_lower = [c.lower() for c in columns]
    mapping = {}

    if data_type == "customers":
        field_keywords = {
            "customer_id": ["customer_id", "cust_id", "id", "customer_no", "customer_code"],
            "name": ["name", "customer_name", "customer", "client", "full_name"],
            "phone": ["phone", "mobile", "mobile_no", "contact", "tel", "cell"],
        }
    elif data_type == "products":
        field_keywords = {
            "product_id": ["product_id", "id", "sku", "item_id", "code", "product_code"],
            "product_name": ["product_name", "name", "item", "product", "description", "item_name"],
            "category": ["category", "cat", "type", "group", "department", "section"],
            "price": ["price", "cost", "mrp", "rate", "amount", "unit_price"],
            "unit": ["unit", "uom", "measure", "pack_size", "size", "weight"],
        }
    elif data_type == "transactions":
        field_keywords = {
            "customer_id": ["customer_id", "customer", "phone", "mobile", "cust_id", "buyer"],
            "product_id": ["product_id", "product", "item_id", "sku", "item", "product_code"],
            "purchase_date": ["purchase_date", "date", "order_date", "transaction_date", "invoice_date", "bought_on"],
            "quantity": ["quantity", "qty", "units", "count", "items"],
            "amount": ["amount", "total", "price", "value", "spend", "cost", "total_amount"],
        }
    else:
        return {}

    for field, keywords in field_keywords.items():
        mapping[field] = None
        for col, col_lower in zip(columns, columns_lower):
            if any(kw in col_lower for kw in keywords):
                mapping[field] = col
                break

    return mapping
