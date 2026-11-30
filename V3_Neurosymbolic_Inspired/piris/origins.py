"""Origin records: where a document says it comes from.

A recap that says "Prepared from workshop record VAL-17" is not a second source for what
VAL-17 says. The model, reading each document at Intake, copies every sentence in which
the document says it was prepared from another document, with the identifiers it names.
Code keeps the books: a sentence is kept only when it occurs word for word in the
document and each identifier occurs word for word in the sentence. Matching an
identifier to the document that carries it is done over the whole case each time it is
asked, so the answer does not depend on which document arrived first: a recap that
arrives before its original stays unresolved until the original arrives.

The map this produces is ``derived material -> original material``, the shape
``cferp.status`` takes as ``origins``. A material with no origin sentence is left out of
the map, so the status view shows that its independence is assumed, not known.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping


@dataclass(frozen=True, slots=True)
class OriginStatement:
    material_id: str
    quote: str
    start_offset: int
    identifiers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class OriginMap:
    origins: dict[str, str] = field(default_factory=dict)
    statements: tuple[OriginStatement, ...] = ()
    # (material_id, identifier) pairs that no document in the case carries yet
    unresolved: tuple[tuple[str, str], ...] = ()
    # (material_id, identifier, candidates) when more than one document carries it
    ambiguous: tuple[tuple[str, str, tuple[str, ...]], ...] = ()
    # origin sentences that name no identifier, so they cannot be matched
    unnamed: tuple[OriginStatement, ...] = ()


def checked_statements(material_id: str, text: str, rows: Any) -> tuple[tuple[OriginStatement, ...], list[str]]:
    """Keep the model's origin sentences that are copied word for word; say why others were dropped."""
    kept: list[OriginStatement] = []
    dropped: list[str] = []
    if not isinstance(rows, (list, tuple)):
        return (), (["origins must be a list"] if rows is not None else [])
    for row in rows[:10]:
        if isinstance(row, OriginStatement):
            row = {"quote": row.quote, "identifiers": list(row.identifiers)}
        quote = row.get("quote") if isinstance(row, Mapping) else None
        identifiers = row.get("identifiers", []) if isinstance(row, Mapping) else None
        if not isinstance(quote, str) or not quote.strip() or not isinstance(identifiers, list) \
                or not all(isinstance(i, str) and i.strip() for i in identifiers):
            dropped.append("origin entry needs a quote and a list of identifiers")
            continue
        quote = quote.strip()
        start = text.find(quote)
        if start < 0:
            dropped.append("origin quote is not word for word in the document")
            continue
        missing = [i for i in identifiers if i.strip() not in quote]
        if missing:
            dropped.append("origin identifier not in its quote: " + ", ".join(missing))
            continue
        kept.append(OriginStatement(material_id, quote, start,
                                    tuple(dict.fromkeys(i.strip().upper() for i in identifiers))))
    return tuple(kept), dropped


def _carries(text: str, identifier: str, skip: Iterable[OriginStatement]) -> bool:
    """True when the identifier occurs in the text outside the document's own origin sentences."""
    pattern = re.compile(r"(?<![\w-])" + re.escape(identifier) + r"(?![\w-])", re.IGNORECASE)
    spans = [(s.start_offset, s.start_offset + len(s.quote)) for s in skip]
    return any(not any(a <= m.start() < b for a, b in spans) for m in pattern.finditer(text))


def resolve_origins(texts: Mapping[str, str],
                    statements: Mapping[str, Iterable[OriginStatement]] | None = None) -> OriginMap:
    """Match each origin identifier to the one other document that carries it."""
    given = statements or {}
    statements = {mid: tuple(given.get(mid, ())) for mid in texts}
    origins: dict[str, str] = {}
    unresolved, ambiguous, unnamed = [], [], []
    for mid, own in statements.items():
        for statement in own:
            if not statement.identifiers:
                unnamed.append(statement)
            for identifier in statement.identifiers:
                candidates = tuple(sorted(other for other, text in texts.items()
                                          if other != mid and _carries(text, identifier, statements[other])))
                if not candidates:
                    unresolved.append((mid, identifier))
                elif len(candidates) > 1:
                    ambiguous.append((mid, identifier, candidates))
                elif mid not in origins:
                    origins[mid] = candidates[0]
                elif origins[mid] != candidates[0]:
                    ambiguous.append((mid, identifier, tuple(sorted({origins[mid], candidates[0]}))))
    return OriginMap(origins, tuple(s for own in statements.values() for s in own),
                     tuple(unresolved), tuple(ambiguous), tuple(unnamed))


def material_text(material) -> str:
    text = material.extraction.text if material.extraction is not None else ""
    return text or material.content.decode("utf-8", errors="replace")


def case_origins(materials: Iterable) -> OriginMap:
    """Origins over a case's current materials. A version replaced by a revision is left out."""
    materials = tuple(materials)
    replaced = {m.revision_of for m in materials if m.revision_of}
    current = [m for m in materials if m.material_id not in replaced]
    return resolve_origins({m.material_id: material_text(m) for m in current},
                           {m.material_id: m.origin_statements for m in current})
