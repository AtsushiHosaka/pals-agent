"""Generation-failure logging, public content, output-review evidence and localized messages.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

import hashlib
import time
from typing import Any, Literal

from pals_agent import quality_events
from pals_agent._worker import facade as _api
from pals_agent._worker.constants import (
    _LEARNER_FAILURE_MESSAGES,
    _OUTPUT_REVIEW_SCHEMA_VERSION,
    ResourceKind,
)
from pals_agent._worker.values import (
    _bounded_text,
    _canonical_json_sha256,
    _is_canonical_uuid4,
    _require_output_language_value,
    _required_text,
    _text_sha256,
)
from pals_agent.explanations import (
    ExplanationGenerationError,
    ProofClarification,
    ProofExplanation,
    ProofOutputReview,
    ProofOutputReviewError,
    single_sample_catch_all_ids,
)
from pals_agent.models import Diagnostic
from pals_agent.openai import OpenAIError


def _log_generation_failure(
    resource: ResourceKind,
    resource_id: str,
    reason: str,
    *,
    started_at: float,
    language: str,
    x_squared_gate: bool,
    lean_lines: int,
) -> None:
    """Every terminal explanation failure, since the API reports them all as one error code.

    `x_squared_gate` keeps its historical name for log compatibility. It no longer names a text
    gate: it records that the verified statement is the continuity of x², so the explanation was
    required to be an epsilon-delta proof, which the independent review enforces.
    """
    _api._logger.error(
        "explanation_generation_failed resource=%s id=%s reason=%s elapsed_ms=%d "
        "language=%s x_squared_gate=%s lean_lines=%d",
        resource,
        resource_id,
        reason,
        (time.monotonic() - started_at) * 1000,
        language,
        x_squared_gate,
        lean_lines,
    )
    if quality_events.enabled():
        quality_events.record_explanation_failure(resource=resource, reason=reason)


def _note_review_flag_contradiction(
    resource: ResourceKind, resource_id: str, review: ProofOutputReview
) -> None:
    """Content-free record that the reviewer's `approved` flag disagreed with its checklist."""
    if review.approved_flag_contradicted_checks:
        _api._logger.warning(
            "explanation_review_flag_contradicted_checklist resource=%s id=%s",
            resource,
            resource_id,
        )


def _note_single_sample_remarks(
    resource: ResourceKind, resource_id: str, review: ProofOutputReview
) -> None:
    """Content-free count of catch-all remarks made by one review sample only."""
    elements = single_sample_catch_all_ids(review)
    if elements:
        _api._logger.warning(
            "explanation_review_single_sample_remark resource=%s resource_sha256=%s elements=%s",
            resource,
            hashlib.sha256(resource_id.encode("utf-8")).hexdigest()[:16],
            ",".join(elements),
        )


def _review_failure_reason(failures: list[dict[str, Any]]) -> str:
    categories = ",".join(str(failure["category"]) for failure in failures)
    return f"review:{categories or 'none'}"


def _generation_failure_reason(exc: Exception) -> str:
    """One log token of closed labels; never exception text, which can quote model output."""
    if isinstance(exc, ExplanationGenerationError):
        return "validation:" + ",".join(exc.attempt_failures)
    if isinstance(exc, OpenAIError):
        details = sorted(exc.private_diagnostics.items())
        return "provider:" + ",".join(f"{key}={value}" for key, value in details)
    return "exception:" + type(exc).__name__


def _public_explanation_content(explanation: ProofExplanation) -> dict[str, Any]:
    # Absent figures stay out of the payload so the output digest keeps its historical form.
    figure: dict[str, Any] = {}
    if explanation.visualization is not None:
        figure["visualization"] = explanation.visualization
    if explanation.visualization_bindings is not None:
        figure["visualization_bindings"] = explanation.visualization_bindings
    return {
        "overview": explanation.overview,
        "sections": [
            {
                "id": section.id,
                "title": section.title,
                "summary": section.summary,
                "references": [
                    {
                        "start_line": reference.start_line,
                        "end_line": reference.end_line,
                        "excerpt": reference.excerpt,
                    }
                    for reference in section.references
                ],
            }
            for section in explanation.sections
        ],
        "conclusion": explanation.conclusion,
        "model": explanation.model,
        "provider": explanation.provider,
        "elapsed_ms": explanation.elapsed_ms,
        **figure,
    }


def _public_clarification_content(clarification: ProofClarification) -> dict[str, Any]:
    return {
        "section_id": clarification.section_id,
        "question": clarification.question,
        "answer": clarification.answer,
        "key_points": list(clarification.key_points),
        "references": [
            {
                "start_line": reference.start_line,
                "end_line": reference.end_line,
                "excerpt": reference.excerpt,
            }
            for reference in clarification.references
        ],
        "model": clarification.model,
        "provider": clarification.provider,
        "elapsed_ms": clarification.elapsed_ms,
    }


