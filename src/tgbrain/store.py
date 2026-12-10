"""SQLite state: raw messages, per-chat cursors, dirty days, summaries, deliveries, runs, lock.

Every guarantee of the sync core lives here, as database constraints and transactions:

* (chat_id, msg_id) is the primary key -> a message can never be stored twice.
* Messages of a batch, the "dirty day" marks and the cursor move are one transaction ->
  a crash leaves either the whole batch or nothing; the cursor never runs ahead of data.
* The cursor only moves forward (MAX) -> replays of old batches cannot rewind it.
* A summary is keyed by (chat_id, day) and upserted -> reruns overwrite, never duplicate.
* A delivery remembers which summary version (input_hash) each sink has -> each sink
  gets each version once; a failed push is retried on the next run.
* A lease lock with TTL -> two runs never overlap; a crashed run's lock expires.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .models import ChatInfo, Message, StoredMessage, SummaryRecord

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS chats(
    chat_id INTEGER PRIMARY KEY, title TEXT, type TEXT, username TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS messages(
    chat_id INTEGER NOT NULL, msg_id INTEGER NOT NULL,
    ts_utc TEXT NOT NULL, day TEXT NOT NULL,
    sender_id INTEGER, sender_name TEXT, text TEXT, kind TEXT,
    is_noise INTEGER NOT NULL DEFAULT 0, reply_to INTEGER, edit_ts TEXT,
    content_hash TEXT NOT NULL,
    PRIMARY KEY(chat_id, msg_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_messages_day ON messages(chat_id, day);
CREATE TABLE IF NOT EXISTS cursors(
    chat_id INTEGER PRIMARY KEY, last_msg_id INTEGER NOT NULL, updated_at TEXT);
CREATE TABLE IF NOT EXISTS dirty_days(
    chat_id INTEGER NOT NULL, day TEXT NOT NULL, mark INTEGER NOT NULL,
    PRIMARY KEY(chat_id, day));
CREATE TABLE IF NOT EXISTS summaries(
    chat_id INTEGER NOT NULL, day TEXT NOT NULL, input_hash TEXT NOT NULL,
    model TEXT, data_json TEXT NOT NULL, msg_count INTEGER, noise_count INTEGER,
    updated_at TEXT, PRIMARY KEY(chat_id, day));
CREATE TABLE IF NOT EXISTS deliveries(
    sink TEXT NOT NULL, chat_id INTEGER NOT NULL, day TEXT NOT NULL,
    input_hash TEXT NOT NULL, external_id TEXT, delivered_at TEXT,
    PRIMARY KEY(sink, chat_id, day));
CREATE TABLE IF NOT EXISTS runs(
    id INTEGER PRIMARY KEY AUTOINCREMENT, trigger TEXT, status TEXT,
    started_at TEXT, finished_at TEXT, report_json TEXT);
CREATE TABLE IF NOT EXISTS locks(
    name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS weekly(
    chat_id INTEGER NOT NULL, week TEXT NOT NULL, input_hash TEXT NOT NULL,
    model TEXT, data_json TEXT NOT NULL, days INTEGER, updated_at TEXT,
    PRIMARY KEY(chat_id, week));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


def week_start(day: str) -> str:
    """Monday of the ISO week that contains `day` (YYYY-MM-DD)."""
    d = datetime.fromisoformat(day).date()
    return (d - timedelta(days=d.weekday())).isoformat()


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def message_hash(m: Message) -> str:
    return hashlib.sha256(f"{m.kind}\x1f{m.sender_name}\x1f{m.text}".encode()).hexdigest()[:16]


class _Result:
    """Rows fetched while the lock was held, so no cursor is shared between threads."""

    def __init__(self, cur: sqlite3.Cursor):
        self.rowcount = cur.rowcount
        self.lastrowid = cur.lastrowid
        self._rows = cur.fetchall() if cur.description else []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


class _LockedConnection:
    """One sqlite3 connection shared by the event loop and worker threads (asyncio.to_thread).
    Every statement, and every whole transaction (Store.tx), runs under one re-entrant lock."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self.lock = threading.RLock()

    def execute(self, sql: str, params=()) -> _Result:
        with self.lock:
            return _Result(self._conn.execute(sql, params))

    def executemany(self, sql: str, seq) -> _Result:
        with self.lock:
            return _Result(self._conn.executemany(sql, seq))

    def executescript(self, sql: str) -> None:
        with self.lock:
            self._conn.executescript(sql)

    def close(self) -> None:
        with self.lock:
            self._conn.close()


