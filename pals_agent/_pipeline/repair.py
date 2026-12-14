"""Repair after a failed attempt: early stop, alternate candidates and patch repair.

Moved without change from ``pals_agent/pipeline.py`` (pals#493); ``pals_agent.pipeline`` re-exports
every name.
"""

from __future__ import annotations

import time
from dataclasses import asdict
from typing import Any

from pals_agent import quality_events, step_timing, t2_lane
from pals_agent._pipeline.generation import _GenerationMixin
from pals_agent._pipeline.repair_policy import (
    _HARNESS_MISMATCH_CODES,
    _STATEMENT_MISMATCH_CODES,
    _repeated_mismatch_codes,
    _select_repair_route,
)
from pals_agent._pipeline.request_context import _request_context
from pals_agent._pipeline.trace import _emit, _is_provider_failure
from pals_agent._pipeline.types import (
    _NON_REPAIRABLE_DIAGNOSTIC_CODES,
    EARLY_STOP_DIAGNOSTIC_CODE,
    RepairGeneration,
    StatusCallback,
)
from pals_agent.models import (
    Diagnostic,
    GeneratedProof,
    GenerationFeedback,
    ProofRequest,
    RepairRouteDecision,
    RepairRouteSelectionError,
)
from pals_agent.proof_fastpaths import (
    _HARNESS_MISMATCH_CODE,
    _MODEL_DECIDES_CODES,
    deterministic_repair_route,
)


