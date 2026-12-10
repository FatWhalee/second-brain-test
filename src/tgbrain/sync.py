"""Sync engine: ingest -> summarize -> deliver, each phase idempotent and resumable.

    Telegram --(fetch id > cursor, batches)--> SQLite messages + dirty days + cursor  [1 tx per batch]
    dirty days --(LLM, skipped if input_hash unchanged)--> summaries                  [1 tx per day]
    summaries --(only versions a sink has not seen)--> Notion / Markdown              [1 record per day]

Any phase may crash; the next run continues from what was committed. The whole run
holds a lease lock, so a scheduled run and a manual `sync_now` never overlap.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from datetime import datetime, timedelta, timezone

from .config import Config
from .models import ChatInfo, RunReport, SummaryRecord
from .noise import is_noise
from .sinks.base import Sink
from .sources.base import Source
from .store import Store, week_start
from .summarizer import Summarizer, SummaryError

log = logging.getLogger(__name__)
LOCK = "sync"


def _norm(x) -> str:
    return str(x).strip().lower()


def ref_matches(ref, chat: ChatInfo) -> bool:
    """Exact match of a reference: numeric id, @username or full title (case-insensitive)."""
    s = str(ref).strip()
    if s.lstrip("-").isdigit():
        return chat.chat_id == int(s)
    if s.startswith("@"):
        return bool(chat.username) and _norm(chat.username) == _norm(s[1:])
    return _norm(chat.title) == _norm(s)


def in_list(chat: ChatInfo, refs: list) -> bool:
    return any(ref_matches(r, chat) for r in refs)


def match_chat(ref, chats: list[ChatInfo]) -> ChatInfo | None:
    """Resolve a reference for tools: exact match first, then a unique title substring."""
    exact = [c for c in chats if ref_matches(ref, c)]
    if exact:
        return exact[0]
    s = _norm(ref)
    partial = [c for c in chats if s and s in _norm(c.title)]
    return partial[0] if len(partial) == 1 else None


class SyncEngine:
    def __init__(self, cfg: Config, store: Store, source: Source, summarizer: Summarizer | None,
                 sinks: list[Sink], now=lambda: datetime.now(timezone.utc)):
        self.cfg = cfg
        self.store = store
        self.source = source
        self.summarizer = summarizer
        self.sinks = sinks
        self.now = now
        self.owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self._chats_cache: list[ChatInfo] = []

    # ------------------------------------------------------------ chats
    async def all_chats(self, refresh: bool = True) -> list[ChatInfo]:
        if refresh or not self._chats_cache:
            self._chats_cache = await self.source.list_chats()
            self.store.upsert_chats(self._chats_cache)
        return self._chats_cache

    def selected(self, chats: list[ChatInfo]) -> list[ChatInfo]:
        c = self.cfg.chats
        out = [ch for ch in chats
               if (in_list(ch, c.include) or ch.type in c.include_types) and not in_list(ch, c.exclude)]
        return out

    async def resolve(self, ref) -> ChatInfo | None:
        chats = await self.all_chats(refresh=False)
        return match_chat(ref, chats) or match_chat(ref, await self.all_chats(refresh=True))

    def can_send(self, chat: ChatInfo) -> bool:
        return in_list(chat, self.cfg.chats.send_allowlist)

    def can_read(self, chat: ChatInfo) -> bool:
        return self.cfg.chats.read_any_chat or chat in self.selected([chat])

    # -------------------------------------------------------------- run
    async def run(self, trigger: str = "manual", only: list | None = None,
                  phases: tuple[str, ...] = ("ingest", "summarize", "deliver")) -> RunReport:
        report = RunReport(trigger=trigger)
        ttl = self.cfg.sync.lock_ttl_seconds
        if not self.store.acquire_lock(LOCK, self.owner, ttl):
            report.status = "skipped_locked"
            report.errors.append(f"another sync is running: {self.store.lock_holder(LOCK)}")
            log.info("sync skipped: lock held by another run")
            return report
        report.run_id, report.started_at = self.store.start_run(trigger)
        log.info("run %s started (%s)", report.run_id, trigger)
        try:
            if "ingest" in phases:
                await self._ingest(report, only)
            if "summarize" in phases:
                await self._summarize(report)
                if self.cfg.weekly.enabled:
                    await self._weekly(report)
            if "deliver" in phases:
                await self._deliver(report)
            if report.errors:
                report.status = "partial"
        except Exception as e:  # unexpected: record, never leave the lock behind
            report.status = "failed"
            report.errors.append(f"{type(e).__name__}: {e}")
            log.exception("run %s failed", report.run_id)
        finally:
            report.finished_at = self.store.finish_run(report.run_id, report.status, report.as_dict())
            self.store.release_lock(LOCK, self.owner)
        log.info("run %s %s: %s | summaries %s | deliveries %s", report.run_id, report.status,
                 report.totals(), report.summaries, report.deliveries)
        return report

    # ------------------------------------------------------------ ingest
    async def _ingest(self, report: RunReport, only: list | None) -> None:
        chats = self.selected(await self.all_chats())
        if only:
            wanted = {c.chat_id for r in only if (c := match_chat(r, chats))}
            chats = [c for c in chats if c.chat_id in wanted]
        if not chats:
            report.errors.append("no chats selected: add some to chats.include in config.yaml")
        for chat in chats:
            stats = {"title": chat.title, "fetched": 0, "inserted": 0, "updated": 0, "duplicates": 0, "batches": 0}
            report.chats[str(chat.chat_id)] = stats
            try:
                await self._ingest_chat(chat, stats)
            except Exception as e:
                # Committed batches stay; the cursor points right after them.
                stats["error"] = f"{type(e).__name__}: {e}"
                report.errors.append(f"chat {chat.chat_id}: {type(e).__name__}: {e}")
                log.warning("ingest failed for chat %s after %s batches: %s", chat.chat_id, stats["batches"],
                            type(e).__name__)
            self.store.refresh_lock(LOCK, self.owner, self.cfg.sync.lock_ttl_seconds)

    def _add(self, stats: dict, res: dict, fetched: int) -> None:
        stats["fetched"] += fetched
        for k, v in res.items():
            if k in stats:  # "skipped" only matters for the edit re-check
                stats[k] += v

    async def _ingest_chat(self, chat: ChatInfo, stats: dict) -> None:
        cfg = self.cfg.sync
        cursor = self.store.get_cursor(chat.chat_id)
        since = None if cursor else self.now() - timedelta(days=cfg.backfill_days)
        while True:
            batch = await self.source.fetch_after(chat.chat_id, cursor, since, cfg.batch_size)
            batch = [m for m in batch if m.msg_id > cursor]  # defensive: never trust the source's filter
            if not batch:
                break
            flags = [is_noise(m, self.cfg.noise) for m in batch]
            self._add(stats, self.store.ingest(chat.chat_id, batch, flags, advance_cursor=True), len(batch))
            stats["batches"] += 1
            cursor = max(m.msg_id for m in batch)
            if len(batch) < cfg.batch_size:
                break
        # Edits: re-read the newest N messages; only ones we already store can change, and only a
        # changed text counts. insert_new=False: an older message the sync never took in (before
        # backfill_days) is skipped, so a rerun never pulls old history or calls the LLM for it.
        if cfg.edit_window and cursor:
            recent = [m for m in await self.source.fetch_recent(chat.chat_id, cfg.edit_window)
                      if m.msg_id <= cursor]
            if recent:
                res = self.store.ingest(chat.chat_id, recent, [is_noise(m, self.cfg.noise) for m in recent],
                                        advance_cursor=False, insert_new=False)
                stats["updated"] += res["updated"]

    # --------------------------------------------------------- summarize
    async def _summarize(self, report: RunReport) -> None:
        s = report.summaries
        today = self.store.local_day(self.now())
        for chat_id, day, mark in self.store.dirty_days():
            if day == today and not self.cfg.sync.summarize_open_day:
                s["deferred_open_day"] += 1
                continue
            msgs, noise = self.store.day_messages(chat_id, day)
            chat = self.store.get_chat(chat_id) or ChatInfo(chat_id, str(chat_id), "unknown")
            if not msgs:
                self.store.clear_dirty(chat_id, day, mark)
                s["noise_only"] += 1
                continue
            if self.summarizer is None:
                report.errors.append("summarizer not configured")
                return
            h = self.summarizer.input_hash(msgs)
            if self.store.get_summary_hash(chat_id, day) == h:
                self.store.clear_dirty(chat_id, day, mark)  # e.g. a noise-only edit: nothing to redo
                s["unchanged"] += 1
                continue
            calls_before = self.summarizer.calls
            try:
                data, meta = await asyncio.to_thread(self.summarizer.summarize_day, chat, day, msgs)
            except SummaryError as e:
                s["failed"] += 1
                report.errors.append(f"summary {chat_id} {day}: {e}")  # stays dirty -> retried next run
                continue
            finally:
                s["llm_calls"] += self.summarizer.calls - calls_before
            rec = SummaryRecord(chat_id, chat.title, chat.type, day, data, len(msgs), noise,
                                self.cfg.llm.model, h)
            self.store.save_summary(rec, mark)
            s["summarized"] += 1
            self.store.refresh_lock(LOCK, self.owner, self.cfg.sync.lock_ttl_seconds)

    # ------------------------------------------------------------ weekly
    async def _weekly(self, report: RunReport) -> None:
        """Weekly digests from daily summaries; rebuilt only when a day of that week changed."""
        if self.summarizer is None or not self.summarizer.week_template:
            return
        this_week = week_start(self.store.local_day(self.now()))
        for (chat_id, week), _hashes in self.store.week_inputs().items():
            if week == this_week and not self.cfg.weekly.include_current_week:
                continue
            end = (datetime.fromisoformat(week) + timedelta(days=6)).date().isoformat()
            days = [r for r in self.store.summaries(chat_id, week, end, limit=7) if not r.data.get("noise_only")]
            if not days:
                continue
            h = self.summarizer.week_hash(days)
            if self.store.get_weekly_hash(chat_id, week) == h:
                continue
            chat = self.store.get_chat(chat_id) or ChatInfo(chat_id, str(chat_id), "unknown")
            calls_before = self.summarizer.calls
            try:
                data = await asyncio.to_thread(self.summarizer.summarize_week, chat, week, days)
            except SummaryError as e:
                report.errors.append(f"weekly {chat_id} {week}: {e}")
                continue
            finally:
                report.summaries["llm_calls"] += self.summarizer.calls - calls_before
            self.store.save_weekly(SummaryRecord(chat_id, chat.title, chat.type, week, data, len(days), 0,
                                                 self.cfg.llm.model, h, kind="week"))
            report.summaries["weekly"] += 1

    # ----------------------------------------------------------- deliver
    async def _deliver(self, report: RunReport) -> None:
        for sink in self.sinks:
            d = report.deliveries.setdefault(sink.name, {"created_or_updated": 0, "failed": 0})
            pending = self.store.pending_deliveries(sink.name) + self.store.pending_week_deliveries(sink.name)
            for rec, ext in pending:
                if rec.kind == "day" and rec.data.get("noise_only"):
                    # Nothing worth reading that day: no page/file. One made earlier (before the day
                    # turned out to be noise) is taken down; the delivery is recorded so it isn't retried.
                    try:
                        if ext:
                            await asyncio.to_thread(sink.remove, ext)
                    except Exception as e:
                        d["failed"] += 1
                        report.errors.append(f"{sink.name} {rec.key}: {type(e).__name__}: {e}")
                        continue
                    self.store.save_delivery(sink.name, rec, "")
                    d["skipped_noise"] = d.get("skipped_noise", 0) + 1
                    continue
                try:
                    new_id = await asyncio.to_thread(sink.upsert, rec, ext)
                except Exception as e:
                    d["failed"] += 1
                    report.errors.append(f"{sink.name} {rec.key}: {type(e).__name__}: {e}")
                    continue  # stays pending -> retried next run
                self.store.save_delivery(sink.name, rec, new_id)
                d["created_or_updated"] += 1
            # Overview / dashboard: rewritten only when its content actually changed.
            try:
                changed = await asyncio.to_thread(sink.finalize, self.store, self.store.local_day(self.now()))
                d["overview"] = "updated" if changed else "unchanged"
            except Exception as e:
                report.errors.append(f"{sink.name} overview: {type(e).__name__}: {e}")
            self.store.refresh_lock(LOCK, self.owner, self.cfg.sync.lock_ttl_seconds)
