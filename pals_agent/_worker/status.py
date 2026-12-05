"""The proof status context and its progress payloads.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

import hashlib
from typing import Any, Final, cast

from pals_agent._worker.constants import _OPENMATH_ROLE_MODEL, _STATUS_CONTEXT_SCHEMA
from pals_agent._worker.review_evidence import _localized_status_message
from pals_agent.models import Diagnostic, ProofJobState
from pals_agent.pipeline import EARLY_STOP_REASON


def _status_diagnostics(
    diagnostics: list[Diagnostic],
    *,
    language: str,
) -> list[Diagnostic]:
    return [
        Diagnostic(
            severity=diagnostic.severity,
            code=diagnostic.code,
            message=cast(
                str,
                _localized_status_message(
                    diagnostic.code,
                    diagnostic.message,
                    language=language,
                ),
            ),
            line=diagnostic.line,
            column=diagnostic.column,
        )
        for diagnostic in diagnostics
    ]


_PREVIEW_MAX_CHARS: Final = {"draft_plan": 6_000, "sketch_lean": 30_000}


def _progress_preview(
    *, status: str, raw: dict[str, Any], lean_code: str | None, language: str
) -> dict[str, Any] | None:
    """Pick the unverified Draft plan (entering sketching) or Sketch Lean (entering proving)."""
    if status == "sketching":
        draft = raw.get("generated_draft")
        text = draft.get("text") if isinstance(draft, dict) else None
        kind, tag = "draft_plan", language
    elif status == "proving":
        text, kind, tag = lean_code, "sketch_lean", "lean"
    else:
        return None
    if not isinstance(text, str) or not text.strip() or "\x00" in text:
        return None
    limit = _PREVIEW_MAX_CHARS[kind]
    truncated = len(text) > limit
    if truncated:
        cut = text[:limit]
        text = cut[: cut.rfind("\n")] if "\n" in cut[limit // 2 :] else cut
    if not text.strip():
        return None
    return {"kind": kind, "language": tag, "text": text, "truncated": truncated}


def _proof_status_context(
    *,
    state: ProofJobState,
    raw: dict[str, Any],
    diagnostics: list[Diagnostic],
    max_repair_attempts: int,
    language: str,
) -> dict[str, Any]:
    """Project DSP progress into the API's closed status-context contract."""

    context: dict[str, Any] = {
        "schema_version": _STATUS_CONTEXT_SCHEMA,
        "stage": state,
    }
    for key in ("problem_id", "draft_id"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            context[key] = value

    retrieval = _status_retrieval(raw.get("retrieval"))
    if retrieval is not None:
        context["retrieval"] = retrieval

    if state not in {"repairing", "verified", "failed", "canceled", "compiling"}:
        return context

    attempt = _status_attempt(raw.get("attempt_evidence"), language=language)
    if attempt is None:
        if state == "compiling":
            return context
        if state != "failed":
            raise ValueError("terminal proof status lacks attempt evidence")
        attempt = _synthetic_failure_attempt(diagnostics, language=language)

    repairs_used = raw.get("repairs_used")
    if type(repairs_used) is not int or repairs_used < 0:
        repairs_used = max(0, int(attempt["attempt"]) - 1)
    configured_repairs = raw.get("max_repair_attempts")
    if type(configured_repairs) is not int or configured_repairs < 1 or configured_repairs > 64:
        configured_repairs = max_repair_attempts
    elapsed_ms = raw.get("verification_elapsed_ms")
    if type(elapsed_ms) is not int or elapsed_ms < 0:
        elapsed_ms = int(attempt["verification"]["elapsed_ms"])

    context.update(
        {
            "attempt_evidence": attempt,
            "repairs_used": repairs_used,
            "max_repair_attempts": configured_repairs,
            "verification_elapsed_ms": elapsed_ms,
        }
    )

    if state == "compiling":
        return context

    if state == "repairing":
        route = _status_repair_route(raw.get("repair_route"), raw.get("selector_attempts"))
        if route is None:
            raise ValueError("repairing proof status lacks a selected repair route")
        context["repair_route"] = route
        context["selector_attempts"] = route["selector_attempts"]
        return context

    if state == "canceled":
        context.update(
            {
                "termination_reason": "canceled",
                "termination_event": {
                    "reason": "canceled",
                    "attempt": 0,
                    "source": "cancellation",
                },
            }
        )
        context.pop("attempt_evidence")
        context.pop("repairs_used")
        context.pop("max_repair_attempts")
        context.pop("verification_elapsed_ms")
        return context

    termination_reason = raw.get("termination_reason")
    termination_event = raw.get("termination_event")
    if not isinstance(termination_reason, str) or not isinstance(termination_event, dict):
        termination_reason = "non_repairable_failure"
        termination_event = {
            "reason": termination_reason,
            "attempt": attempt["attempt"],
            "source": "verifier_configuration",
        }
    context["termination_reason"] = termination_reason
    context["termination_event"] = {
        "reason": termination_event.get("reason"),
        "attempt": termination_event.get("attempt"),
        "source": termination_event.get("source"),
    }
    if termination_reason == EARLY_STOP_REASON:
        _project_early_stop_for_api(context, attempt_number=int(attempt["attempt"]))
    return context


def _project_early_stop_for_api(context: dict[str, Any], *, attempt_number: int) -> None:
    """Express the dedicated early-stop reason in the API's closed status-context contract.

    The API accepts no reason for it yet. Until it does, the stop is reported as
    ``repair_budget_exhausted`` with the budget actually used, the only terminal shape whose
    relations hold for a run that ended before the configured budget (the API requires
    ``attempt == max_repair_attempts + 1`` for that reason). The artifact, the diagnostics and
    the quality events keep the dedicated reason and code.
    """
    if attempt_number < 2 or context.get("repairs_used") != attempt_number - 1:
        raise ValueError("early stop requires an earlier failed attempt")
    context["max_repair_attempts"] = attempt_number - 1
    context["termination_reason"] = "repair_budget_exhausted"
    context["termination_event"] = {
        "reason": "repair_budget_exhausted",
        "attempt": attempt_number,
        "source": "repair_budget",
    }


def _status_retrieval(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    scores = value.get("scores")
    if not isinstance(scores, dict):
        scores = {}
    related_context = value.get("related_context")
    related_ids = (
        [related_context["source_draft_id"]]
        if isinstance(related_context, dict)
        and isinstance(related_context.get("source_draft_id"), str)
        and related_context["source_draft_id"].strip()
        else []
    )
    return {
        "candidate_draft_id": value.get("candidate_draft_id"),
        "related_draft_ids": related_ids,
        "exact_equivalence": value.get("exact_equivalence") is True,
        "scores": {
            "vector": scores.get("vector"),
            "structural": scores.get("structural"),
            "final": scores.get("final"),
        },
    }


def _status_attempt(value: object, *, language: str) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    attempt = value.get("attempt")
    phase = value.get("phase")
    generated = _status_generated(value.get("generated"), language=language)
    verification = _status_verification(value.get("verification"), language=language)
    checkpoint_status = value.get("checkpoint_status")
    if (
        type(attempt) is not int
        or phase not in {"preflight", "compile"}
        or generated is None
        or verification is None
        or checkpoint_status not in {"published", "failed"}
    ):
        return None
    result: dict[str, Any] = {
        "attempt": attempt,
        "phase": phase,
        "generated": generated,
        "verification": verification,
        "diagnostics": _status_diagnostic_payloads(value.get("diagnostics"), language=language),
        "checkpoint_status": checkpoint_status,
        "repair_route": _status_repair_route(
            value.get("repair_route"),
            None,
        ),
    }
    return result


def _status_generated(value: object, *, language: str) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    model = value.get("model")
    provider = value.get("provider")
    elapsed_ms = value.get("elapsed_ms")
    lean_code = value.get("lean_code")
    if (
        not isinstance(model, str)
        or not model.strip()
        or not isinstance(provider, str)
        or not provider.strip()
        or type(elapsed_ms) is not int
        or elapsed_ms < 0
        or not isinstance(lean_code, str)
    ):
        return None
    return {
        "lean_code": lean_code,
        "model": model,
        "provider": provider,
        "elapsed_ms": elapsed_ms,
        "draft": _status_draft(value.get("draft")),
        "sketch": _status_sketch(value.get("sketch")),
        "stage_diagnostics": _status_diagnostic_payloads(
            value.get("stage_diagnostics"), language=language
        ),
    }


def _status_draft(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    keys = ("text", "model", "provider")
    elapsed_ms = value.get("elapsed_ms")
    if (
        not all(isinstance(value.get(key), str) and value[key].strip() for key in keys)
        or type(elapsed_ms) is not int
        or elapsed_ms < 0
    ):
        return None
    return {key: value[key] for key in keys} | {"elapsed_ms": elapsed_ms}


def _status_sketch(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    keys = ("lean_code", "model", "provider")
    elapsed_ms = value.get("elapsed_ms")
    if (
        not all(isinstance(value.get(key), str) and value[key].strip() for key in keys)
        or not isinstance(value.get("has_gaps"), bool)
        or type(elapsed_ms) is not int
        or elapsed_ms < 0
    ):
        return None
    return {
        **{key: value[key] for key in keys},
        "has_gaps": value["has_gaps"],
        "elapsed_ms": elapsed_ms,
    }


def _status_verification(value: object, *, language: str) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    success = value.get("success")
    elapsed_ms = value.get("elapsed_ms")
    if not isinstance(success, bool) or type(elapsed_ms) is not int or elapsed_ms < 0:
        return None
    return {
        "success": success,
        "diagnostics": _status_diagnostic_payloads(value.get("diagnostics"), language=language),
        "elapsed_ms": elapsed_ms,
    }


def _status_repair_route(
    value: object,
    attempts_value: object,
) -> dict[str, Any] | None:
    raw = value if isinstance(value, dict) else None
    route = raw.get("route") if raw is not None else value
    attempts = raw.get("selector_attempts") if raw is not None else attempts_value
    if route not in {"draft", "sketch", "prove"} or not isinstance(attempts, list):
        return None
    normalized: list[dict[str, Any]] = []
    for item in attempts:
        if not isinstance(item, dict):
            return None
        candidate = {
            "attempt": item.get("attempt"),
            "outcome": item.get("outcome"),
            "diagnostic_code": item.get("diagnostic_code"),
            "route": item.get("route"),
        }
        normalized.append(candidate)
    return {"route": route, "selector_attempts": normalized}


def _status_diagnostic_payloads(
    value: object,
    *,
    language: str,
) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, Diagnostic):
            result.append(
                {
                    "severity": item.severity,
                    "message": _localized_status_message(
                        item.code,
                        item.message,
                        language=language,
                    ),
                    "code": item.code,
                    "line": item.line,
                    "column": item.column,
                }
            )
        elif isinstance(item, dict):
            code = item.get("code")
            result.append(
                {
                    "severity": item.get("severity"),
                    "message": _localized_status_message(
                        code if isinstance(code, str) else None,
                        item.get("message"),
                        language=language,
                    ),
                    "code": code,
                    "line": item.get("line"),
                    "column": item.get("column"),
                }
            )
    return result


def _synthetic_failure_attempt(
    diagnostics: list[Diagnostic],
    *,
    language: str,
) -> dict[str, Any]:
    payload = _status_diagnostic_payloads(diagnostics, language=language)
    return {
        "attempt": 1,
        "phase": "preflight",
        "generated": {
            "lean_code": "",
            "model": _OPENMATH_ROLE_MODEL.model,
            "provider": _OPENMATH_ROLE_MODEL.provider,
            "elapsed_ms": 0,
            "draft": None,
            "sketch": None,
            "stage_diagnostics": [],
        },
        "verification": {"success": False, "diagnostics": payload, "elapsed_ms": 0},
        "diagnostics": payload,
        "checkpoint_status": "published",
        "repair_route": None,
    }


def _observed_job(proof_job: dict[str, Any]) -> dict[str, Any]:
    """Scalar identifiers of what this delivery saw; no Lean source, statement or diagnostics."""
    lean_code = proof_job.get("lean_code")
    candidate_id = proof_job.get("verification_candidate_id")
    candidate_state = proof_job.get("verification_candidate_state")
    return {
        "state": proof_job.get("state"),
        "verification_candidate_id": candidate_id if isinstance(candidate_id, str) else None,
        "verification_candidate_state": (
            candidate_state if isinstance(candidate_state, str) else None
        ),
        "lean_sha256": (
            hashlib.sha256(lean_code.encode("utf-8")).hexdigest()
            if isinstance(lean_code, str)
            else None
        ),
    }


def _absent(payload: dict[str, Any], key: str) -> bool:
    value = payload.get(key)
    return not isinstance(value, str) or not value.strip()
