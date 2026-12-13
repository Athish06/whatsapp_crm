"""
Verification suite for Feature 3: Scheduling, Error Recovery & Monitoring.
Tests atomic claiming, paused-campaign anti-starvation, O(1) cooldown gate,
retry/DLQ/orphan recovery, BatchService lifecycle (no missing methods),
MonitoringService + period summary contracts, and single-shop scoping.
"""
import asyncio
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.batch_service import BatchService  # noqa: E402
from services.monitoring_service import MonitoringService, get_campaign_metrics  # noqa: E402
from services.provider_adapter import WhatsAppWebProvider  # noqa: E402
from services.scheduler_service import SchedulerWorker, compute_queue_stats  # noqa: E402
from services.shop_service import ShopService  # noqa: E402
from services.whatsapp_sender import IST_OFFSET, _next_working_window_ist_utc  # noqa: E402


def _run_coro(coro):
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, key_or_list, direction=1):
        if isinstance(key_or_list, list):
            for k, d in reversed(key_or_list):
                self._docs.sort(key=lambda x: str(x.get(k, "")), reverse=(d == -1))
        else:
            self._docs.sort(key=lambda x: str(x.get(key_or_list, "")), reverse=(direction == -1))
        return self

    async def to_list(self, length=None):
        return list(self._docs[:length] if length is not None else self._docs)

    def __aiter__(self):
        self._idx = 0
        return self

    async def __anext__(self):
        if self._idx >= len(self._docs):
            raise StopAsyncIteration
        val = self._docs[self._idx]
        self._idx += 1
        return val


class _FakeColl:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    @staticmethod
    def _cmp_val(v):
        if isinstance(v, datetime) and v.tzinfo is None:
            return v.replace(tzinfo=timezone.utc)
        return v

    @classmethod
    def _matches(cls, doc, filt):
        if not filt:
            return True
        for k, v in filt.items():
            if k == "$or":
                if not any(cls._matches(doc, sub) for sub in v):
                    return False
                continue
            val = doc.get(k)
            if isinstance(v, dict):
                if "$in" in v:
                    if val not in v["$in"]:
                        return False
                if "$lte" in v:
                    if val is None or cls._cmp_val(val) > cls._cmp_val(v["$lte"]):
                        return False
                if "$lt" in v:
                    if val is None or cls._cmp_val(val) >= cls._cmp_val(v["$lt"]):
                        return False
                if "$exists" in v:
                    exists = k in doc
                    if exists != v["$exists"]:
                        return False
                if "$ne" in v:
                    if val == v["$ne"]:
                        return False
            else:
                if val != v:
                    return False
        return True

    @staticmethod
    def _apply_update(doc, update):
        if "$set" in update:
            for k, v in update["$set"].items():
                doc[k] = v
        if "$inc" in update:
            for k, v in update["$inc"].items():
                doc[k] = (doc.get(k) or 0) + v
        if "$push" in update:
            for k, v in update["$push"].items():
                doc.setdefault(k, []).append(v)

    def find(self, filt=None, projection=None):
        return _FakeCursor([dict(d) for d in self.docs if self._matches(d, filt)])

    async def find_one(self, filt=None, projection=None):
        for d in self.docs:
            if self._matches(d, filt):
                return dict(d)
        return None

    async def find_one_and_update(self, filt, update, sort=None, return_document=None):
        matched = [d for d in self.docs if self._matches(d, filt)]
        if not matched:
            return None
        if sort:
            for k, direction in reversed(sort):
                matched.sort(key=lambda x: (x.get(k) is None, str(x.get(k, "")) if not isinstance(x.get(k), (int, float)) else x.get(k)), reverse=(direction == -1))
        target = matched[0]
        self._apply_update(target, update)
        return dict(target)

    async def insert_one(self, doc):
        self.docs.append(dict(doc))
        return type("Res", (), {"inserted_id": doc.get("id", doc.get("_id"))})()

    async def insert_many(self, docs):
        for d in docs:
            self.docs.append(dict(d))
        return type("Res", (), {"inserted_ids": [d.get("id") for d in docs]})()

    async def update_one(self, filt, update, upsert=False):
        for d in self.docs:
            if self._matches(d, filt):
                self._apply_update(d, update)
                return type("Res", (), {"modified_count": 1})()
        if upsert:
            new_doc = {k: v for k, v in filt.items() if not k.startswith("$")}
            self._apply_update(new_doc, update)
            self.docs.append(new_doc)
            return type("Res", (), {"modified_count": 1})()
        return type("Res", (), {"modified_count": 0})()

    async def update_many(self, filt, update):
        cnt = 0
        for d in self.docs:
            if self._matches(d, filt):
                self._apply_update(d, update)
                cnt += 1
        return type("Res", (), {"modified_count": cnt})()

    async def delete_one(self, filt):
        for i, d in enumerate(self.docs):
            if self._matches(d, filt):
                self.docs.pop(i)
                return type("Res", (), {"deleted_count": 1})()
        return type("Res", (), {"deleted_count": 0})()

    async def delete_many(self, filt):
        before = len(self.docs)
        self.docs = [d for d in self.docs if not self._matches(d, filt)]
        return type("Res", (), {"deleted_count": before - len(self.docs)})()

    async def count_documents(self, filt):
        return sum(1 for d in self.docs if self._matches(d, filt))

    def aggregate(self, pipeline):
        docs = [dict(d) for d in self.docs]
        for stage in pipeline:
            if "$match" in stage:
                docs = [d for d in docs if self._matches(d, stage["$match"])]
            elif "$group" in stage:
                spec = stage["$group"]
                key_expr = spec["_id"]
                groups = {}
                for d in docs:
                    gk = d.get(key_expr[1:]) if isinstance(key_expr, str) and key_expr.startswith("$") else None
                    g = groups.setdefault(gk, {"_id": gk})
                    for field, agg in spec.items():
                        if field == "_id":
                            continue
                        if "$sum" in agg:
                            expr = agg["$sum"]
                            if expr == 1:
                                g[field] = g.get(field, 0) + 1
                            elif isinstance(expr, dict) and "$cond" in expr:
                                cond, t_val, f_val = expr["$cond"]
                                ok = False
                                if "$in" in cond:
                                    f_ref, arr = cond["$in"]
                                    ok = d.get(f_ref[1:]) in arr
                                elif "$eq" in cond:
                                    f_ref, val = cond["$eq"]
                                    ok = d.get(f_ref[1:]) == val
                                g[field] = g.get(field, 0) + (t_val if ok else f_val)
                docs = list(groups.values())
        return _FakeCursor(docs)