def _clarification_parent_context(
    worker_input: dict[str, Any], parent_id: str | None,
) -> dict[str, Any] | None:
    parent = worker_input.get("parent_clarification")
    if parent_id is None:
        if parent is not None:
            raise ValueError("Unexpected parent clarification")
        return None
    if not isinstance(parent, dict) or set(parent) != {"id", "question", "answer", "key_points"}:
        raise ValueError("Parent clarification context is required")
    if parent["id"] != parent_id:
        raise ValueError("Parent clarification context identity mismatch")
    _bounded_text(parent["question"], maximum=20000)
    _bounded_text(parent["answer"], maximum=4000)
    points = parent["key_points"]
    if not isinstance(points, list) or not 2 <= len(points) <= 10:
        raise ValueError("Parent clarification key points are invalid")
    for point in points:
        _bounded_text(point, maximum=500)
    _required_text(worker_input, "selected_text")
    selected = worker_input["selected_text"]
    if selected not in parent["answer"]:
        raise ValueError("Selection is not in its parent clarification")
    return parent


def _output_review_evidence(
    *,
    kind: Literal["explanation", "clarification"],
    proof_job_id: str,
    clarification_id: str | None,
    content: dict[str, Any],
    lean_code: str,
    parent_explanation_content: dict[str, Any] | None,
    generator_session_id: str,
    review: ProofOutputReview,
    clarification_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bind separate-session approval to exactly the learner-visible output."""

    if not isinstance(review, ProofOutputReview) or review.kind != kind:
        raise ProofOutputReviewError("independent output review record is invalid")
    if not _is_canonical_uuid4(generator_session_id):
        raise ProofOutputReviewError("output generation session is invalid")
    if kind == "explanation":
        if clarification_id is not None or parent_explanation_content is not None:
            raise ProofOutputReviewError("explanation review has an unexpected parent binding")
        parent_explanation_sha256: str | None = None
    else:
        if not clarification_id or parent_explanation_content is None:
            raise ProofOutputReviewError("clarification review requires its parent explanation")
        parent_explanation_sha256 = _canonical_json_sha256(
            {
                "output_kind": "explanation",
                "proof_job_id": proof_job_id,
                "content": parent_explanation_content,
            }
        )
    reviewer = {
        "provider": review.reviewer_provider,
        "model": review.reviewer_model,
        "session_id": review.session_id,
    }
    if not all(_is_review_identifier(value) for value in reviewer.values()):
        raise ProofOutputReviewError("independent output reviewer identity is invalid")
    if review.session_id == generator_session_id:
        raise ProofOutputReviewError("output reviewer session must differ from generation")
    if (
        not isinstance(review.rationale, str)
        or not review.rationale.strip()
        or len(review.rationale) > 8_000
    ):
        raise ProofOutputReviewError("independent output review rationale is invalid")
    output: dict[str, Any] = {
        "output_kind": kind,
        "proof_job_id": proof_job_id,
        "content": content,
    }
    if kind == "clarification":
        assert clarification_id is not None
        output["clarification_id"] = clarification_id
        output["parent_explanation_sha256"] = parent_explanation_sha256
        if clarification_context is None:
            raise ProofOutputReviewError("clarification review requires its selected context")
        output["clarification_context_sha256"] = _canonical_json_sha256(clarification_context)
    unsigned_evidence: dict[str, Any] = {
        "schema_version": (_OUTPUT_REVIEW_SCHEMA_VERSION if kind == "explanation"
                           else "pals.proof-output-review.v3"),
        **({"clarification_context_sha256": output["clarification_context_sha256"]}
           if kind == "clarification" else {}),
        "output_kind": kind,
        "output_sha256": _canonical_json_sha256(output),
        "lean_sha256": _text_sha256(lean_code),
        "parent_explanation_sha256": parent_explanation_sha256,
        "generator_session_id": generator_session_id,
        "reviewer": reviewer,
        "decision": "approved",
        "rationale": review.rationale,
    }
    return {
        **unsigned_evidence,
        "evidence_sha256": _canonical_json_sha256(unsigned_evidence),
    }


def _is_review_identifier(value: str) -> bool:
    return (
        bool(value)
        and len(value) <= 200
        and value.isascii()
        and all("!" <= character <= "~" for character in value)
    )


def _fixed_diagnostic(code: str, message: str) -> Diagnostic:
    return Diagnostic(severity="error", code=code, message=message)


def _localized_failure_diagnostic(code: str, *, language: str) -> Diagnostic:
    return _fixed_diagnostic(
        code,
        _localized_failure_message(code, language=language),
    )


def _localized_failure_message(code: str, *, language: str) -> str:
    _require_output_language_value(language)
    message = _LEARNER_FAILURE_MESSAGES[language].get(code)
    if message is None:
        raise ValueError("learner failure message code is unsupported")
    return message


def _localized_status_message(
    code: str | None,
    message: object,
    *,
    language: str,
) -> object:
    _require_output_language_value(language)
    if code is None:
        return message
    localized = _LEARNER_FAILURE_MESSAGES[language].get(code)
    return localized if localized is not None else message
