"""MCP server (stdio). Tools for agents: browse chats, read, send, sync, query summaries.

Start: `tgbrain serve` (this is what goes into the MCP client config).
While running, a background task syncs every scheduler.interval_minutes.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

try:  # mcp >= 2 renamed FastMCP to MCPServer
    from mcp.server.mcpserver import Context, MCPServer as FastMCP
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import Context, FastMCP
    from mcp.server.fastmcp.exceptions import ToolError

from .app import build_engine, setup_logging
from .config import load_config
from .sync import SyncEngine

log = logging.getLogger(__name__)
MAX_READ = 100
MAX_SEND_CHARS = 4000


@dataclass
class AppState:
    engine: SyncEngine | None
    startup_error: str | None = None


async def _scheduler(engine: SyncEngine) -> None:
    interval = max(1, engine.cfg.scheduler.interval_minutes) * 60
    # The first scheduled run waits a minute: the client finishes the handshake, and a user who
    # asks for sync_now right after start gets a real run instead of "skipped_locked".
    await asyncio.sleep(60)
    while True:
        try:
            await engine.run(trigger="schedule")
        except Exception:
            log.exception("scheduled sync crashed")
        await asyncio.sleep(interval)


@asynccontextmanager
async def lifespan(_server: FastMCP) -> AsyncIterator[AppState]:
    cfg = load_config()
    setup_logging(cfg)
    try:
        engine = build_engine(cfg)
    except Exception as e:  # server still starts and explains what to fix
        log.error("startup failed: %s", e)
        yield AppState(None, str(e))
        return
    task = asyncio.create_task(_scheduler(engine)) if cfg.scheduler.enabled else None
    try:
        yield AppState(engine)
    finally:
        if task:
            task.cancel()
        await engine.source.close()
        engine.store.close()


mcp = FastMCP("telegram-second-brain", lifespan=lifespan)


def _engine(ctx: Context) -> SyncEngine:
    st: AppState = ctx.request_context.lifespan_context
    if st.engine is None:
        raise ToolError(f"Server is not configured: {st.startup_error}")
    return st.engine


async def _tg(coro):
    """Telegram failures become readable tool errors (Telethon messages carry no secrets)."""
    try:
        return await coro
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(f"Telegram error: {type(e).__name__}: {e}") from e


async def _chat(engine: SyncEngine, chat: str):
    found = await _tg(engine.resolve(chat))
    if not found:
        raise ToolError(f"Chat not found or ambiguous: {chat!r}. Use list_chats to get its id.")
    return found


@mcp.tool()
async def list_chats(ctx: Context, query: str = "", limit: int = 50) -> list[dict]:
    """List Telegram chats (DMs, groups, channels) visible to the account.

    query: optional case-insensitive filter by title. Returns id, title, type, and whether
    the chat is synced into the knowledge base and whether sending to it is allowed."""
    engine = _engine(ctx)
    chats = await _tg(engine.all_chats())
    selected = {c.chat_id for c in engine.selected(chats)}
    q = query.lower().strip()
    out = []
    for c in chats:
        if q and q not in c.title.lower():
            continue
        out.append({"chat_id": c.chat_id, "title": c.title, "type": c.type,
                    "username": c.username, "synced": c.chat_id in selected, "can_send": engine.can_send(c)})
        if len(out) >= limit:
            break
    return out


@mcp.tool()
async def read_messages(ctx: Context, chat: str, limit: int = 30) -> list[dict]:
    """Read the latest messages of a chat live from Telegram (newest last).

    chat: id, @username or title. limit: up to 100. By default only synced chats can be read."""
    engine = _engine(ctx)
    c = await _chat(engine, chat)
    if not engine.can_read(c):
        raise ToolError(f"Reading {c.title!r} is not allowed: add it to chats.include or set read_any_chat")
    msgs = await _tg(engine.source.fetch_recent(c.chat_id, max(1, min(limit, MAX_READ))))
    tz = ZoneInfo(engine.cfg.sync.timezone)
    return [{"id": m.msg_id, "time": m.date.astimezone(tz).strftime("%Y-%m-%d %H:%M"), "from": m.sender_name,
             "text": m.text, "reply_to": m.reply_to} for m in sorted(msgs, key=lambda m: m.msg_id)]


@mcp.tool()
async def send_message(ctx: Context, chat: str, text: str, reply_to: int | None = None) -> dict:
    """Send a text message to a chat. Allowed only for chats in chats.send_allowlist.

    This sends as the user's own Telegram account: confirm the text with the user first."""
    engine = _engine(ctx)
    c = await _chat(engine, chat)
    if not engine.can_send(c):
        raise ToolError(f"Sending to {c.title!r} is not allowed: add it to chats.send_allowlist")
    if not text.strip() or len(text) > MAX_SEND_CHARS:
        raise ToolError(f"Text must be 1..{MAX_SEND_CHARS} characters")
    msg_id = await _tg(engine.source.send(c.chat_id, text, reply_to))
    log.info("sent message %s to chat %s", msg_id, c.chat_id)
    return {"chat_id": c.chat_id, "message_id": msg_id}


