"""Belief state for the Graph-of-States Lead loop: hypotheses in levels, one focus, and
fixed rules for when to stay, drill down or backtrack.

Adapted from Graph of States (Luo et al., ICML 2026; arXiv 2603.21250). The model gives
every judgment: each hypothesis, its confidence and its reasons. This module only keeps the
books:

- Level 1 holds broad candidate causes. Refining a hypothesis adds finer children one
  level down, each linked to its parent.
- The focus is the open hypothesis with the highest confidence at the current level (ties
  go to the one added first).
- Backtrack: if an ancestor of the focus is no longer the top open hypothesis at its own
  level, every hypothesis below that level is pruned and the search returns there.
- Drill down: when the focus leads the runner-up at its level by at least ``gap`` and has
  at least ``min_support`` documents with a checked "supports" judgment, the model is
  asked whether it is specific enough to answer or should be refined.
- After ``max_rounds`` rounds the model must answer.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from typing import Any


@dataclass(frozen=True, slots=True)
class Hypothesis:
    hypothesis_id: str
    label: str
    level: int
    confidence: float
    parent_id: str | None = None
    why: str = ""
    status: str = "open"        # open | pruned
    pruned_reason: str = ""


@dataclass
class BeliefState:
    gap: float = 0.3
    min_support: int = 2
    max_rounds: int = 4
    level: int = 1
    rounds: int = 0
    hypotheses: dict[str, Hypothesis] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not 0 <= self.gap <= 1 or self.min_support < 0 or self.max_rounds < 1:
            raise ValueError("gap must be in [0, 1], min_support >= 0 and max_rounds >= 1")

    # --- the books ---------------------------------------------------------------
    def add(self, hypothesis_id: str, label: str, level: int, confidence: float,
            parent_id: str | None = None, why: str = "") -> Hypothesis:
        if hypothesis_id in self.hypotheses:
            raise ValueError(f"hypothesis {hypothesis_id} already exists")
        if parent_id is not None and parent_id not in self.hypotheses:
            raise ValueError(f"unknown parent {parent_id}")
        item = Hypothesis(hypothesis_id, label, level, _confidence(confidence), parent_id, why)
        self.hypotheses[hypothesis_id] = item
        return item

    def set_confidence(self, hypothesis_id: str, confidence: float, why: str = "") -> None:
        item = self.hypotheses[hypothesis_id]
        self.hypotheses[hypothesis_id] = replace(item, confidence=_confidence(confidence),
                                                 why=why or item.why)

    def open_at(self, level: int) -> list[Hypothesis]:
        """Open hypotheses at a level, highest confidence first; ties keep the order added."""
        rows = [h for h in self.hypotheses.values() if h.level == level and h.status == "open"]
        return sorted(rows, key=lambda h: -h.confidence)

    def ancestors(self, hypothesis_id: str) -> list[Hypothesis]:
        chain, seen = [], set()
        current = self.hypotheses[hypothesis_id].parent_id
        while current is not None and current not in seen:
            seen.add(current)
            chain.append(self.hypotheses[current])
            current = self.hypotheses[current].parent_id
        return chain

    # --- the rules ---------------------------------------------------------------
    def focus(self) -> Hypothesis | None:
        """Top open hypothesis at the current level. An empty level climbs back up."""
        while True:
            rows = self.open_at(self.level)
            if rows:
                return rows[0]
            if self.level == 1:
                return None
            self.level -= 1

    def check_backtrack(self) -> int | None:
        """Shallowest level whose ancestor of the focus is no longer top; prune below it."""
        focus = self.focus()
        if focus is None:
            return None
        for ancestor in sorted(self.ancestors(focus.hypothesis_id), key=lambda h: h.level):
            top = self.open_at(ancestor.level)
            if top and top[0].hypothesis_id != ancestor.hypothesis_id:
                self.prune_below(ancestor.level, f"backtracked: {top[0].hypothesis_id} now leads level "
                                                 f"{ancestor.level} over {ancestor.hypothesis_id}")
                self.level = ancestor.level
                return ancestor.level
        return None

    def prune_below(self, level: int, reason: str) -> list[str]:
        pruned = []
        for hid, item in tuple(self.hypotheses.items()):
            if item.level > level and item.status == "open":
                self.hypotheses[hid] = replace(item, status="pruned", pruned_reason=reason)
                pruned.append(hid)
        return pruned

    def lead_gap(self) -> float:
        rows = self.open_at(self.level)
        if not rows:
            return 0.0
        return rows[0].confidence - (rows[1].confidence if len(rows) > 1 else 0.0)

    def drill_ready(self, supports: int) -> bool:
        return self.focus() is not None and self.lead_gap() >= self.gap and supports >= self.min_support

    def out_of_rounds(self) -> bool:
        return self.rounds >= self.max_rounds

    def snapshot(self) -> dict[str, Any]:
        return {"level": self.level, "rounds": self.rounds,
                "hypotheses": [asdict(h) for h in self.hypotheses.values()]}


def _confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise ValueError("confidence must be a number from 0 to 1")
    return float(value)
