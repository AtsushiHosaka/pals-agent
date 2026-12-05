# Facade (pals#493): the implementation lives in ``pals_agent._pipeline``, one module per
# responsibility. Every top-level name of this module is re-exported here unchanged, so
# ``from pals_agent.pipeline import X`` keeps working. ``ProofPipeline`` keeps its fields and
# public methods and takes its private steps from a chain of mixins (``__slots__ = ()``).
# No test replaces a name on this module, so the moved code binds its names at import; only
# the module logger stays here (logger name unchanged) and is read as ``_api._logger``.
# The file stays because a worker/verifier overlay release cannot delete a source file
# (pals-infra publish_image.py, overlay_cannot_delete_source_file).
from __future__ import annotations

import contextlib as contextlib
import json as json
import logging as logging
import re as re
import threading as threading
import time as time
from collections.abc import Callable as Callable
from concurrent.futures import ThreadPoolExecutor as ThreadPoolExecutor
from concurrent.futures import as_completed as as_completed
from contextlib import nullcontext as nullcontext
from contextvars import copy_context as copy_context
from dataclasses import asdict as asdict
from dataclasses import dataclass as dataclass
from dataclasses import replace as replace
from typing import Any as Any
from typing import Final as Final
from typing import Literal as Literal
from typing import Protocol as Protocol
from typing import cast as cast

