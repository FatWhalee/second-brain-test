"""Rule-based noise filter: cheap, deterministic, runs before any LLM call.

Noise is *marked* (is_noise=1), never dropped, so rules can be changed later and
days re-summarized (`tgbrain resummarize`) without refetching from Telegram.
"""

from __future__ import annotations

import re
import unicodedata

from .config import NoiseCfg
from .models import Message

_WORD = re.compile(r"\w", re.UNICODE)


def _is_symbols_only(text: str) -> bool:
    """True for emoji / punctuation / whitespace only ("👍👍", "!!!", "...")."""
    return not _WORD.search(text) and all(
        unicodedata.category(ch)[0] in "PSZC" or ch in "‍️" for ch in text)


def is_noise(m: Message, cfg: NoiseCfg) -> bool:
    if m.kind in ("service", "sticker"):
        return True
    if cfg.skip_bots and m.is_bot:
        return True
    if m.kind == "file" and cfg.keep_files:
        return False
    text = (m.text or "").strip()
    if m.kind == "media" and text.startswith("[") and text.endswith("]"):
        return True  # a photo/video/voice without caption: nothing for a text summary
    if not text or _is_symbols_only(text):
        return True
    norm = text.lower().strip(" .!?,)(")
    return norm in {w.lower() for w in cfg.ack_words}
