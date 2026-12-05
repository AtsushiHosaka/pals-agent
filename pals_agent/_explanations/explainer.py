"""The proof explainer: explanation and clarification generation with validation and retries.

Moved without change from ``pals_agent/explanations.py`` (pals#493); ``pals_agent.explanations``
re-exports every name.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pals_agent._explanations import facade as _api
from pals_agent._explanations.parsing import (
    _parse_clarification,
    _parse_explanation,
    _required_text,
    _trim_unicode_whitespace,
    asks_for_explicit_result,
)
from pals_agent._explanations.prompts import _clarification_prompt, _explanation_prompt
from pals_agent._explanations.support import (
    _elapsed_ms,
    _raise_if_deadline_reached,
    _remaining_transport_timeout,
    _validate_deadline_options,
    _with_review_feedback,
)
from pals_agent._explanations.types import (
    ExplanationGenerationError,
    ProofClarification,
    ProofExplanation,
    TextGenerationClient,
)
from pals_agent._explanations.x_squared import _requires_epsilon_delta
from pals_agent.figure_calls import FigureCallError, labels_occur_in, split_figure


@dataclass(frozen=True, slots=True)
class LeanProofExplainer:
    client: TextGenerationClient
    model: str
    provider: str
    max_attempts: int = 2
    monotonic: Callable[[], float] = time.monotonic

    def __post_init__(self) -> None:
        if not self.model.strip():
            raise ValueError("model must be non-empty")
        if not self.provider.strip():
            raise ValueError("provider must be non-empty")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 3:
            raise ValueError("max_attempts must be between one and three")

    def explain(
        self,
        *,
        theorem_statement: str,
        lean_code: str,
        verified: bool,
        language: str = "ja",
        review_feedback: dict[str, Any] | None = None,
        deadline: float | None = None,
        timeout_seconds: float | None = None,
    ) -> ProofExplanation:
        if not verified:
            raise ExplanationGenerationError(
                "A concise explanation can only be generated from Lean code accepted by Lean."
            )
        if not lean_code.strip():
            raise ExplanationGenerationError("Verified Lean code is required for explanation.")

        prompt = _explanation_prompt(
            theorem_statement=theorem_statement,
            lean_code=lean_code,
            language=language,
            require_epsilon_delta=_requires_epsilon_delta(theorem_statement, lean_code),
        )
        prompt = _with_review_feedback(prompt, review_feedback)
        _validate_deadline_options(deadline, timeout_seconds)
        started_at = self.monotonic()
        payload, raw_output = self._generate_validated(
            prompt=prompt,
            validator=lambda value: (
                _parse_explanation(
                    value,
                    lean_code,
                    language=language,
                    require_linear_ending=True,
                    strict_prose=True,
                    require_result_in_conclusion=asks_for_explicit_result(theorem_statement),
                    require_claim_headers=True,
                ),
                # A rejected candidate may have failed on its figure, so a correction omits it.
                None if review_feedback else _optional_figure(value.get("figure"), lean_code),
            ),
            deadline=deadline,
            timeout_seconds=timeout_seconds,
        )
        (overview, sections, conclusion), figure = payload
        visualization, bindings = figure or (None, None)
        return ProofExplanation(
            overview=overview,
            sections=sections,
            conclusion=conclusion,
            model=self.model,
            provider=self.provider,
            prompt=prompt,
            raw_model_output=raw_output,
            elapsed_ms=_elapsed_ms(started_at, self.monotonic),
            visualization=visualization,
            visualization_bindings=bindings or None,
        )

    def clarify(
        self,
        *,
        theorem_statement: str,
        lean_code: str,
        verified: bool,
        explanation: ProofExplanation,
        section_id: str,
        question: str,
        selected_text: str = "",
        after_clarification_id: str | None = None,
        parent_clarification: dict[str, Any] | None = None,
        language: str = "ja",
        review_feedback: dict[str, Any] | None = None,
        deadline: float | None = None,
        timeout_seconds: float | None = None,
    ) -> ProofClarification:
        if verified is not True:
            raise ExplanationGenerationError(
                "A clarification can only be generated from Lean code accepted by Lean."
            )
        if not lean_code.strip():
            raise ExplanationGenerationError("Verified Lean code is required for clarification.")
        selected = next(
            (section for section in explanation.sections if section.id == section_id),
            None,
        )
        if selected is None:
            raise ExplanationGenerationError(f"Unknown explanation section: {section_id}")
        if not _trim_unicode_whitespace(question):
            raise ExplanationGenerationError("A clarification question is required.")

        prompt = _clarification_prompt(
            theorem_statement=theorem_statement,
            lean_code=lean_code,
            explanation=explanation,
            selected=selected,
            question=question,
            selected_text=selected_text,
            after_clarification_id=after_clarification_id,
            parent_clarification=parent_clarification,
            language=language,
        )
        prompt = _with_review_feedback(prompt, review_feedback)
        _validate_deadline_options(deadline, timeout_seconds)
        started_at = self.monotonic()
        payload, raw_output = self._generate_validated(
            prompt=prompt,
            validator=lambda value: _parse_clarification(
                value,
                lean_code=lean_code,
                section_id=section_id,
                selected=selected,
                language=language,
            ),
            deadline=deadline,
            timeout_seconds=timeout_seconds,
        )
        answer, key_points, references = payload
        return ProofClarification(
            section_id=section_id,
            question=question,
            answer=answer,
            key_points=key_points,
            references=references,
            model=self.model,
            provider=self.provider,
            prompt=prompt,
            raw_model_output=raw_output,
            elapsed_ms=_elapsed_ms(started_at, self.monotonic),
        )

    def _generate_validated(
        self,
        *,
        prompt: str,
        validator: Any,
        deadline: float | None,
        timeout_seconds: float | None,
    ) -> tuple[Any, str]:
        outputs: list[str] = []
        failures: list[str] = []
        validation_error = ""
        current_prompt = prompt
        for attempt in range(1, self.max_attempts + 1):
            transport_timeout = _remaining_transport_timeout(
                deadline=deadline,
                timeout_seconds=timeout_seconds,
                monotonic=self.monotonic,
            )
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
            _raise_if_deadline_reached(deadline, self.monotonic)
            outputs.append(raw_output)
            try:
                parsed = validator(_api._parse_json_object(raw_output))
                _raise_if_deadline_reached(deadline, self.monotonic)
                return parsed, raw_output
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                _raise_if_deadline_reached(deadline, self.monotonic)
                validation_error = str(exc)
                failures.append(_validation_failure_reason(exc))
                if attempt < self.max_attempts:
                    current_prompt = (
                        f"{prompt}\n\nYour previous response was invalid: {validation_error}\n"
                        "Re-read the canonical line table and return a corrected JSON object "
                        "only. Copy each excerpt byte-for-byte from the `text` fields, preserving "
                        "leading spaces and joining multi-line ranges with `\\n`. Do not omit "
                        "Lean references."
                    )

        raise ExplanationGenerationError(
            f"The explanation model returned invalid grounded JSON after "
            f"{self.max_attempts} attempts: {validation_error}",
            attempt_outputs=tuple(outputs),
            attempt_failures=tuple(failures),
        )


def _validation_failure_reason(exc: Exception) -> str:
    """Name the failed check without any model text; validator messages can quote output."""
    message = str(exc)
    if isinstance(exc, json.JSONDecodeError):
        return "json"
    if isinstance(exc, KeyError):
        return "missing_field"
    if "local claim header" in message:
        return "reference_header"
    if "excerpt does not exactly match" in message:
        return "reference_excerpt"
    if "Lean reference" in message or "Lean line ranges" in message:
        return "reference_range"
    if "must not mention Lean" in message or "must not quote Lean" in message:
        return "lean_term"
    if "final equation is repeated" in message:
        return "repeated_final_equation"
    if "output language" in message:
        return "output_language"
    if "code points" in message:
        return "text_length"
    if "sections must contain" in message:
        return "section_count"
    if "duplicate explanation section id" in message:
        return "duplicate_section"
    if "non-empty string" in message:
        return "empty_field"
    if isinstance(exc, TypeError):
        return "wrong_type"
    return "other"


def proof_explanation_from_api(
    payload: dict[str, Any],
    *,
    lean_code: str,
) -> ProofExplanation:
    overview, sections, conclusion = _parse_explanation(payload, lean_code)
    elapsed_ms = payload.get("elapsed_ms", 0)
    if type(elapsed_ms) is not int or elapsed_ms < 0:
        raise ValueError("elapsed_ms must be a non-negative integer")
    return ProofExplanation(
        overview=overview,
        sections=sections,
        conclusion=conclusion,
        model=_required_text(payload, "model"),
        provider=_required_text(payload, "provider"),
        prompt="",
        raw_model_output="",
        elapsed_ms=elapsed_ms,
    )


def _optional_figure(
    value: Any, lean_code: str
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """An unusable figure never costs the learner the verified proof, so it is dropped."""
    if value is None:
        return None
    try:
        call, bindings = split_figure(value)
    except FigureCallError:
        return None
    # A point the verified statement does not name cannot illustrate that statement.
    return (call, bindings) if labels_occur_in(call, lean_code) else None
