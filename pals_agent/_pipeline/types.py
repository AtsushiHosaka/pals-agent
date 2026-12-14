"""Constants, protocols and small records of the proof pipeline.

Moved without change from ``pals_agent/pipeline.py`` (pals#493); ``pals_agent.pipeline`` re-exports
every name.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol

from pals_agent.draft_catalog import DraftSearchResult
from pals_agent.models import (
    Diagnostic,
    GeneratedDraft,
    GeneratedProof,
    GeneratedSketch,
    GenerationFeedback,
    ProofJobState,
    ProofRequest,
    RepairRouteDecision,
    VerificationResult,
)
from pals_agent.natural_draft_evidence import NaturalDraftRetrievalResult
from pals_agent.proof_flow_runtime import DraftRetrievalResult

_THEOREM_DECLARATION_RE = re.compile(
    r"\btheorem\s+(?P<name>[A-Za-z_][A-Za-z0-9_'.]*)(?P<signature>.*?)\s*:=",
    re.DOTALL,
)
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_SENTENCE_BOUNDARY_RE = re.compile(r"(?<=[.!?])\s+")
_TARGET_SPECIFIC_MATH_RE = re.compile(r"[=^|<>≤≥→ₗℝℕεδλ∈∑]")
_EPSILON_DELTA_REQUEST_RE = re.compile(
    r"イプシロン(?:\s|[・\-‐‑‒–—ー])*デルタ|"
    r"ε\s*[-‐‑‒–—ー]?\s*δ|"
    r"epsilon(?:\s|[-‐‑‒–—ー])*delta",
    re.IGNORECASE,
)
_EPSILON_DELTA_SHORTCUT_RE = re.compile(
    r"\b(?:"
    r"continuous_(?!iff\b)[A-Za-z0-9_']*(?:\s*\.\s*[A-Za-z0-9_']+)*|"
    r"Continuous(?:At|WithinAt|On)?\.[A-Za-z0-9_']+|"
    r"continuity"
    r")\b"
)
_EXACT_DRAFT_PROOF_METHODS: dict[str, Literal["epsilon_delta"]] = {
    "continuous_square": "epsilon_delta",
}
_LEMMA_REPAIR_ID = "pals-lemma-alias-v1"
_NON_REPAIRABLE_DIAGNOSTIC_CODES = frozenset(
    {
        "lake.not_found",
        "lean.not_found",
        "lean.project_not_found",
        "lean.prlimit_not_found",
        "lean.sandbox_setup_failed",
    }
)

StatusCallback = Callable[
    [ProofJobState, list[Diagnostic], str | None, str | None, dict[str, Any]],
    None,
]
TerminationReason = Literal[
    "verified",
    "awaiting_api_reconciliation",
    "repair_budget_exhausted",
    "repair_stopped_repeated_statement_mismatch",
    "non_repairable_failure",
    "repair_generator_unavailable",
    "repair_route_selection_failed",
    "artifact_store_failure",
]
# Stable names of the early stop. The reason is a termination reason in the artifact; the code
# is the diagnostic that records it. Neither carries a statistic, a statement or Lean text.
EARLY_STOP_REASON: Final = "repair_stopped_repeated_statement_mismatch"
EARLY_STOP_DIAGNOSTIC_CODE: Final = "pals.repair_stopped_repeated_statement_mismatch"
EARLY_STOP_RULE: Final = "repeated_statement_mismatch"


class LeanGenerator(Protocol):
    def generate(self, request: ProofRequest) -> GeneratedProof: ...


class RepairableLeanGenerator(Protocol):
    def repair(self, request: ProofRequest, feedback: GenerationFeedback) -> GeneratedProof: ...


class RepairRouteSelector(Protocol):
    def select_repair_route(
        self,
        request: ProofRequest,
        feedback: GenerationFeedback,
    ) -> RepairRouteDecision: ...


class StagedLeanGenerator(Protocol):
    def generate_draft(
        self,
        request: ProofRequest,
        feedback: GenerationFeedback | None = None,
    ) -> GeneratedDraft: ...

    def generate_sketch(
        self,
        request: ProofRequest,
        draft: GeneratedDraft,
        feedback: GenerationFeedback | None = None,
    ) -> GeneratedSketch: ...

    def generate_proof(
        self,
        request: ProofRequest,
        draft: GeneratedDraft,
        sketch: GeneratedSketch,
        feedback: GenerationFeedback | None = None,
    ) -> GeneratedProof: ...


GeneratorPort = LeanGenerator | StagedLeanGenerator


class Verifier(Protocol):
    def verify(self, lean_code: str) -> VerificationResult: ...


class SketchVerifier(Protocol):
    def verify_sketch(self, lean_code: str) -> VerificationResult: ...


class SearchableDraftCatalog(Protocol):
    def search_by_statement(self, statement: str) -> DraftSearchResult | None: ...


class ProofFlowRetriever(Protocol):
    def retrieve(
        self, natural_statement: str
    ) -> DraftRetrievalResult | NaturalDraftRetrievalResult: ...


@dataclass(frozen=True, slots=True)
class _RacedCandidate:
    generated: GeneratedProof
    verification: VerificationResult | None
    # Compile-free race (API reconciliation): how many preflight errors the candidate has.
    # ``None`` means the candidate was cancelled before it was checked.
    preflight_errors: int | None = None


@dataclass(frozen=True, slots=True)
class RepairGeneration:
    generated: GeneratedProof
    route_decision: RepairRouteDecision


@dataclass(frozen=True, slots=True)
class ApiRepairSeed:
    """Durable API-verifier failure evidence used to resume a proof repair.

    The worker receives only the API-owned, content-safe compiler outcome.  It recreates
    the previous generated candidate from the persisted status context and hands it to
    the pipeline, which must select a route before it generates the next candidate.
    """

    generated: GeneratedProof
    verification: VerificationResult
    attempt: int
    repairs_used: int
    repair_route: dict[str, Any] | None = None
    # Oldest first, excluding this seed's current failure. Populated only after
    # the worker validates the API's candidate-bound consecutive history.
    prior_failure_fingerprints: tuple[frozenset[str], ...] = ()
