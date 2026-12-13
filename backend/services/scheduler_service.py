"""
Scheduler Worker — Deterministic 6-State Engine
================================================
Non-blocking event-loop polling worker that processes the messages
collection directly.  APScheduler serves only as a 7-second clock tick;
zero job state is kept in memory — MongoDB is the single source of truth.

6-State Lifecycle:
    pending → processing → sent            (success)
                        → retry_wait       (transient failure, attempt_count < 3)
                        → failed_permanently (terminal or exhausted retries)
                        → cancelled         (user-aborted campaign)

Gate Integration (DummyGateProvider):
    Uses MD5 bucket math for deterministic, reproducible delivery simulation:
        bucket = int(MD5(phone)[-6:], 16) % 100
        0–1   → invalid_number  (immediate permanent failure)
        2     → network_error   (3 retries → DLQ)
        3–12  → rate_limit on 1st attempt, success on 2nd+
        13–99 → instant success

Demo-Friendly Backoff:
    Attempt 1 failure → retry in 15 seconds
    Attempt 2 failure → retry in 30 seconds
    Attempt 3 failure → failed_permanently (DLQ)

Deadlock Prevention:
    - asyncio.wait_for(timeout=45s) hard-kills stalled processing threads
    - try...finally scans for orphaned 'processing' records and releases them
    - Orphan recovery: messages stuck in 'processing' for >60s are auto-reset

Timing Parameters:
    POLL_INTERVAL_SECONDS   = 7       (heartbeat frequency)
    MICRO_BATCH_SIZE        = 8       (messages per poll cycle)
    INTER_MSG_JITTER_MIN    = 0.5     (seconds between messages — fast for demo)
    INTER_MSG_JITTER_MAX    = 1.5     (seconds between messages — fast for demo)
    MAX_RETRY_COUNT         = 3       (max attempts before failed_permanently)
    RETRY_BACKOFF = [15, 30]          (seconds: attempt 1, attempt 2)
"""
import logging
import asyncio
import os
import random
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional, Set

try:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.interval import IntervalTrigger
except ImportError:  # pragma: no cover - optional in lightweight test environments
    AsyncIOScheduler = None
    IntervalTrigger = None
from pymongo import ReturnDocument

from services.provider_adapter import ProviderAdapter
from services.whatsapp_sender import _now_ist, _next_working_window_ist_utc

logger = logging.getLogger(__name__)

# ── IST working hours ─────────────────────────────────────────────────────────
WORKING_HOURS_START = 9   # 9 AM IST
WORKING_HOURS_END   = 19  # 7 PM IST

# ── Configurable Boundary Matrix ──────────────────────────────────────────────
POLL_INTERVAL_SECONDS = 7
MICRO_BATCH_SIZE = 8
INTER_MSG_JITTER_MIN = 0.5    # fast for demo
INTER_MSG_JITTER_MAX = 1.5    # fast for demo
MAX_RETRY_COUNT = 3

# Demo-friendly backoff schedule (seconds per attempt number)
RETRY_BACKOFF_BY_ATTEMPT = {
    1: 15,   # First failure  → wait 15s
    2: 30,   # Second failure → wait 30s
}

# Orphan threshold: if a message stays 'processing' longer than this, recover it
ORPHAN_THRESHOLD_SECONDS = 60


