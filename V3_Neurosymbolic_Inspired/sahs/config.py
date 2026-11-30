"""Hard, auditable resource limits for a SAHS run."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SpecialistConfig:
    max_source_chars: int = 24000
    # New propositions and rules one proposal may add. The size of the whole case
    # graph is the Lead's to manage, so it is not checked here.
    max_new_propositions: int = 12
    max_new_rules: int = 40
    # A revisit adds claims only as the narrowed claim or alternative its decisions
    # name, so it gets a smaller limit.
    max_new_propositions_revisit: int = 4
    # A refused reply is shown to the model with the reason and asked again, at most
    # this many times. Model failures (timeouts, no reply) are not asked again.
    max_output_retries: int = 1
    max_candidates: int = 12
    max_depth: int = 3
    max_answer_sets: int = 64
    solver_timeout_seconds: float = 2.0
    max_targeted_expansion_calls: int = 1
    max_returned_explanations: int = 3
    # Estimated prompt tokens a proposal call may use; the rest of the model's
    # context window is left for its reasoning and answer. None: no limit.
    max_prompt_tokens: int | None = None

    def __post_init__(self) -> None:
        integer_limits = (
            self.max_new_propositions, self.max_new_rules, self.max_new_propositions_revisit,
            self.max_candidates,
            self.max_depth, self.max_answer_sets, self.max_targeted_expansion_calls,
            self.max_returned_explanations,
        )
        if any(value < 1 for value in integer_limits):
            raise ValueError("Specialist integer limits must be positive")
        if self.max_output_retries < 0:
            raise ValueError("max_output_retries cannot be negative")
        if self.max_source_chars < 1 or self.solver_timeout_seconds <= 0:
            raise ValueError("source and solver limits must be positive")
        if self.max_prompt_tokens is not None and self.max_prompt_tokens < 1:
            raise ValueError("max_prompt_tokens must be positive")
        if self.max_targeted_expansion_calls > 1:
            raise ValueError("SAHS currently permits at most one targeted expansion call")