def _summary_text(data: dict) -> str:
    """The words a person reads in a summary (values only, no JSON keys), for search."""
    out: list[str] = []

    def walk(v):
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
    walk(data)
    return "\n".join(out)


class Store:
    def __init__(self, path: str | Path, tz: str = "UTC"):
        self.path = str(path)
        self.tz = ZoneInfo(tz)
        # Autocommit mode; transactions are explicit (see tx()).
        conn = sqlite3.connect(self.path, isolation_level=None, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        self.db = _LockedConnection(conn)
        self.db.executescript(SCHEMA)
        self._mark_seq = time.time_ns()

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def tx(self):
        """BEGIN IMMEDIATE ... COMMIT, ROLLBACK on any exception. The connection lock is held for the
        whole transaction, so a worker thread never runs a statement in the middle of it."""
        with self.db.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            else:
                self.db.execute("COMMIT")

    def local_day(self, ts: datetime) -> str:
        return ts.astimezone(self.tz).date().isoformat()

    def _next_mark(self) -> int:
        self._mark_seq = max(self._mark_seq + 1, time.time_ns())
        return self._mark_seq

    # ---------------------------------------------------------------- chats
    def upsert_chats(self, chats: list[ChatInfo]) -> list[int]:
        """Save chat info. A renamed chat gets its summaries re-delivered (same pages/files, new
        title, no LLM calls): its deliveries are marked stale but keep their external ids."""
        now = utcnow_iso()
        old = {r[0]: r[1] for r in self.db.execute("SELECT chat_id, title FROM chats")}
        renamed = [c.chat_id for c in chats if c.chat_id in old and old[c.chat_id] != c.title]
        with self.tx() as db:
            for chat_id in renamed:
                db.execute("UPDATE deliveries SET input_hash='' WHERE chat_id=?", (chat_id,))
            db.executemany(
                "INSERT INTO chats(chat_id,title,type,username,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, type=excluded.type, "
                "username=excluded.username, updated_at=excluded.updated_at",
                [(c.chat_id, c.title, c.type, c.username, now) for c in chats],
            )
        return renamed

    def get_chat(self, chat_id: int) -> ChatInfo | None:
        r = self.db.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,)).fetchone()
        return ChatInfo(r["chat_id"], r["title"], r["type"], r["username"]) if r else None

    # -------------------------------------------------------------- cursors
    def get_cursor(self, chat_id: int) -> int:
        r = self.db.execute("SELECT last_msg_id FROM cursors WHERE chat_id=?", (chat_id,)).fetchone()
        return int(r[0]) if r else 0

    def cursors(self) -> dict[int, int]:
        return {r[0]: r[1] for r in self.db.execute("SELECT chat_id, last_msg_id FROM cursors")}

    # ------------------------------------------------------------- ingest
    def ingest(self, chat_id: int, msgs: list[Message], noise_flags: list[bool], advance_cursor: bool,
               insert_new: bool = True) -> dict:
        """Store a batch atomically. Returns counts {inserted, updated, duplicates, skipped}.
        insert_new=False (the edit re-check) only updates messages that are already stored: a message
        the sync never took in (for example older than backfill_days) is skipped, never inserted."""
        stats = {"inserted": 0, "updated": 0, "duplicates": 0, "skipped": 0}
        if not msgs:
            return stats
        dirty: set[str] = set()
        with self.tx() as db:
            for m, noise in zip(msgs, noise_flags):
                day = self.local_day(m.date)
                h = message_hash(m)
                row = (
                    chat_id, m.msg_id, m.date.astimezone(timezone.utc).isoformat(timespec="seconds"), day,
                    m.sender_id, m.sender_name, m.text, m.kind, int(noise), m.reply_to,
                    m.edit_date.isoformat(timespec="seconds") if m.edit_date else None, h,
                )
                if not insert_new:
                    known = db.execute("SELECT 1 FROM messages WHERE chat_id=? AND msg_id=?",
                                       (chat_id, m.msg_id)).fetchone()
                    if not known:
                        stats["skipped"] += 1
                        continue
                cur = db.execute(
                    "INSERT OR IGNORE INTO messages(chat_id,msg_id,ts_utc,day,sender_id,sender_name,text,kind,"
                    "is_noise,reply_to,edit_ts,content_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", row)
                if cur.rowcount:
                    stats["inserted"] += 1
                    dirty.add(day)
                    continue
                # Already stored: only an edit (different content) changes anything.
                cur = db.execute(
                    "UPDATE messages SET text=?, sender_name=?, kind=?, is_noise=?, edit_ts=?, content_hash=? "
                    "WHERE chat_id=? AND msg_id=? AND content_hash<>?",
                    (m.text, m.sender_name, m.kind, int(noise), row[10], h, chat_id, m.msg_id, h))
                if cur.rowcount:
                    stats["updated"] += 1
                    dirty.add(day)
                else:
                    stats["duplicates"] += 1
            for day in dirty:
                db.execute(
                    "INSERT INTO dirty_days(chat_id,day,mark) VALUES(?,?,?) "
                    "ON CONFLICT(chat_id,day) DO UPDATE SET mark=excluded.mark",
                    (chat_id, day, self._next_mark()))
            if advance_cursor:
                top = max(m.msg_id for m in msgs)
                db.execute(
                    "INSERT INTO cursors(chat_id,last_msg_id,updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(chat_id) DO UPDATE SET last_msg_id=MAX(last_msg_id, excluded.last_msg_id), "
                    "updated_at=excluded.updated_at",
                    (chat_id, top, utcnow_iso()))
        return stats

    # ---------------------------------------------------------- dirty days
    def dirty_days(self) -> list[tuple[int, str, int]]:
        return [(r[0], r[1], r[2]) for r in
                self.db.execute("SELECT chat_id, day, mark FROM dirty_days ORDER BY day, chat_id")]

    def mark_dirty(self, chat_id: int, day: str) -> None:
        with self.tx() as db:
            db.execute(
                "INSERT INTO dirty_days(chat_id,day,mark) VALUES(?,?,?) "
                "ON CONFLICT(chat_id,day) DO UPDATE SET mark=excluded.mark",
                (chat_id, day, self._next_mark()))

    def mark_all_days_dirty(self, chat_id: int | None = None) -> int:
        q = "SELECT DISTINCT chat_id, day FROM messages" + (" WHERE chat_id=?" if chat_id else "")
        rows = self.db.execute(q, (chat_id,) if chat_id else ()).fetchall()
        for r in rows:
            self.mark_dirty(r[0], r[1])
        return len(rows)

    def clear_dirty(self, chat_id: int, day: str, mark: int) -> None:
        """Clear only if nobody re-marked the day meanwhile (compare-and-delete)."""
        self.db.execute("DELETE FROM dirty_days WHERE chat_id=? AND day=? AND mark=?", (chat_id, day, mark))

    def day_messages(self, chat_id: int, day: str) -> tuple[list[StoredMessage], int]:
        rows = self.db.execute(
            "SELECT msg_id, ts_utc, sender_name, text, reply_to, is_noise FROM messages "
            "WHERE chat_id=? AND day=? ORDER BY msg_id", (chat_id, day)).fetchall()
        msgs = [StoredMessage(r[0], r[1], r[2] or "?", r[3] or "", r[4]) for r in rows if not r[5]]
        return msgs, len(rows) - len(msgs)

    # ------------------------------------------------------------ summaries
    def get_summary_hash(self, chat_id: int, day: str) -> str | None:
        r = self.db.execute("SELECT input_hash FROM summaries WHERE chat_id=? AND day=?", (chat_id, day)).fetchone()
        return r[0] if r else None

    def save_summary(self, rec: SummaryRecord, mark: int) -> None:
        """Upsert the summary and clear the dirty mark in one transaction."""
        with self.tx() as db:
            db.execute(
                "INSERT INTO summaries(chat_id,day,input_hash,model,data_json,msg_count,noise_count,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(chat_id,day) DO UPDATE SET input_hash=excluded.input_hash, "
                "model=excluded.model, data_json=excluded.data_json, msg_count=excluded.msg_count, "
                "noise_count=excluded.noise_count, updated_at=excluded.updated_at",
                (rec.chat_id, rec.day, rec.input_hash, rec.model, json.dumps(rec.data, ensure_ascii=False),
                 rec.msg_count, rec.noise_count, utcnow_iso()))
            self.clear_dirty(rec.chat_id, rec.day, mark)

    def _record(self, r) -> SummaryRecord:
        chat = self.get_chat(r["chat_id"]) or ChatInfo(r["chat_id"], str(r["chat_id"]), "unknown")
        return SummaryRecord(
            chat_id=r["chat_id"], chat_title=chat.title, chat_type=chat.type, day=r["day"],
            data=json.loads(r["data_json"]), msg_count=r["msg_count"], noise_count=r["noise_count"],
            model=r["model"], input_hash=r["input_hash"], updated_at=r["updated_at"])

    def summaries(self, chat_id: int | None = None, date_from: str | None = None,
                  date_to: str | None = None, query: str | None = None, limit: int = 50) -> list[SummaryRecord]:
        q, args = "SELECT s.* FROM summaries s LEFT JOIN chats c ON c.chat_id=s.chat_id WHERE 1=1", []
        if chat_id is not None:
            q += " AND s.chat_id=?"; args.append(chat_id)
        if date_from:
            q += " AND s.day>=?"; args.append(date_from)
        if date_to:
            q += " AND s.day<=?"; args.append(date_to)
        if not query:
            q += " ORDER BY s.day DESC, s.chat_id LIMIT ?"; args.append(limit)
            return [self._record(r) for r in self.db.execute(q, args)]
        # Search the summary text itself (not JSON keys), case-insensitive in any alphabet.
        needle = query.casefold()
        out = []
        for r in self.db.execute(q + " ORDER BY s.day DESC, s.chat_id", args):
            rec = self._record(r)
            if needle in (_summary_text(rec.data) + "\n" + rec.chat_title).casefold():
                out.append(rec)
                if len(out) >= limit:
                    break
        return out

    # ----------------------------------------------------------- deliveries
    def pending_deliveries(self, sink: str) -> list[tuple[SummaryRecord, str | None]]:
        rows = self.db.execute(
            "SELECT s.*, d.external_id AS ext FROM summaries s LEFT JOIN deliveries d "
            "ON d.sink=? AND d.chat_id=s.chat_id AND d.day=s.day "
            "WHERE d.input_hash IS NULL OR d.input_hash<>s.input_hash ORDER BY s.day, s.chat_id", (sink,)).fetchall()
        return [(self._record(r), r["ext"]) for r in rows]

    def pending_week_deliveries(self, sink: str) -> list[tuple[SummaryRecord, str | None]]:
        rows = self.db.execute(
            "SELECT w.*, d.external_id AS ext FROM weekly w LEFT JOIN deliveries d "
            "ON d.sink=? AND d.chat_id=w.chat_id AND d.day='week:'||w.week "
            "WHERE d.input_hash IS NULL OR d.input_hash<>w.input_hash ORDER BY w.week, w.chat_id", (sink,)).fetchall()
        return [(self._week_record(r), r["ext"]) for r in rows]

    def save_delivery(self, sink: str, rec: SummaryRecord, external_id: str) -> None:
        with self.tx() as db:
            db.execute(
                "INSERT INTO deliveries(sink,chat_id,day,input_hash,external_id,delivered_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(sink,chat_id,day) DO UPDATE SET input_hash=excluded.input_hash, "
                "external_id=excluded.external_id, delivered_at=excluded.delivered_at",
                (sink, rec.chat_id, rec.delivery_day, rec.input_hash, external_id, utcnow_iso()))

    def external_id(self, sink: str, chat_id: int, delivery_day: str) -> str | None:
        r = self.db.execute("SELECT external_id FROM deliveries WHERE sink=? AND chat_id=? AND day=?",
                            (sink, chat_id, delivery_day)).fetchone()
        return r[0] if r else None

    def reset_deliveries(self, sink: str | None = None) -> int:
        """Forget what sinks received: the next sync re-pushes everything (no LLM calls)."""
        cur = self.db.execute("DELETE FROM deliveries" + (" WHERE sink=?" if sink else ""), (sink,) if sink else ())
        return cur.rowcount

    # --------------------------------------------------------------- weekly
    def week_inputs(self) -> dict[tuple[int, str], list[str]]:
        """(chat_id, monday) -> input hashes of that week's daily summaries."""
        out: dict[tuple[int, str], list[str]] = {}
        for r in self.db.execute("SELECT chat_id, day, input_hash FROM summaries ORDER BY day"):
            out.setdefault((r[0], week_start(r[1])), []).append(r[2])
        return out

    def get_weekly_hash(self, chat_id: int, week: str) -> str | None:
        r = self.db.execute("SELECT input_hash FROM weekly WHERE chat_id=? AND week=?", (chat_id, week)).fetchone()
        return r[0] if r else None

    def save_weekly(self, rec: SummaryRecord) -> None:
        with self.tx() as db:
            db.execute(
                "INSERT INTO weekly(chat_id,week,input_hash,model,data_json,days,updated_at) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(chat_id,week) DO UPDATE SET input_hash=excluded.input_hash, model=excluded.model, "
                "data_json=excluded.data_json, days=excluded.days, updated_at=excluded.updated_at",
                (rec.chat_id, rec.day, rec.input_hash, rec.model, json.dumps(rec.data, ensure_ascii=False),
                 rec.msg_count, utcnow_iso()))

    def _week_record(self, r) -> SummaryRecord:
        chat = self.get_chat(r["chat_id"]) or ChatInfo(r["chat_id"], str(r["chat_id"]), "unknown")
        return SummaryRecord(
            chat_id=r["chat_id"], chat_title=chat.title, chat_type=chat.type, day=r["week"],
            data=json.loads(r["data_json"]), msg_count=r["days"], noise_count=0, model=r["model"],
            input_hash=r["input_hash"], updated_at=r["updated_at"], kind="week")

    def weekly(self, chat_id: int | None = None, limit: int = 20) -> list[SummaryRecord]:
        q, args = "SELECT * FROM weekly", []
        if chat_id is not None:
            q += " WHERE chat_id=?"; args.append(chat_id)
        q += " ORDER BY week DESC, chat_id LIMIT ?"; args.append(limit)
        return [self._week_record(r) for r in self.db.execute(q, args)]

    # ----------------------------------------------------------------- meta
    def meta_get(self, key: str) -> str | None:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    def meta_set(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value))

    # ----------------------------------------------------------------- runs
    def start_run(self, trigger: str) -> tuple[int, str]:
        now = utcnow_iso()
        with self.tx() as db:
            cur = db.execute("INSERT INTO runs(trigger,status,started_at) VALUES(?,?,?)", (trigger, "running", now))
        return cur.lastrowid, now

    def finish_run(self, run_id: int, status: str, report: dict) -> str:
        now = utcnow_iso()
        with self.tx() as db:
            db.execute("UPDATE runs SET status=?, finished_at=?, report_json=? WHERE id=?",
                       (status, now, json.dumps(report, ensure_ascii=False), run_id))
        return now

    def recent_runs(self, limit: int = 5) -> list[dict]:
        out = []
        for r in self.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)):
            rep = json.loads(r["report_json"]) if r["report_json"] else {}
            out.append({"run_id": r["id"], "trigger": r["trigger"], "status": r["status"],
                        "started_at": r["started_at"], "finished_at": r["finished_at"],
                        "totals": rep.get("totals"), "summaries": rep.get("summaries"),
                        "errors": rep.get("errors")})
        return out

    # ----------------------------------------------------------------- lock
    def acquire_lock(self, name: str, owner: str, ttl: float) -> bool:
        now = time.time()
        with self.tx() as db:
            r = db.execute("SELECT owner, expires_at FROM locks WHERE name=?", (name,)).fetchone()
            if r and r["owner"] != owner and r["expires_at"] > now:
                return False
            db.execute("INSERT OR REPLACE INTO locks(name,owner,expires_at) VALUES(?,?,?)", (name, owner, now + ttl))
        return True

    def refresh_lock(self, name: str, owner: str, ttl: float) -> None:
        self.db.execute("UPDATE locks SET expires_at=? WHERE name=? AND owner=?", (time.time() + ttl, name, owner))

    def release_lock(self, name: str, owner: str) -> None:
        self.db.execute("DELETE FROM locks WHERE name=? AND owner=?", (name, owner))

    def lock_holder(self, name: str) -> dict | None:
        r = self.db.execute("SELECT owner, expires_at FROM locks WHERE name=?", (name,)).fetchone()
        if not r or r["expires_at"] < time.time():
            return None
        return {"owner": r["owner"], "expires_in_s": round(r["expires_at"] - time.time())}

    # ---------------------------------------------------------------- stats
    def counts(self) -> dict:
        one = lambda q: self.db.execute(q).fetchone()[0]  # noqa: E731
        return {
            "messages": one("SELECT COUNT(*) FROM messages"),
            "noise_messages": one("SELECT COUNT(*) FROM messages WHERE is_noise=1"),
            "summaries": one("SELECT COUNT(*) FROM summaries"),
            "weekly_summaries": one("SELECT COUNT(*) FROM weekly"),
            "pending_days": one("SELECT COUNT(*) FROM dirty_days"),
            "deliveries": one("SELECT COUNT(*) FROM deliveries"),
        }

    def duplicate_report(self) -> dict:
        """Independent checks that no duplicates exist (used by `tgbrain verify`)."""
        one = lambda q: self.db.execute(q).fetchone()[0]  # noqa: E731
        return {
            "duplicate_messages": one("SELECT COUNT(*) FROM (SELECT chat_id,msg_id FROM messages "
                                      "GROUP BY chat_id,msg_id HAVING COUNT(*)>1)"),
            "duplicate_summaries": one("SELECT COUNT(*) FROM (SELECT chat_id,day FROM summaries "
                                       "GROUP BY chat_id,day HAVING COUNT(*)>1)"),
            "duplicate_deliveries": one("SELECT COUNT(*) FROM (SELECT sink,chat_id,day FROM deliveries "
                                        "GROUP BY sink,chat_id,day HAVING COUNT(*)>1)"),
            "messages_above_cursor": one("SELECT COUNT(*) FROM messages m JOIN cursors c USING(chat_id) "
                                         "WHERE m.msg_id>c.last_msg_id"),
        }
