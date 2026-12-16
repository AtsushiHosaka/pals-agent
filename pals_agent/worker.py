# Facade (pals#493): the implementation lives in ``pals_agent._worker``, one module per
# responsibility. Every top-level name of this module is re-exported here unchanged, so
# ``from pals_agent.worker import X`` keeps working. Replacing a name here reaches the moved code
# only for the names tests replace (``_has_pending_api_candidate``, ``linked_chat_scope``,
# ``parse_sqs_agent_message``, ``report_latency``, ``worker_queue_url``) and the logger: the moved
# code reads them as ``_api.<name>``. ``SqsProofWorker`` stays here with its fields, ``run_once``
# (pals-infra reads this file's text) and the state dispatch ``_process_proof_job``; the fetch,
# review, generate and finalize stages are ``_worker/*_stage.py`` and its other methods come from
# the same chain of mixins (``__slots__ = ()``). The file stays because a worker/verifier overlay
# release cannot delete a source file (pals-infra publish_image.py,
# overlay_cannot_delete_source_file).
from __future__ import annotations

import hashlib as hashlib
import json as json
import logging as logging
import math as math
import re as re
import time as time
import traceback as traceback
import uuid as uuid
from collections.abc import Callable as Callable
from collections.abc import Iterator as Iterator
from contextlib import ExitStack as ExitStack
from contextlib import contextmanager as contextmanager
from contextlib import suppress as suppress
from contextvars import ContextVar as ContextVar
from dataclasses import dataclass as dataclass
from dataclasses import replace as replace
from datetime import datetime as datetime
from pathlib import Path as Path
from typing import Any as Any
from typing import Final as Final
from typing import Literal as Literal
from typing import Protocol as Protocol
from typing import cast as cast

import boto3 as boto3  # type: ignore[import-untyped]
import rfc8785 as rfc8785
from botocore.exceptions import BotoCoreError as BotoCoreError  # type: ignore[import-untyped]
from botocore.exceptions import ClientError as ClientError

