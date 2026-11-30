"""SPLIT-DA-v1: deterministic, verbatim segmentation of DiagnosisArena "Diagnostic Tests"
fields into held documents (RCA-GOS-EXP-01 v2.0 §12.2).

Rules are syntax only; no medical meaning is used:
- Every document text is one contiguous verbatim slice of the source field (stripped of
  surrounding whitespace and of its own leading list marker). Nothing is rewritten.
- Text format: the field is cut at item markers: "- " followed by an upper-case letter or
  digit, "N. " followed by an upper-case letter, and "* ". A segment that is only a short
  title ending in ":" is a category heading. A "* " sub-item, and a segment starting with
  "Image Title"/"Image Description"/"Image", continue the previous item. A short title
  ending in ":" glued to the end of an item is split off as the next heading.
- Dict format (a Python dict literal): one document per second-level key (or per
  first-level key whose value is not a dict); the slice is the key's own "'key': value"
  text in the source.
- Topics: the item's test name (text before its first ":" when that prefix has at most 8
  words), plus its category heading. An item with no such prefix gets the category
  heading plus its first 4 words, and is listed in the exception ledger.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field

MARKER = re.compile(r"(?:(?<![A-Za-z0-9])-|(?<=[^\s-])-)\s(?=[A-Z0-9])|(?<![\d.])\d{1,2}\.\s+(?=[A-Z])|\*\s")
GLUED_HEADING = re.compile(r"(?:(?<=[a-z0-9)\].%])|(?<=\n))\s*((?:[A-Z][a-z]+)(?:[ /&-][A-Za-z]+){0,5}(?: \([^()]{1,30}\))?):\s*$")
IMAGE_FIELD = re.compile(r"\s*Image (?:Title|Description)\b")
CONTINUATION = re.compile(r"^(Image\b|Image Title|Image Description)", re.I)
VERSION = "SPLIT-DA-v1"


@dataclass
class Doc:
    start: int
    end: int
    category: str
    topics: list[str] = field(default_factory=list)
    rule: str = ""
    name_start: int = 0


def _title(text: str) -> bool:
    t = text.strip()
    return t.endswith(":") and 1 <= len(t[:-1].split()) <= 6 and ":" not in t[:-1]


def _name(text: str) -> str | None:
    cut = IMAGE_FIELD.search(text)
    if cut and cut.start() > 0:
        text = text[:cut.start()] + ":"
    head, sep, _ = text.partition(":")
    return head.strip() if sep and 1 <= len(head.split()) <= 8 else None


def split_text(src: str) -> tuple[list[Doc], list[dict]]:
    cuts = [0] + [m.start() for m in MARKER.finditer(src)] + [len(src)]
    segs = []
    for a, b in zip(cuts, cuts[1:]):
        if b <= a:
            continue
        m = MARKER.match(src, a)
        body_start = m.end() if m else a
        marker = (m.group(0).strip() if m else "")
        segs.append([a, b, body_start, marker])
    docs, exceptions, category, fresh_heading, pending_from = [], [], "", False, None
    for n, (a, b, s, marker) in enumerate(segs):
        next_marker = segs[n + 1][3] if n + 1 < len(segs) else ""
        body = src[s:b]
        if not body.strip():
            continue
        glued = GLUED_HEADING.search(body.rstrip()) if next_marker != "*" else None
        tail_heading = None
        if glued and len(body.strip()) > len(glued.group(0).strip()):
            tail_heading = glued.group(1)
            b = s + glued.start()
            body = src[s:b]
        if _title(body) and next_marker != "*":
            category, fresh_heading = body.strip()[:-1].strip(), True
            pending_from = pending_from if pending_from is not None else a
        elif docs and not fresh_heading and (marker == "*" or CONTINUATION.match(body.strip())):
            docs[-1].end = b
        else:
            docs.append(Doc(s, b, category))
            docs[-1].name_start = s
            if pending_from is not None:          # include the heading(s) just before it, verbatim
                docs[-1].start = pending_from
            docs[-1].rule = "image_fields_only" if CONTINUATION.match(body.strip()) else ""
            fresh_heading, pending_from = False, None
        if tail_heading:
            category, fresh_heading = tail_heading, True
            pending_from = s + glued.start(1)
    out = []
    for d in docs:
        text = src[d.start:d.end].strip()
        if not text:
            continue
        lead = len(src[d.start:d.end]) - len(src[d.start:d.end].lstrip())
        d.start, d.end = d.start + lead, d.start + lead + len(text)
        own = src[max(d.name_start, d.start):d.end].strip()   # the item itself, for its test name
        name = None if d.rule == "image_fields_only" else _name(own)
        if d.rule == "image_fields_only" and d.category:
            d.topics, d.rule = [d.category], "image_fields_only: category heading as name"
        elif name:
            d.topics, d.rule = [name] + ([d.category] if d.category else []), "name_before_colon"
        else:
            d.topics = ([d.category] if d.category else []) + [" ".join(own.split()[:4])]
            d.rule = "no_colon_name: category + first 4 words"
            exceptions.append({"kind": "no_test_name_prefix", "start": d.start, "text_head": text[:80]})
        out.append(d)
    return out, exceptions


def _span_of_key(src: str, key: str, start: int) -> tuple[int, int] | None:
    for quote in ("'", '"'):
        token = f"{quote}{key}{quote}:"
        i = src.find(token, start)
        if i < 0:
            continue
        j, depth, q = i + len(token), 0, None
        while j < len(src):
            c = src[j]
            if q:
                if c == "\\":
                    j += 2
                    continue
                if c == q:
                    q = None
            elif c in "'\"":
                q = c
            elif c in "{[(":
                depth += 1
            elif c in "}])":
                if depth == 0:
                    return i, j
                depth -= 1
            elif c == "," and depth == 0:
                return i, j
            j += 1
        return i, len(src)
    return None


def split_dict(src: str) -> tuple[list[Doc], list[dict]]:
    data = ast.literal_eval(src.strip())
    docs, exceptions, pos = [], [], 0
    for k1, v1 in data.items():
        span1 = _span_of_key(src, str(k1), pos)
        if span1 is None:
            exceptions.append({"kind": "key_not_found", "key": str(k1)})
            continue
        if isinstance(v1, dict):
            inner = span1[0]
            for k2 in v1:
                span2 = _span_of_key(src, str(k2), inner)
                if span2 is None or span2[0] > span1[1]:
                    exceptions.append({"kind": "key_not_found", "key": f"{k1}/{k2}"})
                    continue
                first = not any(d.category == str(k1) for d in docs)
                docs.append(Doc(span1[0] if first else span2[0], span2[1], str(k1), [str(k2), str(k1)],
                                "dict_second_level_key" + (" (slice includes the parent key)" if first else "")))
                inner = span2[1]
        else:
            docs.append(Doc(span1[0], span1[1], "", [str(k1)], "dict_first_level_key"))
        pos = span1[1]
    return docs, exceptions


def split(src: str) -> tuple[list[Doc], list[dict], str]:
    text = src or ""
    if text.strip().startswith("{"):
        try:
            docs, exc = split_dict(text)
            return docs, exc, "dict"
        except (ValueError, SyntaxError):
            pass
    docs, exc = split_text(text)
    return docs, exc, "text"


def coverage(src: str, docs: list[Doc]) -> dict:
    """Non-whitespace source characters inside exactly one document, and outside any."""
    owner = [0] * len(src)
    for d in docs:
        for i in range(d.start, d.end):
            owner[i] += 1
    nonspace = [i for i, c in enumerate(src) if not c.isspace()]
    return {"nonspace_chars": len(nonspace), "in_one_doc": sum(owner[i] == 1 for i in nonspace),
            "in_two_plus": sum(owner[i] > 1 for i in nonspace),
            "outside": "".join(src[i] for i in nonspace if owner[i] == 0)}
