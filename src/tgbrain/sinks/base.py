from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import SummaryRecord


class Sink(ABC):
    """A destination for summaries. Contract: upsert must be idempotent per record.key.

    `external_id` is what this sink returned last time for the same key (or None).
    The sink must update that object instead of creating a new one, and must also
    cope with external_id being lost (crash after create): look the key up first.
    """

    name = "sink"
    language = "English"  # headings language; set from llm.language by build_sinks

    @abstractmethod
    def upsert(self, rec: SummaryRecord, external_id: str | None) -> str:
        """Create or update the summary; return its external id (page id, file path...)."""

    def count_by_key(self) -> dict[str, int] | None:
        """Optional: how many objects exist per key (for `tgbrain verify`)."""
        return None


def render_lines(rec: SummaryRecord, language: str = "English") -> list[tuple[str, str]]:
    """Summary as (style, text) pairs shared by text-like sinks, headings in the summary language."""
    L = labels(language)
    d = rec.data
    out: list[tuple[str, str]] = [("h", L["summary"]), ("p", d.get("summary", ""))]
    sections = [
        (L["decisions"], [("bullet", x) for x in d.get("decisions", [])]),
        (L["tasks"], [("todo", _task(t, L)) for t in d.get("action_items", [])]),
        (L["questions"], [("bullet", x) for x in d.get("open_questions", [])]),
        (L["facts"], [("bullet", x) for x in d.get("facts_and_links", [])]),
    ]
    for title, items in sections:
        if items:
            out.append(("h", title))
            out.extend(items)
    out.append(("note", L["note"].format(n=rec.msg_count, noise=rec.noise_count, model=rec.model)))
    return out


LABELS = {
    "english": {"summary": "Summary", "decisions": "Decisions", "tasks": "Tasks", "questions": "Open questions",
                "facts": "Facts and links", "owner": "owner", "due": "due",
                "note": "{n} messages, {noise} filtered as noise · model {model}"},
    "ukrainian": {"summary": "Підсумок", "decisions": "Рішення", "tasks": "Задачі", "questions": "Відкриті питання",
                  "facts": "Факти та посилання", "owner": "відповідальний", "due": "термін",
                  "note": "повідомлень: {n}, відсіяно як шум: {noise} · модель {model}"},
}


def labels(language: str) -> dict:
    """Add a language by adding an entry to LABELS; unknown languages fall back to English."""
    return LABELS.get(language.strip().lower(), LABELS["english"])


def _task(t: dict, L: dict) -> str:
    extra = ", ".join(x for x in (t.get("owner") and f"{L['owner']}: {t['owner']}",
                                  t.get("due") and f"{L['due']}: {t['due']}") if x)
    return f"{t.get('task', '')}" + (f" ({extra})" if extra else "")
