"""Noise filter, redaction, chat matching, MCP permissions and the Notion sink (mocked HTTP)."""

import json
import unittest
from datetime import datetime, timezone

import httpx

from fakes import Env
from tgbrain.config import NoiseCfg
from tgbrain.models import ChatInfo, Message, SummaryRecord
from tgbrain.noise import is_noise
from tgbrain.redact import redact
from tgbrain.sinks.notion import NotionLayout, NotionSink
from tgbrain.sync import match_chat


def msg(text, kind="text", bot=False):
    return Message(1, 1, datetime.now(timezone.utc), 1, "A", text, kind, is_bot=bot)


class NoiseTests(unittest.TestCase):
    cfg = NoiseCfg(ack_words=["ок", "ok", "+", "дякую"])

    def test_noise(self):
        for m in [msg("ок"), msg("OK!"), msg("+"), msg("👍👍"), msg("..."), msg("", "sticker"),
                  msg("ChatJoinedByLink", "service"), msg("[photo]", "media"), msg("build passed", bot=True),
                  msg("  ")]:
            self.assertTrue(is_noise(m, self.cfg), m)

    def test_content(self):
        for m in [msg("Deploy on Friday, ok?"), msg("[file: spec.pdf]", "file"), msg("[photo] new mockup", "media"),
                  msg("42"), msg("https://example.com/doc")]:
            self.assertFalse(is_noise(m, self.cfg), m)


class RedactTests(unittest.TestCase):
    def test_masks_sensitive(self):
        text, n = redact("call +380 67 123 45 67, mail me@corp.com, card 4111 1111 1111 1111, "
                         "key sk-ant-abcdefghijklmnopqrstuvwxyz, bot 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawE")
        for s in ("380", "me@corp.com", "4111", "sk-ant", "AAHdq"):
            self.assertNotIn(s, text)
        self.assertEqual(n, 5)

    def test_keeps_ordinary_numbers(self):
        for s in ("meeting 2026-12-09 10:30", "budget 1 000 000 000 uah", "order 12345", "v2.14.3",
                  "card 1234 5678 9012 3456"):  # last one fails Luhn
            self.assertEqual(redact(s)[0], s)


class MatchTests(unittest.TestCase):
    chats = [ChatInfo(-100, "Team Backend", "group"), ChatInfo(42, "Olena", "dm", "olena"),
             ChatInfo(-200, "Team Frontend", "group")]

    def test_match(self):
        self.assertEqual(match_chat("-100", self.chats).chat_id, -100)
        self.assertEqual(match_chat("@Olena", self.chats).chat_id, 42)
        self.assertEqual(match_chat("team backend", self.chats).chat_id, -100)
        self.assertEqual(match_chat("Front", self.chats).chat_id, -200)
        self.assertIsNone(match_chat("Team", self.chats))  # ambiguous


class PermissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_and_read_rules(self):
        env = Env()
        try:
            e = env.engine
            backend, olena = env.source.chats
            self.assertTrue(e.can_send(backend))
            self.assertFalse(e.can_send(olena))
            self.assertTrue(e.can_read(olena))
            self.assertFalse(e.can_read(ChatInfo(5, "Random", "dm")))
        finally:
            env.cleanup()


class NotionTests(unittest.TestCase):
    def setUp(self):
        self.pages = {}  # id -> {"key", "archived"}
        self.creates = 0

        def handler(req: httpx.Request):
            path, body = req.url.path, json.loads(req.content or b"{}")
            if path.endswith("/query"):
                key = body.get("filter", {}).get("rich_text", {}).get("equals")
                res = [{"id": pid, "archived": p["archived"],
                        "properties": {"Key": {"rich_text": [{"plain_text": p["key"]}]}}}
                       for pid, p in self.pages.items() if (key is None or p["key"] == key) and not p["archived"]]
                return httpx.Response(200, json={"results": res, "has_more": False})
            if path == "/v1/pages" and req.method == "POST":
                self.creates += 1
                pid = f"p{self.creates}"
                key = body["properties"]["Key"]["rich_text"][0]["text"]["content"]
                self.pages[pid] = {"key": key, "archived": False}
                return httpx.Response(200, json={"id": pid})
            if path.startswith("/v1/pages/"):
                pid = path.rsplit("/", 1)[1]
                if pid not in self.pages:
                    return httpx.Response(404, json={"message": "not found"})
                if req.method == "PATCH" and body.get("archived"):
                    self.pages[pid]["archived"] = True
                return httpx.Response(200, json={"id": pid, "archived": self.pages[pid]["archived"]})
            if path.startswith("/v1/blocks/"):
                return httpx.Response(200, json={"results": [], "has_more": False})
            return httpx.Response(400, json={"message": path})

        self.sink = NotionSink("secret_x", NotionLayout(days_db="db1"), client=httpx.Client(transport=httpx.MockTransport(handler)),
                               sleep=lambda s: None)
        self.rec = SummaryRecord(-100, "Team, Backend", "group", "2026-12-08",
                                 {"headline": "h", "summary": "s", "decisions": [], "action_items": [],
                                  "open_questions": [], "facts_and_links": [], "topics": ["a"],
                                  "importance": "low", "noise_only": False}, 5, 1, "m", "hash1")

    def test_idempotent_upsert(self):
        pid = self.sink.upsert(self.rec, None)
        self.assertEqual(self.sink.upsert(self.rec, pid), pid)        # normal update
        self.assertEqual(self.sink.upsert(self.rec, None), pid)       # lost local id: found by Key
        self.assertEqual(self.sink.upsert(self.rec, "gone"), pid)     # stale id: found by Key
        self.assertEqual(self.creates, 1)

    def test_heals_manual_duplicates(self):
        self.pages["x1"] = {"key": self.rec.key, "archived": False}
        self.pages["x2"] = {"key": self.rec.key, "archived": False}
        self.sink.upsert(self.rec, None)
        self.assertEqual(self.sink.count_by_key(), {self.rec.key: 1})


if __name__ == "__main__":
    unittest.main()
