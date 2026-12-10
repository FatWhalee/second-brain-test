"""Daily summaries with Claude: structured JSON, map-reduce for long days.

The prompt lives in prompts/daily_summary.md so it can be tuned without code changes.
input_hash covers the messages, the prompt text and the model: if none changed, the
day is not sent to the LLM again (no cost on reruns); if the prompt changes, the next
`tgbrain resummarize` regenerates everything.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import anthropic

from .config import Config
from .models import ChatInfo, StoredMessage
from .redact import redact

log = logging.getLogger(__name__)

SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string", "description": "One line: the main point of the day"},
        "summary": {"type": "string"},
        "decisions": {"type": "array", "items": {"type": "string"}},
        "action_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "task": {"type": "string"},
                    "owner": {"type": "string"},
                    "due": {"type": "string", "description": "Deadline as said in the chat, or empty"},
                    "due_date": {"type": "string", "description": "Deadline as YYYY-MM-DD, or empty"},
                },
                "required": ["task", "owner", "due", "due_date"],
                "additionalProperties": False,
            },
        },
        "open_questions": {"type": "array", "items": {"type": "string"}},
        "facts_and_links": {"type": "array", "items": {"type": "string"}},
        "topics": {"type": "array", "items": {"type": "string"}},
        "importance": {"type": "string", "enum": ["low", "medium", "high"]},
        "noise_only": {"type": "boolean"},
    },
    "required": ["headline", "summary", "decisions", "action_items", "open_questions",
                 "facts_and_links", "topics", "importance", "noise_only"],
    "additionalProperties": False,
}

WEEK_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string", "description": "One line: the main point of the week"},
        "summary": {"type": "string"},
        "key_decisions": {"type": "array", "items": {"type": "string"}},
        "progress": {"type": "array", "items": {"type": "string"}, "description": "What got done or moved"},
        "still_open": {"type": "array", "items": {"type": "string"}, "description": "Tasks and questions not closed"},
        "topics": {"type": "array", "items": {"type": "string"}},
        "importance": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    "required": ["headline", "summary", "key_decisions", "progress", "still_open", "topics", "importance"],
    "additionalProperties": False,
}

MERGE_NOTE = ("The transcript was too long and was summarized in parts. Below are the partial "
              "summaries (JSON) in chronological order. Merge them into one digest for the whole "
              "day following the same rules; deduplicate items, keep the latest status of each topic.")


class SummaryError(RuntimeError):
    pass


class Summarizer:
    def __init__(self, cfg: Config, client: anthropic.Anthropic | None = None):
        self.cfg = cfg
        self.client = client or anthropic.Anthropic(max_retries=4)
        self.prompt_template = cfg.prompt_path.read_text(encoding="utf-8")
        wp = cfg.weekly_prompt_path
        self.week_template = wp.read_text(encoding="utf-8") if wp.exists() else ""
        self.tz = ZoneInfo(cfg.sync.timezone)
        self.calls = 0

    # -------------------------------------------------------------- hashing
    def input_hash(self, msgs: list[StoredMessage]) -> str:
        h = hashlib.sha256()
        h.update(self.cfg.llm.model.encode())
        h.update(self.prompt_template.encode())
        h.update(json.dumps(SCHEMA, sort_keys=True).encode())
        h.update(f"{self.cfg.llm.redact}|{self.cfg.llm.language}".encode())
        for m in msgs:
            h.update(f"\x1e{m.msg_id}\x1f{m.sender_name}\x1f{m.text}".encode())
        return h.hexdigest()[:20]

    # ----------------------------------------------------------- transcript
    def transcript_lines(self, msgs: list[StoredMessage]) -> tuple[list[str], int]:
        lines, hidden = [], 0
        for m in msgs:
            text = m.text.replace("\r", " ").strip()
            if self.cfg.llm.redact:
                text, n = redact(text)
                hidden += n
            hhmm = datetime.fromisoformat(m.ts_utc).astimezone(self.tz).strftime("%H:%M")
            reply = f" (reply to #{m.reply_to})" if m.reply_to else ""
            lines.append(f"#{m.msg_id} [{hhmm}] {m.sender_name}{reply}: {text}")
        return lines, hidden

    def _chunks(self, lines: list[str]) -> list[str]:
        limit = self.cfg.llm.max_input_chars
        chunks, cur, size = [], [], 0
        for ln in lines:
            ln = ln[:limit // 2]  # a single huge message must not exceed a chunk
            if cur and size + len(ln) > limit:
                chunks.append("\n".join(cur)); cur, size = [], 0
            cur.append(ln); size += len(ln) + 1
        if cur:
            chunks.append("\n".join(cur))
        return chunks

    # ---------------------------------------------------------------- LLM
    def _call(self, system: str, user: str, schema: dict = SCHEMA) -> dict:
        self.calls += 1
        try:
            resp = self.client.messages.create(
                model=self.cfg.llm.model,
                max_tokens=8000,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config={"effort": self.cfg.llm.effort, "format": {"type": "json_schema", "schema": schema}},
            )
        except anthropic.AuthenticationError as e:
            raise SummaryError("Claude API key is missing or invalid (ANTHROPIC_API_KEY)") from e
        except anthropic.RateLimitError as e:
            raise SummaryError("Claude API rate limit (after retries); will retry next run") from e
        except anthropic.APIStatusError as e:
            raise SummaryError(f"Claude API error {e.status_code}") from e
        except anthropic.APIConnectionError as e:
            raise SummaryError("Network error talking to Claude API") from e
        if resp.stop_reason == "refusal":
            raise SummaryError("Model refused to summarize this day")
        if resp.stop_reason == "max_tokens":
            raise SummaryError("Summary was cut off (max_tokens)")
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise SummaryError("Model returned invalid JSON") from e

    def summarize_day(self, chat: ChatInfo, day: str, msgs: list[StoredMessage]) -> tuple[dict, dict]:
        """Return (summary_json, meta). Raises SummaryError on failure."""
        system = self.prompt_template  # plain replace: the prompt may contain other braces
        for key, val in {"chat_title": chat.title, "chat_type": chat.type, "day": day,
                         "language": self.cfg.llm.language}.items():
            system = system.replace("{" + key + "}", val)
        lines, hidden = self.transcript_lines(msgs)
        chunks = self._chunks(lines)
        parts = []
        for i, chunk in enumerate(chunks, 1):
            label = f" (part {i} of {len(chunks)})" if len(chunks) > 1 else ""
            parts.append(self._call(system, f"Transcript of {day}{label}:\n<transcript>\n{chunk}\n</transcript>"))
        if len(parts) == 1:
            result = parts[0]
        else:
            result = self._call(system, MERGE_NOTE + "\n<partials>\n" +
                                json.dumps(parts, ensure_ascii=False) + "\n</partials>")
        return result, {"chunks": len(chunks), "redacted": hidden}

    # ---------------------------------------------------------------- weekly
    def week_hash(self, days: list) -> str:
        """Hash of the daily summaries a weekly digest is built from (+ prompt, model, language)."""
        h = hashlib.sha256()
        h.update(f"{self.cfg.llm.model}|{self.cfg.llm.language}".encode())
        h.update(self.week_template.encode())
        h.update(json.dumps(WEEK_SCHEMA, sort_keys=True).encode())
        for r in sorted(days, key=lambda r: r.day):
            h.update(f"\x1e{r.day}\x1f{r.input_hash}".encode())
        return h.hexdigest()[:20]

    def summarize_week(self, chat: ChatInfo, week: str, days: list) -> dict:
        """Weekly digest built from the week's daily summaries (not from raw messages: cheap)."""
        if not self.week_template:
            raise SummaryError("weekly prompt file not found")
        system = self.week_template
        for key, val in {"chat_title": chat.title, "chat_type": chat.type, "week": week,
                         "language": self.cfg.llm.language}.items():
            system = system.replace("{" + key + "}", val)
        payload = [{"day": r.day, **{k: r.data.get(k) for k in (
            "headline", "summary", "decisions", "action_items", "open_questions", "facts_and_links")}}
            for r in sorted(days, key=lambda r: r.day)]
        user = ("Daily summaries of the week, oldest first:\n<days>\n" +
                json.dumps(payload, ensure_ascii=False, indent=1) + "\n</days>")
        return self._call(system, user, WEEK_SCHEMA)
