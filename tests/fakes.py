"""Test doubles: an in-memory messenger, a fake Claude client and a counting sink."""

from __future__ import annotations

import json
import shutil
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from tgbrain.config import load_config
from tgbrain.models import ChatInfo, Message
from tgbrain.sinks.base import Sink
from tgbrain.sources.base import Source
from tgbrain.store import Store
from tgbrain.summarizer import Summarizer
from tgbrain.sync import SyncEngine

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)  # 11:00 in Kyiv


class FakeSource(Source):
    def __init__(self):
        self.chats = [ChatInfo(-100, "Team Backend", "group"), ChatInfo(42, "Olena", "dm", "olena")]
        self.msgs: dict[int, list[Message]] = {c.chat_id: [] for c in self.chats}
        self.fail_after_calls: int | None = None  # simulate a crash mid-ingest
        self.calls = 0
        self.sent = []

    def add(self, chat_id: int, text: str, when: datetime | None = None, **kw) -> Message:
        lst = self.msgs[chat_id]
        mid = (lst[-1].msg_id + 1) if lst else 1
        m = Message(chat_id, mid, when or T0 + timedelta(minutes=mid), kw.pop("sender_id", 7),
                    kw.pop("sender_name", "Ivan"), text, **kw)
        lst.append(m)
        return m

    def edit(self, chat_id: int, msg_id: int, text: str) -> None:
        lst = self.msgs[chat_id]
        i = next(i for i, m in enumerate(lst) if m.msg_id == msg_id)
        lst[i] = replace(lst[i], text=text, edit_date=lst[i].date + timedelta(minutes=5))

    async def list_chats(self):
        return list(self.chats)

    async def fetch_after(self, chat_id, min_id, since, limit):
        self.calls += 1
        if self.fail_after_calls is not None and self.calls > self.fail_after_calls:
            raise ConnectionError("network dropped")
        out = [m for m in self.msgs[chat_id] if m.msg_id > min_id and (min_id or since is None or m.date >= since)]
        return out[:limit]

    async def fetch_recent(self, chat_id, limit):
        return list(reversed(self.msgs[chat_id]))[:limit]

    async def send(self, chat_id, text, reply_to=None):
        self.sent.append((chat_id, text))
        return 999


class FakeClaude:
    """Mimics anthropic.Anthropic().messages.create with a structured JSON answer."""

    def __init__(self):
        self.requests = []
        self.fail = False
        self.noise_only = False  # answer "nothing worth summarizing" for every day
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        if self.fail:
            from tgbrain.summarizer import SummaryError
            raise SummaryError("simulated outage")
        self.requests.append(kw)
        user = kw["messages"][0]["content"]
        if "key_decisions" in kw["output_config"]["format"]["schema"]["properties"]:
            data = {"headline": "week", "summary": "Week summary.", "key_decisions": ["ship v2"],
                    "progress": ["deployed"], "still_open": [], "topics": ["release"], "importance": "medium"}
            return SimpleNamespace(stop_reason="end_turn",
                                   content=[SimpleNamespace(type="text", text=json.dumps(data))])
        n = user.count("\n#")
        data = {"headline": f"{n} messages", "summary": "Test summary.", "decisions": ["ship v2"],
                "action_items": [{"task": "deploy", "owner": "Ivan", "due": "", "due_date": ""}], "open_questions": [],
                "facts_and_links": [], "topics": ["release"], "importance": "medium", "noise_only": self.noise_only}
        return SimpleNamespace(stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=json.dumps(data))])


class MemorySink(Sink):
    name = "memory"

    def __init__(self):
        self.objects: dict[str, dict] = {}   # external_id -> record
        self.creates = 0
        self.updates = 0
        self.fail = False

    def upsert(self, rec, external_id):
        if self.fail:
            raise ConnectionError("sink down")
        if external_id and external_id in self.objects:
            self.updates += 1
        else:
            found = [k for k, v in self.objects.items() if v["key"] == rec.key]
            if found:
                external_id = found[0]
                self.updates += 1
            else:
                self.creates += 1
                external_id = f"obj{len(self.objects) + 1}"
        self.objects[external_id] = {"key": rec.key, "data": rec.data, "hash": rec.input_hash, "chat": rec.chat_title}
        return external_id

    def remove(self, external_id):
        self.removed = getattr(self, "removed", 0) + 1
        self.objects.pop(external_id, None)

    def count_by_key(self):
        out = {}
        for v in self.objects.values():
            out[v["key"]] = out.get(v["key"], 0) + 1
        return out


class Env:
    """A temp workspace with config, store, fake source, fake LLM and memory sink."""

    def __init__(self, extra_yaml: str = "", now: datetime = T0 + timedelta(hours=5), weekly: bool = False):
        self.dir = Path(tempfile.mkdtemp(prefix="tgbrain-test-"))
        (self.dir / "config.yaml").write_text(
            "data_dir: data\n"
            "chats:\n  include: [-100, '@olena']\n  send_allowlist: ['Team Backend']\n"
            "sync:\n  timezone: Europe/Kyiv\n  batch_size: 3\n  edit_window: 5\n  backfill_days: 2\n"
            f"llm:\n  prompt_file: {ROOT / 'prompts' / 'daily_summary.md'}\n"
            f"weekly:\n  enabled: {str(weekly).lower()}\n  prompt_file: {ROOT / 'prompts' / 'weekly_summary.md'}\n"
            "sinks:\n  enabled: []\n" + extra_yaml, encoding="utf-8")
        self.cfg = load_config(self.dir / "config.yaml")
        self.source = FakeSource()
        self.claude = FakeClaude()
        self.sink = MemorySink()
        self.now = now
        self.engine = self.new_engine()

    def new_engine(self) -> SyncEngine:
        store = Store(self.cfg.db_path, self.cfg.sync.timezone)
        self._stores = getattr(self, "_stores", []) + [store]
        return SyncEngine(self.cfg, store, self.source, Summarizer(self.cfg, client=self.claude),
                          [self.sink], now=lambda: self.now)

    def cleanup(self):
        for store in getattr(self, "_stores", []):  # every engine a test made, not just the first
            store.close()
        shutil.rmtree(self.dir, ignore_errors=True)
