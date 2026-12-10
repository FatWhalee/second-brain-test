"""Fixes after the code review: the edit re-check never pulls old history, noise-only days are not
published, search reads the summary text, the store is safe across threads, Notion edge cases."""

import json
import threading
import unittest
from datetime import timedelta

import httpx

from fakes import T0, Env
from tgbrain.models import SummaryRecord
from tgbrain.sinks.notion import NotionLayout, NotionSink


class EditWindowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = Env()
        src = self.env.source
        # A long-lived chat: 4 messages from 10 days ago (older than backfill_days=2), 2 recent ones.
        for i in range(4):
            src.add(-100, f"old message {i}", when=T0 - timedelta(days=10, minutes=-i))
        src.add(-100, "recent: deploy on friday", when=T0)
        src.add(-100, "recent: ok, I will prepare the notes", when=T0 + timedelta(minutes=1))

    def tearDown(self):
        self.env.cleanup()

    async def test_rerun_does_not_pull_messages_older_than_backfill(self):
        r1 = await self.env.engine.run()
        self.assertEqual(r1.totals()["inserted"], 2)            # only the backfill window
        calls = len(self.env.claude.requests)

        r2 = await self.env.engine.run()                         # cursor > 0: the edit re-check runs
        self.assertEqual(r2.totals()["inserted"], 0)
        self.assertEqual(r2.summaries["llm_calls"], 0)
        self.assertEqual(len(self.env.claude.requests), calls)
        self.assertEqual(self.env.engine.store.counts()["messages"], 2)
        self.assertEqual(self.env.engine.store.dirty_days(), [])

    async def test_edit_of_a_stored_message_is_still_caught(self):
        await self.env.engine.run()
        self.env.source.edit(-100, 5, "recent: deploy moved to monday")
        r = await self.env.engine.run()
        self.assertEqual(r.totals()["updated"], 1)
        self.assertEqual(r.totals()["inserted"], 0)


class NoiseOnlyDayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = Env()
        self.env.source.add(-100, "nice weather today, isn't it")

    def tearDown(self):
        self.env.cleanup()

    async def test_noise_only_day_gets_no_page_and_is_not_retried(self):
        self.env.claude.noise_only = True
        r1 = await self.env.engine.run()
        self.assertEqual(r1.summaries["summarized"], 1)
        self.assertEqual(self.env.sink.creates, 0)
        self.assertEqual(r1.deliveries["memory"].get("skipped_noise"), 1)
        r2 = await self.env.engine.run()
        self.assertEqual(r2.deliveries["memory"].get("skipped_noise"), None)  # recorded, not retried

    async def test_page_made_earlier_is_taken_down_when_the_day_turns_to_noise(self):
        await self.env.engine.run()
        self.assertEqual(self.env.sink.creates, 1)
        self.env.claude.noise_only = True
        self.env.source.edit(-100, 1, "nice weather today")       # the day is summarized again
        await self.env.engine.run()
        self.assertEqual(getattr(self.env.sink, "removed", 0), 1)
        self.assertEqual(self.env.sink.objects, {})


class SearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.cleanup()

    def _save(self, chat_id, day, data):
        st = self.env.engine.store
        st.mark_dirty(chat_id, day)
        mark = [m for c, d, m in st.dirty_days() if c == chat_id and d == day][0]
        st.save_summary(SummaryRecord(chat_id, "Chat", "group", day, data, 1, 0, "m", "h" + day), mark)

    async def test_search_reads_summary_text_not_json_keys_and_ignores_case(self):
        self._save(-100, "2026-12-08", {"headline": "Бюджет на рекламу", "summary": "Клієнт підняв бюджет до 700 USD",
                                        "importance": "low"})
        self._save(-100, "2026-12-09", {"headline": "Release", "summary": "Deploy moved", "importance": "low"})
        st = self.env.engine.store
        self.assertEqual(st.summaries(query="summary"), [])            # a JSON key, not a word in the text
        self.assertEqual(st.summaries(query="importance"), [])
        self.assertEqual([r.day for r in st.summaries(query="БЮДЖЕТ")], ["2026-12-08"])  # Cyrillic, any case
        self.assertEqual([r.day for r in st.summaries(query="deploy")], ["2026-12-09"])


class StoreThreadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.cleanup()

    async def test_reads_and_writes_from_many_threads_at_once(self):
        st = self.env.engine.store
        errors = []

        def worker(n):
            try:
                for i in range(40):
                    st.meta_set(f"k{n}", str(i))
                    st.counts()
                    st.summaries(query="x")
                    st.mark_dirty(-100, f"2026-12-{(i % 9) + 1:02d}")
            except Exception as e:  # pragma: no cover - only on a regression
                errors.append(repr(e))

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(st.meta_get("k0"), "39")


class NotionEdgeTests(unittest.TestCase):
    def test_page_with_more_than_100_blocks_is_written_whole(self):
        appended = []

        def handler(req: httpx.Request):
            if req.method == "POST" and req.url.path.endswith("/query"):
                return httpx.Response(200, json={"results": [], "has_more": False})
            if req.method == "POST" and req.url.path.endswith("/pages"):
                self.assertEqual(len(json.loads(req.content)["children"]), 100)
                return httpx.Response(200, json={"id": "page1"})
            if req.method == "PATCH" and req.url.path.endswith("/children"):
                appended.extend(json.loads(req.content)["children"])
                return httpx.Response(200, json={"results": [{"id": "b"}]})
            return httpx.Response(200, json={})

        sink = NotionSink("secret_x", NotionLayout(days_db="db1"),
                          client=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
        blocks = [{"type": "paragraph", "paragraph": {"rich_text": []}} for _ in range(230)]
        page = sink._upsert_page("db1", "k", {}, blocks, "🟢", None)
        self.assertEqual(page, "page1")
        self.assertEqual(len(appended), 130)

    def test_network_error_is_retried(self):
        calls = {"n": 0}

        def handler(req: httpx.Request):
            calls["n"] += 1
            if calls["n"] == 1:
                raise httpx.ConnectError("connection dropped")
            return httpx.Response(200, json={"ok": True})

        sink = NotionSink("secret_x", NotionLayout(days_db="db1"),
                          client=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
        self.assertEqual(sink._req("GET", "/users/me"), {"ok": True})
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