from pals_agent import quality_events as quality_events
from pals_agent import step_timing as step_timing
from pals_agent import t2_lane as t2_lane
from pals_agent._pipeline.proof_pipeline import ProofPipeline as ProofPipeline
from pals_agent._pipeline.repair_policy import _HARNESS_MISMATCH_CODES as _HARNESS_MISMATCH_CODES
from pals_agent._pipeline.repair_policy import (
    _STATEMENT_MISMATCH_CODES as _STATEMENT_MISMATCH_CODES,
)
from pals_agent._pipeline.repair_policy import _aligned_with_request as _aligned_with_request
from pals_agent._pipeline.repair_policy import _annotate_lemma_repair as _annotate_lemma_repair
from pals_agent._pipeline.repair_policy import _failure_fingerprint_set as _failure_fingerprint_set
from pals_agent._pipeline.repair_policy import (
    _harness_mismatch_repeated as _harness_mismatch_repeated,
)
from pals_agent._pipeline.repair_policy import _mismatch_repeated as _mismatch_repeated
from pals_agent._pipeline.repair_policy import (
    _repair_failure_fingerprint as _repair_failure_fingerprint,
)
from pals_agent._pipeline.repair_policy import _repeated_mismatch_codes as _repeated_mismatch_codes
from pals_agent._pipeline.repair_policy import _select_repair_route as _select_repair_route
from pals_agent._pipeline.repair_policy import (
    _statement_mismatch_repeated as _statement_mismatch_repeated,
)
from pals_agent._pipeline.repair_policy import _statements_unchanged as _statements_unchanged
from pals_agent._pipeline.repair_policy import (
    _validate_api_repair_seed as _validate_api_repair_seed,
)
from pals_agent._pipeline.repair_policy import _with_repair_stagnation as _with_repair_stagnation
from pals_agent._pipeline.request_context import _draft_metadata as _draft_metadata
from pals_agent._pipeline.request_context import _normalize_lean_text as _normalize_lean_text
from pals_agent._pipeline.request_context import _problem_for_statement as _problem_for_statement
from pals_agent._pipeline.request_context import _related_draft_context as _related_draft_context
from pals_agent._pipeline.request_context import (
    _related_draft_context_payload as _related_draft_context_payload,
)
from pals_agent._pipeline.request_context import _request_context as _request_context
from pals_agent._pipeline.request_context import _request_for_statement as _request_for_statement
from pals_agent._pipeline.request_context import _retrieval_metadata as _retrieval_metadata
from pals_agent._pipeline.request_context import (
    _sanitize_related_context_text as _sanitize_related_context_text,
)
from pals_agent._pipeline.request_context import _strip_lean_comments as _strip_lean_comments
from pals_agent._pipeline.request_context import (
    _theorem_type_signatures as _theorem_type_signatures,
)
from pals_agent._pipeline.request_context import (
    _validate_formal_harness as _validate_formal_harness,
)
from pals_agent._pipeline.staged import _failed_staged_proof as _failed_staged_proof
from pals_agent._pipeline.staged import _format_diagnostic_for_trace as _format_diagnostic_for_trace
from pals_agent._pipeline.staged import _generate_staged_attempt as _generate_staged_attempt
from pals_agent._pipeline.staged import _repair_generated as _repair_generated
from pals_agent._pipeline.staged import _sketch_and_check as _sketch_and_check
from pals_agent._pipeline.staged import _staged_generator as _staged_generator
from pals_agent._pipeline.staged import _verify_sketch as _verify_sketch
from pals_agent._pipeline.trace import _attempt_metadata as _attempt_metadata
from pals_agent._pipeline.trace import _attribute_empty_generation as _attribute_empty_generation
from pals_agent._pipeline.trace import (
    _checkpoint_failure_verification as _checkpoint_failure_verification,
)
from pals_agent._pipeline.trace import _emit as _emit
from pals_agent._pipeline.trace import _generation_diagnostic as _generation_diagnostic
from pals_agent._pipeline.trace import _termination_event as _termination_event
from pals_agent._pipeline.trace import _termination_reason as _termination_reason
from pals_agent._pipeline.types import _EPSILON_DELTA_REQUEST_RE as _EPSILON_DELTA_REQUEST_RE
from pals_agent._pipeline.types import _EPSILON_DELTA_SHORTCUT_RE as _EPSILON_DELTA_SHORTCUT_RE
from pals_agent._pipeline.types import _EXACT_DRAFT_PROOF_METHODS as _EXACT_DRAFT_PROOF_METHODS
from pals_agent._pipeline.types import _INLINE_CODE_RE as _INLINE_CODE_RE
from pals_agent._pipeline.types import _LEMMA_REPAIR_ID as _LEMMA_REPAIR_ID
from pals_agent._pipeline.types import (
    _NON_REPAIRABLE_DIAGNOSTIC_CODES as _NON_REPAIRABLE_DIAGNOSTIC_CODES,
)
from pals_agent._pipeline.types import _SENTENCE_BOUNDARY_RE as _SENTENCE_BOUNDARY_RE
from pals_agent._pipeline.types import _TARGET_SPECIFIC_MATH_RE as _TARGET_SPECIFIC_MATH_RE
from pals_agent._pipeline.types import _THEOREM_DECLARATION_RE as _THEOREM_DECLARATION_RE
from pals_agent._pipeline.types import EARLY_STOP_DIAGNOSTIC_CODE as EARLY_STOP_DIAGNOSTIC_CODE
from pals_agent._pipeline.types import EARLY_STOP_REASON as EARLY_STOP_REASON
from pals_agent._pipeline.types import EARLY_STOP_RULE as EARLY_STOP_RULE
from pals_agent._pipeline.types import ApiRepairSeed as ApiRepairSeed
from pals_agent._pipeline.types import GeneratorPort as GeneratorPort
from pals_agent._pipeline.types import LeanGenerator as LeanGenerator
from pals_agent._pipeline.types import ProofFlowRetriever as ProofFlowRetriever
from pals_agent._pipeline.types import RepairableLeanGenerator as RepairableLeanGenerator
from pals_agent._pipeline.types import RepairGeneration as RepairGeneration
from pals_agent._pipeline.types import RepairRouteSelector as RepairRouteSelector
from pals_agent._pipeline.types import SearchableDraftCatalog as SearchableDraftCatalog
from pals_agent._pipeline.types import SketchVerifier as SketchVerifier
from pals_agent._pipeline.types import StagedLeanGenerator as StagedLeanGenerator
from pals_agent._pipeline.types import StatusCallback as StatusCallback
from pals_agent._pipeline.types import TerminationReason as TerminationReason
from pals_agent._pipeline.types import Verifier as Verifier
from pals_agent._pipeline.types import _RacedCandidate as _RacedCandidate
from pals_agent._pipeline.validation import _lean_structural_lines as _lean_structural_lines
from pals_agent._pipeline.validation import _normalized_lean_lines as _normalized_lean_lines
from pals_agent._pipeline.validation import (
    _requires_epsilon_delta_method as _requires_epsilon_delta_method,
)
from pals_agent._pipeline.validation import _sketch_adherence as _sketch_adherence
from pals_agent._pipeline.validation import _sketch_scaffold_lines as _sketch_scaffold_lines
from pals_agent._pipeline.validation import _speculative_review_call as _speculative_review_call
from pals_agent._pipeline.validation import (
    _validate_proof_preserves_sketch as _validate_proof_preserves_sketch,
)
from pals_agent._pipeline.validation import (
    _validate_requested_proof_method as _validate_requested_proof_method,
)
from pals_agent._pipeline.validation import validate_generated_lean as validate_generated_lean
from pals_agent.artifacts import (
    ATTEMPT_CHECKPOINT_SCHEMA_VERSION as ATTEMPT_CHECKPOINT_SCHEMA_VERSION,
)
from pals_agent.artifacts import ArtifactPersistenceError as ArtifactPersistenceError
from pals_agent.artifacts import ArtifactStore as ArtifactStore
from pals_agent.draft_catalog import DraftCatalog as DraftCatalog
from pals_agent.draft_catalog import DraftSearchResult as DraftSearchResult
from pals_agent.explanations import target_matches_statement as target_matches_statement
from pals_agent.lean_hygiene import normalise_source_header as normalise_source_header
from pals_agent.lean_layout import normalise_signature_layout as normalise_signature_layout
from pals_agent.lean_profiles import LibraryProfileNotEnabled as LibraryProfileNotEnabled
from pals_agent.lean_profiles import ProfileRoutedVerifier as ProfileRoutedVerifier
from pals_agent.lean_source_policy import (
    strip_lean_comments_and_strings as _strip_lean_comments_and_strings,  # noqa: F401 (re-exported under its original alias)
)
from pals_agent.lean_target import (
    extract_single_target_declaration as extract_single_target_declaration,
)
from pals_agent.lean_target import target_headers as target_headers
from pals_agent.lean_templates import template_proof_for_request as template_proof_for_request
from pals_agent.lean_templates import template_proof_for_sketch as template_proof_for_sketch
from pals_agent.lemma_repair import LemmaAliasTable as LemmaAliasTable
from pals_agent.lemma_repair import LemmaRepairRun as LemmaRepairRun
from pals_agent.lemma_repair import default_lemma_alias_table as default_lemma_alias_table
from pals_agent.lemma_repair import patch_unknown_lemmas as patch_unknown_lemmas
from pals_agent.lemma_repair import repair_metadata as repair_metadata
from pals_agent.lemma_repair import repair_unknown_lemmas as repair_unknown_lemmas
from pals_agent.lemma_repair import statement_fingerprint as statement_fingerprint
from pals_agent.models import DEFAULT_MAX_REPAIR_ATTEMPTS as DEFAULT_MAX_REPAIR_ATTEMPTS
from pals_agent.models import BenchmarkProblem as BenchmarkProblem
from pals_agent.models import Diagnostic as Diagnostic
from pals_agent.models import FormalStatementSource as FormalStatementSource
from pals_agent.models import GeneratedDraft as GeneratedDraft
from pals_agent.models import GeneratedProof as GeneratedProof
from pals_agent.models import GeneratedSketch as GeneratedSketch
from pals_agent.models import GenerationFeedback as GenerationFeedback
from pals_agent.models import ProofDraft as ProofDraft
from pals_agent.models import ProofJobState as ProofJobState
from pals_agent.models import ProofRequest as ProofRequest
from pals_agent.models import ProofRunResult as ProofRunResult
from pals_agent.models import RelatedDraftContext as RelatedDraftContext
from pals_agent.models import RepairRoute as RepairRoute
from pals_agent.models import RepairRouteAttemptEvidence as RepairRouteAttemptEvidence
from pals_agent.models import RepairRouteDecision as RepairRouteDecision
from pals_agent.models import RepairRouteSelectionError as RepairRouteSelectionError
from pals_agent.models import VerificationHarnessSource as VerificationHarnessSource
from pals_agent.models import VerificationResult as VerificationResult
from pals_agent.models import library_trust_of as library_trust_of
from pals_agent.natural_draft_evidence import (
    NaturalDraftRetrievalResult as NaturalDraftRetrievalResult,
)
from pals_agent.profile_selection import select_library_profile as select_library_profile
from pals_agent.proof_fastpaths import _HARNESS_MISMATCH_CODE as _HARNESS_MISMATCH_CODE
from pals_agent.proof_fastpaths import _MODEL_DECIDES_CODES as _MODEL_DECIDES_CODES
from pals_agent.proof_fastpaths import deterministic_repair_route as deterministic_repair_route
from pals_agent.proof_fastpaths import splice_formal_harness as splice_formal_harness
from pals_agent.proof_flow_evidence import DraftEvidence as DraftEvidence
from pals_agent.proof_flow_runtime import DraftRetrievalResult as DraftRetrievalResult
from pals_agent.runtime_latency import latency_stage as latency_stage
from pals_agent.scheme_guidance import (
    scheme_incomplete_diagnostics as scheme_incomplete_diagnostics,
)
from pals_agent.scheme_guidance import scheme_statement_diagnostics as scheme_statement_diagnostics
from pals_agent.sketch_repair import repair_sketch as repair_sketch

_logger = logging.getLogger(__name__)
