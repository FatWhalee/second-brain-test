"""The sync core under reruns, crashes, missed runs, overlapping runs and edits."""

import unittest
from datetime import timedelta

from fakes import T0, Env


class SyncCoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = Env()
        self.src = self.env.source
        for i in range(7):
            self.src.add(-100, f"message number {i} about the release")
        self.src.add(42, "can you send the contract today?", sender_name="Olena")

    def tearDown(self):
        self.env.cleanup()

    async def test_first_run_then_rerun_has_no_duplicates_and_no_llm_calls(self):
        r1 = await self.env.engine.run()
        self.assertEqual(r1.status, "ok")
        self.assertEqual(r1.totals()["inserted"], 8)
        self.assertEqual(r1.summaries["summarized"], 2)
        self.assertEqual(self.env.sink.creates, 2)

        r2 = await self.env.engine.run()
        self.assertEqual(r2.totals()["inserted"], 0)
        self.assertEqual(r2.summaries["llm_calls"], 0)
        self.assertEqual(sum(d["created_or_updated"] for d in r2.deliveries.values()), 0)
        self.assertEqual(self.env.sink.creates, 2)
        self.assertEqual(self.env.engine.store.counts()["messages"], 8)
        self.assertTrue(all(v == 1 for v in self.env.sink.count_by_key().values()))

    async def test_incremental_only_new_messages_and_only_changed_day(self):
        await self.env.engine.run()
        calls = len(self.env.claude.requests)
        self.src.add(-100, "new: deploy moved to friday")
        r = await self.env.engine.run()
        self.assertEqual(r.totals()["inserted"], 1)
        self.assertEqual(r.summaries["summarized"], 1)  # only Team Backend's day
        self.assertEqual(len(self.env.claude.requests), calls + 1)
        self.assertEqual(self.env.sink.creates, 2)
        self.assertEqual(self.env.sink.updates, 1)

    async def test_crash_mid_ingest_loses_nothing_and_duplicates_nothing(self):
        self.src.fail_after_calls = 1  # first batch (3 msgs) commits, then the network drops
        r1 = await self.env.engine.run()
        self.assertEqual(r1.status, "partial")
        self.assertEqual(self.env.engine.store.get_cursor(-100), 3)

        self.src.fail_after_calls = None
        r2 = await self.env.engine.run()
        self.assertEqual(r2.totals()["inserted"], 5)  # 4 left in Team Backend + Olena's
        self.assertEqual(self.env.engine.store.counts()["messages"], 8)
        self.assertEqual(self.env.engine.store.duplicate_report()["duplicate_messages"], 0)

    async def test_missed_runs_catch_up_in_batches(self):
        await self.env.engine.run()
        for i in range(20):  # many messages while nothing ran
            self.src.add(-100, f"backlog item {i}", when=T0 + timedelta(hours=1, minutes=i))
        r = await self.env.engine.run()
        self.assertEqual(r.totals()["inserted"], 20)
        self.assertGreaterEqual(r.chats["-100"]["batches"], 7)  # batch_size 3
        self.assertEqual(self.env.engine.store.get_cursor(-100), 27)

    async def test_overlapping_run_is_skipped_and_stale_lock_is_taken_over(self):
        other = self.env.new_engine()
        self.assertTrue(other.store.acquire_lock("sync", other.owner, ttl=60))
        r = await self.env.engine.run()
        self.assertEqual(r.status, "skipped_locked")
        self.assertEqual(self.env.engine.store.counts()["messages"], 0)

        other.store.acquire_lock("sync", other.owner, ttl=-1)  # simulate a crashed holder: expired
        r = await self.env.engine.run()
        self.assertEqual(r.status, "ok")
        other.store.close()

    async def test_llm_outage_keeps_day_pending_and_retries(self):
        self.env.claude.fail = True
        r1 = await self.env.engine.run()
        self.assertEqual(r1.summaries["failed"], 2)
        self.assertEqual(self.env.engine.store.counts()["pending_days"], 2)
        self.env.claude.fail = False
        r2 = await self.env.engine.run()
        self.assertEqual(r2.summaries["summarized"], 2)
        self.assertEqual(self.env.engine.store.counts()["pending_days"], 0)

    async def test_sink_outage_retries_delivery_without_new_llm_calls(self):
        self.env.sink.fail = True
        r1 = await self.env.engine.run()
        self.assertEqual(r1.summaries["summarized"], 2)
        calls = len(self.env.claude.requests)
        self.env.sink.fail = False
        r2 = await self.env.engine.run()
        self.assertEqual(r2.deliveries["memory"]["created_or_updated"], 2)
        self.assertEqual(len(self.env.claude.requests), calls)
        self.assertEqual(self.env.sink.creates, 2)

    async def test_lost_external_id_does_not_create_a_second_object(self):
        await self.env.engine.run()
        # crash between "created in sink" and "saved locally": forget deliveries, change content
        self.env.engine.store.db.execute("DELETE FROM deliveries")
        self.src.add(-100, "one more decision")
        await self.env.engine.run()
        self.assertEqual(self.env.sink.creates, 2)
        self.assertTrue(all(v == 1 for v in self.env.sink.count_by_key().values()))

    async def test_edit_resummarizes_only_that_day(self):
        await self.env.engine.run()
        self.src.edit(-100, 7, "message 6: release postponed")
        r = await self.env.engine.run()
        self.assertEqual(r.chats["-100"]["updated"], 1)
        self.assertEqual(r.summaries["summarized"], 1)

    async def test_noise_only_changes_do_not_call_llm(self):
        await self.env.engine.run()
        calls = len(self.env.claude.requests)
        self.src.add(-100, "👍")
        self.src.add(-100, "ок")
        r = await self.env.engine.run()
        self.assertEqual(r.totals()["inserted"], 2)
        self.assertEqual(r.summaries["unchanged"], 1)
        self.assertEqual(len(self.env.claude.requests), calls)

    async def test_days_split_by_local_timezone(self):
        # 22:30 UTC on Dec 8 is already Dec 9 in Kyiv (UTC+2)
        self.src.add(-100, "late night fix", when=T0.replace(hour=22, minute=30))
        await self.env.engine.run()
        days = {d for (d,) in self.env.engine.store.db.execute("SELECT DISTINCT day FROM messages WHERE chat_id=-100")}
        self.assertEqual(days, {"2026-12-08", "2026-12-09"})

    async def test_renamed_chat_is_redelivered_without_llm_or_duplicates(self):
        await self.env.engine.run()
        calls, creates = len(self.env.claude.requests), self.env.sink.creates
        import dataclasses
        self.src.chats = [dataclasses.replace(c, title="Team Backend (renamed)") if c.chat_id == -100 else c
                          for c in self.src.chats]
        engine = self.env.new_engine()  # a new run reads the chat list again
        r = await engine.run()
        self.assertEqual(len(self.env.claude.requests), calls)          # no new LLM calls
        self.assertEqual(self.env.sink.creates, creates)                # same objects, updated
        self.assertEqual(sum(d["created_or_updated"] for d in r.deliveries.values()), 1)
        titles = {o["chat"] for o in self.env.sink.objects.values() if o["key"].startswith("-100:")}
        self.assertEqual(titles, {"Team Backend (renamed)"})

    async def test_cursor_never_moves_backwards(self):
        await self.env.engine.run()
        st = self.env.engine.store
        old = list(self.src.msgs[-100])[:2]
        st.ingest(-100, old, [False, False], advance_cursor=True)  # replay of an old batch
        self.assertEqual(st.get_cursor(-100), 7)

    async def test_long_day_is_summarized_in_parts_then_merged(self):
        self.env.cfg.llm.max_input_chars = 120  # ~2 lines per part
        r = await self.env.engine.run()
        self.assertGreater(r.summaries["llm_calls"], 3)
        last = self.env.claude.requests[-2]["messages"][0]["content"]  # Team Backend merge call
        self.assertIn("<partials>", last)

    async def test_sensitive_values_never_reach_the_llm(self):
        self.src.add(-100, "my card 4111 1111 1111 1111, call +380671234567")
        await self.env.engine.run()
        sent = " ".join(r["messages"][0]["content"] for r in self.env.claude.requests)
        self.assertNotIn("4111", sent)
        self.assertNotIn("380671234567", sent)
        self.assertIn("[card hidden]", sent)

    async def test_unselected_chats_are_not_synced(self):
        self.env.source.chats.append(type(self.env.source.chats[0])(5, "Random", "dm"))
        self.env.source.msgs[5] = []
        self.src.add(5, "private stuff")
        await self.env.engine.run()
        self.assertEqual(self.env.engine.store.get_cursor(5), 0)


if __name__ == "__main__":
    unittest.main()
