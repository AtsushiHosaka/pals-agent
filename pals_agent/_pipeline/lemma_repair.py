"""Lemma-alias repair inside an attempt and after an API compile failure.

Moved without change from ``pals_agent/pipeline.py`` (pals#493); ``pals_agent.pipeline`` re-exports
every name.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from pals_agent._pipeline.repair import _RepairMixin
from pals_agent._pipeline.repair_policy import _statements_unchanged
from pals_agent._pipeline.request_context import _request_context
from pals_agent._pipeline.trace import _emit
from pals_agent._pipeline.types import (
    _LEMMA_REPAIR_ID,
    ApiRepairSeed,
    RepairGeneration,
    StatusCallback,
    Verifier,
)
from pals_agent._pipeline.validation import validate_generated_lean
from pals_agent.lemma_repair import (
    LemmaAliasTable,
    LemmaRepairRun,
    default_lemma_alias_table,
    patch_unknown_lemmas,
    repair_unknown_lemmas,
)
from pals_agent.models import (
    Diagnostic,
    GeneratedProof,
    ProofRequest,
    RepairRouteAttemptEvidence,
    RepairRouteDecision,
    VerificationResult,
)
from pals_agent.runtime_latency import latency_stage


class _LemmaRepairMixin(_RepairMixin):
    """Lemma-alias repair of ``ProofPipeline``."""

    __slots__ = ()

    def _lemma_alias_table(self) -> LemmaAliasTable:
        return self.lemma_alias_table or default_lemma_alias_table()

    def _lemma_repair_in_attempt(
        self,
        *,
        request: ProofRequest,
        lean_code: str,
        verification: VerificationResult,
        verification_harness: str | None,
        verifier: Verifier,
        problem_id: str,
        attempt: int,
        diagnostics: list[Diagnostic],
        on_status: StatusCallback | None,
    ) -> LemmaRepairRun | None:
        """Patch known wrong lemma names inside the attempt that just failed to compile.

        A patched source goes through the same preflight and the same verifier as a model-written
        one. It stays within this attempt, so it neither costs a repair nor a new checkpoint.
        """

        def verify(patched: str) -> VerificationResult:
            with latency_stage("lean_compile_local"):
                return verifier.verify(patched)

        def announce(patch: Any) -> None:
            _emit(
                on_status,
                "compiling",
                diagnostics,
                None,
                patch.lean_code,
                {
                    **_request_context(request, problem_id=problem_id),
                    "attempt": attempt,
                    "deterministic_lemma_repair": [
                        {"reported": reported, "replacement": replacement}
                        for reported, replacement in patch.replacements
                    ],
                },
            )

        return repair_unknown_lemmas(
            lean_code,
            verification,
            verify=verify,
            table=self._lemma_alias_table(),
            accept=lambda patched: not validate_generated_lean(
                request, patched, verification_harness=verification_harness
            ),
            same_statement=_statements_unchanged,
            on_round=announce,
        )

    def _lemma_repair_after_api_failure(
        self,
        *,
        request: ProofRequest,
        seed: ApiRepairSeed,
        verification_harness: str | None,
        problem_id: str,
        cumulative_diagnostics: list[Diagnostic],
        attempt_evidence: dict[str, Any],
        on_status: StatusCallback | None,
    ) -> tuple[RepairGeneration, dict[str, Any]] | None:
        """Replace the model repair after an API compile failure by a deterministic patch.

        The API compiles, so the patched source is a new candidate: it takes the next attempt
        number, which the API requires to equal repairs_used + 1, so the API's own budget count
        includes it even though no model runs. One repair slot is always kept for the model.
        """
        if not self.lemma_alias_repair or seed.repairs_used + 1 >= self.max_repair_attempts:
            return None
        patch = patch_unknown_lemmas(
            seed.generated.lean_code,
            seed.verification.diagnostics,
            self._lemma_alias_table(),
            same_statement=_statements_unchanged,
        )
        if patch is None or validate_generated_lean(
            request, patch.lean_code, verification_harness=verification_harness
        ):
            return None
        generated = GeneratedProof(
            lean_code=patch.lean_code,
            model=_LEMMA_REPAIR_ID,
            raw_model_output=f"[deterministic] {_LEMMA_REPAIR_ID}",
            draft=seed.generated.draft,
            sketch=seed.generated.sketch,
            provider="pals-deterministic",
        )
        generated = self._layout(generated, request)
        route = RepairRouteDecision(
            route="prove",
            rationale="Deterministic substitution of a known wrong Mathlib lemma name.",
            raw_model_output="",
            model=_LEMMA_REPAIR_ID,
            provider="pals-deterministic",
            selector_attempts=(
                RepairRouteAttemptEvidence(
                    attempt=1, outcome="selected", diagnostic_code=None, route="prove"
                ),
            ),
        )
        note = {
            "replacements": [
                {"reported": reported, "replacement": replacement}
                for reported, replacement in patch.replacements
            ],
            "rounds": 1,
            "verified": None,
            "original_lean_code": seed.generated.lean_code,
        }
        context = {
            **_request_context(request, problem_id=problem_id),
            "deterministic_lemma_repair": note["replacements"],
            "max_repair_attempts": self.max_repair_attempts,
        }
        _emit(
            on_status,
            "repairing",
            cumulative_diagnostics,
            None,
            seed.generated.lean_code,
            {
                **context,
                "failed_attempt": seed.attempt,
                "repair_attempt": seed.repairs_used + 1,
                "repair_route": route.route,
                "repair_route_rationale": route.rationale,
                "repair_route_model": route.model,
                "repair_route_provider": route.provider,
                "selector_attempts": [asdict(item) for item in route.selector_attempts],
                "attempt_evidence": attempt_evidence,
                "feedback_diagnostics": [
                    diagnostic.to_api() for diagnostic in seed.verification.diagnostics
                ],
            },
        )
        _emit(
            on_status,
            "proving",
            cumulative_diagnostics,
            None,
            None,
            {
                **context,
                "attempt": seed.attempt + 1,
                "repair_attempt": seed.repairs_used + 1,
                "dsp_stage": "prove",
            },
        )
        return RepairGeneration(generated=generated, route_decision=route), note
