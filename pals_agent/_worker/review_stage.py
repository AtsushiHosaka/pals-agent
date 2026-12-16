"""Review stage of a proof-job delivery: the independent semantic review of a compiled candidate.

The statements come unchanged from ``SqsProofWorker._process_proof_job`` (``pals_agent/worker.py``).
"""

from __future__ import annotations

import math
from typing import Any

from pals_agent import t2_lane
from pals_agent._worker.candidates import (
    _semantic_review_evidence,
    _semantic_review_terminal_response,
    _semantic_review_unavailable_payload,
)
from pals_agent._worker.constants import _T2_CARRY, VisibilityExtender
from pals_agent._worker.fetch_stage import _FetchStageMixin
from pals_agent._worker.lean_matching import _persisted_target_declaration
from pals_agent._worker.ports import _NoProgressDelivery
from pals_agent._worker.status import _absent
from pals_agent._worker.values import (
    _required_generation_session_id,
    _required_verification_candidate_id,
    _unacked,
)
from pals_agent.explanation_v2 import draft_text_from_proof_job
from pals_agent.explanations import ProofSemanticReviewUnavailable
from pals_agent.runtime_latency import latency_label, latency_stage


class _ReviewStageMixin(_FetchStageMixin):
    """A delivery of a job in ``semantic_review``."""

    __slots__ = ()

    def _review_candidate(
        self, proof_job_id: str, *, proof_job: dict[str, Any], statement: str, language: str,
        claim_id: str | None, extend_visibility: VisibilityExtender | None,
    ) -> bool:
        lean_code = proof_job.get("lean_code")
        if not isinstance(lean_code, str) or not lean_code.strip():
            raise _NoProgressDelivery("semantic_review_lean_code_missing", proof_job)
        if _absent(proof_job, "verification_candidate_id"):
            raise _NoProgressDelivery("semantic_review_candidate_missing", proof_job)
        try:
            candidate_id = _required_verification_candidate_id(proof_job)
        except ValueError:
            # An id format this version does not know is not a missing one.
            return _unacked("review_candidate_id_unknown_format")
        is_recipe_attempt = proof_job.get("attempt_source") == "recipe"
        if is_recipe_attempt:
            return self._request_recipe_review(
                proof_job_id=proof_job_id,
                candidate_id=candidate_id,
                claim_id=claim_id,
                extend_visibility=extend_visibility,
            )
        if _absent(proof_job, "generation_session_id"):
            raise _NoProgressDelivery("semantic_review_session_missing", proof_job)
        try:
            generation_session_id = _required_generation_session_id(proof_job)
        except ValueError:
            return _unacked("review_session_id_unknown_format")
        stored_target = (
            proof_job["status_context"].get("target_declaration")
            if isinstance(proof_job.get("status_context"), dict)
            else None
        )
        if not isinstance(stored_target, dict):
            raise _NoProgressDelivery("semantic_review_target_missing", proof_job)
        target_declaration = _persisted_target_declaration(proof_job, lean_code)
        if target_declaration is None:
            # Declaration extraction is this version's parser, not the job's.
            return _unacked("review_target_unparsed")
        artifact_uri = proof_job.get("result_artifact_uri")
        if not isinstance(artifact_uri, str) or not artifact_uri:
            raise _NoProgressDelivery("semantic_review_artifact_missing", proof_job)
        # A legacy/stale job session may differ from the immutable candidate's
        # owner claim. Check before sending any source to the external reviewer.
        binding, binding_definitive = self._candidate_binding_lookup(
            proof_job_id=proof_job_id, candidate_id=candidate_id,
            claim_id=generation_session_id, lean_code=lean_code,
            result_artifact_uri=artifact_uri, source_binding_sha256=None,
        )
        if binding is None and binding_definitive:
            raise _NoProgressDelivery("semantic_review_binding_mismatch", proof_job)
        if binding is None or binding["candidate_status"] != "semantic_review":
            return _unacked("review_binding_unavailable")
        request_context = proof_job.get("request_context")
        formal_statement = (
            request_context.get("formal_statement")
            if isinstance(request_context, dict)
            else None
        )
        if not isinstance(formal_statement, str) or not formal_statement.strip():
            formal_statement = None
        timeout_seconds = self.settings.explanation_model_timeout_seconds
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or not 1 <= timeout_seconds <= 300
        ):
            return _unacked("review_timeout_invalid")
        if extend_visibility is not None:
            try:
                # The production reviewer permits at most three schema attempts,
                # each bounded by this timeout. Keep the delivery private for all
                # of them plus settlement margin; never acquire a generation claim.
                extend_visibility(3 * math.ceil(timeout_seconds) + 30)
            except Exception:
                return _unacked("review_visibility_failed")
        # The model call of the explanation does not depend on this review, only its claim and
        # write do (the API accepts them for a verified job). Start the call now and adopt it
        # after the approval is settled; every other outcome drops it. See
        # pals_agent.speculative_explanation.
        carry = _T2_CARRY.get()
        speculative = (
            carry.explanation if carry is not None else None
        ) or self._start_speculative_explanation(
            theorem_statement=statement, lean_code=lean_code, language=language,
            claim_id=claim_id, extend_visibility=extend_visibility,
            timeout_seconds=timeout_seconds,
        )
        try:
            try:
                with latency_stage("semantic_review"), latency_label("semantic_review"):
                    # T2: the review of exactly this source, started before the API's compile
                    # finished. A different source, a second use or no handle falls through
                    # to the ordinary call; a failed early call re-raises as a direct one.
                    review = (
                        carry.review.adopt(
                            theorem_statement=statement,
                            lean_code=lean_code,
                            language=language,
                            # Heterogeneous race only: the same bound the visibility
                            # extension reserves (a direct review may make three schema
                            # attempts, each up to the timeout). Off, the old value.
                            wait_seconds=(
                                3 * math.ceil(timeout_seconds) + 30
                                if t2_lane.hetero_race_enabled()
                                else timeout_seconds
                            ),
                        )
                        if carry is not None and carry.review is not None
                        else None
                    )
                    if review is None:
                        review = self._required_proof_reviewer().review_proof(
                            theorem_statement=statement,
                            formal_statement=formal_statement,
                            target_declaration=target_declaration,
                            lean_code=lean_code,
                            timeout_seconds=timeout_seconds,
                        )
            except Exception as exc:
                failure = _semantic_review_unavailable_payload(
                    candidate_id=candidate_id, mutation_claim_id=generation_session_id,
                    theorem_statement=statement, formal_statement=formal_statement,
                    lean_code=lean_code, target_declaration=target_declaration,
                    result_artifact_uri=artifact_uri, source_binding_sha256=None,
                    failure_kind=(
                        exc.failure_kind if isinstance(exc, ProofSemanticReviewUnavailable)
                        else "internal"
                    ),
                )
                try:
                    response = self.api_client.settle_proof_semantic_review_unavailable(
                        proof_job_id=proof_job_id, failure=failure,
                    )
                except Exception:
                    return _unacked("review_unavailable_settle_failed")
                return _semantic_review_terminal_response(
                    response, proof_job_id=proof_job_id
                ) or _unacked("review_unavailable_not_settled")
            evidence = _semantic_review_evidence(
                candidate_id=candidate_id,
                theorem_statement=statement,
                formal_statement=formal_statement,
                lean_code=lean_code,
                target_declaration=target_declaration,
                generator_session_id=generation_session_id,
                review=review,
            )
            approved = review.decision == "approved"
            try:
                response = self.api_client.settle_proof_semantic_review(
                    proof_job_id=proof_job_id, evidence=evidence,
                )
            except Exception:
                # A transport failure after settlement is ambiguous; readback/redelivery is the
                # only authority allowed to decide whether the durable state changed.
                return _unacked("review_settle_failed")
            settled = _semantic_review_terminal_response(
                response,
                proof_job_id=proof_job_id,
            )
            if not settled:
                return _unacked("review_not_settled")
            if not approved:
                return settled
            # The semantic-review delivery is the first point at which the proof is durably
            # verified.  Continue with learner-facing work on this receipt when it has a
            # claim; an explanation failure is isolated from this already-verified proof.
            if claim_id is None or extend_visibility is None:
                return True
            return self._ensure_summary_explanation(
                proof_job_id=proof_job_id,
                theorem_statement=statement,
                lean_code=lean_code,
                claim_id=claim_id,
                extend_visibility=extend_visibility,
                language=language,
                speculative=speculative,
                draft_text=draft_text_from_proof_job(proof_job),
            )
        finally:
            if speculative is not None:
                speculative.discard()  # A no-op once adopted; otherwise drops the result.
