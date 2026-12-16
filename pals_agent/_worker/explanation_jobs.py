"""Explanation jobs, the speculative explanation and recipe review of ``SqsProofWorker``.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

import time
from contextlib import ExitStack
from typing import Any

from pals_agent._worker import facade as _api
from pals_agent._worker.candidates import _semantic_review_terminal_response
from pals_agent._worker.clarifications import _ClarificationsMixin
from pals_agent._worker.constants import (
    _MAX_EXPLANATION_MODEL_CALLS,
    _NON_VERIFIED_TERMINAL_STATES,
    VisibilityExtender,
)
from pals_agent._worker.messages import _terminal_response_persisted
from pals_agent._worker.repair_seed import (
    _generate_reviewed_candidate,
    _optional_keyword,
    _remember,
)
from pals_agent._worker.review_evidence import (
    _generation_failure_reason,
    _log_generation_failure,
    _note_review_flag_contradiction,
    _note_single_sample_remarks,
    _output_review_evidence,
    _public_explanation_content,
    _review_failure_reason,
)
from pals_agent._worker.values import (
    _canonical_json_sha256,
    _required_output_language,
    _required_text,
)
from pals_agent.api_client import PalsApiError
from pals_agent.explanation_fallback import (
    deliver_unreviewed_explanation,
    explanation_fallback_enabled,
)
from pals_agent.explanation_v2 import draft_text_from_proof_job, select_v2
from pals_agent.explanations import (
    ExplanationDeadlineExceeded,
    ProofExplanation,
    ProofOutputReview,
    ProofOutputReviewError,
    _requires_epsilon_delta,
)
from pals_agent.recipe_review_dispatch import RecipeReviewDispatcher
from pals_agent.runtime_latency import latency_label, latency_stage
from pals_agent.speculative_explanation import SpeculativeExplanation
from pals_agent.template_explanation import fixed_explanation_for
from pals_agent.usage import reporter_active, usage_scope


class _ExplanationJobsMixin(_ClarificationsMixin):
    """Explanation jobs of ``SqsProofWorker``."""

    __slots__ = ()

    def process_explanation_retry(
        self,
        proof_job_id: str,
        *,
        retry_id: str,
        claim_id: str,
        extend_visibility: VisibilityExtender,
    ) -> bool:
        if getattr(self.settings, "proof_capability", "full") != "full":
            return False
        proof_job = self.api_client.get_proof_job(proof_job_id)
        if proof_job.get("state") != "verified":
            return proof_job.get("state") in _NON_VERIFIED_TERMINAL_STATES
        context = proof_job.get("request_context", {})
        if not isinstance(context, dict):
            return False
        with ExitStack() as stack:
            try:
                payload = (
                    self.api_client.get_proof_job_chat_input(proof_job_id)
                    if context.get("chat_route") is not None else None
                )
                stack.enter_context(_api.linked_chat_scope(context, payload))
            except (PalsApiError, ValueError, TypeError, KeyError):
                return False
            return self._ensure_summary_explanation(
                proof_job_id=proof_job_id,
                theorem_statement=_required_text(proof_job, "theorem_statement"),
                lean_code=_required_text(proof_job, "lean_code"),
                language=_required_output_language(proof_job),
                claim_id=claim_id,
                extend_visibility=extend_visibility,
                retry_id=retry_id,
                draft_text=draft_text_from_proof_job(proof_job),
            )

    def _start_speculative_explanation(
        self,
        *,
        theorem_statement: str,
        lean_code: str,
        language: str,
        claim_id: str | None,
        extend_visibility: VisibilityExtender | None,
        timeout_seconds: float,
    ) -> SpeculativeExplanation | None:
        """Begin the first explanation call early, only where this delivery will go on to use it.

        Not started unless the delivery can take the explanation claim after an approval
        (a claim id and a visibility extender), the explainer and both reviewers exist, and the
        switch is on. Missing pieces would otherwise spend a model call that nothing can use.
        """
        if (
            not getattr(self.settings, "speculative_explanation_enabled", False)
            or (
                self._fixed_explanation_enabled()
                and fixed_explanation_for(lean_code, language) is not None
            )
            or claim_id is None
            or extend_visibility is None
            or self.explainer is None
            or self.proof_reviewer is None
            or self.output_reviewer is None
        ):
            return None
        # Same span a claimed explanation is given for all of its model calls.
        deadline = self.monotonic() + _MAX_EXPLANATION_MODEL_CALLS * timeout_seconds
        try:
            return SpeculativeExplanation.start(
                explain=self.explainer.explain,
                theorem_statement=theorem_statement,
                lean_code=lean_code,
                language=language,
                deadline=deadline,
                timeout_seconds=timeout_seconds,
            )
        except Exception:  # noqa: BLE001 -- an early start is an optimisation only.
            return None

    def _ensure_summary_explanation(
        self,
        *,
        proof_job_id: str,
        theorem_statement: str,
        lean_code: str,
        claim_id: str,
        extend_visibility: VisibilityExtender,
        language: str,
        retry_id: str | None = None,
        speculative: SpeculativeExplanation | None = None,
        draft_text: str | None = None,
    ) -> bool:
        acquisition = self._acquire(
            resource_kind="explanation",
            resource_id=proof_job_id,
            claim_id=claim_id,
            extend_visibility=extend_visibility,
            request=lambda required_lease_ms: self.api_client.upsert_proof_explanation(
                proof_job_id=proof_job_id,
                state="generating",
                claim_id=claim_id,
                required_lease_ms=required_lease_ms,
                **_optional_keyword("retry_id", retry_id),
            ),
        )
        if acquisition.permit is None:
            return acquisition.acknowledge

        permit = acquisition.permit
        private_review_failures: list[dict[str, Any]] = []
        candidates: list[ProofExplanation] = []
        started_at = time.monotonic()

        def fail(code: str, reason: str, *, log: str) -> bool:
            log_failure(log)
            if explanation_fallback_enabled():
                # pals-agent#144: a candidate that QA rejected is never sent, whatever failed
                # afterwards (a deadline or a generation error while writing the correction).
                content = _public_explanation_content(candidates[-1]) if candidates else None
                if content is not None and _canonical_json_sha256(content) in {
                    item["candidate_sha256"]
                    for item in private_review_failures
                    if item["category"] == "rejected"
                }:
                    content = None
                response = deliver_unreviewed_explanation(
                    self.api_client, proof_job_id=proof_job_id, claim_id=claim_id,
                    theorem_statement=theorem_statement, lean_code=lean_code, language=language,
                    reason=reason, private_review_failures=private_review_failures,
                    candidate_content=content,
                )
                if response is not None:
                    return _terminal_response_persisted(
                        response, resource_kind="explanation", resource_id=proof_job_id
                    )
            return self._write_explanation_failure(
                proof_job_id=proof_job_id, claim_id=claim_id, code=code, language=language,
                private_review_failures=private_review_failures,
            )

        def log_failure(reason: str) -> None:
            _log_generation_failure(
                "explanation",
                proof_job_id,
                reason,
                started_at=started_at,
                language=language,
                x_squared_gate=_requires_epsilon_delta(theorem_statement, lean_code),
                lean_lines=len(lean_code.splitlines()),
            )

        try:
            reviewer = self._required_output_reviewer()

            def pregenerated_explanation(feedback: Any) -> ProofExplanation | None:
                """The reviewed fixed text or the early candidate, for the first attempt only.

                Tried before any model writer, v1 or v2, so a flag on the writer never bypasses
                them. Each result is only a candidate: the same review and final write follow.
                """
                if feedback is not None:
                    return None
                if self._fixed_explanation_enabled():
                    # The proof is exactly the x² template: its explanation is a reviewed fixed
                    # text; a rejection falls back to the model writer.
                    fixed = fixed_explanation_for(lean_code, language)
                    if fixed is not None:
                        return fixed
                if speculative is not None:
                    # Generated while the semantic review ran; used only now, with the claim held.
                    # The held usage is reported against this claim; with no reporter active
                    # adopt() would otherwise leave it unreported.
                    reporter = (
                        None if reporter_active()
                        else self._claim_usage_reporter(proof_job_id, claim_id)
                    )
                    with usage_scope(reporter) if reporter is not None else ExitStack():
                        return speculative.adopt(
                            theorem_statement=theorem_statement,
                            lean_code=lean_code,
                            language=language,
                            wait_seconds=permit.deadline - self.monotonic(),
                        )
                return None

            def generate_explanation(feedback: Any) -> ProofExplanation:
                with latency_label("explain"):
                    return self._required_explainer().explain(
                        theorem_statement=theorem_statement,
                        lean_code=lean_code,
                        verified=True,
                        language=language,
                        deadline=permit.deadline,
                        timeout_seconds=permit.timeout_seconds,
                        **_optional_keyword("review_feedback", feedback),
                    )

            def review_explanation(candidate: ProofExplanation) -> ProofOutputReview:
                with latency_label("explanation_review"):
                    return reviewer.review_explanation(
                        theorem_statement=theorem_statement,
                        lean_code=lean_code,
                        explanation=candidate,
                        language=language,
                        deadline=permit.deadline,
                        timeout_seconds=permit.timeout_seconds,
                    )

            # PALS_EXPLANATION_V2_ENABLED: Draft-aware writer and defect-list review (default off).
            v2, v2_skipped = select_v2(
                explainer=self.explainer, reviewer=reviewer, draft_text=draft_text,
                theorem_statement=theorem_statement, lean_code=lean_code, language=language,
                deadline=permit.deadline, timeout_seconds=permit.timeout_seconds,
                monotonic=self.monotonic,
            )
            if v2 is None and v2_skipped != "flag_off":
                _api._logger.warning(
                    "explanation_v2_fallback_to_v1 proof_job=%s reason=%s",
                    proof_job_id, v2_skipped,
                )
            model_write = v2.generate if v2 is not None else generate_explanation

            def write(feedback: Any) -> ProofExplanation:
                early = pregenerated_explanation(feedback)
                return early if early is not None else model_write(feedback)

            with latency_stage("explanation"):
                explanation, review = _generate_reviewed_candidate(
                    generate=lambda feedback: _remember(candidates, write(feedback)),
                    review=v2.review if v2 is not None else review_explanation,
                    content_of=_public_explanation_content,
                    failures=private_review_failures,
                )
            _note_review_flag_contradiction("explanation", proof_job_id, review)
            _note_single_sample_remarks("explanation", proof_job_id, review)
            content = _public_explanation_content(explanation)
            review_evidence = _output_review_evidence(
                kind="explanation",
                proof_job_id=proof_job_id,
                clarification_id=None,
                content=content,
                lean_code=lean_code,
                parent_explanation_content=None,
                generator_session_id=claim_id,
                review=review,
            )
            self._raise_if_generation_deadline_reached(permit.deadline)
        except ExplanationDeadlineExceeded:
            return fail("pals.explanation_deadline_exceeded", "timeout", log="deadline")
        except ProofOutputReviewError as exc:
            return fail(
                "pals.explanation_review_failed",
                "qa_rejected" if exc.category == "rejected" else "qa_unavailable",
                log=_review_failure_reason(private_review_failures),
            )
        except Exception as exc:
            return fail(
                "pals.explanation_failed", "generation_failed", log=_generation_failure_reason(exc)
            )

        try:
            response = self.api_client.upsert_proof_explanation(
                proof_job_id=proof_job_id,
                state="completed",
                claim_id=claim_id,
                content=content,
                review_evidence=review_evidence,
                **_optional_keyword("private_review_failures", private_review_failures),
            )
        except PalsApiError as exc:
            if exc.error_code == "proof_explanation_reference_mismatch":
                log_failure("reference_mismatch")
                return self._write_explanation_failure(
                    proof_job_id=proof_job_id,
                    claim_id=claim_id,
                    code="pals.explanation_reference_mismatch",
                    language=language,
                    require_failed_terminal=True,
                    private_review_failures=private_review_failures,
                )
            return False
        except Exception:
            return False
        return _terminal_response_persisted(
            response,
            resource_kind="explanation",
            resource_id=proof_job_id,
        )

    def _request_recipe_review(
        self, *, proof_job_id: str, candidate_id: str,
        claim_id: str | None, extend_visibility: VisibilityExtender | None,
    ) -> bool:
        dispatcher = self.recipe_review_dispatcher
        if dispatcher is None:
            url = getattr(self.settings, "recipe_reviewer_url", None)
            secret = getattr(self.settings, "recipe_review_requester_secret", None)
            if not url or not secret:
                return False
            dispatcher = RecipeReviewDispatcher(url, secret)
        timeout = self.settings.explanation_model_timeout_seconds * 2 + 45
        try:
            if extend_visibility is not None:
                extend_visibility(timeout + 30)
            dispatcher.request(
                proof_job_id=proof_job_id, candidate_id=candidate_id, timeout_seconds=timeout,
            )
            persisted = self.api_client.get_proof_job(proof_job_id)
        except Exception:
            # The isolated actor may have committed even if its HTTP response was lost.
            # Keep the SQS receipt; a later authoritative read resolves that uncertainty.
            return False
        if not _semantic_review_terminal_response(persisted, proof_job_id=proof_job_id):
            return False
        if persisted["state"] == "failed" or claim_id is None or extend_visibility is None:
            return True
        lean_code = persisted.get("lean_code")
        if not isinstance(lean_code, str) or not lean_code.strip():
            return False
        return self._ensure_summary_explanation(
            proof_job_id=proof_job_id,
            theorem_statement=_required_text(persisted, "theorem_statement"),
            lean_code=lean_code, claim_id=claim_id, extend_visibility=extend_visibility,
            language=_required_output_language(persisted),
        )
