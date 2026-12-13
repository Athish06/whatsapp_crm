"""
Batch routes for campaign management.
"""
from fastapi import APIRouter, HTTPException, Depends, Query
from typing import Any, Optional
from datetime import datetime, timezone
from schemas import BatchCreate, BatchSplitEstimate, BatchUpdateRequest
from services import BatchService
from middleware import get_current_user
from config import get_db

router = APIRouter(prefix="/batches", tags=["batches"])


@router.post("/estimate", response_model=BatchSplitEstimate)
async def estimate_batch_split(
    total_customers: int = Query(..., description="Total number of customers"),
    batch_size: int = Query(100, description="Batch size")
):
    """Estimate batch splitting metrics."""
    result = BatchService.estimate_batch_split(total_customers, batch_size)
    return BatchSplitEstimate(**result)


@router.post("/create")
async def create_batch(
    batch_data: BatchCreate,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db)
):
    """Create a batch campaign.
    
    Supports two modes:
    1. Single template: Provide template_id - all customers get same template
    2. Segment-based: Provide segment_templates - different templates for different segments
    
    Campaign tracking: Provide campaign_name and file_id for campaign tracking in MongoDB
    """
    try:
        service = BatchService(db)
        user_id = current_user.get("user_id") or current_user.get("id")
        result = await service.create_batch(
            customer_ids=batch_data.customer_ids,
            batch_size=batch_data.batch_size,
            start_time=batch_data.start_time,
            priority=batch_data.priority,
            user_id=user_id,
            template_id=batch_data.template_id,
            segment_templates=batch_data.segment_templates,
            campaign_name=batch_data.campaign_name,
            file_id=batch_data.file_id,
            shop_id=batch_data.shop_id,
            offer_strategy=getattr(batch_data, 'offer_strategy', None),
            ai_mode=batch_data.ai_mode if hasattr(batch_data, 'ai_mode') else False,
            fixed_product=batch_data.fixed_product if hasattr(batch_data, 'fixed_product') else None,
            fixed_offer_id=getattr(batch_data, 'fixed_offer_id', None),
            fixed_discount=getattr(batch_data, 'fixed_discount', None),
            segment_offer_map=batch_data.segment_offers if hasattr(batch_data, 'segment_offers') else None,
            enable_upsell=batch_data.enable_upsell if hasattr(batch_data, 'enable_upsell') else False,
            period_tag=batch_data.period_tag if hasattr(batch_data, 'period_tag') else None,
        )
        
        # The scheduler worker (7s poll) will automatically pick up
        # the newly enqueued items — no manual trigger needed.
        
        return result
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/list")
async def list_batches(
    shop_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db)
):
    """List all batches for the current user (optionally filtered by shop_id)."""
    user_id = current_user.get("user_id") or current_user.get("id")
    service = BatchService(db)
    batches = await service.list_batches(user_id, shop_id=shop_id)
    return {"batches": batches}


@router.get("/file/{file_id}/summary")
async def get_file_schedule_summary(
    file_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db)
):
    """Get scheduling summary for a specific uploaded file."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")

        campaigns = await db.campaigns.find(
            {"user_id": user_id, "file_id": file_id},
            {"_id": 0, "campaign_name": 1, "created_at": 1, "status": 1}
        ).sort("created_at", -1).to_list(100)

        batches = await db.batches.find(
            {"user_id": user_id, "file_id": file_id},
            {"_id": 0, "id": 1, "status": 1, "success_count": 1, "failed_count": 1, "customer_count": 1, "created_at": 1}
        ).to_list(5000)

        queue_pending = await db.messages.count_documents({"user_id": user_id, "batch_id": {"$in": [b.get("id") for b in batches if b.get("id")]}, "status": "pending"}) if batches else 0

        batch_ids = [b.get("id") for b in batches if b.get("id")]
        if batch_ids:
            sent_messages = await db.messages.count_documents(
                {"user_id": user_id, "batch_id": {"$in": batch_ids}, "status": {"$in": ["sent", "delivered"]}}
            )
            failed_messages = await db.messages.count_documents(
                {"user_id": user_id, "batch_id": {"$in": batch_ids}, "status": {"$in": ["failed", "failed_permanently"]}}
            )
        else:
            sent_messages = 0
            failed_messages = 0

        return {
            "file_id": file_id,
            "schedule_count": len(campaigns),
            "total_batches": len(batches),
            "active_batches": sum(1 for b in batches if b.get("status") in ["pending", "scheduled", "sending"]),
            "messages_sent": sent_messages,
            "messages_failed": failed_messages,
            "messages_in_queue": queue_pending,
            "last_scheduled_at": campaigns[0].get("created_at") if campaigns else None,
            "campaigns": campaigns,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{batch_id}/reschedule")
async def reschedule_batch(
    batch_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db)
):
    """Reschedule a failed batch. Scheduler worker picks up items automatically."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")
        service = BatchService(db)
        await service.reschedule_batch(batch_id, user_id)
        return {"message": "Batch rescheduled successfully"}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.patch("/{batch_id}")
