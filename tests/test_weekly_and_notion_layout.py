"""Weekly digests (built once, rebuilt only on change) and the Notion workspace layout:
daily rows, a Tasks database that keeps the user's checkboxes, weekly rows, an overview
that is rewritten only when its content changes. Notion HTTP is mocked."""

import json
import unittest

import httpx

from fakes import Env
from tgbrain.models import SummaryRecord
from tgbrain.sinks.notion import NotionLayout, NotionSink


class WeeklyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = Env(weekly=True)
        for i in range(4):
            self.env.source.add(-100, f"release step {i} is done")

    def tearDown(self):
        self.env.cleanup()

    async def test_week_built_once_and_rebuilt_only_when_a_day_changes(self):
        r1 = await self.env.engine.run()
        self.assertEqual(r1.status, "ok")
        self.assertEqual(r1.summaries["weekly"], 1)
        self.assertEqual(r1.summaries["llm_calls"], 2)          # one day + one week
        weeks = [k for k in self.env.sink.count_by_key() if ":week:" in k]
        self.assertEqual(weeks, ["-100:week:2026-12-07"])        # Monday of 2026-12-08

        r2 = await self.env.engine.run()
        self.assertEqual(r2.summaries["weekly"], 0)
        self.assertEqual(r2.summaries["llm_calls"], 0)

        self.env.source.add(-100, "release moved to friday")
        r3 = await self.env.engine.run()
        self.assertEqual(r3.summaries["weekly"], 1)              # the day changed -> the week too
        self.assertTrue(all(n == 1 for n in self.env.sink.count_by_key().values()))


class FakeNotion:
    """Just enough of the Notion API: databases, pages with properties, block children."""

    def __init__(self):
        self.pages: dict[str, dict] = {}   # id -> {"db", "props", "archived"}
        self.children: dict[str, list[dict]] = {}
        self.dbs: dict[str, dict] = {}
        self.n = 0

    def _id(self, prefix):
        self.n += 1
        return f"{prefix}{self.n}"

    @staticmethod
    def _plain(props: dict, name: str) -> str:
        p = props.get(name, {})
        rich = p.get("rich_text") or p.get("title") or []
        return "".join(x.get("text", {}).get("content", "") for x in rich)

    def _page_json(self, pid):
        p = self.pages[pid]
        props = {}
        for k, v in p["props"].items():
            if "rich_text" in v or "title" in v:
                kind = "title" if "title" in v else "rich_text"
                props[k] = {kind: [{"plain_text": self._plain(p["props"], k)}]}
            else:
                props[k] = v
        return {"id": pid, "archived": p["archived"], "properties": props}

    def handler(self, req: httpx.Request) -> httpx.Response:
        path, m = req.url.path, req.method
        body = json.loads(req.content or b"{}")
        parts = path.strip("/").split("/")[1:]  # drop "v1"
        if parts == ["databases"] and m == "POST":
            did = self._id("db")
            self.dbs[did] = body
            return httpx.Response(200, json={"id": did})
        if parts[0] == "databases" and len(parts) == 2 and m == "GET":
            db = self.dbs.get(parts[1], {})
            return httpx.Response(200, json={"id": parts[1], "properties": db.get("properties", {}),
                                             "is_inline": db.get("is_inline", False)})
        if parts[0] == "databases" and len(parts) == 3 and parts[2] == "query":
            f = body.get("filter") or {}
            res = []
            for pid, p in self.pages.items():
                if p["db"] != parts[1] or p["archived"]:
                    continue
                if f.get("property") in ("Key", "Telegram chat") and \
                        self._plain(p["props"], f["property"]) != f["rich_text"]["equals"]:
                    continue
                if f.get("property") == "Done" and p["props"].get("Done", {}).get("checkbox") != f["checkbox"]["equals"]:
                    continue
                res.append(self._page_json(pid))
            return httpx.Response(200, json={"results": res, "has_more": False})
        if parts == ["pages"] and m == "POST":
            pid = self._id("p")
            self.pages[pid] = {"db": body["parent"]["database_id"], "props": body["properties"], "archived": False}
            self.children[pid] = [dict(b, id=self._id("b")) for b in body.get("children", [])]
            return httpx.Response(200, json={"id": pid})
        if parts[0] == "pages":
            pid = parts[1]
            if pid not in self.pages:
                return httpx.Response(404, json={"message": "not found"})
            if m == "PATCH":
                if body.get("archived"):
                    self.pages[pid]["archived"] = True
                self.pages[pid]["props"].update(body.get("properties", {}))
            return httpx.Response(200, json=self._page_json(pid))
        if parts[0] == "blocks" and len(parts) == 3:
            bid = parts[1]
            kids = self.children.setdefault(bid, [])
            if m == "GET":
                return httpx.Response(200, json={"results": kids, "has_more": False})
            new = [dict(b, id=self._id("b")) for b in body["children"]]
            if body.get("after"):
                i = next(i for i, b in enumerate(kids) if b["id"] == body["after"]) + 1
                kids[i:i] = new
            else:
                kids += new
            return httpx.Response(200, json={"results": new})
        if parts[0] == "blocks" and m == "PATCH":
            for kids in self.children.values():
                for b in kids:
                    if b.get("id") == parts[1]:
                        b.update(body)
            return httpx.Response(200, json={})
        if parts[0] == "databases" and m == "PATCH" and len(parts) == 2:
            self.dbs.setdefault(parts[1], {}).update({k: v for k, v in body.items() if k == "is_inline"})
            return httpx.Response(200, json={})
        if parts[0] == "blocks" and m == "DELETE":
            for kids in self.children.values():
                kids[:] = [b for b in kids if b.get("id") != parts[1]]
            return httpx.Response(200, json={})
        return httpx.Response(400, json={"message": path})

    def live(self, db):
        return [p for p in self.pages.values() if p["db"] == db and not p["archived"]]


