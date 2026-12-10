"""Markdown files: data/summaries/<chat>/<YYYY-MM-DD>.md (works with Obsidian, any editor, git)."""

from __future__ import annotations

import os
import re
from pathlib import Path

from ..models import SummaryRecord
from .base import Sink, render_lines


def _slug(s: str) -> str:
    s = re.sub(r"[^\w\- ]+", "", s, flags=re.UNICODE).strip().replace(" ", "_")
    return s[:60] or "chat"


class MarkdownSink(Sink):
    name = "markdown"

    def __init__(self, root: Path):
        self.root = Path(root)

    def path_for(self, rec: SummaryRecord) -> Path:
        name = f"{rec.day}.md" if rec.kind == "day" else f"week-{rec.day}.md"
        return self.root / f"{_slug(rec.chat_title)}_{abs(rec.chat_id)}" / name

    def upsert(self, rec: SummaryRecord, external_id: str | None) -> str:
        # Deterministic path = idempotent by construction; keep the old path if the chat was renamed.
        path = Path(external_id) if external_id and Path(external_id).exists() else self.path_for(rec)
        path.parent.mkdir(parents=True, exist_ok=True)
        d = rec.data
        md = [
            "---",
            f"chat: \"{rec.chat_title}\"",
            f"chat_id: {rec.chat_id}",
            f"date: {rec.day}",
            f"importance: {d.get('importance', '')}",
            f"topics: [{', '.join(d.get('topics', []))}]",
            f"key: \"{rec.key}\"",
            f"kind: {rec.kind}",
            "---",
            f"# {rec.chat_title} — {rec.day}" + (" (week)" if rec.kind == "week" else ""),
            "",
            f"**{d.get('headline', '')}**",
            "",
        ]
        for style, text in render_lines(rec, self.language):
            md.append({"h": f"\n## {text}", "p": text, "bullet": f"- {text}",
                       "todo": f"- [ ] {text}", "note": f"\n_{text}_"}[style])
        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join(md) + "\n", encoding="utf-8")
        os.replace(tmp, path)  # atomic: a crash never leaves a half-written file
        return str(path)

    def remove(self, external_id: str) -> None:
        if os.path.exists(external_id):
            os.remove(external_id)

    def count_by_key(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for f in self.root.glob("*/*.md"):
            for line in f.read_text(encoding="utf-8").splitlines()[:10]:
                if line.startswith("key:"):
                    k = line.split(":", 1)[1].strip().strip('"')
                    counts[k] = counts.get(k, 0) + 1
        return counts