async def update_batch(
    batch_id: str,
    payload: BatchUpdateRequest,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db)
):
    """Edit scheduled batch time/templates before it is completed."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")
        service = BatchService(db)
        result = await service.update_batch(
            batch_id=batch_id,
            user_id=user_id,
            start_time=payload.start_time,
            template_id=payload.template_id,
            segment_templates=payload.segment_templates,
        )
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{batch_id}/pause")
async def pause_batch(
    batch_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db)
):
    """Pause a scheduled batch."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")
        service = BatchService(db)
        return await service.pause_batch(batch_id, user_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{batch_id}/resume")
async def resume_batch(
    batch_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db)
):
    """Resume a paused batch. Scheduler worker picks up items automatically."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")
        service = BatchService(db)
        result = await service.resume_batch(batch_id, user_id)
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/{batch_id}")
async def delete_batch(
    batch_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db)
):
    """Delete extra/wrongly created scheduled batch."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")
        service = BatchService(db)
        return await service.delete_batch(batch_id, user_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{batch_id}/messages")
async def get_batch_messages(
    batch_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db)
):
    """Get all messages for a batch."""
    service = BatchService(db)
    messages = await service.get_batch_messages(batch_id)
    return {"messages": messages}


@router.delete("/clear-all")
async def clear_all_batches(
    shop_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db)
):
    """Clear all batches and messages for the current user (optionally scoped to one shop)."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")
        service = BatchService(db)
        result = await service.clear_all_batches(user_id, shop_id=shop_id)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/campaigns/list")
async def list_campaigns(
    shop_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db),
):
    """List all campaigns with live stats (sent, failed, segment breakdown)."""
    try:
        from services.monitoring_service import get_campaign_metrics
        user_id = current_user.get("user_id") or current_user.get("id")
        camp_query = {"user_id": user_id}
        if shop_id:
            camp_query["shop_id"] = shop_id
        campaigns = await db.campaigns.find(
            camp_query
        ).sort("created_at", -1).to_list(100)

        result = []
        for c in campaigns:
            c["_id"] = str(c["_id"])
            for dt_field in ("created_at", "updated_at", "completed_at", "cooldown_until"):
                if isinstance(c.get(dt_field), datetime):
                    dt = c[dt_field]
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    c[dt_field] = dt.isoformat()

            stats = await get_campaign_metrics(db, c["_id"])
            c["live_sent"] = stats["sent"]
            c["live_failed"] = stats["failed"]
            c["live_pending"] = stats["pending"]
            c["live_retry_wait"] = stats["retry_wait"]

            result.append(c)

        return {"campaigns": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/campaigns/{campaign_id}/stop")
async def stop_campaign(
    campaign_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db),
):
    """Emergency stop: cancel all pending batches for a campaign."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")
        service = BatchService(db)
        result = await service.stop_campaign(campaign_id, user_id)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@router.get("/campaigns/{campaign_id}")