def day(tasks, day="2026-12-08", h="hash1"):
    return SummaryRecord(-100, "Team, Backend", "group", day,
                         {"headline": "Deadline moved", "summary": "s", "decisions": ["ship friday"],
                          "action_items": tasks, "open_questions": [], "facts_and_links": [],
                          "topics": ["release"], "importance": "high", "noise_only": False}, 5, 1, "m", h)


class NotionLayoutTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        self.tmp = Path(tempfile.mkdtemp())
        self.api = FakeNotion()
        self.sink = NotionSink("secret_x", NotionLayout(),
                               client=httpx.Client(transport=httpx.MockTransport(self.api.handler)),
                               sleep=lambda s: None)
        self.sink.setup("parent1", self.tmp / "notion.json")
        self.lay = self.sink.layout

    def test_page_is_tidy_and_tidy_is_idempotent(self):
        dbs = [self.lay.days_db, self.lay.tasks_db, self.lay.weeks_db]
        self.assertTrue(all(self.api.dbs[d].get("is_inline") for d in dbs))
        before = len(self.api.children["parent1"])
        self.sink.setup("parent1", self.tmp / "notion.json")
        self.assertEqual(len(self.api.children["parent1"]), before)   # hints are not added twice

    def test_setup_creates_three_databases_and_is_rerunnable(self):
        self.assertTrue(self.lay.days_db and self.lay.tasks_db and self.lay.weeks_db)
        before = len(self.api.dbs)
        self.sink.setup("parent1", self.tmp / "notion.json")
        self.assertEqual(len(self.api.dbs), before)
        self.assertEqual(NotionLayout.load(self.tmp / "notion.json"), self.lay)

    def test_day_upsert_is_idempotent_and_headline_is_the_title(self):
        rec = day([])
        pid = self.sink.upsert(rec, None)
        self.assertEqual(self.sink.upsert(rec, None), pid)    # lost local id -> found by Key
        rows = self.api.live(self.lay.days_db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(FakeNotion._plain(rows[0]["props"], "Headline"), "Deadline moved")

    def test_tasks_keep_done_checkbox_across_resummaries(self):
        t1 = {"task": "Check README before submission", "owner": "Danil", "due": "by evening",
              "due_date": "2026-12-08"}
        t2 = {"task": "Book the demo room", "owner": "", "due": "", "due_date": ""}
        self.sink.upsert(day([t1, t2]), None)
        tasks = self.api.live(self.lay.tasks_db)
        self.assertEqual(len(tasks), 2)
        self.assertEqual(tasks[0]["props"]["Due"]["date"]["start"], "2026-12-08")
        tasks[0]["props"]["Done"] = {"checkbox": True}         # the user ticks it in Notion

        reworded = dict(t1, task="Check the README before submitting")
        self.sink.upsert(day([reworded], h="hash2"), None)     # day re-summarized, t2 gone
        live = self.api.live(self.lay.tasks_db)
        self.assertEqual(len(live), 1)                         # no duplicate, t2 archived
        self.assertTrue(live[0]["props"]["Done"]["checkbox"])  # tick kept

    def test_week_goes_to_weekly_database(self):
        w = SummaryRecord(-100, "Team, Backend", "group", "2026-12-07",
                          {"headline": "w", "summary": "s", "key_decisions": [], "progress": [],
                           "still_open": [], "topics": [], "importance": "low"}, 3, 0, "m", "wh", kind="week")
        self.sink.upsert(w, None)
        self.sink.upsert(w, None)
        self.assertEqual(len(self.api.live(self.lay.weeks_db)), 1)
        self.assertEqual(self.sink.count_by_key().get("-100:week:2026-12-07"), 1)

    def test_overview_rewritten_only_on_change_and_never_duplicated(self):
        env = Env()
        try:
            store = env.engine.store
            self.assertTrue(self.sink.finalize(store, "2026-12-10"))
            self.assertFalse(self.sink.finalize(store, "2026-12-10"))   # nothing changed
            store.meta_set("notion_overview_hash", "stale")
            self.assertTrue(self.sink.finalize(store, "2026-12-10"))
            overviews = [b for b in self.api.children["parent1"] if b.get("type") == "callout"]
            self.assertEqual(len(overviews), 1)
        finally:
            env.cleanup()


class TemplateTasksTests(unittest.TestCase):
    """Tasks written into Notion's "Projects & Tasks" template: chats become projects."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.path = Path(tempfile.mkdtemp()) / "notion.json"
        self.api = FakeNotion()
        self.sink = NotionSink("secret_x", NotionLayout(),
                               client=httpx.Client(transport=httpx.MockTransport(self.api.handler)),
                               sleep=lambda s: None)
        self.sink.setup("parent1", self.path)
        self.old_tasks = self.sink.layout.tasks_db
        self.api.children["tpl"] = [
            {"id": "tdb", "type": "child_database", "child_database": {"title": "Tasks"}},
            {"id": "pdb", "type": "child_database", "child_database": {"title": "Projects"}}]
        self.api.pages["demo1"] = {"db": "tdb", "props": {"Task name": {"title": [{"text": {"content": "Demo"}}]}},
                                   "archived": False}
        self.api.pages["demo2"] = {"db": "pdb", "props": {}, "archived": False}
        self.sink.use_template("tpl", self.path)

    def test_switch_clears_demo_rows_and_retires_old_tasks_db(self):
        lay = NotionLayout.load(self.path)
        self.assertEqual((lay.tasks_db, lay.projects_db, lay.tasks_style), ("tdb", "pdb", "template"))
        self.assertTrue(self.api.pages["demo1"]["archived"] and self.api.pages["demo2"]["archived"])
        self.assertNotIn(self.old_tasks, [b.get("id") for b in self.api.children["parent1"]])

    def test_tasks_go_to_template_and_keep_the_users_status(self):
        t = {"task": "Check README before submission", "owner": "Danil", "due": "", "due_date": "2026-12-11"}
        self.sink.upsert(day([t]), None)
        tasks = self.api.live("tdb")
        self.assertEqual(len(tasks), 1)
        props = tasks[0]["props"]
        self.assertEqual(props["Status"]["status"]["name"], "Not Started")
        self.assertEqual(props["Priority"]["select"]["name"], "High")
        self.assertEqual(FakeNotion._plain(props, "Owner (Telegram)"), "Danil")
        project = props["Project"]["relation"][0]["id"]
        self.assertEqual(FakeNotion._plain(self.api.pages[project]["props"], "Project name"), "Team, Backend")

        props["Status"] = {"status": {"name": "Done"}}             # the user drags it to Done
        self.sink.upsert(day([dict(t, task="Check the README before submitting")], day="2026-12-08", h="h2"), None)
        self.sink.upsert(day([{"task": "Book a room", "owner": "", "due": "", "due_date": ""}], day="2026-12-09"),
                         None)
        tasks = self.api.live("tdb")
        self.assertEqual(len(tasks), 2)
        self.assertEqual(sum(p["props"]["Status"]["status"]["name"] == "Done" for p in tasks), 1)
        self.assertEqual(len(self.api.live("pdb")), 1)              # one project per chat
        dates = self.api.pages[project]["props"]["Dates"]["date"]
        self.assertEqual((dates["start"], dates["end"]), ("2026-12-08", "2026-12-09"))


if __name__ == "__main__":
    unittest.main()
