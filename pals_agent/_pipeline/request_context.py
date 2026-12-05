"""Formal harness checks, draft and retrieval metadata and the request context.

Moved without change from ``pals_agent/pipeline.py`` (pals#493); ``pals_agent.pipeline`` re-exports
every name.
"""

from __future__ import annotations

from typing import Any, cast

from pals_agent._pipeline.types import (
    _EXACT_DRAFT_PROOF_METHODS,
    _INLINE_CODE_RE,
    _SENTENCE_BOUNDARY_RE,
    _TARGET_SPECIFIC_MATH_RE,
    _THEOREM_DECLARATION_RE,
    ProofFlowRetriever,
    SearchableDraftCatalog,
)
from pals_agent.draft_catalog import DraftCatalog, DraftSearchResult
from pals_agent.lean_source_policy import (
    strip_lean_comments_and_strings as _strip_lean_comments_and_strings,
)
from pals_agent.models import (
    BenchmarkProblem,
    Diagnostic,
    FormalStatementSource,
    ProofDraft,
    ProofRequest,
    RelatedDraftContext,
)
from pals_agent.proof_flow_evidence import DraftEvidence
from pals_agent.runtime_latency import latency_stage


def _normalize_lean_text(text: str) -> str:
    return " ".join(text.split())


def _strip_lean_comments(text: str) -> str:
    return _strip_lean_comments_and_strings(text)


def _validate_formal_harness(
    *,
    formal_statement: str,
    lean_code: str,
    allow_theorem_name_variance: bool = False,
) -> list[Diagnostic]:
    normalized_harness = _normalize_lean_text(formal_statement)
    normalized_code = _normalize_lean_text(_strip_lean_comments_and_strings(lean_code))
    if allow_theorem_name_variance:
        expected_signatures = _theorem_type_signatures(normalized_harness)
        generated_signatures = _theorem_type_signatures(normalized_code)
        if expected_signatures and any(
            signature in generated_signatures for signature in expected_signatures
        ):
            return []
    elif normalized_harness in normalized_code:
        return []

    return [
        Diagnostic(
            severity="error",
            code="lean.formal_harness_mismatch",
            message=(
                "Generated Lean code does not contain the fixed formal statement "
                "harness as Lean code."
            ),
        )
    ]


def _theorem_type_signatures(lean_code: str) -> tuple[str, ...]:
    return tuple(
        _normalize_lean_text(match.group("signature"))
        for match in _THEOREM_DECLARATION_RE.finditer(lean_code)
    )


def _draft_metadata(
    request: ProofRequest,
) -> dict[str, Any] | None:
    draft = request.draft
    if request.related_draft_contexts:
        return {
            "guidance_mode": "reranked_related_contexts",
            "related_contexts": [
                _related_draft_context_payload(context)
                for context in request.related_draft_contexts
            ],
        }
    if draft is None:
        return None
    if not request.exact_equivalence:
        return {
            "id": draft.id,
            "guidance_mode": "target_agnostic_related_context",
            "related_context": (
                _related_draft_context_payload(request.related_draft_context)
                if request.related_draft_context is not None
                else None
            ),
        }
    return {
        "id": draft.id,
        "guidance_mode": "exact_match_required_method",
        "matched_prompt": draft.matched_prompt,
        "openmath_xml": draft.openmath_xml,
        "proof_strategy": draft.proof_strategy,
        "sketch_steps": draft.sketch_steps,
    }


def _retrieval_metadata(request: ProofRequest) -> dict[str, Any]:
    draft = request.draft
    metadata: dict[str, Any] = {
        "query_openmath_xml": request.query_openmath_xml,
        "candidate_draft_id": draft.id if draft is not None else None,
        "candidate_openmath_xml": draft.openmath_xml if draft is not None else None,
        "scores": {
            "vector": request.vector_score,
            "structural": request.structural_score,
            "final": request.final_score,
        },
        "exact_equivalence": request.exact_equivalence,
        "formal_statement_source": request.formal_statement_source,
        "related_context": (
            _related_draft_context_payload(request.related_draft_context)
            if request.related_draft_context is not None
            else None
        ),
    }
    if request.related_draft_contexts:
        metadata["reranked_related_context_ids"] = [
            context.source_draft_id for context in request.related_draft_contexts
        ]
    if request.proof_flow_result is not None:
        metadata["proof_flow_result"] = request.proof_flow_result
    return metadata


def _related_draft_context_payload(context: RelatedDraftContext) -> dict[str, Any]:
    return {
        "source_draft_id": context.source_draft_id,
        "strategy_notes": list(context.strategy_notes),
        "sketch_steps": list(context.sketch_steps),
    }


