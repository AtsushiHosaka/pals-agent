"""Proof-job delivery, no-progress terminalization, T2 carry and the selected recipe candidate.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import replace
from typing import Any

from pals_agent import t2_lane
from pals_agent._worker import facade as _api
from pals_agent._worker.constants import (
    _DELIVERY_RECEIVE_COUNT,
    _NO_PROGRESS_TERMINALIZABLE_STATES,
    _NO_PROGRESS_TERMINALIZE_RECEIVE_COUNT,
    _NON_VERIFIED_TERMINAL_STATES,
    _T2_CARRY,
    VisibilityExtender,
    _EarlyExplainer,
    _T2Carry,
)
from pals_agent._worker.ports import _NoProgressDelivery
from pals_agent._worker.reconciliation import _ReconciliationMixin
from pals_agent._worker.repair_seed import _recipe_candidate_artifact_uri
from pals_agent._worker.status import _observed_job
from pals_agent._worker.values import _canonical_json_sha256, _text_sha256, _unacked
from pals_agent.api_client import PalsApiError
from pals_agent.pipeline import ProofPipeline
from pals_agent.recipe_attempt import RecipeAttemptV1
from pals_agent.runtime_latency import link_latency_request, note_latency
from pals_agent.template_explanation import fixed_explanation_for
from pals_agent.usage import usage_scope


class _ProofJobsMixin(_ReconciliationMixin):
    """Proof-job delivery and the T2 carry of ``SqsProofWorker``."""

    __slots__ = ()

    def process_proof_job(
        self,
        proof_job_id: str,
        *,
        claim_id: str | None = None,
        extend_visibility: VisibilityExtender | None = None,
        delivery_attempt: int | None = None,
        resume_with: dict[str, Any] | None = None,
    ) -> bool:
        """Process one delivery of a proof job.

        `resume_with` is only for a call made inside this same delivery right after the wait for
        Lean reconciliation: the job that wait just read. It replaces the repeated job read and
        the repeated chat-input binding, whose scope the delivery already holds.

        `delivery_attempt` is the queue's receive count for this message. It is only used to
        stop a job that keeps failing closed for reasons carried by its own data; callers that
        do not know it (or recurse within one delivery) never terminalize.
        """
        if getattr(self.settings, "proof_capability", "full") != "full":
            return _unacked("proof_capability")
        proof_job = (
            resume_with if resume_with is not None else self.api_client.get_proof_job(proof_job_id)
        )
        if proof_job.get("state") in _NON_VERIFIED_TERMINAL_STATES:
            return True
        receive_token = (
            _DELIVERY_RECEIVE_COUNT.set(delivery_attempt) if delivery_attempt is not None else None
        )
        try:
            return self._process_proof_job_delivery(
                proof_job_id, proof_job=proof_job, claim_id=claim_id,
                extend_visibility=extend_visibility, scope_held=resume_with is not None,
            )
        except _NoProgressDelivery as stalled:
            if (
                delivery_attempt is None
                or delivery_attempt < _NO_PROGRESS_TERMINALIZE_RECEIVE_COUNT
            ):
                return _unacked("no_progress_wait")
            return self._terminalize_no_progress(
                proof_job_id, stalled=stalled, delivery_attempt=delivery_attempt,
            )
        finally:
            if receive_token is not None:
                _DELIVERY_RECEIVE_COUNT.reset(receive_token)

    def _process_proof_job_delivery(
        self,
        proof_job_id: str,
        *,
        proof_job: dict[str, Any],
        claim_id: str | None,
        extend_visibility: VisibilityExtender | None,
        scope_held: bool = False,
    ) -> bool:
        context = proof_job.get("request_context", {})
        if not isinstance(context, dict):
            raise _NoProgressDelivery("request_context_invalid", proof_job)
        link_latency_request(context.get("proof_request_id"))
        if scope_held:
            # This delivery already validated and entered this job's chat binding; the request
            # context is immutable, so entering it again would only repeat the fetch.
            return self._process_proof_job(
                proof_job_id, proof_job=proof_job, claim_id=claim_id,
                extend_visibility=extend_visibility,
            )
        with ExitStack() as stack:
            try:
                payload = (
                    self.api_client.get_proof_job_chat_input(proof_job_id)
                    if context.get("chat_route") is not None else None
                )
                stack.enter_context(_api.linked_chat_scope(context, payload))
            except (PalsApiError, ValueError, TypeError, KeyError):
                # What this scope rejects depends on the worker's own version (the models and
                # route it knows, its image parser), so a newer worker may accept the same job.
                # Not a verdict about the job: leave it for redelivery.
                return _unacked("chat_input_rejected")
            return self._process_proof_job(
                proof_job_id, proof_job=proof_job, claim_id=claim_id,
                extend_visibility=extend_visibility,
            )

    def _terminalize_no_progress(
        self,
        proof_job_id: str,
        *,
        stalled: _NoProgressDelivery,
        delivery_attempt: int,
    ) -> bool:
        """Ask the API to end a job that cannot progress. No claim is taken or left.

        The API refuses while a live worker holds the job, while its own verifier still has a
        compile pending, or when the job is no longer what this delivery saw; any refusal or
        failure returns False and the next delivery asks again.
        """
        snapshot = stalled.proof_job
        if snapshot.get("state") not in _NO_PROGRESS_TERMINALIZABLE_STATES:
            return _unacked("no_progress_state_not_terminalizable")
        if _api._has_pending_api_candidate(snapshot):
            # The API-owned verifier still has work in flight.
            return _unacked("no_progress_candidate_pending")
        try:
            response = self.api_client.terminalize_stalled_proof_job(
                proof_job_id=proof_job_id,
                receive_count=delivery_attempt,
                observed=_observed_job(snapshot),
            )
        except Exception:
            return _unacked("no_progress_terminalize_failed")
        if not isinstance(response, dict) or response.get("outcome") not in {
            "terminalized", "already_terminal",
        }:
            return _unacked("no_progress_terminalize_refused")
        note_latency("no_progress_terminalized", 1)
        _api._logger.warning(
            "worker_proof_job_no_progress_terminalized reason=%s receive_count=%d job_sha256=%s",
            stalled.reason, delivery_attempt, _text_sha256(proof_job_id)[:16],
        )
        return True

    def _with_t2_calls(self, pipeline: Any, language: str) -> Any:
        """The pipeline given the explainer and reviewer the T2 switches ask it to start early.

        Under API reconciliation only. Every switch is off by default, so without one the
        pipeline is returned unchanged. A source the fixed template explanation covers never
        starts an explanation call.
        """
        if not isinstance(pipeline, ProofPipeline) or pipeline.verification_mode != "api_reconcile":
            return pipeline
        explainer = reviewer = None
        if (
            t2_lane.parallel_explanation_enabled()
            and self.explainer is not None
            and self.output_reviewer is not None  # the summary path cannot adopt it without one
        ):
            inner = self.explainer
            fixed_enabled = self._fixed_explanation_enabled()

            def explain(*, theorem_statement: str, lean_code: str, **rest: Any) -> Any:
                if fixed_enabled and fixed_explanation_for(lean_code, rest["language"]) is not None:
                    raise RuntimeError("fixed_explanation_covers_this_source")
                configured = getattr(self.settings, "explanation_model_timeout_seconds", None)
                if (
                    t2_lane.hetero_race_enabled()
                    and isinstance(configured, (int, float))
                    and configured > 0
                ):
                    # A direct call would use the configured timeout; so must the early one,
                    # or a slow but successful explanation would fail only when started early.
                    rest["timeout_seconds"] = float(configured)
                return inner.explain(
                    theorem_statement=theorem_statement, lean_code=lean_code, **rest
                )

            explainer = _EarlyExplainer(explain)
        if t2_lane.parallel_review_enabled() and self.proof_reviewer is not None:
            reviewer = self.proof_reviewer
        if explainer is None and reviewer is None:
            return pipeline
        return replace(
            pipeline, explainer=explainer, reviewer=reviewer, explanation_language=language
        )

    def _settle_t2_carry(
        self, carry: _T2Carry, *, proof_job_id: str, claim_id: str | None
    ) -> None:
        """Report what nobody adopted and wait briefly for the lane's running calls; never raises.

        Idempotent: ``take_usage_once`` hands each call's usage out once. A race loser that is
        still running after the wait reports itself when it ends (its context keeps the reporter),
        so it is only lost if this process exits first; the wait is bounded so a slow loser never
        holds the answer.
        """
        with suppress(Exception):
            reporter = self._claim_usage_reporter(proof_job_id, claim_id)
            with usage_scope(reporter) if reporter is not None else ExitStack():
                for handle in (carry.explanation, carry.review):
                    if handle is not None:
                        t2_lane.settle_unadopted(handle, timeout=10.0)
            carry.drain(5.0)

    @contextmanager
    def _t2_carry_scope(
        self, run_result: Any, *, proof_job_id: str, claim_id: str | None
    ) -> Iterator[_T2Carry | None]:
        """Hold the pipeline's T2 handles for one delivery; settle what nobody adopted.

        With every switch off the pipeline starts no handle and the run's background is empty, so
        nothing is held and the delivery is exactly the unchanged one.
        """
        explanation = getattr(run_result, "speculative_explanation", None)
        review = getattr(run_result, "speculative_review", None)
        background = getattr(run_result, "background", None)
        pending = getattr(background, "pending", None)
        if (
            background is not None and callable(pending) and pending() == 0
            and getattr(background, "alternate", None) is None  # a held second candidate
        ):
            background = None
        if explanation is None and review is None and background is None:
            yield None
            return
        carry = _T2Carry(explanation, review, background)
        try:
            yield carry
        finally:
            self._settle_t2_carry(carry, proof_job_id=proof_job_id, claim_id=claim_id)

    def _resume_with_carry(
        self,
        carry: _T2Carry | None,
        reconciled: dict[str, Any],
        *,
        proof_job_id: str,
        claim_id: str | None,
        extend_visibility: VisibilityExtender | None,
    ) -> bool:
        """Continue this delivery with the job the API just reconciled.

        Adoption forwards the held usage to the active reporter, so the resumed call runs under
        the claim's reporter. A failed compile goes on to a repair that is a whole nested run:
        settle the carry first so a crash during it cannot lose the calls' usage.
        """
        usable = carry is not None and reconciled.get("state") in ("semantic_review", "verified")
        if carry is not None and not usable:
            self._settle_t2_carry(carry, proof_job_id=proof_job_id, claim_id=claim_id)
        reporter = self._claim_usage_reporter(proof_job_id, claim_id)
        token = _T2_CARRY.set(carry if usable else None)
        # A failed compile of the winner may be answered by the race's other candidate instead of
        # a model repair (heterogeneous race only; the slot is None otherwise).
        alternate = (
            getattr(getattr(carry, "background", None), "alternate", None)
            if carry is not None and not usable else None
        )
        try:
            with (
                usage_scope(reporter) if reporter is not None and usable else ExitStack()
            ), t2_lane.alternate_for_repair(alternate):
                return self.process_proof_job(
                    proof_job_id,
                    claim_id=claim_id,
                    extend_visibility=extend_visibility,
                    resume_with=reconciled,
                )
        finally:
            _T2_CARRY.reset(token)

    def _submit_selected_recipe_candidate(
        self,
        *,
        proof_job: dict[str, Any],
        proof_job_id: str,
        mutation_claim_id: str,
        attempt: RecipeAttemptV1,
        extend_visibility: VisibilityExtender,
    ) -> bool:
        """Persist one Recipe candidate and never invoke generation or repair.

        The client repeats byte/digest checks before the API performs receipt authority admission.
        A verifier failure will be settled by the API as the terminal Recipe outcome.
        """

        candidate_id = str(uuid.uuid4())
        try:
            result_artifact_uri = _recipe_candidate_artifact_uri(
                proof_job_id=proof_job_id,
                candidate_id=candidate_id,
                lean_sha256=attempt.source_sha256,
                artifacts_bucket=self.settings.artifacts_bucket,
            )
        except ValueError:
            return _unacked("recipe_artifact_uri_invalid")
        recovered = False
        try:
            self.api_client.submit_recipe_verification_candidate(
                proof_job_id=proof_job_id,
                mutation_claim_id=mutation_claim_id,
                candidate_id=candidate_id,
                lean_code=attempt.source,
                result_artifact_uri=result_artifact_uri,
                candidate_source=attempt.candidate_source_payload(),
            )
        except PalsApiError:
            recovered = self._recover_candidate_import(
                proof_job_id=proof_job_id, candidate_id=candidate_id,
                claim_id=mutation_claim_id, lean_code=attempt.source,
                result_artifact_uri=result_artifact_uri,
                source_binding_sha256=_canonical_json_sha256(attempt.candidate_source_payload()),
            )
            if not recovered:
                return _unacked("recipe_candidate_import_unconfirmed")
        except ValueError:
            return _unacked("recipe_candidate_invalid")
        # seq41 (pals#496): a Recipe attempt never enters proving, so show its source while the
        # API holds the job in compiling. Best-effort and flag-gated like every preview.
        self._send_progress_preview(
            proof_job_id=proof_job_id, claim_id=mutation_claim_id, status="proving",
            raw={}, lean_code=attempt.source, language="lean",
        )
        reconciled = self._wait_for_candidate_reconciliation(
            proof_job_id=proof_job_id,
            extend_visibility=extend_visibility,
            refresh_visibility=recovered,
        )
        if reconciled is None:
            return _unacked("recipe_reconciliation_unsettled")
        return self.process_proof_job(
            proof_job_id=proof_job_id,
            claim_id=mutation_claim_id,
            extend_visibility=extend_visibility,
            resume_with=reconciled,
        )
