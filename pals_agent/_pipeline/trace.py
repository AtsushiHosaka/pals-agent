"""Attempt metadata, termination reasons and emitted events.

Moved without change from ``pals_agent/pipeline.py`` (pals#493); ``pals_agent.pipeline`` re-exports
every name.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, replace
from typing import Any, cast

from pals_agent._pipeline.types import (
    _NON_REPAIRABLE_DIAGNOSTIC_CODES,
    EARLY_STOP_DIAGNOSTIC_CODE,
    EARLY_STOP_REASON,
    StatusCallback,
    TerminationReason,
)
from pals_agent.models import (
    Diagnostic,
    GeneratedProof,
    ProofJobState,
    RepairRouteDecision,
    VerificationResult,
)

_PROVIDER_FAILURE_TAG = re.compile(r"^\[provider-failure:([a-z]+)\] ")


def _is_provider_failure(diagnostic: Diagnostic) -> bool:
    """True for a model provider failure that no repair can fix."""
    return "provider_failure" in (diagnostic.metadata or {})


def _attempt_metadata(
    *,
    attempt: int,
    phase: str,
    generated: GeneratedProof,
    verification: VerificationResult,
    repair_route_decision: RepairRouteDecision | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "attempt": attempt,
        "phase": phase,
        "generated": asdict(generated),
        "verification": asdict(verification),
        "diagnostics": [diagnostic.to_api() for diagnostic in verification.diagnostics],
    }
    if repair_route_decision is not None:
        metadata["repair_route"] = asdict(repair_route_decision)
    serialized = json.dumps(metadata, ensure_ascii=False, allow_nan=False)
    normalized = json.loads(serialized)
    if not isinstance(normalized, dict):
        raise RuntimeError("Attempt metadata did not serialize as an object")
    return cast(dict[str, Any], normalized)


def _checkpoint_failure_verification(
    *,
    verification: VerificationResult,
    attempt: dict[str, Any],
    diagnostics: list[Diagnostic],
) -> VerificationResult:
    checkpoint_diagnostic = next(
        (
            diagnostic
            for diagnostic in reversed(diagnostics)
            if diagnostic.code == "pals.artifact_checkpoint_failed"
        ),
        None,
    )
    if checkpoint_diagnostic is None:
        raise RuntimeError("Checkpoint failure diagnostic was not recorded")
    failed = VerificationResult(
        success=False,
        diagnostics=[*verification.diagnostics, checkpoint_diagnostic],
        stdout=verification.stdout,
        stderr=verification.stderr,
        elapsed_ms=verification.elapsed_ms,
    )
    attempt["verification"] = asdict(failed)
    attempt["diagnostics"] = [
        diagnostic.to_api() for diagnostic in failed.diagnostics
    ]
    return failed


def _termination_reason(
    *,
    verification: VerificationResult,
    diagnostics: list[Diagnostic],
    repairs_used: int,
    max_repair_attempts: int,
) -> TerminationReason:
    if verification.success:
        return "verified"

    codes = {diagnostic.code for diagnostic in diagnostics}
    # The API's termination vocabulary is closed and has no provider reason; the diagnostic's
    # `provider_failure` metadata keeps it apart from other non-repairable failures.
    if any(_is_provider_failure(diagnostic) for diagnostic in diagnostics):
        return "non_repairable_failure"
    if "pals.repair_route_selection_failed" in codes:
        return "repair_route_selection_failed"
    if "pals.repair_generator_unavailable" in codes:
        return "repair_generator_unavailable"
    if codes.intersection(_NON_REPAIRABLE_DIAGNOSTIC_CODES):
        return "non_repairable_failure"
    if EARLY_STOP_DIAGNOSTIC_CODE in codes:
        return EARLY_STOP_REASON
    if (
        "pals.repair_budget_exhausted" in codes
        or repairs_used >= max_repair_attempts
    ):
        return "repair_budget_exhausted"
    raise RuntimeError(
        "Failed proof reached terminal persistence without an explicit termination reason"
    )


def _termination_event(
    reason: TerminationReason,
    *,
    attempt: int,
) -> dict[str, str | int]:
    sources = {
        "verified": "verification_success",
        "awaiting_api_reconciliation": "api_reconciliation",
        "repair_budget_exhausted": "repair_budget",
        EARLY_STOP_REASON: "repair_early_stop",
        "non_repairable_failure": "verifier_configuration",
        "repair_generator_unavailable": "repair_generator",
        "repair_route_selection_failed": "repair_route_selector",
        "artifact_store_failure": "artifact_store",
    }
    return {
        "reason": reason,
        "attempt": attempt,
        "source": sources[reason],
    }


def _attribute_empty_generation(
    preflight: list[Diagnostic], generation: Diagnostic
) -> list[Diagnostic]:
    """Say why `pals.generation_empty` fired, keeping its code for existing consumers.

    No Lean code reaches preflight whenever a stage fails (a provider error, a Sketch that
    does not compile, a Prove that still has `sorry`), not only when the model returns
    nothing. In 129 measured attempts none was a model that returned nothing, so counting the
    bare code overstates empty generations. `explained_by` is the stage diagnostic code, or
    "none" when the model really produced no extractable Lean code.
    """
    cause = generation.code if generation.severity == "error" and generation.code else "none"
    return [
        replace(item, metadata={**(item.metadata or {}), "explained_by": cause})
        if item.code == "pals.generation_empty"
        else item
        for item in preflight
    ]


def _generation_diagnostic(generated: GeneratedProof) -> Diagnostic:
    if generated.raw_model_output.startswith("[openai-error]"):
        message = generated.raw_model_output.removeprefix("[openai-error] ").strip()
        tag = _PROVIDER_FAILURE_TAG.match(message)
        return Diagnostic(
            severity="error",
            code="openai.error",
            message=message[tag.end():] if tag else message,
            metadata={"provider_failure": tag.group(1)} if tag else None,
        )
    if generated.raw_model_output.startswith("[ollama-error]"):
        return Diagnostic(
            severity="error",
            code="ollama.error",
            message=generated.raw_model_output.removeprefix("[ollama-error] ").strip(),
        )
    if generated.raw_model_output.startswith("[generation-error]"):
        return Diagnostic(
            severity="error",
            code="llm.generation_failed",
            message=generated.raw_model_output.removeprefix("[generation-error] ").strip(),
        )
    if generated.lean_code.strip():
        return Diagnostic(
            severity="info",
            code="llm.generated",
            message=f"LLM produced a Lean candidate with model={generated.model}.",
        )
    return Diagnostic(
        severity="info",
        code="llm.empty",
        message=(
            "LLM did not produce extractable Lean code with "
            f"model={generated.model}."
        ),
    )


def _emit(
    callback: StatusCallback | None,
    state: ProofJobState,
    diagnostics: list[Diagnostic],
    result_artifact_uri: str | None,
    lean_code: str | None,
    context: dict[str, Any],
) -> None:
    if callback is None:
        return
    callback(state, diagnostics, result_artifact_uri, lean_code, context)
