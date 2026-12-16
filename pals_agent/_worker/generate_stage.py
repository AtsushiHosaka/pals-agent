"""Generate stage of a proof-job delivery: run the pipeline and publish its accepted progress.

The statements come from ``SqsProofWorker._process_proof_job`` (``pals_agent/worker.py``); the
former ``on_status`` closure and its two ``latest_*`` variables are ``_GenerationProgress``.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from pals_agent import t2_lane
from pals_agent._worker.constants import (
    _OPENMATH_ROLE_MODEL,
    _PROGRESS_WRITE_RETRY_DELAYS_SECONDS,
    VisibilityExtender,
)
from pals_agent._worker.fetch_stage import _GenerationInputs
from pals_agent._worker.ports import _AcquisitionResult
from pals_agent._worker.review_evidence import _localized_failure_diagnostic
from pals_agent._worker.review_stage import _ReviewStageMixin
from pals_agent._worker.status import _proof_status_context, _status_diagnostics
from pals_agent._worker.values import _unacked
from pals_agent.api_client import PalsApiError, ProofJobNotFoundError
from pals_agent.artifacts import ArtifactPersistenceError
from pals_agent.lean_target import extract_single_target_declaration
from pals_agent.models import Diagnostic, ProofJobState
from pals_agent.openmath import OpenMathStructuringError
from pals_agent.private_recipe_selection import RecipeSelectionUnavailableError
from pals_agent.proof_flow_runtime import ProofFlowRetrievalError
from pals_agent.recipe_attempt import RecipeAttemptV1, exact_retrieved_draft_reference
from pals_agent.runtime_latency import latency_stage
from pals_agent.usage import usage_scope

_GENERATION_STAGES = ("retrieving_context", "drafting", "sketching", "proving", "compiling")
_logger = logging.getLogger(__name__)


class _GenerationProgress:
    """Publish one claimed generation's status and remember the latest state and source."""

    def __init__(
        self, worker: _GenerateStageMixin, *, proof_job_id: str, claim_id: str,
        language: str, replay_before: int,
    ) -> None:
        self.worker = worker
        self.proof_job_id = proof_job_id
        self.claim_id = claim_id
        self.language = language
        self.replay_before = replay_before
        self.latest_state: ProofJobState | None = None
        self.latest_lean_code: str | None = None

    def on_status(
        self,
        status: ProofJobState,
        diagnostics: list[Diagnostic],
        result_artifact_uri: str | None,
        lean_code: str | None,
        status_context: dict[str, Any],
    ) -> None:
        if self.replay_before:
            if (
                status in _GENERATION_STAGES
                and _GENERATION_STAGES.index(status) < self.replay_before
            ):
                return
            self.replay_before = 0
        if lean_code:
            self.latest_lean_code = lean_code
        if status == "verified":
            raise RuntimeError("worker pipeline must not publish direct verifier success")
        self.latest_state = status
        api_diagnostics = _status_diagnostics(diagnostics, language=self.language)
        api_context = _proof_status_context(
            state=status,
            raw=status_context,
            diagnostics=api_diagnostics,
            max_repair_attempts=getattr(self.worker.settings, "max_repair_attempts", 12),
            language=self.language,
        )
        if status == "compiling" and isinstance(lean_code, str) and lean_code.strip():
            target_declaration = extract_single_target_declaration(lean_code)
            if target_declaration is not None:
                api_context["target_declaration"] = target_declaration.as_dict()
        self._write_progress(
            proof_job_id=self.proof_job_id,
            claim_id=self.claim_id,
            state=status,
            diagnostics=api_diagnostics,
            result_artifact_uri=result_artifact_uri,
            lean_code=lean_code,
            context=api_context,
        )

        self.worker._send_progress_preview(
            proof_job_id=self.proof_job_id, claim_id=self.claim_id, status=status,
            raw=status_context, lean_code=lean_code, language=self.language,
        )

    def _write_progress(self, **update: Any) -> None:
        """One status write, retried a bounded number of times on a transient failure.

        A transport failure (no status) or 5xx is retried; a refusal (4xx) is not. When the tries
        are used up the error propagates and the delivery keeps its receipt, as before.
        """
        delays = (*_PROGRESS_WRITE_RETRY_DELAYS_SECONDS, None)
        for attempt, delay in enumerate(delays, start=1):
            try:
                self.worker.api_client.update_proof_job(**update)
            except ProofJobNotFoundError:
                raise
            except PalsApiError as exc:
                if exc.status_code is not None and exc.status_code < 500:
                    raise
                if delay is None:
                    _logger.warning(
                        "worker_progress_write_retry outcome=exhausted attempts=%d state=%s",
                        attempt, update["state"],
                    )
                    raise
                time.sleep(delay)
            else:
                if attempt > 1:
                    _logger.warning(
                        "worker_progress_write_retry outcome=recovered attempts=%d state=%s",
                        attempt, update["state"],
                    )
                return


