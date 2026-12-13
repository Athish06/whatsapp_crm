"""
Batch service for managing message batches and campaigns.
"""
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List
import uuid
import math
import asyncio
import random
from schemas import BatchStatus, MessageStatus
from utils.classifier import hydrate_template, prepare_message


class BatchService:
    """Service for batch campaign operations."""
    
    def __init__(self, db: Any):
        self.db = db

    
    @staticmethod
    def estimate_batch_split(
        total_customers: int,
        batch_size: int,
        cooldown_seconds: int = 30,
    ) -> Dict[str, Any]:
        """Estimate batch splitting metrics with smart-delay math."""
        total_batches = math.ceil(total_customers / batch_size)
        # Each batch takes ~(batch_size * 1.5s send) + cooldown between batches
        batch_send_seconds = batch_size * 1.5
        total_seconds = (batch_send_seconds * total_batches) + (cooldown_seconds * (total_batches - 1))
        estimated_completion_minutes = round(total_seconds / 60, 1)

        return {
            "total_customers": total_customers,
            "batch_size": batch_size,
            "total_batches": total_batches,
            "cooldown_seconds": cooldown_seconds,
            "estimated_completion_minutes": estimated_completion_minutes,
        }
    
    @staticmethod
    def _resolve_offer_strategy(
        offer_strategy: str = None,
        ai_mode: bool = False,
        fixed_product: str = None,
        fixed_offer_id: str = None,
    ) -> str:
        """Resolve canonical offer_strategy ('automated' or 'fixed') with backward compatibility."""
        if offer_strategy and str(offer_strategy).strip().lower() in ("automated", "fixed"):
            return str(offer_strategy).strip().lower()
        if not ai_mode and (fixed_product or fixed_offer_id):
            return "fixed"
        return "automated"

    @staticmethod
    def hydrate_customer_message(
        template_content: str,
        customer: Dict[str, Any],
        cust_insight: Dict[str, Any],
        customer_offers: List[Dict[str, Any]] = None,
        seg_override: Dict[str, Any] = None,
        prod_name_map: Dict[str, str] = None,
        offer_strategy: str = "automated",
        fixed_product: str = None,
        fixed_discount: str = None,
        fixed_offer: Dict[str, Any] = None,
        shop_name: str = "",
    ) -> tuple[str, Dict[str, Any], Any]:
        """Single source of truth for hydrating templates across previews, create_batch, and update_batch."""
        from services.offers_service import OffersService

        fav_cat = cust_insight.get("favorite_category") or ""
        used_offer_id = None

        if offer_strategy == "fixed":
            pinned = seg_override or fixed_offer
            if pinned:
                offer_title, offer_discount_str, offer_product_str = OffersService.format_single_offer_fields(
                    pinned, prod_name_map, fallback_category=fav_cat
                )
                offer_list_str = OffersService.format_offer_list([pinned], prod_name_map)
                spotlight = (fixed_product or "").strip() or offer_product_str
                used_offer_id = pinned.get("id")
                offer_valid_until = str(pinned.get("valid_until") or "")
            else:
                spotlight = (fixed_product or "").strip()
                offer_title = spotlight
                offer_discount_str = (fixed_discount or "").strip()
                offer_product_str = spotlight
                if spotlight and offer_discount_str:
                    offer_list_str = f"🏷️ {offer_discount_str} on {spotlight}"
                elif spotlight:
                    offer_list_str = f"🏷️ {spotlight}"
                else:
                    offer_list_str = ""
                offer_valid_until = ""
            fav_item_name = spotlight
            fixed_product_val = spotlight
        else:
            final_offers = list(customer_offers or [])
            if seg_override:
                final_offers = [seg_override] + [o for o in final_offers if o.get("id") != seg_override.get("id")]
            best_offer = final_offers[0] if final_offers else {}
            offer_title, offer_discount_str, offer_product_str = OffersService.format_single_offer_fields(
                best_offer, prod_name_map, fallback_category=fav_cat
            )
            offer_list_str = OffersService.format_offer_list(final_offers, prod_name_map)
            used_offer_id = best_offer.get("id")
            offer_valid_until = str(best_offer.get("valid_until") or "")
            fav_items = cust_insight.get("fav_items") or []
            fav_item_name = (
                (fav_items[0].get("product_name", "") if fav_items else "")
                or cust_insight.get("recently_bought_product")
                or offer_product_str
                or (fixed_product or "")
            )
            fixed_product_val = (fixed_product or "").strip()

        hydration_data = {
            **customer,
            "shop_name": shop_name or "",
            "customer_name": customer.get("name", ""),
            "segment": cust_insight.get("segment") or customer.get("segment") or "boring",
            "favorite_category": fav_cat,
            "favorite_premium_product": cust_insight.get("favorite_premium_product"),
            "favorite_bulk_product": cust_insight.get("favorite_bulk_product"),
            "second_favorite_premium_product": cust_insight.get("second_favorite_premium_product"),
            "recently_bought_product": cust_insight.get("recently_bought_product"),
            "complementary_product": cust_insight.get("complementary_product"),
            "offer_title": offer_title,
            "offer_discount": offer_discount_str,
            "offer_product": offer_product_str,
            "offer_list": offer_list_str,
            "offer_valid_until": offer_valid_until,
            "fixed_product": fixed_product_val,
            "offer_product_1": fav_item_name,
            "favorite_item": fav_item_name,
        }
        rendered = hydrate_template(template_content, hydration_data)
        if not rendered.strip() and (template_content or "").strip():
            # Prevent sending/saving a completely blank WhatsApp message when optional offer/insight tags resolve empty
            cust_label = (hydration_data.get("customer_name") or "").strip() or "Valued Customer"
            store_label = (hydration_data.get("shop_name") or "").strip() or "our store"
            pick = (
                hydration_data.get("fixed_product")
                or hydration_data.get("favorite_premium_product")
                or hydration_data.get("favorite_bulk_product")
                or hydration_data.get("recently_bought_product")
                or hydration_data.get("favorite_category")
            )
            if pick:
                rendered = f"Hi {cust_label}! Check out our latest picks in {pick} at {store_label}."
            else:
                rendered = f"Hi {cust_label}! Check out our latest curated deals at {store_label}."
        return rendered, hydration_data, used_offer_id

    async def create_batch(
        self,
        customer_ids: List[str],
        batch_size: int,
        start_time: datetime,
        priority: int,
        user_id: str,
        template_id: str = None,
        segment_templates: Dict[str, str] = None,
        campaign_name: str = None,
        file_id: str = None,
        shop_id: str = None,
        offer_strategy: str = None,
        ai_mode: bool = False,
        fixed_product: str = None,
        fixed_offer_id: str = None,
        fixed_discount: str = None,
        segment_offer_map: Dict[str, str] = None,  # {segment: offer_id} — Phase 3
        enable_upsell: bool = False,
        period_tag: str = None,
        cooldown_seconds: int = 30,
    ) -> Dict[str, Any]:
        """Create batch campaign with messages cleanly separating automated vs fixed offer strategy."""
        resolved_strategy = self._resolve_offer_strategy(offer_strategy, ai_mode, fixed_product, fixed_offer_id)
        # Validate at least one template approach is provided
        if not template_id and not segment_templates:
            raise ValueError("Either template_id or segment_templates must be provided")
        
        # Get customers (strictly shop-scoped when shop_id is provided)
        cust_filter: Dict[str, Any] = {"id": {"$in": customer_ids}, "user_id": user_id}
        if shop_id:
            cust_filter["shop_id"] = shop_id
        customers = await self.db.customers.find(
            cust_filter,
            {"_id": 0}
        ).to_list(10000)
        
        if not customers:
            raise ValueError("No customers found")
        
        # If using segment-based templates, validate all templates exist
        if segment_templates:
            template_ids = list(segment_templates.values())
            templates = await self.db.templates.find(
                {"id": {"$in": template_ids}, "user_id": user_id},
                {"_id": 0}
            ).to_list(100)
            
            if len(templates) != len(set(template_ids)):
                raise ValueError("One or more templates not found")
            
            # Create a lookup map for templates
            templates_map = {t["id"]: t for t in templates}
        else:
            # Single template mode
            template = await self.db.templates.find_one(
                {"id": template_id, "user_id": user_id},
                {"_id": 0}
            )
            
            if not template:
                raise ValueError("Template not found")
            
            templates_map = {template_id: template}
        
        # Ensure start_time is UTC-aware
        now_utc = datetime.now(timezone.utc)
        if start_time:
            if start_time.tzinfo is None:
                start_time = start_time.replace(tzinfo=timezone.utc)
        else:
            start_time = now_utc

        # Auto-resolve period_tag so monthly/weekly monitoring always has data
        if not period_tag:
            period_tag = start_time.strftime("%Y-%m")

        # Always create a campaign container so scheduler auto-complete & monitoring track all batches
        campaign_id = str(uuid.uuid4())
        initial_campaign_status = "scheduled" if start_time > now_utc + timedelta(seconds=5) else "sending"
        campaign_doc = {
            "_id": campaign_id,
            "campaign_name": campaign_name or f"Campaign {now_utc.strftime('%Y-%m-%d %H:%M')}",
            "user_id": user_id,
            "shop_id": shop_id,
            "file_id": file_id,
            "period_tag": period_tag,
            "offer_strategy": resolved_strategy,
            "ai_mode": resolved_strategy == "automated" or ai_mode,
            "enable_upsell": enable_upsell,
            "fixed_product": fixed_product,
            "fixed_offer_id": fixed_offer_id,
            "fixed_discount": fixed_discount,
            "status": initial_campaign_status,
            "start_time": start_time,
            "cooldown_until": None,
            "cooldown_reason": None,
            "total_customers": len(customers),
            "total_batches": math.ceil(len(customers) / batch_size),
            "completed_batches": 0,
            "messages_sent": 0,
            "messages_failed": 0,
            "created_at": now_utc,
            "updated_at": now_utc,
        }
        await self.db.campaigns.insert_one(campaign_doc)

        # Load shop insights, offers (automated mode only), pinned overrides, and products
        behavior_map = {}
        insights_segment_map = {}
        offer_match_map: Dict[str, Any] = {}  # customer_id -> ranked list of offer docs
        explicit_seg_offers: Dict[str, Dict[str, Any]] = {}
        fixed_offer_doc: Dict[str, Any] = {}
        prod_name_map: Dict[str, str] = {}
        shop_name = ""
        if shop_id:
            if hasattr(self.db, "shops"):
                shop_doc = await self.db.shops.find_one({"id": shop_id}, {"_id": 0, "shop_name": 1})
                shop_name = (shop_doc or {}).get("shop_name", "")

            insight_cursor = self.db.customer_insights.find(
                {"shop_id": shop_id}, {"_id": 0}
            )
            async for ins in insight_cursor:
                behavior_map[ins["customer_id"]] = ins
                insights_segment_map[ins["customer_id"]] = ins.get("segment", "boring")

            # Run 3-Stage Scored Offer Matching ONLY in automated strategy
            if resolved_strategy == "automated":
                try:
                    from services.offers_service import OffersService
                    offers_svc = OffersService(self.db)
                    offer_match_map = await offers_svc.match_offers_to_customers(
                        shop_id, user_id, enable_upsell=enable_upsell
                    )
                except Exception as _offer_err:
                    import logging
                    logging.getLogger(__name__).warning(f"Offer matching skipped: {_offer_err}")

            # Resolve explicit per-segment offer overrides & fixed_offer_id
            selected_offer_ids = set(oid for oid in (segment_offer_map or {}).values() if oid)
            if fixed_offer_id:
                selected_offer_ids.add(fixed_offer_id)
            if selected_offer_ids:
                sel_offers = await self.db.offers.find(
                    {"shop_id": shop_id, "id": {"$in": list(selected_offer_ids)}, "is_active": True},
                    {"_id": 0}
                ).to_list(100)
                sel_by_id = {o["id"]: o for o in sel_offers}
                if segment_offer_map:
                    for seg_k, oid in segment_offer_map.items():
                        if oid and oid in sel_by_id:
                            explicit_seg_offers[seg_k.lower()] = sel_by_id[oid]
                if fixed_offer_id and fixed_offer_id in sel_by_id:
                    fixed_offer_doc = sel_by_id[fixed_offer_id]

            # Fetch products to build name map
            products_cursor = self.db.products.find({"shop_id": shop_id}, {"_id": 0, "product_id": 1, "product_name": 1})
            async for p in products_cursor:
                prod_name_map[p["product_id"]] = p.get("product_name") or p["product_id"]
        
        # Split into batches
        total_batches = math.ceil(len(customers) / batch_size)
        created_batches = []
        
        for i in range(total_batches):
            start_idx = i * batch_size
            end_idx = start_idx + batch_size
            batch_customers = customers[start_idx:end_idx]
            batch_start_time = start_time + timedelta(seconds=i * max(0, int(cooldown_seconds)))
            
            batch_id = str(uuid.uuid4())
            batch_doc = {
                "id": batch_id,
                "campaign_id": campaign_id,
                "campaign_name": campaign_name,
                "file_id": file_id,
                "shop_id": shop_id,
                "user_id": user_id,
                "offer_strategy": resolved_strategy,
                "fixed_product": fixed_product,
                "fixed_offer_id": fixed_offer_id,
                "fixed_discount": fixed_discount,
                "ai_mode": resolved_strategy == "automated" or ai_mode,
                "enable_upsell": enable_upsell,
                "batch_number": i + 1,
                "total_batches": total_batches,
                "customer_count": len(batch_customers),
                "batch_size": batch_size,
                "start_time": batch_start_time.isoformat(),
                "status": BatchStatus.PENDING.value,
                "success_count": 0,
                "failed_count": 0,
                "pending_count": len(batch_customers),
                "priority": priority,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            
            # Add template info based on mode
            if segment_templates:
                batch_doc["segment_templates"] = segment_templates
                batch_doc["mode"] = "segment-based"
            else:
                batch_doc["template_id"] = template_id
                batch_doc["mode"] = "single-template"
            
            await self.db.batches.insert_one(batch_doc)
            
            # Create message records
            messages = []
            for customer in batch_customers:
                # Determine which template to use
                cust_key = customer.get("customer_id") or customer.get("phone", "")
                customer_segment = (insights_segment_map.get(cust_key) or customer.get("segment", "boring")).lower()
                
                if segment_templates:
                    customer_template_id = segment_templates.get(customer_segment)
                    
                    if not customer_template_id:
                        # Fallback to boring or all-style mapping if segment not mapped
                        customer_template_id = segment_templates.get("boring") or segment_templates.get("all")
                    
                    if not customer_template_id:
                        continue  # Skip if no template for this segment
                    
                    customer_template = templates_map[customer_template_id]
                else:
                    customer_template = templates_map[template_id]
                    customer_template_id = template_id
                
                # Fetch behavioral insight for this customer
                cust_insight = behavior_map.get(cust_key) or {}
                customer_offers = list(offer_match_map.get(cust_key) or [])
                seg_override = explicit_seg_offers.get(customer_segment)

                message_content, _, used_offer_id = self.hydrate_customer_message(
                    template_content=customer_template["content"],
                    customer=customer,
                    cust_insight=cust_insight,
                    customer_offers=customer_offers,
                    seg_override=seg_override,
                    prod_name_map=prod_name_map if shop_id else None,
                    offer_strategy=resolved_strategy,
                    fixed_product=fixed_product,
                    fixed_discount=fixed_discount,
                    fixed_offer=fixed_offer_doc or None,
                    shop_name=shop_name,
                )
                
                # Map segment to priority - Hybrid RFM+B Intelligence
                segment_priority_map = {
                    "vip": 1,                    # VIP Champions - highest priority
                    "at_risk": 1,                # At-Risk - urgent (same as VIP)
                    "potential_bulk": 2,         # Potential Bulk - increase spend
                    "loyal_frequent": 3,         # Loyal Frequent - reward habit
                    "boring": 4                  # Boring - low priority
                }
                message_priority = segment_priority_map.get(customer_segment, 4)
                
                message_doc = {
                    "id": str(uuid.uuid4()),
                    "batch_id": batch_id,
                    "campaign_id": campaign_id,  # Phase 4
                    "shop_id": shop_id,          # Phase 4
                    "customer_id": customer["id"],
                    "phone_number": customer["phone"],
                    "customer_name": customer["name"],
                    "customer_segment": customer_segment,
                    "template_id": customer_template_id,
                    "message_content": message_content,
                    "status": MessageStatus.PENDING.value,
                    "priority": message_priority,
                    "scheduled_at": batch_start_time,
                    "next_attempt_at": batch_start_time, # Staggered per batch cooldown
                    "attempt_count": 0,
                    "retry_count": 0,
                    "error_log": [],
                    "processed_at": None,
                    "user_id": user_id,
                    "offer_id": used_offer_id,          # Phase 3: track matched offer
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                messages.append(message_doc)
            
            if messages:
                await self.db.messages.insert_many(messages)
            
            # Remove MongoDB's _id field before adding to response
            batch_response = {k: v for k, v in batch_doc.items() if k != '_id'}
            created_batches.append(batch_response)
        
        return {
            "message": f"Created {total_batches} batches successfully",
            "batches": created_batches
        }

    async def list_batches(self, user_id: str, shop_id: str = None) -> List[Dict[str, Any]]:
        """List all batches for a user (optionally scoped to a single shop)."""
        query: Dict[str, Any] = {"user_id": user_id}
        if shop_id:
            query["shop_id"] = shop_id
        batches = await self.db.batches.find(
            query,
            {"_id": 0}
        ).sort("created_at", -1).to_list(100)
        
        return batches
    
    async def get_batch_messages(self, batch_id: str) -> List[Dict[str, Any]]:
        """Get all messages for a batch."""
        messages = await self.db.messages.find(
            {"batch_id": batch_id},
            {"_id": 0}
        ).to_list(10000)
        
        return messages
    
    async def reschedule_batch(self, batch_id: str, user_id: str) -> bool:
        """Reschedule failed messages in a batch back into pending state."""
        batch = await self.db.batches.find_one(
            {"id": batch_id, "user_id": user_id},
            {"_id": 0}
        )
        
        if not batch:
            raise ValueError("Batch not found")

        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        
        # Reset terminal-failed messages back to pending (syncing both attempt_count & retry_count)
        await self.db.messages.update_many(
            {"batch_id": batch_id, "status": {"$in": ["failed", "failed_final", "failed_permanently"]}},
            {"$set": {
                "status": MessageStatus.PENDING.value,
                "attempt_count": 0,
                "retry_count": 0,
                "failure_reason": None,
                "next_attempt_at": now_utc,
                "updated_at": now_iso,
            }}
        )
        
        # Update batch & parent campaign
        failed_count = batch.get("failed_count", 0)
        await self.db.batches.update_one(
            {"id": batch_id},
            {
                "$set": {
                    "status": BatchStatus.PENDING.value,
                    "priority": 1,
                    "failed_count": 0,
                    "pending_count": failed_count,
                    "updated_at": now_iso,
                }
            }
        )
        if batch.get("campaign_id"):
            await self.db.campaigns.update_one(
                {"_id": batch["campaign_id"], "user_id": user_id},
                {"$set": {"status": "sending", "cooldown_until": None, "updated_at": now_utc}}
            )
            await self._update_campaign_stats(batch["campaign_id"])
        
        return True
    
    async def pause_campaign(self, campaign_id: str, user_id: str) -> Dict[str, Any]:
        """Pause a scheduled or active campaign. Worker stops after finishing current item."""
        now_utc = datetime.now(timezone.utc)
        pausable = ["scheduled", "sending", "pending", "in_progress"]
        result = await self.db.campaigns.update_one(
            {"_id": campaign_id, "user_id": user_id, "status": {"$in": pausable}},
            {"$set": {"status": "paused", "updated_at": now_utc}},
        )
        if result.modified_count == 0:
            existing = await self.db.campaigns.find_one(
                {"_id": campaign_id, "user_id": user_id}, {"_id": 0, "status": 1}
            )
            if not existing:
                raise ValueError("Campaign not found")
            raise ValueError(f"Campaign cannot be paused from '{existing.get('status')}' state")
        return {"message": "Campaign paused", "campaign_id": campaign_id}

    async def resume_campaign(self, campaign_id: str, user_id: str) -> Dict[str, Any]:
        """Resume a paused campaign into 'scheduled' (if start_time is future) or 'sending'."""
        now_utc = datetime.now(timezone.utc)
        existing = await self.db.campaigns.find_one(
            {"_id": campaign_id, "user_id": user_id, "status": "paused"},
            {"_id": 0, "start_time": 1},
        )
        if not existing:
            raise ValueError("Campaign not found or not paused")

        next_status = "sending"
        st = existing.get("start_time")
        if isinstance(st, str):
            try:
                st = datetime.fromisoformat(st.replace("Z", "+00:00"))
            except ValueError:
                st = None
        if isinstance(st, datetime):
            if st.tzinfo is None:
                st = st.replace(tzinfo=timezone.utc)
            if st > now_utc + timedelta(seconds=5):
                next_status = "scheduled"

        result = await self.db.campaigns.update_one(
            {"_id": campaign_id, "user_id": user_id, "status": "paused"},
            {"$set": {"status": next_status, "updated_at": now_utc}},
        )
        if result.modified_count == 0:
            raise ValueError("Campaign not found or not paused")
        return {"message": "Campaign resumed", "campaign_id": campaign_id, "status": next_status}

    async def stop_campaign(self, campaign_id: str, user_id: str) -> Dict[str, Any]:
        """Emergency stop: cancel all pending/paused/retry_wait items for a campaign."""
        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        batch_result = await self.db.batches.update_many(
            {"campaign_id": campaign_id, "user_id": user_id,
             "status": {"$in": [BatchStatus.PENDING.value, BatchStatus.PAUSED.value, BatchStatus.SENDING.value]}},
            {"$set": {"status": "cancelled", "updated_at": now_iso}}
        )
        msg_result = await self.db.messages.update_many(
            {"campaign_id": campaign_id, "user_id": user_id, "status": {"$in": ["pending", "retry_wait", "paused"]}},
            {"$set": {"status": "cancelled", "updated_at": now_iso}}
        )
        await self.db.campaigns.update_one(
            {"_id": campaign_id, "user_id": user_id},
            {"$set": {"status": "stopped", "completed_at": now_utc, "updated_at": now_utc}}
        )
        return {
            "message": "Campaign stopped. Active item finishes; remaining items cancelled.",
            "batches_cancelled": batch_result.modified_count,
            "queue_cancelled": msg_result.modified_count,
        }

    async def clear_all_batches(self, user_id: str, shop_id: str = None) -> Dict[str, Any]:
        """Clear all batches, campaigns and messages for a user (optionally scoped to one shop)."""
        filt: Dict[str, Any] = {"user_id": user_id}
        if shop_id:
            filt["shop_id"] = shop_id
        messages_result = await self.db.messages.delete_many(filt)
        batches_result = await self.db.batches.delete_many(filt)
        campaigns_result = await self.db.campaigns.delete_many(filt)
        
        return {
            "message": "All batches, campaigns and messages cleared successfully",
            "batches_deleted": batches_result.deleted_count,
            "messages_deleted": messages_result.deleted_count,
            "campaigns_deleted": campaigns_result.deleted_count,
        }

    async def pause_batch(self, batch_id: str, user_id: str) -> Dict[str, Any]:
        """Pause a scheduled batch and lock remaining pending messages."""
        batch = await self.db.batches.find_one({"id": batch_id, "user_id": user_id}, {"_id": 0})
        if not batch:
            raise ValueError("Batch not found")
        if batch.get("status") in [BatchStatus.COMPLETED.value]:
            raise ValueError("Completed batch cannot be paused")

        now_iso = datetime.now(timezone.utc).isoformat()
        pending_update = await self.db.messages.update_many(
            {"batch_id": batch_id, "user_id": user_id, "status": {"$in": [MessageStatus.PENDING.value, "retry_wait"]}},
            {"$set": {"status": "paused", "updated_at": now_iso}}
        )
        await self.db.batches.update_one(
            {"id": batch_id, "user_id": user_id},
            {"$set": {"status": BatchStatus.PAUSED.value, "updated_at": now_iso}}
        )
        if batch.get("campaign_id"):
            await self._update_campaign_stats(batch["campaign_id"])

        return {"message": "Batch paused", "messages_paused": pending_update.modified_count}

    async def resume_batch(self, batch_id: str, user_id: str) -> Dict[str, Any]:
        """Resume a paused batch."""
        batch = await self.db.batches.find_one({"id": batch_id, "user_id": user_id}, {"_id": 0})
        if not batch:
            raise ValueError("Batch not found")
        if batch.get("status") == BatchStatus.COMPLETED.value:
            raise ValueError("Completed batch cannot be resumed")

        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        paused_update = await self.db.messages.update_many(
            {"batch_id": batch_id, "user_id": user_id, "status": "paused"},
            {"$set": {"status": MessageStatus.PENDING.value, "next_attempt_at": now_utc, "updated_at": now_iso}}
        )
        await self.db.batches.update_one(
            {"id": batch_id, "user_id": user_id},
            {"$set": {"status": BatchStatus.PENDING.value, "updated_at": now_iso}}
        )
        if batch.get("campaign_id"):
            await self._update_campaign_stats(batch["campaign_id"])

        return {"message": "Batch resumed", "messages_reactivated": paused_update.modified_count}

    async def update_batch(
        self,
        batch_id: str,
        user_id: str,
        start_time: datetime = None,
        template_id: str = None,
        segment_templates: Dict[str, str] = None,
    ) -> Dict[str, Any]:
        """Edit batch schedule time and template assignment for unsent messages."""
        batch = await self.db.batches.find_one({"id": batch_id, "user_id": user_id}, {"_id": 0})
        if not batch:
            raise ValueError("Batch not found")
        if batch.get("status") in [BatchStatus.SENDING.value, BatchStatus.COMPLETED.value]:
            raise ValueError("Only non-running batches can be edited")

        updates = {}
        if start_time is not None:
            if start_time.tzinfo is None:
                start_time = start_time.replace(tzinfo=timezone.utc)
            updates["start_time"] = start_time.isoformat()

        editable_statuses = [MessageStatus.PENDING.value, "paused", "retry_wait", "failed", "failed_permanently"]
        message_query = {"batch_id": batch_id, "user_id": user_id, "status": {"$in": editable_statuses}}

        if start_time is not None:
            await self.db.messages.update_many(
                message_query,
                {"$set": {"scheduled_at": start_time, "next_attempt_at": start_time, "updated_at": datetime.now(timezone.utc).isoformat()}}
            )

        # Update message templates/content when requested (unified path for segment_templates & template_id)
        if segment_templates or template_id:
            if segment_templates:
                template_ids = list(set(segment_templates.values()))
                templates = await self.db.templates.find({"id": {"$in": template_ids}, "user_id": user_id}, {"_id": 0}).to_list(100)
                if len(templates) != len(template_ids):
                    raise ValueError("One or more templates not found")
                template_map = {t["id"]: t for t in templates}
                updates["segment_templates"] = segment_templates
                updates["mode"] = "segment-based"
            else:
                tpl_single = await self.db.templates.find_one({"id": template_id, "user_id": user_id}, {"_id": 0})
                if not tpl_single:
                    raise ValueError("Template not found")
                template_map = {template_id: tpl_single}
                updates["template_id"] = template_id
                updates["mode"] = "single-template"

            shop_id = batch.get("shop_id")
            offer_strategy = self._resolve_offer_strategy(
                batch.get("offer_strategy"),
                batch.get("ai_mode", False),
                batch.get("fixed_product"),
                batch.get("fixed_offer_id"),
            )
            fixed_product = batch.get("fixed_product")
            fixed_discount = batch.get("fixed_discount")
            fixed_offer_id = batch.get("fixed_offer_id")
            enable_upsell = batch.get("enable_upsell", False)

            behavior_map: Dict[str, Any] = {}
            offer_match_map: Dict[str, Any] = {}
            prod_name_map: Dict[str, str] = {}
            fixed_offer_doc: Dict[str, Any] = {}
            shop_name = ""

            if shop_id:
                if hasattr(self.db, "shops"):
                    sdoc = await self.db.shops.find_one({"id": shop_id}, {"_id": 0, "shop_name": 1})
                    shop_name = (sdoc or {}).get("shop_name", "")
                insight_cursor = self.db.customer_insights.find({"shop_id": shop_id}, {"_id": 0})
                async for ins in insight_cursor:
                    behavior_map[ins["customer_id"]] = ins
                products_cursor = self.db.products.find({"shop_id": shop_id}, {"_id": 0, "product_id": 1, "product_name": 1})
                async for p in products_cursor:
                    prod_name_map[p["product_id"]] = p.get("product_name") or p["product_id"]
                if offer_strategy == "automated":
                    try:
                        from services.offers_service import OffersService
                        offer_match_map = await OffersService(self.db).match_offers_to_customers(
                            shop_id, user_id, enable_upsell=enable_upsell
                        )
                    except Exception:
                        pass
                elif fixed_offer_id:
                    fixed_offer_doc = await self.db.offers.find_one(
                        {"shop_id": shop_id, "id": fixed_offer_id, "is_active": True}, {"_id": 0}
                    ) or {}

            msgs = await self.db.messages.find(message_query, {"_id": 0, "id": 1, "customer_id": 1, "customer_segment": 1}).to_list(10000)
            customer_ids = [m["customer_id"] for m in msgs if m.get("customer_id")]
            customers = await self.db.customers.find({"id": {"$in": customer_ids}, "user_id": user_id}, {"_id": 0}).to_list(10000)
            customer_map = {c["id"]: c for c in customers}

            for msg in msgs:
                customer = customer_map.get(msg.get("customer_id"))
                if not customer:
                    continue
                if segment_templates:
                    seg = (msg.get("customer_segment") or "boring").lower()
                    selected_tpl_id = segment_templates.get(seg) or segment_templates.get("boring") or segment_templates.get("all")
                    if not selected_tpl_id:
                        continue
                else:
                    selected_tpl_id = template_id

                tpl = template_map.get(selected_tpl_id)
                if not tpl:
                    continue

                cust_key = customer.get("customer_id") or customer.get("phone", "")
                cust_insight = behavior_map.get(cust_key) or {}
                new_content, _, used_offer_id = self.hydrate_customer_message(
                    template_content=tpl["content"],
                    customer=customer,
                    cust_insight=cust_insight,
                    customer_offers=list(offer_match_map.get(cust_key) or []),
                    prod_name_map=prod_name_map if shop_id else None,
                    offer_strategy=offer_strategy,
                    fixed_product=fixed_product,
                    fixed_discount=fixed_discount,
                    fixed_offer=fixed_offer_doc or None,
                    shop_name=shop_name,
                )

                await self.db.messages.update_one(
                    {"id": msg["id"], "user_id": user_id},
                    {"$set": {
                        "template_id": selected_tpl_id,
                        "message_content": new_content,
                        "offer_id": used_offer_id,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }}
                )

        if updates:
            await self.db.batches.update_one({"id": batch_id, "user_id": user_id}, {"$set": updates})
            if batch.get("campaign_id"):
                await self._update_campaign_stats(batch["campaign_id"])

        return {"message": "Batch updated successfully", "batch_id": batch_id}

    async def delete_batch(self, batch_id: str, user_id: str) -> Dict[str, Any]:
        """Delete an extra/wrongly created batch and its messages."""
        batch = await self.db.batches.find_one({"id": batch_id, "user_id": user_id}, {"_id": 0})
        if not batch:
            raise ValueError("Batch not found")
        if batch.get("status") == BatchStatus.SENDING.value:
            raise ValueError("Cannot delete a batch while sending")

        messages_result = await self.db.messages.delete_many({"batch_id": batch_id, "user_id": user_id})
        batch_result = await self.db.batches.delete_one({"id": batch_id, "user_id": user_id})

        if batch.get("campaign_id"):
            remaining = await self.db.batches.count_documents({"campaign_id": batch.get("campaign_id"), "user_id": user_id})
            if remaining == 0:
                await self.db.campaigns.delete_one({"_id": batch.get("campaign_id"), "user_id": user_id})
            else:
                await self._update_campaign_stats(batch.get("campaign_id"))

        return {
            "message": "Batch deleted successfully",
            "batch_deleted": batch_result.deleted_count,
            "messages_deleted": messages_result.deleted_count,
        }
    
    async def _update_campaign_stats(self, campaign_id: str):
        """Update campaign statistics with per-segment breakdown."""
        batches = await self.db.batches.find({"campaign_id": campaign_id}, {"_id": 0}).to_list(1000)
        if not batches:
            return

        completed_batches = sum(1 for b in batches if b["status"] in ["completed", "failed", "cancelled"])
        total_sent = sum(b.get("success_count", 0) for b in batches)
        total_failed = sum(b.get("failed_count", 0) for b in batches)
        total_customers = sum(b.get("customer_count", 0) for b in batches)

        # Per-segment aggregation from message records
        segment_pipeline = [
            {"$match": {"batch_id": {"$in": [b["id"] for b in batches]}}},
            {"$group": {
                "_id": "$customer_segment",
                "total": {"$sum": 1},
                "sent": {"$sum": {"$cond": [{"$in": ["$status", ["sent", "delivered"]]}, 1, 0]}},
                "failed": {"$sum": {"$cond": [{"$in": ["$status", ["failed", "failed_final", "failed_permanently"]]}, 1, 0]}},
            }}
        ]
        seg_cursor = self.db.messages.aggregate(segment_pipeline)
        segment_stats = {}
        async for doc in seg_cursor:
            seg = doc["_id"] or "boring"
            segment_stats[seg] = {
                "total": doc["total"],
                "sent": doc["sent"],
                "failed": doc["failed"],
                "pct": round(doc["sent"] / doc["total"] * 100, 1) if doc["total"] > 0 else 0,
            }

        all_statuses = {b["status"] for b in batches}
        if all_statuses <= {"completed", "failed", "cancelled"}:
            status = "completed"
        elif "sending" in all_statuses or "in_progress" in all_statuses:
            status = "sending"
        elif completed_batches > 0:
            status = "in_progress"
        elif "stopped" in all_statuses or "cancelled" in all_statuses:
            status = "stopped"
        else:
            status = "pending"

        await self.db.campaigns.update_one(
            {"_id": campaign_id},
            {"$set": {
                "status": status,
                "completed_batches": completed_batches,
                "total_batches": len(batches),
                "total_customers": total_customers,
                "messages_sent": total_sent,
                "messages_failed": total_failed,
                "segment_stats": segment_stats,
                "updated_at": datetime.now(timezone.utc),
            }}
        )
