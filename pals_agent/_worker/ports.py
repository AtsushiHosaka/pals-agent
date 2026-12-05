"""Ports of the worker (API, pipeline, explainer), tasks and claim records.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from pals_agent._worker.constants import ClaimStatus
from pals_agent.explanations import ProofClarification, ProofExplanation
from pals_agent.models import Diagnostic, ProofJobState, ProofRequest
from pals_agent.pipeline import ApiRepairSeed


class ProofJobApi(Protocol):
    def record_usage(self, *, proof_job_id: str, claim_id: str, usage: dict[str, Any]) -> None: ...

    def get_proof_job(self, proof_job_id: str) -> dict[str, Any]: ...

    def terminalize_stalled_proof_job(
        self, *, proof_job_id: str, receive_count: int, observed: dict[str, Any]
    ) -> dict[str, Any]: ...

    def get_proof_job_chat_input(self, proof_job_id: str) -> dict[str, Any]: ...

    def acquire_proof_generation_claim(
        self,
        *,
        proof_job_id: str,
        claim_id: str,
        required_lease_ms: int = 3_600_000,
    ) -> dict[str, Any]: ...

    def update_proof_job(
        self,
        *,
        proof_job_id: str,
        claim_id: str,
        state: ProofJobState,
        diagnostics: list[Diagnostic],
        result_artifact_uri: str | None,
        lean_code: str | None,
        context: dict[str, Any],
    ) -> dict[str, Any]: ...

    def get_verification_candidate_binding(
        self, *, proof_job_id: str, candidate_id: str,
    ) -> dict[str, Any]: ...

    def submit_verification_candidate(
        self,
        *,
        proof_job_id: str,
        claim_id: str,
        candidate_id: str,
        lean_code: str,
        result_artifact_uri: str,
    ) -> dict[str, Any]: ...

    def record_no_recipe_attempt(
        self, *, proof_job_id: str, mutation_claim_id: str, request_sha256: str
    ) -> dict[str, Any]: ...

    def submit_recipe_verification_candidate(
        self,
        *,
        proof_job_id: str,
        mutation_claim_id: str,
        candidate_id: str,
        lean_code: str,
        result_artifact_uri: str,
        candidate_source: dict[str, Any],
    ) -> dict[str, Any]: ...

    def retry_verification_candidate_reconciliation(
        self,
        *,
        proof_job_id: str,
        candidate_id: str,
    ) -> dict[str, Any]: ...

    def settle_proof_semantic_review_unavailable(
        self, *, proof_job_id: str, failure: dict[str, Any],
    ) -> dict[str, Any]: ...

    def settle_proof_semantic_review(
        self,
        *,
        proof_job_id: str,
        evidence: dict[str, Any],
    ) -> dict[str, Any]: ...

    def settle_recipe_semantic_review(
        self,
        *,
        proof_job_id: str,
        evidence: dict[str, Any],
    ) -> dict[str, Any]: ...

    def upsert_proof_explanation(
        self,
        *,
        proof_job_id: str,
        state: str,
        claim_id: str,
        required_lease_ms: int | None = None,
        content: dict[str, Any] | None = None,
        review_evidence: dict[str, Any] | None = None,
        diagnostics: list[Diagnostic] | None = None,
        private_review_failures: list[dict[str, Any]] | None = None,
        retry_id: str | None = None,
    ) -> dict[str, Any]: ...

    def get_proof_clarification(self, clarification_id: str) -> dict[str, Any]: ...

    def update_proof_clarification(
        self,
        *,
        clarification_id: str,
        proof_job_id: str | None = None,
        state: str,
        claim_id: str,
        required_lease_ms: int | None = None,
        content: dict[str, Any] | None = None,
        review_evidence: dict[str, Any] | None = None,
        diagnostics: list[Diagnostic] | None = None,
        private_review_failures: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]: ...


class StatementPipeline(Protocol):
    def prepare_statement(
        self, *, statement: str, formal_statement: str | None = None
    ) -> ProofRequest: ...

    def run_statement(
        self,
        *,
        statement: str,
        formal_statement: str | None = None,
        proof_job_id: str,
        on_status: Any,
        api_repair_seed: ApiRepairSeed | None = None,
        prepared_request: ProofRequest | None = None,
        request_linked: bool = False,
    ) -> Any: ...


class ProofExplainer(Protocol):
    def explain(
        self,
        *,
        theorem_statement: str,
        lean_code: str,
        verified: bool,
        language: str = "ja",
        review_feedback: dict[str, Any] | None = None,
        deadline: float | None = None,
        timeout_seconds: float | None = None,
    ) -> ProofExplanation: ...

    def clarify(
        self,
        *,
        theorem_statement: str,
        lean_code: str,
        verified: bool,
        explanation: ProofExplanation,
        section_id: str,
        question: str,
        selected_text: str = "",
        after_clarification_id: str | None = None,
        language: str = "ja",
        review_feedback: dict[str, Any] | None = None,
        deadline: float | None = None,
        timeout_seconds: float | None = None,
    ) -> ProofClarification: ...


@dataclass(frozen=True, slots=True)
class AgentTask:
    kind: str
    id: str
    retry_id: str | None = None


@dataclass(frozen=True, slots=True)
class _ClaimEnvelope:
    status: ClaimStatus
    lease_remaining_ms: int | None


@dataclass(frozen=True, slots=True)
class _GenerationPermit:
    deadline: float
    timeout_seconds: int


@dataclass(frozen=True, slots=True)
class _AcquisitionResult:
    acknowledge: bool
    permit: _GenerationPermit | None
    acquired: bool = False
    acquired_state: str | None = None
    lease_deadline: float | None = None  # self.monotonic() time the generation lease ends


class WorkerSqsUnavailableError(RuntimeError):
    """SQS failed continuously past the outage limit, so this lane cannot do its work."""


class _NoProgressDelivery(Exception):
    """A delivery failed closed because of the job's own data, not an outage or a live worker.

    Only these paths may be terminalized, and only on a late delivery. Transport failures, a busy
    claim, a pending API-owned compile and local configuration problems keep returning False.
    """

    def __init__(self, reason: str, proof_job: dict[str, Any]) -> None:
        super().__init__(reason)
        self.reason = reason
        self.proof_job = proof_job