from pals_agent import quality_events as quality_events
from pals_agent import step_timing as step_timing
from pals_agent import t2_lane as t2_lane
from pals_agent._worker.candidates import _candidate_poll_delay as _candidate_poll_delay
from pals_agent._worker.candidates import (
    _compile_settlement_in_flight as _compile_settlement_in_flight,
)
from pals_agent._worker.candidates import _has_api_compile_failure as _has_api_compile_failure
from pals_agent._worker.candidates import _has_pending_api_candidate as _has_pending_api_candidate
from pals_agent._worker.candidates import (
    _recipe_semantic_review_evidence as _recipe_semantic_review_evidence,
)
from pals_agent._worker.candidates import _repair_seed_fields_absent as _repair_seed_fields_absent
from pals_agent._worker.candidates import _semantic_review_evidence as _semantic_review_evidence
from pals_agent._worker.candidates import (
    _semantic_review_terminal_response as _semantic_review_terminal_response,
)
from pals_agent._worker.candidates import (
    _semantic_review_unavailable_payload as _semantic_review_unavailable_payload,
)
from pals_agent._worker.claim_validation import _claim_expected_states as _claim_expected_states
from pals_agent._worker.claim_validation import _validate_claim_resource as _validate_claim_resource
from pals_agent._worker.claim_validation import (
    _validate_clarification_content as _validate_clarification_content,
)
from pals_agent._worker.claim_validation import (
    _validate_explanation_content as _validate_explanation_content,
)
from pals_agent._worker.claim_validation import (
    _validate_proof_job_claim_resource as _validate_proof_job_claim_resource,
)
from pals_agent._worker.claim_validation import _validate_references as _validate_references
from pals_agent._worker.claim_validation import (
    _validate_worker_diagnostics as _validate_worker_diagnostics,
)
from pals_agent._worker.constants import (
    _CANDIDATE_RECONCILIATION_POLL_SCHEDULE as _CANDIDATE_RECONCILIATION_POLL_SCHEDULE,
)
from pals_agent._worker.constants import (
    _CANDIDATE_RECONCILIATION_POLL_SECONDS as _CANDIDATE_RECONCILIATION_POLL_SECONDS,
)
from pals_agent._worker.constants import (
    _CANDIDATE_RECONCILIATION_REFRESH_SECONDS as _CANDIDATE_RECONCILIATION_REFRESH_SECONDS,
)
from pals_agent._worker.constants import (
    _CANDIDATE_RECONCILIATION_TIMEOUT_SECONDS as _CANDIDATE_RECONCILIATION_TIMEOUT_SECONDS,
)
from pals_agent._worker.constants import (
    _CANDIDATE_RECONCILIATION_VISIBILITY_SECONDS as _CANDIDATE_RECONCILIATION_VISIBILITY_SECONDS,
)
from pals_agent._worker.constants import (
    _CLAIM_5XX_RETRY_MAX_RECEIVE_COUNT as _CLAIM_5XX_RETRY_MAX_RECEIVE_COUNT,
)
from pals_agent._worker.constants import (
    _CLAIM_5XX_RETRY_VISIBILITY_SECONDS as _CLAIM_5XX_RETRY_VISIBILITY_SECONDS,
)
from pals_agent._worker.constants import _CLAIM_STATUSES as _CLAIM_STATUSES
from pals_agent._worker.constants import (
    _CLARIFICATION_DISPATCH_SCHEMA_VERSION as _CLARIFICATION_DISPATCH_SCHEMA_VERSION,
)
from pals_agent._worker.constants import _DELIVERY_RECEIVE_COUNT as _DELIVERY_RECEIVE_COUNT
from pals_agent._worker.constants import _LEARNER_FAILURE_MESSAGES as _LEARNER_FAILURE_MESSAGES
from pals_agent._worker.constants import (
    _MAX_EXPLANATION_MODEL_CALLS as _MAX_EXPLANATION_MODEL_CALLS,
)
from pals_agent._worker.constants import _MODEL_ARTIFACT_URI_RE as _MODEL_ARTIFACT_URI_RE
from pals_agent._worker.constants import (
    _NO_PROGRESS_TERMINALIZABLE_STATES as _NO_PROGRESS_TERMINALIZABLE_STATES,
)
from pals_agent._worker.constants import (
    _NO_PROGRESS_TERMINALIZE_RECEIVE_COUNT as _NO_PROGRESS_TERMINALIZE_RECEIVE_COUNT,
)
from pals_agent._worker.constants import (
    _NON_VERIFIED_TERMINAL_STATES as _NON_VERIFIED_TERMINAL_STATES,
)
from pals_agent._worker.constants import _OPENMATH_ROLE_MODEL as _OPENMATH_ROLE_MODEL
from pals_agent._worker.constants import _OUTPUT_LANGUAGES as _OUTPUT_LANGUAGES
from pals_agent._worker.constants import (
    _OUTPUT_REVIEW_SCHEMA_VERSION as _OUTPUT_REVIEW_SCHEMA_VERSION,
)
from pals_agent._worker.constants import _RESOURCE_ID_RE as _RESOURCE_ID_RE
from pals_agent._worker.constants import (
    _SEMANTIC_REVIEW_SCHEMA_VERSION as _SEMANTIC_REVIEW_SCHEMA_VERSION,
)
from pals_agent._worker.constants import _SQS_BACKOFF_MAX_SECONDS as _SQS_BACKOFF_MAX_SECONDS
from pals_agent._worker.constants import _SQS_FAILED_DELIVERY_LIMIT as _SQS_FAILED_DELIVERY_LIMIT
from pals_agent._worker.constants import _SQS_OUTAGE_LIMIT_SECONDS as _SQS_OUTAGE_LIMIT_SECONDS
from pals_agent._worker.constants import _STATUS_CONTEXT_SCHEMA as _STATUS_CONTEXT_SCHEMA
from pals_agent._worker.constants import _T2_CARRY as _T2_CARRY
from pals_agent._worker.constants import _TERMINAL_MARGIN_SECONDS as _TERMINAL_MARGIN_SECONDS
from pals_agent._worker.constants import ClaimStatus as ClaimStatus
from pals_agent._worker.constants import ResourceKind as ResourceKind
from pals_agent._worker.constants import VisibilityExtender as VisibilityExtender
from pals_agent._worker.constants import WorkerLane as WorkerLane
from pals_agent._worker.constants import _EarlyExplainer as _EarlyExplainer
from pals_agent._worker.constants import _T2Carry as _T2Carry
from pals_agent._worker.constants import worker_queue_url as worker_queue_url
from pals_agent._worker.lean_matching import (
    _persisted_target_declaration as _persisted_target_declaration,
)
from pals_agent._worker.lean_matching import _same_verified_proof as _same_verified_proof
from pals_agent._worker.lean_matching import _target_matches_statement as _target_matches_statement
from pals_agent._worker.lean_matching import _theorem_propositions as _theorem_propositions
from pals_agent._worker.lean_matching import _top_level_declarations as _top_level_declarations
from pals_agent._worker.lean_matching import (
    _verified_candidate_matches_statement as _verified_candidate_matches_statement,
)
from pals_agent._worker.lean_matching import _without_lean_comments as _without_lean_comments
from pals_agent._worker.loop import _LoopMixin
from pals_agent._worker.messages import (
    _failed_terminal_response_persisted as _failed_terminal_response_persisted,
)
from pals_agent._worker.messages import _note_verification_elapsed as _note_verification_elapsed
from pals_agent._worker.messages import _parse_claim_envelope as _parse_claim_envelope
from pals_agent._worker.messages import _terminal_response_persisted as _terminal_response_persisted
from pals_agent._worker.messages import parse_agent_task as parse_agent_task
from pals_agent._worker.messages import parse_sqs_agent_message as parse_sqs_agent_message
from pals_agent._worker.ports import AgentTask as AgentTask
from pals_agent._worker.ports import ProofExplainer as ProofExplainer
from pals_agent._worker.ports import ProofJobApi as ProofJobApi
from pals_agent._worker.ports import StatementPipeline as StatementPipeline
from pals_agent._worker.ports import WorkerSqsUnavailableError as WorkerSqsUnavailableError
from pals_agent._worker.ports import _AcquisitionResult as _AcquisitionResult
from pals_agent._worker.ports import _ClaimEnvelope as _ClaimEnvelope
from pals_agent._worker.ports import _GenerationPermit as _GenerationPermit
from pals_agent._worker.ports import _NoProgressDelivery as _NoProgressDelivery
from pals_agent._worker.repair_seed import (
    _api_repair_seed_from_worker_input as _api_repair_seed_from_worker_input,
)
from pals_agent._worker.repair_seed import _candidate_artifact_uri as _candidate_artifact_uri
from pals_agent._worker.repair_seed import (
    _closed_compile_history_diagnostics as _closed_compile_history_diagnostics,
)
from pals_agent._worker.repair_seed import (
    _compile_failure_history_fingerprints as _compile_failure_history_fingerprints,
)
from pals_agent._worker.repair_seed import (
    _generate_reviewed_candidate as _generate_reviewed_candidate,
)
from pals_agent._worker.repair_seed import (
    _generated_draft_from_status as _generated_draft_from_status,
)
from pals_agent._worker.repair_seed import (
    _generated_proof_from_status as _generated_proof_from_status,
)
from pals_agent._worker.repair_seed import (
    _generated_sketch_from_status as _generated_sketch_from_status,
)
from pals_agent._worker.repair_seed import _optional_keyword as _optional_keyword
from pals_agent._worker.repair_seed import (
    _recipe_candidate_artifact_uri as _recipe_candidate_artifact_uri,
)
from pals_agent._worker.repair_seed import _remember as _remember
from pals_agent._worker.repair_seed import (
    _worker_diagnostics_from_payload as _worker_diagnostics_from_payload,
)
from pals_agent._worker.review_evidence import (
    _clarification_parent_context as _clarification_parent_context,
)
from pals_agent._worker.review_evidence import _fixed_diagnostic as _fixed_diagnostic
from pals_agent._worker.review_evidence import (
    _generation_failure_reason as _generation_failure_reason,
)
from pals_agent._worker.review_evidence import _is_review_identifier as _is_review_identifier
from pals_agent._worker.review_evidence import (
    _localized_failure_diagnostic as _localized_failure_diagnostic,
)
from pals_agent._worker.review_evidence import (
    _localized_failure_message as _localized_failure_message,
)
from pals_agent._worker.review_evidence import (
    _localized_status_message as _localized_status_message,
)
from pals_agent._worker.review_evidence import _log_generation_failure as _log_generation_failure
from pals_agent._worker.review_evidence import (
    _note_review_flag_contradiction as _note_review_flag_contradiction,
)
from pals_agent._worker.review_evidence import (
    _note_single_sample_remarks as _note_single_sample_remarks,
)
from pals_agent._worker.review_evidence import _output_review_evidence as _output_review_evidence
from pals_agent._worker.review_evidence import (
    _public_clarification_content as _public_clarification_content,
)
from pals_agent._worker.review_evidence import (
    _public_explanation_content as _public_explanation_content,
)
from pals_agent._worker.review_evidence import _review_failure_reason as _review_failure_reason
from pals_agent._worker.status import _PREVIEW_MAX_CHARS as _PREVIEW_MAX_CHARS
from pals_agent._worker.status import _absent as _absent
from pals_agent._worker.status import _observed_job as _observed_job
from pals_agent._worker.status import _progress_preview as _progress_preview
from pals_agent._worker.status import _project_early_stop_for_api as _project_early_stop_for_api
from pals_agent._worker.status import _proof_status_context as _proof_status_context
from pals_agent._worker.status import _status_attempt as _status_attempt
from pals_agent._worker.status import _status_diagnostic_payloads as _status_diagnostic_payloads
from pals_agent._worker.status import _status_diagnostics as _status_diagnostics
from pals_agent._worker.status import _status_draft as _status_draft
from pals_agent._worker.status import _status_generated as _status_generated
from pals_agent._worker.status import _status_repair_route as _status_repair_route
from pals_agent._worker.status import _status_retrieval as _status_retrieval
from pals_agent._worker.status import _status_sketch as _status_sketch
from pals_agent._worker.status import _status_verification as _status_verification
from pals_agent._worker.status import _synthetic_failure_attempt as _synthetic_failure_attempt
from pals_agent._worker.values import _aware_timestamp as _aware_timestamp
from pals_agent._worker.values import _bounded_text as _bounded_text
from pals_agent._worker.values import _canonical_json_sha256 as _canonical_json_sha256
from pals_agent._worker.values import _is_canonical_uuid4 as _is_canonical_uuid4
from pals_agent._worker.values import _nonnegative_int as _nonnegative_int
from pals_agent._worker.values import _positive_int as _positive_int
from pals_agent._worker.values import (
    _require_output_language_value as _require_output_language_value,
)
from pals_agent._worker.values import (
    _required_generation_session_id as _required_generation_session_id,
)
from pals_agent._worker.values import _required_mapping as _required_mapping
from pals_agent._worker.values import _required_output_language as _required_output_language
from pals_agent._worker.values import _required_sha256 as _required_sha256
from pals_agent._worker.values import _required_text as _required_text
from pals_agent._worker.values import (
    _required_verification_candidate_id as _required_verification_candidate_id,
)
from pals_agent._worker.values import _text_sha256 as _text_sha256
from pals_agent._worker.values import _unacked as _unacked
from pals_agent.api_client import PalsApiError as PalsApiError
from pals_agent.api_client import ProofJobNotFoundError as ProofJobNotFoundError
from pals_agent.artifacts import ArtifactPersistenceError as ArtifactPersistenceError
from pals_agent.explanation_fallback import (
    deliver_unreviewed_explanation as deliver_unreviewed_explanation,
)
from pals_agent.explanation_fallback import (
    explanation_fallback_enabled as explanation_fallback_enabled,
)
from pals_agent.explanation_v2 import draft_text_from_proof_job as draft_text_from_proof_job
from pals_agent.explanation_v2 import select_v2 as select_v2
from pals_agent.explanations import ExplanationDeadlineExceeded as ExplanationDeadlineExceeded
from pals_agent.explanations import ExplanationGenerationError as ExplanationGenerationError
from pals_agent.explanations import ProofClarification as ProofClarification
from pals_agent.explanations import ProofExplanation as ProofExplanation
from pals_agent.explanations import ProofOutputReview as ProofOutputReview
from pals_agent.explanations import ProofOutputReviewer as ProofOutputReviewer
from pals_agent.explanations import ProofOutputReviewError as ProofOutputReviewError
from pals_agent.explanations import ProofSemanticReview as ProofSemanticReview
from pals_agent.explanations import ProofSemanticReviewer as ProofSemanticReviewer
from pals_agent.explanations import ProofSemanticReviewUnavailable as ProofSemanticReviewUnavailable
from pals_agent.explanations import _requires_epsilon_delta as _requires_epsilon_delta
from pals_agent.explanations import proof_explanation_from_api as proof_explanation_from_api
from pals_agent.explanations import single_sample_catch_all_ids as single_sample_catch_all_ids
from pals_agent.explanations import target_matches_statement as target_matches_statement
from pals_agent.figure_calls import validate_figure_bindings as validate_figure_bindings
from pals_agent.figure_calls import validate_figure_call as validate_figure_call
from pals_agent.lean_target import LeanTargetDeclaration as LeanTargetDeclaration
from pals_agent.lean_target import (
    extract_single_target_declaration as extract_single_target_declaration,
)
from pals_agent.linked_chat import linked_chat_scope as linked_chat_scope
from pals_agent.model_roles import ModelRole as ModelRole
from pals_agent.model_roles import fixed_model_default as fixed_model_default
from pals_agent.models import Diagnostic as Diagnostic
from pals_agent.models import GeneratedDraft as GeneratedDraft
from pals_agent.models import GeneratedProof as GeneratedProof
from pals_agent.models import GeneratedSketch as GeneratedSketch
from pals_agent.models import ProofJobState as ProofJobState
from pals_agent.models import ProofRequest as ProofRequest
from pals_agent.models import VerificationResult as VerificationResult
from pals_agent.openai import OpenAIError as OpenAIError
from pals_agent.openmath import OpenMathStructuringError as OpenMathStructuringError
from pals_agent.pipeline import EARLY_STOP_REASON as EARLY_STOP_REASON
from pals_agent.pipeline import ApiRepairSeed as ApiRepairSeed
from pals_agent.pipeline import ProofPipeline as ProofPipeline
from pals_agent.pipeline import _failure_fingerprint_set as _failure_fingerprint_set
from pals_agent.private_recipe_selection import (
    RecipeSelectionUnavailableError as RecipeSelectionUnavailableError,
)
from pals_agent.proof_flow_runtime import ProofFlowRetrievalError as ProofFlowRetrievalError
from pals_agent.proof_request_worker import ProofRequestProcessor as ProofRequestProcessor
from pals_agent.recipe_attempt import NoRecipeAttemptV1 as NoRecipeAttemptV1
from pals_agent.recipe_attempt import RecipeAttemptPlannerV1 as RecipeAttemptPlannerV1
from pals_agent.recipe_attempt import RecipeAttemptV1 as RecipeAttemptV1
from pals_agent.recipe_attempt import (
    exact_retrieved_draft_reference as exact_retrieved_draft_reference,
)
from pals_agent.recipe_review_dispatch import RecipeReviewDispatcher as RecipeReviewDispatcher
from pals_agent.runtime_latency import latency_label as latency_label
from pals_agent.runtime_latency import latency_stage as latency_stage
from pals_agent.runtime_latency import link_latency_request as link_latency_request
from pals_agent.runtime_latency import note_latency as note_latency
from pals_agent.runtime_latency import process_with_latency as process_with_latency
from pals_agent.runtime_latency import queue_observation as queue_observation
from pals_agent.runtime_latency import report_latency as report_latency
from pals_agent.runtime_latency import traced_delivery as traced_delivery
from pals_agent.settings import AgentSettings as AgentSettings
from pals_agent.speculative_explanation import SpeculativeExplanation as SpeculativeExplanation
from pals_agent.template_explanation import fixed_explanation_for as fixed_explanation_for
from pals_agent.usage import reporter_active as reporter_active
from pals_agent.usage import usage_scope as usage_scope

