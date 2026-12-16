"""Repair policy: repeated mismatches, stagnation, API repair seeds and route selection.

Moved without change from ``pals_agent/pipeline.py`` (pals#493); ``pals_agent.pipeline`` re-exports
every name.
"""

from __future__ import annotations

import logging
from typing import Any, cast

from pals_agent._pipeline.request_context import (
    _normalize_lean_text,
    _strip_lean_comments,
    _theorem_type_signatures,
)
from pals_agent._pipeline.types import ApiRepairSeed, GeneratorPort, RepairRouteSelector
from pals_agent.explanations import target_matches_statement
from pals_agent.lean_target import extract_single_target_declaration
from pals_agent.lemma_repair import statement_fingerprint
from pals_agent.models import (
    Diagnostic,
    GenerationFeedback,
    ProofRequest,
    RepairRouteAttemptEvidence,
    RepairRouteDecision,
    RepairRouteSelectionError,
)
from pals_agent.proof_fastpaths import DETERMINISTIC_ROUTE_PROVIDER, deterministic_repair_route

_LOGGER = logging.getLogger("pals_agent.pipeline")

_HARNESS_MISMATCH_CODES = frozenset({"lean.formal_harness_mismatch"})
_STATEMENT_MISMATCH_CODES = frozenset({"lean.formal_harness_mismatch", "lean.statement_mismatch"})


def _repeated_mismatch_codes(
    history: list[frozenset[str]], allowed_codes: frozenset[str], window: int = 2
) -> frozenset[str] | None:
    """The error codes seen when each of the last ``window`` failures has error codes, all within
    ``allowed_codes``; ``None`` when the run does not match."""
    if window < 2 or len(history) < window:
        return None
    seen: set[str] = set()
    for fingerprints in history[-window:]:
        codes = {fingerprint.split("|", maxsplit=1)[0] for fingerprint in fingerprints}
        if not codes or not codes <= allowed_codes:
            return None
        seen |= codes
    return frozenset(seen)


def _mismatch_repeated(
    history: list[frozenset[str]], allowed_codes: frozenset[str], window: int = 2
) -> bool:
    return _repeated_mismatch_codes(history, allowed_codes, window) is not None


def _harness_mismatch_repeated(history: list[frozenset[str]]) -> bool:
    """True when each of the last two failures had exactly the harness-mismatch error."""
    return _mismatch_repeated(history, _HARNESS_MISMATCH_CODES)


def _statement_mismatch_repeated(history: list[frozenset[str]]) -> bool:
    """True when each of the last two failures had only harness- or statement-mismatch errors."""
    return _mismatch_repeated(history, _STATEMENT_MISMATCH_CODES)


def _with_repair_stagnation(
    diagnostics: list[Diagnostic],
    failure_fingerprint_history: list[frozenset[str]],
) -> list[Diagnostic]:
    error_fingerprints = _failure_fingerprint_set(diagnostics)
    failure_fingerprint_history.append(error_fingerprints)
    if len(failure_fingerprint_history) < 3:
        return diagnostics

    persistent_fingerprints = set.intersection(
        *(set(fingerprints) for fingerprints in failure_fingerprint_history[-3:])
    )
    if not persistent_fingerprints:
        return diagnostics
    persistent_codes = sorted(
        {fingerprint.split("|", maxsplit=1)[0] for fingerprint in persistent_fingerprints}
    )
    stagnation = Diagnostic(
        severity="warning",
        code="pals.repair_stagnation",
        message=(
            "The same normalized diagnostic signatures appeared in 3 consecutive attempts: "
            + ", ".join(persistent_codes)
            + ". This does not establish that their mathematical causes are identical. "
            "Reconsider whether repair should resume from sketch or draft instead "
            "of repeating the same local proof repair."
        ),
    )
    return [*diagnostics, stagnation]


def _repair_failure_fingerprint(diagnostic: Diagnostic) -> str:
    normalized_message = " ".join(diagnostic.message.casefold().split())
    return f"{diagnostic.code}|{normalized_message}"


def _failure_fingerprint_set(
    diagnostics: list[Diagnostic],
) -> frozenset[str]:
    return frozenset(
        _repair_failure_fingerprint(diagnostic)
        for diagnostic in diagnostics
        if diagnostic.severity == "error" and diagnostic.code
        and diagnostic.code != "verifier_compile_failed"
    )