def _request_context(request: ProofRequest, *, problem_id: str) -> dict[str, Any]:
    return {
        "problem_id": problem_id,
        "draft_id": request.id,
        "formal_statement": request.formal_statement,
        "retrieval": _retrieval_metadata(request),
    }


def _problem_for_statement(statement: str) -> BenchmarkProblem:
    return BenchmarkProblem(id="custom_statement", prompt=statement.strip())


def _request_for_statement(
    statement: str,
    *,
    problem_id: str | None = None,
    formal_statement: str | None = None,
    draft_catalog: DraftCatalog | None = None,
    proof_flow_retriever: ProofFlowRetriever | None = None,
) -> ProofRequest:
    normalized = statement.strip()
    formal = formal_statement.strip() if formal_statement else None
    if proof_flow_retriever is not None:
        with latency_stage("context_retrieval"):
            retrieval = proof_flow_retriever.retrieve(normalized)
        return ProofRequest(
            id=problem_id or "custom_statement",
            prompt=normalized,
            formal_statement=formal,
            query_openmath_xml=retrieval.query_openmath,
            related_draft_contexts=tuple(
                _related_draft_context(
                    item.candidate.draft,
                    exact_equivalence=(item.exact_equivalence if isinstance(item, DraftEvidence)
                                       else False),
                )
                for item in retrieval.contexts
            ),
            proof_flow_result=retrieval.as_json(),
            formal_statement_source="user" if formal is not None else None,
        )
    search_result: DraftSearchResult | None = None
    draft = None
    if draft_catalog is not None:
        search_method = getattr(draft_catalog, "search_by_statement", None)
        if callable(search_method):
            search_result = cast(
                SearchableDraftCatalog,
                draft_catalog,
            ).search_by_statement(normalized)
            draft = search_result.draft if search_result is not None else None
        else:
            draft = draft_catalog.find_by_statement(normalized)

    if draft is not None:
        exact_equivalence = (
            search_result.exact_equivalence if search_result is not None else False
        )
        formal_statement_source: FormalStatementSource | None = "user" if formal else None
        return ProofRequest(
            id=draft.id,
            prompt=normalized,
            formal_statement=formal,
            draft=draft,
            query_openmath_xml=(
                search_result.query_openmath_xml if search_result is not None else None
            ),
            vector_score=(
                search_result.vector_score if search_result is not None else None
            ),
            structural_score=(
                search_result.structural_score if search_result is not None else None
            ),
            final_score=(search_result.final_score if search_result is not None else None),
            exact_equivalence=exact_equivalence,
            related_draft_context=(
                _related_draft_context(draft) if not exact_equivalence else None
            ),
            formal_statement_source=formal_statement_source,
        )

    return ProofRequest(
        id=problem_id or "custom_statement",
        prompt=normalized,
        formal_statement=formal,
        formal_statement_source="user" if formal is not None else None,
    )


def _related_draft_context(
    draft: ProofDraft,
    *,
    exact_equivalence: bool = False,
) -> RelatedDraftContext:
    strategy_notes = tuple(
        note
        for sentence in _SENTENCE_BOUNDARY_RE.split(draft.proof_strategy)
        if (
            note := _sanitize_related_context_text(
                sentence,
                forbidden_fragments=(),
            )
        )
        is not None
    )
    sketch_steps = tuple(
        note
        for step in draft.sketch_steps
        if (
            note := _sanitize_related_context_text(
                step,
                forbidden_fragments=(),
            )
        )
        is not None
    )
    return RelatedDraftContext(
        source_draft_id=draft.id,
        strategy_notes=strategy_notes,
        sketch_steps=sketch_steps,
        exact_equivalence=exact_equivalence,
        selected_proof_method=(
            _EXACT_DRAFT_PROOF_METHODS.get(draft.id) if exact_equivalence else None
        ),
    )


def _sanitize_related_context_text(
    text: str,
    *,
    forbidden_fragments: tuple[str, ...],
) -> str | None:
    without_code = _INLINE_CODE_RE.sub("[candidate-specific detail omitted]", text)
    if _TARGET_SPECIFIC_MATH_RE.search(without_code):
        return None
    normalized = " ".join(without_code.split()).strip()
    normalized_for_comparison = normalized.casefold()
    if any(
        " ".join(fragment.split()).casefold() in normalized_for_comparison
        for fragment in forbidden_fragments
    ):
        return None
    return normalized or None
