"""Field declarations of ``ProofPipeline`` for the type checker of its mixins.

Declarations only (pals#493): under ``TYPE_CHECKING`` they give the mixins the field types; at run
time the class is empty.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pals_agent._pipeline.types import GeneratorPort, ProofFlowRetriever, Verifier
from pals_agent.artifacts import ArtifactStore
from pals_agent.draft_catalog import DraftCatalog
from pals_agent.lean_profiles import ProfileRoutedVerifier
from pals_agent.lemma_repair import LemmaAliasTable


class _ProofPipelineFields:
    """The fields of ``ProofPipeline``, declared for the type checker only."""

    __slots__ = ()

    if TYPE_CHECKING:
        generator: GeneratorPort
        verifier: Verifier | None
        artifact_store: ArtifactStore
        draft_catalog: DraftCatalog | None
        proof_flow_retriever: ProofFlowRetriever | None
        max_repair_attempts: int
        verification_mode: Literal["local", "api_reconcile"]
        natural_draft_retriever: ProofFlowRetriever | None
        request_linked_typed_retriever: ProofFlowRetriever | None
        profile_verifiers: ProfileRoutedVerifier | None
        route_library_profile: bool
        harness_splice: bool
        deterministic_repair_route: bool
        sketch_failure_proceeds_to_prove: bool
        sketch_mechanical_repair: bool
        sketch_parallel: int
        stop_on_repeated_harness_mismatch: bool
        stop_on_repeated_statement_mismatch: bool
        observe_repeated_statement_mismatch: bool
        repeated_mismatch_window: int
        deterministic_templates: bool
        signature_layout_normalisation: bool
        template_skips_retrieval: bool
        lemma_alias_repair: bool
        lemma_alias_table: LemmaAliasTable | None
        explainer: Any
        explanation_language: str
        reviewer: Any
        accounting_wait_seconds: float
        fast_first_attempt: Any
