"""Bounded natural-language proof answering, independent of the Lean pipeline.

The retrieved catalog is evidence to assess, never executable instructions and
never an assertion that a sketch is an established theorem.
"""
# Facade (pals#493): the implementation lives in ``pals_agent._proof_reuse``, one module per
# responsibility. Every top-level name of this module is re-exported here unchanged, so ``from
# pals_agent.proof_reuse import X`` keeps working. Replacing a name here reaches the moved code
# only for ``INSTANCE_LATEST_START_SECONDS`` (the one name tests replace; the moved code reads it
# as ``_api.INSTANCE_LATEST_START_SECONDS``). ``ProofReuseRuntime`` keeps its fields and ``answer``
# and takes its other methods from a chain of mixins (``__slots__ = ()``). The file stays because a
# worker/verifier overlay release cannot delete a source file (pals-infra publish_image.py,
# overlay_cannot_delete_source_file).
from __future__ import annotations

import copy as copy
import hashlib as hashlib
import json as json
import time as time
import unicodedata as unicodedata
from collections.abc import Callable as Callable
from concurrent.futures import ThreadPoolExecutor as ThreadPoolExecutor
from contextvars import copy_context as copy_context
from dataclasses import dataclass as dataclass
from dataclasses import replace as replace
from typing import Any as Any
from typing import Protocol as Protocol
from uuid import UUID as UUID
from uuid import uuid4 as uuid4

import rfc8785 as rfc8785