class SchedulerWorker:
    """
    Background async worker — DB-driven 6-state message engine.
    APScheduler fires every 7s; all scheduling logic lives in MongoDB.
    """

    def __init__(self, db: Any):
        self.db = db
        self.scheduler = AsyncIOScheduler() if AsyncIOScheduler is not None else None
        self._processing = False  # Guard against overlapping cycles
        self._fallback_task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None

    # ──────────────────────────────────────────────────────────────────────
    # Lifecycle: start / stop
    # ──────────────────────────────────────────────────────────────────────

    async def _asyncio_poll_loop(self):
        """Built-in asyncio interval loop used when APScheduler is not installed."""
        logger.info(
            f"✓ Scheduler worker started via native asyncio loop "
            f"(poll={POLL_INTERVAL_SECONDS}s, batch={MICRO_BATCH_SIZE})"
        )
        while self._stop_event and not self._stop_event.is_set():
            try:
                await self._poll_cycle()
            except asyncio.CancelledError:
                break
            except Exception as err:
                logger.error(f"Native scheduler loop tick error: {err}", exc_info=True)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=POLL_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                continue

    def start(self):
        """Start the scheduler polling heartbeat (APScheduler or native asyncio fallback)."""
        if self.scheduler is not None and IntervalTrigger is not None:
            if self.scheduler.running:
                logger.warning("Scheduler worker already running")
                return

            self.scheduler.add_job(
                self._poll_cycle,
                trigger=IntervalTrigger(seconds=POLL_INTERVAL_SECONDS),
                id="scheduler_worker_poll",
                name="Scheduler Worker Poll",
                max_instances=1,
                replace_existing=True,
            )
            self.scheduler.start()
            logger.info(
                f"✓ Scheduler worker started "
                f"(poll={POLL_INTERVAL_SECONDS}s, batch={MICRO_BATCH_SIZE}, "
                f"jitter={INTER_MSG_JITTER_MIN}-{INTER_MSG_JITTER_MAX}s, "
                f"backoff=[15s,30s], gate=DummyGateProvider/MD5)"
            )
            return

        # Fallback: run natively on the running FastAPI asyncio event loop
        if self._fallback_task and not self._fallback_task.done():
            logger.warning("Native asyncio scheduler worker already running")
            return
        self._stop_event = asyncio.Event()
        self._fallback_task = asyncio.create_task(self._asyncio_poll_loop())
        logger.warning("APScheduler not installed; running scheduler on native asyncio fallback loop")

    def stop(self):
        """Stop the scheduler gracefully."""
        if self.scheduler and self.scheduler.running:
            self.scheduler.shutdown(wait=True)
            logger.info("✓ Scheduler worker stopped")
        if self._stop_event:
            self._stop_event.set()
        if self._fallback_task and not self._fallback_task.done():
            self._fallback_task.cancel()
            logger.info("✓ Native asyncio scheduler worker stopped")

    # ──────────────────────────────────────────────────────────────────────
    # Core poll cycle
    # ──────────────────────────────────────────────────────────────────────

    async def _upsert_heartbeat(self, now: datetime, status: str, queue_depth: int = 0, active_campaigns: int = 0):
        """Record scheduler worker heartbeat in MongoDB for monitoring observability."""
        try:
            await self.db.system_health.update_one(
                {"_id": "scheduler_worker"},
                {"$set": {
                    "last_tick_at": now,
                    "last_tick_iso": now.isoformat(),
                    "status": status,
                    "queue_depth": queue_depth,
                    "active_campaigns": active_campaigns,
                    "provider_mode": os.environ.get("PROVIDER_MODE", "mock").lower().strip(),
                }},
                upsert=True,
            )
        except Exception as hb_err:
            logger.debug(f"[Worker] Heartbeat update skipped: {hb_err}")

    async def _poll_cycle(self):
        """
        Main heartbeat — fires every POLL_INTERVAL_SECONDS.
        Uses active-campaign filtering + atomic find_one_and_update claiming
        to eliminate paused-campaign starvation and mid-batch staleness.
        """
        if self._processing:
            return  # Previous cycle still running — skip
        self._processing = True

        try:
            current_time = datetime.now(timezone.utc)

            # ── Working Hours Gate (configurable via ENFORCE_WORKING_HOURS) ──
            enforce_hours = os.environ.get("ENFORCE_WORKING_HOURS", "false").lower() == "true"
            if enforce_hours:
                hour_ist = _now_ist().hour
                if not (WORKING_HOURS_START <= hour_ist < WORKING_HOURS_END):
                    logger.debug(f"[Worker] Outside working hours ({hour_ist}:xx IST).")
                    await self._upsert_heartbeat(current_time, status="outside_working_hours")
                    return

            # ── Orphan Recovery: release stale 'processing' records ───────
            await self._recover_orphans()

            # ── Promote due scheduled campaigns to sending ────────────────
            await self.db.campaigns.update_many(
                {"status": "scheduled", "start_time": {"$lte": current_time}},
                {"$set": {"status": "sending", "updated_at": current_time}},
            )

            # ── Active-Campaign Pre-Filter (eliminates paused starvation) ─
            active_camp_docs = await self.db.campaigns.find(
                {
                    "status": "sending",
                    "$or": [
                        {"cooldown_until": None},
                        {"cooldown_until": {"$exists": False}},
                        {"cooldown_until": {"$lte": current_time}},
                    ],
                },
                {"_id": 1},
            ).to_list(None)
            active_cids: List[str] = [c["_id"] for c in active_camp_docs]

            touched_batches: Set[str] = set()
            touched_campaigns: Set[str] = set()
            processed = 0

            for _ in range(MICRO_BATCH_SIZE):
                claim_filter: Dict[str, Any] = {
                    "$or": [{"campaign_id": {"$in": active_cids}}, {"campaign_id": None}],
                    "status": {"$in": ["pending", "retry_wait"]},
                    "next_attempt_at": {"$lte": current_time},
                }
                item = await self.db.messages.find_one_and_update(
                    claim_filter,
                    {
                        "$set": {
                            "status": "processing",
                            "locked_at": current_time,
                            "processing_started_at": current_time.isoformat(),
                            "updated_at": current_time.isoformat(),
                        },
                        "$inc": {"attempt_count": 1, "retry_count": 1},
                    },
                    sort=[("priority", 1), ("next_attempt_at", 1)],
                    return_document=ReturnDocument.AFTER,
                )
                if not item:
                    break

                bid = item.get("batch_id")
                cid = item.get("campaign_id")
                if bid:
                    touched_batches.add(bid)
                if cid:
                    touched_campaigns.add(cid)

                # Safety check in case campaign was cancelled mid-tick
                if cid:
                    camp = await self.db.campaigns.find_one(
                        {"_id": cid}, {"_id": 0, "status": 1}
                    )
                    if camp:
                        c_status = camp.get("status", "")
                        if c_status == "paused":
                            await self.db.messages.update_one(
                                {"id": item["id"]},
                                {
                                    "$set": {"status": "pending", "locked_at": None, "updated_at": current_time.isoformat()},
                                    "$inc": {"attempt_count": -1, "retry_count": -1},
                                },
                            )
                            active_cids = [c for c in active_cids if c != cid]
                            continue
                        if c_status in ("cancelled", "stopped"):
                            await self._cancel_item(item)
                            continue

                # Process claimed item inside 45s timeout guard
                cooled_down = False
                try:
                    cooled_down = await asyncio.wait_for(self._process_claimed_item(item), timeout=45.0)
                except asyncio.TimeoutError:
                    logger.error(f"[Worker] ✗ TIMEOUT processing item {item.get('id')} — moving to retry_wait.")
                    this_attempt = int(item.get("attempt_count", 1))
                    cooled_down = await self._handle_transient_failure(
                        item,
                        {"error": "worker_timeout", "outcome": "temporary", "reschedule_at": None},
                        datetime.now(timezone.utc),
                        this_attempt,
                    )
                except Exception as ex:
                    logger.error(f"[Worker] ✗ Unhandled exception processing item {item.get('id')}: {ex}")
                    this_attempt = int(item.get("attempt_count", 1))
                    await self._handle_transient_failure(
                        item,
                        {"error": str(ex), "outcome": "temporary", "reschedule_at": None},
                        datetime.now(timezone.utc),
                        this_attempt,
                    )

                processed += 1
                if cooled_down and cid:
                    active_cids = [c for c in active_cids if c != cid]

                jitter = random.uniform(INTER_MSG_JITTER_MIN, INTER_MSG_JITTER_MAX)
                await asyncio.sleep(jitter)

            # Cycle-end batch & campaign stats consolidation (~8x fewer DB aggregations)
            for bid in touched_batches:
                await self._update_batch_stats(bid, "")
            for cid in touched_campaigns:
                await self._update_campaign_stats(cid)

            await self._auto_complete_campaigns()

            queue_depth = await self.db.messages.count_documents(
                {"status": {"$in": ["pending", "retry_wait", "processing"]}}
            )
            await self._upsert_heartbeat(
                datetime.now(timezone.utc),
                status="healthy",
                queue_depth=queue_depth,
                active_campaigns=len(active_cids),
            )

            if processed > 0:
                logger.info(f"[Worker] Cycle complete: {processed} items processed")

        except Exception as e:
            logger.error(f"[Worker] Poll cycle error: {e}", exc_info=True)
        finally:
            self._processing = False

    # ──────────────────────────────────────────────────────────────────────
    # Orphan Recovery
    # ──────────────────────────────────────────────────────────────────────

    async def _recover_orphans(self):
        """
        Detect messages stuck in 'processing' longer than ORPHAN_THRESHOLD_SECONDS.
        Because attempt_count was already incremented atomically at claim time,
        recovery evaluates attempt_count without double-incrementing.
        """
        now = datetime.now(timezone.utc)
        threshold = now - timedelta(seconds=ORPHAN_THRESHOLD_SECONDS)
        orphan_cursor = self.db.messages.find({
            "status": "processing",
            "$or": [
                {"locked_at": {"$lt": threshold}},
                {"locked_at": {"$exists": False}, "updated_at": {"$lt": threshold.isoformat()}},
            ],
        }, {"_id": 0, "id": 1, "attempt_count": 1, "retry_count": 1})
        orphans = await orphan_cursor.to_list(length=50)
        for orphan in orphans:
            orphan_id = orphan.get("id")
            attempt_count = max(int(orphan.get("attempt_count", 0) or 0), int(orphan.get("retry_count", 0) or 0))
            if attempt_count == 0:
                attempt_count = 1
            now_iso = now.isoformat()
            if attempt_count >= MAX_RETRY_COUNT:
                await self.db.messages.update_one(
                    {"id": orphan_id},
                    {"$set": {
                        "status": "failed_permanently",
                        "failure_reason": "worker_crash_or_timeout",
                        "attempt_count": attempt_count,
                        "retry_count": attempt_count,
                        "locked_at": None,
                        "dlq_at": now_iso,
                        "updated_at": now_iso,
                    }}
                )
                logger.error(f"[Worker] ⚠ Orphan {orphan_id} exhausted retries → failed_permanently")
            else:
                backoff = RETRY_BACKOFF_BY_ATTEMPT.get(attempt_count, 30)
                next_retry = now + timedelta(seconds=backoff)
                await self.db.messages.update_one(
                    {"id": orphan_id},
                    {"$set": {
                        "status": "retry_wait",
                        "failure_reason": "worker_crash_or_timeout",
                        "attempt_count": attempt_count,
                        "retry_count": attempt_count,
                        "locked_at": None,
                        "next_attempt_at": next_retry,
                        "updated_at": now_iso,
                    }}
                )
                logger.warning(f"[Worker] ⚠ Orphan {orphan_id} recovered → retry_wait (attempt {attempt_count})")

    # ──────────────────────────────────────────────────────────────────────
    # Process a single claimed queue item
    # ──────────────────────────────────────────────────────────────────────

    async def _process_claimed_item(self, item: Dict[str, Any]) -> bool:
        """
        Process an already-claimed message through the 6-state machine.
        Returns True if the campaign entered rate-limit/provider cooldown.
        """
        item_id = item.get("id")
        phone = item.get("phone_number", "")
        now = datetime.now(timezone.utc)
        this_attempt = max(int(item.get("attempt_count", 1) or 1), 1)

        # Idempotency guard: if provider_sid was already recorded before a crash, mark sent
        if item.get("provider_sid"):
            await self._handle_success(item, {"provider_sid": item["provider_sid"]}, now)
            return False

        content = item.get("message_content", "")
        try:
            result = await ProviderAdapter.send_message(phone, content, attempt_count=this_attempt)
        except Exception as e:
            result = {
                "success": False,
                "provider_sid": None,
                "error": str(e),
                "outcome": "temporary",
                "reschedule_at": None,
            }

        if result.get("success"):
            await self._handle_success(item, result, now)
            return False
        if result.get("outcome") == "permanent":
            await self._handle_permanent_failure(item, result, now, this_attempt)
            return False
        return await self._handle_transient_failure(item, result, now, this_attempt)

    async def _process_item(self, item: Dict[str, Any]):
        """Backward-compatible wrapper for direct test invocations."""
        item_id = item.get("id")
        now = datetime.now(timezone.utc)
        lock_result = await self.db.messages.update_one(
            {"id": item_id, "status": {"$in": ["pending", "retry_wait"]}},
            {
                "$set": {"status": "processing", "locked_at": now, "updated_at": now.isoformat()},
                "$inc": {"attempt_count": 1, "retry_count": 1},
            },
        )
        if lock_result.modified_count == 0:
            return
        updated = await self.db.messages.find_one({"id": item_id}, {"_id": 0}) or item
        await self._process_claimed_item(updated)

    # ──────────────────────────────────────────────────────────────────────
    # Success Handler
    # ──────────────────────────────────────────────────────────────────────

    async def _handle_success(self, item: Dict, result: Dict, now: datetime):
        """Mark message as sent (success state)."""
        item_id = item.get("id")
        provider_sid = result.get("provider_sid", "")
        now_iso = now.isoformat()

        await self.db.messages.update_one(
            {"id": item_id},
            {"$set": {
                "status": "sent",
                "provider_sid": provider_sid,
                "delivered_at": now_iso,
                "locked_at": None,
                "failure_reason": None,
                "updated_at": now_iso,
            },
            "$push": {
                "error_log": {
                    "timestamp": now_iso,
                    "code": "success",
                    "message": f"Delivered via {provider_sid}",
                    "attempt_count": item.get("attempt_count", 1),
                }
            }},
        )
        logger.info(f"[Worker] ✓ SENT {item.get('phone_number')} (sid={provider_sid})")

    # ──────────────────────────────────────────────────────────────────────
    # Permanent Failure Handler (Terminal DLQ — no retries)
    # ──────────────────────────────────────────────────────────────────────

    async def _handle_permanent_failure(self, item: Dict, result: Dict, now: datetime, this_attempt: int):
        """
        Terminal failure (e.g. invalid_number).
        Bypass retries entirely — straight to failed_permanently.
        """
        item_id = item.get("id")
        error_msg = result.get("error", "permanent_failure")
        now_iso = now.isoformat()

        await self.db.messages.update_one(
            {"id": item_id},
            {"$set": {
                "status": "failed_permanently",
                "failure_reason": error_msg,
                "attempt_count": this_attempt,
                "retry_count": this_attempt,
                "locked_at": None,
                "dlq_at": now_iso,
                "delivered_at": None,
                "updated_at": now_iso,
            },
            "$push": {
                "error_log": {
                    "timestamp": now_iso,
                    "code": error_msg,
                    "message": f"Terminal failure: {error_msg}",
                    "attempt_count": this_attempt,
                }
            }},
        )
        logger.warning(
            f"[Worker] ✗ FAILED_PERMANENTLY {item.get('phone_number')} "
            f"reason={error_msg} (terminal, no retry)"
        )

    # ──────────────────────────────────────────────────────────────────────
    # Transient Failure Handler (retry or DLQ after 3 attempts)
    # ──────────────────────────────────────────────────────────────────────

    async def _handle_transient_failure(self, item: Dict, result: Dict, now: datetime, this_attempt: int) -> bool:
        """
        Transient failure (network, rate_limit, outside_working_hours, whatsapp_disconnected).
        Returns True if a campaign-wide cooldown was triggered (O(1) campaign gate).
        """
        item_id = item.get("id")
        error_msg = result.get("error", "unknown_error")
        now_iso = now.isoformat()

        # Provider-wide pauses shouldn't burn the message's 3 retry attempts
        defer_without_penalty = error_msg in ("outside_working_hours", "whatsapp_disconnected")
        effective_attempt = max(0, this_attempt - 1) if defer_without_penalty else this_attempt

        error_entry = {
            "timestamp": now_iso,
            "code": error_msg,
            "message": f"Transient failure: {error_msg}",
            "attempt_count": effective_attempt if not defer_without_penalty else this_attempt,
        }

        if not defer_without_penalty and effective_attempt >= MAX_RETRY_COUNT:
            # ── Exhausted Retries → DLQ ───────────────────────────────────
            await self.db.messages.update_one(
                {"id": item_id},
                {"$set": {
                    "status": "failed_permanently",
                    "failure_reason": error_msg,
                    "attempt_count": effective_attempt,
                    "retry_count": effective_attempt,
                    "locked_at": None,
                    "dlq_at": now_iso,
                    "delivered_at": None,
                    "updated_at": now_iso,
                },
                "$push": {"error_log": error_entry}},
            )
            logger.warning(
                f"[Worker] ✗ FAILED_PERMANENTLY {item.get('phone_number')} "
                f"after {effective_attempt} attempts: {error_msg}"
            )
            return False

        # ── Schedule Retry (honoring provider reschedule_at or backoff + jitter) ──
        reschedule_at = result.get("reschedule_at")
        if reschedule_at is not None:
            if isinstance(reschedule_at, str):
                reschedule_at = datetime.fromisoformat(reschedule_at.replace("Z", "+00:00"))
            if reschedule_at.tzinfo is None:
                reschedule_at = reschedule_at.replace(tzinfo=timezone.utc)
            next_attempt_at = reschedule_at + timedelta(seconds=random.uniform(0.0, 3.0))
        else:
            backoff_seconds = RETRY_BACKOFF_BY_ATTEMPT.get(max(1, effective_attempt), 30)
            jitter = random.uniform(0.0, 3.0)
            next_attempt_at = now + timedelta(seconds=backoff_seconds + jitter)

        await self.db.messages.update_one(
            {"id": item_id},
            {"$set": {
                "status": "retry_wait",
                "failure_reason": error_msg,
                "attempt_count": effective_attempt,
                "retry_count": effective_attempt,
                "locked_at": None,
                "next_attempt_at": next_attempt_at,
                "updated_at": now_iso,
            },
            "$push": {"error_log": error_entry}},
        )
        logger.warning(
            f"[Worker] ⟳ RETRY_WAIT {item.get('phone_number')} "
            f"(attempt {effective_attempt}/{MAX_RETRY_COUNT}, "
            f"next at {next_attempt_at.isoformat()}, reason={error_msg})"
        )

        # O(1) Campaign Cooldown Gate (avoids mutating thousands of untouched messages)
        if error_msg in ("rate_limit", "outside_working_hours", "whatsapp_disconnected") and item.get("campaign_id"):
            await self.db.campaigns.update_one(
                {"_id": item["campaign_id"]},
                {"$set": {
                    "cooldown_until": next_attempt_at,
                    "cooldown_reason": error_msg,
                    "updated_at": now,
                }},
            )
            logger.warning(
                f"[Worker] ⏰ Campaign {item['campaign_id']} entered cooldown until "
                f"{next_attempt_at.isoformat()} ({error_msg})"
            )
            return True
        return False

    # ──────────────────────────────────────────────────────────────────────
    # Cancel Handler
    # ──────────────────────────────────────────────────────────────────────

    async def _cancel_item(self, item: Dict):
        """Mark an item as cancelled (campaign was stopped/cancelled)."""
        await self.db.messages.update_one(
            {"id": item.get("id")},
            {"$set": {
                "status": "cancelled",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }},
        )

    # ──────────────────────────────────────────────────────────────────────
    # Auto-Complete Check (Dynamic Macro Consolidation)
    # ──────────────────────────────────────────────────────────────────────

    async def _auto_complete_campaigns(self):
        """
        When the queue is empty, scan for campaigns still marked 'sending'.
        For each, count remaining active messages. If 0, flip status to 'completed'.
        This stops the frontend from showing an infinite loading spinner.

        Remaining Count Formula:
            count(messages where status IN ['pending', 'processing', 'retry_wait'])
            If count == 0 → campaign.status = 'completed'
        """
        active_campaigns = await self.db.campaigns.find(
            {"status": "sending"}, {"_id": 1}
        ).to_list(None)

        for camp in active_campaigns:
            camp_id = camp["_id"]
            remaining = await self.db.messages.count_documents({
                "campaign_id": camp_id,
                "status": {"$in": ["pending", "processing", "retry_wait"]}
            })
            if remaining == 0:
                now = datetime.now(timezone.utc)
                await self.db.campaigns.update_one(
                    {"_id": camp_id, "status": "sending"},  # Conditional: only if still 'sending'
                    {"$set": {
                        "status": "completed",
                        "completed_at": now,
                        "updated_at": now,
                    }}
                )
                logger.info(f"[Worker] 🏁 Auto-Complete: Campaign {camp_id} → completed!")

    # ──────────────────────────────────────────────────────────────────────
    # Stats Updaters
    # ──────────────────────────────────────────────────────────────────────

    async def _update_batch_stats(self, batch_id: str, user_id: str):
        """Recompute batch counters from messages collection."""
        if not batch_id:
            return

        pipeline = [
            {"$match": {"batch_id": batch_id}},
            {"$group": {"_id": "$status", "count": {"$sum": 1}}},
        ]
        cursor = self.db.messages.aggregate(pipeline)
        counts = {}
        async for doc in cursor:
            counts[doc["_id"]] = doc["count"]

        # Support both 'sent' (new) and 'delivered' (legacy)
        success_count = counts.get("sent", 0) + counts.get("delivered", 0)
        failed_count = counts.get("failed_permanently", 0) + counts.get("failed_final", 0)
        pending_count = counts.get("pending", 0) + counts.get("retry_wait", 0)
        processing_count = counts.get("processing", 0)
        cancelled_count = counts.get("cancelled", 0)
        total = sum(counts.values())

        # Determine batch status
        if pending_count == 0 and processing_count == 0:
            if failed_count > 0 and success_count == 0:
                batch_status = "failed"
            else:
                batch_status = "completed"
        elif cancelled_count == total:
            batch_status = "cancelled"
        else:
            batch_status = "sending"

        update_doc = {
            "success_count": success_count,
            "failed_count": failed_count,
            "pending_count": pending_count + processing_count,
        }

        if batch_status in ("completed", "failed"):
            update_doc["status"] = batch_status
            update_doc["completed_at"] = datetime.now(timezone.utc).isoformat()
        elif batch_status == "cancelled":
            update_doc["status"] = "cancelled"

        await self.db.batches.update_one(
            {"id": batch_id},
            {"$set": update_doc},
        )

    async def _update_campaign_stats(self, campaign_id: str):
        """Recompute campaign-level stats from all its batches."""
        if not campaign_id:
            return

        batches = await self.db.batches.find(
            {"campaign_id": campaign_id}, {"_id": 0}
        ).to_list(1000)

        if not batches:
            return

        completed_batches = sum(
            1 for b in batches
            if b.get("status") in ("completed", "failed", "cancelled")
        )
        total_sent = sum(b.get("success_count", 0) for b in batches)
        total_failed = sum(b.get("failed_count", 0) for b in batches)
        total_customers = sum(b.get("customer_count", 0) for b in batches)

        # Per-segment aggregation from messages
        batch_ids = [b["id"] for b in batches if b.get("id")]
        segment_stats = {}
        if batch_ids:
            seg_pipeline = [
                {"$match": {"batch_id": {"$in": batch_ids}}},
                {"$group": {
                    "_id": "$customer_segment",
                    "total": {"$sum": 1},
                    "sent": {"$sum": {"$cond": [
                        {"$in": ["$status", ["sent", "delivered"]]}, 1, 0
                    ]}},
                    "failed": {"$sum": {"$cond": [
                        {"$in": ["$status", ["failed", "failed_final", "failed_permanently"]]}, 1, 0
                    ]}},
                }},
            ]
            async for doc in self.db.messages.aggregate(seg_pipeline):
                seg = doc["_id"] or "boring"
                segment_stats[seg] = {
                    "total": doc["total"],
                    "sent": doc["sent"],
                    "failed": doc["failed"],
                    "pct": round(doc["sent"] / doc["total"] * 100, 1) if doc["total"] > 0 else 0,
                }

        # Determine campaign status
        all_statuses = {b.get("status") for b in batches}
        if all_statuses <= {"completed", "failed", "cancelled"}:
            status = "completed"
        elif "sending" in all_statuses:
            status = "sending"
        elif completed_batches > 0:
            status = "sending"
        else:
            status = "pending"

        # Don't override manual pause/cancel
        now_utc = datetime.now(timezone.utc)
        current = await self.db.campaigns.find_one(
            {"_id": campaign_id}, {"_id": 0, "status": 1, "cooldown_until": 1}
        )
        if current and current.get("status") in ("paused", "cancelled", "stopped"):
            status = current["status"]

        update_fields = {
            "status": status,
            "completed_batches": completed_batches,
            "total_batches": len(batches),
            "total_customers": total_customers,
            "messages_sent": total_sent,
            "messages_failed": total_failed,
            "segment_stats": segment_stats,
            "updated_at": now_utc,
        }
        if current and current.get("cooldown_until"):
            cd = current["cooldown_until"]
            if isinstance(cd, datetime):
                if cd.tzinfo is None:
                    cd = cd.replace(tzinfo=timezone.utc)
                if cd <= now_utc:
                    update_fields["cooldown_until"] = None
                    update_fields["cooldown_reason"] = None
        if status == "completed":
            update_fields["cooldown_until"] = None
            update_fields["cooldown_reason"] = None
            current_comp = await self.db.campaigns.find_one(
                {"_id": campaign_id}, {"_id": 0, "completed_at": 1}
            )
            if not current_comp or not current_comp.get("completed_at"):
                update_fields["completed_at"] = now_utc

        await self.db.campaigns.update_one(
            {"_id": campaign_id},
            {"$set": update_fields},
        )

    # ──────────────────────────────────────────────────────────────────────
    # Public API for route layer
    # ──────────────────────────────────────────────────────────────────────

    async def get_queue_stats(self, user_id: Optional[str] = None, shop_id: Optional[str] = None) -> Dict[str, Any]:
        """Get aggregate statistics about the message queue (scoped to user/shop)."""
        return await compute_queue_stats(self.db, user_id=user_id, shop_id=shop_id)


async def compute_queue_stats(
    db: Any,
    user_id: Optional[str] = None,
    shop_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute message queue counts without instantiating a SchedulerWorker."""
    match_filter: Dict[str, Any] = {}
    if user_id:
        match_filter["user_id"] = user_id
    if shop_id:
        match_filter["shop_id"] = shop_id

    pipeline: List[Dict[str, Any]] = []
    if match_filter:
        pipeline.append({"$match": match_filter})
    pipeline.append({"$group": {"_id": "$status", "count": {"$sum": 1}}})

    cursor = db.messages.aggregate(pipeline)
    stats: Dict[str, int] = {}
    async for doc in cursor:
        stats[doc["_id"]] = doc["count"]

    return {
        "pending": stats.get("pending", 0),
        "processing": stats.get("processing", 0),
        "retry_wait": stats.get("retry_wait", 0),
        "sent": stats.get("sent", 0) + stats.get("delivered", 0),
        "failed_permanently": (
            stats.get("failed_permanently", 0)
            + stats.get("failed_final", 0)
            + stats.get("failed", 0)
        ),
        "cancelled": stats.get("cancelled", 0),
        "resolved": stats.get("resolved", 0),
        "total": sum(stats.values()),
    }