@mcp.tool()
async def sync_now(ctx: Context, chats: list[str] | None = None) -> dict:
    """Run a sync now: fetch only new messages, summarize changed days, push to storage.

    chats: optional subset (ids/titles) of the synced chats. Safe to call repeatedly:
    nothing is fetched, summarized or written twice. Returns the run report."""
    return (await _engine(ctx).run(trigger="mcp", only=chats)).as_dict()


@mcp.tool()
async def sync_status(ctx: Context) -> dict:
    """Last runs, per-chat cursors, pending work and whether a sync is running right now."""
    engine = _engine(ctx)
    st = engine.store
    titles = {c.chat_id: c.title for c in (st.get_chat(i) for i in st.cursors()) if c}
    return {
        "running": st.lock_holder("sync"),
        "counts": st.counts(),
        "cursors": [{"chat_id": k, "title": titles.get(k), "last_msg_id": v} for k, v in st.cursors().items()],
        "pending_deliveries": {s.name: len(st.pending_deliveries(s.name)) for s in engine.sinks},
        "recent_runs": st.recent_runs(5),
        "scheduler": {"enabled": engine.cfg.scheduler.enabled, "interval_minutes": engine.cfg.scheduler.interval_minutes},
    }


def _fmt(rec) -> dict:
    return {"chat": rec.chat_title, "chat_id": rec.chat_id, "day": rec.day, "messages": rec.msg_count,
            **rec.data}


@mcp.tool()
async def get_summaries(ctx: Context, chat: str | None = None, date_from: str | None = None,
                        date_to: str | None = None, limit: int = 20) -> list[dict]:
    """Daily summaries from the knowledge base, newest first.

    chat: optional id/title; date_from/date_to: YYYY-MM-DD (inclusive)."""
    engine = _engine(ctx)
    chat_id = (await _chat(engine, chat)).chat_id if chat else None
    for d in (date_from, date_to):
        if d:
            try:
                datetime.strptime(d, "%Y-%m-%d")
            except ValueError:
                raise ToolError(f"Dates must be YYYY-MM-DD, got {d!r}") from None
    return [_fmt(r) for r in engine.store.summaries(chat_id, date_from, date_to, limit=min(limit, 100))]


@mcp.tool()
async def search_summaries(ctx: Context, query: str, limit: int = 20) -> list[dict]:
    """Full-text search over summaries (headline, decisions, tasks, facts, topics, chat title)."""
    return [_fmt(r) for r in _engine(ctx).store.summaries(query=query, limit=min(limit, 100))]


@mcp.tool()
async def get_weekly_summaries(ctx: Context, chat: str | None = None, limit: int = 8) -> list[dict]:
    """Weekly digests (key decisions, progress, what is still open), newest week first.

    Built from the daily summaries during sync. chat: optional id/title."""
    engine = _engine(ctx)
    chat_id = (await _chat(engine, chat)).chat_id if chat else None
    return [{"chat": r.chat_title, "chat_id": r.chat_id, "week_start": r.day, "days": r.msg_count, **r.data}
            for r in engine.store.weekly(chat_id, limit=min(limit, 52))]


def main() -> None:
    mcp.run()  # stdio transport
