"""Checkpointing attempts and persisting and emitting the result.

Moved without change from ``pals_agent/pipeline.py`` (pals#493); ``pals_agent.pipeline`` re-exports
every name.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from pals_agent import step_timing
from pals_agent._pipeline.lemma_repair import _LemmaRepairMixin
from pals_agent._pipeline.request_context import (
    _draft_metadata,
    _request_context,
    _retrieval_metadata,
)
from pals_agent._pipeline.trace import _emit, _termination_event, _termination_reason
from pals_agent._pipeline.types import (
    EARLY_STOP_REASON,
    EARLY_STOP_RULE,
    StatusCallback,
    TerminationReason,
)
from pals_agent._pipeline.validation import _sketch_adherence
from pals_agent.artifacts import ATTEMPT_CHECKPOINT_SCHEMA_VERSION, ArtifactPersistenceError
from pals_agent.models import (
    Diagnostic,
    GeneratedProof,
    ProofRequest,
    ProofRunResult,
    VerificationHarnessSource,
    VerificationResult,
    library_trust_of,
)


class _PersistenceMixin(_LemmaRepairMixin):
    """Checkpoints and the persisted result of ``ProofPipeline``."""

    __slots__ = ()

    def _checkpoint_attempt(
        self,
        *,
        run_id: str,
        proof_job_id: str | None,
        problem_id: str,
        attempt: dict[str, Any],
        diagnostics: list[Diagnostic],
    ) -> bool:
        attempt_number = attempt.get("attempt")
        if isinstance(attempt_number, bool) or not isinstance(attempt_number, int):
            raise RuntimeError("Attempt metadata is missing its integer attempt number")
        attempt["checkpoint_status"] = "published"
        try:
            self.artifact_store.save_checkpoint(
                run_id=run_id,
                attempt=attempt_number,
                metadata={
                    "checkpoint_schema_version": ATTEMPT_CHECKPOINT_SCHEMA_VERSION,
                    "run_id": run_id,
                    "proof_job_id": proof_job_id,
                    "problem_id": problem_id,
                    "max_repair_attempts": self.max_repair_attempts,
                    "attempt": attempt,
                    "cumulative_diagnostics": [
                        diagnostic.to_api() for diagnostic in diagnostics
                    ],
                },
            )
        except Exception:
            attempt["checkpoint_status"] = "failed"
            attempt.pop("repair_route", None)
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    code="pals.artifact_checkpoint_failed",
                    message="The proof-attempt checkpoint could not be durably published.",
                )
            )
            return False
        return True

    def _persist_and_emit(
        self,
        *,
        request: ProofRequest,
        verification_harness_source: VerificationHarnessSource | None,
        proof_job_id: str | None,
        run_id: str,
        problem_id: str,
        generated: GeneratedProof,
        model_attempt: GeneratedProof,
        model_attempt_verification: VerificationResult | None,
        verification: VerificationResult,
        diagnostics: list[Diagnostic],
        attempts: list[dict[str, Any]],
        on_status: StatusCallback | None,
        verification_pending: bool = False,
        termination_reason_override: TerminationReason | None = None,
    ) -> ProofRunResult:
        # A resumed run retains only the API-owned previous attempt plus its new
        # work. Their absolute attempt numbers, not this partial history's length,
        # determine the consumed repair budget and termination receipt.
        latest_attempt = int(attempts[-1]["attempt"])
        repairs_used = max(0, latest_attempt - 1)
        termination_reason = (
            termination_reason_override
            if termination_reason_override is not None
            else _termination_reason(
                verification=verification,
                diagnostics=diagnostics,
                repairs_used=repairs_used,
                max_repair_attempts=self.max_repair_attempts,
            )
        )
        termination_event = _termination_event(
            termination_reason,
            attempt=latest_attempt,
        )
        metadata = {
                "proof_job_id": proof_job_id,
                "problem_id": problem_id,
                "draft_id": request.id,
                "prompt": request.prompt,
                "formal_statement": request.formal_statement,
                "verification_harness": {
                    "source": verification_harness_source,
                    "hidden_from_generation": False,
                },
                "draft": _draft_metadata(request),
                "retrieval": _retrieval_metadata(request),
                "generated": asdict(generated),
                "model_attempt": asdict(model_attempt),
                "model_attempt_verification": (
                    asdict(model_attempt_verification)
                    if model_attempt_verification is not None
                    else None
                ),
                "verification": asdict(verification),
                "verification_pending": verification_pending,
                "post_runtime_evaluation": {
                    "sketch_adherence": _sketch_adherence(generated),
                },
                "attempts": attempts,
                "repairs_used": repairs_used,
                "max_repair_attempts": self.max_repair_attempts,
                "termination_reason": termination_reason,
                "termination_event": termination_event,
                "diagnostics": [diagnostic.to_api() for diagnostic in diagnostics],
                "library_trust": library_trust_of(verification),
            }
        if termination_reason == EARLY_STOP_REASON:
            # Counts only: the codes are in the stop diagnostic, never a statement or Lean text.
            metadata["early_stop"] = {
                "rule": EARLY_STOP_RULE,
                "window": self.repeated_mismatch_window,
                "stopped_after_attempt": latest_attempt,
                "repairs_used": repairs_used,
                "repairs_remaining": self.max_repair_attempts - repairs_used,
            }
        try:
            artifact = self.artifact_store.save(
                run_id=run_id,
                lean_code=generated.lean_code,
                metadata=metadata,
            )
        except Exception as exc:
            raise ArtifactPersistenceError() from exc
        result = ProofRunResult(
            proof_job_id=proof_job_id,
            problem_id=problem_id,
            prompt=request.prompt,
            generated=generated,
            model_attempt=model_attempt,
            model_attempt_verification=model_attempt_verification,
            verification=verification,
            artifact=artifact,
            verification_pending=verification_pending,
        )
        step_timing.note_run(
            state=result.state, termination_reason=termination_reason,
            attempts=latest_attempt, repairs_used=repairs_used,
        )
        _emit(
            on_status,
            result.state,
            diagnostics,
            artifact.uri,
            generated.lean_code or None,
            {
                **_request_context(request, problem_id=problem_id),
                "lean_artifact_uri": artifact.lean_uri,
                "verification_elapsed_ms": verification.elapsed_ms,
                "attempts": latest_attempt,
                "repairs_used": repairs_used,
                "max_repair_attempts": self.max_repair_attempts,
                "termination_reason": termination_reason,
                "termination_event": termination_event,
                "attempt_evidence": attempts[-1],
            },
        )
        return result
