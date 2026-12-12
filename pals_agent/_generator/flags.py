"""Prompt feature flags of the generator, read from the environment at call time.

Moved without change from ``pals_agent/generator.py``; ``pals_agent.generator``
re-exports every name.
"""

from __future__ import annotations

import os

PROMPT_STATIC_PREFIX_ENV = "PALS_PROMPT_STATIC_PREFIX_ENABLED"

FULL_MATHLIB_IMPORT_ENV = "PALS_PROMPT_FULL_MATHLIB_IMPORT_ENABLED"

CONDITIONAL_GUIDANCE_ENV = "PALS_PROMPT_CONDITIONAL_GUIDANCE_ENABLED"

DRAFT_STRUCTURED_FIELDS_ENV = "PALS_DRAFT_STRUCTURED_FIELDS_ENABLED"


def _flag(name: str) -> bool:
    """Strict boolean like the other PALS flags; unset means false."""
    value = os.environ.get(name, "false")
    if value not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false")
    return value == "true"


def static_prefix_enabled() -> bool:
    """True when prompts put all static guidance first."""
    return _flag(PROMPT_STATIC_PREFIX_ENV)


def full_mathlib_import_enabled() -> bool:
    """True when the model is told to write exactly ``import Mathlib`` and choose no imports."""
    return _flag(FULL_MATHLIB_IMPORT_ENV)


def conditional_guidance_enabled() -> bool:
    """True when the scalar and algebra guidance is added only for matching requests."""
    return _flag(CONDITIONAL_GUIDANCE_ENV)


def draft_structured_fields_enabled() -> bool:
    """True when the Draft stage also asks for FINAL_ANSWER and HARD_STEPS fields."""
    return _flag(DRAFT_STRUCTURED_FIELDS_ENV)
