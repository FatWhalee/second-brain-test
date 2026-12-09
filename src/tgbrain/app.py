"""Wiring: build the engine from config. One place to swap source, LLM or sinks."""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from .config import Config, load_config
from .sinks import build_sinks
from .store import Store
from .summarizer import Summarizer
from .sync import SyncEngine


def setup_logging(cfg: Config, verbose: bool = False) -> None:
    """Logs go to stderr (stdout is the MCP channel) and to data/logs/tgbrain.log.
    Only ids and counts are logged; never message text, tokens or the session."""
    logs = cfg.data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.handlers.clear()
    for h in (logging.StreamHandler(sys.stderr),
              RotatingFileHandler(logs / "tgbrain.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")):
        h.setFormatter(fmt)
        root.addHandler(h)
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for noisy in ("telethon", "httpx", "httpcore", "anthropic", "mcp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def build_engine(cfg: Config | None = None, with_llm: bool = True, with_sinks: bool = True) -> SyncEngine:
    from .sources.telegram import TelegramSource

    cfg = cfg or load_config()
    store = Store(cfg.db_path, cfg.sync.timezone)
    source = TelegramSource(cfg.secrets.tg_api_id, cfg.secrets.tg_api_hash, cfg.session_path)
    summarizer = Summarizer(cfg) if with_llm else None
    return SyncEngine(cfg, store, source, summarizer, build_sinks(cfg) if with_sinks else [])
