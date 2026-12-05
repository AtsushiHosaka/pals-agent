"""API repair seeds, compile history, generated artifacts from status and reviewed candidates.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from typing import Any

import rfc8785

from pals_agent._worker.candidates import _has_api_compile_failure
from pals_agent._worker.constants import _MODEL_ARTIFACT_URI_RE
from pals_agent._worker.status import _status_repair_route
from pals_agent._worker.values import _is_canonical_uuid4
from pals_agent.explanations import ProofOutputReview, ProofOutputReviewError
from pals_agent.models import (
    Diagnostic,
    GeneratedDraft,
    GeneratedProof,
    GeneratedSketch,
    VerificationResult,
)
from pals_agent.pipeline import ApiRepairSeed, _failure_fingerprint_set


def _api_repair_seed_from_worker_input(
    proof_job: dict[str, Any],
) -> ApiRepairSeed | None:
    """Rebuild only the API-authoritative compile-failure repair input.

    Raw compiler output and verifier transport details never cross this boundary.  Any malformed
    stored status is deliberately not treated as a license to regenerate from scratch.
    """

    if proof_job.get("state") != "compiling" or not _has_api_compile_failure(proof_job):
        return None
    raw_context = proof_job.get("status_context")
    if not isinstance(raw_context, dict) or raw_context.get("stage") != "compiling":
        return None
    attempt = raw_context.get("attempt_evidence")
    repairs_used = raw_context.get("repairs_used")
    max_repairs = raw_context.get("max_repair_attempts")
    elapsed_ms = raw_context.get("verification_elapsed_ms")
    if (
        not isinstance(attempt, dict)
        or type(repairs_used) is not int
        or type(max_repairs) is not int
        or type(elapsed_ms) is not int
        or not 0 <= repairs_used < max_repairs <= 64
    ):
        return None
    attempt_number = attempt.get("attempt")
    if type(attempt_number) is not int or attempt_number != repairs_used + 1:
        return None
    repair_route = _status_repair_route(attempt.get("repair_route"), None)
    if (attempt_number == 1) != (repair_route is None):
        return None
    generated = _generated_proof_from_status(attempt.get("generated"))
    if generated is None:
        return None
    verification = attempt.get("verification")
    diagnostics = _worker_diagnostics_from_payload(proof_job.get("diagnostics"))
    if diagnostics is not None and isinstance(verification, dict):
        details = _worker_diagnostics_from_payload(verification.get("diagnostics"))
        if details is not None:
            diagnostics = [
                *diagnostics,
                *(item for item in details if item.code != "verifier_compile_failed"),
            ]
    if diagnostics is None or not any(
        item.severity == "error" and item.code == "verifier_compile_failed" for item in diagnostics
    ):
        return None
    return ApiRepairSeed(
        generated=generated,
        verification=VerificationResult(
            success=False,
            diagnostics=diagnostics,
            stdout="",
            stderr="",
            elapsed_ms=elapsed_ms,
        ),
        attempt=attempt_number,
        repairs_used=repairs_used,
        repair_route=repair_route,
        prior_failure_fingerprints=_compile_failure_history_fingerprints(
            proof_job, attempt=attempt_number, lean_code=generated.lean_code
        ),
    )


def _compile_failure_history_fingerprints(
    proof_job: dict[str, Any], *, attempt: int, lean_code: str
) -> tuple[frozenset[str], ...]:
    """Accept only consecutive API failures bound to the current candidate.

    This optional evidence affects selector guidance only. Missing or malformed
    history cannot change the existing repair seed, budget, claim or state.
    """
    history = proof_job.get("compile_failure_history")
    candidate_id = proof_job.get("verification_candidate_id")
    if (
        not isinstance(history, list) or not 1 <= len(history) <= 3
        or not isinstance(candidate_id, str) or not _is_canonical_uuid4(candidate_id)
        or proof_job.get("verification_candidate_state") != "verification_failed"
        or proof_job.get("lean_code") != lean_code
    ):
        return ()
    context = proof_job.get("status_context")
    evidence = context.get("attempt_evidence") if isinstance(context, dict) else None
    verification = evidence.get("verification") if isinstance(evidence, dict) else None
    if (
        not isinstance(evidence, dict) or evidence.get("phase") != "compile"
        or not isinstance(verification, dict) or verification.get("success") is not False
        or not isinstance(verification.get("diagnostics"), list)
    ):
        return ()
    current_diagnostics = _closed_compile_history_diagnostics([
        item for item in verification["diagnostics"]
        if not isinstance(item, dict) or item.get("code") != "verifier_compile_failed"
    ])
    if current_diagnostics is None:
        return ()
    seen_candidates: set[str] = set()
    previous_sequence: int | None = None
    fingerprints: list[frozenset[str]] = []
    for index, item in enumerate(history):
        if not isinstance(item, dict) or set(item) != {
            "attempt", "candidate_id", "lean_sha256", "event_sequence", "diagnostics"
        }:
            return ()
        number, identifier, digest, sequence = (
            item["attempt"], item["candidate_id"], item["lean_sha256"], item["event_sequence"]
        )
        if (
            type(number) is not int or not 1 <= number <= 65 or number != attempt - index
            or not isinstance(identifier, str) or not _is_canonical_uuid4(identifier)
            or identifier in seen_candidates
            or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or type(sequence) is not int or not 1 <= sequence <= 2**63 - 1
            or (previous_sequence is not None and sequence >= previous_sequence)
        ):
            return ()
        diagnostics = _closed_compile_history_diagnostics(item["diagnostics"])
        if diagnostics is None:
            return ()
        if index == 0 and (
            identifier != candidate_id
            or digest != hashlib.sha256(lean_code.encode("utf-8")).hexdigest()
            or diagnostics != current_diagnostics
        ):
            return ()
        seen_candidates.add(identifier)
        previous_sequence = sequence
        fingerprints.append(_failure_fingerprint_set(diagnostics))
    # Wire order is newest first. The pipeline appends the current failure once.
    return tuple(reversed(fingerprints[1:]))


def _closed_compile_history_diagnostics(value: object) -> list[Diagnostic] | None:
    if not isinstance(value, list) or len(value) > 8:
        return None
    symbol = r"[A-Za-z_][A-Za-z0-9_'.]{0,127}"
    patterns = {
        "lean.already_declared": (
            rf"Declaration {symbol} has already been declared; choose a fresh target name\."
        ),
        "lean.unknown_identifier": rf"Unknown identifier {symbol}; use an available declaration\.",
        "lean.unsolved_goals": r"Lean reported unsolved goals\.",
        "lean.type_mismatch": r"Lean reported a type mismatch\.",
        "lean.syntax_error": r"Lean reported a syntax error\.",
        "lean.tactic_failed": r"A Lean tactic failed\.",
        "lean.no_goals": (
            r"No goals remain at this tactic; remove the redundant tactic "
            r"without changing the theorem\."
        ),
        "lean.compile_error": r"Lean compilation failed at this location\.",
    }
    for item in value:
        if not isinstance(item, dict) or set(item) != {
            "severity", "message", "code", "line", "column"
        }:
            return None
        code, message = item["code"], item["message"]
        if (
            item["severity"] != "error" or not isinstance(code, str) or code not in patterns
            or not isinstance(message, str) or re.fullmatch(patterns[code], message) is None
            or any(
                item[key] is not None
                and (type(item[key]) is not int or not minimum <= item[key] <= 1_000_000)
                for key, minimum in (("line", 1), ("column", 0))
            )
        ):
            return None
    return _worker_diagnostics_from_payload(value)


def _generated_proof_from_status(value: object) -> GeneratedProof | None:
    if not isinstance(value, dict):
        return None
    lean_code = value.get("lean_code")
    model = value.get("model")
    provider = value.get("provider")
    elapsed_ms = value.get("elapsed_ms")
    reasoning_effort = value.get("reasoning_effort")
    if (
        not isinstance(lean_code, str)
        or not lean_code.strip()
        or not isinstance(model, str)
        or not model.strip()
        or not isinstance(provider, str)
        or not provider.strip()
        or type(elapsed_ms) is not int
        or elapsed_ms < 0
        or reasoning_effort not in (None, "none", "low", "medium", "high", "xhigh", "max")
    ):
        return None
    draft = _generated_draft_from_status(value.get("draft"))
    if value.get("draft") is not None and draft is None:
        return None
    sketch = _generated_sketch_from_status(value.get("sketch"))
    if value.get("sketch") is not None and sketch is None:
        return None
    stage_diagnostics = _worker_diagnostics_from_payload(value.get("stage_diagnostics"))
    if stage_diagnostics is None:
        return None
    return GeneratedProof(
        lean_code=lean_code,
        model=model,
        raw_model_output=lean_code,
        draft=draft,
        sketch=sketch,
        provider=provider,
        elapsed_ms=elapsed_ms,
        reasoning_effort=reasoning_effort,
        stage_diagnostics=tuple(stage_diagnostics),
    )


def _generated_draft_from_status(value: object) -> GeneratedDraft | None:
    if not isinstance(value, dict):
        return None
    text = value.get("text")
    model = value.get("model")
    provider = value.get("provider")
    elapsed_ms = value.get("elapsed_ms")
    reasoning_effort = value.get("reasoning_effort")
    if (
        not isinstance(text, str)
        or not text.strip()
        or not isinstance(model, str)
        or not model.strip()
        or not isinstance(provider, str)
        or not provider.strip()
        or type(elapsed_ms) is not int
        or elapsed_ms < 0
        or reasoning_effort not in (None, "none", "low", "medium", "high", "xhigh", "max")
    ):
        return None
    return GeneratedDraft(
        text=text,
        model=model,
        raw_model_output=text,
        provider=provider,
        elapsed_ms=elapsed_ms,
        reasoning_effort=reasoning_effort,
    )


def _generated_sketch_from_status(value: object) -> GeneratedSketch | None:
    if not isinstance(value, dict):
        return None
    lean_code = value.get("lean_code")
    model = value.get("model")
    provider = value.get("provider")
    has_gaps = value.get("has_gaps")
    elapsed_ms = value.get("elapsed_ms")
    reasoning_effort = value.get("reasoning_effort")
    if (
        not isinstance(lean_code, str)
        or not lean_code.strip()
        or not isinstance(model, str)
        or not model.strip()
        or not isinstance(provider, str)
        or not provider.strip()
        or not isinstance(has_gaps, bool)
        or type(elapsed_ms) is not int
        or elapsed_ms < 0
        or reasoning_effort not in (None, "none", "low", "medium", "high", "xhigh", "max")
    ):
        return None
    return GeneratedSketch(
        lean_code=lean_code,
        model=model,
        raw_model_output=lean_code,
        has_gaps=has_gaps,
        provider=provider,
        elapsed_ms=elapsed_ms,
        reasoning_effort=reasoning_effort,
    )


def _worker_diagnostics_from_payload(value: object) -> list[Diagnostic] | None:
    if not isinstance(value, list) or len(value) > 100:
        return None
    diagnostics: list[Diagnostic] = []
    for item in value:
        if not isinstance(item, dict):
            return None
        severity = item.get("severity")
        message = item.get("message")
        code = item.get("code")
        line = item.get("line")
        column = item.get("column")
        if (
            severity not in {"info", "warning", "error"}
            or not isinstance(message, str)
            or not message.strip()
            or (code is not None and (not isinstance(code, str) or not code.strip()))
            or (line is not None and (type(line) is not int or line < 1))
            or (column is not None and (type(column) is not int or column < 0))
        ):
            return None
        diagnostics.append(
            Diagnostic(
                severity=severity,
                message=message,
                code=code,
                line=line,
                column=column,
            )
        )
    return diagnostics


def _candidate_artifact_uri(
    *,
    run_result: Any,
    lean_code: str | None,
) -> str:
    """Require the durable Lean artifact produced by the model pipeline."""
    if not isinstance(lean_code, str) or not lean_code.strip():
        raise ValueError("verified candidate requires nonblank Lean code")
    artifact = getattr(run_result, "artifact", None)
    artifact_uri = getattr(artifact, "lean_uri", None)
    if isinstance(artifact_uri, str) and _MODEL_ARTIFACT_URI_RE.fullmatch(artifact_uri):
        return artifact_uri
    raise ValueError("verified candidate requires a durable model Lean artifact")


def _recipe_candidate_artifact_uri(
    *,
    proof_job_id: str,
    candidate_id: str,
    lean_sha256: str,
    artifacts_bucket: str | None,
) -> str:
    if (
        not isinstance(artifacts_bucket, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,254}", artifacts_bucket, re.ASCII) is None
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", proof_job_id, re.ASCII) is None
        or not _is_canonical_uuid4(candidate_id)
        or re.fullmatch(r"[0-9a-f]{64}", lean_sha256, re.ASCII) is None
    ):
        raise ValueError("Recipe candidate artifact binding is invalid")
    return (
        f"s3://{artifacts_bucket}/proof-jobs/{proof_job_id}/candidates/"
        f"{candidate_id}/{lean_sha256}.lean"
    )


def _generate_reviewed_candidate(
    *,
    generate: Callable[[dict[str, Any] | None], Any],
    review: Callable[[Any], ProofOutputReview],
    content_of: Callable[[Any], dict[str, Any]],
    failures: list[dict[str, Any]],
) -> tuple[Any, ProofOutputReview]:
    """At most two candidates under the caller's unchanged hard deadline.

    Rejection permits one feedback correction, never another vote on the same output.
    Transport/schema failures are distinct and do not spend a new generation attempt.
    """
    feedback = None
    previous_visible = None
    for attempt in range(2):
        candidate = generate(feedback)
        content = content_of(candidate)
        # Metadata cannot disguise a repeated learner-visible proof.
        if "sections" in content:
            visible = [
                content.get("overview", ""),
                *(section.get("summary", "") for section in content["sections"]),
                content.get("conclusion", ""),
            ]
        else:
            visible = [content.get("answer", ""), *content.get("key_points", [])]
        normalized = json.dumps(
            [" ".join(str(part).split()) for part in visible], ensure_ascii=False
        )
        candidate_sha256 = hashlib.sha256(rfc8785.dumps(content)).hexdigest()
        try:
            if normalized == previous_visible:
                raise ProofOutputReviewError(
                    "correction repeated rejected output",
                    category="rejected",
                    rationale=(
                        "The correction repeated the rejected candidate "
                        "without changing its visible content."
                    ),
                )
            decision = review(candidate)
            if any(item["reviewer_session_id"] == decision.session_id for item in failures):
                raise ProofOutputReviewError(
                    "correction review reused a prior session", category="schema"
                )
            return candidate, decision
        except ProofOutputReviewError as exc:
            failures.append(
                {
                    "category": exc.category,
                    "rationale": exc.rationale,
                    "reviewer_session_id": exc.session_id,
                    "candidate_sha256": candidate_sha256,
                }
            )
            if exc.category != "rejected" or attempt == 1:
                raise
            previous_visible = normalized
            feedback = {"rationale": exc.rationale, "previous_candidate": normalized[:16000]}
    raise AssertionError("candidate budget exhausted")


def _remember(candidates: list[Any], candidate: Any) -> Any:
    candidates.append(candidate)
    return candidate


def _optional_keyword(key: str, value: Any) -> dict[str, Any]:
    return {key: value} if value else {}
