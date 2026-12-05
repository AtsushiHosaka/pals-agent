"""Claim acquisition, deadlines, required reviewers and failure writes of ``SqsProofWorker``.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from pals_agent._worker.constants import (
    _CLAIM_5XX_RETRY_MAX_RECEIVE_COUNT,
    _CLAIM_5XX_RETRY_VISIBILITY_SECONDS,
    _DELIVERY_RECEIVE_COUNT,
    _MAX_EXPLANATION_MODEL_CALLS,
    _TERMINAL_MARGIN_SECONDS,
    ResourceKind,
    VisibilityExtender,
)
from pals_agent._worker.fields import _SqsProofWorkerFields
from pals_agent._worker.messages import (
    _failed_terminal_response_persisted,
    _parse_claim_envelope,
    _terminal_response_persisted,
)
from pals_agent._worker.ports import ProofExplainer, _AcquisitionResult, _GenerationPermit
from pals_agent._worker.repair_seed import _optional_keyword
from pals_agent._worker.review_evidence import _localized_failure_diagnostic
from pals_agent.api_client import PalsApiError
from pals_agent.explanations import (
    ExplanationDeadlineExceeded,
    ProofOutputReviewer,
    ProofOutputReviewError,
    ProofSemanticReviewer,
)
from pals_agent.runtime_latency import note_latency


class _ClaimsMixin(_SqsProofWorkerFields):
    """Claims, deadlines and failure writes of ``SqsProofWorker``."""

    __slots__ = ()

    def _claim_usage_reporter(
        self, proof_job_id: str, claim_id: str | None
    ) -> Callable[[dict[str, Any]], None] | None:
        if claim_id is None:
            return None
        return lambda usage: self.api_client.record_usage(
            proof_job_id=proof_job_id, claim_id=claim_id, usage=usage
        )

    def _fixed_explanation_enabled(self) -> bool:
        return bool(getattr(self.settings, "template_fixed_explanation_enabled", True))

    def _acquire(
        self,
        *,
        resource_kind: ResourceKind,
        resource_id: str,
        claim_id: str,
        extend_visibility: VisibilityExtender,
        request: Callable[[int], dict[str, Any]],
    ) -> _AcquisitionResult:
        timeout_seconds = self.settings.explanation_model_timeout_seconds
        required_lease_ms = (
            _MAX_EXPLANATION_MODEL_CALLS * timeout_seconds + int(_TERMINAL_MARGIN_SECONDS)
        ) * 1000
        claim_request_started_at = self.monotonic()
        try:
            raw_response = request(required_lease_ms)
            envelope = _parse_claim_envelope(
                raw_response,
                resource_kind=resource_kind,
                resource_id=resource_id,
            )
        except Exception:
            return _AcquisitionResult(acknowledge=False, permit=None)

        if envelope.status == "terminal":
            return _AcquisitionResult(acknowledge=True, permit=None)
        if envelope.status != "acquired" or envelope.lease_remaining_ms is None:
            return _AcquisitionResult(acknowledge=False, permit=None)

        lease_deadline = claim_request_started_at + envelope.lease_remaining_ms / 1000.0
        visibility_seconds = math.ceil(required_lease_ms / 1000) + 30
        try:
            extend_visibility(visibility_seconds)
        except Exception:
            return _AcquisitionResult(acknowledge=False, permit=None)

        generation_started_at = self.monotonic()
        generation_span = _MAX_EXPLANATION_MODEL_CALLS * timeout_seconds
        margin = lease_deadline - (generation_started_at + generation_span)
        if margin < _TERMINAL_MARGIN_SECONDS:
            return _AcquisitionResult(acknowledge=False, permit=None)
        return _AcquisitionResult(
            acknowledge=False,
            permit=_GenerationPermit(
                deadline=generation_started_at + generation_span,
                timeout_seconds=timeout_seconds,
            ),
            acquired=True,
        )

    def _return_receipt_soon_after_claim_5xx(
        self, exc: PalsApiError, extend_visibility: VisibilityExtender
    ) -> None:
        """Make a receipt whose claim got HTTP 5xx visible again soon, not after the claim lease.

        Only a 5xx, only for the first few deliveries; the receipt is never deleted here, so
        past the limit (or without a receive count) the previous behaviour applies.
        """
        receive_count = _DELIVERY_RECEIVE_COUNT.get()
        if (
            exc.status_code is None
            or not 500 <= exc.status_code <= 599
            or receive_count is None
            or receive_count > _CLAIM_5XX_RETRY_MAX_RECEIVE_COUNT
        ):
            return
        note_latency("claim_5xx_short_visibility", 1)
        with suppress(Exception):
            extend_visibility(_CLAIM_5XX_RETRY_VISIBILITY_SECONDS)

    def _acquire_proof_generation(
        self,
        *,
        proof_job_id: str,
        claim_id: str,
        extend_visibility: VisibilityExtender,
    ) -> _AcquisitionResult:
        required_lease_ms = 3_600_000
        request_started_at = self.monotonic()
        try:
            raw_response = self.api_client.acquire_proof_generation_claim(
                proof_job_id=proof_job_id,
                claim_id=claim_id,
                required_lease_ms=required_lease_ms,
            )
            envelope = _parse_claim_envelope(
                raw_response,
                resource_kind="proof_job",
                resource_id=proof_job_id,
            )
        except PalsApiError as exc:
            self._return_receipt_soon_after_claim_5xx(exc, extend_visibility)
            return _AcquisitionResult(acknowledge=False, permit=None)
        except Exception:
            return _AcquisitionResult(acknowledge=False, permit=None)

        if envelope.status == "terminal":
            return _AcquisitionResult(acknowledge=True, permit=None)
        if envelope.status != "acquired" or envelope.lease_remaining_ms is None:
            return _AcquisitionResult(acknowledge=False, permit=None)

        try:
            extend_visibility(math.ceil(envelope.lease_remaining_ms / 1000) + 30)
        except Exception:
            return _AcquisitionResult(acknowledge=False, permit=None)

        elapsed_ms = int((self.monotonic() - request_started_at) * 1000)
        if envelope.lease_remaining_ms - elapsed_ms < int(_TERMINAL_MARGIN_SECONDS * 1000):
            return _AcquisitionResult(acknowledge=False, permit=None)
        return _AcquisitionResult(
            acknowledge=False,
            permit=None,
            acquired=True,
            acquired_state=raw_response["resource"]["state"],
            lease_deadline=request_started_at + envelope.lease_remaining_ms / 1000.0,
        )

    def _write_explanation_failure(
        self,
        *,
        proof_job_id: str,
        claim_id: str,
        code: str,
        language: str,
        require_failed_terminal: bool = False,
        private_review_failures: list[dict[str, Any]] | None = None,
    ) -> bool:
        try:
            response = self.api_client.upsert_proof_explanation(
                proof_job_id=proof_job_id,
                state="failed",
                claim_id=claim_id,
                diagnostics=[_localized_failure_diagnostic(code, language=language)],
                **_optional_keyword("private_review_failures", private_review_failures),
            )
        except Exception:
            return False
        if require_failed_terminal:
            return _failed_terminal_response_persisted(
                response,
                resource_kind="explanation",
                resource_id=proof_job_id,
            )
        return _terminal_response_persisted(
            response,
            resource_kind="explanation",
            resource_id=proof_job_id,
        )

    def _write_clarification_failure(
        self,
        *,
        clarification_id: str,
        claim_id: str,
        code: str,
        language: str,
        require_failed_terminal: bool = False,
        private_review_failures: list[dict[str, Any]] | None = None,
    ) -> bool:
        try:
            response = self.api_client.update_proof_clarification(
                clarification_id=clarification_id,
                state="failed",
                claim_id=claim_id,
                diagnostics=[_localized_failure_diagnostic(code, language=language)],
                **_optional_keyword("private_review_failures", private_review_failures),
            )
        except Exception:
            return False
        if require_failed_terminal:
            return _failed_terminal_response_persisted(
                response,
                resource_kind="clarification",
                resource_id=clarification_id,
            )
        return _terminal_response_persisted(
            response,
            resource_kind="clarification",
            resource_id=clarification_id,
        )

    def _raise_if_generation_deadline_reached(self, deadline: float) -> None:
        if self.monotonic() >= deadline:
            raise ExplanationDeadlineExceeded("explanation generation deadline exceeded")

    def _required_explainer(self) -> ProofExplainer:
        if self.explainer is None:
            raise RuntimeError("Formal proof explainer is unavailable")
        return self.explainer

    def _required_output_reviewer(self) -> ProofOutputReviewer:
        if self.output_reviewer is None:
            raise ProofOutputReviewError("independent output reviewer is unavailable")
        return self.output_reviewer

    def _required_proof_reviewer(self) -> ProofSemanticReviewer:
        if self.proof_reviewer is None:
            raise ProofOutputReviewError("independent proof reviewer is unavailable")
        return self.proof_reviewer

    def _fresh_claim_id(self) -> str:
        value = self.uuid4_factory()
        if not isinstance(value, uuid.UUID) or value.version != 4:
            raise RuntimeError("Worker claim factory must return a UUIDv4 value")
        return str(value)
