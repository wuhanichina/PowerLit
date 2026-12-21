"""Index verbatim Unicode spans. Offset ranges always refer to the original string."""

import re

from .source import Material

WINDOW = 1600
OVERLAP = 160
HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]+")
BREAK = re.compile(r"\r?\n[ \t]*\r?\n+|(?=^#{1,6}[ \t]+)", re.MULTILINE)
HEADER = re.compile(r"^#{1,6}[ \t]+([^\r\n]+)")


def _pairs(match):
    word = match[0]
    parts = [word] if len(word) == 1 else (word[i : i + 2] for i in range(len(word) - 1))
    return " " + " ".join(parts) + " "


def terms(text):
    """Keep unicode61 English tokens and pre-segment Chinese into overlapping pairs."""
    return HAN.sub(_pairs, text)


def _page_map(pages):
    seen = set()
    result = []
    for raw in pages:
        if not isinstance(raw, dict):
            return []
        page = raw.get("page", raw.get("page_number"))
        if page is None and type(raw.get("page_index")) is int:
            page = raw["page_index"] + 1
        body = raw.get("text") or raw.get("content") or raw.get("markdown")
        if type(page) is not int or page < 1 or page in seen or not isinstance(body, str):
            return []
        result.append((page, body))
        seen.add(page)
    return result


def spans(material: Material):
    text = material.text
    pages = _page_map(material.pages)
    start = 0
    section = ""
    paragraph = 0
    for match in (*BREAK.finditer(text), None):
        stop = match.start() if match else len(text)
        raw = text[start:stop]
        offset = start + len(raw) - len(raw.lstrip())
        start = match.end() if match else stop
        body = raw.strip()
        if not body:
            continue
        if heading := HEADER.match(body):
            section = heading[1].strip()[:240]
        paragraph += 1
        for i in range(0, len(body), WINDOW - OVERLAP):
            chunk = body[i : i + WINDOW]
            page = None
            if pages:
                hits = [n for n, t in pages if chunk in t]
                if len(hits) == 1:
                    page = hits[0]
            yield paragraph, section, page, offset + i, offset + i + len(chunk), chunk
            if i + WINDOW >= len(body):
                break