def _validate_api_repair_seed(
    seed: ApiRepairSeed,
    *,
    max_repair_attempts: int,
) -> None:
    if (
        type(seed.attempt) is not int
        or type(seed.repairs_used) is not int
        or seed.attempt < 1
        or seed.repairs_used != seed.attempt - 1
        or seed.repairs_used >= max_repair_attempts
    ):
        raise ValueError("API repair seed has an invalid attempt or repair budget")
    if seed.verification.success:
        raise ValueError("API repair seed must represent a failed verification")
    if (
        not isinstance(seed.prior_failure_fingerprints, tuple)
        or len(seed.prior_failure_fingerprints) > min(2, seed.attempt - 1)
        or any(
            not isinstance(items, frozenset)
            or len(items) > 8
            or any(not isinstance(item, str) or not 1 <= len(item) <= 512 for item in items)
            for items in seed.prior_failure_fingerprints
        )
    ):
        raise ValueError("API repair seed has invalid prior diagnostic fingerprints")
    if not seed.generated.lean_code.strip():
        raise ValueError("API repair seed requires nonblank prior Lean code")
    if not any(
        diagnostic.code == "verifier_compile_failed"
        and diagnostic.severity == "error"
        for diagnostic in seed.verification.diagnostics
    ):
        raise ValueError("API repair seed requires verifier_compile_failed evidence")


def _aligned_with_request(statement: str, lean_code: str) -> bool:
    """The deterministic target check the worker applies before it submits a candidate."""
    target = extract_single_target_declaration(lean_code)
    return target is not None and target_matches_statement(statement, target)


def _select_repair_route(
    generator: GeneratorPort,
    request: ProofRequest,
    feedback: GenerationFeedback,
) -> RepairRouteDecision:
    if callable(getattr(generator, "select_repair_route", None)):
        try:
            return cast(RepairRouteSelector, generator).select_repair_route(request, feedback)
        except RepairRouteSelectionError as exc:
            # pals-agent#145: a selection that was tried and failed does not end the job. A
            # provider failure still does, and so does a selector that never made a call.
            if exc.provider_failure or not exc.selector_attempts:
                raise
            return _fallback_repair_route(request, feedback, exc)
    raise RepairRouteSelectionError(
        "Generator does not expose LLM DSP repair route selection."
    )


def _fallback_repair_route(
    request: ProofRequest,
    feedback: GenerationFeedback,
    failure: RepairRouteSelectionError,
) -> RepairRouteDecision:
    """The deterministic route, or ``prove`` (which regenerates any missing Draft or Sketch).

    The status contract of the API takes a selection only when its last attempt is ``selected``
    and holds at most three, so the failed calls are kept in the rationale and outputs instead.
    """
    outcomes = ",".join(item.outcome for item in failure.selector_attempts)
    _LOGGER.warning("repair_route_selection_fallback outcomes=%s", outcomes)
    decided = deterministic_repair_route(request, feedback)
    route = decided.route if decided is not None else "prove"
    return RepairRouteDecision(
        route=route,
        rationale=f"Route selection failed ({outcomes}); resumed deterministically.",
        raw_model_output="",
        prompt=failure.prompt,
        model=failure.model,
        provider=DETERMINISTIC_ROUTE_PROVIDER,
        elapsed_ms=failure.elapsed_ms,
        attempt_outputs=failure.attempt_outputs,
        selector_attempts=(
            RepairRouteAttemptEvidence(
                attempt=1, outcome="selected", diagnostic_code=None, route=route
            ),
        ),
    )


def _annotate_lemma_repair(
    attempt: dict[str, Any],
    note: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Record a deterministic lemma repair on the attempt it produced; the note is spent."""
    if note is not None:
        attempt["deterministic_lemma_repair"] = note
    return None


def _statements_unchanged(before: str, after: str) -> bool:
    """A lemma-name patch may not move any theorem statement."""
    return _theorem_type_signatures(
        _normalize_lean_text(_strip_lean_comments(before))
    ) == _theorem_type_signatures(
        _normalize_lean_text(_strip_lean_comments(after))
    ) and statement_fingerprint(before) == statement_fingerprint(after)