async def get_campaign_details(
    campaign_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db)
):
    """Get detailed information about a campaign including its batches."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")
        
        # Get campaign
        campaign = await db.campaigns.find_one(
            {"_id": campaign_id, "user_id": user_id}
        )
        
        if not campaign:
            raise HTTPException(status_code=404, detail="Campaign not found")
        
        # Get batches for this campaign
        batches = await db.batches.find(
            {"campaign_id": campaign_id},
            {"_id": 0}
        ).sort("batch_number", 1).to_list(1000)

        # Get live campaign_batches map for this campaign
        campaign_batches = await db.campaign_batches.find(
            {"campaign_id": campaign_id, "user_id": user_id},
            {"_id": 0}
        ).sort("batch_number", 1).to_list(1000)
        
        # Convert datetime fields
        if isinstance(campaign.get("created_at"), datetime):
            dt = campaign["created_at"]
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            campaign["created_at"] = dt.isoformat()
        if isinstance(campaign.get("updated_at"), datetime):
            dt = campaign["updated_at"]
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            campaign["updated_at"] = dt.isoformat()
        if isinstance(campaign.get("completed_at"), datetime):
            dt = campaign["completed_at"]
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            campaign["completed_at"] = dt.isoformat()
        campaign["_id"] = str(campaign["_id"])
        
        return {
            "campaign": campaign,
            "batches": batches,
            "campaign_batches": campaign_batches,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/queue/stats")
async def get_queue_stats(
    shop_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db)
):
    """Get message queue statistics scoped to current user (and optional shop)."""
    try:
        from services.scheduler_service import compute_queue_stats
        user_id = current_user.get("user_id") or current_user.get("id")
        return await compute_queue_stats(db, user_id=user_id, shop_id=shop_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ══════════════════════════════════════════════════════════════════════════════
# Campaign Control Endpoints (Scheduler Integration)
# ══════════════════════════════════════════════════════════════════════════════

@router.post("/campaigns/{campaign_id}/pause")
async def pause_campaign(
    campaign_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db),
):
    """Pause a scheduled or sending campaign. Worker stops after finishing current item."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")
        return await BatchService(db).pause_campaign(campaign_id, user_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/campaigns/{campaign_id}/resume")
async def resume_campaign(
    campaign_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db),
):
    """Resume a paused campaign. Worker picks up items on next poll cycle."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")
        return await BatchService(db).resume_campaign(campaign_id, user_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/campaigns/{campaign_id}/cancel")
async def cancel_campaign(
    campaign_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db),
):
    """Cancel a campaign. Purge remaining pending queue items."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")

        # Set campaign to cancelled
        await db.campaigns.update_one(
            {"_id": campaign_id, "user_id": user_id},
            {"$set": {"status": "cancelled", "completed_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc)}},
        )

        # Cancel all pending/paused/retry_wait queue items in messages
        queue_result = await db.messages.update_many(
            {"campaign_id": campaign_id, "user_id": user_id, "status": {"$in": ["pending", "retry_wait", "paused"]}},
            {"$set": {"status": "cancelled", "updated_at": datetime.now(timezone.utc).isoformat()}},
        )

        # Cancel active/scheduled/paused batches
        await db.batches.update_many(
            {"campaign_id": campaign_id, "user_id": user_id, "status": {"$in": ["pending", "scheduled", "sending", "in_progress", "paused"]}},
            {"$set": {"status": "cancelled"}},
        )

        return {
            "message": "Campaign cancelled",
            "messages_cancelled": queue_result.modified_count,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/campaigns/{campaign_id}/live-stats")
async def get_campaign_live_stats(
    campaign_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db),
):
    """Real-time stats for the campaign monitor dashboard."""
    try:
        user_id = current_user.get("user_id") or current_user.get("id")

        campaign = await db.campaigns.find_one(
            {"_id": campaign_id, "user_id": user_id}
        )
        if not campaign:
            raise HTTPException(status_code=404, detail="Campaign not found")

        from services.monitoring_service import get_campaign_metrics
        metrics = await get_campaign_metrics(db, campaign_id)

        # Convert datetimes
        c_status = campaign.get("status", "pending")
        created_at = campaign.get("created_at")
        if isinstance(created_at, datetime):
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            created_at = created_at.isoformat()

        completed_at = campaign.get("completed_at")
        if isinstance(completed_at, datetime):
            if completed_at.tzinfo is None:
                completed_at = completed_at.replace(tzinfo=timezone.utc)
            completed_at = completed_at.isoformat()

        cooldown_until = campaign.get("cooldown_until")
        if isinstance(cooldown_until, datetime):
            if cooldown_until.tzinfo is None:
                cooldown_until = cooldown_until.replace(tzinfo=timezone.utc)
            cooldown_until = cooldown_until.isoformat()

        return {
            "campaign_id": campaign_id,
            "campaign_name": campaign.get("campaign_name", ""),
            "status": c_status,
            "cooldown_until": cooldown_until,
            "cooldown_reason": campaign.get("cooldown_reason"),
            "total_targeted": metrics["total"],
            "delivered": metrics["sent"],
            "pending": metrics["pending_only"] + metrics["processing"],
            "retry_wait": metrics["retry_wait"],
            "failed_final": metrics["failed"],
            "cancelled": metrics["cancelled"],
            "completed_batches": campaign.get("completed_batches", 0),
            "total_batches": campaign.get("total_batches", 0),
            "segment_stats": campaign.get("segment_stats", {}),
            "created_at": created_at,
            "completed_at": completed_at,
            "progress_pct": metrics["progress_pct"],
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/campaigns/{campaign_id}/dlq")
async def get_campaign_dlq(
    campaign_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db),
):
    """Get all permanently failed items for the Dead Letter Queue desk."""
    try:
        from services.monitoring_service import TERMINAL_FAILED_STATUSES
        user_id = current_user.get("user_id") or current_user.get("id")

        # Verify campaign ownership
        campaign = await db.campaigns.find_one(
            {"_id": campaign_id, "user_id": user_id},
            {"_id": 1},
        )
        if not campaign:
            raise HTTPException(status_code=404, detail="Campaign not found")

        items = await db.messages.find(
            {"campaign_id": campaign_id, "status": {"$in": TERMINAL_FAILED_STATUSES}},
            {"_id": 0},
        ).sort("updated_at", -1).to_list(500)

        return {"dlq_items": items, "count": len(items)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ══════════════════════════════════════════════════════════════════════════════
# Queue Item Action Endpoints (DLQ Resolution)
# ══════════════════════════════════════════════════════════════════════════════

@router.post("/queue/{item_id}/requeue")
async def requeue_item(
    item_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db),
):
    """Re-queue a failed item back into the active queue (resets both attempt_count and retry_count)."""
    try:
        from services.monitoring_service import TERMINAL_FAILED_STATUSES
        user_id = current_user.get("user_id") or current_user.get("id")
        now = datetime.now(timezone.utc)

        msg = await db.messages.find_one(
            {"id": item_id, "user_id": user_id, "status": {"$in": TERMINAL_FAILED_STATUSES}},
            {"_id": 0, "id": 1, "batch_id": 1, "campaign_id": 1},
        )
        if not msg:
            raise HTTPException(status_code=404, detail="Item not found or not in terminal failed state")

        await db.messages.update_one(
            {"id": item_id, "user_id": user_id},
            {"$set": {
                "status": "pending",
                "attempt_count": 0,
                "retry_count": 0,
                "locked_at": None,
                "failure_reason": None,
                "next_attempt_at": now,
                "error": None,
                "updated_at": now.isoformat(),
            }},
        )
        if msg.get("batch_id"):
            await db.batches.update_one(
                {"id": msg["batch_id"]},
                {"$set": {"status": "pending", "updated_at": now.isoformat()}},
            )
        if msg.get("campaign_id"):
            await db.campaigns.update_one(
                {"_id": msg["campaign_id"], "user_id": user_id},
                {"$set": {"status": "sending", "cooldown_until": None, "updated_at": now}},
            )

        return {"message": "Item re-queued successfully", "item_id": item_id}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/queue/{item_id}/resolve")
async def resolve_item(
    item_id: str,
    current_user: dict = Depends(get_current_user),
    db: Any = Depends(get_db),
):
    """Mark a failed item as resolved, removing it from the DLQ view."""
    try:
        from services.monitoring_service import TERMINAL_FAILED_STATUSES
        user_id = current_user.get("user_id") or current_user.get("id")
        now = datetime.now(timezone.utc)

        result = await db.messages.update_one(
            {"id": item_id, "user_id": user_id, "status": {"$in": TERMINAL_FAILED_STATUSES}},
            {"$set": {
                "status": "resolved",
                "resolved_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }},
        )
        if result.modified_count == 0:
            raise HTTPException(status_code=404, detail="Item not found or not in terminal failed state")

        return {"message": "Item marked as resolved", "item_id": item_id}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
