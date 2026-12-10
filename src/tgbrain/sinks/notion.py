"""Notion sink: a small "second brain" workspace under one parent page.

Layout (created/upgraded by `tgbrain notion-setup`, ids kept in data/notion.json):

    Second brain (parent page)
    ├── 🧠 Overview callout   what's new, open tasks, recent decisions, weekly links (auto-rebuilt)
    ├── 📅 Daily summaries    one row per chat-day; title = the day's headline
    ├── ✅ Tasks              one row per task, checkbox "Done", owner, due date, link to its day
    └── 🗓 Weekly digests     one row per chat-week

Idempotency without duplicates even if the process dies between "page created" and
"page id saved locally": before creating, the sink looks the page up by its "Key"
property. Extra pages with the same Key (e.g. duplicated by hand) are archived (Notion
trash, restorable), not deleted. Tasks keep the user's "Done" checkbox across re-summaries:
re-generated tasks are matched to existing ones by text similarity.

Uses the Notion REST API directly via httpx with a pinned API version, to stay
independent of SDK changes. Rate limit (~3 req/s) and 5xx are retried with backoff.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import re
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

from ..models import SummaryRecord
from .base import IMPORTANCE_ICON, Sink, labels, task_line

log = logging.getLogger(__name__)

API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
TEXT_LIMIT = 1900  # Notion allows 2000 chars per rich_text item
OVERVIEW_ICON = "🧠"
TASK_MATCH = 0.6   # similarity above which a regenerated task is "the same task"

IMPORTANCE_OPTIONS = {"options": [
    {"name": "high", "color": "red"}, {"name": "medium", "color": "yellow"}, {"name": "low", "color": "gray"}]}

DAYS_PROPS = {
    "Headline": {"title": {}},
    "Date": {"date": {}},
    "Chat": {"select": {}},
    "Importance": {"select": IMPORTANCE_OPTIONS},
    "Topics": {"multi_select": {}},
    "Key": {"rich_text": {}},
}
WEEKS_PROPS = {
    "Headline": {"title": {}},
    "Week": {"date": {}},
    "Chat": {"select": {}},
    "Importance": {"select": IMPORTANCE_OPTIONS},
    "Key": {"rich_text": {}},
}
# Columns of the first version (v0.1) that the upgrade removes from the daily database.
LEGACY_DAY_PROPS = ("Type", "Messages", "Tasks", "Decisions")


def tasks_props(days_db: str) -> dict:
    return {
        "Task": {"title": {}},
        "Done": {"checkbox": {}},
        "Owner": {"rich_text": {}},
        "Due": {"date": {}},
        "Chat": {"select": {}},
        "Day": {"relation": {"database_id": days_db, "type": "dual_property", "dual_property": {}}},
        "Key": {"rich_text": {}},
    }


# Notion's free "Projects & Tasks" template (notion.com/templates/notion-projects-and-tasks):
# tasks go to its Tasks database, every Telegram chat becomes a row in its Projects database.
# Its "Assignee" is a Notion person, so Telegram names go to an added "Owner (Telegram)" column.
TEMPLATE_TASK_COLUMNS = {"Owner (Telegram)": {"rich_text": {}}, "Key": {"rich_text": {}}}
TEMPLATE_PROJECT_COLUMNS = {"Telegram chat": {"rich_text": {}}}
DONE_STATUSES = {"done", "archived", "complete", "completed", "canceled", "cancelled"}
TASK_STYLE = {
    "simple": {"title": "Task", "owner": "Owner"},
    "template": {"title": "Task name", "owner": "Owner (Telegram)"},
}
PRIORITY = {"high": "High", "medium": "Medium", "low": "Low"}

PAGE_GUIDE = ("Start with the Overview below: what's new, open tasks and recent decisions. "
              "It updates itself after every sync.")
HINT_DAYS = "📅 One row = one chat on one day. Click a row's title to read that day's summary."
HINT_WEEKS = "🗓 One row = one chat for one week: key decisions, progress, what is still open."
HINT_TASKS = "✅ All tasks from the chats. Open it for a board: drag a task to In Progress or Done."


# ------------------------------------------------------------------ helpers
def _rt(text: str, **annotations) -> list[dict]:
    text = text or ""
    items = [{"type": "text", "text": {"content": text[i:i + TEXT_LIMIT]}}
             for i in range(0, len(text), TEXT_LIMIT)]
    if annotations:
        for it in items:
            it["annotations"] = annotations
    return items


def _mention(page_id: str) -> dict:
    return {"type": "mention", "mention": {"type": "page", "page": {"id": page_id}}}


def _plain(rich: list[dict]) -> str:
    return "".join(x.get("plain_text") or x.get("text", {}).get("content", "") for x in rich or [])


def _nid(x: str | None) -> str:
    return (x or "").replace("-", "")


def _plain_title(block: dict) -> str:
    return (block.get(block.get("type", ""), {}) or {}).get("title", "")


def _option(name: str) -> str:
    return (name or "-").replace(",", " ")[:100]  # select options cannot contain commas


def _block(kind: str, text: str = "", rich: list | None = None, **extra) -> dict:
    return {"object": "block", "type": kind, kind: {"rich_text": rich if rich is not None else _rt(text), **extra}}


def _iso_date(s: str) -> str | None:
    s = (s or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        try:
            return date.fromisoformat(s).isoformat()
        except ValueError:
            return None
    return None


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower()).strip()


class NotionError(RuntimeError):
    pass


@dataclass
class NotionLayout:
    parent_page_id: str | None = None
    days_db: str | None = None
    tasks_db: str | None = None
    weeks_db: str | None = None
    projects_db: str | None = None   # only with the "Projects & Tasks" template
    tasks_page: str | None = None    # the template's page (holds its Tasks and Projects databases)
    tasks_style: str = "simple"      # simple (own Tasks database) | template (Notion "Projects & Tasks")

    @classmethod
    def load(cls, path: Path) -> "NotionLayout | None":
        if not path.exists():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(**{k: v for k, v in raw.items() if k in cls.__dataclass_fields__})

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")


class NotionSink(Sink):
    name = "notion"

    def __init__(self, token: str, layout: NotionLayout, client: httpx.Client | None = None, sleep=time.sleep):
        self.layout = layout
        self.http = client or httpx.Client(timeout=30)
        self._headers = {"Authorization": f"Bearer {token}", "Notion-Version": NOTION_VERSION,
                         "Content-Type": "application/json"}
        self._sleep = sleep

    # --------------------------------------------------------------- http
    def _req(self, method: str, path: str, json: dict | None = None) -> dict:
        for attempt in range(6):
            try:
                r = self.http.request(method, f"{API}{path}", headers=self._headers, json=json)
            except httpx.TransportError as e:  # timeout, dropped connection, DNS...
                log.warning("Notion network error (%s), retrying", type(e).__name__)
                self._sleep(min(2 ** attempt, 30))
                continue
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

    def _query(self, db: str, filter: dict | None = None, sorts: list | None = None, limit: int = 1000) -> list[dict]:
        out, cursor = [], None
        while len(out) < limit:
            body = {"page_size": 100, **({"filter": filter} if filter else {}), **({"sorts": sorts} if sorts else {}),
                    **({"start_cursor": cursor} if cursor else {})}
            res = self._req("POST", f"/databases/{db}/query", body)
            out += [p for p in res.get("results", []) if not p.get("archived")]
            if not res.get("has_more"):
                break
            cursor = res.get("next_cursor")
        return out[:limit]

    def _children(self, block_id: str) -> list[dict]:
        out, cursor = [], None
        while True:
            q = f"/blocks/{block_id}/children?page_size=100" + (f"&start_cursor={cursor}" if cursor else "")
            res = self._req("GET", q)
            out += res.get("results", [])
            if not res.get("has_more"):
                return out
            cursor = res.get("next_cursor")

    def _append(self, block_id: str, blocks: list[dict], after: str | None = None) -> list[dict]:
        created = []
        for i in range(0, len(blocks), 100):
            body = {"children": blocks[i:i + 100], **({"after": after} if after else {})}
            res = self._req("PATCH", f"/blocks/{block_id}/children", body)
            created += res.get("results", [])
            if created:
                after = created[-1]["id"] if after else None
        return created

    def _archive(self, page_id: str) -> None:
        self._req("PATCH", f"/pages/{page_id}", {"archived": True})

    def remove(self, external_id: str) -> None:
        self._archive(external_id)  # to Notion's trash, restorable

    # ------------------------------------------------------------- setup
    def setup(self, parent_page_id: str, layout_path: Path) -> list[str]:
        """Create what is missing and upgrade v0.1 columns. Safe to run again. Returns what it did."""
        done: list[str] = []
        lay = self.layout
        lay.parent_page_id = lay.parent_page_id or parent_page_id
        parent = {"type": "page_id", "page_id": lay.parent_page_id}
        if not lay.days_db:
            # A fresh page: put the overview first so it stays above the tables.
            self._append(lay.parent_page_id, [self._overview_block(labels(self.language), [], updated="")])
            lay.days_db = self._req("POST", "/databases", {
                "parent": parent, "title": _rt("Daily summaries"), "icon": {"type": "emoji", "emoji": "📅"},
                "properties": DAYS_PROPS})["id"]
            done.append("created Daily summaries")
        else:
            done += self._upgrade_days_db()
        if not lay.tasks_db and lay.tasks_style == "simple":
            lay.tasks_db = self._req("POST", "/databases", {
                "parent": parent, "title": _rt("Tasks"), "icon": {"type": "emoji", "emoji": "✅"},
                "properties": tasks_props(lay.days_db)})["id"]
            done.append("created Tasks")
            done += self._name_back_relation()
        if not lay.weeks_db:
            lay.weeks_db = self._req("POST", "/databases", {
                "parent": parent, "title": _rt("Weekly digests"), "icon": {"type": "emoji", "emoji": "🗓"},
                "properties": WEEKS_PROPS})["id"]
            done.append("created Weekly digests")
        done += self.tidy()
        lay.save(layout_path)
        return done

    # --------------------------------------------------------------- tidy
    def tidy(self) -> list[str]:
        """Keep the main page readable for anyone: one sidebar entry, a line on how to read it,
        a one-line hint above each table. Idempotent; never deletes user data."""
        lay, done = self.layout, []
        if not lay.parent_page_id:
            return done
        # Inline databases are part of the page and do not get their own sidebar entries.
        for db in (lay.days_db, lay.weeks_db) + ((lay.tasks_db,) if lay.tasks_style == "simple" else ()):
            if db and not self._req("GET", f"/databases/{db}").get("is_inline"):
                self._req("PATCH", f"/databases/{db}", {"is_inline": True})
                done.append(f"database {db[:8]} shown inside the page (no separate sidebar entry)")
        page = self._children(lay.parent_page_id)
        if page and page[0].get("type") == "paragraph" and not _plain(page[0]["paragraph"].get("rich_text", [])):
            self._req("PATCH", f"/blocks/{page[0]['id']}", {"paragraph": {"rich_text": _rt(PAGE_GUIDE, color="gray")}})
            done.append("added a one-line guide at the top of the page")
        hints = {_nid(lay.days_db): HINT_DAYS, _nid(lay.weeks_db): HINT_WEEKS}
        if lay.tasks_style == "template" and lay.tasks_page:
            hints[_nid(lay.tasks_page)] = HINT_TASKS
        elif lay.tasks_db:
            hints[_nid(lay.tasks_db)] = HINT_TASKS
        page = self._children(lay.parent_page_id)
        for i, b in enumerate(page):
            hint = hints.get(_nid(b["id"]))
            if not hint or i == 0:
                continue
            prev = page[i - 1]
            if prev.get("type") == "paragraph" and _plain(prev["paragraph"].get("rich_text", [])) == hint:
                continue
            self._append(lay.parent_page_id, [_block("paragraph", rich=_rt(hint, color="gray"))], after=prev["id"])
            done.append(f"hint above {b.get('type')}")
        if lay.tasks_page:  # the template's own "Notion Tip" texts: not needed once it holds real tasks
            for b in self._children(lay.tasks_page):
                if b.get("type") in ("paragraph", "bulleted_list_item", "callout", "divider"):
                    self._req("DELETE", f"/blocks/{b['id']}")
                    done.append("removed template tip text")
        return done

    def _upgrade_days_db(self) -> list[str]:
        db = self._req("GET", f"/databases/{self.layout.days_db}")
        props = db.get("properties", {})
        changes: dict = {}
        for name in LEGACY_DAY_PROPS:
            if name in props and props[name].get("type") != "relation":
                changes[name] = None
        if "Headline" in props and props["Headline"].get("type") == "rich_text":
            changes["Headline"] = None
        for name, spec in DAYS_PROPS.items():
            if name not in props and name != "Headline":
                changes[name] = spec
        done = []
        if changes:
            self._req("PATCH", f"/databases/{self.layout.days_db}", {"properties": changes})
            done.append(f"daily summaries: removed/added columns {sorted(changes)}")
        title_name = next((n for n, p in props.items() if p.get("type") == "title"), None)
        if title_name and title_name != "Headline":
            self._req("PATCH", f"/databases/{self.layout.days_db}", {
                "title": _rt("Daily summaries"), "icon": {"type": "emoji", "emoji": "📅"},
                "properties": {title_name: {"name": "Headline"}}})
            done.append(f"daily summaries: title column '{title_name}' renamed to 'Headline'")
        return done

    # ------------------------------------------- "Projects & Tasks" template
    def use_template(self, template_page: str, layout_path: Path, clear_demo: bool = True) -> list[str]:
        """Switch tasks to Notion's "Projects & Tasks" template duplicated under the parent page."""
        lay, done = self.layout, []
        dbs = {_plain_title(b): b["id"] for b in self._children(template_page) if b.get("type") == "child_database"}
        tasks, projects = dbs.get("Tasks"), dbs.get("Projects")
        if not tasks or not projects:
            raise NotionError(f"No 'Tasks' and 'Projects' databases on that page (found: {sorted(dbs)})")
        old_tasks = lay.tasks_db if lay.tasks_style == "simple" else None
        if old_tasks and old_tasks.replace("-", "") != tasks.replace("-", ""):
            # the back-link column of the old Tasks database must go before the new one takes its name
            props = self._req("GET", f"/databases/{lay.days_db}").get("properties", {})
            for name, p in props.items():
                if p.get("type") == "relation" and p["relation"].get("database_id", "").replace("-", "") == \
                        old_tasks.replace("-", ""):
                    self._req("PATCH", f"/databases/{lay.days_db}", {"properties": {name: None}})
            self._req("DELETE", f"/blocks/{old_tasks}")  # to Notion trash: restorable for 30 days
            done.append("old Tasks database moved to Notion trash (restorable)")
        tprops = self._req("GET", f"/databases/{tasks}").get("properties", {})
        add = {k: v for k, v in TEMPLATE_TASK_COLUMNS.items() if k not in tprops}
        if "Day" not in tprops:
            add["Day"] = {"relation": {"database_id": lay.days_db, "type": "dual_property", "dual_property": {}}}
        if add:
            self._req("PATCH", f"/databases/{tasks}", {"properties": add})
            done.append(f"template Tasks: added columns {sorted(add)}")
        pprops = self._req("GET", f"/databases/{projects}").get("properties", {})
        padd = {k: v for k, v in TEMPLATE_PROJECT_COLUMNS.items() if k not in pprops}
        if padd:
            self._req("PATCH", f"/databases/{projects}", {"properties": padd})
            done.append("template Projects: added column 'Telegram chat'")
        if clear_demo:
            n = 0
            for db, col in ((tasks, "Key"), (projects, "Telegram chat")):
                for p in self._query(db):
                    if not _plain(p["properties"].get(col, {}).get("rich_text", [])):
                        self._archive(p["id"]); n += 1
            if n:
                done.append(f"{n} demo rows of the template moved to Notion trash")
        lay.tasks_db, lay.projects_db, lay.tasks_style, lay.tasks_page = tasks, projects, "template", template_page
        done += self.tidy()
        done += self._name_back_relation()
        lay.save(layout_path)
        return done

    def _project_for(self, rec: SummaryRecord) -> str:
        """The chat's row in the template's Projects database (created once, found by chat id)."""
        cache = self.__dict__.setdefault("_projects", {})
        found = cache.get(rec.chat_id)
        if found is None:
            rows = self._query(self.layout.projects_db,
                               {"property": "Telegram chat", "rich_text": {"equals": str(rec.chat_id)}})
            found = rows[0] if rows else None
        if found is None:
            body = {"parent": {"database_id": self.layout.projects_db}, "icon": {"type": "emoji", "emoji": "💬"},
                    "properties": {"Project name": {"title": _rt(rec.chat_title)},
                                   "Status": {"status": {"name": "In Progress"}},
                                   "Telegram chat": {"rich_text": _rt(str(rec.chat_id))}}}
            found = self._req("POST", "/pages", body)
        # Keep the project's dates (first..last summarized day) and its latest headline current.
        pr = found.get("properties", {})
        dates = (pr.get("Dates", {}) or {}).get("date") or {}
        start = min(filter(None, [dates.get("start"), rec.day]))
        end = max(filter(None, [dates.get("end") or dates.get("start"), rec.day]))
        props = {"Dates": {"date": {"start": start, "end": end if end != start else None}},
                 "Project name": {"title": _rt(rec.chat_title)}}  # follows a renamed chat
        if rec.day >= end:
            props["Summary"] = {"rich_text": _rt(f"{rec.day}: {rec.data.get('headline', '')}")}
        found = self._req("PATCH", f"/pages/{found['id']}", {"properties": props})
        cache[rec.chat_id] = found
        return found["id"]

    def _name_back_relation(self) -> list[str]:
        """The Tasks->Day relation creates a back-link column in Daily summaries; call it 'Tasks'."""
        db = self._req("GET", f"/databases/{self.layout.days_db}")
        tasks = self.layout.tasks_db.replace("-", "")
        for name, p in db.get("properties", {}).items():
            if p.get("type") == "relation" and p["relation"].get("database_id", "").replace("-", "") == tasks:
                if name != "Tasks":
                    self._req("PATCH", f"/databases/{self.layout.days_db}", {"properties": {name: {"name": "Tasks"}}})
                return ["daily summaries: added Tasks column (links to tasks)"]
        return []

    # ------------------------------------------------------------ pages
    def _find_by_key(self, db: str, key: str) -> list[str]:
        return [p["id"] for p in self._query(db, {"property": "Key", "rich_text": {"equals": key}})]

    def _upsert_page(self, db: str, key: str, props: dict, blocks: list[dict], icon: str,
                     external_id: str | None) -> str:
        page_id = None
        if external_id:
            try:
                page = self._req("GET", f"/pages/{external_id}")
                page_id = None if page.get("archived") else external_id
            except NotionError:
                page_id = None  # deleted or no access: fall back to lookup by Key
        if page_id is None:
            found = self._find_by_key(db, key)
            if found:
                page_id = found[0]
                for extra in found[1:]:  # self-heal duplicates made outside this tool
                    self._archive(extra)
                    log.warning("Archived duplicate Notion page for %s", key)
        icon_obj = {"type": "emoji", "emoji": icon}
        if page_id is None:
            body = {"parent": {"database_id": db}, "icon": icon_obj, "properties": props, "children": blocks[:100]}
            page_id = self._req("POST", "/pages", body)["id"]
            if len(blocks) > 100:  # Notion takes at most 100 children per request
                self._append(page_id, blocks[100:])
            return page_id
        self._req("PATCH", f"/pages/{page_id}", {"properties": props, "icon": icon_obj})
        for b in self._children(page_id):
            self._req("DELETE", f"/blocks/{b['id']}")
        self._append(page_id, blocks)
        return page_id

    def upsert(self, rec: SummaryRecord, external_id: str | None) -> str:
        icon = IMPORTANCE_ICON.get(rec.data.get("importance", "low"), "⚪")
        if rec.kind == "week":
            if not self.layout.weeks_db:
                return "skipped:no-weeks-db"
            return self._upsert_page(self.layout.weeks_db, rec.key, self._week_props(rec),
                                     self._week_blocks(rec), icon, external_id)
        page_id = self._upsert_page(self.layout.days_db, rec.key, self._day_props(rec),
                                    self._day_blocks(rec), icon, external_id)
        if self.layout.tasks_db:
            self._sync_tasks(rec, page_id)
        return page_id

    # --------------------------------------------------------- day pages
    def _day_props(self, rec: SummaryRecord) -> dict:
        d = rec.data
        return {
            "Headline": {"title": _rt(d.get("headline") or f"{rec.chat_title} — {rec.day}")},
            "Date": {"date": {"start": rec.day}},
            "Chat": {"select": {"name": _option(rec.chat_title)}},
            "Importance": {"select": {"name": d.get("importance", "low")}},
            "Topics": {"multi_select": [{"name": _option(t)} for t in d.get("topics", [])[:10]]},
            "Key": {"rich_text": _rt(rec.key)},
        }

    def _section(self, title: str, items: list[str], kind: str = "bulleted_list_item") -> list[dict]:
        if not items:
            return []
        return [_block("heading_3", title)] + [_block(kind, x) for x in items]

    def _details(self, L: dict, lines: list[str]) -> dict:
        return _block("toggle", L["details"], children=[
            _block("paragraph", rich=_rt(x, italic=True, color="gray")) for x in lines if x])

    def _day_blocks(self, rec: SummaryRecord) -> list[dict]:
        L, d = labels(self.language), rec.data
        icon = IMPORTANCE_ICON.get(d.get("importance", "low"), "⚪")
        blocks = [
            _block("callout", rich=_rt(d.get("headline", ""), bold=True), icon={"type": "emoji", "emoji": icon},
                   color="gray_background"),
            _block("paragraph", rich=_rt(f"{rec.chat_title} · {rec.day}", color="gray")),
            _block("heading_3", L["summary"]),
            _block("paragraph", d.get("summary", "")),
        ]
        blocks += self._section(L["decisions"], d.get("decisions", []))
        tasks = [task_line(t, L) for t in d.get("action_items", [])]
        blocks += self._section(L["tasks"], tasks)
        if tasks and self.layout.tasks_db:
            blocks.append(_block("paragraph", rich=_rt(L["tracked"], italic=True, color="gray")))
        blocks += self._section(L["questions"], d.get("open_questions", []))
        blocks += self._section(L["facts"], d.get("facts_and_links", []))
        blocks.append(self._details(L, [
            L["note"].format(n=rec.msg_count, noise=rec.noise_count, model=rec.model),
            f"{L['topics']}: {', '.join(d.get('topics', []))}" if d.get("topics") else "",
            f"Key: {rec.key}",
        ]))
        return blocks

    # ------------------------------------------------------------- tasks
    def _task_props(self, rec: SummaryRecord, t: dict, day_page: str, new: bool, project: str | None = None) -> dict:
        title = t.get("task", "")
        due = _iso_date(t.get("due_date", ""))
        if not due and t.get("due"):
            title += f" ({t['due']})"
        if self.layout.tasks_style == "template":
            props = {
                "Task name": {"title": _rt(title)},
                "Owner (Telegram)": {"rich_text": _rt(t.get("owner", ""))},
                "Due": {"date": {"start": due} if due else None},
                "Priority": {"select": {"name": PRIORITY.get(rec.data.get("importance", "low"), "Low")}},
                "Tags": {"multi_select": [{"name": _option(x)} for x in rec.data.get("topics", [])[:3]]},
                "Day": {"relation": [{"id": day_page}]},
                "Key": {"rich_text": _rt(rec.key)},
            }
            if project:
                props["Project"] = {"relation": [{"id": project}]}
            if new:  # the board column is the user's: set only on create
                props["Status"] = {"status": {"name": "Not Started"}}
            return props
        props = {
            "Task": {"title": _rt(title)},
            "Owner": {"rich_text": _rt(t.get("owner", ""))},
            "Due": {"date": {"start": due} if due else None},
            "Chat": {"select": {"name": _option(rec.chat_title)}},
            "Day": {"relation": [{"id": day_page}]},
            "Key": {"rich_text": _rt(rec.key)},
        }
        if new:
            props["Done"] = {"checkbox": False}  # never overwrite the user's checkbox on update
        return props

    @staticmethod
    def _is_done(props: dict) -> bool:
        status = ((props.get("Status") or {}).get("status") or {}).get("name", "")
        return bool((props.get("Done") or {}).get("checkbox")) or status.lower() in DONE_STATUSES

    def _sync_tasks(self, rec: SummaryRecord, day_page: str) -> None:
        col = TASK_STYLE[self.layout.tasks_style]["title"]
        project = None
        if self.layout.tasks_style == "template" and self.layout.projects_db and rec.data.get("action_items"):
            project = self._project_for(rec)
        existing = [{"id": p["id"], "title": _norm(_plain(p["properties"].get(col, {}).get("title", []))),
                     "done": self._is_done(p["properties"])}
                    for p in self._query(self.layout.tasks_db, {"property": "Key", "rich_text": {"equals": rec.key}})]
        unmatched = list(existing)
        for t in rec.data.get("action_items", []):
            text = _norm(t.get("task", ""))
            best, score = None, 0.0
            for e in unmatched:
                s = difflib.SequenceMatcher(None, text, e["title"]).ratio()
                if s > score:
                    best, score = e, s
            if best and score >= TASK_MATCH:
                unmatched.remove(best)
                self._req("PATCH", f"/pages/{best['id']}",
                          {"properties": self._task_props(rec, t, day_page, False, project)})
            else:
                self._req("POST", "/pages", {"parent": {"database_id": self.layout.tasks_db},
                                             "properties": self._task_props(rec, t, day_page, True, project)})
        for e in unmatched:
            if not e["done"]:  # a task that disappeared from the summary; done ones stay as history
                self._archive(e["id"])

    # ------------------------------------------------------------- weeks
    def _week_props(self, rec: SummaryRecord) -> dict:
        d = rec.data
        end = (date.fromisoformat(rec.day) + timedelta(days=6)).isoformat()
        return {
            "Headline": {"title": _rt(d.get("headline") or f"{rec.chat_title} — week of {rec.day}")},
            "Week": {"date": {"start": rec.day, "end": end}},
            "Chat": {"select": {"name": _option(rec.chat_title)}},
            "Importance": {"select": {"name": d.get("importance", "low")}},
            "Key": {"rich_text": _rt(rec.key)},
        }

    def _week_blocks(self, rec: SummaryRecord) -> list[dict]:
        L, d = labels(self.language), rec.data
        icon = IMPORTANCE_ICON.get(d.get("importance", "low"), "⚪")
        end = (date.fromisoformat(rec.day) + timedelta(days=6)).isoformat()
        blocks = [
            _block("callout", rich=_rt(d.get("headline", ""), bold=True), icon={"type": "emoji", "emoji": icon},
                   color="gray_background"),
            _block("paragraph", rich=_rt(f"{rec.chat_title} · {rec.day} – {end}", color="gray")),
            _block("heading_3", L["summary"]),
            _block("paragraph", d.get("summary", "")),
        ]
        blocks += self._section(L["key_decisions"], d.get("key_decisions", []))
        blocks += self._section(L["progress"], d.get("progress", []))
        blocks += self._section(L["still_open"], d.get("still_open", []))
        blocks.append(self._details(L, [
            L["week_note"].format(n=rec.msg_count, model=rec.model),
            f"{L['topics']}: {', '.join(d.get('topics', []))}" if d.get("topics") else "",
            f"Key: {rec.key}",
        ]))
        return blocks

    # ---------------------------------------------------------- overview
    def _overview_block(self, L: dict, children: list[dict], updated: str) -> dict:
        title = f"{L['overview']}" + (f" · {L['updated']} {updated}" if updated else "")
        kids = children or [_block("paragraph", rich=_rt(L["nothing"], italic=True, color="gray"))]
        kids = kids + [_block("paragraph", rich=_rt(L["regenerated"], italic=True, color="gray"))]
        return _block("callout", rich=_rt(title, bold=True), icon={"type": "emoji", "emoji": OVERVIEW_ICON},
                      color="blue_background", children=kids)

    def _overview_children(self, store, today: str) -> list[dict]:
        L = labels(self.language)
        since = (date.fromisoformat(today) - timedelta(days=6)).isoformat()
        recent = [r for r in store.summaries(date_from=since, limit=50) if not r.data.get("noise_only")]
        kids: list[dict] = [_block("heading_3", L["whats_new"])]
        items = []
        for r in sorted(recent, key=lambda r: (r.day, {"high": 2, "medium": 1}.get(r.data.get("importance"), 0)),
                        reverse=True)[:15]:
            pid = store.external_id(self.name, r.chat_id, r.day)
            icon = IMPORTANCE_ICON.get(r.data.get("importance", "low"), "⚪")
            rich = [{"type": "text", "text": {"content": f"{icon} {r.day} · {r.chat_title} — "}}]
            rich += [_mention(pid)] if pid and not pid.startswith("skipped") else _rt(r.data.get("headline", ""))
            items.append(_block("bulleted_list_item", rich=rich))
        kids += items or [_block("paragraph", rich=_rt(L["nothing"], italic=True, color="gray"))]

        kids.append(_block("heading_3", L["open_tasks"]))
        tasks = []
        if self.layout.tasks_db:
            if self.layout.tasks_style == "template":
                flt = {"and": [{"property": "Key", "rich_text": {"is_not_empty": True}}] + [
                    {"property": "Status", "status": {"does_not_equal": s}} for s in ("Done", "Archived")]}
            else:
                flt = {"property": "Done", "checkbox": {"equals": False}}
            open_tasks = self._query(self.layout.tasks_db, flt, [{"property": "Due", "direction": "ascending"}],
                                     limit=20)
            for p in open_tasks:
                pr = p["properties"]
                owner = _plain(pr.get(TASK_STYLE[self.layout.tasks_style]["owner"], {}).get("rich_text", []))
                due = (pr.get("Due", {}).get("date") or {}).get("start")
                chat = (pr.get("Chat", {}).get("select") or {}).get("name", "")
                tail = " · ".join(x for x in (owner, due and f"{L['due']} {due}", chat) if x)
                tasks.append(_block("to_do", rich=[_mention(p["id"])] + _rt(f"  {tail}" if tail else ""),
                                    checked=False))
        kids += tasks or [_block("paragraph", rich=_rt(L["nothing"], italic=True, color="gray"))]

        kids.append(_block("heading_3", L["recent_decisions"]))
        decisions = [_block("bulleted_list_item", f"{x} — {r.chat_title}, {r.day}")
                     for r in sorted(recent, key=lambda r: r.day, reverse=True) for x in r.data.get("decisions", [])]
        kids += decisions[:15] or [_block("paragraph", rich=_rt(L["nothing"], italic=True, color="gray"))]

        if self.layout.weeks_db:
            kids.append(_block("heading_3", L["weekly"]))
            weeks = []
            for w in store.weekly(limit=5):
                pid = store.external_id(self.name, w.chat_id, w.delivery_day)
                if pid and not pid.startswith("skipped"):
                    weeks.append(_block("bulleted_list_item", rich=[
                        {"type": "text", "text": {"content": f"{w.day} · {w.chat_title} — "}}, _mention(pid)]))
            kids += weeks or [_block("paragraph", rich=_rt(L["nothing"], italic=True, color="gray"))]
        return kids

    def finalize(self, store, today: str) -> bool:
        """Rebuild the Overview callout on the parent page, only when its content changed.

        The callout is found by its icon + title, so no local id is needed; the new one is
        inserted right after the old one (keeping the position the user dragged it to),
        then the old one is deleted."""
        if not self.layout.parent_page_id:
            return False
        L = labels(self.language)
        kids = self._overview_children(store, today)
        digest = hashlib.sha256(json.dumps(kids, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:20]
        page = self._children(self.layout.parent_page_id)
        old = [b for b in page
               if b.get("type") == "callout" and (b["callout"].get("icon") or {}).get("emoji") == OVERVIEW_ICON
               and _plain(b["callout"].get("rich_text", [])).startswith(L["overview"])]
        if old and store.meta_get("notion_overview_hash") == digest:
            return False
        updated = datetime.now().strftime("%Y-%m-%d %H:%M")
        block = self._overview_block(L, kids, updated)
        # The API can only insert *after* a block: keep the old position, else go right after the
        # page's first text block (above the databases), else at the end.
        anchor = old[0]["id"] if old else next(
            (b["id"] for b in page[:1] if b.get("type") not in ("child_database", "child_page")), None)
        self._append(self.layout.parent_page_id, [block], after=anchor)
        for b in old:
            self._req("DELETE", f"/blocks/{b['id']}")
        store.meta_set("notion_overview_hash", digest)
        return True

    # ------------------------------------------------------------ verify
    def count_by_key(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for db in (self.layout.days_db, self.layout.weeks_db):
            if not db:
                continue
            for p in self._query(db):
                key = _plain(p["properties"].get("Key", {}).get("rich_text", []))
                counts[key] = counts.get(key, 0) + 1
        return counts