@dataclass(frozen=True, slots=True)
class _GenerationRun:
    run_result: Any
    progress: _GenerationProgress


class _GenerateStageMixin(_ReviewStageMixin):
    """The pipeline run of a claimed delivery."""

    __slots__ = ()

    def _generate_proof(
        self, proof_job_id: str, *, proof_job: dict[str, Any], statement: str, language: str,
        inputs: _GenerationInputs, generation: _AcquisitionResult,
        claim_id: str, extend_visibility: VisibilityExtender,
    ) -> _GenerationRun | bool:
        """The pipeline's result; a bool ends the delivery with that acknowledgement."""
        request_linked = inputs.request_linked
        formal_statement = inputs.formal_statement
        api_repair_seed = inputs.api_repair_seed
        # A fresh claim can resume a worker that died partway through generation.
        # Recompute its unpublished work, but keep the durable progress at the last
        # accepted stage until the replay catches up. The API still validates every
        # published transition, and failures/repair transitions are never suppressed.
        resumed_state = generation.acquired_state
        replay_before = (
            _GENERATION_STAGES.index(resumed_state)
            if api_repair_seed is None and resumed_state in _GENERATION_STAGES
            else 1
            if api_repair_seed is None and resumed_state == "repairing"
            else 0
        )
        progress = _GenerationProgress(
            self, proof_job_id=proof_job_id, claim_id=claim_id,
            language=language, replay_before=replay_before,
        )
        on_status = progress.on_status

        try:
            run_kwargs: dict[str, Any] = {
                "statement": statement,
                "formal_statement": formal_statement,
                "proof_job_id": proof_job_id,
                "on_status": on_status,
            }
            if api_repair_seed is not None:
                run_kwargs["api_repair_seed"] = api_repair_seed
            if request_linked:
                run_kwargs["request_linked"] = True
            pipeline = self._with_t2_calls(self._pipeline_for_proof(), language)
            if (
                self.recipe_attempt_planner is not None
                and not request_linked
                and api_repair_seed is None
                and formal_statement is None
            ):
                with usage_scope(lambda usage: self.api_client.record_usage(
                    proof_job_id=proof_job_id, claim_id=claim_id, usage=usage
                )):
                    prepared = pipeline.prepare_statement(statement=statement)
                try:
                    resolved = exact_retrieved_draft_reference(prepared)
                    with latency_stage("recipe_attempt_selection"):
                        decision = self.recipe_attempt_planner.decide(
                            formal_declaration=None,
                            draft_revision=resolved[0] if resolved else None,
                            proof_method_tag=resolved[1] if resolved else None,
                            proof_job_id=proof_job_id, mutation_claim_id=claim_id,
                        )
                except (ValueError, RecipeSelectionUnavailableError):
                    return _unacked("prepared_recipe_selection_unavailable")
                if isinstance(decision, RecipeAttemptV1):
                    return self._submit_selected_recipe_candidate(
                        proof_job=proof_job,
                        proof_job_id=proof_job_id,
                        mutation_claim_id=claim_id,
                        attempt=decision,
                        extend_visibility=extend_visibility,
                    )
                try:
                    self._record_no_recipe_attempt(
                        decision, proof_job_id=proof_job_id, mutation_claim_id=claim_id
                    )
                except RuntimeError:
                    return _unacked("no_recipe_record_failed")
                run_kwargs["prepared_request"] = prepared
            with usage_scope(lambda usage: self.api_client.record_usage(
                proof_job_id=proof_job_id, claim_id=claim_id, usage=usage
            )), latency_stage("proof_pipeline"), t2_lane.alternate_limits(
                lease_deadline=(
                    None if generation.lease_deadline is None
                    else time.monotonic() + (generation.lease_deadline - self.monotonic())
                ),
                should_stop=self.stop_requested,
            ), self._lean_stream_scope(proof_job_id=proof_job_id, claim_id=claim_id):
                run_result = pipeline.run_statement(**run_kwargs)
        except OpenMathStructuringError:
            on_status(
                "failed",
                [
                    _localized_failure_diagnostic(
                        "pals.openmath_structuring_failed", language=language
                    )
                ],
                None,
                None,
                {
                    "stage": "openmath_structuring",
                    "openmath_provider": _OPENMATH_ROLE_MODEL.provider,
                    "openmath_model": _OPENMATH_ROLE_MODEL.model,
                },
            )
            return True
        except ProofFlowRetrievalError as exc:
            on_status(
                "failed",
                [
                    _localized_failure_diagnostic(
                        "pals.proof_flow_retrieval_failed", language=language
                    )
                ],
                None,
                None,
                {"stage": "proof_flow_retrieval", "proof_flow_error": exc.code},
            )
            return True
        except ArtifactPersistenceError:
            on_status(
                "failed",
                [
                    _localized_failure_diagnostic(
                        "pals.artifact_persistence_failed", language=language
                    )
                ],
                None,
                None,
                {"stage": "artifact_persistence"},
            )
            return True

        return _GenerationRun(run_result, progress)
