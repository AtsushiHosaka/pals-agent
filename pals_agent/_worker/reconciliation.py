"""Candidate import recovery, reconciliation waits, pipeline and recipe-attempt selection.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

import hashlib
from contextlib import AbstractContextManager, nullcontext, suppress
from typing import Any

from pals_agent import lean_stream, step_timing
from pals_agent._worker import facade as _api
from pals_agent._worker.candidates import _candidate_poll_delay, _compile_settlement_in_flight
from pals_agent._worker.constants import (
    _CANDIDATE_RECONCILIATION_REFRESH_SECONDS,
    _CANDIDATE_RECONCILIATION_TIMEOUT_SECONDS,
    _CANDIDATE_RECONCILIATION_VISIBILITY_SECONDS,
    VisibilityExtender,
)
from pals_agent._worker.explanation_jobs import _ExplanationJobsMixin
from pals_agent._worker.messages import _note_verification_elapsed
from pals_agent._worker.ports import StatementPipeline
from pals_agent._worker.status import _progress_preview
from pals_agent.api_client import PalsApiError
from pals_agent.proof_flow_runtime import ProofFlowRetrievalError
from pals_agent.recipe_attempt import NoRecipeAttemptV1, RecipeAttemptV1
from pals_agent.runtime_latency import latency_stage, note_latency


class _ReconciliationMixin(_ExplanationJobsMixin):
    """Candidate reconciliation and attempt selection of ``SqsProofWorker``."""

    __slots__ = ()

    def _send_progress_preview(
        self, *, proof_job_id: str, claim_id: str, status: str,
        raw: dict[str, Any], lean_code: str | None, language: str,
    ) -> None:
        """Best-effort unverified preview (PALS_PROGRESS_PREVIEW_ENABLED); never raises."""
        if not getattr(self.settings, "progress_preview_enabled", False):
            return
        try:
            preview = _progress_preview(status=status, raw=raw, lean_code=lean_code,
                                        language=language)
            if preview is None:
                return
            send = getattr(self.api_client, "put_progress_preview", None)
            if callable(send):
                send(proof_job_id=proof_job_id, claim_id=claim_id, **preview)
        except Exception:  # noqa: BLE001 - a preview must never affect the job
            return

    def _lean_stream_scope(
        self, *, proof_job_id: str, claim_id: str
    ) -> AbstractContextManager[None]:
        """Show a direct proof's Lean while it is written (PALS_PROGRESS_PREVIEW_STREAM_ENABLED)."""
        if not (
            getattr(self.settings, "progress_preview_enabled", False)
            and getattr(self.settings, "progress_preview_stream_enabled", False)
        ):
            return nullcontext()
        return lean_stream.publish_scope(
            lambda lean_code: self._send_progress_preview(
                proof_job_id=proof_job_id, claim_id=claim_id, status="proving",
                raw={}, lean_code=lean_code, language="lean",
            )
        )

    def _recover_candidate_import(
        self, *, proof_job_id: str, candidate_id: str, claim_id: str,
        lean_code: str, result_artifact_uri: str, source_binding_sha256: str | None,
    ) -> bool:
        """Resolve only this fresh submission; never re-import or acquire another claim."""
        binding = self._matching_candidate_binding(
            proof_job_id=proof_job_id, candidate_id=candidate_id, claim_id=claim_id,
            lean_code=lean_code, result_artifact_uri=result_artifact_uri,
            source_binding_sha256=source_binding_sha256,
        )
        if binding is None:
            return False
        if binding["candidate_status"] == "compiling":
            # The immutable candidate is durable even if notification still fails.
            # The caller uses a bounded wait and short receipt visibility in either case.
            with suppress(PalsApiError, ValueError):
                self.api_client.retry_verification_candidate_reconciliation(
                    proof_job_id=proof_job_id, candidate_id=candidate_id,
                )
        return True

    def _matching_candidate_binding(
        self, *, proof_job_id: str, candidate_id: str, claim_id: str,
        lean_code: str, result_artifact_uri: str, source_binding_sha256: str | None,
    ) -> dict[str, Any] | None:
        return self._candidate_binding_lookup(
            proof_job_id=proof_job_id, candidate_id=candidate_id, claim_id=claim_id,
            lean_code=lean_code, result_artifact_uri=result_artifact_uri,
            source_binding_sha256=source_binding_sha256,
        )[0]

    def _candidate_binding_lookup(
        self, *, proof_job_id: str, candidate_id: str, claim_id: str,
        lean_code: str, result_artifact_uri: str, source_binding_sha256: str | None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Return the exact binding, or None and whether it definitively names other evidence.

        An unreachable API, or an answer in a shape this version does not know, is not a verdict
        about the job; a well-formed binding whose values differ from the job's is.
        """
        expected = {
            "schema_version": "pals.verification-candidate-binding.v1",
            "proof_job_id": proof_job_id,
            "candidate_id": candidate_id,
            "mutation_claim_id": claim_id,
            "lean_sha256": hashlib.sha256(lean_code.encode("utf-8")).hexdigest(),
            "result_artifact_uri": result_artifact_uri,
            "source_binding_sha256": source_binding_sha256,
        }
        try:
            binding = self.api_client.get_verification_candidate_binding(
                proof_job_id=proof_job_id, candidate_id=candidate_id,
            )
        except (PalsApiError, ValueError):
            return None, False
        if (
            not isinstance(binding, dict)
            or set(binding) != {*expected, "candidate_status"}
            or binding.get("candidate_status") not in {
                "compiling", "semantic_review", "verified", "verification_failed",
            }
        ):
            # A shape or status this version does not know may be a newer API's contract.
            return None, False
        if any(binding.get(key) != value for key, value in expected.items()):
            return None, True  # A well-formed binding that names other evidence.
        return binding, True

    def _wait_for_candidate_reconciliation(
        self,
        *,
        proof_job_id: str,
        extend_visibility: VisibilityExtender,
        refresh_visibility: bool,
    ) -> dict[str, Any] | None:
        """Wait for API-owned Lean reconciliation without consuming SQS receives.

        A generation delivery keeps the rest of its one-hour lease for the first refresh interval;
        a later delivery that discovers a persisted candidate has no such lease, so it extends
        visibility before polling.  Either way a longer wait keeps renewing a bounded extension,
        because generation may already have spent that hour.  A shutdown stops waiting: the
        reconciler owns the compile, and the undeleted receipt finds the result later.
        """

        if refresh_visibility:
            try:
                extend_visibility(_CANDIDATE_RECONCILIATION_VISIBILITY_SECONDS)
            except Exception:
                return None
        started = self.monotonic()
        deadline = started + _CANDIDATE_RECONCILIATION_TIMEOUT_SECONDS
        next_refresh = started + _CANDIDATE_RECONCILIATION_REFRESH_SECONDS
        with (
            latency_stage("lean_reconciliation_wait"),
            step_timing.step("lean_reconcile_wait", job=proof_job_id) as timing,
        ):
            while True:
                note_latency("reconciliation_polls", 1)
                try:
                    proof_job = self.api_client.get_proof_job(proof_job_id)
                except PalsApiError:
                    proof_job = None
                if (
                    isinstance(proof_job, dict)
                    and not _compile_settlement_in_flight(proof_job)
                    and (
                        proof_job.get("state") != "compiling"
                        or not _api._has_pending_api_candidate(proof_job)
                    )
                ):
                    _note_verification_elapsed(proof_job)
                    return proof_job
                now = self.monotonic()
                remaining = deadline - now
                if remaining <= 0 or self.stop_requested():
                    if timing is not None:
                        timing.set_outcome("timeout" if remaining <= 0 else "interrupted")
                    return None
                if now >= next_refresh:
                    try:
                        extend_visibility(_CANDIDATE_RECONCILIATION_VISIBILITY_SECONDS)
                    except Exception:
                        if timing is not None:
                            timing.set_outcome("error")
                        return None
                    next_refresh = now + _CANDIDATE_RECONCILIATION_REFRESH_SECONDS
                self.sleep(min(
                    _candidate_poll_delay(
                        now - started,
                        fast=bool(getattr(self.settings, "fast_candidate_poll_enabled", False)),
                    ),
                    remaining,
                ))

    def _pipeline_for_proof(self) -> StatementPipeline:
        """Build the proof pipeline only for a proof-generation task.

        Explanation and clarification tasks are deliberately independent from
        Proof Flow retrieval: they operate on Lean code which the API has
        already marked verified.  Keep proof generation fail-closed by still
        raising if its pipeline cannot be constructed.
        """
        if self.pipeline is not None:
            return self.pipeline
        if self.pipeline_factory is None:
            raise RuntimeError("proof-generation pipeline is unavailable")
        try:
            pipeline = self.pipeline_factory()
        except ValueError as exc:
            # Invalid local Proof Flow configuration must fail this proof job
            # closed, but it must not terminate the process that can still
            # explain already-verified proofs and clarifications.
            raise ProofFlowRetrievalError("retrieval_unavailable") from exc
        object.__setattr__(self, "pipeline", pipeline)
        return pipeline

    def _selected_recipe_attempt(
        self, *, formal_statement: str | None, proof_job_id: str, mutation_claim_id: str
    ) -> RecipeAttemptV1 | None:
        """Select before model generation, returning ``None`` only for an authenticated miss.

        A selection transport/validation failure is deliberately not converted to a no-Recipe
        decision: without a signed ``not_selected`` result the worker cannot safely start the
        model path.
        """

        planner = self.recipe_attempt_planner
        if planner is None:
            return None
        try:
            decision = planner.decide(
                formal_declaration=formal_statement, proof_job_id=proof_job_id,
                mutation_claim_id=mutation_claim_id,
            )
        except Exception as error:
            raise RuntimeError("Recipe selection is unavailable") from error
        if isinstance(decision, NoRecipeAttemptV1):
            self._record_no_recipe_attempt(
                decision, proof_job_id=proof_job_id, mutation_claim_id=mutation_claim_id
            )
        return decision if isinstance(decision, RecipeAttemptV1) else None

    def _record_no_recipe_attempt(
        self, decision: NoRecipeAttemptV1, *, proof_job_id: str, mutation_claim_id: str
    ) -> None:
        if decision.request_sha256 is None:
            raise RuntimeError("Recipe decision has no authenticated request binding")
        try:
            self.api_client.record_no_recipe_attempt(
                proof_job_id=proof_job_id, mutation_claim_id=mutation_claim_id,
                request_sha256=decision.request_sha256,
            )
        except (PalsApiError, ValueError) as error:
            raise RuntimeError("Recipe decision could not be persisted") from error
