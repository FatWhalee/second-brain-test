"""Messenger-agnostic source interface.

The sync engine only talks to this interface, so another messenger (Slack, WhatsApp
export, Discord...) is one new class; cursors, dedup, summaries and sinks are reused.
Requirement for a source: message ids are unique and increasing within a chat.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from ..models import ChatInfo, Message


class Source(ABC):
    name = "source"

    @abstractmethod
    async def list_chats(self) -> list[ChatInfo]:
        """All chats the account can see (used for selection and the list_chats tool)."""

    @abstractmethod
    async def fetch_after(self, chat_id: int, min_id: int, since: datetime | None, limit: int) -> list[Message]:
        """Up to `limit` messages with id > min_id, OLDEST FIRST.
        If min_id == 0 and `since` is set, start from that moment instead of the beginning."""

    @abstractmethod
    async def fetch_recent(self, chat_id: int, limit: int) -> list[Message]:
        """The newest `limit` messages (any order) — used to pick up edits."""

    @abstractmethod
    async def send(self, chat_id: int, text: str, reply_to: int | None = None) -> int:
        """Send a message, return its id."""

    async def close(self) -> None:  # optional
        return None
