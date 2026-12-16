"""Fetch stage of a proof-job delivery: read the durable job, take the generation claim.

The statements come unchanged from ``SqsProofWorker._process_proof_job`` (``pals_agent/worker.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pals_agent._worker.candidates import _has_api_compile_failure, _repair_seed_fields_absent
from pals_agent._worker.constants import VisibilityExtender
from pals_agent._worker.ports import _AcquisitionResult, _NoProgressDelivery
from pals_agent._worker.proof_jobs import _ProofJobsMixin
from pals_agent._worker.repair_seed import _api_repair_seed_from_worker_input
from pals_agent._worker.values import (
    _is_canonical_uuid4,
    _required_verification_candidate_id,
    _unacked,
)
from pals_agent.api_client import PalsApiError
from pals_agent.pipeline import ApiRepairSeed
from pals_agent.runtime_latency import latency_stage


@dataclass(frozen=True, slots=True)
class _GenerationInputs:
    request_linked: bool
    formal_statement: str | None
    api_repair_seed: ApiRepairSeed | None


class _FetchStageMixin(_ProofJobsMixin):
    """What a delivery reads and claims before it generates anything."""

    __slots__ = ()

    def _resume_pending_candidate(
        self, proof_job_id: str, *, proof_job: dict[str, Any],
        claim_id: str | None, extend_visibility: VisibilityExtender | None,
    ) -> bool:
        if extend_visibility is None:
            return _unacked("resume_without_visibility")
        try:
            self.api_client.retry_verification_candidate_reconciliation(
                proof_job_id=proof_job_id,
                candidate_id=_required_verification_candidate_id(proof_job),
            )
        except (PalsApiError, ValueError):
            return _unacked("reconciliation_retry_failed")
        reconciled = self._wait_for_candidate_reconciliation(
            proof_job_id=proof_job_id,
            extend_visibility=extend_visibility,
            refresh_visibility=True,
        )
        if reconciled is None:
            return _unacked("resume_reconciliation_unsettled")
        return self.process_proof_job(
            proof_job_id,
            claim_id=claim_id,
            extend_visibility=extend_visibility,
            resume_with=reconciled,
        )

    def _generation_inputs(self, proof_job: dict[str, Any]) -> _GenerationInputs | bool:
        """The job's own generation inputs; a bool ends the delivery with that acknowledgement."""
        context = proof_job.get("request_context")
        context = context if isinstance(context, dict) else {}
        request_linked = "proof_request_id" in context
        if request_linked and not isinstance(context["proof_request_id"], str):
            raise _NoProgressDelivery("linked_request_id_invalid", proof_job)
        if request_linked and not _is_canonical_uuid4(context["proof_request_id"]):
            return _unacked("linked_request_id_not_uuid4")
        formal_statement = context.get("formal_statement")
        if not isinstance(formal_statement, str) or not formal_statement.strip():
            formal_statement = None
        api_repair_seed = _api_repair_seed_from_worker_input(proof_job)
        if _has_api_compile_failure(proof_job) and api_repair_seed is None:
            # The API is the compiler authority.  Do not discard or recreate a candidate when
            # its durable repair seed is incomplete; retain the receipt for a later readback.
            # In particular, do not take a new claim that would delay that retry. Only a status
            # with no seed fields at all is final for every version; a seed this version
            # cannot read may be readable by another and stays for redelivery.
            if _repair_seed_fields_absent(proof_job):
                raise _NoProgressDelivery("compile_failure_without_repair_seed", proof_job)
            return _unacked("repair_seed_unreadable")
        return _GenerationInputs(request_linked, formal_statement, api_repair_seed)

    def _claim_generation(
        self, proof_job_id: str, *, proof_job: dict[str, Any], inputs: _GenerationInputs,
        claim_id: str, extend_visibility: VisibilityExtender,
    ) -> _AcquisitionResult | bool:
        """The acquired generation claim; a bool ends the delivery with that acknowledgement."""
        request_linked = inputs.request_linked
        formal_statement = inputs.formal_statement
        api_repair_seed = inputs.api_repair_seed
        generation = self._acquire_proof_generation(
            proof_job_id=proof_job_id,
            claim_id=claim_id,
            extend_visibility=extend_visibility,
        )
        if not generation.acquired:
            return generation.acknowledge or _unacked("generation_not_acquired")

        # A pre-existing API repair receipt belongs to the ordinary model path.  Do not perform a
        # fresh Recipe selection over that durable attempt, or change its retry semantics.
        if not request_linked and api_repair_seed is None and formal_statement is not None:
            try:
                with latency_stage("recipe_attempt_selection"):
                    recipe_attempt = self._selected_recipe_attempt(
                        formal_statement=formal_statement,
                        proof_job_id=proof_job_id, mutation_claim_id=claim_id,
                    )
            except RuntimeError:
                return _unacked("recipe_selection_failed")
            if recipe_attempt is not None:
                # This branch intentionally precedes pipeline construction: the selected source is
                # immutable catalog material, not an LLM prompt or a repair seed.  Any failure here
                # is retried as a Recipe attempt and must never fall through to generation.
                return self._submit_selected_recipe_candidate(
                    proof_job=proof_job,
                    proof_job_id=proof_job_id,
                    mutation_claim_id=claim_id,
                    attempt=recipe_attempt,
                    extend_visibility=extend_visibility,
                )
        return generation