_logger = logging.getLogger(__name__)




@dataclass(frozen=True, slots=True)
class SqsProofWorker(_LoopMixin):
    settings: AgentSettings
    api_client: ProofJobApi
    # A clarification only reads an already-verified proof and calls the
    # explainer.  Constructing the proof-generation pipeline here used to make
    # that independent path unavailable whenever the optional Proof Flow
    # runtime was not configured locally.
    pipeline: StatementPipeline | None
    explainer: ProofExplainer | None
    output_reviewer: ProofOutputReviewer | None = None
    proof_reviewer: ProofSemanticReviewer | None = None
    pipeline_factory: Callable[[], StatementPipeline] | None = None
    recipe_attempt_planner: RecipeAttemptPlannerV1 | None = None
    recipe_review_dispatcher: RecipeReviewDispatcher | None = None
    proof_request_processor: ProofRequestProcessor | None = None
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    uuid4_factory: Callable[[], uuid.UUID] = uuid.uuid4

    stop_requested: Callable[[], bool] = lambda: False
    lane: WorkerLane = "all"

    def run_once(self, *, on_received: Callable[[], None] | None = None) -> bool:
        queue_url = worker_queue_url(self.settings, self.lane)

        sqs = boto3.client(
            "sqs",
            endpoint_url=self.settings.aws_endpoint_url,
            region_name=self.settings.aws_region,
        )
        response = sqs.receive_message(
            QueueUrl=queue_url,
            MaxNumberOfMessages=1,
            WaitTimeSeconds=20,
            MessageAttributeNames=["All"],
            MessageSystemAttributeNames=["All"],
        )
        if on_received is not None:
            on_received()
        messages = response.get("Messages", []) if isinstance(response, dict) else []
        if not isinstance(messages, list):
            return False
        if not messages:
            return False

        message = messages[0]
        queue_timing = queue_observation(message)
        try:
            task, receipt_handle = parse_sqs_agent_message(message)
        except (TypeError, ValueError):
            # Leave poison input for SQS redrive; never delete an unvalidated receipt.
            return True
        if ((self.lane == "assessment" and task.kind != "proof_request")
                or (self.lane == "proof" and task.kind == "proof_request")):
            # Leave wrong-lane input for redrive. Returning it immediately would
            # create a hot loop and burn its receive count without doing work.
            _logger.error("worker_task_lane_mismatch lane=%s task_kind=%s", self.lane, task.kind)
            return True
        if (getattr(self.settings, "proof_capability", "full") != "full"
                and task.kind != "proof_request"):
            return True  # Preserve receipt for a worker with the explicit capability.

        def extend_visibility(seconds: int) -> None:
            sqs.change_message_visibility(
                QueueUrl=queue_url,
                ReceiptHandle=receipt_handle,
                VisibilityTimeout=seconds,
            )

        if self.stop_requested():
            # SIGTERM may arrive during the bounded SQS long poll. No claim or
            # generation has started, so return this valid receipt for another worker.
            extend_visibility(0)
            return False
        if queue_timing is not None:
            step_timing.record_step("queue_wait", queue_timing["queue_wait_ms"], job=task.id)
        claim_id = self._fresh_claim_id()
        acknowledged = False
        try:
            if task.kind == "proof_request":
                if self.proof_request_processor is None:
                    return True  # Leave the receipt for a worker with this capability.
                acknowledged = process_with_latency(
                    self.proof_request_processor, task.id, claim_id, extend_visibility,
                    emit=report_latency, queue=queue_timing,
                )
            elif task.kind == "proof":
                with traced_delivery(
                    "proof_job", task.id, emit=report_latency, queue=queue_timing,
                ):
                    acknowledged = self.process_proof_job(
                        task.id,
                        claim_id=claim_id,
                        extend_visibility=extend_visibility,
                        delivery_attempt=(
                            queue_timing["receive_count"] if queue_timing is not None else None
                        ),
                    )
            elif task.kind == "explanation":
                with traced_delivery(
                    "explanation", task.id, emit=report_latency, queue=queue_timing,
                ):
                    acknowledged = self.process_explanation_retry(
                        task.id,
                        retry_id=cast(str, task.retry_id),
                        claim_id=claim_id,
                        extend_visibility=extend_visibility,
                    )
            elif task.kind == "clarification":
                with traced_delivery(
                    "clarification", task.id, emit=report_latency, queue=queue_timing,
                ):
                    acknowledged = self.process_clarification(
                        task.id,
                        claim_id=claim_id,
                        extend_visibility=extend_visibility,
                    )
            else:
                raise ValueError(f"Unsupported agent task kind: {task.kind}")
        except (ProofJobNotFoundError, PalsApiError):
            # API failures leave the receipt for redelivery.  They are operationally retryable
            # from the worker's point of view and must not terminate the polling process.
            acknowledged = _unacked("api_error")
        except (BotoCoreError, ClientError):
            raise  # run_forever backs off and bounds these.
        except Exception as exc:
            # pals-agent#141: one delivery's bug must not end the process or its lane. The receipt
            # is handled as for an API failure: kept, with its visibility unchanged, because a
            # claim taken in this delivery stays held and an early return would only burn receives.
            # The queue's redrive policy bounds the repeats. No message or content is logged.
            where = traceback.extract_tb(exc.__traceback__)[-1]
            _logger.error(
                "worker_delivery_unexpected_error kind=%s error=%s at=%s:%s",
                task.kind, type(exc).__name__, Path(where.filename).name, where.lineno,
            )
            acknowledged = _unacked("unexpected_error")

        if acknowledged:
            sqs.delete_message(
                QueueUrl=queue_url,
                ReceiptHandle=receipt_handle,
            )
        return True

    def _process_proof_job(
        self, proof_job_id: str, *, proof_job: dict[str, Any],
        claim_id: str | None, extend_visibility: VisibilityExtender | None,
    ) -> bool:
        state = proof_job.get("state")
        if state in _NON_VERIFIED_TERMINAL_STATES:
            return True
        statement = _required_text(proof_job, "theorem_statement")
        language = _required_output_language(proof_job)
        if state == "semantic_review":
            return self._review_candidate(
                proof_job_id, proof_job=proof_job, statement=statement, language=language,
                claim_id=claim_id, extend_visibility=extend_visibility,
            )
        if state == "verified":
            return self._explain_verified_job(
                proof_job_id, proof_job=proof_job, statement=statement, language=language,
                claim_id=claim_id, extend_visibility=extend_visibility,
            )

        if _has_pending_api_candidate(proof_job):
            # Candidate import is durable, but reconciliation owns the next state transition.
            # Keep this delivery alive while the API-owned verifier finishes.  Returning here
            # would leave the generation receipt invisible for the remainder of its one-hour
            # lease, so semantic review could not start until a very late redelivery.
            return self._resume_pending_candidate(
                proof_job_id, proof_job=proof_job,
                claim_id=claim_id, extend_visibility=extend_visibility,
            )

        inputs = self._generation_inputs(proof_job)
        if isinstance(inputs, bool):
            return inputs
        if claim_id is None or extend_visibility is None:
            return _unacked("generation_without_claim")
        generation = self._claim_generation(
            proof_job_id, proof_job=proof_job, inputs=inputs,
            claim_id=claim_id, extend_visibility=extend_visibility,
        )
        if isinstance(generation, bool):
            return generation
        generated = self._generate_proof(
            proof_job_id, proof_job=proof_job, statement=statement, language=language,
            inputs=inputs, generation=generation,
            claim_id=claim_id, extend_visibility=extend_visibility,
        )
        if isinstance(generated, bool):
            return generated
        return self._finalize_generation(
            proof_job_id, generated=generated, statement=statement, language=language,
            claim_id=claim_id, extend_visibility=extend_visibility,
        )
