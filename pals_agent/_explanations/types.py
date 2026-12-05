"""Errors, protocols and result dataclasses of proof explanations and reviews.

Moved without change from ``pals_agent/explanations.py`` (pals#493); ``pals_agent.explanations``
re-exports every name.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pals_agent.lean_target import LeanTargetDeclaration


class TextGenerationClient(Protocol):
    def generate(
        self,
        *,
        model: str,
        prompt: str,
        timeout_seconds: float | None = None,
    ) -> str: ...


class ExplanationGenerationError(RuntimeError):
    """Raised when an LLM response cannot become a Lean-grounded explanation."""

    def __init__(
        self,
        message: str,
        *,
        attempt_outputs: tuple[str, ...] = (),
        attempt_failures: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.attempt_outputs = attempt_outputs
        # Closed labels from _validation_failure_reason; safe to log, unlike the message.
        self.attempt_failures = attempt_failures


class ExplanationDeadlineExceeded(ExplanationGenerationError):
    """Raised when explanation work reaches its monotonic hard deadline."""


class ProofOutputReviewError(RuntimeError):
    """Typed private review failure. Its rationale is never a public diagnostic."""

    def __init__(
        self,
        message: str,
        *,
        category: Literal["rejected", "transport", "schema"] = "schema",
        rationale: str = "",
        session_id: str | None = None,
        samples: tuple[tuple[ReviewCheck, ...], ...] = (),
    ) -> None:
        super().__init__(message)
        self.category = category
        self.rationale = rationale[:2000]
        self.session_id = session_id
        # In memory only (regression tooling): the checks of each independent review sample.
        # Never log or persist; quotes and notes can contain proof text.
        self.samples = samples


@dataclass(frozen=True, slots=True)
class ProofOutputReview:
    """An independent approval attached to one exact learner-facing output."""

    kind: Literal["explanation", "clarification"]
    reviewer_provider: str
    reviewer_model: str
    session_id: str
    rationale: str
    # The checklist of each independent review sample (two for the x² epsilon-delta review).
    samples: tuple[tuple[ReviewCheck, ...], ...] = ()
    # A reviewer's own `approved` flag disagreed with its checklist (the checklist decides).
    approved_flag_contradicted_checks: bool = False


@dataclass(frozen=True, slots=True)
class ReviewCheck:
    """One required element of the epsilon-delta proof, judged by the reviewer."""

    id: str
    status: Literal["ok", "missing", "wrong"]
    quote: str  # informational only: it is never checked against the proof
    note: str

    @property
    def blocks(self) -> bool:
        """Any element that is not ok rejects the explanation."""
        return self.status != "ok"


@dataclass(frozen=True, slots=True)
class ProofSemanticReview:
    """An independently reviewed decision, ready for durable settlement."""

    decision: Literal["approved", "rejected"]
    rationale: str
    reviewer_provider: str
    reviewer_model: str
    session_id: str


@dataclass(frozen=True, slots=True)
class LeanLineReference:
    start_line: int
    end_line: int
    excerpt: str


@dataclass(frozen=True, slots=True)
class ExplanationSection:
    id: str
    title: str
    summary: str
    references: tuple[LeanLineReference, ...]


@dataclass(frozen=True, slots=True)
class ProofExplanation:
    overview: str
    sections: tuple[ExplanationSection, ...]
    conclusion: str
    model: str
    provider: str
    prompt: str
    raw_model_output: str
    elapsed_ms: int
    visualization: dict[str, Any] | None = None
    visualization_bindings: list[dict[str, Any]] | None = None


class ProofOutputReviewer(Protocol):
    """A separate LLM session that approves output before learner publication."""

    def review_explanation(
        self,
        *,
        theorem_statement: str,
        lean_code: str,
        explanation: ProofExplanation,
        language: str,
        deadline: float | None = None,
        timeout_seconds: float | None = None,
    ) -> ProofOutputReview: ...

    def review_clarification(
        self,
        *,
        theorem_statement: str,
        lean_code: str,
        explanation: ProofExplanation,
        clarification: ProofClarification,
        language: str,
        selected_text: str = "",
        after_clarification_id: str | None = None,
        parent_clarification: dict[str, Any] | None = None,
        deadline: float | None = None,
        timeout_seconds: float | None = None,
    ) -> ProofOutputReview: ...


class ProofSemanticReviewer(Protocol):
    """A separate LLM session that decides whether a Lean candidate matches the request."""

    def review_proof(
        self,
        *,
        theorem_statement: str,
        formal_statement: str | None,
        target_declaration: LeanTargetDeclaration,
        lean_code: str,
        timeout_seconds: float | None = None,
    ) -> ProofSemanticReview: ...


@dataclass(frozen=True, slots=True)
class ProofClarification:
    section_id: str
    question: str
    answer: str
    key_points: tuple[str, ...]
    references: tuple[LeanLineReference, ...]
    model: str
    provider: str
    prompt: str
    raw_model_output: str
    elapsed_ms: int
