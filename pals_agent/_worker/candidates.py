"""Candidate settlement checks, required fields and semantic-review evidence.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

import re
from typing import Any

from pals_agent._worker.constants import (
    _CANDIDATE_RECONCILIATION_POLL_SCHEDULE,
    _CANDIDATE_RECONCILIATION_POLL_SECONDS,
    _SEMANTIC_REVIEW_SCHEMA_VERSION,
)
from pals_agent._worker.values import _canonical_json_sha256, _is_canonical_uuid4, _text_sha256
from pals_agent.explanations import ProofSemanticReview
from pals_agent.lean_target import LeanTargetDeclaration


def _repair_seed_fields_absent(proof_job: dict[str, Any]) -> bool:
    """True when the stored compile-failure status lacks the repair seed fields altogether.

    Anything deeper (the generated proof, the route, diagnostics) is parsed by this worker's own
    code, which a newer worker may read differently, so a seed that merely fails to parse is not
    treated as missing.

    Only a job that is itself `compiling` can be judged: in any other state (for example
    `repairing`, where only a failed candidate of an earlier attempt remains) the missing seed
    says nothing about this job, so it is left for redelivery.
    """
    if proof_job.get("state") != "compiling":
        return False
    context = proof_job.get("status_context")
    if not isinstance(context, dict) or context.get("stage") != "compiling":
        return True
    return not isinstance(context.get("attempt_evidence"), dict) or any(
        type(context.get(key)) is not int
        for key in ("repairs_used", "max_repair_attempts", "verification_elapsed_ms")
    )


def _has_api_compile_failure(proof_job: dict[str, Any]) -> bool:
    if proof_job.get("verification_candidate_state") == "verification_failed":
        return True
    diagnostics = proof_job.get("diagnostics")
    return isinstance(diagnostics, list) and any(
        isinstance(item, dict) and item.get("code") == "verifier_compile_failed"
        for item in diagnostics
    )


def _candidate_poll_delay(waited_seconds: float, *, fast: bool = False) -> float:
    if not fast:
        return _CANDIDATE_RECONCILIATION_POLL_SECONDS
    for until, delay in _CANDIDATE_RECONCILIATION_POLL_SCHEDULE:
        if waited_seconds < until:
            return delay
    return _CANDIDATE_RECONCILIATION_POLL_SECONDS


def _compile_settlement_in_flight(proof_job: dict[str, Any]) -> bool:
    """True for a read that pairs a job still compiling with a candidate that already passed.

    The API moves the job and its candidate together, but an older API reads them one after the
    other, so a read that straddles that commit shows this pair. It is not a settled compile: the
    job is about to appear in semantic review. Acting on it sent the worker down the generation
    path, where it took a fresh one-hour claim on a job that needed no generation, and the review
    waited for that lease to run out. Keep polling instead.
    """
    return proof_job.get("state") == "compiling" and proof_job.get(
        "verification_candidate_state"
    ) in {"semantic_review", "verified"}


def _has_pending_api_candidate(proof_job: dict[str, Any]) -> bool:
    if proof_job.get("verification_candidate_state") == "compiling":
        return True
    diagnostics = proof_job.get("diagnostics")
    return isinstance(diagnostics, list) and any(
        isinstance(item, dict) and item.get("code") == "pals.verification_pending"
        for item in diagnostics
    )


def _semantic_review_unavailable_payload(
    *, candidate_id: str, mutation_claim_id: str, theorem_statement: str,
    formal_statement: str | None, lean_code: str,
    target_declaration: LeanTargetDeclaration, result_artifact_uri: str,
    source_binding_sha256: str | None, failure_kind: str,
) -> dict[str, Any]:
    lean_sha256 = _text_sha256(lean_code)
    return {
        "schema_version": "pals.proof-semantic-review-unavailable.v1",
        "candidate_id": candidate_id, "mutation_claim_id": mutation_claim_id,
        "lean_sha256": lean_sha256, "result_artifact_uri": result_artifact_uri,
        "target_declaration": target_declaration.as_dict(),
        "review_input_sha256": _canonical_json_sha256({
            "theorem_statement": theorem_statement, "formal_statement": formal_statement,
            "target_declaration": target_declaration.as_dict(), "lean_sha256": lean_sha256,
        }),
        "source_binding_sha256": source_binding_sha256, "failure_kind": failure_kind,
    }


def _semantic_review_evidence(
    *,
    candidate_id: str,
    theorem_statement: str,
    formal_statement: str | None,
    lean_code: str,
    target_declaration: LeanTargetDeclaration,
    generator_session_id: str,
    review: ProofSemanticReview,
) -> dict[str, Any]:
    """Bind a semantic-review decision to exactly the persisted candidate inputs.

    The API owns the terminal transition and recomputes every digest from the persisted
    candidate. Raw model output is deliberately not persisted or exposed.
    """

    if not _is_canonical_uuid4(generator_session_id):
        raise ValueError("semantic review generation session is invalid")
    if review.session_id == generator_session_id:
        raise ValueError("semantic reviewer session must differ from generation")
    lean_sha256 = _text_sha256(lean_code)
    review_input: dict[str, Any] = {
        "theorem_statement": theorem_statement,
        "formal_statement": formal_statement,
        "target_declaration": target_declaration.as_dict(),
        "lean_sha256": lean_sha256,
    }
    evidence: dict[str, Any] = {
        "schema_version": _SEMANTIC_REVIEW_SCHEMA_VERSION,
        "candidate_id": candidate_id,
        "generator_session_id": generator_session_id,
        "lean_sha256": lean_sha256,
        "target_declaration": target_declaration.as_dict(),
        "review_input_sha256": _canonical_json_sha256(review_input),
        "reviewer": {
            "provider": review.reviewer_provider,
            "model": review.reviewer_model,
            "session_id": review.session_id,
        },
        "decision": review.decision,
        "rationale": review.rationale,
    }
    return {**evidence, "evidence_sha256": _canonical_json_sha256(evidence)}


def _recipe_semantic_review_evidence(
    *,
    candidate_id: str,
    theorem_statement: str,
    formal_statement: str | None,
    lean_code: str,
    target_declaration: LeanTargetDeclaration,
    source_binding_sha256: str,
    review: ProofSemanticReview,
) -> dict[str, Any]:
    """Build the closed v3 review request for the same catalog materialized bytes.

    The dedicated reviewer names the immutable source binding it inspected. The API
    compares it with the locked candidate and derives the authenticated reviewer identity.
    """

    if re.fullmatch(r"[0-9a-f]{64}", source_binding_sha256, flags=re.ASCII) is None:
        raise ValueError("Recipe semantic review source binding is invalid")
    lean_sha256 = _text_sha256(lean_code)
    review_input: dict[str, Any] = {
        "theorem_statement": theorem_statement,
        "formal_statement": formal_statement,
        "target_declaration": target_declaration.as_dict(),
        "lean_sha256": lean_sha256,
    }
    return {
        "schema_version": "pals.proof-semantic-review.v3",
        "candidate_id": candidate_id,
        "lean_sha256": lean_sha256,
        "target_declaration": target_declaration.as_dict(),
        "review_input_sha256": _canonical_json_sha256(review_input),
        "source_binding_sha256": source_binding_sha256,
        "decision": review.decision,
        "rationale": review.rationale,
    }


def _semantic_review_terminal_response(response: Any, *, proof_job_id: str) -> bool:
    return (
        isinstance(response, dict)
        and response.get("id") == proof_job_id
        and response.get("state") in {"verified", "failed"}
    )
