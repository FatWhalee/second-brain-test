"""Mask sensitive values before text leaves the machine (LLM call).

Local SQLite keeps the original text (it never leaves the machine); summaries are
built from redacted text, so Notion never receives these values either.
"""

from __future__ import annotations

import re

_PATTERNS: list[tuple[str, re.Pattern]] = [
    # API keys / tokens with well-known shapes
    ("token", re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
                         r"|xox[abpr]-[A-Za-z0-9\-]{10,}|AKIA[0-9A-Z]{16}|secret_[A-Za-z0-9]{20,}|ntn_[A-Za-z0-9]{20,})")),
    ("token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{35}\b")),  # Telegram bot token
    ("email", re.compile(r"\b[\w.+\-]+@[\w\-]+\.[\w.\-]+\b")),
    ("iban", re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}(?:\s?[A-Z0-9]{1,4})?\b")),
    ("card", re.compile(r"\b(?:\d[ \-]?){12,18}\d\b")),
    ("phone", re.compile(r"(?<![\w/])\+?\d[\d\s\-()]{8,16}\d(?![\w/])")),
]


# Dates and amounts with thousand separators look like phone numbers; keep them.
_NOT_PHONE = re.compile(r"\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4}|^\d{1,3}(?: \d{3})+$")


def _looks_like_phone(raw: str, digits: str) -> bool:
    """International (+...) or national (0XXXXXXXXX) numbers; not dates, amounts, ids."""
    if _NOT_PHONE.search(raw) or not 10 <= len(digits) <= 15:
        return False
    return raw.startswith("+") or (digits[0] == "0" and len(digits) == 10) or digits.startswith("380")


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def redact(text: str) -> tuple[str, int]:
    """Return (redacted_text, number_of_replacements)."""
    count = 0

    def sub(kind: str):
        def _f(m: re.Match) -> str:
            nonlocal count
            raw = m.group(0)
            digits = re.sub(r"\D", "", raw)
            if kind == "card" and not (13 <= len(digits) <= 19 and _luhn_ok(digits)):
                return raw
            if kind == "phone" and not _looks_like_phone(raw.strip(), digits):
                return raw
            count += 1
            return f"[{kind} hidden]"
        return _f

    for kind, pat in _PATTERNS:
        text = pat.sub(sub(kind), text)
    return text, count