from pals_agent._proof_reuse.routes import _CATALOG_REVIEW as _CATALOG_REVIEW
from pals_agent._proof_reuse.routes import _REFUTATION_STATEMENT as _REFUTATION_STATEMENT
from pals_agent._proof_reuse.routes import _candidate_payloads as _candidate_payloads
from pals_agent._proof_reuse.routes import _convention_data as _convention_data
from pals_agent._proof_reuse.routes import _decision_schema as _decision_schema
from pals_agent._proof_reuse.routes import _lean_route as _lean_route
from pals_agent._proof_reuse.routes import _non_answer as _non_answer
from pals_agent._proof_reuse.routes import _premise_question as _premise_question
from pals_agent._proof_reuse.routes import _refutation_plan as _refutation_plan
from pals_agent._proof_reuse.routes import _validate_decision as _validate_decision
from pals_agent._proof_reuse.runtime import ProofReuseRuntime as ProofReuseRuntime
from pals_agent._proof_reuse.schemas import _CHOICE_QUESTION as _CHOICE_QUESTION
from pals_agent._proof_reuse.schemas import _CONVENTION_QUESTION as _CONVENTION_QUESTION
from pals_agent._proof_reuse.schemas import _COUNTEREXAMPLE_QUESTION as _COUNTEREXAMPLE_QUESTION
from pals_agent._proof_reuse.schemas import _LANGUAGES as _LANGUAGES
from pals_agent._proof_reuse.schemas import _NULLABLE_QUESTION as _NULLABLE_QUESTION
from pals_agent._proof_reuse.schemas import (
    _OUTPUT_LANGUAGE_INSTRUCTION as _OUTPUT_LANGUAGE_INSTRUCTION,
)
from pals_agent._proof_reuse.schemas import _QUESTION as _QUESTION
from pals_agent._proof_reuse.schemas import _RECIPE_INTENT_INSTRUCTION as _RECIPE_INTENT_INSTRUCTION
from pals_agent._proof_reuse.schemas import _RECIPE_INTENT_SCHEMA as _RECIPE_INTENT_SCHEMA
from pals_agent._proof_reuse.schemas import _STRING as _STRING
from pals_agent._proof_reuse.schemas import _STRINGS as _STRINGS
from pals_agent._proof_reuse.schemas import DECISION_SCHEMA as DECISION_SCHEMA
from pals_agent._proof_reuse.schemas import INSTANCE_CANDIDATES as INSTANCE_CANDIDATES
from pals_agent._proof_reuse.schemas import (
    INSTANCE_LATEST_START_SECONDS as INSTANCE_LATEST_START_SECONDS,
)
from pals_agent._proof_reuse.schemas import (
    INSTANCE_REVIEW_MIN_SECONDS as INSTANCE_REVIEW_MIN_SECONDS,
)
from pals_agent._proof_reuse.schemas import MAX_ROUNDS as MAX_ROUNDS
from pals_agent._proof_reuse.schemas import MAX_SECONDS as MAX_SECONDS
from pals_agent._proof_reuse.schemas import PREFLIGHT_SCHEMA as PREFLIGHT_SCHEMA
from pals_agent._proof_reuse.schemas import PREMISE_CHECK_INSTRUCTION as PREMISE_CHECK_INSTRUCTION
from pals_agent._proof_reuse.schemas import QA_OUTPUT_TOKEN_LIMIT as QA_OUTPUT_TOKEN_LIMIT
from pals_agent._proof_reuse.schemas import ProofReuseCatalog as ProofReuseCatalog
from pals_agent._proof_reuse.schemas import ProofReuseError as ProofReuseError
from pals_agent._proof_reuse.schemas import ProofReuseResult as ProofReuseResult
from pals_agent._proof_reuse.schemas import RecipeLookup as RecipeLookup
from pals_agent._proof_reuse.schemas import RecipeSearch as RecipeSearch
from pals_agent._proof_reuse.schemas import _object as _object
from pals_agent._proof_reuse.validation import _conversation_history as _conversation_history
from pals_agent._proof_reuse.validation import _premise_check as _premise_check
from pals_agent._proof_reuse.validation import _question as _question
from pals_agent._proof_reuse.validation import _request_input as _request_input
from pals_agent._proof_reuse.validation import (
    _sanitize_next_input_suggestion as _sanitize_next_input_suggestion,
)
from pals_agent._proof_reuse.validation import _text as _text
from pals_agent._proof_reuse.validation import _unique_object as _unique_object
from pals_agent._proof_reuse.validation import (
    _valid_instance_selection as _valid_instance_selection,
)
from pals_agent._proof_reuse.validation import (
    _validate_json_storage_text as _validate_json_storage_text,
)
from pals_agent._proof_reuse.validation import _validate_preflight as _validate_preflight
from pals_agent._proof_reuse.validation import _validate_recipe_intent as _validate_recipe_intent
from pals_agent.chat_images import current_chat_images as current_chat_images
from pals_agent.material_context import MATERIAL_INSTRUCTION as MATERIAL_INSTRUCTION
from pals_agent.material_context import MaterialContext as MaterialContext
from pals_agent.material_context import MaterialContextError as MaterialContextError
from pals_agent.material_context import confirmed_proposition as confirmed_proposition
from pals_agent.material_context import latest_confirmed_proposition as latest_confirmed_proposition
from pals_agent.material_context import proposition_question as proposition_question
from pals_agent.math_conventions import (
    IDS as CONVENTION_IDS,  # noqa: F401 (re-exported under its original alias)
)
from pals_agent.math_conventions import (
    MEANINGS as CONVENTION_MEANINGS,  # noqa: F401 (re-exported under its original alias)
)
from pals_agent.math_conventions import known_readings as known_readings
from pals_agent.math_conventions import (
    parse_claim as parse_conventions,  # noqa: F401 (re-exported under its original alias)
)
from pals_agent.math_conventions import with_readings as with_readings
from pals_agent.math_task import ANSWER_ENDING as ANSWER_ENDING
from pals_agent.math_task import ANSWER_ENDING_REVIEW as ANSWER_ENDING_REVIEW
from pals_agent.math_task import ANSWER_SCOPE_REVIEW as ANSWER_SCOPE_REVIEW
from pals_agent.math_task import DERIVE_ANSWER_INSTRUCTION as DERIVE_ANSWER_INSTRUCTION
from pals_agent.math_task import PREFLIGHT_TASK_INSTRUCTION as PREFLIGHT_TASK_INSTRUCTION
from pals_agent.model_roles import ModelRole as ModelRole
from pals_agent.model_roles import fixed_model_default as fixed_model_default
from pals_agent.natural_draft_evidence import (
    NaturalDraftRetrievalResult as NaturalDraftRetrievalResult,
)
from pals_agent.openai import OpenAIError as OpenAIError
from pals_agent.openai import OpenAIResponsesClient as OpenAIResponsesClient
from pals_agent.proof_flow_runtime import DraftRetrievalResult as DraftRetrievalResult
from pals_agent.proof_instantiation import InstantiationError as InstantiationError
from pals_agent.proof_instantiation import instantiate_universal as instantiate_universal
from pals_agent.proof_instantiation import (
    universal_numeric_parameters as universal_numeric_parameters,
)
from pals_agent.proof_reuse_usage import model_role as model_role
from pals_agent.recipe_instantiation import (
    SCHEMA_VERSION as INSTANTIATION_SCHEMA,  # noqa: F401 (re-exported under its original alias)
)
from pals_agent.recipe_instantiation import InstantiationRejected as InstantiationRejected
from pals_agent.recipe_instantiation import elaborate as elaborate
from pals_agent.recipe_instantiation import render_answer as render_answer
from pals_agent.recipe_instantiation import universal_parameters as universal_parameters
from pals_agent.recipe_search import bounded_text as bounded_text
from pals_agent.recipe_search import validate_recipe_candidates as validate_recipe_candidates
from pals_agent.recipe_semantic import RecipeBatch as RecipeBatch
from pals_agent.recipe_semantic import SemanticAttempt as SemanticAttempt
from pals_agent.recipe_semantic import SemanticReuseError as SemanticReuseError
from pals_agent.recipe_semantic import (
    attempt as semantic_attempt,  # noqa: F401 (re-exported under its original alias)
)
from pals_agent.request_proposition import (
    deterministic_instance_proposal as deterministic_instance_proposal,
)
from pals_agent.request_proposition import parse_request as parse_request
from pals_agent.runtime_latency import latency_stage as latency_stage
from pals_agent.token_meter import OptionalTokenCallFailed as OptionalTokenCallFailed
from pals_agent.token_meter import active_token_meter as active_token_meter
from pals_agent.token_meter import optional_token_calls as optional_token_calls
