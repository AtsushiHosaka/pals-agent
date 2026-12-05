"""Clarification jobs of ``SqsProofWorker``.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

from typing import Any

from pals_agent import quality_events
from pals_agent._worker import facade as _api
from pals_agent._worker.claims import _ClaimsMixin
from pals_agent._worker.constants import _CLARIFICATION_DISPATCH_SCHEMA_VERSION, VisibilityExtender
from pals_agent._worker.lean_matching import _same_verified_proof
from pals_agent._worker.messages import _terminal_response_persisted
from pals_agent._worker.repair_seed import _generate_reviewed_candidate, _optional_keyword
from pals_agent._worker.review_evidence import (
    _clarification_parent_context,
    _generation_failure_reason,
    _output_review_evidence,
    _public_clarification_content,
    _public_explanation_content,
)
from pals_agent._worker.values import _required_mapping, _required_output_language, _required_text
from pals_agent.api_client import PalsApiError
from pals_agent.explanations import (
    ExplanationDeadlineExceeded,
    ProofOutputReviewError,
    proof_explanation_from_api,
)


class _ClarificationsMixin(_ClaimsMixin):
    """Clarification jobs of ``SqsProofWorker``."""

    __slots__ = ()

    def process_clarification(
        self,
        clarification_id: str,
        *,
        claim_id: str | None = None,
        extend_visibility: VisibilityExtender | None = None,
    ) -> bool:
        if getattr(self.settings, "proof_capability", "full") != "full":
            return False
        worker_input = self.api_client.get_proof_clarification(clarification_id)
        if (
            not isinstance(worker_input, dict)
            or worker_input.get("dispatch_schema_version") != _CLARIFICATION_DISPATCH_SCHEMA_VERSION
        ):
            return False
        if worker_input.get("state") in {"completed", "failed", "dispatch_uncertain"}:
            return True
        if claim_id is None or extend_visibility is None:
            return False
        try:
            proof_job_id = _required_text(worker_input, "proof_job_id")
            proof_input = self.api_client.get_proof_job(proof_job_id)
            context = proof_input.get("request_context", {})
            if not isinstance(context, dict):
                return False
            payload = (
                self.api_client.get_proof_job_chat_input(proof_job_id)
                if context.get("chat_route") is not None else None
            )
            with _api.linked_chat_scope(context, payload):
                return self._process_clarification(
                    clarification_id, worker_input=worker_input, proof_input=proof_input,
                    claim_id=claim_id, extend_visibility=extend_visibility,
                )
        except (PalsApiError, ValueError, TypeError, KeyError):
            return False

    def _process_clarification(
        self, clarification_id: str, *, worker_input: dict[str, Any],
        proof_input: dict[str, Any], claim_id: str | None,
        extend_visibility: VisibilityExtender | None,
    ) -> bool:
        if (
            not isinstance(worker_input, dict)
            or worker_input.get("dispatch_schema_version") != _CLARIFICATION_DISPATCH_SCHEMA_VERSION
        ):
            return False
        if worker_input.get("state") in {"completed", "failed", "dispatch_uncertain"}:
            return True
        if claim_id is None or extend_visibility is None:
            return False

        try:
            if _required_text(worker_input, "id") != clarification_id:
                return False
            proof_job_id = _required_text(worker_input, "proof_job_id")
            theorem_statement = _required_text(worker_input, "theorem_statement")
            lean_code = _required_text(worker_input, "lean_code")
            language = _required_output_language(worker_input)
            after_clarification_id = worker_input.get("after_clarification_id")
            if after_clarification_id is not None and (
                not isinstance(after_clarification_id, str) or not after_clarification_id
            ):
                return False
            selected_text = worker_input.get("selected_text", "")
            if not isinstance(selected_text, str) or len(selected_text) > 800:
                return False
            parent_clarification = _clarification_parent_context(
                worker_input, after_clarification_id
            )
            clarification_context = {
                "section_id": _required_text(worker_input, "section_id"),
                "question": worker_input["question"],
                "selected_text": selected_text,
                "after_clarification_id": after_clarification_id,
                "parent_clarification": parent_clarification,
            }
            if not _same_verified_proof(
                proof_input,
                proof_job_id=proof_job_id,
                theorem_statement=theorem_statement,
                lean_code=lean_code,
            ):
                return False
        except Exception:
            return False

        acquisition = self._acquire(
            resource_kind="clarification",
            resource_id=clarification_id,
            claim_id=claim_id,
            extend_visibility=extend_visibility,
            request=lambda required_lease_ms: self.api_client.update_proof_clarification(
                clarification_id=clarification_id,
                state="generating",
                claim_id=claim_id,
                required_lease_ms=required_lease_ms,
            ),
        )
        if acquisition.permit is None:
            return acquisition.acknowledge

        permit = acquisition.permit
        private_review_failures: list[dict[str, Any]] = []
        try:
            summary_payload = _required_mapping(worker_input, "summary")
            explanation = proof_explanation_from_api(
                summary_payload,
                lean_code=lean_code,
            )
            clarification_kwargs: dict[str, Any] = {
                "theorem_statement": theorem_statement,
                "lean_code": lean_code,
                "verified": True,
                "explanation": explanation,
                "section_id": _required_text(worker_input, "section_id"),
                "question": worker_input["question"],
                "language": language,
                "deadline": permit.deadline,
                "timeout_seconds": permit.timeout_seconds,
            }
            clarification_kwargs["selected_text"] = selected_text
            if after_clarification_id is not None:
                clarification_kwargs["after_clarification_id"] = after_clarification_id
                clarification_kwargs["parent_clarification"] = parent_clarification
            reviewer = self._required_output_reviewer()
            clarification, review = _generate_reviewed_candidate(
                generate=lambda feedback: self._required_explainer().clarify(
                    **clarification_kwargs, **_optional_keyword("review_feedback", feedback)
                ),
                review=lambda candidate: reviewer.review_clarification(
                    theorem_statement=theorem_statement,
                    lean_code=lean_code,
                    explanation=explanation,
                    clarification=candidate,
                    language=language,
                    selected_text=selected_text,
                    after_clarification_id=after_clarification_id,
                    parent_clarification=parent_clarification,
                    deadline=permit.deadline,
                    timeout_seconds=permit.timeout_seconds,
                ),
                content_of=_public_clarification_content,
                failures=private_review_failures,
            )
            content = _public_clarification_content(clarification)
            review_evidence = _output_review_evidence(
                kind="clarification",
                proof_job_id=proof_job_id,
                clarification_id=clarification_id,
                clarification_context=clarification_context,
                content=content,
                lean_code=lean_code,
                parent_explanation_content=_public_explanation_content(explanation),
                generator_session_id=claim_id,
                review=review,
            )
            self._raise_if_generation_deadline_reached(permit.deadline)
        except ExplanationDeadlineExceeded:
            return self._write_clarification_failure(
                clarification_id=clarification_id,
                claim_id=claim_id,
                code="pals.clarification_deadline_exceeded",
                language=language,
                private_review_failures=private_review_failures,
            )
        except ProofOutputReviewError:
            return self._write_clarification_failure(
                clarification_id=clarification_id,
                claim_id=claim_id,
                code="pals.clarification_review_failed",
                language=language,
                private_review_failures=private_review_failures,
            )
        except Exception as exc:
            reason = _generation_failure_reason(exc)
            _api._logger.error(
                "explanation_generation_failed resource=clarification reason=%s",
                reason,
            )
            if quality_events.enabled():
                quality_events.record_explanation_failure(resource="clarification", reason=reason)
            return self._write_clarification_failure(
                clarification_id=clarification_id,
                claim_id=claim_id,
                code="pals.clarification_failed",
                language=language,
                private_review_failures=private_review_failures,
            )

        try:
            response = self.api_client.update_proof_clarification(
                clarification_id=clarification_id,
                proof_job_id=proof_job_id,
                state="completed",
                claim_id=claim_id,
                content=content,
                review_evidence=review_evidence,
                **_optional_keyword("private_review_failures", private_review_failures),
            )
        except PalsApiError as exc:
            if exc.error_code == "proof_clarification_reference_mismatch":
                return self._write_clarification_failure(
                    clarification_id=clarification_id,
                    claim_id=claim_id,
                    code="pals.clarification_reference_mismatch",
                    language=language,
                    require_failed_terminal=True,
                    private_review_failures=private_review_failures,
                )
            return False
        except Exception:
            return False
        return _terminal_response_persisted(
            response,
            resource_kind="clarification",
            resource_id=clarification_id,
        )
