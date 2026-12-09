"""Telegram source on Telethon (MTProto, logs in as the user).

Why a user account and not a bot: a bot cannot read the user's private chats or the
history of groups it was added to later. The trade-off is that the session string is
equivalent to full account access, so it is stored only locally (data/telegram.session,
git-ignored) and never logged.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path

from telethon import TelegramClient, utils
from telethon.sessions import StringSession
from telethon.tl import types

from ..models import ChatInfo, Message
from .base import Source

log = logging.getLogger(__name__)


def read_session(path: Path) -> str | None:
    return path.read_text(encoding="utf-8").strip() if path.exists() else None


def write_session(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    try:
        path.chmod(0o600)  # best effort; on Windows the user profile ACL applies
    except OSError:
        pass


def _chat_type(entity) -> str:
    if isinstance(entity, types.User):
        return "dm"
    if isinstance(entity, types.Channel) and entity.broadcast:
        return "channel"
    return "group"


def _display_name(entity) -> str:
    if entity is None:
        return "?"
    if isinstance(entity, types.User):
        name = " ".join(p for p in (entity.first_name, entity.last_name) if p)
        return name or (f"@{entity.username}" if entity.username else str(entity.id))
    return getattr(entity, "title", None) or str(getattr(entity, "id", "?"))


def _to_utc(d: datetime | None) -> datetime | None:
    if d is None:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def convert(chat_id: int, m) -> Message:
    """Telethon Message -> our Message (text only; media becomes a short marker)."""
    text = m.message or ""
    kind = "text"
    if isinstance(m, types.MessageService) or getattr(m, "action", None):
        kind, text = "service", type(m.action).__name__ if getattr(m, "action", None) else ""
    elif m.sticker:
        kind, text = "sticker", ""
    elif m.media:
        if m.document and not (m.voice or m.video or m.gif or m.audio):
            name = (m.file.name if m.file else None) or "file"
            kind, text = "file", f"[file: {name}] {text}".strip()
        elif isinstance(m.media, types.MessageMediaWebPage):
            kind = "text"  # link preview: the text already has the URL
        elif not text:
            label = "voice" if m.voice else "video" if (m.video or m.gif) else "photo" if m.photo else "media"
            kind, text = "media", f"[{label}]"
        else:
            kind = "media"
    sender = m.sender
    reply_to = getattr(m.reply_to, "reply_to_msg_id", None) if m.reply_to else None
    return Message(
        chat_id=chat_id,
        msg_id=m.id,
        date=_to_utc(m.date),
        sender_id=m.sender_id,
        sender_name=f"{_display_name(sender)} (me)" if m.out else _display_name(sender),
        text=text,
        kind=kind,
        is_bot=bool(getattr(sender, "bot", False)),
        reply_to=reply_to,
        edit_date=_to_utc(m.edit_date),
    )


class TelegramSource(Source):
    name = "telegram"

    def __init__(self, api_id: int, api_hash: str, session_path: Path):
        if not api_id or not api_hash:
            raise RuntimeError("TG_API_ID / TG_API_HASH are not set (see .env.example)")
        session = read_session(session_path)
        if not session:
            raise RuntimeError("Telegram session not found: run `tgbrain login` first")
        # StringSession (in memory): no SQLite session file to lock, so the MCP server
        # and a cron `tgbrain sync` can coexist; the sync lock serializes real work.
        self.client = TelegramClient(StringSession(session), api_id, api_hash,
                                     flood_sleep_threshold=120, receive_updates=False)
        self._connected = False
        self._entities: dict[int, object] = {}
        self._io = asyncio.Lock()

    async def _ensure(self) -> None:
        if self._connected and self.client.is_connected():
            return
        await self.client.connect()
        if not await self.client.is_user_authorized():
            raise RuntimeError("Telegram session is not authorized: run `tgbrain login` again")
        self._connected = True

    async def _entity(self, chat_id: int):
        if chat_id not in self._entities:
            await self.list_chats()
        if chat_id not in self._entities:
            self._entities[chat_id] = await self.client.get_entity(chat_id)
        return self._entities[chat_id]

    async def list_chats(self) -> list[ChatInfo]:
        async with self._io:
            await self._ensure()
            out = []
            async for d in self.client.iter_dialogs():
                ent = d.entity
                cid = utils.get_peer_id(ent)
                self._entities[cid] = ent
                out.append(ChatInfo(cid, _display_name(ent), _chat_type(ent), getattr(ent, "username", None)))
            return out

    async def fetch_after(self, chat_id: int, min_id: int, since: datetime | None, limit: int) -> list[Message]:
        ent = await self._entity(chat_id)
        async with self._io:
            await self._ensure()
            kwargs = {"min_id": min_id, "reverse": True, "limit": limit}
            if min_id == 0 and since is not None:
                kwargs["offset_date"] = since
            return [convert(chat_id, m) async for m in self.client.iter_messages(ent, **kwargs)]

    async def fetch_recent(self, chat_id: int, limit: int) -> list[Message]:
        ent = await self._entity(chat_id)
        async with self._io:
            await self._ensure()
            return [convert(chat_id, m) async for m in self.client.iter_messages(ent, limit=limit)]

    async def send(self, chat_id: int, text: str, reply_to: int | None = None) -> int:
        ent = await self._entity(chat_id)
        async with self._io:
            await self._ensure()
            msg = await self.client.send_message(ent, text, reply_to=reply_to)
            return msg.id

    async def close(self) -> None:
        if self._connected:
            await self.client.disconnect()
            self._connected = False


async def interactive_login(api_id: int, api_hash: str, session_path: Path) -> str:
    """Prompt for phone, code and 2FA password in the terminal; save the session string."""
    client = TelegramClient(StringSession(read_session(session_path) or ""), api_id, api_hash)
    await client.start()  # Telethon asks for phone / code / password itself
    me = await client.get_me()
    write_session(session_path, client.session.save())
    await client.disconnect()
    return _display_name(me)
