"""Configuration: non-secret settings from config.yaml, secrets from .env / environment."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv


@dataclass
class ChatsCfg:
    include: list = field(default_factory=list)
    include_types: list = field(default_factory=list)
    exclude: list = field(default_factory=list)
    send_allowlist: list = field(default_factory=list)
    read_any_chat: bool = False


@dataclass
class SyncCfg:
    timezone: str = "Europe/Kyiv"
    backfill_days: int = 2
    batch_size: int = 200
    edit_window: int = 50
    summarize_open_day: bool = True
    lock_ttl_seconds: int = 900


@dataclass
class SchedulerCfg:
    enabled: bool = True
    interval_minutes: int = 30


@dataclass
class LLMCfg:
    model: str = "claude-haiku-5-5"
    effort: str = "low"
    language: str = "English"
    prompt_file: str = "prompts/daily_summary.md"
    max_input_chars: int = 60000
    redact: bool = True


@dataclass
class WeeklyCfg:
    enabled: bool = True
    include_current_week: bool = True  # keep refreshing the running week as days change
    prompt_file: str = "prompts/weekly_summary.md"


@dataclass
class NoiseCfg:
    skip_bots: bool = True
    keep_files: bool = True
    ack_words: list = field(default_factory=lambda: ["ок", "ok", "+", "👍"])


@dataclass
class SinksCfg:
    enabled: list = field(default_factory=lambda: ["markdown"])
    markdown_dir: str = "data/summaries"


@dataclass
class Secrets:
    tg_api_id: int | None = None
    tg_api_hash: str | None = None
    notion_token: str | None = None
    notion_database_id: str | None = None

    def __repr__(self) -> str:  # never leak secrets into logs/tracebacks
        return "Secrets(<redacted>)"


@dataclass
class Config:
    base_dir: Path
    data_dir: Path
    chats: ChatsCfg
    sync: SyncCfg
    scheduler: SchedulerCfg
    llm: LLMCfg
    weekly: WeeklyCfg
    noise: NoiseCfg
    sinks: SinksCfg
    secrets: Secrets

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.sqlite3"

    @property
    def session_path(self) -> Path:
        return self.data_dir / "telegram.session"

    @property
    def prompt_path(self) -> Path:
        return self.resolve(self.llm.prompt_file)

    @property
    def weekly_prompt_path(self) -> Path:
        return self.resolve(self.weekly.prompt_file)

    @property
    def notion_layout_path(self) -> Path:
        """Ids of the Notion databases/pages created by `tgbrain notion-setup` (not secret)."""
        return self.data_dir / "notion.json"

    @property
    def markdown_dir(self) -> Path:
        return self.resolve(self.sinks.markdown_dir)

    def resolve(self, p: str | Path) -> Path:
        p = Path(p)
        return p if p.is_absolute() else (self.base_dir / p)


def _section(cls, raw: dict | None):
    raw = raw or {}
    # A key left empty in YAML (e.g. "include:" with only comments) means "use the default".
    known = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__ and v is not None}
    unknown = set(raw) - set(cls.__dataclass_fields__)
    if unknown:
        raise ValueError(f"Unknown keys in config section {cls.__name__}: {sorted(unknown)}")
    return cls(**known)


def load_config(path: str | Path | None = None) -> Config:
    """Load config.yaml (or TGBRAIN_CONFIG) and the .env next to it."""
    path = Path(path or os.environ.get("TGBRAIN_CONFIG") or "config.yaml").resolve()
    base = path.parent
    load_dotenv(base / ".env", override=False)
    raw = {}
    if path.exists():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    elif os.environ.get("TGBRAIN_CONFIG"):
        raise FileNotFoundError(f"Config not found: {path}")

    api_id = os.environ.get("TG_API_ID", "").strip()
    secrets = Secrets(
        tg_api_id=int(api_id) if api_id.isdigit() else None,
        tg_api_hash=os.environ.get("TG_API_HASH", "").strip() or None,
        notion_token=os.environ.get("NOTION_TOKEN", "").strip() or None,
        notion_database_id=os.environ.get("NOTION_DATABASE_ID", "").strip() or None,
    )
    data_dir = Path(raw.get("data_dir", "data"))
    data_dir = data_dir if data_dir.is_absolute() else base / data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    return Config(
        base_dir=base,
        data_dir=data_dir,
        chats=_section(ChatsCfg, raw.get("chats")),
        sync=_section(SyncCfg, raw.get("sync")),
        scheduler=_section(SchedulerCfg, raw.get("scheduler")),
        llm=_section(LLMCfg, raw.get("llm")),
        weekly=_section(WeeklyCfg, raw.get("weekly")),
        noise=_section(NoiseCfg, raw.get("noise")),
        sinks=_section(SinksCfg, raw.get("sinks")),
        secrets=secrets,
    )
