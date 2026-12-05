# Facade (pals#493): the implementation lives in ``pals_agent._explanations``, one module per
# responsibility. Every top-level name of this module is re-exported here unchanged, so
# ``from pals_agent.explanations import X`` keeps working. Replacing a name here reaches the
# moved code only for ``_parse_json_object`` (the one name tests replace; the moved code reads
# it as ``_api._parse_json_object``); route any other name the same way before patching it.
# The file stays because a worker/verifier overlay release cannot delete a source file
# (pals-infra publish_image.py, overlay_cannot_delete_source_file).
from __future__ import annotations

import json as json
import math as math
import os as os
import re as re
import time as time
import unicodedata as unicodedata
import uuid as uuid
from collections.abc import Callable as Callable
from concurrent.futures import ThreadPoolExecutor as ThreadPoolExecutor
from contextvars import copy_context as copy_context
from dataclasses import asdict as asdict
from dataclasses import dataclass as dataclass
from typing import Any as Any
from typing import Literal as Literal
from typing import Protocol as Protocol

from pals_agent._explanations.claim_headers import _claim_header_prompt as _claim_header_prompt
from pals_agent._explanations.claim_headers import _local_claim_headers as _local_claim_headers
from pals_agent._explanations.claim_headers import (
    _require_local_claim_headers as _require_local_claim_headers,
)
from pals_agent._explanations.explainer import LeanProofExplainer as LeanProofExplainer
from pals_agent._explanations.explainer import _optional_figure as _optional_figure
from pals_agent._explanations.explainer import (
    _validation_failure_reason as _validation_failure_reason,
)
from pals_agent._explanations.explainer import (
    proof_explanation_from_api as proof_explanation_from_api,
)
from pals_agent._explanations.instructions import _AND_IDS as _AND_IDS
from pals_agent._explanations.instructions import (
    _BARE_LATEX_JSON_BACKSLASH_PATTERN as _BARE_LATEX_JSON_BACKSLASH_PATTERN,
)
from pals_agent._explanations.instructions import (
    _CHECKLIST_RESPONSE_FORMAT as _CHECKLIST_RESPONSE_FORMAT,
)
from pals_agent._explanations.instructions import (
    _CLAIM_HEADER_INSTRUCTION as _CLAIM_HEADER_INSTRUCTION,
)
from pals_agent._explanations.instructions import (
    _COVER_ALL_LINES_INSTRUCTION as _COVER_ALL_LINES_INSTRUCTION,
)
from pals_agent._explanations.instructions import (
    _EPSILON_DELTA_CHECK_DEFINITIONS as _EPSILON_DELTA_CHECK_DEFINITIONS,
)
from pals_agent._explanations.instructions import _EPSILON_DELTA_ELEMENTS as _EPSILON_DELTA_ELEMENTS
from pals_agent._explanations.instructions import (
    _EPSILON_DELTA_REVIEW_REQUIREMENT as _EPSILON_DELTA_REVIEW_REQUIREMENT,
)
from pals_agent._explanations.instructions import (
    _EPSILON_DELTA_WRITER_ELEMENTS as _EPSILON_DELTA_WRITER_ELEMENTS,
)
from pals_agent._explanations.instructions import _EVIDENT_FACTS as _EVIDENT_FACTS
from pals_agent._explanations.instructions import _EXCERPT_MEMBER_PATTERN as _EXCERPT_MEMBER_PATTERN
from pals_agent._explanations.instructions import _LATIN_ABBREVIATIONS as _LATIN_ABBREVIATIONS
from pals_agent._explanations.instructions import (
    _LEAN_QUALIFIED_IDENTIFIER_PATTERN as _LEAN_QUALIFIED_IDENTIFIER_PATTERN,
)
from pals_agent._explanations.instructions import (
    _LEAN_SOURCE_TERM_PATTERN as _LEAN_SOURCE_TERM_PATTERN,
)
from pals_agent._explanations.instructions import _LEGACY_RESPONSE_FORMAT as _LEGACY_RESPONSE_FORMAT
from pals_agent._explanations.instructions import (
    _NONSTANDARD_DEFINITION_INSTRUCTION as _NONSTANDARD_DEFINITION_INSTRUCTION,
)
from pals_agent._explanations.instructions import _OK_OR_WRONG_ONLY as _OK_OR_WRONG_ONLY
from pals_agent._explanations.instructions import (
    _SOURCE_CORRESPONDENCE_INSTRUCTION as _SOURCE_CORRESPONDENCE_INSTRUCTION,
)
from pals_agent._explanations.instructions import (
    _STATED_CONVENTION_INSTRUCTION as _STATED_CONVENTION_INSTRUCTION,
)
from pals_agent._explanations.instructions import EPSILON_DELTA_CHECK_IDS as EPSILON_DELTA_CHECK_IDS
from pals_agent._explanations.instructions import EPSILON_DELTA_CORE_IDS as EPSILON_DELTA_CORE_IDS
from pals_agent._explanations.instructions import (
    EXPLANATION_COVER_ALL_LINES_ENV as EXPLANATION_COVER_ALL_LINES_ENV,
)
from pals_agent._explanations.instructions import (
    _checklist_response_format as _checklist_response_format,
)
from pals_agent._explanations.instructions import _review_requirement as _review_requirement
from pals_agent._explanations.parsing import _ANY_FORMULA as _ANY_FORMULA
from pals_agent._explanations.parsing import _COMPUTATION_REQUEST as _COMPUTATION_REQUEST
from pals_agent._explanations.parsing import _EN_SHARE as _EN_SHARE
from pals_agent._explanations.parsing import _FORMULA_WITH_VALUE as _FORMULA_WITH_VALUE
from pals_agent._explanations.parsing import _JA_KANA_SHARE as _JA_KANA_SHARE
from pals_agent._explanations.parsing import _JA_SHARE as _JA_SHARE
from pals_agent._explanations.parsing import _LEAN_BRAND_PATTERN as _LEAN_BRAND_PATTERN
from pals_agent._explanations.parsing import _MATH_SPAN_PATTERN as _MATH_SPAN_PATTERN
from pals_agent._explanations.parsing import _MIN_PROSE_LETTERS as _MIN_PROSE_LETTERS
from pals_agent._explanations.parsing import _PROOF_ORDER as _PROOF_ORDER
from pals_agent._explanations.parsing import _RESULT_ORDER as _RESULT_ORDER
from pals_agent._explanations.parsing import _SNAKE_CASE_NAME_PATTERN as _SNAKE_CASE_NAME_PATTERN
from pals_agent._explanations.parsing import (
    _TACTIC_COMMAND_LINE_PATTERN as _TACTIC_COMMAND_LINE_PATTERN,
)
from pals_agent._explanations.parsing import _ZH_SHARE as _ZH_SHARE
from pals_agent._explanations.parsing import _bounded_text_value as _bounded_text_value
from pals_agent._explanations.parsing import _is_japanese_code_point as _is_japanese_code_point
from pals_agent._explanations.parsing import _is_unicode_whitespace as _is_unicode_whitespace
from pals_agent._explanations.parsing import _learner_text as _learner_text
from pals_agent._explanations.parsing import (
    _normalize_unicode_whitespace as _normalize_unicode_whitespace,
)
from pals_agent._explanations.parsing import _parse_clarification as _parse_clarification
from pals_agent._explanations.parsing import _parse_explanation as _parse_explanation
from pals_agent._explanations.parsing import _parse_json_object as _parse_json_object
from pals_agent._explanations.parsing import _parse_references as _parse_references
from pals_agent._explanations.parsing import _reference_from_mapping as _reference_from_mapping
from pals_agent._explanations.parsing import _references_overlap as _references_overlap
from pals_agent._explanations.parsing import _reject_lean_source_terms as _reject_lean_source_terms
from pals_agent._explanations.parsing import (
    _reject_repeated_final_equation as _reject_repeated_final_equation,
)
from pals_agent._explanations.parsing import (
    _reject_unsafe_learner_prose as _reject_unsafe_learner_prose,
)
from pals_agent._explanations.parsing import (
    _repair_bare_latex_backslashes as _repair_bare_latex_backslashes,
)
from pals_agent._explanations.parsing import _require_output_language as _require_output_language
from pals_agent._explanations.parsing import _require_prose_language as _require_prose_language
from pals_agent._explanations.parsing import (
    _required_bounded_language_text as _required_bounded_language_text,
)
from pals_agent._explanations.parsing import _required_exact_text as _required_exact_text
from pals_agent._explanations.parsing import _required_list as _required_list
from pals_agent._explanations.parsing import _required_text as _required_text
from pals_agent._explanations.parsing import _trim_unicode_whitespace as _trim_unicode_whitespace
from pals_agent._explanations.parsing import _validated_reference as _validated_reference
from pals_agent._explanations.parsing import asks_for_explicit_result as asks_for_explicit_result
from pals_agent._explanations.parsing import asks_for_value as asks_for_value
from pals_agent._explanations.prompts import _clarification_prompt as _clarification_prompt
from pals_agent._explanations.prompts import _cover_all_lines_prompt as _cover_all_lines_prompt
from pals_agent._explanations.prompts import _explanation_prompt as _explanation_prompt
from pals_agent._explanations.review_prompts import _NO_REASON_GIVEN as _NO_REASON_GIVEN
from pals_agent._explanations.review_prompts import _checklist_rationale as _checklist_rationale
from pals_agent._explanations.review_prompts import _epsilon_delta_checks as _epsilon_delta_checks
from pals_agent._explanations.review_prompts import (
    _output_review_decision as _output_review_decision,
)
from pals_agent._explanations.review_prompts import _output_review_prompt as _output_review_prompt
from pals_agent._explanations.review_prompts import (
    _proof_semantic_review_decision as _proof_semantic_review_decision,
)
from pals_agent._explanations.review_prompts import (
    _proof_semantic_review_prompt as _proof_semantic_review_prompt,
)
from pals_agent._explanations.review_prompts import _review_approved as _review_approved
from pals_agent._explanations.reviewers import CHECKLIST_SAMPLES as CHECKLIST_SAMPLES
from pals_agent._explanations.reviewers import (
    LeanGroundedOutputReviewer as LeanGroundedOutputReviewer,
)
from pals_agent._explanations.reviewers import (
    LeanProofSemanticReviewer as LeanProofSemanticReviewer,
)
from pals_agent._explanations.reviewers import (
    ProofSemanticReviewUnavailable as ProofSemanticReviewUnavailable,
)
from pals_agent._explanations.reviewers import _combine_samples as _combine_samples
from pals_agent._explanations.reviewers import (
    single_sample_catch_all_ids as single_sample_catch_all_ids,
)
from pals_agent._explanations.support import _elapsed_ms as _elapsed_ms
from pals_agent._explanations.support import _line_reference_table as _line_reference_table
from pals_agent._explanations.support import (
    _raise_if_deadline_reached as _raise_if_deadline_reached,
)
from pals_agent._explanations.support import (
    _remaining_transport_timeout as _remaining_transport_timeout,
)
from pals_agent._explanations.support import (
    _validate_deadline_options as _validate_deadline_options,
)
from pals_agent._explanations.support import _with_review_feedback as _with_review_feedback
from pals_agent._explanations.support import target_matches_statement as target_matches_statement
from pals_agent._explanations.types import (
    ExplanationDeadlineExceeded as ExplanationDeadlineExceeded,
)
from pals_agent._explanations.types import ExplanationGenerationError as ExplanationGenerationError
from pals_agent._explanations.types import ExplanationSection as ExplanationSection
from pals_agent._explanations.types import LeanLineReference as LeanLineReference
from pals_agent._explanations.types import ProofClarification as ProofClarification
from pals_agent._explanations.types import ProofExplanation as ProofExplanation
from pals_agent._explanations.types import ProofOutputReview as ProofOutputReview
from pals_agent._explanations.types import ProofOutputReviewer as ProofOutputReviewer
from pals_agent._explanations.types import ProofOutputReviewError as ProofOutputReviewError
from pals_agent._explanations.types import ProofSemanticReview as ProofSemanticReview
from pals_agent._explanations.types import ProofSemanticReviewer as ProofSemanticReviewer
from pals_agent._explanations.types import ReviewCheck as ReviewCheck
from pals_agent._explanations.types import TextGenerationClient as TextGenerationClient
from pals_agent._explanations.x_squared import (
    _NOT_ONLY_X_SQUARED_PATTERN as _NOT_ONLY_X_SQUARED_PATTERN,
)
from pals_agent._explanations.x_squared import _OTHER_PROPERTY_PATTERN as _OTHER_PROPERTY_PATTERN
from pals_agent._explanations.x_squared import (
    _asks_about_x_squared_continuity as _asks_about_x_squared_continuity,
)
from pals_agent._explanations.x_squared import (
    _has_x_squared_epsilon_delta as _has_x_squared_epsilon_delta,
)
from pals_agent._explanations.x_squared import (
    _is_sufficient_x_squared_delta_choice as _is_sufficient_x_squared_delta_choice,
)
from pals_agent._explanations.x_squared import _is_x_squared_continuity as _is_x_squared_continuity
from pals_agent._explanations.x_squared import _names_another_property as _names_another_property
from pals_agent._explanations.x_squared import _requires_epsilon_delta as _requires_epsilon_delta
from pals_agent.figure_calls import FIGURE_INSTRUCTION as FIGURE_INSTRUCTION
from pals_agent.figure_calls import FigureCallError as FigureCallError
from pals_agent.figure_calls import labels_occur_in as labels_occur_in
from pals_agent.figure_calls import split_figure as split_figure
from pals_agent.lean_target import LeanTargetDeclaration as LeanTargetDeclaration
from pals_agent.lean_target import (
    _without_lean_comments_and_literals as _without_lean_comments_and_literals,
)
from pals_agent.lean_target import (
    extract_single_target_declaration as extract_single_target_declaration,
)
from pals_agent.lean_target import matches_x_squared_continuity as matches_x_squared_continuity
from pals_agent.lean_target import (
    targets_another_property_of_a_function as targets_another_property_of_a_function,
)
from pals_agent.math_task import ANSWER_PRESENTATION as ANSWER_PRESENTATION
from pals_agent.math_task import ANSWER_SCOPE_REVIEW as ANSWER_SCOPE_REVIEW
from pals_agent.prompt_safety import MAX_PROBLEM_CHARS as MAX_PROBLEM_CHARS
from pals_agent.prompt_safety import UNTRUSTED_NOTICE as UNTRUSTED_NOTICE
from pals_agent.prompt_safety import isolation_enabled as isolation_enabled
from pals_agent.prompt_safety import learner_text_violation as learner_text_violation
from pals_agent.prompt_safety import untrusted_block as untrusted_block
from pals_agent.request_instructions import (
    split_presentation_instructions as split_presentation_instructions,
)
