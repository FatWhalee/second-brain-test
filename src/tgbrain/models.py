"""Plain data objects shared by sources, the store, the summarizer and sinks."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class ChatInfo:
    chat_id: int          # Telegram "marked" peer id (users > 0, groups/channels < 0)
    title: str
    type: str             # dm | group | channel
    username: str | None = None


@dataclass(frozen=True)
class Message:
    chat_id: int
    msg_id: int
    date: datetime        # timezone-aware UTC
    sender_id: int | None
    sender_name: str
    text: str             # text or caption; media rendered as "[photo]", "[file: x.pdf]"
    kind: str = "text"    # text | media | file | sticker | service
    is_bot: bool = False
    reply_to: int | None = None
    edit_date: datetime | None = None


@dataclass
class StoredMessage:
    msg_id: int
    ts_utc: str
    sender_name: str
    text: str
    reply_to: int | None


@dataclass
class SummaryRecord:
    """One summary as stored locally and pushed to sinks: a (chat, day) or a (chat, week)."""

    chat_id: int
    chat_title: str
    chat_type: str
    day: str              # YYYY-MM-DD in the configured timezone (for a week: its Monday)
    data: dict            # structured LLM output (summarizer.SCHEMA or WEEK_SCHEMA)
    msg_count: int        # for a week: number of days it covers
    noise_count: int
    model: str
    input_hash: str
    updated_at: str = ""
    kind: str = "day"     # day | week

    @property
    def key(self) -> str:
        """Stable identity used for idempotent upserts in every sink."""
        return f"{self.chat_id}:{self.day}" if self.kind == "day" else f"{self.chat_id}:week:{self.day}"

    @property
    def delivery_day(self) -> str:
        """Value of deliveries.day: the day itself, or 'week:<monday>'."""
        return self.day if self.kind == "day" else f"week:{self.day}"


@dataclass
class RunReport:
    trigger: str
    status: str = "ok"    # ok | partial | skipped_locked | failed
    chats: dict = field(default_factory=dict)
    summaries: dict = field(default_factory=lambda: {"summarized": 0, "unchanged": 0, "noise_only": 0, "failed": 0, "llm_calls": 0, "deferred_open_day": 0, "weekly": 0})
    deliveries: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)
    run_id: int | None = None
    started_at: str = ""
    finished_at: str = ""

    def totals(self) -> dict:
        t = {"fetched": 0, "inserted": 0, "updated": 0, "duplicates": 0}
        for c in self.chats.values():
            for k in t:
                t[k] += c.get(k, 0)
        return t

    def as_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "trigger": self.trigger,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "totals": self.totals(),
            "chats": self.chats,
            "summaries": self.summaries,
            "deliveries": self.deliveries,
            "errors": self.errors,
        }
