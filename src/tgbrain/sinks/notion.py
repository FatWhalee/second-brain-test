"""Notion database sink: one page per (chat, day), found by the "Key" property.

Idempotency without duplicates even if the process dies between "page created" and
"page id saved locally": before creating, the sink queries the database for the Key.
If duplicates exist anyway (e.g. someone duplicated a page by hand) the extra pages are
archived (Notion trash, restorable), not deleted.

Uses the Notion REST API directly via httpx with a pinned API version, to stay
independent of SDK changes. Rate limit (~3 req/s) and 5xx are retried with backoff.
"""

from __future__ import annotations

import logging
import time

import httpx

from ..models import SummaryRecord
from .base import Sink, render_lines

log = logging.getLogger(__name__)

API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
TEXT_LIMIT = 1900  # Notion allows 2000 chars per rich_text item

DB_PROPERTIES = {
    "Name": {"title": {}},
    "Key": {"rich_text": {}},
    "Chat": {"select": {}},
    "Type": {"select": {}},
    "Date": {"date": {}},
    "Headline": {"rich_text": {}},
    "Importance": {"select": {"options": [
        {"name": "high", "color": "red"}, {"name": "medium", "color": "yellow"}, {"name": "low", "color": "gray"}]}},
    "Topics": {"multi_select": {}},
    "Messages": {"number": {}},
    "Tasks": {"number": {}},
    "Decisions": {"number": {}},
}


def _rt(text: str) -> list[dict]:
    text = text or ""
    return [{"type": "text", "text": {"content": text[i:i + TEXT_LIMIT]}}
            for i in range(0, max(len(text), 1), TEXT_LIMIT)] if text else []


def _option(name: str) -> str:
    return (name or "-").replace(",", " ")[:100]  # select options cannot contain commas


class NotionError(RuntimeError):
    pass


