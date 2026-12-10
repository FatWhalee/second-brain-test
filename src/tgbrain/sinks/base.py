from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import SummaryRecord

IMPORTANCE_ICON = {"high": "🔴", "medium": "🟡", "low": "⚪"}


class Sink(ABC):
    """A destination for summaries. Contract: upsert must be idempotent per record.key.

    `external_id` is what this sink returned last time for the same key (or None).
    The sink must update that object instead of creating a new one, and must also
    cope with external_id being lost (crash after create): look the key up first.
    Records are daily (rec.kind == "day") or weekly (rec.kind == "week").
    """

    name = "sink"
    language = "English"  # headings language; set from llm.language by build_sinks

    @abstractmethod
    def upsert(self, rec: SummaryRecord, external_id: str | None) -> str:
        """Create or update the summary; return its external id (page id, file path...)."""

    def remove(self, external_id: str) -> None:
        """Optional: take down an object this sink made earlier (a day that turned out to be noise)."""

    def finalize(self, store, today: str) -> bool:
        """Optional: refresh an overview after deliveries. Return True if something was written."""
        return False

    def count_by_key(self) -> dict[str, int] | None:
        """Optional: how many objects exist per key (for `tgbrain verify`)."""
        return None


LABELS = {
    "english": {
        "summary": "Summary", "decisions": "Decisions", "tasks": "Tasks", "questions": "Open questions",
        "facts": "Facts and links", "owner": "owner", "due": "due", "details": "Details",
        "note": "{n} messages, {noise} filtered as noise · model {model}",
        "tracked": "Also in the Tasks database, where they can be checked off.",
        "key_decisions": "Key decisions", "progress": "Progress", "still_open": "Still open",
        "week_note": "Built from {n} daily summaries · model {model}", "topics": "Topics",
        "overview": "Overview", "updated": "updated", "whats_new": "What's new (last 7 days)",
        "open_tasks": "Open tasks", "recent_decisions": "Decisions (last 7 days)",
        "weekly": "Weekly digests", "nothing": "Nothing yet.",
        "regenerated": "This block is rebuilt automatically after each sync; edits inside it are overwritten.",
    },
    "ukrainian": {
        "summary": "Підсумок", "decisions": "Рішення", "tasks": "Задачі", "questions": "Відкриті питання",
        "facts": "Факти та посилання", "owner": "відповідальний", "due": "термін", "details": "Деталі",
        "note": "повідомлень: {n}, відсіяно як шум: {noise} · модель {model}",
        "tracked": "Також у базі «Tasks», де їх можна відмічати.",
        "key_decisions": "Головні рішення", "progress": "Що зроблено", "still_open": "Що лишилось відкритим",
        "week_note": "Зібрано з денних підсумків: {n} · модель {model}", "topics": "Теми",
        "overview": "Огляд", "updated": "оновлено", "whats_new": "Що нового (останні 7 днів)",
        "open_tasks": "Відкриті задачі", "recent_decisions": "Рішення (останні 7 днів)",
        "weekly": "Тижневі підсумки", "nothing": "Поки нічого.",
        "regenerated": "Цей блок перебудовується автоматично після кожної синхронізації; правки в ньому перезапишуться.",
    },
}


def labels(language: str) -> dict:
    """Add a language by adding an entry to LABELS; unknown languages fall back to English."""
    return LABELS.get(language.strip().lower(), LABELS["english"])


def task_line(t: dict, L: dict) -> str:
    due = t.get("due_date") or t.get("due")
    extra = ", ".join(x for x in (t.get("owner") and f"{L['owner']}: {t['owner']}", due and f"{L['due']}: {due}") if x)
    return f"{t.get('task', '')}" + (f" ({extra})" if extra else "")


def render_lines(rec: SummaryRecord, language: str = "English") -> list[tuple[str, str]]:
    """Summary as (style, text) pairs for text-like sinks, headings in the summary language."""
    L = labels(language)
    d = rec.data
    if rec.kind == "week":
        sections = [
            (L["key_decisions"], [("bullet", x) for x in d.get("key_decisions", [])]),
            (L["progress"], [("bullet", x) for x in d.get("progress", [])]),
            (L["still_open"], [("bullet", x) for x in d.get("still_open", [])]),
        ]
        note = L["week_note"].format(n=rec.msg_count, model=rec.model)
    else:
        sections = [
            (L["decisions"], [("bullet", x) for x in d.get("decisions", [])]),
            (L["tasks"], [("todo", task_line(t, L)) for t in d.get("action_items", [])]),
            (L["questions"], [("bullet", x) for x in d.get("open_questions", [])]),
            (L["facts"], [("bullet", x) for x in d.get("facts_and_links", [])]),
        ]
        note = L["note"].format(n=rec.msg_count, noise=rec.noise_count, model=rec.model)
    out: list[tuple[str, str]] = [("h", L["summary"]), ("p", d.get("summary", ""))]
    for title, items in sections:
        if items:
            out.append(("h", title))
            out.extend(items)
    out.append(("note", note))
    return out
