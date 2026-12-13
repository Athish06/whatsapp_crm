"""
Monitoring service for campaign, batch, and message drill-down.
Provides advanced analytics, error categorization, and rescheduling logic.
"""
from typing import Dict, Any, List, Optional
from datetime import datetime, timezone, timedelta
from config.database import get_db

TERMINAL_FAILED_STATUSES = ["failed", "failed_final", "failed_permanently"]


async def get_campaign_metrics(db: Any, campaign_id: str) -> Dict[str, Any]:
    """Single source of truth for campaign-level message counters and failure breakdown."""
    status_docs = await db.messages.aggregate([
        {"$match": {"campaign_id": campaign_id}},
        {"$group": {"_id": "$status", "count": {"$sum": 1}}},
    ]).to_list(None)
    counts = {doc["_id"]: doc["count"] for doc in status_docs}

    total = sum(counts.values())
    sent = counts.get("sent", 0) + counts.get("delivered", 0)
    failed = sum(counts.get(s, 0) for s in TERMINAL_FAILED_STATUSES)
    pending = counts.get("pending", 0)
    processing = counts.get("processing", 0)
    retry_wait = counts.get("retry_wait", 0)
    cancelled = counts.get("cancelled", 0)
    resolved = counts.get("resolved", 0)

    return {
        "total": total,
        "sent": sent,
        "failed": failed,
        "pending": pending + processing + retry_wait,
        "pending_only": pending,
        "processing": processing,
        "retry_wait": retry_wait,
        "cancelled": cancelled,
        "resolved": resolved,
        "progress_pct": round(sent / total * 100, 1) if total > 0 else 0,
    }


def _iso_utc(val: Any) -> Any:
    if isinstance(val, datetime):
        dt = val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    return val


