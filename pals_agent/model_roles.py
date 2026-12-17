from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal, cast

from pals_agent.model_catalog import CATALOG, ModelCatalogError

ReasoningEffort = Literal["none", "low", "medium", "high", "xhigh", "max"]


class ModelRole(StrEnum):
    """The complete, externally recorded generation-role vocabulary."""

    OPENMATH = "openmath"
    DRAFT = "draft"
    SKETCH = "sketch"
    PROVE = "prove"
    ROUTE = "route"
    REPAIR = "repair"
    EXPLAIN = "explain"
    CLARIFY = "clarify"
    PROOF_REVIEW = "proof_review"
    PROOF_REUSE_JUDGE = "proof_reuse_judge"
    PROOF_REUSE_JUDGE_ESCALATION = "proof_reuse_judge_escalation"


@dataclass(frozen=True, slots=True)
class RoleModelDefault:
    role: ModelRole
    provider: Literal["openai"]
    model: str
    reasoning_effort: ReasoningEffort = "low"


RELEASE_ROLE_REGISTRY_REVISION: Final = CATALOG.role_registry_revision
RELEASE_MODEL_PROVIDER: Final = "openai"
RELEASE_MODEL: Final = CATALOG.release_model
LEAN_GENERATION_MODEL: Final = CATALOG.lean_generation_model
ESCALATION_MODEL: Final = LEAN_GENERATION_MODEL

# model_catalog.json is the source of truth for release model identity.  It deliberately
# has no environment-derived provider, fallback, or per-role override. The public
# aliases there are exact identities, with no automatic Astra fallback.
RELEASE_ROLE_REGISTRY: Final[tuple[RoleModelDefault, ...]] = tuple(
    RoleModelDefault(
        role=ModelRole(binding.role),
        provider=RELEASE_MODEL_PROVIDER,
        model=binding.model,
        reasoning_effort=cast(ReasoningEffort, binding.reasoning_effort),
    )
    for binding in CATALOG.roles
)
_FIXED_ROLE_DEFAULTS: Final = {entry.role: entry for entry in RELEASE_ROLE_REGISTRY}
# Fail closed: every role in the vocabulary needs exactly one binding in the catalog.
if set(_FIXED_ROLE_DEFAULTS) != set(ModelRole):
    raise ModelCatalogError("the catalog does not bind every model role")


def fixed_model_default(role: ModelRole) -> RoleModelDefault:
    """Return the immutable release binding for one known generation role."""

    return _FIXED_ROLE_DEFAULTS[role]


# PFR-019's measured dual review configuration is static, separate from the
# learner-selected Lean generator and the ordinary explanation/review policy.
RECIPE_SEMANTIC_MODEL: Final = CATALOG.semantic_assessment_model
# A different model for the second judge: two Luna judges agreed on the same false reuse.
RECIPE_SEMANTIC_REVIEW_MODEL: Final = CATALOG.semantic_review_model
RECIPE_SEMANTIC_REASONING_EFFORT: Final = cast(ReasoningEffort, CATALOG.semantic_reasoning_effort)
