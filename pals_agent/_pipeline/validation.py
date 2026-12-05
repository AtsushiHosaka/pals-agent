"""Validation of generated Lean against the request, the proof method and the sketch.

Moved without change from ``pals_agent/pipeline.py`` (pals#493); ``pals_agent.pipeline`` re-exports
every name.
"""

from __future__ import annotations

import re
from typing import Any

from pals_agent._pipeline.request_context import _validate_formal_harness
from pals_agent._pipeline.types import _EPSILON_DELTA_REQUEST_RE, _EPSILON_DELTA_SHORTCUT_RE
from pals_agent.lean_layout import normalise_signature_layout
from pals_agent.lean_source_policy import (
    strip_lean_comments_and_strings as _strip_lean_comments_and_strings,
)
from pals_agent.lean_target import extract_single_target_declaration, target_headers
from pals_agent.models import Diagnostic, GeneratedProof, ProofRequest
from pals_agent.scheme_guidance import scheme_incomplete_diagnostics, scheme_statement_diagnostics


def _speculative_review_call(reviewer: Any, formal_statement: str | None) -> Any:
    """The semantic review as an ``explain``-shaped call, for ``SpeculativeExplanation``."""
    review_proof = getattr(reviewer, "review_proof", None)
    if not callable(review_proof):
        return None

    def review(
        *,
        theorem_statement: str,
        lean_code: str,
        verified: bool,
        language: str,
        deadline: float,
        timeout_seconds: float,
    ) -> Any:
        target = extract_single_target_declaration(lean_code)
        if target is None:
            raise ValueError("no single target declaration to review")
        return review_proof(
            theorem_statement=theorem_statement,
            formal_statement=formal_statement,
            target_declaration=target,
            lean_code=lean_code,
            timeout_seconds=timeout_seconds,
        )

    return review


def validate_generated_lean(
    request: ProofRequest,
    lean_code: str,
    *,
    verification_harness: str | None = None,
    allow_theorem_name_variance: bool = False,
    defer_formal_harness: bool = False,
    require_single_target: bool = False,
) -> list[Diagnostic]:
    if not lean_code.strip():
        return [
            Diagnostic(
                severity="error",
                code="pals.generation_empty",
                message="The model did not produce extractable Lean code.",
            )
        ]

    # The worker protocol requires one unambiguous target for independent semantic
    # review. Repair its source shape here, within the existing bounded DSP loop,
    # instead of discovering it only in the worker's final submission guard.
    # Local verifier tooling retains its existing multi-declaration contract.
    if require_single_target and extract_single_target_declaration(lean_code) is None:
        return [Diagnostic(
            severity="error",
            code="pals.target_declaration_invalid",
            message=(
                "API verification requires exactly one parseable top-level theorem, lemma or "
                "example target. Preserve the complete requested claim, assumptions and any "
                "exact supplied harness. Move auxiliary proof declarations into local `have` "
                "statements inside that target, even if the previous Sketch used global helpers. "
                "Do not select one of several conclusions, discard obligations or weaken the "
                "proposition to satisfy this source-shape requirement."
            ),
        )]

    formal_statement = verification_harness or request.formal_statement

    if formal_statement and not defer_formal_harness:
        formal_diagnostics = _validate_formal_harness(
            formal_statement=formal_statement,
            lean_code=lean_code,
            allow_theorem_name_variance=allow_theorem_name_variance,
        )
        if formal_diagnostics:
            return formal_diagnostics
    if not formal_statement:
        # With a pinned formal statement the harness check above already fixed the claim.
        declaration_count, headers, preamble = target_headers(lean_code)
        scheme_diagnostics = scheme_statement_diagnostics(
            request.prompt, declaration_count, headers, preamble
        )
        if scheme_diagnostics:
            return scheme_diagnostics
        incomplete_diagnostics = scheme_incomplete_diagnostics(request.prompt, lean_code)
        if incomplete_diagnostics:
            return incomplete_diagnostics
    return _validate_requested_proof_method(request, lean_code)


