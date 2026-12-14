"""Text normalization and HTML-to-text helpers."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser


_CORP_SUFFIXES = frozenset({
    "inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation",
    "co", "company", "plc", "gmbh", "pte", "pvt", "technologies", "technology",
    "labs", "systems", "solutions",
})

_WHITESPACE_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^\w\s]")


class _HTMLTextExtractor(HTMLParser):
    """Minimal stdlib HTML parser that strips script/style tags and extracts text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower in ("script", "style", "head"):
            self._skip_depth += 1
        elif tag_lower in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4"):
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower in ("script", "style", "head") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        return clean_whitespace(html.unescape(raw))


def html_to_text(raw_html: str) -> str:
    """Convert an HTML email body into readable plain text."""
    if not raw_html:
        return ""
    parser = _HTMLTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.get_text()


def clean_whitespace(text: str) -> str:
    """Collapse repeated whitespace while keeping line breaks tidy."""
    lines = [_WHITESPACE_RE.sub(" ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def normalize_company(name: str | None) -> str:
    """Normalize a company name for conservative matching."""
    if not name:
        return ""
    cleaned = _PUNCT_RE.sub(" ", name.lower())
    tokens = [tok for tok in cleaned.split() if tok and tok not in _CORP_SUFFIXES]
    return " ".join(tokens) if tokens else " ".join(cleaned.split())


def normalize_role(role: str | None) -> str:
    """Normalize a job title/role for conservative matching."""
    if not role:
        return ""
    cleaned = _PUNCT_RE.sub(" ", role.lower())
    return " ".join(cleaned.split())
