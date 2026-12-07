from __future__ import annotations

import re

_MARKDOWN_CHARS = r"_*\[~`>#=|\\"
_MD_RE = re.compile(f"([{re.escape(_MARKDOWN_CHARS)}])")
_URL_RE = re.compile(r"(https?://\S+)")


def escape_markdown(text: str) -> str:
    """Escape Discord markdown characters while preserving clickable URLs."""
    if not text:
        return text
    parts = _URL_RE.split(text)
    for i in range(0, len(parts), 2):
        parts[i] = _MD_RE.sub(r"\\\1", parts[i])
    return "".join(parts)


def truncate(text: str, limit: int) -> str:
    if not text or len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)].rstrip() + "…"
