"""Attempt generation: layout, splicing, the fast first candidate and the first-attempt race.

Moved without change from ``pals_agent/pipeline.py`` (pals#493); ``pals_agent.pipeline`` re-exports
every name.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from typing import Any, cast

from pals_agent import step_timing, t2_lane
from pals_agent._pipeline import facade as _api
from pals_agent._pipeline.fields import _ProofPipelineFields
from pals_agent._pipeline.repair_policy import _aligned_with_request
from pals_agent._pipeline.request_context import _request_context, _validate_formal_harness
from pals_agent._pipeline.staged import (
    _generate_staged_attempt,
    _repair_generated,
    _staged_generator,
)
from pals_agent._pipeline.trace import _emit
from pals_agent._pipeline.types import LeanGenerator, StatusCallback, _RacedCandidate
from pals_agent._pipeline.validation import validate_generated_lean
from pals_agent.explanations import target_matches_statement
from pals_agent.lean_hygiene import normalise_source_header
from pals_agent.lean_layout import normalise_signature_layout
from pals_agent.lean_target import extract_single_target_declaration
from pals_agent.lean_templates import template_proof_for_request
from pals_agent.models import Diagnostic, GeneratedProof, GenerationFeedback, ProofRequest
from pals_agent.proof_fastpaths import splice_formal_harness


class _GenerationMixin(_ProofPipelineFields):
    """Attempt generation of ``ProofPipeline``."""

    __slots__ = ()

    def _layout(self, generated: GeneratedProof, request: ProofRequest) -> GeneratedProof:
        """The one place a produced source takes its normalised layout (idempotent)."""
        if not generated.lean_code:
            return generated
        code = generated.lean_code
        # Two independent fixes: the whitespace-only signature layout (its own setting) and the
        # source hygiene (its own flag).
        if self.signature_layout_normalisation:
            code = normalise_signature_layout(code)
        # A request with a formal statement carries its own header, which the output must contain
        # verbatim (the harness check): its imports and opens are never rewritten.
        if t2_lane.source_hygiene_enabled() and not request.formal_statement:
            code = normalise_source_header(code)
        return generated if code == generated.lean_code else replace(generated, lean_code=code)

    def _fast_first_candidate(self, request: ProofRequest) -> GeneratedProof | None:
        """The fast first attempt's source when it passes the same checks a generated one must;
        None (and the ordinary generation) otherwise.  Never raises."""
        try:
            proposal = self.fast_first_attempt.propose(
                request.prompt, formal_statement=request.formal_statement
            )
            for source in proposal.sources:
                if validate_generated_lean(
                    request, source,
                    verification_harness=request.formal_statement,
                    require_single_target=True,
                ):
                    continue
                target = extract_single_target_declaration(source)
                if target is None or not target_matches_statement(request.prompt, target):
                    continue
                return GeneratedProof(
                    lean_code=source,
                    model="fast-first-attempt",
                    raw_model_output="[fast-first-attempt]",
                    provider="pals-fast-first-attempt",
                )
        except Exception:  # noqa: BLE001 - the ordinary first attempt is always available
            return None
        return None

    def _generate_attempt(
        self,
        *,
        request: ProofRequest,
        problem_id: str,
        attempt: int,
        repairs_used: int,
        diagnostics: list[Diagnostic],
        feedback: GenerationFeedback | None,
        on_status: StatusCallback | None,
    ) -> GeneratedProof:
        """Every first attempt and model repair, in the layout the deployed verifier can audit."""
        # Cheap-first: only the first, un-raced attempt takes the fast effort; a repair never does.
        cheap = (
            t2_lane.cheap_first_enabled()
            and feedback is None
            and not t2_lane.parallel_candidates_enabled()
        )
        with t2_lane.candidate_variant(0) if cheap else nullcontext():
            return self._layout(
                self._generate_attempt_spliced(
                    request=request,
                    problem_id=problem_id,
                    attempt=attempt,
                    repairs_used=repairs_used,
                    diagnostics=diagnostics,
                    feedback=feedback,
                    on_status=on_status,
                ),
                request,
            )

    def _generate_attempt_spliced(
        self,
        *,
        request: ProofRequest,
        problem_id: str,
        attempt: int,
        repairs_used: int,
        diagnostics: list[Diagnostic],
        feedback: GenerationFeedback | None,
        on_status: StatusCallback | None,
    ) -> GeneratedProof:
        step_timing.set_attempt(attempt)
        generated = self._generate_attempt_unspliced(
            request=request,
            problem_id=problem_id,
            attempt=attempt,
            repairs_used=repairs_used,
            diagnostics=diagnostics,
            feedback=feedback,
            on_status=on_status,
        )
        if not self.harness_splice or not request.formal_statement:
            return generated
        if not generated.lean_code.strip() or _validate_formal_harness(
            formal_statement=request.formal_statement,
            lean_code=generated.lean_code,
        ) == []:
            return generated
        spliced = splice_formal_harness(generated.lean_code, request.formal_statement)
        if spliced is None or _validate_formal_harness(
            formal_statement=request.formal_statement,
            lean_code=spliced,
        ):
            return generated
        return replace(generated, lean_code=spliced)

    def _generate_attempt_unspliced(
        self,
        *,
        request: ProofRequest,
        problem_id: str,
        attempt: int,
        repairs_used: int,
        diagnostics: list[Diagnostic],
        feedback: GenerationFeedback | None,
        on_status: StatusCallback | None,
    ) -> GeneratedProof:
        repair_route = feedback.repair_route if feedback is not None else "draft"
        context: dict[str, Any] = {
            **_request_context(request, problem_id=problem_id),
            "attempt": attempt,
            "repair_attempt": repairs_used if feedback is not None else None,
            "repair_route": repair_route if feedback is not None else None,
            "repair_route_rationale": (
                feedback.repair_rationale if feedback is not None else None
            ),
            "max_repair_attempts": self.max_repair_attempts,
        }

        if feedback is None and self.deterministic_templates:
            template = template_proof_for_request(request)
            if template is not None:
                _emit(
                    on_status,
                    "proving",
                    diagnostics,
                    None,
                    None,
                    {
                        **context,
                        "dsp_stage": "prove",
                        "deterministic_template": template.prover_id,
                    },
                )
                return GeneratedProof(
                    lean_code=template.lean_code,
                    model=template.prover_id,
                    raw_model_output=f"[template] {template.prover_id}",
                    provider="pals-template",
                )

        if (
            feedback is None
            and self.fast_first_attempt is not None
            and self.verification_mode == "api_reconcile"
        ):
            fast = self._fast_first_candidate(request)
            if fast is not None:
                _emit(
                    on_status, "proving", diagnostics, None, None,
                    {**context, "dsp_stage": "prove", "fast_first_attempt": True},
                )
                return fast

        staged_generator = _staged_generator(self.generator)
        if staged_generator is not None:
            return _generate_staged_attempt(
                generator=staged_generator,
                request=request,
                feedback=feedback,
                repair_route=repair_route,
                diagnostics=diagnostics,
                context=context,
                on_status=on_status,
                verifier=self.verifier,
                sketch_failure_proceeds_to_prove=self.sketch_failure_proceeds_to_prove,
                sketch_mechanical_repair=self.sketch_mechanical_repair,
                sketch_parallel=self.sketch_parallel,
                deterministic_templates=self.deterministic_templates,
                race=(
                    (
                        lambda prove_once: self._race_first_attempt(
                            request, lambda: self._layout(prove_once(), request)
                        )
                    )
                    if feedback is None
                    and t2_lane.parallel_candidates_enabled()
                    and (
                        (self.verification_mode == "local" and self.verifier is not None)
                        or self.verification_mode == "api_reconcile"
                    )
                    else None
                ),
                draft_beside_proof=self.verification_mode == "local",
            )

        _emit(
            on_status,
            "proving",
            diagnostics,
            None,
            feedback.previous_lean_code if feedback is not None else None,
            {
                **context,
                "dsp_stage": "prove",
                "single_stage_generator": True,
                "model": getattr(self.generator, "model", None),
                "feedback_diagnostics": (
                    [diagnostic.to_api() for diagnostic in feedback.diagnostics]
                    if feedback is not None
                    else []
                ),
            },
        )

        if feedback is None:
            return cast(LeanGenerator, self.generator).generate(request)

        repaired = _repair_generated(self.generator, request, feedback)
        if repaired is None:
            raise RuntimeError("repair generation was requested for a non-repairable generator")
        return repaired

    def _race_first_attempt(
        self, request: ProofRequest, prove_once: Callable[[], GeneratedProof]
    ) -> GeneratedProof:
        """T2: ``CANDIDATE_COUNT`` first-attempt proofs generated and compiled concurrently.

        The first candidate that passes preflight and Lean wins; the others are cancelled before
        they compile (a model call already sent still bills, and is counted by the race). Its Lean
        result is memoised so the main loop does not compile it again. When nobody compiles, the
        candidate with the fewest errors is returned and repaired as an ordinary failure.
        """
        verifier = self.verifier
        memo = t2_lane.current_memo()
        preflight = t2_lane.current_preflight() or (
            lambda lean_code: validate_generated_lean(request, lean_code)
        )
        if verifier is None:
            return self._race_without_compile(request, prove_once, preflight)
        # Lean capacity for racing compiles. A candidate takes a slot, then checks the cancel
        # event *after* acquiring it: a loser that was queued behind the winner never compiles.
        slots = threading.BoundedSemaphore(t2_lane.lean_slots())

        def task(cancel: threading.Event) -> _RacedCandidate:
            generated = prove_once()
            code = generated.lean_code
            if not code.strip() or preflight(code) or cancel.is_set():
                return _RacedCandidate(generated, None)
            with slots:
                if cancel.is_set():
                    return _RacedCandidate(generated, None)
                # Only a candidate that has entered Lean starts its explanation and review: one
                # queued behind the winner and cancelled never costs a call.
                for speculative_run in (
                    t2_lane.current_explanation_run(),
                    t2_lane.current_review_run(),
                ):
                    if speculative_run is not None:
                        speculative_run.start(statement=request.prompt, lean_code=code)
                with step_timing.step("lean_check") as timing:
                    verification = verifier.verify(code)
                    if timing is not None:
                        timing.set_lean(verification.success, verification.diagnostics)
                if verification.success:
                    # Decided while still holding the slot, so a queued loser sees the cancel.
                    cancel.set()
            if memo is not None:
                memo.put(code, verification)
            return _RacedCandidate(generated, verification)

        def rank(value: _RacedCandidate) -> float:
            if value.verification is None:
                return 1_000.0
            return float(sum(d.severity == "error" for d in value.verification.diagnostics))

        result = t2_lane.race_candidates(
            [task] * t2_lane.CANDIDATE_COUNT,
            is_win=lambda value: value.verification is not None and value.verification.success,
            rank=rank,
        )
        if result.best is None:
            errors = [c.error for c in result.candidates if c.error is not None]
            raise errors[0] if errors else RuntimeError("no first-attempt candidate finished")
        assert result.best.value is not None
        return result.best.value.generated

    def _race_without_compile(
        self,
        request: ProofRequest,
        prove_once: Callable[[], GeneratedProof],
        preflight: Callable[[str], list[Diagnostic]],
    ) -> GeneratedProof:
        """T2 under API reconciliation: ``CANDIDATE_COUNT`` proofs generated at once, the first
        that passes the worker's own preflight (statement/target checks) is the one submitted.

        This process has no Lean, so a candidate is never ranked by a compile and the second one
        cannot raise the chance the compile passes: what the race buys is the faster of two model
        calls and a second chance at a preflight failure (which would otherwise cost a model
        repair). A loser's model call is already billed; it is tracked by the run's background
        set and its usage is forwarded when it ends. Raising the pass rate needs the API to
        compile an alternate candidate (docs/t2-lane-followups.md).
        """
        decided = threading.Lock()
        claimed = False
        winner: GeneratedProof | None = None
        background = t2_lane.current_background()
        slot: t2_lane.AlternateSlot | None = None
        if t2_lane.hetero_race_enabled():
            efforts = getattr(self.generator, "hetero_prove_efforts", lambda: None)()
            if efforts is None or None in efforts or len(set(efforts)) < 2:
                # Two candidates at the same effort are one candidate paid twice (a request's
                # chosen effort, the release model's fixed one, or no role bindings): no race.
                _api._logger.warning(
                    "t2_hetero_race_skipped reason=efforts_not_distinct efforts=%s", efforts
                )
                return prove_once()
        if t2_lane.hetero_race_enabled() and background is not None:
            # The candidate that does not win is kept: a failed API compile submits it instead of
            # asking the model for a repair.
            slot = background.alternate = t2_lane.AlternateSlot(t2_lane.CANDIDATE_COUNT)

        def task(cancel: threading.Event) -> _RacedCandidate:
            nonlocal claimed, winner
            try:
                generated = prove_once()
                code = generated.lean_code
                if not code.strip():
                    return _RacedCandidate(generated, None, preflight_errors=1_000)
                errors = sum(d.severity == "error" for d in preflight(code))
                if errors == 0 and not _aligned_with_request(request.prompt, code):
                    # A statement the worker would reject after the API compile (for example
                    # `True` for an x²-continuity request) is a loser, so a correct rival can
                    # still win.
                    errors = 1
                if errors == 0:
                    with decided:
                        if claimed or cancel.is_set():
                            if slot is not None:
                                slot.offer(generated)
                            return _RacedCandidate(generated, None, preflight_errors=0)
                        claimed = True
                        winner = generated
                        cancel.set()
                return _RacedCandidate(generated, None, preflight_errors=errors)
            finally:
                if slot is not None:
                    slot.finished_one()

        result = t2_lane.race_candidates(
            [task] * t2_lane.CANDIDATE_COUNT,
            is_win=lambda value: value.preflight_errors == 0,
            rank=lambda value: float(value.preflight_errors or 0),
        )
        if result.best is None:
            errors_raised = [c.error for c in result.candidates if c.error is not None]
            raise errors_raised[0] if errors_raised else RuntimeError("no candidate finished")
        assert result.best.value is not None
        # The candidate that took the race is the one submitted, even when a rival with a lower
        # index had finished by the time the result was read (that rival is the held alternate).
        # Off (the nd_k2_par race alone), the result is unchanged: the race's own best.
        if winner is not None and slot is not None:
            return winner
        return result.best.value.generated