class MonitoringService:
    def __init__(self, db: Any):
        self.db = db

    async def get_campaign_overview(self, shop_id: str, user_id: str) -> List[Dict[str, Any]]:
        """All campaigns for a shop with aggregated stats from the campaigns collection."""
        # The campaigns collection already maintains live aggregated stats
        # thanks to Phase 4 updates in scheduler_service.py.
        cursor = self.db.campaigns.find(
            {"shop_id": shop_id, "user_id": user_id},
            {"_id": 1, "campaign_name": 1, "status": 1, "created_at": 1, 
             "completed_at": 1, "updated_at": 1,
             "total_batches": 1, "completed_batches": 1,
             "total_customers": 1, "messages_sent": 1, "messages_failed": 1,
             "segment_stats": 1, "period_tag": 1}
        ).sort("created_at", -1)
        
        campaigns = await cursor.to_list(100)
        for c in campaigns:
            c["id"] = str(c.pop("_id"))
            for dt_field in ("created_at", "completed_at", "updated_at", "cooldown_until"):
                if dt_field in c:
                    c[dt_field] = _iso_utc(c.get(dt_field))
        return campaigns

    async def get_campaign_detail(self, campaign_id: str, user_id: str) -> Dict[str, Any]:
        """Single campaign with per-batch breakdown and aggregated message stats."""
        # Get campaign
        from bson import ObjectId
        campaign = await self.db.campaigns.find_one(
            {"_id": campaign_id, "user_id": user_id}
        )
        if not campaign:
            return None
        campaign["id"] = str(campaign.pop("_id"))
        for dt_field in ("created_at", "completed_at", "updated_at", "cooldown_until"):
            if dt_field in campaign:
                campaign[dt_field] = _iso_utc(campaign.get(dt_field))

        # Get batches
        batches = await self.db.batches.find(
            {"campaign_id": campaign_id, "user_id": user_id},
            {"_id": 0}
        ).sort("batch_number", 1).to_list(1000)

        # Shared single-source-of-truth message metrics
        stats = await get_campaign_metrics(self.db, campaign_id)

        return {
            "campaign": campaign,
            "batches": batches,
            "stats": {
                "total": stats["total"],
                "sent": stats["sent"],
                "failed": stats["failed"],
                "pending": stats["pending"],
                "retry_wait": stats["retry_wait"],
                "cancelled": stats["cancelled"],
                "resolved": stats["resolved"],
            }
        }

    async def get_batch_detail(self, batch_id: str, user_id: str) -> Dict[str, Any]:
        """All messages in a batch with status + error details."""
        batch = await self.db.batches.find_one(
            {"id": batch_id, "user_id": user_id},
            {"_id": 0}
        )
        if not batch:
            return None

        messages = await self.db.messages.find(
            {"batch_id": batch_id, "user_id": user_id},
            {"_id": 0, "id": 1, "customer_id": 1, "customer_name": 1, "phone_number": 1, "customer_segment": 1, 
             "template_id": 1, "offer_id": 1, "status": 1, "failure_reason": 1, "error_log": 1, "priority": 1,
             "updated_at": 1, "message_content": 1, "content": 1}
        ).sort("updated_at", -1).to_list(5000)

        for m in messages:
            if not (m.get("message_content") or "").strip() and (m.get("content") or "").strip():
                m["message_content"] = m["content"]

        # Backfill readable preview if an older/empty-offer message row stored blank message_content
        missing_msgs = [m for m in messages if not (m.get("message_content") or "").strip()]
        if missing_msgs:
            from services.batch_service import BatchService
            resolved_strategy = BatchService._resolve_offer_strategy(
                batch.get("offer_strategy"),
                batch.get("ai_mode", False),
                batch.get("fixed_product"),
                batch.get("fixed_offer_id"),
            )
            shop_id = batch.get("shop_id")
            shop_name = ""
            if shop_id and hasattr(self.db, "shops"):
                sdoc = await self.db.shops.find_one({"id": shop_id}, {"_id": 0, "shop_name": 1})
                shop_name = (sdoc or {}).get("shop_name", "")

            tpl_ids = list({m.get("template_id") for m in missing_msgs if m.get("template_id")})
            tpl_map: Dict[str, str] = {}
            if tpl_ids and hasattr(self.db, "templates"):
                async for t in self.db.templates.find({"id": {"$in": tpl_ids}}, {"_id": 0, "id": 1, "content": 1}):
                    tpl_map[t["id"]] = t.get("content", "")

            cust_ids = list({m.get("customer_id") for m in missing_msgs if m.get("customer_id")})
            cust_map: Dict[str, Dict[str, Any]] = {}
            if cust_ids and hasattr(self.db, "customers"):
                async for c in self.db.customers.find({"id": {"$in": cust_ids}}, {"_id": 0}):
                    cust_map[c["id"]] = c

            ins_keys = list({
                c.get("customer_id") or c.get("phone")
                for c in cust_map.values()
                if c.get("customer_id") or c.get("phone")
            })
            ins_map: Dict[str, Dict[str, Any]] = {}
            if shop_id and ins_keys and hasattr(self.db, "customer_insights"):
                async for ins in self.db.customer_insights.find(
                    {"shop_id": shop_id, "customer_id": {"$in": ins_keys}}, {"_id": 0}
                ):
                    ins_map[ins["customer_id"]] = ins

            for m in missing_msgs:
                cust = cust_map.get(m.get("customer_id")) or {
                    "name": m.get("customer_name", ""),
                    "phone": m.get("phone_number", ""),
                    "segment": m.get("customer_segment", "boring"),
                }
                ckey = cust.get("customer_id") or cust.get("phone", "")
                ins = ins_map.get(ckey) or {}
                tpl_content = tpl_map.get(m.get("template_id") or "") or "{{customer_name}}"
                reconstructed, _, _ = BatchService.hydrate_customer_message(
                    template_content=tpl_content,
                    customer=cust,
                    cust_insight=ins,
                    offer_strategy=resolved_strategy,
                    fixed_product=batch.get("fixed_product"),
                    fixed_discount=batch.get("fixed_discount"),
                    shop_name=shop_name,
                )
                m["message_content"] = reconstructed
                m["content_reconstructed"] = True

        return {
            "batch": batch,
            "messages": messages
        }

    async def get_failed_messages(self, campaign_id: str, user_id: str) -> Dict[str, Any]:
        """All failed messages with categorized failure reasons."""
        messages = await self.db.messages.find(
            {"campaign_id": campaign_id, "user_id": user_id, "status": {"$in": TERMINAL_FAILED_STATUSES}},
            {"_id": 0, "id": 1, "customer_name": 1, "phone_number": 1, "status": 1, "failure_reason": 1, "attempt_count": 1, "error_log": 1}
        ).to_list(10000)

        # Categorize
        reasons = {
            "rate_limit": 0,
            "network": 0,
            "invalid_number": 0,
            "unknown": 0
        }
        
        for msg in messages:
            reason = msg.get("failure_reason", "")
            if reason == "rate_limit":
                reasons["rate_limit"] += 1
            elif reason == "invalid_number":
                reasons["invalid_number"] += 1
            elif "network" in str(reason).lower() or "timeout" in str(reason).lower():
                reasons["network"] += 1
            else:
                reasons["unknown"] += 1

        return {
            "total_failed": len(messages),
            "reasons_breakdown": reasons,
            "messages": messages
        }

    async def reschedule_failed(self, campaign_id: str, user_id: str, mode: str = "failed") -> Dict[str, Any]:
        """
        Reschedule failed messages.
        mode: "failed" | "all_pending" | "specific_batch"
        """
        query: Dict[str, Any] = {"campaign_id": campaign_id, "user_id": user_id}
        
        if mode == "failed":
            query["status"] = {"$in": TERMINAL_FAILED_STATUSES}
        elif mode == "all_pending":
            query["status"] = {"$in": [*TERMINAL_FAILED_STATUSES, "pending", "retry_wait", "cancelled"]}
        
        messages = await self.db.messages.find(query, {"_id": 0, "id": 1, "batch_id": 1, "failure_reason": 1}).to_list(None)
        
        rescheduled = 0
        skipped = 0
        reasons_skipped: Dict[str, int] = {}
        affected_batches = set()

        now = datetime.now(timezone.utc)
        from services.whatsapp_sender import _next_working_window_ist_utc

        for msg in messages:
            reason = msg.get("failure_reason", "")
            
            # Smart rescheduling logic — never retry invalid_number automatically
            if reason == "invalid_number":
                skipped += 1
                reasons_skipped["invalid_number"] = reasons_skipped.get("invalid_number", 0) + 1
                continue
                
            next_attempt_at = now
            if reason == "rate_limit":
                next_attempt_at = _next_working_window_ist_utc()
            elif "network" in str(reason).lower() or "timeout" in str(reason).lower():
                next_attempt_at = now + timedelta(minutes=5)
                
            await self.db.messages.update_one(
                {"id": msg["id"]},
                {"$set": {
                    "status": "pending",
                    "next_attempt_at": next_attempt_at,
                    "attempt_count": 0,
                    "retry_count": 0,
                    "locked_at": None,
                    "failure_reason": None,
                    "updated_at": now.isoformat()
                }}
            )
            if msg.get("batch_id"):
                affected_batches.add(msg["batch_id"])
            rescheduled += 1

        if rescheduled > 0:
            if affected_batches:
                await self.db.batches.update_many(
                    {"id": {"$in": list(affected_batches)}},
                    {"$set": {"status": "pending", "updated_at": now.isoformat()}}
                )
            await self.db.campaigns.update_one(
                {"_id": campaign_id, "user_id": user_id},
                {"$set": {"status": "sending", "cooldown_until": None, "cooldown_reason": None, "updated_at": now}}
            )

        return {
            "rescheduled": rescheduled,
            "skipped": skipped,
            "reasons_skipped": reasons_skipped
        }

    async def get_period_summary(self, shop_id: str, period_tag: str, user_id: Optional[str] = None) -> Dict[str, Any]:
        """Stats for a specific upload period (e.g. 2026-06), strictly scoped to shop + owner."""
        query: Dict[str, Any] = {"shop_id": shop_id, "period_tag": period_tag}
        if user_id:
            query["user_id"] = user_id
        campaigns = await self.db.campaigns.find(query, {"_id": 0}).to_list(None)
        
        total_campaigns = len(campaigns)
        total_customers_targeted = sum(c.get("total_customers", 0) for c in campaigns)
        total_sent = sum(c.get("messages_sent", 0) for c in campaigns)
        total_failed = sum(c.get("messages_failed", 0) for c in campaigns)
        total_attempts = total_sent + total_failed
        avg_success_rate = round(total_sent / total_attempts, 4) if total_attempts > 0 else 0.0
        
        return {
            "period_tag": period_tag,
            "total_campaigns": total_campaigns,
            "total_customers_targeted": total_customers_targeted,
            "total_sent": total_sent,
            "total_delivered": total_sent,      # aligned with BatchMonitorPage PeriodSummaryWidget
            "total_failed": total_failed,
            "avg_success_rate": avg_success_rate,
            "campaigns": campaigns
        }
