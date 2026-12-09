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
            from .notion import NotionSink
            if not cfg.secrets.notion_token or not cfg.secrets.notion_database_id:
                raise RuntimeError("Notion sink enabled but NOTION_TOKEN / NOTION_DATABASE_ID are not set "
                                   "(run `tgbrain notion-setup --parent <page>` first)")
            sinks.append(NotionSink(cfg.secrets.notion_token, cfg.secrets.notion_database_id))
        else:
            raise ValueError(f"Unknown sink: {name}")
    for s in sinks:
        s.language = cfg.llm.language
    return sinks


__all__ = ["Sink", "build_sinks"]