class NotionSink(Sink):
    name = "notion"

    def __init__(self, token: str, database_id: str, client: httpx.Client | None = None, sleep=time.sleep):
        self.database_id = database_id.replace("-", "")
        self.http = client or httpx.Client(timeout=30)
        self._headers = {"Authorization": f"Bearer {token}", "Notion-Version": NOTION_VERSION,
                         "Content-Type": "application/json"}
        self._sleep = sleep

    # --------------------------------------------------------------- http
    def _req(self, method: str, path: str, json: dict | None = None) -> dict:
        for attempt in range(6):
            r = self.http.request(method, f"{API}{path}", headers=self._headers, json=json)
            if r.status_code == 429 or r.status_code >= 500:
                wait = float(r.headers.get("Retry-After", 2 ** attempt))
                log.warning("Notion %s, retrying in %.0fs", r.status_code, wait)
                self._sleep(min(wait, 30))
                continue
            if r.status_code >= 400:
                # Notion error bodies contain only codes/messages, no secrets
                raise NotionError(f"Notion {method} {path.split('/')[1]} -> {r.status_code}: "
                                  f"{r.json().get('message', '') if r.content else ''}")
            return r.json() if r.content else {}
        raise NotionError("Notion API keeps failing (rate limit / server errors)")

    # ------------------------------------------------------------- setup
    def create_database(self, parent_page_id: str, title: str = "Telegram daily summaries") -> str:
        body = {"parent": {"type": "page_id", "page_id": parent_page_id},
                "title": _rt(title), "properties": DB_PROPERTIES}
        return self._req("POST", "/databases", body)["id"]

    # ---------------------------------------------------------- mapping
    def _properties(self, rec: SummaryRecord) -> dict:
        d = rec.data
        return {
            "Name": {"title": _rt(f"{rec.chat_title} — {rec.day}")},
            "Key": {"rich_text": _rt(rec.key)},
            "Chat": {"select": {"name": _option(rec.chat_title)}},
            "Type": {"select": {"name": _option(rec.chat_type)}},
            "Date": {"date": {"start": rec.day}},
            "Headline": {"rich_text": _rt(d.get("headline", ""))},
            "Importance": {"select": {"name": d.get("importance", "low")}},
            "Topics": {"multi_select": [{"name": _option(t)} for t in d.get("topics", [])[:10]]},
            "Messages": {"number": rec.msg_count},
            "Tasks": {"number": len(d.get("action_items", []))},
            "Decisions": {"number": len(d.get("decisions", []))},
        }

    def _blocks(self, rec: SummaryRecord) -> list[dict]:
        blocks = []
        for style, text in render_lines(rec, self.language):
            if style == "h":
                blocks.append({"type": "heading_3", "heading_3": {"rich_text": _rt(text)}})
            elif style == "p":
                blocks.append({"type": "paragraph", "paragraph": {"rich_text": _rt(text)}})
            elif style == "bullet":
                blocks.append({"type": "bulleted_list_item", "bulleted_list_item": {"rich_text": _rt(text)}})
            elif style == "todo":
                blocks.append({"type": "to_do", "to_do": {"rich_text": _rt(text), "checked": False}})
            elif style == "note":
                blocks.append({"type": "paragraph", "paragraph": {"rich_text": [
                    {"type": "text", "text": {"content": text[:TEXT_LIMIT]}, "annotations": {"italic": True, "color": "gray"}}]}})
        return [{"object": "block", **b} for b in blocks][:100]

    # ----------------------------------------------------------- lookup
    def find_by_key(self, key: str) -> list[str]:
        body = {"filter": {"property": "Key", "rich_text": {"equals": key}}, "page_size": 100}
        res = self._req("POST", f"/databases/{self.database_id}/query", body)
        return [p["id"] for p in res.get("results", []) if not p.get("archived")]

    def _replace_children(self, page_id: str, blocks: list[dict]) -> None:
        cursor = None
        old = []
        while True:
            q = f"/blocks/{page_id}/children?page_size=100" + (f"&start_cursor={cursor}" if cursor else "")
            res = self._req("GET", q)
            old += [b["id"] for b in res.get("results", [])]
            if not res.get("has_more"):
                break
            cursor = res.get("next_cursor")
        for bid in old:
            self._req("DELETE", f"/blocks/{bid}")
        if blocks:
            self._req("PATCH", f"/blocks/{page_id}/children", {"children": blocks})

    # ----------------------------------------------------------- upsert
    def upsert(self, rec: SummaryRecord, external_id: str | None) -> str:
        page_id = None
        if external_id:
            try:
                page = self._req("GET", f"/pages/{external_id}")
                page_id = None if page.get("archived") else external_id
            except NotionError:
                page_id = None  # deleted or no access: fall back to lookup by Key
        if page_id is None:
            found = self.find_by_key(rec.key)
            if found:
                page_id = found[0]
                for extra in found[1:]:  # self-heal duplicates made outside this tool
                    self._req("PATCH", f"/pages/{extra}", {"archived": True})
                    log.warning("Archived duplicate Notion page for %s", rec.key)
        if page_id is None:
            body = {"parent": {"database_id": self.database_id},
                    "properties": self._properties(rec), "children": self._blocks(rec)}
            return self._req("POST", "/pages", body)["id"]
        self._req("PATCH", f"/pages/{page_id}", {"properties": self._properties(rec)})
        self._replace_children(page_id, self._blocks(rec))
        return page_id

    def count_by_key(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        cursor = None
        while True:
            body = {"page_size": 100, **({"start_cursor": cursor} if cursor else {})}
            res = self._req("POST", f"/databases/{self.database_id}/query", body)
            for p in res.get("results", []):
                rt = p["properties"].get("Key", {}).get("rich_text", [])
                key = "".join(x.get("plain_text", x.get("text", {}).get("content", "")) for x in rt)
                counts[key] = counts.get(key, 0) + 1
            if not res.get("has_more"):
                return counts
            cursor = res.get("next_cursor")
