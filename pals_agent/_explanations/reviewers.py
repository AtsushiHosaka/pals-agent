"""Output and semantic reviewers of generated proofs and explanations.

Moved without change from ``pals_agent/explanations.py`` (pals#493); ``pals_agent.explanations``
re-exports every name.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from typing import Any, Literal

from pals_agent._explanations import facade as _api
from pals_agent._explanations.claim_headers import _require_local_claim_headers
from pals_agent._explanations.instructions import (
    _AND_IDS,
    EPSILON_DELTA_CHECK_IDS,
    EPSILON_DELTA_CORE_IDS,
)
from pals_agent._explanations.review_prompts import (
    _checklist_rationale,
    _epsilon_delta_checks,
    _output_review_decision,
    _output_review_prompt,
    _proof_semantic_review_decision,
    _proof_semantic_review_prompt,
)
from pals_agent._explanations.support import (
    _raise_if_deadline_reached,
    _remaining_transport_timeout,
    _validate_deadline_options,
)
from pals_agent._explanations.types import (
    ProofClarification,
    ProofExplanation,
    ProofOutputReview,
    ProofOutputReviewError,
    ProofSemanticReview,
    ReviewCheck,
    TextGenerationClient,
)
from pals_agent._explanations.x_squared import _requires_epsilon_delta
from pals_agent.lean_target import LeanTargetDeclaration


@dataclass(frozen=True, slots=True)
class LeanGroundedOutputReviewer:
    """Fail-closed reviewer for explanation and clarification publication.

    The reviewer is built with a separate client instance from the generator.  Each
    `generate` call is a standalone Responses request, so it does not inherit the
    generator's prompt or response state even when the release model is the same.
    """

    client: TextGenerationClient
    model: str
    provider: str
    max_attempts: int = 2
    monotonic: Callable[[], float] = time.monotonic
    session_id_factory: Callable[[], uuid.UUID] = uuid.uuid4
    # The checklist elements asked of the x² epsilon-delta review. Production uses all of them;
    # a regression run may switch off other_defect to measure what it costs (an ablation).
    checklist_ids: tuple[str, ...] = EPSILON_DELTA_CHECK_IDS

    def __post_init__(self) -> None:
        if not self.model.strip():
            raise ValueError("model must be non-empty")
        if not self.provider.strip():
            raise ValueError("provider must be non-empty")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 3:
            raise ValueError("max_attempts must be between one and three")
        if set(self.checklist_ids) - set(EPSILON_DELTA_CHECK_IDS) or not set(
            EPSILON_DELTA_CORE_IDS
        ) <= set(self.checklist_ids):
            raise ValueError("checklist_ids must contain every core element and no unknown id")

    def review_explanation(
        self,
        *,
        theorem_statement: str,
        lean_code: str,
        explanation: ProofExplanation,
        language: str,
        deadline: float | None = None,
        timeout_seconds: float | None = None,
    ) -> ProofOutputReview:
        try:
            _require_local_claim_headers(list(explanation.sections), lean_code)
        except ValueError as exc:
            raise ProofOutputReviewError(
                "source correspondence review rejected the output",
                category="rejected",
                rationale=str(exc),
                session_id=str(self.session_id_factory()),
            ) from None
        prompt = _output_review_prompt(
            theorem_statement=theorem_statement,
            lean_code=lean_code,
            explanation=explanation,
            language=language,
            checklist_ids=self.checklist_ids,
        )
        if not _requires_epsilon_delta(theorem_statement, lean_code):
            return self._review(
                kind="explanation",
                session_id=str(self.session_id_factory()),
                prompt=prompt,
                deadline=deadline,
                timeout_seconds=timeout_seconds,
            )
        # The x² epsilon-delta requirement is judged element by element, twice and
        # independently; the samples are combined by `_combine_samples`.
        sessions = [str(self.session_id_factory()) for _ in range(CHECKLIST_SAMPLES)]

        def sample(session_id: str) -> ProofOutputReview | ProofOutputReviewError:
            try:
                return self._review(
                    kind="explanation",
                    session_id=session_id,
                    prompt=prompt,
                    deadline=deadline,
                    timeout_seconds=timeout_seconds,
                    checklist_ids=self.checklist_ids,
                )
            except ProofOutputReviewError as error:
                return error

        # Separate Contexts keep the claim-bound meter/reporter, so every sample is counted;
        # joining the pool drains the other sample even when one raises.
        with ThreadPoolExecutor(
            max_workers=CHECKLIST_SAMPLES, thread_name_prefix="pals-explanation-review"
        ) as pool:
            futures = [pool.submit(copy_context().run, sample, sid) for sid in sessions]
            outcomes = [future.result() for future in futures]
        return _combine_samples(outcomes, self.checklist_ids)

    def review_clarification(
        self,
        *,
        theorem_statement: str,
        lean_code: str,
        explanation: ProofExplanation,
        clarification: ProofClarification,
        language: str,
        selected_text: str = "",
        after_clarification_id: str | None = None,
        parent_clarification: dict[str, Any] | None = None,
        deadline: float | None = None,
        timeout_seconds: float | None = None,
    ) -> ProofOutputReview:
        return self._review(
            kind="clarification",
            session_id=str(self.session_id_factory()),
            prompt=_output_review_prompt(
                theorem_statement=theorem_statement,
                lean_code=lean_code,
                explanation=explanation,
                clarification=clarification,
                language=language,
                selected_text=selected_text,
                after_clarification_id=after_clarification_id,
                parent_clarification=parent_clarification,
            ),
            deadline=deadline,
            timeout_seconds=timeout_seconds,
        )

    def _review(
        self,
        *,
        kind: Literal["explanation", "clarification"],
        session_id: str,
        prompt: str,
        deadline: float | None,
        timeout_seconds: float | None,
        checklist_ids: tuple[str, ...] | None = None,
    ) -> ProofOutputReview:
        _validate_deadline_options(deadline, timeout_seconds)
        validation_error = ""
        current_prompt = prompt
        for attempt in range(1, self.max_attempts + 1):
            transport_timeout = _remaining_transport_timeout(
                deadline=deadline,
                timeout_seconds=timeout_seconds,
                monotonic=self.monotonic,
            )
            try:
                if transport_timeout is None:
                    raw_output = self.client.generate(
                        model=self.model,
                        prompt=current_prompt,
                    )
                else:
                    raw_output = self.client.generate(
                        model=self.model,
                        prompt=current_prompt,
                        timeout_seconds=transport_timeout,
                    )
            except Exception as exc:
                raise ProofOutputReviewError(
                    "independent output review transport failed",
                    category="transport",
                    session_id=session_id,
                ) from exc
            _raise_if_deadline_reached(deadline, self.monotonic)
            checks: tuple[ReviewCheck, ...] = ()
            contradicted = False
            try:
                payload = _api._parse_json_object(raw_output)
                if checklist_ids is None:
                    approved, rationale = _output_review_decision(payload)
                else:
                    checks, rationale, flag = _epsilon_delta_checks(payload, checklist_ids)
                    # A checklist sample only reports; `_combine_samples` decides. Its own
                    # `approved` flag is compared with its own checklist for the record.
                    approved = True
                    contradicted = flag is not None and flag != (
                        not any(check.blocks for check in checks)
                    )
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                _raise_if_deadline_reached(deadline, self.monotonic)
                validation_error = str(exc)
                if attempt < self.max_attempts:
                    current_prompt = (
                        f"{prompt}\n\nThe previous response failed schema validation: "
                        f"{validation_error}\nReturn the exact JSON object only."
                    )
                continue
            if approved:
                return ProofOutputReview(
                    kind=kind,
                    reviewer_provider=self.provider,
                    reviewer_model=self.model,
                    session_id=session_id,
                    rationale=rationale,
                    samples=(checks,) if checks else (),
                    approved_flag_contradicted_checks=contradicted,
                )
            # A valid negative decision settles this candidate. Only malformed review
            # responses are retryable; another vote must not publish rejected output.
            raise ProofOutputReviewError(
                "independent reviewer rejected the output",
                category="rejected",
                rationale=_checklist_rationale((checks,), rationale),
                session_id=session_id,
                samples=(checks,) if checks else (),
            )

        raise ProofOutputReviewError(
            f"independent output review did not approve the output: {validation_error}",
            category="schema",
            session_id=session_id,
        )


# The x² checklist review runs this many independent samples.
CHECKLIST_SAMPLES = 2


def single_sample_catch_all_ids(review: ProofOutputReview) -> tuple[str, ...]:
    """Catch-all elements that some sample reported wrong but not every sample (no content).

    These do not reject (the catch-alls need every sample) but are worth counting: they show
    how often one sample alone accuses a good explanation, or one sample alone sees a leak.
    """
    found: list[str] = []
    for check_id in EPSILON_DELTA_CHECK_IDS:
        if check_id not in _AND_IDS:
            continue
        votes = [
            check for sample in review.samples for check in sample if check.id == check_id
        ]
        if votes and any(v.blocks for v in votes) and not all(v.blocks for v in votes):
            found.append(check_id)
    return tuple(found)


def _combine_samples(
    outcomes: list[ProofOutputReview | ProofOutputReviewError],
    checklist_ids: tuple[str, ...] = EPSILON_DELTA_CHECK_IDS,
) -> ProofOutputReview:
    """Combine the independent checklist samples; only the code decides.

    * A core element (the mathematics of the epsilon-delta proof) rejects if ANY sample
      reports it missing or wrong: a missed defect cannot be taken back.
    * The two catch-alls (presentation, other_defect) reject only if EVERY sample reports the
      same element wrong. They are where a reviewer invents defects that do not exist, so
      one sample's accusation is not enough (measured: 7 of 9 false rejections).
    * A rejection by a core element is conclusive even if the other sample failed. Otherwise
      a sample that failed (transport or malformed output) fails the review, because a
      catch-all needs every vote and a missing vote is never an approval.
    """
    reviews = [o for o in outcomes if isinstance(o, ProofOutputReview)]
    failures = [o for o in outcomes if isinstance(o, ProofOutputReviewError)]
    samples = tuple(sample for outcome in outcomes for sample in outcome.samples)
    failed: dict[str, ReviewCheck] = {}
    for review in reviews:
        for sample in review.samples:
            for check in sample:
                if check.blocks and check.id in EPSILON_DELTA_CORE_IDS:
                    failed.setdefault(check.id, check)
    if not failures:
        for check_id in _AND_IDS & set(checklist_ids):
            votes = [
                next(c for c in sample if c.id == check_id)
                for review in reviews
                for sample in review.samples
            ]
            if votes and all(vote.blocks for vote in votes):
                failed.setdefault(check_id, votes[0])
    if failed:
        first = reviews[0] if reviews else None
        raise ProofOutputReviewError(
            "independent reviewer rejected the output",
            category="rejected",
            rationale=_checklist_rationale(
                tuple((check,) for check in failed.values()), "(see the failed elements)"
            ),
            session_id=first.session_id if first else failures[0].session_id,
            samples=samples,
        )
    if failures:
        raise failures[0]
    first = reviews[0]
    return ProofOutputReview(
        kind=first.kind,
        reviewer_provider=first.reviewer_provider,
        reviewer_model=first.reviewer_model,
        session_id=first.session_id,
        rationale=first.rationale,
        samples=samples,
        approved_flag_contradicted_checks=any(r.approved_flag_contradicted_checks for r in reviews),
    )


class ProofSemanticReviewUnavailable(RuntimeError):
    """No valid mathematical decision was received; never synthesize a rejection."""

    def __init__(self, failure_kind: Literal["provider", "schema", "internal"]) -> None:
        super().__init__("Independent proof review is unavailable")
        self.failure_kind = failure_kind


@dataclass(frozen=True, slots=True)
class LeanProofSemanticReviewer:
    """Fail closed before the API may publish a Lean-verified candidate."""

    client: TextGenerationClient
    model: str
    provider: str
    max_attempts: int = 2
    session_id_factory: Callable[[], uuid.UUID] = uuid.uuid4

    def __post_init__(self) -> None:
        if not self.model.strip() or not self.provider.strip():
            raise ValueError("semantic reviewer model and provider must be non-empty")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 3:
            raise ValueError("max_attempts must be between one and three")

    def review_proof(
        self,
        *,
        theorem_statement: str,
        formal_statement: str | None,
        target_declaration: LeanTargetDeclaration,
        lean_code: str,
        timeout_seconds: float | None = None,
    ) -> ProofSemanticReview:
        session_id = str(self.session_id_factory())
        prompt = _proof_semantic_review_prompt(
            theorem_statement=theorem_statement,
            formal_statement=formal_statement,
            target_declaration=target_declaration,
            lean_code=lean_code,
        )
        current_prompt = prompt
        for attempt in range(1, self.max_attempts + 1):
            try:
                if timeout_seconds is None:
                    raw_output = self.client.generate(model=self.model, prompt=current_prompt)
                else:
                    raw_output = self.client.generate(
                        model=self.model, prompt=current_prompt, timeout_seconds=timeout_seconds,
                    )
            except Exception as exc:
                # Provider/transport failures are not malformed mathematical decisions.
                # Do not retry with raw exception text or turn them into a QA receipt.
                raise ProofSemanticReviewUnavailable("provider") from exc
            try:
                decision, rationale = _proof_semantic_review_decision(
                    _api._parse_json_object(raw_output)
                )
            except (ValueError, TypeError, KeyError) as exc:
                if attempt < self.max_attempts:
                    current_prompt = (
                        f"{prompt}\n\nThe previous response did not match the JSON schema. "
                        "Return the exact JSON object only."
                    )
                    continue
                raise ProofSemanticReviewUnavailable("schema") from exc
            return ProofSemanticReview(
                decision=decision, rationale=rationale, reviewer_provider=self.provider,
                reviewer_model=self.model, session_id=session_id,
            )
        raise AssertionError("semantic reviewer exhausted without a decision")