def _validate_requested_proof_method(
    request: ProofRequest,
    lean_code: str,
) -> list[Diagnostic]:
    """Reject a proof that ignores the learner or exact-retrieval ε–δ method."""
    if not _requires_epsilon_delta_method(request):
        return []

    executable_code = _strip_lean_comments_and_strings(lean_code)
    missing: list[str] = []
    if "Metric.continuous_iff" not in executable_code:
        missing.append("`Metric.continuous_iff`")
    if re.search(r"\bintro\b[^\n]*\bε\b", executable_code) is None:
        missing.append("an introduced `ε`")
    if re.search(r"\b(?:let|set)\s+(?:δ|delta)\b", executable_code) is None:
        missing.append("an explicit `δ` choice")

    shortcuts = sorted(set(_EPSILON_DELTA_SHORTCUT_RE.findall(executable_code)))
    if not missing and not shortcuts:
        return []

    details: list[str] = []
    if missing:
        details.append(f"missing {', '.join(missing)}")
    if shortcuts:
        details.append(f"uses continuity shortcut(s): {', '.join(shortcuts)}")
    return [
        Diagnostic(
            severity="error",
            code="pals.proof_method_mismatch",
            message=(
                "The selected epsilon-delta proof method requires generated Lean that "
                "must carry out that method rather than only establish continuity. "
                + "; ".join(details)
                + "."
            ),
        )
    ]


def _requires_epsilon_delta_method(request: ProofRequest) -> bool:
    if _EPSILON_DELTA_REQUEST_RE.search(request.prompt) is not None:
        return True
    return any(
        context.exact_equivalence
        and context.selected_proof_method == "epsilon_delta"
        for context in request.related_draft_contexts
    )


def _sketch_adherence(generated: GeneratedProof) -> bool | None:
    sketch = generated.sketch
    if sketch is None or not sketch.lean_code.strip() or not generated.lean_code.strip():
        return None
    return not _validate_proof_preserves_sketch(generated)


def _validate_proof_preserves_sketch(generated: GeneratedProof) -> list[Diagnostic]:
    sketch = generated.sketch
    if (
        sketch is None
        or not sketch.lean_code.strip()
        or not generated.lean_code.strip()
    ):
        return []

    # The proof is laid out by ``ProofPipeline._layout`` (a line-leading ``|`` joined upward) and
    # the sketch is not: both sides are compared in the same layout, whitespace only.
    scaffold = _sketch_scaffold_lines(normalise_signature_layout(sketch.lean_code))
    proof_lines = _lean_structural_lines(normalise_signature_layout(generated.lean_code))
    proof_index = 0
    for sketch_line in scaffold:
        while proof_index < len(proof_lines) and proof_lines[proof_index] != sketch_line:
            proof_index += 1
        if proof_index >= len(proof_lines):
            return [
                Diagnostic(
                    severity="error",
                    code="pals.sketch_contract_mismatch",
                    message=(
                        "The completed proof does not preserve the formal Sketch "
                        f"scaffold near: `{sketch_line}`"
                    ),
                )
            ]
        proof_index += 1
    return []


def _sketch_scaffold_lines(lean_code: str) -> list[str]:
    return _lean_structural_lines(lean_code)


def _lean_structural_lines(lean_code: str) -> list[str]:
    structural_prefixes = ("theorem ", "lemma ", "example ", "have ", "let ", "set ")
    lines = _normalized_lean_lines(_strip_lean_comments_and_strings(lean_code))
    structural_lines: list[str] = []
    for line in lines:
        if not line.startswith(structural_prefixes):
            continue
        if line.startswith(("theorem ", "lemma ", "example ", "have ")):
            signature = re.split(r"\s*:=", line, maxsplit=1)[0].strip()
        else:
            signature = line
        signature = re.split(r"\b(?:sorry|admit)\b", signature, maxsplit=1)[0].strip()
        if signature and "?_" not in signature:
            structural_lines.append(signature)
    return structural_lines


def _normalized_lean_lines(lean_code: str) -> list[str]:
    return [" ".join(line.split()) for line in lean_code.splitlines() if line.strip()]