class _RepairMixin(_GenerationMixin):
    """Repair after a failed attempt of ``ProofPipeline``."""

    __slots__ = ()

    def _early_stop_or_observe(
        self,
        history: list[frozenset[str]],
        *,
        cumulative_diagnostics: list[Diagnostic],
        proof_job_id: str | None,
        attempt: int,
        repairs_used: int,
    ) -> bool:
        """True when the run must end here because of a repeated statement mismatch.

        Called only while repair budget remains, so a stop never replaces the budget reason.
        In observe mode the rule only emits an event and the run goes on.
        """
        stop_codes = None
        if self.stop_on_repeated_statement_mismatch:
            stop_codes = _repeated_mismatch_codes(
                history, _STATEMENT_MISMATCH_CODES, self.repeated_mismatch_window
            )
        elif self.stop_on_repeated_harness_mismatch:
            stop_codes = _repeated_mismatch_codes(
                history, _HARNESS_MISMATCH_CODES, self.repeated_mismatch_window
            )
        observed_codes = None
        if stop_codes is None and self.observe_repeated_statement_mismatch:
            observed_codes = _repeated_mismatch_codes(
                history, _STATEMENT_MISMATCH_CODES, self.repeated_mismatch_window
            )
            # Only the first match counts: a stop would have ended the job there, so a longer
            # streak must not be counted once per extra failure. A resumed worker sees at most
            # three failures, so for window 3 a streak past four can repeat; consumers keep the
            # first event per ``request_hash``.
            if observed_codes is not None and _repeated_mismatch_codes(
                history[:-1], _STATEMENT_MISMATCH_CODES, self.repeated_mismatch_window
            ) is not None:
                observed_codes = None
        codes = stop_codes or observed_codes
        if codes is None:
            return False
        stopped = stop_codes is not None
        if quality_events.enabled():
            quality_events.record_repair_early_stop(
                mode="stopped" if stopped else "observed",
                codes=sorted(codes),
                window=self.repeated_mismatch_window,
                attempts=attempt,
                repairs_used=repairs_used,
                repairs_remaining=self.max_repair_attempts - repairs_used,
                request_id=proof_job_id,
            )
        if stopped:
            cumulative_diagnostics.append(
                Diagnostic(
                    severity="error",
                    code=EARLY_STOP_DIAGNOSTIC_CODE,
                    message=(
                        "Lean repair stopped early: each of the last "
                        f"{self.repeated_mismatch_window} attempts failed only on the fixed "
                        "formal statement check ("
                        + ", ".join(sorted(codes))
                        + ")."
                    ),
                )
            )
        return stopped

    def _repair_after_failure(
        self,
        *,
        request: ProofRequest,
        generated: GeneratedProof,
        feedback_diagnostics: list[Diagnostic],
        cumulative_diagnostics: list[Diagnostic],
        problem_id: str,
        attempt: int,
        repairs_used: int,
        attempt_evidence: dict[str, Any],
        on_status: StatusCallback | None,
        failure_history: list[frozenset[str]] | None = None,
        proof_job_id: str | None = None,
    ) -> RepairGeneration | None:
        if any(
            diagnostic.code in _NON_REPAIRABLE_DIAGNOSTIC_CODES
            or _is_provider_failure(diagnostic)
            for diagnostic in feedback_diagnostics
        ):
            return None
        step_timing.set_attempt(attempt + 1)  # the repair generates the next attempt
        if repairs_used >= self.max_repair_attempts:
            cumulative_diagnostics.append(
                Diagnostic(
                    severity="error",
                    code="pals.repair_budget_exhausted",
                    message=(
                        "Lean repair stopped after using the configured budget of "
                        f"{self.max_repair_attempts} repair generations."
                    ),
                )
            )
            return None
        if self._early_stop_or_observe(
            failure_history or [],
            cumulative_diagnostics=cumulative_diagnostics,
            proof_job_id=proof_job_id,
            attempt=attempt,
            repairs_used=repairs_used,
        ):
            return None
        if not callable(getattr(self.generator, "repair", None)):
            cumulative_diagnostics.append(
                Diagnostic(
                    severity="error",
                    code="pals.repair_generator_unavailable",
                    message=(
                        "The configured generator cannot repair a failed Lean candidate."
                    ),
                )
            )
            return None

        base_feedback = GenerationFeedback(
            attempt=attempt,
            previous_lean_code=generated.lean_code,
            diagnostics=tuple(feedback_diagnostics),
            previous_draft=generated.draft,
            previous_sketch=generated.sketch,
        )
        alternate = self._try_alternate_candidate(
            request=request,
            feedback=base_feedback,
            cumulative_diagnostics=cumulative_diagnostics,
            problem_id=problem_id,
            attempt=attempt,
            repairs_used=repairs_used,
            attempt_evidence=attempt_evidence,
            on_status=on_status,
        )
        if alternate is not None:
            return alternate
        if t2_lane.patch_repair_enabled():
            patched = self._try_patch_repair(
                request=request,
                feedback=base_feedback,
                cumulative_diagnostics=cumulative_diagnostics,
                problem_id=problem_id,
                attempt=attempt,
                repairs_used=repairs_used,
                attempt_evidence=attempt_evidence,
                on_status=on_status,
            )
            if patched is not None:
                return patched
        try:
            route_decision = (
                deterministic_repair_route(request, base_feedback)
                if self.deterministic_repair_route
                else None
            ) or _select_repair_route(
                self.generator,
                request,
                base_feedback,
            )
        except RepairRouteSelectionError as exc:
            if exc.provider_failure:
                # Not a selection failure: the run ends as the provider failure it is.
                cumulative_diagnostics.append(
                    Diagnostic(
                        severity="error",
                        code="openai.error",
                        message=str(exc),
                        metadata={"provider_failure": exc.provider_failure},
                    )
                )
                return None
            route_failure_metadata = {
                "prompt": exc.prompt,
                "model": exc.model,
                "provider": exc.provider,
                "elapsed_ms": exc.elapsed_ms,
                "attempt_outputs": list(exc.attempt_outputs),
                "selector_attempts": [
                    asdict(selector_attempt)
                    for selector_attempt in exc.selector_attempts
                ],
            }
            cumulative_diagnostics.append(
                Diagnostic(
                    severity="error",
                    code="pals.repair_route_selection_failed",
                    message=str(exc),
                    metadata=route_failure_metadata,
                )
            )
            _emit(
                on_status,
                "repairing",
                cumulative_diagnostics,
                None,
                generated.lean_code,
                {
                    **_request_context(request, problem_id=problem_id),
                    "failed_attempt": attempt,
                    "repair_attempt": repairs_used + 1,
                    "repair_route_selection_failed": True,
                    "repair_route_prompt": exc.prompt,
                    "repair_route_model": exc.model,
                    "repair_route_provider": exc.provider,
                    "repair_route_elapsed_ms": exc.elapsed_ms,
                    "repair_route_attempt_outputs": list(exc.attempt_outputs),
                    "selector_attempts": [
                        asdict(selector_attempt)
                        for selector_attempt in exc.selector_attempts
                    ],
                    "attempt_evidence": attempt_evidence,
                    "max_repair_attempts": self.max_repair_attempts,
                },
            )
            return None
        feedback = GenerationFeedback(
            attempt=base_feedback.attempt,
            previous_lean_code=base_feedback.previous_lean_code,
            diagnostics=base_feedback.diagnostics,
            repair_route=route_decision.route,
            repair_rationale=route_decision.rationale,
            previous_draft=base_feedback.previous_draft,
            previous_sketch=base_feedback.previous_sketch,
        )
        _emit(
            on_status,
            "repairing",
            cumulative_diagnostics,
            None,
            generated.lean_code,
            {
                **_request_context(request, problem_id=problem_id),
                "failed_attempt": attempt,
                "repair_attempt": repairs_used + 1,
                "repair_route": route_decision.route,
                "repair_route_rationale": route_decision.rationale,
                "repair_route_raw_model_output": route_decision.raw_model_output,
                "repair_route_prompt": route_decision.prompt,
                "repair_route_model": route_decision.model,
                "repair_route_provider": route_decision.provider,
                "repair_route_elapsed_ms": route_decision.elapsed_ms,
                "repair_route_attempt_outputs": list(route_decision.attempt_outputs),
                "selector_attempts": [
                    asdict(selector_attempt)
                    for selector_attempt in route_decision.selector_attempts
                ],
                "attempt_evidence": attempt_evidence,
                "max_repair_attempts": self.max_repair_attempts,
                "feedback_diagnostics": [
                    diagnostic.to_api() for diagnostic in feedback_diagnostics
                ],
            },
        )
        repaired = self._generate_attempt(
            request=request,
            problem_id=problem_id,
            attempt=attempt + 1,
            repairs_used=repairs_used + 1,
            diagnostics=cumulative_diagnostics,
            feedback=feedback,
            on_status=on_status,
        )
        return RepairGeneration(generated=repaired, route_decision=route_decision)

    def _try_alternate_candidate(
        self,
        *,
        request: ProofRequest,
        feedback: GenerationFeedback,
        cumulative_diagnostics: list[Diagnostic],
        problem_id: str,
        attempt: int,
        repairs_used: int,
        attempt_evidence: dict[str, Any],
        on_status: StatusCallback | None,
    ) -> RepairGeneration | None:
        """T2 heterogeneous race: the other candidate of the first attempt, instead of a repair.

        The API compile of the submitted candidate failed. The race kept the candidate that did
        not win (it passed the same preflight); submitting it is the next attempt, counted as one
        repair exactly like a model repair, with no model call. Only for a plain compile failure
        and only once per delivery; a source identical to the failed one, a still-running call that
        misses the wait, or no alternate falls through to the ordinary repair.
        """
        slot = t2_lane.repair_alternate()
        if slot is None or not feedback.previous_lean_code.strip():
            return None
        codes = {d.code for d in feedback.diagnostics if d.severity == "error" and d.code}
        if (
            codes & _MODEL_DECIDES_CODES
            or _HARNESS_MISMATCH_CODE in codes
            or any(code.startswith("pals.") for code in codes)
        ):
            return None
        started = time.monotonic()
        wait, should_stop = t2_lane.alternate_wait()
        held = slot.take(wait, should_stop)
        if (
            held is None
            or not held.lean_code.strip()
            or held.lean_code == feedback.previous_lean_code
        ):
            return None
        _emit(
            on_status,
            "repairing",
            cumulative_diagnostics,
            None,
            feedback.previous_lean_code,
            {
                **_request_context(request, problem_id=problem_id),
                "failed_attempt": attempt,
                "repair_attempt": repairs_used + 1,
                "repair_route": "prove",
                "t2_alternate_candidate": True,
                "attempt_evidence": attempt_evidence,
                "max_repair_attempts": self.max_repair_attempts,
            },
        )
        decision = RepairRouteDecision(
            route="prove",
            rationale="T2 heterogeneous race: the held second candidate.",
            raw_model_output="",
            model=held.model,
            provider="pals-t2-alternate",
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
        return RepairGeneration(generated=held, route_decision=decision)

    def _try_patch_repair(
        self,
        *,
        request: ProofRequest,
        feedback: GenerationFeedback,
        cumulative_diagnostics: list[Diagnostic],
        problem_id: str,
        attempt: int,
        repairs_used: int,
        attempt_evidence: dict[str, Any],
        on_status: StatusCallback | None,
    ) -> RepairGeneration | None:
        """T2: a minimal edit of the failed source, without route selection or a handoff call.

        Used for the first ``PATCH_REPAIR_MAX_ROUNDS`` repairs of plain Lean failures only.
        Anything the model would have to route (statement/harness mismatches, preflight
        failures, repeated failures) and any patch that cannot be applied goes through the
        ordinary repair path, so this changes how fast a repair is made, not whether one is.
        """
        patcher = getattr(self.generator, "generate_patch", None)
        if (
            not callable(patcher)
            or repairs_used >= t2_lane.PATCH_REPAIR_MAX_ROUNDS
            or not feedback.previous_lean_code.strip()
        ):
            return None
        errors = [d for d in feedback.diagnostics if d.severity == "error"]
        codes = {d.code for d in errors if d.code}
        if (
            not errors
            or codes & _MODEL_DECIDES_CODES
            or _HARNESS_MISMATCH_CODE in codes
            or any(code.startswith("pals.") for code in codes)
        ):
            return None
        _emit(
            on_status,
            "repairing",
            cumulative_diagnostics,
            None,
            feedback.previous_lean_code,
            {
                **_request_context(request, problem_id=problem_id),
                "failed_attempt": attempt,
                "repair_attempt": repairs_used + 1,
                "repair_route": "prove",
                "t2_patch_repair": True,
                "attempt_evidence": attempt_evidence,
                "max_repair_attempts": self.max_repair_attempts,
            },
        )
        patched = patcher(request, feedback)
        if patched is None or not patched.lean_code.strip():
            return None
        patched = self._layout(patched, request)
        decision = RepairRouteDecision(
            route="prove",
            rationale="T2 patch repair from a sanitised failure summary.",
            raw_model_output="",
            model=patched.model,
            provider="pals-t2-patch",
            elapsed_ms=patched.elapsed_ms,
        )
        return RepairGeneration(generated=patched, route_decision=decision)
