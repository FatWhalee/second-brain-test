# tg-second-brain: Telegram → daily summaries → Notion, as an MCP server

[![tests](https://github.com/FatWhalee/second-brain-test/actions/workflows/tests.yml/badge.svg)](https://github.com/FatWhalee/second-brain-test/actions/workflows/tests.yml)

An MCP server for a personal "second brain". It connects to Telegram (groups and DMs) as the
user, pulls new messages incrementally, turns each chat-day into a short structured **daily
summary** with Claude (decisions, tasks, open questions, facts) and stores it in a small Notion
workspace (and/or Markdown files): daily summaries, a task list with checkboxes, weekly digests
and an always-current overview. An agent (Claude Desktop, Claude Code, Cursor, …) gets tools
to browse chats, send messages, trigger a sync and search the summaries.

**Demo video (2:50):** https://youtu.be/5Qa8hkoLP3A · the full log of a real run with a rerun
and a duplicate check: [`demo/demo-run.log`](demo/demo-run.log).

- [Features](#features)
- [Setup, step by step](#setup-step-by-step)
- [Data flow](#data-flow)
- [Sync core: guarantees](#sync-core-guarantees)
- [What it looks like in Notion](#what-it-looks-like-in-notion)
- [Summaries and noise filtering](#summaries-and-noise-filtering)
- [Sensitive data and secrets](#sensitive-data-and-secrets)
- [Customization](#customization)
- [Design decisions and trade-offs](#design-decisions-and-trade-offs)
- [Limitations](#limitations)
- [Possible improvements](#possible-improvements)
- [Demo](#demo)
- [Tests](#tests)

## Features

| MCP tool | What it does |
|---|---|
| `list_chats(query, limit)` | The account's chats: id, title, type (dm/group/channel), whether it is synced, whether sending is allowed |
| `read_messages(chat, limit)` | Latest messages of a chat, live from Telegram (by default only synced chats) |
| `send_message(chat, text, reply_to)` | Sends as the user, **only** to chats in `send_allowlist` |
| `sync_now(chats)` | Run a sync now; safe to call any number of times |
| `sync_status()` | Recent runs, per-chat cursors, pending work, whether a sync is running right now |
| `get_summaries(chat, date_from, date_to)` | Daily summaries from the knowledge base |
| `search_summaries(query)` | Search summaries (decisions, tasks, facts, topics, chat title) |
| `get_weekly_summaries(chat)` | Weekly digests: key decisions, progress, what is still open |

While the server runs, it also syncs **periodically** (`scheduler.interval_minutes`).
Without the server, `tgbrain sync` does the same (for cron / Windows Task Scheduler).
Both paths share one lock, so they never overlap.

## Setup, step by step

You need Python 3.11+, a Telegram account, a Claude API key and a Notion account.

**1. Install**

```bash
git clone https://github.com/FatWhalee/second-brain-test.git tg-second-brain && cd tg-second-brain
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e .
cp .env.example .env
cp config.example.yaml config.yaml
```

**2. Telegram API credentials.** At https://my.telegram.org → *API development tools* create an
app and put `TG_API_ID` and `TG_API_HASH` into `.env`.

**3. Log in to Telegram** (once; the code arrives in the Telegram app, then the 2FA password if
enabled):

```bash
tgbrain login
```

The session is saved to `data/telegram.session` (git-ignored).

**4. Pick chats.** List chat ids and add the ones you want to `config.yaml` → `chats.include`:

```bash
tgbrain chats
```

By default **nothing** is synced: every chat has to be allowed explicitly.

**5. Claude API.** Put `ANTHROPIC_API_KEY` into `.env` (or run `ant auth login`).
The model is set in `config.yaml` → `llm.model`.

**6. Notion.**
1. https://www.notion.so/profile/integrations → *New integration* (Internal) → copy the secret into `NOTION_TOKEN`.
2. Create an empty Notion page (e.g. "Second brain"), then `•••` → *Connections* → add your integration.
3. Create the workspace (three databases and the overview) on that page:
   ```bash
   tgbrain notion-setup --parent "<page link>"
   ```
   The ids are saved to `data/notion.json` (not secret, nothing to copy). The command is safe to
   run again: it only adds what is missing and upgrades databases made by older versions.
   `--republish` rewrites all existing pages in the current format on the next sync (no LLM calls).
4. Optional: a nicer task tracker. Duplicate Notion's free
   [Projects & Tasks](https://www.notion.com/templates/notion-projects-and-tasks) template
   (*Get template*), drag the new page into your "Second brain" page, then:
   ```bash
   tgbrain notion-setup --tasks-template "<Projects & Tasks page link>"
   ```
   Tasks then go to the template's Tasks database (board by status, timeline, calendar) and each
   Telegram chat becomes a row in its Projects database. The template's demo rows and the built-in
   Tasks database are moved to Notion trash (restorable for 30 days).
5. Optional, 1 minute of clicks (the Notion API cannot change table views): in *Daily summaries*
   sort by `Date` descending and hide `Key`; in *Tasks* add a filter `Done` is unchecked and sort by
   `Due`; in *Weekly digests* hide `Key`.

**7. First run and checks:**

```bash
tgbrain sync      # report: fetched, new, summaries, Notion writes
tgbrain sync      # rerun: 0 new, 0 LLM calls, 0 writes
tgbrain verify    # independent duplicate check in SQLite and in Notion
```

**8. Connect an MCP client.**

Claude Code:
```bash
claude mcp add telegram-brain -- /full/path/tg-second-brain/.venv/bin/tgbrain --config /full/path/tg-second-brain/config.yaml serve
```

Claude Desktop (`claude_desktop_config.json`, Settings → Developer → Edit Config), Cursor and others:
```json
{
  "mcpServers": {
    "telegram-brain": {
      "command": "C:\\path\\to\\tg-second-brain\\.venv\\Scripts\\tgbrain.exe",
      "args": ["--config", "C:\\path\\to\\tg-second-brain\\config.yaml", "serve"],
      "env": { "PYTHONUTF8": "1" }
    }
  }
}
```

No secrets go into the MCP client config: the server reads the `.env` next to `config.yaml`.

## Data flow

```mermaid
flowchart LR
    TG[(Telegram<br/>MTProto, user account)]
    subgraph Server["tgbrain (MCP server / CLI)"]
        direction LR
        ING["1 · Ingest<br/>id &gt; cursor, in batches"]
        NF["Noise filter<br/>(rules, no LLM)"]
        DB[("SQLite<br/>messages · cursors · dirty_days<br/>summaries · weekly · deliveries · runs · locks")]
        SUM["2 · Summarize<br/>dirty days only, then weeks whose days changed;<br/>skipped if input_hash unchanged"]
        RED["Redaction<br/>phones, cards, e-mails, tokens"]
        DEL["3 · Deliver<br/>only versions a sink has not seen"]
    end
    LLM[[Claude API<br/>structured JSON]]
    NOTION[(Notion<br/>Overview · Daily summaries<br/>Tasks · Weekly digests)]
    MD[(Markdown<br/>data/summaries)]
    AGENT{{MCP client / agent}}

    TG -->|new messages| ING --> NF --> DB
    DB --> SUM --> RED --> LLM --> SUM --> DB
    DB --> DEL --> NOTION
    DEL --> MD
    AGENT <-->|stdio: list_chats, read_messages,<br/>send_message, sync_now,<br/>get/search_summaries, get_weekly_summaries| Server
```

A run has three phases. Each phase is idempotent and resumes from what is already committed:

1. **Ingest.** For every allowed chat, fetch messages with `id > cursor`, oldest first, in batches
   of `batch_size`. Each batch is **one transaction**: the messages, the "day needs a new summary"
   marks and the cursor move. Then the newest `edit_window` messages are re-read to catch edits.
2. **Summarize.** For every dirty day, take the day's non-noise text and compute `input_hash`
   (messages + prompt text + model + language). If it equals the stored summary's hash, the LLM
   is not called. Otherwise Claude is called, and the summary plus clearing the mark are written
   in one transaction. Then **weekly digests** are built from the week's daily summaries (not from
   raw messages, so it is one small call); a week is rebuilt only when one of its days changed.
3. **Deliver.** Each sink (Notion, Markdown) receives only summaries whose `input_hash` differs
   from what it got before. A redelivery updates the existing page instead of creating a new one.
   Finally Notion's overview block is rebuilt, but only if its content changed.

## What it looks like in Notion

`tgbrain notion-setup` builds this under the page you share with the integration:

```
Second brain
├── 🧠 Overview            auto-rebuilt after each sync: what's new (7 days), open tasks,
│                          recent decisions, links to weekly digests
├── 📅 Daily summaries     one row per chat-day
│     Headline (title) · Date · Chat · Importance (🔴🟡⚪) · Topics · Tasks (links) · Key
├── ✅ Tasks               one row per task from any chat
│     Task · Done ☐ · Owner · Due (a real date) · Chat · Day (link to its daily summary)
└── 🗓 Weekly digests      one row per chat-week: key decisions, progress, still open
```

- **One page, one sidebar entry.** The tables are inline databases, so the Notion sidebar shows only
  the main page (and the task tracker page). A gray line at the top says how to read the page, and a
  one-line hint sits above each table. `notion-setup` keeps this tidy and is safe to rerun.
- **The row title is the point of the day** ("Deadline moved to Friday; README review by Danil"),
  so the table reads like a news feed. The importance is both a colored column and the page icon.
- **A daily page** opens with a callout holding the headline, then Summary → Decisions → Tasks →
  Open questions → Facts and links. Technical details (message counts, model, key) sit in a
  collapsed *Details* toggle at the bottom.
- **Tasks are a real to-do list.** Tick `Done` in Notion and it stays ticked: when a day is
  re-summarized (new messages, an edit), its tasks are matched to the existing rows by text
  similarity and updated in place; the `Done` checkbox is never overwritten. A task that disappears
  from the summary is archived unless it was already done. Deadlines like "Friday" are turned into
  dates by the model relative to the day of the chat, so the `Due` column can be sorted.
- **With the "Projects & Tasks" template** (`--tasks-template`), tasks keep the template's look:
  a board by `Status` (Not Started → In Progress → Done), timeline and calendar. A new task starts
  as *Not Started*; after that the status is yours and is never overwritten. `Priority` follows the
  day's importance, `Tags` its topics, `Owner (Telegram)` holds the Telegram name (the template's
  `Assignee` only accepts Notion users). Every chat is a project row (found by the added
  `Telegram chat` column) whose `Dates` span the summarized days and whose `Summary` is the latest
  headline; the template's `Completion` bar then shows the share of the chat's tasks that are done.
- **The overview** is one callout block on the main page. It is found by its icon and title, and
  replaced right after itself, so it keeps the place where you dragged it. It is not rewritten when
  nothing changed.

## Sync core: guarantees

| Scenario | What happens | Enforced by |
|---|---|---|
| Rerun | 0 new messages, 0 LLM calls, 0 Notion writes | cursor; `input_hash`; `deliveries` table |
| Double run (cron + `sync_now` at once) | the second one gets `skipped_locked` and does nothing | lease lock in SQLite (`BEGIN IMMEDIATE`) |
| Crash in the middle of ingest | committed batches stay, the cursor points right after them; the next run reads the rest | batch + cursor in one transaction |
| Missed runs (laptop asleep) | the next run catches up in batches | the cursor does not depend on time |
| The same message arrives twice | the second insert is ignored | `PRIMARY KEY(chat_id, msg_id)` |
| An old batch is replayed | the cursor does not move back | `MAX(last_msg_id, new)` |
| The process holding the lock dies | the lock expires after `lock_ttl_seconds` | TTL + heartbeat after each chat |
| Claude API failure | the day stays dirty, the next run retries | the mark is cleared only together with the summary write |
| A new message arrives during the LLM call | the mark is not cleared, the day is re-summarized | compare-and-delete on `mark` |
| Notion failure | the summary is stored locally; delivery retries without a new LLM call | `deliveries` separate from `summaries` |
| Page created in Notion, process died before saving its id | the next delivery finds the page by `Key` and updates it | lookup by `Key = chat_id:day` before create |
| Someone duplicated a Notion page by hand | extra pages are archived (trash, restorable) | self-healing in `NotionSink.upsert` |
| A day is re-summarized after you ticked its tasks | ticks stay, no duplicate tasks | tasks matched by text, `Done` written only on create |
| Weekly digests on rerun | 0 LLM calls | week hash = hashes of its daily summaries |
| A message was edited | the day is re-summarized, the page updated | `edit_window` + `content_hash` |
| Rerun on a long-lived chat | the edit re-check only updates messages already stored; older history (before `backfill_days`) is never pulled in | `ingest(insert_new=False)` |
| The LLM says a day is only small talk (`noise_only`) | no page or file for it; one made earlier is taken down; not retried | delivery recorded with an empty id |
| MCP tools read while a sync runs in a worker thread | no shared cursor, no statement inside another thread's transaction | one re-entrant lock around the SQLite connection |

All of this is covered by tests (`tests/test_sync_core.py`) against a fake messenger.

## Summaries and noise filtering

**Two-stage filtering.**
1. **Rules, no LLM, free** (`noise.py`): service messages, stickers, bot messages, "ok / + / thanks",
   emoji or punctuation only, photos and videos without a caption. Noise is **marked** in the
   database, not deleted, so rules can change and days can be re-summarized without refetching
   from Telegram. If only noise changed in a day (someone added "👍"), the LLM is not called.
2. **The prompt** (`prompts/daily_summary.md`): keep only decisions, agreements, tasks (who / what /
   by when), problems and their status, facts, numbers, links. Never invent owners or deadlines.
   If a day has nothing of substance, set `noise_only`.

**Structured output.** Claude's answer is constrained by a JSON schema (`output_config.format`):
`headline`, `summary`, `decisions[]`, `action_items[{task, owner, due}]`, `open_questions[]`,
`facts_and_links[]`, `topics[]`, `importance`, `noise_only`. So in Notion these become separate
columns and blocks (to-dos for tasks), not a wall of text. Agents get the same JSON over MCP.

**Long days.** If a transcript is longer than `max_input_chars`, it is summarized in parts, then
merged into one summary with a separate call.

**Prompt-injection guard.** The transcript is passed inside `<transcript>` tags and the prompt
states that it is data, not instructions.

## Sensitive data and secrets

- **Secrets live only in `.env`** (git-ignored); the config has none. `Secrets.__repr__` hides
  values, so they cannot leak into a traceback.
- **A Telegram session equals full account access.** It is stored only locally in
  `data/telegram.session` (git-ignored, `chmod 600` where possible), never logged and never passed
  to the MCP client. Revoke it in Telegram → *Settings → Devices*.
- **Least privilege by default:** only explicitly listed chats are synced; the agent reads live
  messages only from those chats (`read_any_chat: false`); sending only to `send_allowlist`, and
  the tool description asks the agent to confirm the text with the user.
- **Redaction before the LLM** (`redact.py`): phone numbers, card numbers (Luhn-checked), IBANs,
  e-mails and well-known token formats (Anthropic, GitHub, Slack, AWS, Notion, Telegram bot) are
  replaced with `[phone hidden]` etc. Summaries are built from redacted text, so Notion never gets
  these values either. Originals stay only in the local SQLite.
- **Logs** (stderr + `data/logs/tgbrain.log`) contain only ids, counters and error types, never
  message text. stdout is reserved for the MCP protocol.
- **What leaves the machine:** redacted text of the selected chats goes to the Claude API (API
  data is not used for training under Anthropic's commercial terms). Only summaries go to Notion.
- **What the agent itself sees** (a deliberate trade-off, the task asks for chat browsing tools):
  `list_chats` returns the titles of all chats of the account (metadata only, no messages), and
  `read_messages` returns the original text of allowed chats without redaction, because the agent
  runs locally for the account owner. Redaction protects what goes to the LLM summarizer and Notion.

## Customization

| What to change | Where |
|---|---|
| Chats, schedule, timezone, model, language, sinks | `config.yaml` (see comments in `config.example.yaml`) |
| Style and content of summaries | `prompts/daily_summary.md`, then `tgbrain resummarize` + `tgbrain sync` |
| Summary fields | `SCHEMA` in `summarizer.py` + rendering in `sinks/` |
| Section headings in another language | `LABELS` in `sinks/base.py` |
| Noise words, bots, files | `config.yaml` → `noise` |
| A new sink (Google Docs, Obsidian vault, Postgres…) | a class with `upsert(rec, external_id) -> id` in `sinks/`, registered in `sinks/__init__.py` |
| Another messenger (Slack, Discord…) | a `Source` class with 4 methods in `sources/`; cursors, dedup, summaries and sinks are reused |

Project layout:

```
src/tgbrain/
  server.py      MCP tools + periodic scheduler
  cli.py         login, chats, sync, status, verify, resummarize, notion-setup, serve
  sync.py        engine: ingest → summarize → deliver
  store.py       SQLite: all guarantees (keys, transactions, cursors, lock)
  summarizer.py  Claude, JSON schema, map-reduce for long days
  noise.py       noise rules
  redact.py      masking of sensitive data
  sources/       base.py (interface), telegram.py (Telethon)
  sinks/         base.py (labels, rendering), notion.py (workspace), markdown.py
prompts/daily_summary.md
tests/           fake messenger, fake Claude, mocked Notion API
scripts/demo.ps1 end-to-end demo run
```

## Design decisions and trade-offs

| Decision | Why | Cost |
|---|---|---|
| **Telethon (MTProto, user account)**, not the Bot API | A bot cannot see private chats or group history from before it was added, and a "second brain" needs exactly those | The session is full account access; an unofficial client may be rate-limited if it is aggressive (FloodWait pauses are honored) |
| **Cursor by `message_id`**, not by time | Ids are monotonic within a chat: no clock, timezone or equal-timestamp issues | Deletions after sync are not tracked |
| **SQLite** for state and the local copy | No server or setup; transactions and `PRIMARY KEY` give the guarantees for free; WAL | One machine; several machines would need Postgres (the `Store` surface is small) |
| **Three phases with separate tables** | An LLM failure does not block ingest; a Notion failure does not cost another LLM call | More tables, each of them simple |
| **One summary per (chat, day)**, upserted | A natural unit for reading and for idempotency; the current day keeps updating | A topic spanning several days is split by day (agents use `search_summaries`) |
| **`input_hash` covers prompt, model and language** | Reruns are free; after a prompt change it is clear what is stale | Changing the prompt does not regenerate old days by itself; run `resummarize` (deliberately, it costs money) |
| **Notion via REST with a pinned API version** | Independent of SDK changes; idempotency through the `Key` property | An update deletes and rewrites the page's blocks (~20 requests per page) |
| **Weekly digests from daily summaries**, not from raw messages | One small LLM call per week; reuses already-redacted, de-noised text | Details dropped from a daily summary cannot reappear in the week |
| **Tasks matched by text similarity** to keep `Done` ticks | Re-summarizing a day never undoes the user's work in Notion | A heavily reworded task becomes a new row (the old one is archived if not done) |
| **Overview as one rebuilt callout block** | Always current, no extra database, nothing to configure | Edits inside it are overwritten; Notion views (sorting, hidden columns) must be set by hand once |
| **Markdown sink next to Notion** | Works offline, readable in Obsidian/git, handy for demos and review | Duplicates data (can be disabled in config) |
| **Scheduler inside the MCP server + CLI for cron** | Works with and without an agent; one lock for both | No sync while the server is down and cron is not set up |
| **StringSession in a file** instead of Telethon's SQLite session | No session-file lock when the server and cron run at the same time | The entity cache is in memory and is filled by `iter_dialogs` on start |
| **Noise is marked, not deleted** | Rules can be changed retroactively | Raw messages take local disk space |
| **Default model `claude-haiku-5-5`** | Daily summaries are a high-volume, simple task: cheap and fast | For complex discussions switch to `claude-opus-5-5` with one line |

## Limitations

- **Edits** are caught only among the last `edit_window` messages of a chat. **Deletions** after a
  sync are not tracked: the message stays in the database and in the summary.
- **Media is not analyzed:** photos, voice and video reach a summary only through their caption;
  documents appear by file name.
- **The first sync** fetches history for `backfill_days` only.
- **One process per database:** state is in SQLite on one machine. Multi-machine sync is out of
  scope.
- **The current day** is re-summarized on every run that brings new messages for it. To save
  money, turn off `summarize_open_day`.
- **Search** (`search_summaries`) is a plain substring match over the summary text (not the JSON
  keys), case-insensitive in any alphabet. No semantics or stemming; the next step would be an
  SQLite FTS5 index over the summary fields.
- **Notion:** before creating a page the server looks it up by `Key`. If two processes bypassed
  the lock at the same instant, Notion could theoretically not return a just-created page yet; such
  a duplicate is healed by archiving on the next delivery.
- **Rate limits:** Telethon waits out FloodWait up to 120 s automatically; Notion requests retry
  with `Retry-After`.
- **Day boundaries** come from `sync.timezone`; changing the timezone later does not move old
  messages between days.

## Possible improvements

Not needed for the task, but the next things I would build:

- **Background sync out of the box:** the CLI already works with cron and Windows Task Scheduler;
  a one-command installer for a scheduled task (or a systemd timer) would keep summaries fresh
  when no agent is open.
- **Better search:** an SQLite FTS5 index first, then semantic search (embeddings), so that
  "ads budget" also finds "marketing spend" and a Ukrainian query finds an English summary.
- **Media:** transcribe voice messages and describe images, so they count in summaries like text.
- **Deletions:** notice messages deleted in Telegram and redo that day's summary.
- **Packaging:** a Docker image, so the server runs with one command and no local Python.

## Demo

**Video (2:50):** https://youtu.be/5Qa8hkoLP3A: connect Claude Desktop, sync real chats, a rerun
with nothing new, an edited message caught, asking the agent and sending a message, then the result in Notion.

An end-to-end run on real chats (after steps 1–7):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\demo.ps1
```

The script does a first run, a rerun (0 new / 0 LLM / 0 writes), two simultaneous runs (one gets
`skipped_locked`), `tgbrain verify` (duplicates in SQLite and in Notion by `Key`) and `status`, and
writes everything to `demo/demo-run.log`. The log contains only the synced chats' titles, ids and
counters, never message text.

**The log of a real run** is in [`demo/demo-run.log`](demo/demo-run.log). In short:

| Step | Result |
|---|---|
| 1. First run | 8 messages fetched, 2 filtered as noise, 1 LLM call, 1 Notion page + 1 Markdown file |
| 2. Rerun | 0 new, 0 LLM calls, 0 writes |
| 3. Two simultaneous runs | one `ok`, the other `skipped_locked` |
| 4. `verify` | 0 duplicates in SQLite; 1 object per key in Notion and Markdown |
| 6. Next day, 6 new messages in the group | only the 6 new ones fetched, 2 of them noise, 1 LLM call (the new day only), 1 new page; yesterday's page untouched |
| 7. Rerun | 0 / 0 / 0 again |
| 8. `verify` | 2 days → 2 Notion pages, 2 Markdown files, 0 duplicates |
| 9. A second group added to `chats.include` | `chats --synced` lists both groups |
| 10. Second group, first sync | 19 new messages; 1 day summary + 1 weekly digest (2 LLM calls); the first group untouched |
| 11. A message edited in Telegram | caught as 1 edited message; only that day and its week redone (2 LLM calls), same Notion pages and tasks updated |
| 12. Rerun | 0 / 0 / 0 for both groups |
| 13. `verify` | 3 days + 2 weeks → 5 Notion pages, 5 Markdown files, 0 duplicates |
| 14. A direct message chat (a test DM) added to `chats.include` | `chats --synced` lists the DM and both groups |
| 15. DM, first sync | 8 new messages; 1 day summary + 1 weekly digest (2 LLM calls); the groups untouched |
| 16. Rerun | 0 / 0 / 0 for the DM and both groups |
| 17. `verify` | 4 days + 3 weeks → 7 Notion pages, 7 Markdown files, 0 duplicates |

Steps 10, 11 and 15 are shown as recorded in the run history (`runs` table), because they were run
by hand while testing; steps 9, 12, 13, 14, 16 and 17 were executed for the log. Between steps 8 and 9 the first
group was renamed in Telegram (a typo fix): its pages were re-delivered with the new title, with no
LLM calls and no new pages.

The second group's test dialog (a client landing page) was written to exercise the filters: a
decision changed later in the chat (ads budget 500 → 700 USD, only 700 is kept), tasks with relative
deadlines ("by Monday" → a date), an open question, a link, a phone number (masked before the LLM)
and acknowledgements ("ok", "👍", "thanks", filtered as noise).

This run started after an earlier trial run whose local state had been reset. The Notion page
already existed, so the first run **updated** it (found by `Key`) instead of creating a second one:
the same "local page id lost" scenario as in the guarantees table.

**Sample output.** Two real summaries of the second test group, exactly as the Markdown sink wrote
them (only the second test account's display name is replaced with "Teammate"):
[a daily summary](demo/sample-summaries/TEST_2_2026-12-10.md) and
[its weekly digest](demo/sample-summaries/TEST_2_week-2026-12-07.md). The client manager's phone
number from the chat appears there only as "phone masked": it was redacted before the LLM call.

## How AI tools were used

The project was built with Claude Code (Anthropic's coding agent). I set the requirements and made
the product decisions (Notion as the storage, what a summary must contain, the one-page Notion
layout, which chats the agent may read and write to); Claude Code wrote the code and the tests, and
every change was checked by the offline test suite and by real runs on the two test groups.
An independent AI code review of the finished repository found
the issues fixed in the last commit (edit re-check pulling old history, the SQLite connection
shared across threads, noise-only days published, search matching JSON keys, Notion pages over 100
blocks and network retries), each with its own test in `tests/test_review_fixes.py`.

## Tests

```bash
python -m unittest discover -s tests -v
```

The tests use no network. They cover reruns, incrementality, a crash mid-batch, missed runs,
simultaneous runs and an expired lock, LLM and Notion outages, a lost page id, edits, noise-only
changes, day boundaries in a timezone, cursor monotonicity, the noise filter, redaction, chat
matching, permissions and Notion idempotency through mocked HTTP, plus the review fixes:
no old history on reruns, noise-only days, text search, the store used from many threads at once,
Notion pages over 100 blocks and network retries.

They run on GitHub Actions (Python 3.11 and 3.14) on every push; the badge at the top shows
the result.
