"""Continuous, verbatim character ranges with M14 original-fragment locations."""

import json
from collections import OrderedDict
from itertools import chain
from threading import Lock
from typing import NamedTuple

from powerlit_mcp.chunker import BREAK, HEADER, OVERLAP, WINDOW
from powerlit_mcp.source import canonical, digest

STEP = WINDOW - OVERLAP
MAX_CHARS = 65536
MAX_LOCATIONS = 1024
MAX_BYTES = 850 * 1024


class _Paragraph(NamedTuple):
    start: int
    end: int
    next_offset: int
    number: int
    first_part: int
    heading: tuple[int, int]


# A sequential reader can resume inside a long paragraph. Retain only offsets,
# never the text, headings, page map, user or authorization state.
_last = OrderedDict()
_lock = Lock()


def _paragraphs(text, resume):
    offset, number, part, heading = 0, 0, 1, (0, 0)
    if resume:
        yield resume
        offset, number, heading = resume.next_offset, resume.number, resume.heading
        part = resume.first_part + _windows(resume.end - resume.start)

    # Use the chunker's exact break and strip rules, streaming matches so a
    # large paper does not allocate a list of all paragraphs or a copy per span.
    for boundary in chain(BREAK.finditer(text, offset), (None,)):
        end = boundary.start() if boundary else len(text)
        raw = text[offset:end]
        start = offset + len(raw) - len(raw.lstrip())
        offset = boundary.end() if boundary else end
        body = raw.strip()
        if not body:
            continue
        if match := HEADER.match(body):
            heading = start + match.start(1), start + match.end(1)
        number += 1
        yield _Paragraph(start, start + len(body), offset, number, part, heading)
        part += _windows(len(body))


def _windows(length):
    return 1 + max(0, (length - WINDOW + STEP - 1) // STEP)


def _locations(text, pages, token, start, stop, checksum):
    with _lock:
        resume = _last.get(checksum)
    if resume and resume.start > start:
        resume = None

    # Budget against ASCII-escaped JSON too, including non-BMP characters.
    # Reserve 4 KiB for page-level fields, punctuation and the two digests.
    budget = MAX_BYTES - 4096 - len(json.dumps(text[start:stop]))
    locations = []
    checkpoint = None
    for par in _paragraphs(text, resume):
        if par.start >= stop:
            break
        checkpoint = par
        if par.end <= start:
            continue
        a, b = par.heading
        section = text[a:b].strip()[:240] or "Body"
        # The earlier window owns the overlap, including when a request
        # starts in the middle of it. Whitespace gaps have no fragment ID.
        first = max(0, (start - par.start - WINDOW) // STEP + 1)
        for index in range(first, _windows(par.end - par.start)):
            window = par.start + index * STEP
            lo = max(start, window + (OVERLAP if index else 0))
            if lo >= stop:
                break
            hi = min(stop, par.end, window + WINDOW)
            part = par.first_part + index
            number = pages.get(str(part))
            row = {
                "part": part,
                "paragraph": par.number,
                "section": section,
                "page": number if type(number) is int and number > 0 else None,
                "char_range": [lo, hi],
                "fragment_id": f"{token}.{part}",
            }
            budget -= len(json.dumps(row)) + 2
            if budget < 0 or len(locations) == MAX_LOCATIONS:
                stop = lo
                break
            locations.append(row)
        if par.end >= stop:
            break
    if checkpoint:
        with _lock:
            _last[checksum] = checkpoint
            _last.move_to_end(checksum)
            if len(_last) > 32:
                _last.popitem(last=False)
    return locations, stop


def page(doc, paper_id, version, start, limit):
    """Read from a zero-based Unicode offset. Continue at char_range[1]."""
    text = doc["text"]
    if type(start) is not int or not 0 <= start <= len(text):
        raise ValueError("invalid_start")
    if type(limit) is not int or not 1 <= limit <= MAX_CHARS:
        raise ValueError("invalid_limit")

    checksum = digest(text.encode())
    token = digest(canonical([1, paper_id, "original", version]))
    stop = min(len(text), start + limit)
    locations, stop = _locations(text, doc["pages"], token, start, stop, checksum)
    chunk = text[start:stop]
    return {
        "text": chunk,
        "char_range": [start, stop],
        "total_chars": len(text),
        "text_sha256": checksum,
        "chunk_sha256": digest(chunk.encode()),
        "locations": locations,
        "done": stop == len(text),
    }
