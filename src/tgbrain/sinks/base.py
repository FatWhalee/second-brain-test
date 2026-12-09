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

    @abstractmethod
    def upsert(self, rec: SummaryRecord, external_id: str | None) -> str:
        """Create or update the summary; return its external id (page id, file path...)."""

    def count_by_key(self) -> dict[str, int] | None:
        """Optional: how many objects exist per key (for `tgbrain verify`)."""
        return None


def render_lines(rec: SummaryRecord) -> list[tuple[str, str]]:
    """Summary as (style, text) pairs shared by text-like sinks."""
    d = rec.data
    out: list[tuple[str, str]] = [("h", "Summary"), ("p", d.get("summary", ""))]
    sections = [
        ("Decisions", [("bullet", x) for x in d.get("decisions", [])]),
        ("Tasks", [("todo", _task(t)) for t in d.get("action_items", [])]),
        ("Open questions", [("bullet", x) for x in d.get("open_questions", [])]),
        ("Facts and links", [("bullet", x) for x in d.get("facts_and_links", [])]),
    ]
    for title, items in sections:
        if items:
            out.append(("h", title))
            out.extend(items)
    out.append(("note", f"{rec.msg_count} messages, {rec.noise_count} filtered as noise · model {rec.model}"))
    return out


def _task(t: dict) -> str:
    extra = ", ".join(x for x in (t.get("owner") and f"owner: {t['owner']}", t.get("due") and f"due: {t['due']}") if x)
    return f"{t.get('task', '')}" + (f" ({extra})" if extra else "")