class _FakeDB:
    def __init__(self):
        self.campaigns = _FakeColl()
        self.batches = _FakeColl()
        self.messages = _FakeColl()
        self.customers = _FakeColl()
        self.templates = _FakeColl()
        self.customer_insights = _FakeColl()
        self.offers = _FakeColl()
        self.products = _FakeColl()
        self.transactions = _FakeColl()
        self.customer_behavior_map = _FakeColl()
        self.files = _FakeColl()
        self.msg_queues = _FakeColl()
        self.campaign_batches = _FakeColl()
        self.shops = _FakeColl()
        self.system_health = _FakeColl()


async def _noop_sleep(*args, **kwargs):
    return None


async def _instant_wait_for(coro, timeout=None):
    return await coro


class TestSchedulerAndRecovery(unittest.TestCase):

    def test_paused_campaign_does_not_starve_active_campaign(self):
        """A paused campaign with 10 priority-1 messages must never block an active campaign."""
        db = _FakeDB()
        now = datetime.now(timezone.utc) - timedelta(seconds=5)
        db.campaigns.docs.extend([
            {"_id": "CAMP_PAUSED", "user_id": "u1", "shop_id": "s1", "status": "paused"},
            {"_id": "CAMP_ACTIVE", "user_id": "u1", "shop_id": "s1", "status": "sending"},
        ])
        db.batches.docs.extend([
            {"id": "B_PAUSED", "campaign_id": "CAMP_PAUSED", "status": "paused"},
            {"id": "B_ACTIVE", "campaign_id": "CAMP_ACTIVE", "status": "sending"},
        ])
        for i in range(10):
            db.messages.docs.append({
                "id": f"P_{i}", "campaign_id": "CAMP_PAUSED", "batch_id": "B_PAUSED",
                "phone_number": f"+9190000000{i:02d}", "message_content": "hi",
                "status": "pending", "priority": 1, "next_attempt_at": now,
                "attempt_count": 0, "retry_count": 0,
            })
        for i in range(3):
            db.messages.docs.append({
                "id": f"A_{i}", "campaign_id": "CAMP_ACTIVE", "batch_id": "B_ACTIVE",
                "phone_number": f"+9191111111{i:02d}", "message_content": "hi",
                "status": "pending", "priority": 3, "next_attempt_at": now,
                "attempt_count": 0, "retry_count": 0,
            })

        async def ok_send(phone, content, attempt_count=1):
            return {"success": True, "provider_sid": "sid_ok", "error": None, "outcome": "success"}

        worker = SchedulerWorker(db)
        with patch("services.scheduler_service.ProviderAdapter.send_message", side_effect=ok_send), \
             patch("services.scheduler_service.asyncio.sleep", side_effect=_noop_sleep), \
             patch("services.scheduler_service.asyncio.wait_for", side_effect=_instant_wait_for):
            _run_coro(worker._poll_cycle())

        # All 3 active messages sent, paused messages untouched, heartbeat recorded
        active_statuses = [m["status"] for m in db.messages.docs if m["campaign_id"] == "CAMP_ACTIVE"]
        paused_statuses = [m["status"] for m in db.messages.docs if m["campaign_id"] == "CAMP_PAUSED"]
        self.assertEqual(active_statuses, ["sent", "sent", "sent"])
        self.assertTrue(all(s == "pending" for s in paused_statuses))
        self.assertEqual(len(db.system_health.docs), 1)
        self.assertEqual(db.system_health.docs[0]["status"], "healthy")

    def test_rate_limit_triggers_o1_campaign_cooldown_without_corrupting_other_pending_msgs(self):
        """rate_limit must set campaign.cooldown_until and stop mid-cycle without mutating untouched msgs."""
        db = _FakeDB()
        now = datetime.now(timezone.utc) - timedelta(seconds=5)
        future_resched = datetime.now(timezone.utc) + timedelta(hours=2)
        db.campaigns.docs.append({"_id": "C1", "user_id": "u1", "shop_id": "s1", "status": "sending"})
        db.batches.docs.append({"id": "B1", "campaign_id": "C1", "status": "sending"})
        db.messages.docs.extend([
            {"id": "M1", "campaign_id": "C1", "batch_id": "B1", "phone_number": "+911", "message_content": "hi",
             "status": "pending", "priority": 1, "next_attempt_at": now, "attempt_count": 0, "retry_count": 0},
            {"id": "M2", "campaign_id": "C1", "batch_id": "B1", "phone_number": "+912", "message_content": "hi",
             "status": "pending", "priority": 2, "next_attempt_at": now, "attempt_count": 0, "retry_count": 0},
        ])

        calls = []

        async def rl_send(phone, content, attempt_count=1):
            calls.append(phone)
            return {"success": False, "provider_sid": None, "error": "rate_limit", "outcome": "temporary", "reschedule_at": future_resched}

        worker = SchedulerWorker(db)
        with patch("services.scheduler_service.ProviderAdapter.send_message", side_effect=rl_send), \
             patch("services.scheduler_service.asyncio.sleep", side_effect=_noop_sleep), \
             patch("services.scheduler_service.asyncio.wait_for", side_effect=_instant_wait_for):
            _run_coro(worker._poll_cycle())

        self.assertEqual(calls, ["+911"])  # Stopped immediately on M1!
        m1 = next(m for m in db.messages.docs if m["id"] == "M1")
        m2 = next(m for m in db.messages.docs if m["id"] == "M2")
        self.assertEqual(m1["status"], "retry_wait")
        self.assertGreaterEqual(m1["next_attempt_at"], future_resched)
        self.assertEqual(m2["status"], "pending")
        self.assertIsNone(m2.get("failure_reason"))  # M2 was NOT polluted!
        self.assertIsNotNone(db.campaigns.docs[0]["cooldown_until"])

    def test_retries_exhaust_to_dlq_and_sync_attempt_and_retry_counts(self):
        """Transient failures retry up to 3 attempts, sync attempt_count & retry_count, then enter DLQ."""
        db = _FakeDB()
        db.campaigns.docs.append({"_id": "C1", "user_id": "u1", "shop_id": "s1", "status": "sending"})
        db.batches.docs.append({"id": "B1", "campaign_id": "C1", "status": "sending"})
        db.messages.docs.append({
            "id": "M1", "campaign_id": "C1", "batch_id": "B1", "user_id": "u1", "shop_id": "s1",
            "phone_number": "+91999", "message_content": "hi", "status": "pending", "priority": 1,
            "next_attempt_at": datetime.now(timezone.utc) - timedelta(seconds=1),
            "attempt_count": 0, "retry_count": 0,
        })

        async def net_fail(phone, content, attempt_count=1):
            return {"success": False, "provider_sid": None, "error": "network_error", "outcome": "temporary"}

        worker = SchedulerWorker(db)
        with patch("services.scheduler_service.ProviderAdapter.send_message", side_effect=net_fail), \
             patch("services.scheduler_service.asyncio.sleep", side_effect=_noop_sleep), \
             patch("services.scheduler_service.asyncio.wait_for", side_effect=_instant_wait_for):
            for _ in range(3):
                db.messages.docs[0]["next_attempt_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
                _run_coro(worker._poll_cycle())

        msg = db.messages.docs[0]
        self.assertEqual(msg["status"], "failed_permanently")
        self.assertEqual(msg["attempt_count"], 3)
        self.assertEqual(msg["retry_count"], 3)
        self.assertEqual(db.campaigns.docs[0]["status"], "completed")

        # Smart reschedule via MonitoringService must reset BOTH counters and reactivate campaign
        mon = MonitoringService(db)
        res = _run_coro(mon.reschedule_failed("C1", "u1", mode="failed"))
        self.assertEqual(res["rescheduled"], 1)
        self.assertEqual(msg["status"], "pending")
        self.assertEqual(msg["attempt_count"], 0)
        self.assertEqual(msg["retry_count"], 0)
        self.assertEqual(db.campaigns.docs[0]["status"], "sending")

    def test_timeout_triggers_retry_wait_and_orphan_recovery_avoids_double_increment(self):
        """asyncio.TimeoutError must move to retry_wait (not instant DLQ), and orphan recovery must not double-count."""
        db = _FakeDB()
        db.campaigns.docs.append({"_id": "C1", "user_id": "u1", "shop_id": "s1", "status": "sending"})
        db.batches.docs.append({"id": "B1", "campaign_id": "C1", "status": "sending"})
        db.messages.docs.extend([
            {"id": "M_TO", "campaign_id": "C1", "batch_id": "B1", "phone_number": "+911", "message_content": "hi",
             "status": "pending", "priority": 1, "next_attempt_at": datetime.now(timezone.utc) - timedelta(seconds=1),
             "attempt_count": 0, "retry_count": 0},
            {"id": "M_ORPHAN", "campaign_id": "C1", "batch_id": "B1", "phone_number": "+912", "message_content": "hi",
             "status": "processing", "priority": 2, "locked_at": datetime.now(timezone.utc) - timedelta(seconds=120),
             "attempt_count": 1, "retry_count": 1},
        ])

        async def raise_timeout(coro, timeout=None):
            coro.close()
            raise asyncio.TimeoutError()

        worker = SchedulerWorker(db)
        with patch("services.scheduler_service.asyncio.wait_for", side_effect=raise_timeout), \
             patch("services.scheduler_service.asyncio.sleep", side_effect=_noop_sleep):
            _run_coro(worker._poll_cycle())

        m_to = next(m for m in db.messages.docs if m["id"] == "M_TO")
        m_or = next(m for m in db.messages.docs if m["id"] == "M_ORPHAN")
        self.assertEqual(m_to["status"], "retry_wait")
        self.assertEqual(m_to["attempt_count"], 1)
        self.assertEqual(m_or["status"], "retry_wait")
        self.assertEqual(m_or["attempt_count"], 1)  # NOT double-incremented to 2!

    def test_next_working_window_handles_early_morning_and_whatsapp_provider_classifies_invalid(self):
        """At 2AM IST, next working window must be TODAY 9AM IST; invalid_number must be permanent."""
        fake_2am_utc = datetime(2026, 6, 20, 2, 0, 0) - IST_OFFSET
        with patch("services.whatsapp_sender.datetime") as mock_dt:
            mock_dt.now.return_value = fake_2am_utc.replace(tzinfo=timezone.utc)
            res = _next_working_window_ist_utc()
            res_ist = res + IST_OFFSET
            self.assertEqual((res_ist.day, res_ist.hour), (20, 9))

        async def fake_invalid(phone, msg):
            return {"success": False, "provider_sid": None, "error": "invalid_number", "reschedule_at": None}

        prov = WhatsAppWebProvider()
        with patch("services.whatsapp_sender.get_whatsapp_sender") as get_sender:
            get_sender.return_value.send_message = fake_invalid
            out = _run_coro(prov.send("+91000", "hello"))
        self.assertEqual(out["outcome"], "permanent")

    def test_batch_service_lifecycle_and_monitoring_contracts(self):
        """create_batch staggers batches + sets period_tag; pause/resume/update/stop never crash."""
        db = _FakeDB()
        db.customers.docs.append({"id": "c1", "user_id": "u1", "shop_id": "s1", "customer_id": "C1", "name": "A", "phone": "+911"})
        db.customers.docs.append({"id": "c2", "user_id": "u1", "shop_id": "s1", "customer_id": "C2", "name": "B", "phone": "+912"})
        db.templates.docs.append({"id": "T1", "user_id": "u1", "content": "Hi {{customer_name}}"})

        bs = BatchService(db)
        start = datetime.now(timezone.utc) + timedelta(hours=1)
        res = _run_coro(bs.create_batch(
            customer_ids=["c1", "c2"], batch_size=1, start_time=start, priority=1,
            user_id="u1", template_id="T1", shop_id="s1", cooldown_seconds=30,
        ))
        self.assertEqual(len(res["batches"]), 2)
        self.assertEqual(db.campaigns.docs[0]["status"], "scheduled")
        self.assertEqual(db.campaigns.docs[0]["period_tag"], start.strftime("%Y-%m"))
        self.assertEqual(
            (db.messages.docs[1]["next_attempt_at"] - db.messages.docs[0]["next_attempt_at"]).total_seconds(),
            30.0,
        )

        b1_id = res["batches"][0]["id"]
        _run_coro(bs.pause_batch(b1_id, "u1"))
        self.assertEqual(db.messages.docs[0]["status"], "paused")
        _run_coro(bs.resume_batch(b1_id, "u1"))
        self.assertEqual(db.messages.docs[0]["status"], "pending")
        new_t = start + timedelta(hours=2)
        _run_coro(bs.update_batch(b1_id, "u1", start_time=new_t))
        self.assertEqual(db.messages.docs[0]["next_attempt_at"], new_t)

        # Monitoring period summary returns aligned keys + user_id isolation
        db.campaigns.docs[0]["messages_sent"] = 1
        db.campaigns.docs[0]["messages_failed"] = 1
        mon = MonitoringService(db)
        summary = _run_coro(mon.get_period_summary("s1", start.strftime("%Y-%m"), user_id="u1"))
        self.assertEqual(summary["total_delivered"], 1)
        self.assertEqual(summary["avg_success_rate"], 0.5)
        intruder_summary = _run_coro(mon.get_period_summary("s1", start.strftime("%Y-%m"), user_id="other_user"))
        self.assertEqual(intruder_summary["total_campaigns"], 0)

        # Shop-scoped queue stats
        q_s1 = _run_coro(compute_queue_stats(db, user_id="u1", shop_id="s1"))
        q_s2 = _run_coro(compute_queue_stats(db, user_id="u1", shop_id="s2"))
        self.assertEqual(q_s1["pending"], 2)
        self.assertEqual(q_s2["total"], 0)

        # Shared campaign metrics
        metrics = _run_coro(get_campaign_metrics(db, db.campaigns.docs[0]["_id"]))
        self.assertEqual(metrics["total"], 2)

    def test_scheduler_starts_with_native_asyncio_fallback_without_apscheduler(self):
        """When APScheduler is absent, SchedulerWorker.start() must fall back to native asyncio task."""
        db = _FakeDB()
        worker = SchedulerWorker(db)
        worker.scheduler = None  # Force fallback path regardless of environment

        created = []

        class _FakeTask:
            def __init__(self, coro):
                self._done = False
                self.cancelled = False
                created.append(self)
                coro.close()

            def done(self):
                return self._done

            def cancel(self):
                self.cancelled = True
                self._done = True

        with patch("services.scheduler_service.asyncio.create_task", side_effect=lambda c: _FakeTask(c)):
            worker.start()
            self.assertEqual(len(created), 1)
            self.assertFalse(created[0].cancelled)
            worker.stop()
            self.assertTrue(worker._stop_event.is_set())
            self.assertTrue(created[0].cancelled)

    def test_delete_shop_unpacks_all_14_collection_deletes(self):
        """ShopService.delete_shop must cleanly unpack 14 gather deletes without ValueError."""
        db = _FakeDB()
        db.shops.docs.append({"id": "shop_1", "user_id": "u1", "shop_name": "Main"})
        db.customers.docs.append({"id": "c1", "shop_id": "shop_1"})
        db.products.docs.append({"id": "p1", "shop_id": "shop_1"})
        db.customers.docs.append({"id": "c_other", "shop_id": "shop_other"})

        async def seq_gather(*coros):
            out = []
            for coro in coros:
                out.append(await coro)
            return tuple(out)

        svc = ShopService(db)
        with patch("asyncio.gather", side_effect=seq_gather):
            res = _run_coro(svc.delete_shop("shop_1", "u1"))

        self.assertEqual(res["shop_deleted"], 1)
        self.assertEqual(res["customers_deleted"], 1)
        self.assertEqual(res["products_deleted"], 1)
        # Other shop untouched
        self.assertEqual(len(db.customers.docs), 1)
        self.assertEqual(db.customers.docs[0]["id"], "c_other")

    def test_empty_offer_list_template_uses_nonempty_fallback_in_create_batch(self):
        """A template containing only {{offer_list}} with 0 offers must never save empty message_content."""
        db = _FakeDB()
        db.shops.docs.append({"id": "s1", "user_id": "u1", "shop_name": "test new"})
        db.customers.docs.append({
            "id": "cust_1", "customer_id": "HC0021", "user_id": "u1", "shop_id": "s1",
            "name": "Rahul Iyer 021", "phone": "919700000021", "segment": "at_risk",
        })
        db.customer_insights.docs.append({
            "shop_id": "s1", "customer_id": "HC0021", "segment": "at_risk",
            "favorite_category": "Clothing", "favorite_premium_product": "Cashmere Overcoat",
        })
        db.templates.docs.append({
            "id": "t_only_offers", "user_id": "u1", "name": "test",
            "content": "{{offer_list}}", "segment": "all",
        })

        bs = BatchService(db)
        start = datetime.now(timezone.utc) + timedelta(minutes=5)
        res = _run_coro(bs.create_batch(
            customer_ids=["cust_1"],
            batch_size=10,
            start_time=start,
            priority=1,
            user_id="u1",
            template_id="t_only_offers",
            campaign_name="Empty Offers Safety Test",
            shop_id="s1",
            offer_strategy="automated",
        ))
        self.assertEqual(len(res["batches"]), 1)
        saved_msg = db.messages.docs[0]
        self.assertTrue(saved_msg["message_content"].strip())
        self.assertIn("Rahul Iyer 021", saved_msg["message_content"])
        self.assertIn("Cashmere Overcoat", saved_msg["message_content"])
        self.assertIn("test new", saved_msg["message_content"])

    def test_monitoring_batch_detail_reconstructs_blank_message_content(self):
        """Legacy messages with blank message_content are reconstructed cleanly in get_batch_detail."""
        db = _FakeDB()
        db.shops.docs.append({"id": "s1", "user_id": "u1", "shop_name": "test new"})
        db.batches.docs.append({
            "id": "b1", "user_id": "u1", "shop_id": "s1",
            "offer_strategy": "automated", "ai_mode": True,
        })
        db.customers.docs.append({
            "id": "cust_1", "customer_id": "HC0021", "user_id": "u1", "shop_id": "s1",
            "name": "Rahul Iyer 021", "phone": "919700000021", "segment": "at_risk",
        })
        db.customer_insights.docs.append({
            "shop_id": "s1", "customer_id": "HC0021", "segment": "at_risk",
            "favorite_premium_product": "Cashmere Overcoat",
        })
        db.templates.docs.append({
            "id": "t_only_offers", "user_id": "u1", "content": "{{offer_list}}",
        })
        db.messages.docs.extend([
            {
                "id": "m_empty", "batch_id": "b1", "user_id": "u1",
                "customer_id": "cust_1", "customer_name": "Rahul Iyer 021",
                "phone_number": "919700000021", "customer_segment": "at_risk",
                "template_id": "t_only_offers", "message_content": "",
                "status": "sent", "updated_at": "2026-12-04T18:43:36Z",
            },
            {
                "id": "m_full", "batch_id": "b1", "user_id": "u1",
                "customer_id": "cust_1", "customer_name": "Rahul Iyer 021",
                "phone_number": "919700000021", "customer_segment": "at_risk",
                "template_id": "t_only_offers", "message_content": "Existing message text",
                "status": "sent", "updated_at": "2026-12-04T18:43:35Z",
            },
        ])

        mon = MonitoringService(db)
        detail = _run_coro(mon.get_batch_detail("b1", "u1"))
        by_id = {m["id"]: m for m in detail["messages"]}
        self.assertIn("Rahul Iyer 021", by_id["m_empty"]["message_content"])
        self.assertIn("Cashmere Overcoat", by_id["m_empty"]["message_content"])
        self.assertTrue(by_id["m_empty"].get("content_reconstructed"))
        self.assertEqual(by_id["m_full"]["message_content"], "Existing message text")
        self.assertFalse(by_id["m_full"].get("content_reconstructed"))

    def test_pause_and_resume_scheduled_and_sending_campaigns(self):
        """Scheduled (future) campaigns must be pausable and resume cleanly without 400 errors."""
        db = _FakeDB()
        future_start = datetime.now(timezone.utc) + timedelta(days=5)
        past_start = datetime.now(timezone.utc) - timedelta(minutes=5)
        db.campaigns.docs.extend([
            {"_id": "camp_sched", "user_id": "u1", "status": "scheduled", "start_time": future_start},
            {"_id": "camp_send", "user_id": "u1", "status": "sending", "start_time": past_start},
            {"_id": "camp_stop", "user_id": "u1", "status": "stopped", "start_time": past_start},
        ])
        bs = BatchService(db)

        # Future scheduled campaign pauses cleanly and resumes back to 'scheduled'
        _run_coro(bs.pause_campaign("camp_sched", "u1"))
        self.assertEqual(db.campaigns.docs[0]["status"], "paused")
        res_sched = _run_coro(bs.resume_campaign("camp_sched", "u1"))
        self.assertEqual(res_sched["status"], "scheduled")
        self.assertEqual(db.campaigns.docs[0]["status"], "scheduled")

        # Active sending campaign pauses cleanly and resumes back to 'sending'
        _run_coro(bs.pause_campaign("camp_send", "u1"))
        self.assertEqual(db.campaigns.docs[1]["status"], "paused")
        res_send = _run_coro(bs.resume_campaign("camp_send", "u1"))
        self.assertEqual(res_send["status"], "sending")
        self.assertEqual(db.campaigns.docs[1]["status"], "sending")

        # Stopped campaign cannot be paused
        with self.assertRaises(ValueError):
            _run_coro(bs.pause_campaign("camp_stop", "u1"))


if __name__ == "__main__":
    unittest.main()
