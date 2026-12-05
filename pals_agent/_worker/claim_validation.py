"""Validation of claimed resources and of explanation, clarification and diagnostic content.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

import hashlib
from typing import Any

from pals_agent._worker.constants import ClaimStatus, ResourceKind
from pals_agent._worker.values import (
    _aware_timestamp,
    _bounded_text,
    _is_canonical_uuid4,
    _nonnegative_int,
    _positive_int,
    _required_output_language,
)
from pals_agent.figure_calls import validate_figure_bindings, validate_figure_call


def _validate_claim_resource(
    resource: Any,
    *,
    resource_kind: ResourceKind,
    resource_id: str,
    status: ClaimStatus,
) -> None:
    if not isinstance(resource, dict):
        raise ValueError("claim response resource must be an object")
    expected_state = _claim_expected_states(resource_kind, status)
    if resource_kind == "proof_job":
        _validate_proof_job_claim_resource(
            resource,
            resource_id=resource_id,
            status=status,
            expected_state=expected_state,
        )
        return
    if resource_kind == "explanation":
        expected_keys = {
            "proof_job_id",
            "state",
            "content",
            "created_at",
            "updated_at",
            "diagnostics",
        }
        if set(resource) != expected_keys or resource.get("proof_job_id") != resource_id:
            raise ValueError("explanation claim resource identity/fields are invalid")
    else:
        expected_keys = {
            "id",
            "proof_job_id",
            "section_id",
            "selected_text",
            "after_clarification_id",
            "question",
            "state",
            "content",
            "created_at",
            "updated_at",
            "diagnostics",
        }
        if set(resource) != expected_keys or resource.get("id") != resource_id:
            raise ValueError("clarification claim resource identity/fields are invalid")
        _bounded_text(resource.get("proof_job_id"), maximum=200)
        section_id = _bounded_text(resource.get("section_id"), maximum=200)
        selected_text = resource.get("selected_text")
        if not isinstance(selected_text, str) or len(selected_text) > 800:
            raise ValueError("clarification selected text is invalid")
        after_clarification_id = resource.get("after_clarification_id")
        if after_clarification_id is not None:
            _bounded_text(after_clarification_id, maximum=200)
        question = _bounded_text(resource.get("question"), maximum=20_000)
        if section_id != section_id.strip():
            raise ValueError("clarification section id is not canonical")

    state = resource.get("state")
    if not isinstance(state, str) or state not in expected_state:
        raise ValueError("claim response resource state does not match status")
    _aware_timestamp(resource.get("created_at"))
    _aware_timestamp(resource.get("updated_at"))
    _validate_worker_diagnostics(resource.get("diagnostics"))
    content = resource.get("content")
    if state == "completed":
        if resource_kind == "explanation":
            _validate_explanation_content(content)
        else:
            _validate_clarification_content(
                content,
                section_id=section_id,
                question=question,
            )
    elif content is not None:
        raise ValueError("claim response content does not match resource state")


def _claim_expected_states(
    resource_kind: ResourceKind,
    status: ClaimStatus,
) -> set[str]:
    if resource_kind == "proof_job":
        if status in {"acquired", "busy"}:
            return {
                "queued",
                "retrieving_context",
                "drafting",
                "sketching",
                "proving",
                "compiling",
                "repairing",
            }
        if status == "terminal":
            return {"verified", "failed", "canceled"}
        raise ValueError("claim status is invalid for proof generation")
    if status == "acquired" or status == "busy":
        return {"generating"}
    if status == "terminal":
        return {"completed", "failed"}
    if status == "not_ready":
        return {"queued"}
    if status == "lease_too_short":
        return {"generating"} if resource_kind == "explanation" else {"queued", "generating"}
    raise ValueError("claim status is invalid")


def _validate_proof_job_claim_resource(
    resource: dict[str, Any],
    *,
    resource_id: str,
    status: ClaimStatus,
    expected_state: set[str],
) -> None:
    expected_keys = {
        "id",
        "job_id",
        "project_id",
        "chat_id",
        "output_language",
        "theorem_statement",
        "formal_statement",
        "state",
        "request_context",
        "status_context",
        "diagnostics",
        "result_artifact_uri",
        "lean_code",
        "verifier_attestation",
        "verification_candidate_id",
        "verification_candidate_state",
        "generation_session_id",
    }
    # Optional on newer API deployments; its evidence is separately validated
    # before use. Invalid history is ignored without rejecting the base claim.
    if set(resource) - {"compile_failure_history"} != expected_keys:
        raise ValueError("proof generation claim resource fields are invalid")
    if resource.get("id") != resource_id or resource.get("job_id") != resource_id:
        raise ValueError("proof generation claim resource identity is invalid")
    project_id = resource.get("project_id")
    if project_id is not None:
        _bounded_text(project_id, maximum=200)
    _bounded_text(resource.get("chat_id"), maximum=36)
    _required_output_language(resource)
    _bounded_text(resource.get("theorem_statement"), maximum=20_000)
    formal_statement = resource.get("formal_statement")
    if formal_statement is not None:
        _bounded_text(formal_statement, maximum=20_000)
    state = resource.get("state")
    if not isinstance(state, str) or state not in expected_state:
        raise ValueError("proof generation claim resource state is invalid")
    request_context = resource.get("request_context")
    if not isinstance(request_context, dict):
        raise ValueError("proof generation request context is invalid")
    status_context = resource.get("status_context")
    if status_context is not None and not isinstance(status_context, dict):
        raise ValueError("proof generation status context is invalid")
    _validate_worker_diagnostics(resource.get("diagnostics"))
    artifact_uri = resource.get("result_artifact_uri")
    if artifact_uri is not None:
        _bounded_text(artifact_uri, maximum=2_048)
    lean_code = resource.get("lean_code")
    if lean_code is not None:
        _bounded_text(lean_code, maximum=200_000)
    attestation = resource.get("verifier_attestation")
    verification_candidate_id = resource.get("verification_candidate_id")
    verification_candidate_state = resource.get("verification_candidate_state")
    if verification_candidate_id is not None and not _is_canonical_uuid4(verification_candidate_id):
        raise ValueError("proof generation verification candidate id is invalid")
    if (verification_candidate_id is None) != (verification_candidate_state is None):
        raise ValueError("proof generation verification candidate binding is incomplete")
    if verification_candidate_state is not None and verification_candidate_state not in {
        "compiling",
        "semantic_review",
        "verified",
        "verification_failed",
    }:
        raise ValueError("proof generation verification candidate state is invalid")
    generation_session_id = resource.get("generation_session_id")
    if generation_session_id is not None and not _is_canonical_uuid4(generation_session_id):
        raise ValueError("proof generation session id is invalid")
    if state == "verified":
        if not isinstance(lean_code, str) or not isinstance(artifact_uri, str):
            raise ValueError("verified proof resource lacks evidence")
        if not isinstance(attestation, dict) or set(attestation) != {
            "schema_version",
            "proof_job_id",
            "lean_sha256",
            "result_artifact_uri",
            "verification_succeeded",
        }:
            raise ValueError("verified proof resource attestation is invalid")
        if (
            attestation.get("schema_version") != "pals.verifier-attestation.v1"
            or attestation.get("proof_job_id") != resource_id
            or attestation.get("lean_sha256")
            != hashlib.sha256(lean_code.encode("utf-8")).hexdigest()
            or attestation.get("result_artifact_uri") != artifact_uri
            or attestation.get("verification_succeeded") is not True
        ):
            raise ValueError("verified proof resource attestation does not match evidence")
    elif attestation is not None:
        raise ValueError("nonverified proof resource cannot include attestation")


def _validate_explanation_content(content: Any) -> None:
    if not isinstance(content, dict) or not {
        "overview",
        "sections",
        "conclusion",
        "model",
        "provider",
        "elapsed_ms",
    } <= set(content) <= {
        "overview",
        "sections",
        "conclusion",
        "model",
        "provider",
        "elapsed_ms",
        "visualization",
        "visualization_bindings",
    }:
        raise ValueError("explanation content fields are invalid")
    if "visualization" in content:
        validate_figure_call(content["visualization"])
        validate_figure_bindings(
            content.get("visualization_bindings", []), content["visualization"]
        )
    elif "visualization_bindings" in content:
        raise ValueError("explanation figure bindings require a figure")
    _bounded_text(content.get("overview"), maximum=100_000)
    _bounded_text(content.get("conclusion"), maximum=100_000)
    _bounded_text(content.get("model"), maximum=200)
    _bounded_text(content.get("provider"), maximum=200)
    _nonnegative_int(content.get("elapsed_ms"))
    sections = content.get("sections")
    if not isinstance(sections, list) or not 1 <= len(sections) <= 500:
        raise ValueError("explanation sections are invalid")
    seen: set[str] = set()
    for section in sections:
        if not isinstance(section, dict) or set(section) != {
            "id",
            "title",
            "summary",
            "references",
        }:
            raise ValueError("explanation section fields are invalid")
        section_id = _bounded_text(section.get("id"), maximum=200)
        if section_id != section_id.strip() or section_id in seen:
            raise ValueError("explanation section id is invalid")
        seen.add(section_id)
        _bounded_text(section.get("title"), maximum=2_000)
        _bounded_text(section.get("summary"), maximum=100_000)
        _validate_references(section.get("references"))


def _validate_clarification_content(
    content: Any,
    *,
    section_id: str,
    question: str,
) -> None:
    if not isinstance(content, dict) or set(content) != {
        "section_id",
        "question",
        "answer",
        "key_points",
        "references",
        "model",
        "provider",
        "elapsed_ms",
    }:
        raise ValueError("clarification content fields are invalid")
    if content.get("section_id") != section_id or content.get("question") != question:
        raise ValueError("clarification content identity is invalid")
    _bounded_text(content.get("answer"), maximum=100_000)
    _bounded_text(content.get("model"), maximum=200)
    _bounded_text(content.get("provider"), maximum=200)
    _nonnegative_int(content.get("elapsed_ms"))
    key_points = content.get("key_points")
    if not isinstance(key_points, list) or not 1 <= len(key_points) <= 500:
        raise ValueError("clarification key points are invalid")
    for point in key_points:
        _bounded_text(point, maximum=20_000)
    _validate_references(content.get("references"))


def _validate_references(value: Any) -> None:
    if not isinstance(value, list) or not 1 <= len(value) <= 500:
        raise ValueError("Lean references are invalid")
    for reference in value:
        if not isinstance(reference, dict) or set(reference) != {
            "start_line",
            "end_line",
            "excerpt",
        }:
            raise ValueError("Lean reference fields are invalid")
        start = _positive_int(reference.get("start_line"))
        end = _positive_int(reference.get("end_line"))
        if end < start:
            raise ValueError("Lean reference range is invalid")
        _bounded_text(reference.get("excerpt"), maximum=20_000)


def _validate_worker_diagnostics(value: Any) -> None:
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError("worker diagnostics are invalid")
    for diagnostic in value:
        if not isinstance(diagnostic, dict):
            raise ValueError("worker diagnostic must be an object")
        if not {"severity", "message"}.issubset(diagnostic) or not set(diagnostic).issubset(
            {"severity", "message", "code", "line", "column"}
        ):
            raise ValueError("worker diagnostic fields are invalid")
        if diagnostic.get("severity") not in {"info", "warning", "error"}:
            raise ValueError("worker diagnostic severity is invalid")
        _bounded_text(diagnostic.get("message"), maximum=20_000)
        code = diagnostic.get("code")
        if code is not None and (not isinstance(code, str) or len(code) > 120):
            raise ValueError("worker diagnostic code is invalid")
        line = diagnostic.get("line")
        column = diagnostic.get("column")
        if line is not None:
            _positive_int(line)
        if column is not None:
            _nonnegative_int(column)
