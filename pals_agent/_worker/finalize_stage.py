"""Finalize stage of a proof-job delivery: submit the candidate, then explain the verified proof.

The statements come from ``SqsProofWorker._process_proof_job`` (``pals_agent/worker.py``).
"""

from __future__ import annotations

import uuid
from typing import Any

from pals_agent._worker.constants import (
    _NON_VERIFIED_TERMINAL_STATES,
    _T2_CARRY,
    VisibilityExtender,
)
from pals_agent._worker.generate_stage import _GenerateStageMixin, _GenerationRun
from pals_agent._worker.lean_matching import _target_matches_statement
from pals_agent._worker.repair_seed import _candidate_artifact_uri, _optional_keyword
from pals_agent._worker.review_evidence import _localized_failure_diagnostic
from pals_agent._worker.values import _unacked
from pals_agent.api_client import PalsApiError
from pals_agent.explanation_v2 import draft_text_from_proof_job
from pals_agent.lean_target import extract_single_target_declaration


class _FinalizeStageMixin(_GenerateStageMixin):
    """What a delivery does with a verified job or a finished generation."""

    __slots__ = ()

    def _explain_verified_job(
        self, proof_job_id: str, *, proof_job: dict[str, Any], statement: str, language: str,
        claim_id: str | None, extend_visibility: VisibilityExtender | None,
    ) -> bool:
        lean_code = proof_job.get("lean_code")
        if not isinstance(lean_code, str) or not lean_code.strip():
            return _unacked("verified_lean_code_missing")
        if claim_id is None or extend_visibility is None:
            return _unacked("explanation_without_claim")
        carry = _T2_CARRY.get()
        return self._ensure_summary_explanation(
            proof_job_id=proof_job_id,
            theorem_statement=statement,
            lean_code=lean_code,
            claim_id=claim_id,
            extend_visibility=extend_visibility,
            language=language,
            draft_text=draft_text_from_proof_job(proof_job),
            **_optional_keyword(
                "speculative", carry.explanation if carry is not None else None
            ),
        )

    def _finalize_generation(
        self, proof_job_id: str, *, generated: _GenerationRun, statement: str, language: str,
        claim_id: str, extend_visibility: VisibilityExtender,
    ) -> bool:
        run_result = generated.run_result
        progress = generated.progress
        candidate_submitted = False
        candidate_import_recovered = False
        with self._t2_carry_scope(
            run_result, proof_job_id=proof_job_id, claim_id=claim_id
        ) as t2_carry:
            if getattr(run_result, "verification_pending", False):
                if (
                    not isinstance(progress.latest_lean_code, str)
                    or not progress.latest_lean_code.strip()
                ):
                    return _unacked("pending_lean_code_missing")
                target_declaration = extract_single_target_declaration(progress.latest_lean_code)
                if target_declaration is None or not _target_matches_statement(
                    statement,
                    target_declaration,
                ):
                    progress.on_status(
                        "failed",
                        [
                            _localized_failure_diagnostic(
                                "pals.theorem_alignment_failed", language=language
                            )
                        ],
                        None,
                        None,
                        {"stage": "theorem_alignment"},
                    )
                    return True
                try:
                    candidate_artifact_uri = _candidate_artifact_uri(
                        run_result=run_result,
                        lean_code=progress.latest_lean_code,
                    )
                except ValueError:
                    return _unacked("candidate_artifact_uri_invalid")
                candidate_id = str(uuid.uuid4())
                try:
                    self.api_client.submit_verification_candidate(
                        proof_job_id=proof_job_id,
                        claim_id=claim_id,
                        candidate_id=candidate_id,
                        lean_code=progress.latest_lean_code,
                        result_artifact_uri=candidate_artifact_uri,
                    )
                except PalsApiError:
                    candidate_import_recovered = self._recover_candidate_import(
                        proof_job_id=proof_job_id, candidate_id=candidate_id, claim_id=claim_id,
                        lean_code=progress.latest_lean_code,
                        result_artifact_uri=candidate_artifact_uri,
                        source_binding_sha256=None,
                    )
                    if not candidate_import_recovered:
                        return _unacked("candidate_import_unconfirmed")
                except ValueError:
                    return _unacked("candidate_invalid")
                candidate_submitted = True

            if progress.latest_state in _NON_VERIFIED_TERMINAL_STATES:
                return True
            if candidate_submitted:
                # The candidate route's 200 only proves durable import.  It is not verifier
                # success; a read-back must observe the API-owned reconciled result before
                # explanation work can begin.  A still-compiling result remains unacknowledged
                # for a later queue delivery.
                reconciled = self._wait_for_candidate_reconciliation(
                    proof_job_id=proof_job_id,
                    extend_visibility=extend_visibility,
                    refresh_visibility=candidate_import_recovered,
                )
                if reconciled is None:
                    return _unacked("reconciliation_unsettled")
                return self._resume_with_carry(
                    t2_carry, reconciled, proof_job_id=proof_job_id, claim_id=claim_id,
                    extend_visibility=extend_visibility,
                )
            if progress.latest_state != "verified" or not progress.latest_lean_code:
                return _unacked("generation_not_verified")
            return self._ensure_summary_explanation(
                proof_job_id=proof_job_id,
                theorem_statement=statement,
                lean_code=progress.latest_lean_code,
                claim_id=claim_id,
                extend_visibility=extend_visibility,
                language=language,
            )
