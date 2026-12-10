"""Sinks: where summaries end up. Add one by subclassing Sink and registering it in build_sinks."""

from __future__ import annotations

from ..config import Config
from .base import Sink


def build_sinks(cfg: Config) -> list[Sink]:
    sinks: list[Sink] = []
    for name in cfg.sinks.enabled:
        if name == "markdown":
            from .markdown import MarkdownSink
            sinks.append(MarkdownSink(cfg.markdown_dir))
        elif name == "notion":
            from .notion import NotionLayout, NotionSink
            layout = NotionLayout.load(cfg.notion_layout_path) or NotionLayout(days_db=cfg.secrets.notion_database_id)
            if not cfg.secrets.notion_token or not layout.days_db:
                raise RuntimeError("Notion sink enabled but not set up: put NOTION_TOKEN in .env and run "
                                   "`tgbrain notion-setup --parent <page>`")
            sinks.append(NotionSink(cfg.secrets.notion_token, layout))
        else:
            raise ValueError(f"Unknown sink: {name}")
    for s in sinks:
        s.language = cfg.llm.language
    return sinks


__all__ = ["Sink", "build_sinks"]
