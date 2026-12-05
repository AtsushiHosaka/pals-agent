"""The request loop: one attempt after another until a verified proof or a stop.

Moved without change from ``pals_agent/pipeline.py`` (pals#493); ``pals_agent.pipeline`` re-exports
every name.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from pals_agent import step_timing, t2_lane
from pals_agent._pipeline.persistence import _PersistenceMixin
from pals_agent._pipeline.repair_policy import (
    _annotate_lemma_repair,
    _validate_api_repair_seed,
    _with_repair_stagnation,
)
from pals_agent._pipeline.request_context import _request_context
from pals_agent._pipeline.trace import (
    _attempt_metadata,
    _attribute_empty_generation,
    _checkpoint_failure_verification,
    _emit,
    _generation_diagnostic,
)
from pals_agent._pipeline.types import ApiRepairSeed, RepairGeneration, StatusCallback
from pals_agent._pipeline.validation import validate_generated_lean
from pals_agent.lemma_repair import repair_metadata
from pals_agent.models import (
    Diagnostic,
    ProofRequest,
    ProofRunResult,
    RepairRouteDecision,
    VerificationHarnessSource,
    VerificationResult,
)
from pals_agent.runtime_latency import latency_stage


class _StepsMixin(_PersistenceMixin):
    """The request loop of ``ProofPipeline``."""

    __slots__ = ()

    def _run_request_steps(
        self,
        *,
        request: ProofRequest,
        verification_harness: str | None,
        verification_harness_source: VerificationHarnessSource | None,
        proof_job_id: str | None,
        run_id: str,
        problem_id: str,
        on_status: StatusCallback | None,
        api_repair_seed: ApiRepairSeed | None = None,
    ) -> ProofRunResult:
        diagnostics: list[Diagnostic]
        attempts: list[dict[str, Any]]
        failure_fingerprint_history: list[frozenset[str]]
        model_attempt_verification: VerificationResult | None
        current_repair_route: RepairRouteDecision | None
        pending_lemma_note: dict[str, Any] | None = None

        if api_repair_seed is None:
            diagnostics = []
            attempts = []
            failure_fingerprint_history = []
            _emit(
                on_status,
                "retrieving_context",
                diagnostics,
                None,
                None,
                _request_context(request, problem_id=problem_id),
            )
            attempt = 1
            repairs_used = 0
            generated = self._generate_attempt(
                request=request,
                problem_id=problem_id,
                attempt=attempt,
                repairs_used=repairs_used,
                diagnostics=diagnostics,
                feedback=None,
                on_status=on_status,
            )
            model_attempt = generated
            model_attempt_verification = None
            current_repair_route = None
        else:
            _validate_api_repair_seed(
                api_repair_seed,
                max_repair_attempts=self.max_repair_attempts,
            )
            # Prior compiler diagnostics remain in the immutable attempt history and repair
            # prompt.  They must not be re-published as the current candidate's diagnostics,
            # otherwise a redelivered receipt would repair an already-pending replacement.
            diagnostics = []
            attempts = [
                _attempt_metadata(
                    attempt=api_repair_seed.attempt,
                    phase="compile",
                    generated=api_repair_seed.generated,
                    verification=api_repair_seed.verification,
                )
            ]
            attempts[0]["checkpoint_status"] = "published"
            # Retain the API-owned selector receipt for this already-generated
            # attempt. A later failed attempt cannot be represented as attempt one.
            attempts[0]["repair_route"] = api_repair_seed.repair_route
            failure_fingerprint_history = list(api_repair_seed.prior_failure_fingerprints)
            repair_feedback_diagnostics = _with_repair_stagnation(
                list(api_repair_seed.verification.diagnostics),
                failure_fingerprint_history,
            )
            generated = api_repair_seed.generated
            model_attempt = generated
            model_attempt_verification = api_repair_seed.verification
            lemma_repair = self._lemma_repair_after_api_failure(
                request=request,
                seed=api_repair_seed,
                verification_harness=verification_harness,
                problem_id=problem_id,
                cumulative_diagnostics=diagnostics,
                attempt_evidence=attempts[-1],
                on_status=on_status,
            )
            repair_generation: RepairGeneration | None
            if lemma_repair is not None:
                repair_generation, pending_lemma_note = lemma_repair
            else:
                repair_generation = self._repair_after_failure(
                    request=request,
                    generated=generated,
                    feedback_diagnostics=repair_feedback_diagnostics,
                    cumulative_diagnostics=diagnostics,
                    problem_id=problem_id,
                    attempt=api_repair_seed.attempt,
                    repairs_used=api_repair_seed.repairs_used,
                    attempt_evidence=attempts[-1],
                    failure_history=failure_fingerprint_history,
                    proof_job_id=proof_job_id,
                    on_status=on_status,
                )
            if repair_generation is None:
                return self._persist_and_emit(
                    request=request,
                    verification_harness_source=verification_harness_source,
                    proof_job_id=proof_job_id,
                    run_id=run_id,
                    problem_id=problem_id,
                    generated=generated,
                    model_attempt=model_attempt,
                    model_attempt_verification=model_attempt_verification,
                    verification=api_repair_seed.verification,
                    diagnostics=diagnostics,
                    attempts=attempts,
                    on_status=on_status,
                )
            generated = repair_generation.generated
            current_repair_route = repair_generation.route_decision
            attempt = api_repair_seed.attempt + 1
            repairs_used = api_repair_seed.repairs_used + 1
        while True:
            generation_diagnostic = _generation_diagnostic(generated)
            diagnostics.append(generation_diagnostic)

            preflight_diagnostics = validate_generated_lean(
                request,
                generated.lean_code,
                verification_harness=verification_harness,
                require_single_target=self.verification_mode == "api_reconcile",
            )
            preflight_diagnostics = _attribute_empty_generation(
                preflight_diagnostics, generation_diagnostic
            )
            if preflight_diagnostics:
                failure_diagnostics = [*generated.stage_diagnostics]
                if generation_diagnostic.severity == "error":
                    failure_diagnostics.append(generation_diagnostic)
                failure_diagnostics.extend(preflight_diagnostics)
                diagnostics.extend(preflight_diagnostics)
                verification = VerificationResult(
                    success=False,
                    diagnostics=failure_diagnostics,
                    stdout="",
                    stderr="",
                    elapsed_ms=0,
                )
                attempts.append(
                    _attempt_metadata(
                        attempt=attempt,
                        phase="preflight",
                        generated=generated,
                        verification=verification,
                        repair_route_decision=current_repair_route,
                    )
                )
                pending_lemma_note = _annotate_lemma_repair(attempts[-1], pending_lemma_note)
                if model_attempt_verification is None:
                    model_attempt_verification = verification
                checkpoint_published = self._checkpoint_attempt(
                    run_id=run_id,
                    proof_job_id=proof_job_id,
                    problem_id=problem_id,
                    attempt=attempts[-1],
                    diagnostics=diagnostics,
                )
                if not checkpoint_published:
                    verification = _checkpoint_failure_verification(
                        verification=verification,
                        attempt=attempts[-1],
                        diagnostics=diagnostics,
                    )
                    if attempt == 1:
                        model_attempt_verification = verification
                    return self._persist_and_emit(
                        request=request,
                        verification_harness_source=verification_harness_source,
                        proof_job_id=proof_job_id,
                        run_id=run_id,
                        problem_id=problem_id,
                        generated=generated,
                        model_attempt=model_attempt,
                        model_attempt_verification=model_attempt_verification,
                        verification=verification,
                        diagnostics=diagnostics,
                        attempts=attempts,
                        on_status=on_status,
                        termination_reason_override="artifact_store_failure",
                    )

                repair_feedback_diagnostics = _with_repair_stagnation(
                    failure_diagnostics,
                    failure_fingerprint_history,
                )
                diagnostics.extend(
                    repair_feedback_diagnostics[len(failure_diagnostics) :]
                )
                repair_generation = self._repair_after_failure(
                    request=request,
                    generated=generated,
                    feedback_diagnostics=repair_feedback_diagnostics,
                    cumulative_diagnostics=diagnostics,
                    problem_id=problem_id,
                    attempt=attempt,
                    repairs_used=repairs_used,
                    attempt_evidence=attempts[-1],
                    failure_history=failure_fingerprint_history,
                    proof_job_id=proof_job_id,
                    on_status=on_status,
                )
                if repair_generation is None:
                    return self._persist_and_emit(
                        request=request,
                        verification_harness_source=verification_harness_source,
                        proof_job_id=proof_job_id,
                        run_id=run_id,
                        problem_id=problem_id,
                        generated=generated,
                        model_attempt=model_attempt,
                        model_attempt_verification=model_attempt_verification,
                        verification=verification,
                        diagnostics=diagnostics,
                        attempts=attempts,
                        on_status=on_status,
                    )

                generated = repair_generation.generated
                current_repair_route = repair_generation.route_decision
                attempt += 1
                repairs_used += 1
                continue

            _emit(
                on_status,
                "compiling",
                diagnostics,
                None,
                generated.lean_code,
                {
                    **_request_context(request, problem_id=problem_id),
                    "attempt": attempt,
                },
            )
            if self.verification_mode == "api_reconcile":
                # The API compiles this candidate from here on. Its explanation and semantic
                # review do not depend on that compile, so they start now; the worker adopts
                # them only if the API then accepts exactly this source (a start is deduplicated
                # per source, and ``_run_request`` drops the rest).
                for speculative_run in (
                    t2_lane.current_explanation_run(),
                    t2_lane.current_review_run(),
                ):
                    if speculative_run is not None:
                        speculative_run.start(
                            statement=request.prompt, lean_code=generated.lean_code
                        )
                verification = VerificationResult(
                    success=False,
                    diagnostics=[],
                    stdout="",
                    stderr="",
                    elapsed_ms=0,
                )
                attempts.append(
                    _attempt_metadata(
                        attempt=attempt,
                        phase="compile",
                        generated=generated,
                        verification=verification,
                        repair_route_decision=current_repair_route,
                    )
                )
                pending_lemma_note = _annotate_lemma_repair(attempts[-1], pending_lemma_note)
                checkpoint_published = self._checkpoint_attempt(
                    run_id=run_id,
                    proof_job_id=proof_job_id,
                    problem_id=problem_id,
                    attempt=attempts[-1],
                    diagnostics=diagnostics,
                )
                if not checkpoint_published:
                    verification = _checkpoint_failure_verification(
                        verification=verification,
                        attempt=attempts[-1],
                        diagnostics=diagnostics,
                    )
                    return self._persist_and_emit(
                        request=request,
                        verification_harness_source=verification_harness_source,
                        proof_job_id=proof_job_id,
                        run_id=run_id,
                        problem_id=problem_id,
                        generated=generated,
                        model_attempt=model_attempt,
                        model_attempt_verification=model_attempt_verification,
                        verification=verification,
                        diagnostics=diagnostics,
                        attempts=attempts,
                        on_status=on_status,
                        termination_reason_override="artifact_store_failure",
                    )
                return self._persist_and_emit(
                    request=request,
                    verification_harness_source=verification_harness_source,
                    proof_job_id=proof_job_id,
                    run_id=run_id,
                    problem_id=problem_id,
                    generated=generated,
                    model_attempt=model_attempt,
                    model_attempt_verification=model_attempt_verification,
                    verification=verification,
                    diagnostics=diagnostics,
                    attempts=attempts,
                    on_status=on_status,
                    verification_pending=True,
                    termination_reason_override="awaiting_api_reconciliation",
                )

            verifier = self.verifier
            assert verifier is not None
            step_timing.set_attempt(attempt)
            for speculative_run in (
                t2_lane.current_explanation_run(),
                t2_lane.current_review_run(),
            ):
                if speculative_run is not None:
                    speculative_run.start(
                        statement=request.prompt, lean_code=generated.lean_code
                    )
            # A racing first attempt was already compiled (timed as lean_check) by its own thread.
            memoised = t2_lane.take_memoised(generated.lean_code)
            if memoised is not None:
                verification = memoised
            else:
                with (
                    latency_stage("lean_compile_local"),
                    step_timing.step("lean_check") as timing,
                ):
                    verification = verifier.verify(generated.lean_code)
                    if timing is not None:
                        timing.set_lean(verification.success, verification.diagnostics)
            diagnostics = [*diagnostics, *verification.diagnostics]
            if not verification.success and self.lemma_alias_repair:
                lemma_run = self._lemma_repair_in_attempt(
                    request=request,
                    lean_code=generated.lean_code,
                    verification=verification,
                    verification_harness=verification_harness,
                    verifier=verifier,
                    problem_id=problem_id,
                    attempt=attempt,
                    diagnostics=diagnostics,
                    on_status=on_status,
                )
                if lemma_run is not None:
                    # The model's own result stays the first attempt's verdict; the patched source
                    # is what this attempt now stands for, and a failure repairs from it.
                    if model_attempt_verification is None:
                        model_attempt_verification = verification
                    for lemma_round in lemma_run.rounds:
                        diagnostics.extend(lemma_round.verification.diagnostics)
                    generated = replace(generated, lean_code=lemma_run.lean_code)
                    verification = lemma_run.verification
                    pending_lemma_note = repair_metadata(lemma_run)
            attempts.append(
                _attempt_metadata(
                    attempt=attempt,
                    phase="compile",
                    generated=generated,
                    verification=verification,
                    repair_route_decision=current_repair_route,
                )
            )
            pending_lemma_note = _annotate_lemma_repair(attempts[-1], pending_lemma_note)
            if model_attempt_verification is None:
                model_attempt_verification = verification
            checkpoint_published = self._checkpoint_attempt(
                run_id=run_id,
                proof_job_id=proof_job_id,
                problem_id=problem_id,
                attempt=attempts[-1],
                diagnostics=diagnostics,
            )
            if not checkpoint_published:
                verification = _checkpoint_failure_verification(
                    verification=verification,
                    attempt=attempts[-1],
                    diagnostics=diagnostics,
                )
                if attempt == 1:
                    model_attempt_verification = verification
                return self._persist_and_emit(
                    request=request,
                    verification_harness_source=verification_harness_source,
                    proof_job_id=proof_job_id,
                    run_id=run_id,
                    problem_id=problem_id,
                    generated=generated,
                    model_attempt=model_attempt,
                    model_attempt_verification=model_attempt_verification,
                    verification=verification,
                    diagnostics=diagnostics,
                    attempts=attempts,
                    on_status=on_status,
                    termination_reason_override="artifact_store_failure",
                )

            if verification.success:
                return self._persist_and_emit(
                    request=request,
                    verification_harness_source=verification_harness_source,
                    proof_job_id=proof_job_id,
                    run_id=run_id,
                    problem_id=problem_id,
                    generated=generated,
                    model_attempt=model_attempt,
                    model_attempt_verification=model_attempt_verification,
                    verification=verification,
                    diagnostics=diagnostics,
                    attempts=attempts,
                    on_status=on_status,
                )

            repair_feedback_diagnostics = _with_repair_stagnation(
                verification.diagnostics,
                failure_fingerprint_history,
            )
            diagnostics.extend(
                repair_feedback_diagnostics[len(verification.diagnostics) :]
            )
            repair_generation = self._repair_after_failure(
                request=request,
                generated=generated,
                feedback_diagnostics=repair_feedback_diagnostics,
                cumulative_diagnostics=diagnostics,
                problem_id=problem_id,
                attempt=attempt,
                repairs_used=repairs_used,
                attempt_evidence=attempts[-1],
                failure_history=failure_fingerprint_history,
                proof_job_id=proof_job_id,
                on_status=on_status,
            )
            if repair_generation is None:
                return self._persist_and_emit(
                    request=request,
                    verification_harness_source=verification_harness_source,
                    proof_job_id=proof_job_id,
                    run_id=run_id,
                    problem_id=problem_id,
                    generated=generated,
                    model_attempt=model_attempt,
                    model_attempt_verification=model_attempt_verification,
                    verification=verification,
                    diagnostics=diagnostics,
                    attempts=attempts,
                    on_status=on_status,
                )

            generated = repair_generation.generated
            current_repair_route = repair_generation.route_decision
            attempt += 1
            repairs_used += 1
